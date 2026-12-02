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
[`src/jobs/worker.py` `_run_background_tasks`](../../src/jobs/worker.py)）：

| 任务 | 实现 | 启用开关 | 职责 | 执行方式 |
|---|---|---|---|---|
| 一次性迁移 | [`migration.py`](../../src/jobs/migration.py) | 始终 | 迁移入口保留以维持启动调用契约 | 同步（一次性） |
| Skillspector 采集器 | [`detector.py`](../../src/security/detector.py) | `security.enable_audit` | 后台回填 SecurityAudit 报告 | 异步（后台常驻） |
| 定时任务链 | [`worker.py` `_start_scheduled_task_chain`](../../src/jobs/worker.py) | 始终 | 提供整条链的统一触发时刻：启动立即补跑一轮（不受 `worker.end_time` 截止），之后每天 `worker.start_time`（按 `worker.timezone` 解释）再触发 | 异步（后台常驻） |
| discover 定时调度 | [`discover_scheduler.py`](../../src/jobs/discover_scheduler.py) | `worker.discover.enabled` | 消费定时任务链触发信号，按 catalog 全量 discover | 异步（后台常驻） |
| remediation 补齐 | [`remediation_scheduler.py`](../../src/jobs/remediation_scheduler.py) | `worker.remediation.enabled` | 等待 discover 每轮结束（`round_done`）后补跑衍生字段缺口，结果单独落盘 | 异步（后台常驻） |
| license 全量重判调度 | [`license_relicensing_scheduler.py`](../../src/jobs/license_relicensing_scheduler.py) | `worker.license_relicensing.enabled` | 等待上一任务每轮结束（`round_done`；remediation 关闭时即 discover 轮结束）后全量重判 license 三态，结果单独落盘 | 异步（后台常驻） |
| LLM 复核调度 | [`audit_llm_review_scheduler.py`](../../src/jobs/audit_llm_review_scheduler.py) | `worker.audit_llm_review.enabled` | 等待链尾任务每轮结束（license → remediation → discover → 定时任务链）后立即复核，受 `worker.end_time` 截止 | 异步（后台常驻） |


## 2. 启动时序与依赖

```mermaid
flowchart TD
    A["worker 进程启动<br/>python -m src.jobs.worker"] --> A0{"security.enable_audit?"}

    A0 -->|"是"| C0["① Skillspector 采集器 · 异步<br/>后台回填 SecurityAudit 报告"]
    A0 -->|"否"| C1["跳过"]

    C0 --> M["② 一次性迁移 · 同步"]
    C1 --> M

    M --> CL["③ 定时任务链 · 异步<br/>启动立即补跑一轮（不受 end_time 截止）+ 每天 worker.start_time"]
    CL --> D0{"worker.discover.enabled?"}
    D0 -->|"是"| D["④ discover 定时调度器 · 异步<br/>等待定时任务链触发信号，每轮结束后置位 round_done"]
    D0 -->|"否"| D1["信号透传（跳过 discover）"]

    D --> R0{"worker.remediation.enabled?"}
    D1 --> R0
    R0 -->|"是"| R["⑤ remediation 补齐调度器 · 异步<br/>等上游每轮结束（round_done）后<br/>补跑衍生字段缺口"]
    R0 -->|"否"| R1["信号透传（跳过 remediation）"]

    R --> L0{"worker.license_relicensing.enabled?"}
    R1 --> L0
    L0 -->|"是"| L["⑥ license 全量重判调度器 · 异步<br/>等上游每轮结束（round_done）后<br/>全量重判 license 三态"]
    L0 -->|"否"| L1["信号透传（跳过 license 全量重判）"]

    L --> A1{"worker.audit_llm_review.enabled?"}
    L1 --> A1
    A1 -->|"是"| LL["⑦ LLM 复核调度器 · 异步<br/>等链尾任务每轮结束（round_done）后立即复核<br/>受 worker.end_time 截止"]
    A1 -->|"否"| A3["跳过 LLM 复核"]

    LL --> RUN["常驻运行"]
    A3 --> RUN
    RUN -->|"SIGTERM / SIGINT"| STOP["按与启动相反的顺序逐个停止<br/>LLM 复核 → license 全量重判 → remediation → discover → 定时任务链触发器 → 采集器<br/>→ 关闭 httpx / embedding / translation"]
```

> 说明：定时任务链触发器在启动时立即补跑一轮（重启后马上跑，不必等当天触发点），
> 这一轮**不受 `worker.end_time` 截止**；之后每天 `worker.start_time` 再触发。
> 第一个已启用任务消费该信号，每轮结束置位自己的 `round_done` 驱动下一个任务。
> 链上所有任务由 `worker.start_time` 统一触发，后续任务随上一任务结束后立即开始，
> 不再有各自的独立定时。除启动补跑轮外，整条链统一受 `worker.end_time` 截止：
> 到点后未开始的任务直接跳过，执行中的任务中止本轮并置位 `round_done`，把信号
> 传给下游。截止时刻相对当前窗口起点（最近一次 `worker.start_time`）计算：
> `end_time > start_time` 取当天 `end_time`；`end_time <= start_time` 视为跨零点
> 窗口，取次日 `end_time`（如 `22:00`→`08:00` 于次日 08:00 截止）。

关键约束：

- **空任务透传**：任一任务关闭时，上游信号原样传给下一个任务，等价于「前一个关闭
  就直接执行下一个」。discover 关闭时 remediation 直接等定时任务链触发信号；remediation
  关闭时 license 直接等 discover 每轮结束（discover 也关闭时等定时任务链触发信号）；license
  关闭时 audit 直接等链尾剩余任务。
- **每轮等待上游完成**：remediation 等 `DiscoverScheduler.round_done`；license 等
  `RemediationScheduler.round_done`（remediation 关闭时用上游透传信号）；audit
  每轮都等链尾任务的 `round_done`，消费后 clear，每次置位执行一轮 `run_once`。
- **LLM 调用全局串行**：discover 扫描分类、remediation 分类、LLM 复核、搜索翻译
  共享同一把 `asyncio.Semaphore(1)`（`src/ai/llm.py` 的 `LLM_SLOTS`），任一时刻只有
  一个 LLM 请求在途，避免 audit 复核轮次与 discover / remediation 定时轮次并发争抢 LLM
  （见 §7）。

## 3. discover 定时调度器

### 3.1 触发与循环

- **等待定时任务链触发信号**：触发器由 [`_ScheduledTaskChainTrigger`](../../src/jobs/worker.py) 提供，
  启动时立即补跑一轮（重启后当天触发点已过也马上跑，不受 `worker.end_time` 截止），
  之后每天 `worker.start_time`（按 `worker.timezone` 解释，默认北京时间）
  再触发；
- 收到信号后执行一轮 `run_discover_once()`，本轮结束（无论成功 / 异常 / 被取消）
  置位自身的 `round_done`，驱动链上下一个任务；
- （启动补跑轮除外）每轮受整条链的 `worker.end_time` 截止：到点后尚未开始则跳过本轮，执行中则以
  超时取消本轮，剩余仓库留待下一轮；`end_time <= start_time` 时截止取次日
  `end_time`（跨零点窗口）；
- 调度基于纯 asyncio：[`_loop`](../../src/jobs/discover_scheduler.py)
  每轮执行完毕后才回到 `await upstream.wait()` 等待下一次定时任务链触发信号，克隆扫描耗时
  较长时下一轮自动顺延，**不叠加执行**；
- 单轮整体异常只记录日志，不终止调度循环。

### 3.2 一轮流程

每轮 [`run_discover_once()`](../../src/jobs/discover_scheduler.py)：

1. 同步 openEuler-skills catalog + 构建全部请求（`asyncio.to_thread` 执行，
   网络挂起或 catalog 较大时不阻塞事件循环）；
2. 先同步隐藏 catalog 中已消失的仓库 / 技能（`hide_removed_catalog_repos` /
   `hide_removed_catalog_skills`），失败仅记录（清理属兜底修复，非主流程）；
3. 逐仓调用 `SkillManager.discover_configured_skill_repository`（与 CLI 相同的
   执行路径）；
4. 同步 catalog 各 platform 贡献者信息（`_sync_contributor_profiles`）；
5. 收集 skill 统计，写结果 JSON 到 `worker.result_dir`（默认 `<storage.local_path>/logs`），
   与 CLI 共用 `build_discover_result_document` / `save_discover_result_file`。

补跑衍生字段缺口（remediation）不再内联在本流程，改为 discover 每轮结束后
由独立任务 `RemediationScheduler` 触发（见 §4）。

`round_done` 在每轮结束后（无论成功 / 异常 / 被取消）set，供
remediation 调度器监听（见 §4）。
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
不影响其余任务；失败不重试，漏掉的行由下轮 discover 结束后的下轮补齐。

触发点：

- `RemediationScheduler`：等待上一任务的 `round_done`（正常为
  `DiscoverScheduler.round_done`；discover 关闭时直接是定时任务链触发信号），每轮
  触发一次 `run_remediation_and_save()`；结果单独落盘
  `remediation-<ts>.json`，不并入 discover 结果文件。每轮结束后 set 自身的
  `round_done`，供 license 全量重判与 LLM 复核（各自消费后 clear）监听（见 §5）。
- 开关：`worker.remediation.enabled`（默认开启）；关闭后不再补齐衍生字段，
  license 全量重判直接跟随 discover 每轮结束。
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
拆出为独立调度器。`LicenseRelicensingScheduler` 等待上一任务的 `round_done`
（正常为 `RemediationScheduler.round_done`；remediation 关闭时用上游透传信号，
即 `DiscoverScheduler.round_done` 或定时任务链触发信号），每轮结束后触发一次
`relicense_all()`，结果单独落盘 `license-relicensing-<ts>.json`（不并入
remediation 结果文件）。

- 开关 `worker.license_relicensing.enabled`（默认开启）；`license_check.enabled`
  仍作为 checker 可用性开关——关闭时该轮跳过。
- 触发链：定时任务链触发信号 → discover 每轮 → remediation 每轮 → license 全量重判每轮；
  remediation 关闭时退化为 discover 每轮 → license 每轮，discover 也关闭时直接
  跟随定时任务链触发信号。
- 完成信号：每轮重判结束（含开关关闭 / 锁占用跳过 / 异常）置位 `round_done`，
  供 LLM 复核每轮消费（消费后 clear）；license 关闭时该信号由上游原样透传。
- 结果落盘：`save_discover_result_file(document, file_prefix="license-relicensing")`，
  复写于 `logs/YYYYMMDD/license-relicensing-<ts>.json`。顶层 `total` /
  `checked` / `compliant` / `non_compliant` / `failed` 为两张表合计，
  `by_table.skills`（latest 行）与 `by_table.skill_versions`（各 tag 版本行）
  按表拆分同一组字段，字段口径见
  [`license_relicensing_scheduler.py`](../../src/jobs/license_relicensing_scheduler.py) 的 `BackfillStats`。
- 判定规则（声明/文件优先级、三态映射、可见性联动）见
  [`license-compliance-flag-design.md`](license-compliance-flag-design.md)。

## 6. LLM 复核调度器

由 worker 任务链在链尾任务每轮结束后触发，随上一任务结束立即执行：分批读取尚未
复核过的 SkillSpector 风险项，调用 OpenAI 兼容接口逐条判定是否真实风险，剔除误报后
重算风险分 / 等级并回写。每次触发前都等待链尾任务（license → remediation → discover
→ 定时任务链）的 `round_done`，消费后 clear；复核没有独立窗口，与其它任务一样受
`worker.end_time`（按 `worker.timezone` 解释，默认北京时间）截止：触发时若已过
截止时刻则跳过本轮，否则复核到当前窗口截止时刻（`end_time <= start_time` 时取
次日 `end_time`）。复核结果记录的 `window.start_time` 为本次复核的**实际开始
时刻**，`window.end_time` 为任务链截止时刻。只有模型显式判定
`is_vulnerability=false` 的命中所删，未出现
在模型结果里的命中原样保留。实现与约束见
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
LLM 复核，再停 license 全量重判，接着停 remediation，再停 discover，随后停任务链
定时任务链触发器与采集器，最后关闭进程级 httpx 客户端与 embedding / translation 服务
（[`src/jobs/worker.py` `_worker_main`](../../src/jobs/worker.py)）。
