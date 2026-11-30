# Worker 后台任务

本文档描述独立 worker 进程承载的全部常驻后台任务：启动时序、各任务职责与关键约束。
- discover 流程本身见[`skillcrawler-discover-design.md`](skillcrawler-discover-design.md)。
- 安全审计（Skillspector 采集器 / LLM 复核）见[`security-audit-feature-spec.md`](security-audit-feature-spec.md)。
- license 判定（三态语义、可见性联动、增量判定与全量重判）见[`license-compliance-flag-design.md`](license-compliance-flag-design.md)。

## 1. 定位
独立 worker 进程（单副本 Deployment），让 API 变成无状态、可多副本的纯 Web 服务。  
入口：`python -m src.jobs.worker`  
worker日志：落在 `<storage.local_path>/logs/worker.log`  

任务清单（编排见
[`src/jobs/worker.py` `_run_background_tasks`](../../src/jobs/worker.py#L93-L182)）：

| 任务 | 实现 | 启用开关 | 职责 | 执行方式 |
|---|---|---|---|---|
| 一次性迁移 | [`migration.py`](../../src/jobs/migration.py) | 始终 | gitcode.com → atomgit.com：DB 字段 + 磁盘缓存目录改名，幂等，先于 discover | 同步（一次性） |
| Skillspector 采集器 | [`detector.py`](../../src/security/detector.py) | `security.enable_audit` | 后台回填 SecurityAudit 报告 | 异步（后台常驻） |
| discover 定时调度 | [`discover_scheduler.py`](../../src/jobs/discover_scheduler.py) | `discover_scheduler.enabled` | 启动即跑一轮 + 每天固定时刻全量 discover | 异步（后台常驻） |
| remediation 补齐 | [`remediation_scheduler.py`](../../src/jobs/remediation_scheduler.py) | 跟随 `discover_scheduler.enabled` | discover 每轮结束后补跑衍生字段缺口，结果单独落盘 | 异步（后台常驻） |
| license 全量重判调度 | [`license_relicensing_scheduler.py`](../../src/jobs/license_relicensing_scheduler.py) | `license_relicensing.enabled` | remediation 每轮结束后全量重判 license 三态，结果单独落盘 | 异步（后台常驻） |
| LLM 复核调度 | [`audit_llm_review_scheduler.py`](../../src/jobs/audit_llm_review_scheduler.py) | `audit_llm_review.enabled` | 每天窗口内对 SkillSpector 风险项做 LLM 误报复核 | 异步（后台常驻） |


## 2. 启动时序与依赖

```mermaid
flowchart TD
    A["worker 进程启动<br/>python -m src.jobs.worker"] --> A0{"security.enable_audit?"}

    A0 -->|"是"| C0["① Skillspector 采集器 · 异步<br/>后台回填 SecurityAudit 报告"]
    A0 -->|"否"| C1["跳过"]

    C0 --> M["② 一次性迁移 · 同步<br/>gitcode.com → atomgit.com<br/>（DB 字段替换 + 磁盘缓存目录改名，幂等）"]
    C1 --> M

    M --> D0{"discover_scheduler.enabled?"}
    D0 -->|"是"| D["③ discover 定时调度器 · 异步<br/>启动即跑一轮 + 每天定时<br/>每轮结束后通知后续任务"]
    D0 -->|"否"| D1["跳过 discover"]

    D --> R0{"discover 已启动?"}
    D1 --> R0
    R0 -->|"是"| R["④ remediation 补齐调度器 · 异步<br/>等 discover 每轮结束（round_done）后<br/>补跑衍生字段缺口"]
    R0 -->|"否"| R1["跳过 remediation"]

    R --> L0{"license_relicensing.enabled<br/>且 remediation 已启动?"}
    R1 --> L0
    L0 -->|"是"| L["⑤ license 全量重判调度器 · 异步<br/>等 remediation 每轮结束（round_done）后<br/>全量重判 license 三态"]
    L0 -->|"否"| L1["跳过 license 全量重判"]

    L --> A1{"audit_llm_review.enabled?"}
    L1 --> A1
    A1 -->|"是"| A2["等待 remediation 首轮完成<br/>（remediation 启用时）"]
    A2 --> LL["⑥ LLM 审核调度器 · 异步<br/>每天窗口内对 SkillSpector 风险项<br/>做 LLM 误报复核"]
    A1 -->|"否"| A3["跳过 LLM 审核"]

    LL --> RUN["常驻运行"]
    A3 --> RUN
    RUN -->|"SIGTERM / SIGINT"| STOP["按与启动相反的顺序逐个停止<br/>LLM 审核 → license 全量重判 → remediation → discover → 采集器<br/>→ 关闭 httpx / embedding / translation"]
```

> 说明：「首轮」指某个调度器启动后立即执行的第一次完整执行。「discover 首轮」即 discover 定时调度器启动后立刻执行的那一轮全量扫描，其结束置位 `first_round_done`；「remediation 首轮」即 remediation 补齐调度器启动后执行的第一次补齐，其结束置位自身的 `first_round_done`，作为 LLM 审核启动的前置信号。
  
`_run_background_tasks` 按以下顺序启动；单任务异常只记录日志不中断后续步骤，
`CancelledError` 直接向上抛出，以便正常退出：

1. Skillspector 采集器（`security.enable_audit` 时）；
2. 一次性迁移 `run_migration()`；
3. discover 定时调度 `start_discover_scheduler()`（`discover_scheduler.enabled` 时）；
4. remediation 补齐 `start_remediation_scheduler()`（discover 已启动时，跟随其开关）；
5. license 全量重判 `start_license_relicensing_scheduler()`（`license_relicensing.enabled` 且 remediation 已启动时）；
6. LLM 复核 `start_audit_llm_review_scheduler()`（`audit_llm_review.enabled` 时）。

关键约束：

- **remediation 首轮补齐先于 LLM 复核启动**：LLM 复核等待
  `RemediationScheduler.first_round_done`（remediation 首轮结束即 set，无论成功 /
  异常 / 被取消），确保 discover 首轮扫描与衍生字段补齐都完成后才开始复核，不并发
  执行 discover 首轮与补齐任务。
- **license 全量重判跟随 remediation 每轮结束**：license 全量重判调度器监听
  `RemediationScheduler.round_done`（remediation 每轮结束即 set，无论成功 /
  异常），每轮 remediation 结束后全量重判一次 license 三态；开关
  `license_relicensing.enabled`（默认开启）。
- **migration 先于 discover**：保证扫描前 gitcode 旧地址已归一为 atomgit。
- **LLM 调用全局串行**：discover 扫描分类、remediation 分类、LLM 复核、搜索翻译
  共享同一把 `asyncio.Semaphore(1)`（`src/ai/llm.py` 的 `LLM_SLOTS`），任一时刻只有
  一个 LLM 请求在途，避免 audit 窗口与 discover / remediation 定时轮次并发争抢 LLM
  （见 §7）。

## 3. discover 定时调度器

### 3.1 触发与循环

- **服务启动立即执行一轮**（自愈：重启后当天触发点已过也不必等下个周期）；
- **每天固定时刻**（`discover_scheduler.start_time`，按 `discover_scheduler.timezone`
  解释，默认北京时间）再触发；
- 调度基于纯 asyncio：[`_loop`](../../src/jobs/discover_scheduler.py#L93-L128)
  每轮 `run_discover_once()` 执行完毕后才用 `next_daily` 计算下一个触发点并
  `sleep`，克隆扫描耗时较长时下一轮自动顺延，**不叠加执行**；
- 单轮整体异常只记录日志，不终止调度循环。

### 3.2 一轮流程

每轮 [`run_discover_once()`](../../src/jobs/discover_scheduler.py#L130-L299)：

1. 同步 openEuler-skills catalog + 构建全部请求（`asyncio.to_thread` 执行，
   网络挂起或 catalog 较大时不阻塞事件循环）；
2. 先同步隐藏 catalog 中已消失的仓库 / 技能（`hide_removed_catalog_repos` /
   `hide_removed_catalog_skills`），失败仅记录（清理属自愈，非主流程）；
3. 逐仓调用 `SkillManager.discover_configured_skill_repository`（与 CLI 相同的
   执行路径）；
4. 同步 catalog 各 platform 贡献者信息（`_sync_contributor_profiles`）；
5. 收集 skill 统计，写结果 JSON 到 `result_dir`（默认 `<storage.local_path>/logs`），
   与 CLI 共用 `build_discover_result_document` / `save_discover_result_file`。

补跑衍生字段缺口（remediation）不再内联在本流程，改为 discover 每轮结束后
由独立任务 `RemediationScheduler` 触发（见 §4）。

`first_round_done` 事件在 discover 首轮（无论成功 / 异常 / 被取消）结束后 set；
`round_done` 在每轮结束后 set，供 remediation 调度器监听（见 §4）。

## 4. 补跑（remediation）

衍生字段缺口（skill 触发失败、LLM 超时、写库中断导致内容未变也不重扫时，
缺口不会自行消失）由
[`src/jobs/remediation/__init__.py` `run_remediations()`](../../src/jobs/remediation/__init__.py)
统一补跑，按 orphan_cleanup → security → category → embedding 顺序执行
四类任务（顺序为固定执行顺序；各任务互不影响）：

- **orphan_cleanup**：`skill_repo_id` 悬空的孤儿 skill / skill_version 清理，修复
  仓库删除时外键 CASCADE 未生效留下的残留，在衍生字段补齐前先行执行；
- **security**：`risk_score` 缺口 → 重提 Jenkins 检测，评分由采集器异步回填；
- **category**：`category` 缺口 → 分类器补跑；
- **embedding**：`embedding` 缺口 → 向量补建（只处理字段完备 is_complete 且未下架的存量行）。

各任务自持 `pg_advisory_lock` 互斥（embedding 的锁另与全量重建脚本
`scripts/reindex_embeddings.py` 互斥）；单任务锁被占用或失败只记入该任务统计，
不影响其余任务；失败不重试，漏掉的行由下轮 discover 结束后的补齐自愈。

触发点：

- `RemediationScheduler`：监听 `DiscoverScheduler.round_done`，discover 每轮
  结束后触发一次 `run_remediation_and_save()`；结果单独落盘
  `remediation-<ts>.json`，不并入 discover 结果文件。其首轮结束后 set 自身的
  `first_round_done`，供 LLM 审核调度器等待；每轮结束后 set 自身的
  `round_done`，供 license 全量重判调度器监听（见 §5）。
- CLI（skillcrawler）本次不跑 remediation，独立命令留待后续复用
  `run_remediation_and_save()`。

### 4.1 结果落盘与统计口径

每轮补齐结果由 `run_remediation_and_save()` 单独落盘为 `remediation-<ts>.json`
（含 `started_at` / `finished_at` 及四个任务统计，各任务字段内嵌 `<key>_note`
说明）。四个任务各自的统计口径如下（实现见
[`src/jobs/remediation/__init__.py`](../../src/jobs/remediation/__init__.py)）：

| 任务 | 正常执行输出 | 跳过/异常输出 |
|---|---|---|
| `orphan_cleanup` | `{"orphan_skills_deleted": N}`（删除的孤儿 skill 数） | 无锁 / 无开关，始终执行；异常由任务级兜底记 `{"error":"..."}` |
| `security` | `SecurityBackfillStats.as_dict()`：`total` / `triggered` / `failed` / `skipped` | 锁占用 → `{"skipped":"..."}`；检测关闭 / skillspector 不可用 → 完整 `as_dict()`（`skipped` 字段为原因） |
| `category` | `BackfillStats.as_dict()`：`total` / `filled` / `unclassified` / `failed` / `skipped`（见 [`category.py`](../../src/jobs/remediation/category.py)） | 锁占用 → `{"skipped":"..."}`；分类器不可用 → 完整 `as_dict()`（`skipped` 字段为原因） |
| `embedding` | `ReindexStats.as_dict()`：`total` / `indexed` / `failed_batches` / `failed_rows` / `skipped_empty` / `stale_skipped`（见 [`src/jobs/remediation/embedding_indexer.py`](../../src/jobs/remediation/embedding_indexer.py)） | 锁占用 / 语义搜索未启用 → `{"skipped":"..."}` |

只有「锁占用」（security / category / embedding 三个任务）以及
「embedding 语义搜索未启用」返回裸 `{"skipped":"..."}`；
security / category 的能力不可用返回带 `skipped` 字段的完整统计对象，
orphan_cleanup 无锁、无开关，始终执行。任务级兜底异常（四个任务通用）输出
`{"error":"remediation task failed"}`。单任务锁被占用或失败只记录在该任务的统计
里，不影响其余任务执行。

## 5. license 全量重判调度器

license 全量重判（[`src/jobs/license_relicensing_scheduler.py`](../../src/jobs/license_relicensing_scheduler.py)
的 `relicense_all`）对 skills / skill_versions 全部行重新判定 license 三态，成本
较高（全量 git 物化 / 远程拉取），不适合随 discover 每轮内联，因此从 remediation
拆出为独立调度器。`LicenseRelicensingScheduler` 监听
`RemediationScheduler.round_done`，remediation 每轮结束后触发一次
`relicense_all()`，结果单独落盘 `license-relicensing-<ts>.json`（不并入
remediation 结果文件）。

- 开关 `license_relicensing.enabled`（默认开启）；`license_check.enabled`
  仍作为 checker 可用性开关——关闭时该轮跳过。
- 触发链：discover 每轮 → remediation 每轮 → license 全量重判每轮；与 audit
  （监听 remediation 首轮 + 每日窗口）不同，license 全量重判跟随 remediation
  每轮结束，因此每轮 discover 都触发一次重判。
- 结果落盘：`save_discover_result_file(document, file_prefix="license-relicensing")`，
  复写于 `logs/YYYYMMDD/license-relicensing-<ts>.json`。顶层 `total` /
  `checked` / `compliant` / `non_compliant` / `failed` 为两张表合计，
  `by_table.skills`（latest 行）与 `by_table.skill_versions`（各 tag 版本行）
  按表拆分同一组字段，字段口径见
  [`license_relicensing_scheduler.py`](../../src/jobs/license_relicensing_scheduler.py) 的 `BackfillStats`。
- 判定规则（声明/文件优先级、三态映射、可见性联动）见
  [`license-compliance-flag-design.md`](license-compliance-flag-design.md)。

## 6. LLM 复核调度器

每天 `audit_llm_review.start_time` ~ `end_time` 窗口内，分批读取尚未复核过的
SkillSpector 风险项，调用 OpenAI 兼容接口逐条判定是否真实风险，剔除误报后重算
风险分 / 等级并回写。只有模型显式判定 `is_vulnerability=false` 的命中所删，
未出现在模型结果里的命中原样保留。实现与约束见
[`src/jobs/audit_llm_review_scheduler.py`](../../src/jobs/audit_llm_review_scheduler.py)。

## 7. LLM 并发互斥

discover 扫描分类、remediation 分类、LLM 复核（以及搜索翻译）都会调用 LLM。为避免
多个常驻任务并发调用 LLM（provider 侧限流、本地资源与成本都更可控），这些调用共享
同一把进程级 `asyncio.Semaphore(1)`——[`src/ai/llm.py` `LLM_SLOTS`](../../src/ai/llm.py#L35)，
任一时刻只有一个 LLM 请求在途：

- 异步 [`chat_completion`](../../src/ai/llm.py)（LLM 复核、搜索翻译）在函数内部
  `async with LLM_SLOTS` 包住 HTTP 调用；
- 同步 `chat_completion_sync`（分类器，运行在 `asyncio.to_thread` 线程池里）无法在
  函数内使用 asyncio 锁，改在调用方包住 `to_thread`：discover 扫描的
  [`SkillScanner._classify_skill_category`](../../src/skills/skill_scanner.py) 与
  remediation 的 [`category.py` `_classify_rows`](../../src/jobs/remediation/category.py)
  都在 `to_thread(classifier.classify)` 外 `async with LLM_SLOTS`。

`Semaphore(1)` 为全局串行；如需放开并发，改为 `Semaphore(N)` 即可（audit 内部并发
同样受此上限约束）。

## 8. 停机

worker 收到 `SIGTERM` / `SIGINT` 后，按照与启动相反的顺序逐个停止这些任务：先停
LLM 复核，再停 license 全量重判，接着停 remediation，再停 discover，最后停采集器，
随后关闭进程级 httpx 客户端与 embedding / translation 服务
（[`src/jobs/worker.py` `_worker_main`](../../src/jobs/worker.py#L185-L213)）。