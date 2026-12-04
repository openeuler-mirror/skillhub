# Embedding索引构建设计

## 目录

- [1. 文档说明](#1-文档说明)
- [2. 背景与目标](#2-背景与目标)
- [3. 构建入口](#3-构建入口)
- [4. 总体架构](#4-总体架构)
- [5. 全量重建流程](#5-全量重建流程)
- [6. 增量补齐流程](#6-增量补齐流程)
- [7. 索引在 Search 接口中的使用](#7-索引在-search-接口中的使用)
- [8. 并发与一致性](#8-并发与一致性)
- [9. 统计、日志与退出码](#9-统计日志与退出码)
- [10. 关键实现决策](#10-关键实现决策)
- [11. 测试设计](#11-测试设计)

## 1. 文档说明

本文分析 SkillHub 的 Embedding 索引构建与语义检索消费机制，覆盖 `scripts/reindex_embeddings.py` 发起的全量与单 Skill 重建、统一补齐（`src/jobs/remediation/__init__.py`）发起的增量补齐，以及 `/search` 接口对向量索引的检索消费。

当前实现涉及以下模块：

| 模块                            | 职责                                                            |
| ----------------------------- | ------------------------------------------------------------- |
| `scripts/reindex_embeddings.py` | 独立进程 CLI 入口、参数解析、配置展示、进度与退出码                              |
| `src/jobs/remediation/embedding_indexer.py`   | 全量/增量扫描、跨进程互斥、分批编码与写入                            |
| `src/ai/embedding.py`           | 文本拼接、Embedding 服务客户端、查询向量缓存                                |
| `src/models/repository.py`      | 按 `skill_id` 更新向量和 `last_indexed_at`                        |
| `src/jobs/remediation/__init__.py`       | 统一补齐编排，`run_remediations()` 触发 `embed_missing()`             |
| `src/core/config.py`            | 模型、服务地址、向量维度、语义搜索开关                                   |
| `src/indexer/search.py`         | 语义/混合搜索、RRF 融合、相似度换算与相对差距去噪                          |
| `src/api/routes/index.py`       | `/search` 路由与请求参数                                          |
| `src/ai/translation.py`         | 中文查询英文召回（可选）                                             |

本文第 2～10 节描述当前实现，第 11 节测试设计。

## 2. 背景与目标

Skill 的 `name`、`description` 和 `content` 被拼接为检索文本，经外部 Embedding 服务转换为向量并写入 PostgreSQL `skills.embedding` 字段。语义搜索根据该字段进行向量距离计算。

系统提供以下索引构建入口：

| 模式         | 入口                                                           | 目标数据                | 典型用途                           |
| ---------- | ------------------------------------------------------------ | ------------------- | ------------------------------ |
| 全量重建       | `python scripts/reindex_embeddings.py`                       | `skills` 表全部记录      | 模型切换、文本规则变化、历史数据统一刷新           |
| 单 Skill 重建 | `python scripts/reindex_embeddings.py --skill-id <skill_id>` | 指定 `skill_id` 的一条记录 | 定点修复或验证单条向量                    |
| 增量补齐       | `run_remediations()` 的 embedding 任务（`embed_missing()`）    | 向量为空且字段完备（is_complete）且未下架（is_soft_deleted=false）的记录      | 让 discover 新入库的 Skill 可被语义搜索命中 |

本文统一使用以下术语：

| 术语 | 含义 |
| --- | --- |
| 全量重建 | `reindex_all()`，重算 `skills` 表全部记录，结束后追加 NULL 尾扫 |
| 单 Skill 重建 | `reindex_skill()`，只重建指定 `skill_id` 的一条记录 |
| 增量补齐 | `embed_missing()`，只补 `embedding IS NULL AND is_complete IS TRUE AND is_soft_deleted IS FALSE` 的缺失向量 |
| 尾扫 | 全量主扫描结束后的一次 NULL 兜底扫描，筛选口径与增量补齐一致 |

全量重建适用于以下场景：

- Embedding 模型或模型版本发生变化；
- 文本拼接规则变化；
- 历史数据缺失或需要统一刷新；
- 运维人员希望绕开 HTTP 接口超时，以独立进程完成长任务。

当前设计目标：

- 重算 `skills` 表中全部记录的向量；
- 每轮 discover 完成后自动补齐新增 Skill 的缺失向量；
- 全量重建与增量补齐任务跨进程互斥；
- 编码期间不长期占用数据库连接；
- 全量主扫描中单批失败后继续后续批次；
- 全量扫描结束后补齐执行期间新插入且向量为空的记录；
- 输出可供人工观察的进度和汇总。

## 3. 构建入口

### 3.1 全量重建入口

```bash
python scripts/reindex_embeddings.py [--batch-size 8] [--dry-run]
python scripts/reindex_embeddings.py --skill-id <skill_id> [--dry-run]
```

| 参数             |     默认值 | 当前行为                                            |
| -------------- | ------: | ----------------------------------------------- |
| `--batch-size` |    `8` | 显式传给 `reindex_all()`，允许范围为 `1..1000`            |
| `--dry-run`    | `false` | 仅读取并显示 Embedding 服务地址、模型和维度，不连接数据库、不获取锁、不请求模型服务 |
| `--skill-id`   |       无 | 只重建指定 Skill；不传时执行全量重建                           |

运行前置条件：

1. `ai.enable_semantic_search=true`；否则打印提示并以 `0` 退出。
2. PostgreSQL 可连接，且已安装 pgvector，`skills.embedding` 当前定义为 `vector(768)`。
3. `ai.embedding_host` 提供兼容 `POST /v1/embeddings` 的服务。
4. 配置的 `embedding_dimension`、模型实际输出维度和数据库列维度一致。

注意：当前 `--dry-run` 只展示配置，不验证数据库、模型服务、模型名称或维度兼容性。

单 Skill 模式与全量/增量任务使用同一把 advisory lock，并复用模型响应校验与 `updated_at` 乐观写入。
指定 Skill 不存在时退出码为 `3`；模型请求失败或并发变更导致未写入时退出码为 `4`。

### 3.2 增量补齐入口

增量补齐没有独立 CLI。启用语义搜索时，统一补齐框架
[`src/jobs/remediation/__init__.py`](../../src/jobs/remediation/__init__.py) 的 embedding
任务由独立任务 `RemediationScheduler` 触发：

```python
embed_stats = await embed_missing()
```

触发链如下：

```text
run_remediations()（embedding 任务，固定执行顺序的第三步）
└── RemediationScheduler：discover 每轮结束后（worker 进程启动即执行首轮 discover，
    其后每天一轮；CLI 本次不跑，独立命令留待后续补充）
```

增量任务没有单独的批次参数，使用 `embedding_indexer.py` 中的默认 `BATCH_SIZE=8`。其结果通过服务日志输出，不向 CLI 返回退出码。

## 4. 总体架构

```mermaid
flowchart LR
    OP[运维人员] --> CLI[reindex_embeddings.py]
    REM[run_remediations 补齐编排] --> INC[embed_missing]
    CLI --> FULL[reindex_all]
    CLI --> SINGLE[reindex_skill]
    FULL --> LOCK[(PostgreSQL advisory lock)]
    SINGLE --> LOCK
    INC --> LOCK
    FULL --> CORE[_run_batches]
    INC --> CORE
    SINGLE --> PREP
    CORE --> READ[(skills 表读取)]
    CORE --> PREP[prepare_skill_text]
    PREP --> EMB[Embedding HTTP 服务]
    EMB --> WRITE[SkillRepository.update_embeddings_batch]
    WRITE --> DB[(skills.embedding)]
```

CLI 与后台补齐共用 `embedding_indexer.py`，因此扫描口径、锁和写入行为保持一致。两类任务使用固定 advisory lock key `742301990122` 竞争同一把 PostgreSQL 会话级锁。

## 5. 全量重建流程

```mermaid
flowchart TD
    A[启动 CLI] --> B[解析 batch-size / dry-run]
    B --> C[读取 AI 配置]
    C --> D{语义搜索已启用?}
    D -->|否| E[提示后退出 0]
    D -->|是| F[显示 host / model / dimension]
    F --> G{dry-run?}
    G -->|是| E
    G -->|否| H[将 batch_size 显式传给 reindex_all]
    H --> I{pg_try_advisory_lock 成功?}
    I -->|否| J[提示锁冲突并退出 1]
    I -->|是| K[统计全部 skills 行数]
    K --> L[按 skill_id 使用 keyset pagination 读取一批]
    L --> M{有数据?}
    M -->|否| N[进入 NULL 尾扫]
    M -->|是| O[拼接并过滤空文本]
    O --> P[批量请求 Embedding 服务]
    P --> Q[按 skill_id 排序并批量 UPDATE]
    Q --> R[更新统计并打印进度]
    R --> L
    P -->|批次异常| S[记录 failed_batches 后跳过]
    Q -->|批次异常| S
    S --> R
    N --> T[使用 keyset 游标扫描 embedding IS NULL 且 is_complete 且未下架记录]
    T --> U[合并全量与尾扫统计]
    U --> V[释放 advisory lock]
    V --> W[打印耗时与摘要并退出 0]
```

### 5.1 文本生成

`prepare_skill_text` 按以下顺序拼接非空字段，并用一个空格连接：

```text
name + " " + description + " " + content
```

拼接结果会先截断到 `MAX_EMBEDDING_TEXT_CHARS = 8000` 字符（BGE 模型只读取前约 512 token，超长部分对向量无贡献，反而拖慢服务端 tokenize 至超时）。最终文本执行 `strip()` 后为空的记录不会请求模型服务，计入 `skipped_empty`。全量模式不会主动清除这类记录已有的旧向量。

### 5.2 分页策略

全量阶段按 `skill_id` 升序，通过 `skill_id > :after_skill_id` 和 `LIMIT :limit` 进行 keyset pagination。每次读取后立即把游标推进到该批最后一个 `skill_id`，即使该批为空文本或处理失败，也不会反复读取同一批。

尾扫及增量阶段只选择：

```sql
embedding IS NULL AND is_complete IS TRUE AND is_soft_deleted IS FALSE
```

尾扫和增量阶段同样使用 `skill_id` keyset 游标。游标独立于向量是否成功写入，保证失败记录或空文本记录不会阻塞后续批次。

`is_complete IS TRUE` 与 `is_soft_deleted IS FALSE` 与向量搜索可见性一致，避免为字段未完备或已下架、当前不会进入搜索结果的 Skill 消耗计算资源。

### 5.3 三段式短事务

```mermaid
sequenceDiagram
    participant I as Indexer
    participant DB as PostgreSQL
    participant ES as Embedding Service

    I->>DB: 短会话读取一批文本字段
    DB-->>I: skill_id + name + description + content
    I-->>DB: 关闭读取会话
    I->>ES: POST /v1/embeddings
    ES-->>I: vectors
    I->>DB: 新短会话按 skill_id 更新并 commit
    DB-->>I: 更新行数
    I-->>DB: 关闭写入会话
```

锁会话在整个任务期间保持连接，但每批数据的读、HTTP 编码、写分别解耦。Embedding HTTP 请求最长可等待 200 秒，此时不会占用批次读写连接。

### 5.4 单 Skill 重建流程

```mermaid
flowchart TD
    A[CLI 接收 --skill-id] --> B{获取 advisory lock}
    B -->|失败| C[退出 1]
    B -->|成功| D[按 skill_id 读取文本与 updated_at]
    D --> E{Skill 存在?}
    E -->|否| F[释放锁并退出 3]
    E -->|是| G{拼接文本为空?}
    G -->|是| H[计入 skipped_empty]
    G -->|否| I[请求并校验一个向量]
    I --> J[按 skill_id + updated_at 乐观写入]
    J --> K{成功写入?}
    K -->|是| L[释放锁并退出 0]
    K -->|否| M[计入 stale_skipped]
    I -->|异常| N[计入 failed_rows / failed_batches]
    H --> L
    M --> O[释放锁并退出 4]
    N --> O
```

单 Skill 模式不经过批量扫描，因此 `--batch-size` 对它不生效。它仍与全量和增量任务互斥，避免同一记录被多个索引任务并发更新。

## 6. 增量补齐流程

```mermaid
flowchart TD
    A[补齐触发点: discover 每轮结束后（RemediationScheduler）] --> B{语义搜索已启用?}
    B -->|否| C[结束，不构建向量]
    B -->|是| D[调用 embed_missing]
    D --> E{pg_try_advisory_lock 成功?}
    E -->|否| F[记录锁冲突并跳过本轮]
    E -->|是| G[统计 embedding 为空且字段完备未下架的记录]
    G --> H[按 skill_id 游标读取最多 BATCH_SIZE 行]
    H --> I{有数据?}
    I -->|否| J[释放锁并返回统计]
    I -->|是| K[拼接文本并过滤空文本]
    K --> L[批量请求 Embedding 服务]
    L --> M[按 skill_id 排序并写入向量]
    M --> N{本批少于 BATCH_SIZE?}
    N -->|是| J
    N -->|否| H
    L -->|异常| O[failed_batches 加一]
    M -->|异常| O
    O --> N
```

### 6.1 增量筛选口径

增量任务仅处理同时满足以下条件的记录：

```sql
embedding IS NULL
AND is_complete IS TRUE
AND is_soft_deleted IS FALSE
```

三个条件分别表示：

- `embedding IS NULL`：尚未生成向量；
- `is_complete IS TRUE`：字段完备（risk_score 与 category 均已填充、且 license 未判为不合规），符合语义搜索的可见条件；
- `is_soft_deleted IS FALSE`：未下架。

这里的“增量”主要表现为“缺失向量补齐”。对于正常的 Skill 入库/更新流程，内容发生变化时，
`store_skills_and_versions()` 会将已有记录的 `embedding` 和 `last_indexed_at` 清空；因此内容更新
会自然进入下面的筛选条件，并重新生成与新内容对应的向量。以下记录不会被处理：

- 绕过正常仓储流程直接修改 `name`、`description` 或 `content`，导致旧向量仍为非空的记录；
- 向量为空，但字段未完备（`is_complete` 为 false）；
- 全量重建失败后仍保留非空旧向量的记录。

### 6.2 增量 keyset pagination

增量任务维护本次运行内的 `after_skill_id`，每轮读取大于该游标的记录：

```text
初始游标：NULL → 读取 [A, B]
推进游标：B    → 读取 [C, D]
推进游标：D    → 查询为空，结束
```

游标在编码前按已读取数据推进，因此整批模型请求失败、写库失败或空文本都不会形成无限循环。任务运行期间新插入且 `skill_id` 小于当前游标的记录不会在本轮被看到，将由下一轮 discover 结束后的补齐或全量尾扫处理。

### 6.3 补齐编排异常处理

| 情况           | 行为                                  |
| ------------ | -------------------------------------- |
| 全量任务持有锁      | 捕获 `LockBusyError`，记录 info 日志，跳过本轮增量任务 |
| 增量编码或写库的批次异常 | 由索引器记录异常并累计 `failed_batches`           |
| 增量任务其他异常     | 补齐编排捕获并记录 exception，只记录在该任务统计、不影响其余任务执行 |
| 增量成功         | 记录 `ReindexStats.as_dict()`            |

锁冲突时跳过是合理的，因为全量任务会扫描全部 Skill，并在主扫描后执行一次相同口径的 NULL 尾扫。但如果全量任务随后失败，当前没有任务队列负责立即补偿，只能等待下一轮 discover 结束后的补齐或人工重建。

### 6.4 全量与增量行为对照

| 维度        | 全量重建                             | 增量补齐                                           |
| --------- | -------------------------------- | ---------------------------------------------- |
| 调用方       | 独立 CLI                           | `run_remediations()` 补齐编排（RemediationScheduler 在 discover 每轮结束后触发） |
| 核心函数      | `reindex_all()`                  | `embed_missing()`                              |
| 筛选条件      | 主扫描 `WHERE TRUE`；结束后追加 NULL 尾扫   | `embedding IS NULL AND is_complete IS TRUE AND is_soft_deleted IS FALSE` |
| 已有向量      | 重新生成并覆盖                          | 跳过                                             |
| 内容变化但向量非空 | 重新生成                             | 正常发现更新会先清空 embedding，随后重新生成；绕过仓储直接改内容则无法识别 |
| 分页方式      | 按 `skill_id` 的 keyset pagination | 按 `skill_id` 的 keyset pagination               |
| 批次大小      | CLI 参数显式传入，范围 `1..1000`          | 默认使用 `BATCH_SIZE=8`，核心接口允许显式传入               |
| 锁冲突       | CLI fail-fast，退出 `1`             | 记录日志并跳过本轮                                      |
| 结果输出      | 终端进度、耗时和摘要                       | 服务日志中的统计字典                                     |

## 7. 索引在 Search 接口中的使用

Embedding 写入 `skills.embedding` 后，由以下接口消费：

```http
GET /api/v1/index/search
```

### 7.1 请求参数

| 参数 | 默认值 | 约束 | 作用 |
|---|---|---|---|
| `q` | 路由默认空字符串 | 请求值长度 `1..500` | 搜索文本，同时作为查询向量的输入；调用方应始终显式提供非空值 |
| `mode` | `hybrid` | `text` / `semantic` / `hybrid` | 选择文本、向量或混合检索 |
| `scope` | `summary` | `summary` / `full` | 控制文本搜索范围；纯向量搜索不使用该参数 |
| `skip` | `0` | `>= 0` | 分页偏移量 |
| `limit` | `20` | `1..100` | 返回条数 |
| `category` | 无 | 逗号分隔 | 限制分类 |
| `platform` | 无 | 逗号分隔 | 限制平台 |
| `tags` | 无 | 逗号分隔 | 要求记录包含给定标签 |
| `security_level` | 无 | 逗号分隔 | 按安全、低风险、中风险、高风险过滤 |
| `sort_by` | `relevance` | `relevance` / `updated_at` / `download_count` | 结果排序方式 |
| `sort_period` | 无 | `week` / `month` | 仅 `sort_by=download_count` 时生效，按当周/当月下载量排序（UTC 周一/月初起算） |

接口路由定义在 `src/api/routes/index.py`，搜索编排和 SQL 实现在 `src/indexer/search.py`。

### 7.2 三种搜索模式

```mermaid
flowchart TD
    A[GET /api/v1/index/search] --> B{mode}
    B -->|text| C[全文检索]
    B -->|semantic / hybrid| D{语义搜索已启用?}
    D -->|否| C
    D -->|是| E[使用查询文本请求 Embedding 服务]
    E -->|异常或空响应| C
    E -->|成功| F{mode}
    F -->|semantic| G[pgvector 向量检索]
    F -->|hybrid| H[全文检索固定 Top 200]
    F -->|hybrid| I[向量检索固定 Top 200]
    H --> J[Reciprocal Rank Fusion]
    I --> J
    J --> K[去重、截断去噪、置顶、分页并返回]
    C --> L[返回 mode=text]
    G --> M[返回 mode=semantic]
```

| 模式 | 行为 |
|---|---|
| `text` | 不生成查询向量，只执行 PostgreSQL 全文检索 |
| `semantic` | 为 `q` 生成查询向量，只执行向量检索 |
| `hybrid` | 分别获取文本和向量候选集，通过 Reciprocal Rank Fusion 合并排序并去重 |

混合搜索固定从文本和向量两路各取 Top 200，融合去重后将候选池大小作为 `total`，最后按 `skip:skip+limit` 分页。固定候选池保证同一查询翻页时排序和 `total` 不随页码变化。`total` 表示本次可分页的融合候选数，不是对全库所有潜在语义匹配项的精确计数；混合搜索最多提供 200+200 条去重前候选。

语义与混合模式在返回前都会对候选做**去重**（`_dedupe_skill_results`，按「同名 + 同描述」合并跨仓库镜像副本）与**精确匹配置顶**（`_pin_exact_matches`，name 完全一致或前缀匹配的结果强制排在最前，且不受 `sort_by` 影响）。**相对差距截断**（`_truncate_by_relative_gap`）在语义模式下作用于去重置顶之后，在混合模式下作用于向量腿 RRF 融合之前。这些后处理会改变最终返回条数，因此 `total` 是后处理后、分页前的候选数，而非 SQL 命中的精确计数。

默认（`sort_by=relevance`）保持 RRF 融合顺序。指定 `sort_by=updated_at` 或 `download_count` 时，候选集在分页前整体重排：`download_count` 按 `skills.download_count`，指定 `sort_period` 时改为按当周/当月下载量（`download_history` 聚合，UTC 周一/月初起算）排序并在结果中附带 `period_downloads`。排序只影响输出顺序和分页切片，不改变候选集内容。

当 `ai.enable_semantic_search=false`、Embedding 服务异常或没有返回查询向量时，`semantic` 和 `hybrid` 都会自动降级为 `text`。调用方应查看响应中的 `mode`，不要仅根据请求参数判断实际执行模式。

当前 Web 前端在关键字搜索时显式传入 `mode=hybrid` 和 `scope=summary`，因此默认页面搜索会同时使用全文和向量候选。未输入关键词时，前端仍调用技能列表接口，不触发搜索。

### 7.3 向量检索如何使用索引

查询文本使用与 Skill 索引相同的 Embedding 服务和模型生成向量。当前查询侧会添加 BGE 检索指令：

```text
为这个句子生成表示以用于检索相关文章：{query}
```

该指令只用于查询向量，Skill 文档向量不添加前缀。Embedding 服务输出已统一进行 L2 归一化；启用或修改归一化策略后必须重新执行全量重建。查询指令变化不要求重建文档向量，但两类变更都需要重新校准相似度阈值。数据库只选择：

```sql
embedding IS NOT NULL
AND is_complete IS TRUE
AND is_soft_deleted IS FALSE
```

随后通过 pgvector 的 `<->` 运算符计算 L2 距离：

```sql
SELECT ...,
       embedding <-> CAST(:embedding AS vector) AS distance
FROM skills
WHERE embedding IS NOT NULL
  AND is_complete IS TRUE
  AND is_soft_deleted IS FALSE
ORDER BY distance ASC
LIMIT :limit OFFSET :offset;
```

服务将距离换算为相似度。向量已做 L2 归一化（norm=1），L2 距离 `d` 与余弦相似度精确对应：

```text
similarity = 1 - (distance² / 2)
```

默认先用相对差距截断前的兜底地板阈值过滤掉 `similarity < 0.35` 的完全无关结果（发生在 SQL 的 `LIMIT/OFFSET` 之后），再用相对差距截断（`_truncate_by_relative_gap`）在相似度断崖处切掉噪声尾：至少保留 3 条、最多 15 条，相邻相似度差距 ≥ 0.01 时截断。因此返回条数可能少于 `limit`；语义模式响应中的 `total` 是去重、精确匹配置顶与相对差距截断后的结果数，不是数据库中所有匹配记录的总数。

分类、平台、标签和安全等级过滤会同时应用于文本与向量候选集。安全等级与 `risk_score` 的映射为：

| 等级 | 分数范围 |
|---|---:|
| 安全 | `<= 20` |
| 低风险 | `21..50` |
| 中风险 | `51..80` |
| 高风险 | `>= 81` |

### 7.4 调用示例

文本搜索：

```bash
curl -G 'http://localhost:8000/api/v1/index/search' \
  --data-urlencode 'q=代码审查' \
  --data-urlencode 'mode=text' \
  --data-urlencode 'scope=summary'
```

纯语义搜索：

```bash
curl -G 'http://localhost:8000/api/v1/index/search' \
  --data-urlencode 'q=帮我发现 Python 项目中的安全问题' \
  --data-urlencode 'mode=semantic' \
  --data-urlencode 'limit=20'
```

混合搜索并增加过滤条件：

```bash
curl -G 'http://localhost:8000/api/v1/index/search' \
  --data-urlencode 'q=生成 API 文档' \
  --data-urlencode 'mode=hybrid' \
  --data-urlencode 'platform=community,personal' \
  --data-urlencode 'security_level=安全,低风险' \
  --data-urlencode 'skip=0' \
  --data-urlencode 'limit=20'
```

curl 收到的成功响应带有统一信封，关键字段位于 `data` 中：

```json
{
  "code": 200,
  "msg": "ok",
  "data": {
    "results": [
      {
        "skill_id": "atomgit:owner/repo/skill",
        "name": "skill",
        "distance": 0.31,
        "similarity": 0.952
      }
    ],
    "total": 1,
    "mode": "semantic"
  }
}
```

Web 端 axios 响应拦截器会自动解开 `{code, msg, data}`，因此 `api.searchSkills()` 的调用方直接获得 `data` 内的搜索结果。语义结果包含 `distance` 和 `similarity`；混合结果也可能保留向量候选项携带的这两个字段，但最终顺序由 RRF 决定，调用方不能把单个向量距离当作混合排序分。

### 7.5 索引更新后的可见性

- 每个写入批次独立提交，已提交记录可立即被后续搜索请求读取；全量任务不需要全部结束后才生效。
- 全量重建期间，尚未处理的记录继续使用旧向量，因此搜索结果可能短暂混用新旧向量。
- 单 Skill 重建成功后，该 Skill 的新向量立即参与后续语义和混合搜索。
- discover 新增记录只有在字段完备（`is_complete`）且未下架、且增量补齐成功后，才会参与向量搜索。
- 向量为空但字段完备且未下架的记录仍可参与文本搜索，但不会进入语义候选集。
- 字段未完备（`is_complete` 为 false）或已下架（`is_soft_deleted` 为 true）的记录会被文本和向量搜索共同排除。

### 7.6 混合搜索性能优化

当前混合搜索的性能优化分为请求层、模型服务层和数据库层：

```mermaid
flowchart LR
    A[搜索请求] --> B{查询向量缓存}
    B -- 命中 --> E[RRF 融合]
    B -- 未命中 --> C[复用 HTTP 客户端调用 Embedding]
    C --> D[PostgreSQL HNSW 向量索引]
    D --> E
    A --> F[文本 TopN 查询]
    F --> E
    E --> G[去重后分页与 total]
```

- **查询向量缓存**：`generate_query_embedding()` 对去除首尾空白后的查询做 LRU 缓存，TTL 为 5 分钟，最多 256 条。重复搜索不会重复请求模型服务；缓存只存在于当前 API 进程，重启后自然失效。
- **连接复用**：本地 Embedding 服务使用进程级 `httpx.AsyncClient`，避免每次搜索创建和销毁连接。应用关闭时由 lifespan 统一释放客户端。
- **向量索引**：迁移 `014_add_skill_embedding_hnsw` 为 `skills.embedding` 创建 HNSW（`vector_l2_ops`）部分索引，只索引非空向量，减少向量检索扫描量；同时修复历史漂移的无维度 `vector` 列（`ALTER ... TYPE vector(768)`，对正常库为空操作），并删除 001 遗留的 ivfflat 冗余索引 `idx_skills_embedding`（与 HNSW 同列并存无查询收益，只增加写入维护成本）。部署后先执行 `alembic upgrade head`；已运行过 014 的存量库需手工补 `DROP INDEX IF EXISTS idx_skills_embedding`。
- **候选集与分页**：文本和向量分支各取固定 Top 200，RRF 融合并按 Skill 去重后再计算 `total` 和切片分页，避免为了深分页扩大数据库候选查询。

模型归一化策略或模型版本发生变化时，HNSW 索引本身无需重建，但必须重新执行全量 Embedding 重建，使数据库中的向量与当前模型配置一致：

```bash
alembic upgrade head
python scripts/reindex_embeddings.py
```

### 7.7 中文查询的英文召回

混合搜索遇到中文查询时，会通过配置的 OpenAI 兼容模型生成简短英文翻译，并将英文文本候选和英文查询向量候选追加到原有中文文本/向量候选中，最后统一使用 RRF 融合和去重。英文查询以及 `text`、`semantic` 模式不触发翻译。

```mermaid
flowchart LR
    A[中文 hybrid 查询] --> B[中文文本/向量召回]
    A --> C[翻译模型]
    C -->|成功| D[英文文本/向量召回]
    C -->|失败或未配置| E[仅保留中文候选]
    B --> F[RRF 融合去重分页]
    D --> F
    E --> F
```

翻译结果缓存 10 分钟，最多 256 条；翻译失败、模型超时或返回格式异常时不阻断搜索。该分支会增加一次模型请求和最多两次数据库候选查询，首次中文查询延迟可能上升，后续命中缓存则不再请求翻译模型。需要配置 `model.base_url`、`model.api_key` 和 `model.name`；未配置 API 凭据时自动关闭该能力。

## 8. 并发与一致性

### 8.1 索引任务互斥

`reindex_all`、`reindex_skill` 与 `embed_missing` 都调用 `pg_try_advisory_lock`：

| 场景                      | 行为                                            |
| ----------------------- | --------------------------------------------- |
| 全量任务已运行，再启动全量任务         | 新任务立即失败，CLI 退出 `1`                            |
| 全量或增量任务已运行，再启动单 Skill 任务 | 单 Skill 任务立即失败，CLI 退出 `1`                      |
| 单 Skill 任务已运行，再启动全量或增量任务 | 新任务获取锁失败，按各自的锁冲突策略退出或跳过                    |
| 增量任务已运行，再启动全量任务         | 全量任务立即失败，CLI 退出 `1`                           |
| 全量任务已运行，discover 触发增量任务 | 增量任务抛出 `LockBusyError`，调度器记录日志并跳过本轮           |
| 任务正常或异常结束               | `finally` 显式解锁；数据库会话断开时 PostgreSQL 也会自动释放会话级锁 |

这把锁只约束使用同一 key 的索引任务，不阻止 discover 或其他进程增删改 `skills` 表。

### 8.2 写入语义

每个批次按 `skill_id` 排序后逐条执行 `UPDATE`，最后统一提交。排序使多个潜在写入者以稳定顺序获取行锁，降低死锁风险。

写入同时更新：

- `embedding`：模型输出向量；
- `last_indexed_at`：同一批次共享的 UTC 时间。

读取时会同时保存 `updated_at`。写回使用 `skill_id + updated_at` 作为条件；如果记录在模型请求期间被修改或删除，UPDATE 不命中，计入 `stale_skipped`，旧文本生成的向量不会覆盖新内容。

### 8.3 尾扫能力边界

全量结束后的尾扫可以补齐执行期间新增且满足以下条件的记录：

- `embedding IS NULL`；
- `is_complete IS TRUE` 且 `is_soft_deleted IS FALSE`。

它不能修复以下情况：

- 全量批次失败但记录保留旧的非空向量；
- 全量期间文本被更新，但向量仍为非空；
- 字段未完备（`is_complete` 为 false）的新增记录；
- 在游标经过后插入且 `skill_id` 更小的记录；这类 NULL 记录需要下一轮增量任务补齐。

## 9. 统计、日志与退出码

### 9.1 统计字段

| 字段               | 含义                            | 注意事项                                  |
| ---------------- | ----------------------------- | ------------------------------------- |
| `total`          | 阶段开始时查询到的目标行数                 | 全量和尾扫结果直接相加，可能包含重复目标；并发变化时不等于最终处理数    |
| `indexed`        | UPDATE 实际命中的行数                | 不代表向量服务返回数量，也不代表唯一 Skill 数            |
| `failed_batches` | 编码、响应校验或写库抛异常的批次数             | 不记录具体 `skill_id`；失败行数另见 `failed_rows` |
| `failed_rows`    | 发生编码、响应校验或写库失败的输入行数           | 同一行跨全量和尾扫重试时可能重复计数                    |
| `skipped_empty`  | 拼接文本为空的行数                     | 全量加尾扫时同一空文本记录可能重复计数                   |
| `stale_skipped`  | 因 `updated_at` 变化或记录消失而未写入的行数 | 需要后续增量或重新执行全量任务                       |

进度中的 `processed` 当前定义为：

```text
indexed + skipped_empty
```

因此它不包含失败行和并发变更跳过行，不能被解释为实际扫描游标。

### 9.2 异常分层

| 异常位置              | 当前处理                       |
| ----------------- | -------------------------- |
| 单批模型请求失败          | 记录堆栈，批次计为失败，继续下一批          |
| 单批数据库写入失败         | 记录堆栈，批次计为失败，继续下一批          |
| 统计、读取、加锁、解锁等批次外异常 | 传播到 CLI，产生未捕获异常并由进程以非零状态结束 |
| advisory lock 冲突  | CLI 捕获并返回 `1`              |

批次失败后 keyset 游标仍会推进，因此任务会处理后续批次并在汇总中报告未覆盖行。

### 9.3 退出码

| 退出码 | 当前含义                       |
| --: | -------------------------- |
| `0` | 禁用后跳过、dry-run 成功，或全部目标处理完成 |
| `1` | 未捕获异常或致命依赖/数据库错误，或 advisory lock 冲突        |
| `3` | `--skill-id` 指定的 Skill 不存在 |
| `4` | 存在失败批次或并发变更导致的未写入记录  |

部分失败时脚本明确提示重建没有完整覆盖，并要求排查后重新执行，不再承诺 discover 一定能够补齐。

## 10. 关键实现决策

### 10.1 独立进程而非管理 API

重建时长随 Skill 数量和模型吞吐增长，独立脚本避免受反向代理、应用请求超时和 Web worker 生命周期影响，也减少对公开 API 的暴露面。

### 10.2 PostgreSQL advisory lock

advisory lock 无需新增任务锁表，并具备连接断开自动释放特性。固定 key 必须在所有索引入口保持一致；它属于代码级协议，数据库不会阻止未遵循协议的调用方。

### 10.3 批次参数传递

CLI 将校验后的参数显式传入核心函数：

```python
await reindex_all(batch_size=args.batch_size, progress_cb=print_progress)
```

CLI 和核心层都约束批次大小为 `1..1000`。该接口不再修改模块全局状态，便于同进程复用和单元测试。

### 10.4 Keyset pagination

全量、尾扫和增量阶段均使用稳定游标，不使用 OFFSET：

```sql
SELECT skill_id, name, description, content, updated_at
FROM skills
WHERE skill_id > :last_skill_id
ORDER BY skill_id
LIMIT :limit;
```

每批读取后保存最后一个 `skill_id`。这能避免前序记录删除导致 OFFSET 左移漏扫，并降低大 OFFSET 的数据库扫描成本。游标在编码前推进，因此模型请求失败、写库失败或空文本记录都不会使任务反复读取同一批。

### 10.5 乐观写入保护

读取时携带 `updated_at`，写入时增加版本条件：

```sql
UPDATE skills
SET embedding = :embedding,
    last_indexed_at = :now
WHERE skill_id = :skill_id
  AND updated_at = :read_updated_at;
```

未命中表示内容已变化或记录已删除，计入 `stale_skipped`。全量 CLI 发现 `stale_skipped > 0` 时返回 `4`，避免把未完整覆盖误报为成功。

### 10.6 响应校验与失败推进

写库前校验：

1. 响应向量数量严格等于输入文本数量；
2. 每个向量长度等于配置维度；
3. 向量元素为有限数值，不包含 `NaN` 或无穷值；
4. 空响应被视为明确失败，而不是静默跳过。

批次失败时记录 `failed_batches` 和 `failed_rows`，同时继续推进 keyset 游标，保证失败记录不会永久阻塞后续记录。全量 CLI 存在失败批次时返回 `4`。

确定性失败（`httpx.TimeoutException` 如 ReadTimeout、响应校验 `ValueError`）按批次二分递归重试：子批体量减半后可绕开 200s 超时，坏行被隔离成单行失败，避免"整批超时 → 跳过 → 下轮同样凑批再超时"的永久缺口。与体量无关的失败（服务不可达、HTTP 状态错误、写库失败）不二分，保持整批跳过、下轮补齐；单行仍失败时只计一次失败并跳过。

## 11. 测试设计

当前 `tests/test_embedding_indexer.py` 覆盖游标推进、失败和空文本批次终止、响应校验、陈旧写入保护、确定性失败二分重试与坏行隔离、批次参数以及 CLI 部分失败退出码。

