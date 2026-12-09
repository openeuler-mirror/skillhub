# 语义搜索现状分析与提升方案

## 目录

- [1. 文档说明](#1-文档说明)
- [2. 现状总览](#2-现状总览)
- [3. 核心链路分析](#3-核心链路分析)
- [4. 中英文支持现状评估](#4-中英文支持现状评估)
- [5. 存在的问题与局限](#5-存在的问题与局限)
- [6. 提升方案](#6-提升方案)
- [7. 建议落地路线](#7-建议落地路线)

## 1. 文档说明

本文分析 SkillHub 语义搜索（Semantic / Hybrid 检索）的当前实现与中英文支持现状，并给出可落地的提升方案。范围覆盖：

- 文档向量生成（索引侧）与查询向量生成（检索侧）；
- pgvector 向量检索、相似度换算与去噪；
- 文本全文检索（稀疏腿）与 Reciprocal Rank Fusion 混合；
- 中文查询的英文翻译召回；
- 向量索引与 Embedding 服务的部署形态。

本文聚焦「中英文语义搜索支持」，关于索引构建（全量/增量补齐、锁、退出码）的细节见
[embedding-reindex-design.md](./embedding-reindex-design.md)，此处不再重复。

## 2. 现状总览

### 2.1 组件一览

| 模块 | 职责 |
| --- | --- |
| `deploy/embedding/app.py` | 独立 Embedding 服务，基于 sentence-transformers，暴露 `POST /v1/embeddings` |
| `src/ai/embedding.py` | 文档/查询文本拼接、Embedding HTTP 客户端、查询向量缓存 |
| `src/ai/translation.py` | 中文查询 → 英文翻译（可选召回腿），含缓存 |
| `src/indexer/search.py` | 文本检索、向量检索、RRF 融合、相似度换算、去重去噪、精确匹配置顶 |
| `src/api/routes/index.py` | `/search` 路由，模式降级、翻译触发与并行编排 |
| `src/core/config.py` | `ai.embedding_model` / `embedding_host` / `embedding_dimension` / `enable_semantic_search` 等配置 |
| 迁移 `001/009/010/014` | `zhcfg` 全文检索配置、GIN 索引、HNSW 向量索引 |

### 2.2 关键配置与模型

```yaml
ai:
  embedding_model: BAAI/bge-base-zh-v1.5   # 中文特化 BGE 模型
  embedding_host: http://localhost:8082
  embedding_dimension: 768
  enable_semantic_search: true
```

当前模型选型 **`BAAI/bge-base-zh-v1.5`**：

- 中文通用语义模型，768 维；
- 最大输入 512 token，检索指令为中文「为这个句子生成表示以用于检索相关文章：」；
- 对英文的语义判别力明显弱于 `bge-base-en` 或多语言 `bge-m3`。

### 2.3 总体架构

```mermaid
flowchart LR
    OP[运维/发现] --> IDX[embedding_indexer 增/全量构建]
    IDX --> PREP[prepare_skill_text]
    PREP --> EMB[Embedding 服务 bge-base-zh-v1.5]
    EMB --> DB[(skills.embedding + HNSW)]

    Q[GET /search] --> QE[generate_query_embedding]
    QE --> EMB
    QE --> QC[查询向量 LRU 缓存]

    Q --> TXT[中文翻译 translate_query_to_english]
    TXT --> QE

    QE --> VS[pgvector 向量检索]
    DB --> VS
    Q --> TS[文本全文检索 zhcfg]
    DB --> TS
    VS --> RRF[Reciprocal Rank Fusion]
    TS --> RRF
    RRF --> POST[去重 / 间隙截断 / 精确置顶]
    POST --> OUT[分页返回]
```

## 3. 核心链路分析

### 3.1 文档向量生成（索引侧）

[`prepare_skill_text`](../../src/ai/embedding.py) 将 `name`、`description`、`content` 按空格拼接，
截断到 `MAX_EMBEDDING_TEXT_CHARS = 8000` 字符：

```text
name + " " + description + " " + content
```

文档向量**不添加**检索指令前缀，直接送入 Embedding 服务。索引侧由
`src/jobs/remediation/embedding_indexer.py` 分批编码并写回 `skills.embedding` + `last_indexed_at`。

### 3.2 查询向量生成（检索侧）

[`prepare_search_query`](../../src/ai/embedding.py) 为查询追加 BGE 检索指令。指令为**固定的中文 BGE 指令**，不区分查询语言：

```text
为这个句子生成表示以用于检索相关文章：{query}
```

[`generate_query_embedding`](../../src/ai/embedding.py) 对去除首尾空白后的查询做进程内 LRU 缓存
（TTL 300s，上限 256 条）。缓存 key 是去除首尾空白后的查询串，指令固定，两者一一对应，缓存不会串扰。

### 3.3 向量检索

[`_vector_search`](../../src/indexer/search.py) 通过 pgvector 的 `<->` 算子计算 L2 距离：

```sql
SELECT ..., embedding <-> CAST(:embedding AS vector) AS distance
FROM skills
WHERE embedding IS NOT NULL AND is_complete IS TRUE AND is_soft_deleted IS FALSE
ORDER BY distance ASC
LIMIT :limit OFFSET :offset
```

向量索引为迁移 `014` 创建的 HNSW（`vector_l2_ops`）部分索引，只索引非空向量。
除 `embedding IS NOT NULL` / `is_complete` / `is_soft_deleted` 外，`_vector_search` 还会按
category / platform / tags / security_level 动态追加筛选条件（与全文检索一致）。

### 3.4 相似度换算与去噪

Embedding 服务以 `normalize_embeddings=True` 输出 L2 归一化向量，故 L2 距离与余弦相似度精确对应：

```text
similarity = 1 - (distance² / 2)
```

对候选集依次应用四层后处理：

1. **地板过滤**：`_vector_search` 内部 `min_similarity = 0.35`，只排除完全不相关的垃圾结果
   （真正的去噪由相对差距截断负责）；
2. **镜像副本去重** `_dedupe_skill_results`：按「同名 + 同描述」合并跨仓库镜像副本
   （同一 skill 在组织的多个仓库各有一份），保留版本号最高的一条作为代表；
   skills 表 `skill_id` 唯一，按 skill_id 去重实为空操作，故改用此口径；
3. **相对差距截断** `_truncate_by_relative_gap`：在相似度断崖（gap ≥ 0.01）处切掉噪声尾，
   `min_keep=3` 兜底、`max_keep=15` 封顶；语义模式作用于去重+置顶后，混合模式让向量腿在 RRF 融合前各自截断；
4. **精确匹配置顶** `_pin_exact_matches`：name 完全一致/前缀匹配强制置顶，不受 `sort_by` 影响，
   显式排序后再次置顶，避免被下载量/时间排序稀释。

> 阈值（0.35 / 0.01 / 3 / 15）均为经验值，当前无离线评测支撑自动校准。

### 3.5 混合检索与 RRF

`hybrid` 模式同时执行文本与向量两路，各取 Top 200，经 `reciprocal_rank_fusion`（k=60）融合后去重分页。
中文查询额外触发翻译，追加英文文本/向量两条召回腿：

```python
ranked_lists = [中文文本腿, 中文向量腿]
if translated_query:    ranked_lists.append(英文文本腿)
if translated_embedding: ranked_lists.append(英文向量腿)
combined = reciprocal_rank_fusion(*ranked_lists)
```

各向量腿在融合前先做相对差距截断；融合后对合并结果做镜像去重 + 精确匹配置顶，再分页返回。

### 3.6 文本全文检索（稀疏腿）

[`_text_search`](../../src/indexer/search.py) 使用 `plainto_tsquery('zhcfg', query)` + `ts_rank` 排序。
检索文本默认 `scope=summary`（name + description），`scope=full` 才拼接 content。
name 命中加权：name 单独 `ts_rank × 3` + 整段文本 `ts_rank × 1`，另加 name 字面量命中
（完全一致=3 / 前缀=2 / 包含=1）× 10；匹配谓词兜底 `name/description ILIKE %query%`：

```sql
to_tsvector('zhcfg', search_text) @@ plainto_tsquery('zhcfg', :query)
OR name ILIKE '%query%'
OR description ILIKE '%query%'
```

关键背景：`zhcfg` 由迁移 `001` 定义为 `pg_catalog.simple` 的拷贝
（`ALTER MAPPING FOR asciiword, word WITH unaccent, simple`）。**没有引入中文分词器**（无 zhparser / pg_jieba），因此：

- 中文连续文本不被切词，`to_tsvector` 把整段中文视为单个 token，`tsquery` 匹配基本失效，实际召回主要靠 `ILIKE`；
- 英文通过 `simple` 词典只做小写 + 去重音，无词干提取与停用词，召回粗放。

### 3.7 中文查询的英文翻译

[`translate_query_to_english`](../../src/ai/translation.py) 仅在**查询含中文且为 hybrid 模式**时触发，
通过 `src.ai.llm.chat_completion`（与 skill 分类共享）调用 OpenAI 兼容模型把中文查询译成英文，
再据英文查询生成英文文本/向量召回腿。要点：

- 结果缓存 600s / 256 条；
- 翻译超时（路由侧 `TRANSLATE_TIMEOUT_SECONDS = 2.0`）或失败时静默跳腿，不阻塞主结果；
- 依赖 `model.base_url` / `model.api_key`（平铺字段或 `model.providers` 当前 provider 解析），未配置则自动关闭；
- 路由侧与查询向量生成并行发起（`asyncio.gather`），两者耗时取最大而非相加；
- 方向是**单向中→英**，英文查询不触发翻译。

### 3.8 显式排序（sort_by / sort_period）

`/search` 支持 `sort_by ∈ relevance|updated_at|download_count`（默认 `relevance`）与
`sort_period ∈ week|month`（仅 `download_count` 生效，聚合 `download_history` 周期内下载量）。
显式排序时改为「先取无分页候选集 → 镜像去重 → 排序 → 再次精确置顶 → 分页」
（与列表端点口径一致），避免相关度分页与显式排序互相干扰。

## 4. 中英文支持现状评估

| 维度 | 中文 | 英文 |
| --- | --- | --- |
| 语义（向量） | 优——中文特化模型 + 中文指令 | 可用但偏弱——中文特化模型 + 中文指令（未按语言切换），英文语义判别弱 |
| 全文（稀疏） | 弱——zhcfg 无分词，实际靠 ILIKE 兜底 | 一般——simple 词典，无词干/停用词 |
| 跨语言召回 | hybrid 下中→英翻译增强 | 无英→中反向翻译 |

结论：**中文是一等公民，英文是二等支持。** 模型选型、查询指令、翻译方向三个环节均向中文倾斜。
英文检索在三路上都有降级（弱语义、粗全文、无反向翻译），对于英文 skill（如 `spack-develop-skill`、
大量英文 README 类 skill）的召回不利。

## 5. 存在的问题与局限

1. **模型单一且中文特化**：`bge-base-zh-v1.5` 英文语义判别力弱，无法覆盖中英均衡检索。
2. **中文 FTS 无分词**：`zhcfg` 基于 `simple`，中文 `to_tsvector` 不切词，稀疏腿对中文基本失效；
   英文也无词干/停用词。
3. **长文本截断与模型窗口不匹配**：客户端按 8000 字符截断，但 `bge-base-zh-v1.5` 最大输入仅 512 token，
   超过窗口的内容被模型静默截断，文档尾部信息丢失，且 8000 字符远超窗口造成传输浪费。
4. **去噪/阈值为经验值**：0.35 地板、0.01 断崖、min_keep/max_keep 无离线评测校准，模型或公式切换后无自动校验。
5. **跨语言单向**：只有中→英，缺英→中反向翻译。
6. **查询缓存进程内隔离**：5min/256 只存在于单 API 进程，多副本不共享、重启失效，冷启动重复调用模型。
7. **缺评估与监控**：无离线召回评测集、无 embedding 距离分布/模型延迟面板，无法量化「优化」真实收益。

## 6. 提升方案

按「收益 / 成本 / 风险」分档；P0 为可立即落地的小改动，P1+ 需要数据迁移与重新索引。

### P0 — 低风险快赢（无需迁移）

| 方案 | 说明 | 成本 |
| --- | --- | --- |
| 英文检索指令切换 | 待办：按查询语言切换 BGE 指令（英文查询用 `Represent this sentence for searching relevant passages: `，见 3.2） | 极小 |
| 文档截断对齐模型窗口 | 把 8000 字符上限，收敛为与 512 token 窗口匹配的长度（约 500~1000 字符，具体按语言 token 化校准），避免无效传输与静默截断 | 小 |
| 英→中反向翻译腿 | 对称复用现有翻译链路，为英文查询补中文召回腿（仅 hybrid） | 小 |

### P1 — 模型升级（需迁移 + 全量重索引）

| 方案 | 收益 | 风险/成本 |
| --- | --- | --- |
| 换 `BAAI/bge-m3` | 中英均衡、多语言、8192 token 长上下文、1024 维，一站式解决模型单语 + 长文本两个问题 | 维度 768→1024，需 `ALTER` 列 + 重建 HNSW + 全量重索引 |
| 中英双模型路由 | 中文走 zh 模型、英文走 en 模型，各自最优 | 双模型部署成本、维度需一致、路由复杂度高，不推荐首步 |

> 注意：换模型或维度后必须执行 `alembic upgrade head` + `python scripts/reindex_embeddings.py`，
> 并重新校准相似度阈值。

### P2 — 全文检索增强（需扩展 + 重建索引）

| 方案 | 说明 |
| --- | --- |
| 引入 zhparser / pg_jieba | 重建 `zhcfg` 支持中文分词，让稀疏腿对中文真正生效，替换 ILIKE 兜底 |
| 英文独立配置 | 为英文文档建 `english` 检索配置（词干 + 停用词），或在 zhcfg 中区分 asciiword 映射到 english 词干词典 |
| 重建 GIN 索引 | 迁移 `009/010` 的索引表达式需随配置重建 |

### P3 — 评估与可观测（持续建设）

| 方案 | 说明 |
| --- | --- |
| 离线评测集 | 维护 query → golden skill 标注集，模型/公式/翻译变更前跑召回指标（Hit@k、MRR） |
| 距离分布监控 | 输出 embedding 距离/similarity 分布，验证去噪阈值的断崖假设 |
| 模型与翻译延迟监控 | 监控 Embedding 服务 P99、翻译 leg 命中率/失败率 |

### P4 — 长文本多向量（进阶，可选）

| 方案 | 说明 |
| --- | --- |
| 分块 + late fusion | 对长 content 分块各自编码，检索时多向量 max-pooling 或 RRF 合并，突破单窗口限制 |
| 或直接用 bge-m3 长上下文 | 若已升级 bge-m3（8192 token），P4 优先级大幅降低 |

## 7. 建议落地路线

1. **先做 P0**：先落地「查询指令按语言切换」（英文查询用英文指令）；再做「截断对齐模型窗口」与「英→中翻译腿」，零迁移、低风险、立竿见影。
2. **再评估 P1**：若英文 skill 占比高、检索质量是核心诉求，升级 `bge-m3` 是性价比最高的一步，
   一并解决单语 + 长文本；配一次全量重索引与阈值校准。
3. **按需 P2**：若稀疏腿中文召回是瓶颈，再引入分词器（需评估 PG 扩展可用性与索引重建成本）。
4. **始终叠加 P3**：任何模型/公式变更都以离线评测 + 距离分布监控兜底，避免盲调阈值。