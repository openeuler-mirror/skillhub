import os
import re
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings


class PostgresConfig(BaseSettings):
    host: str = "localhost"
    port: int = 5432
    user: str = ""
    password: str = ""
    db: str = ""
    sslmode: str = "disable"

    @property
    def url(self) -> str:
        return f"postgresql+asyncpg://{self.user}:{self.password}@{self.host}:{self.port}/{self.db}"

    @property
    def sync_url(self) -> str:
        # Keep the synchronous driver explicit. SQLAlchemy's default PostgreSQL
        # driver can vary across major releases; this project installs psycopg2.
        return (
            f"postgresql+psycopg2://{self.user}:{self.password}@{self.host}:{self.port}/{self.db}"
        )


class StorageConfig(BaseSettings):
    type: str = "local"
    local_path: str = "/opt/wittyhub"
    github_token: str = ""


class ModelProviderConfig(BaseModel):
    """单个 LLM provider 的连接配置（OpenAI 兼容 /chat/completions 接口）。"""

    name: str = ""
    base_url: str = ""
    api_key: str = ""
    timeout: float = 60


class ModelConfig(BaseSettings):
    # 平铺字段即"当前生效"的模型配置；配置了 provider 时由 resolve()
    # 用 providers 中对应条目填充。
    name: str = ""
    base_url: str = ""
    api_key: str = ""
    timeout: float = 60
    # 当前选用的 provider（providers 的 key）；为空则直接使用上方平铺字段
    provider: str = ""
    providers: dict[str, ModelProviderConfig] = Field(default_factory=dict)

    def resolve(self) -> "ModelConfig":
        """返回当前生效 provider 的模型配置。

        provider 为空时原样返回（兼容只写平铺字段的旧配置）；provider
        指向 providers 中不存在的 key 时直接报错，避免静默回退到错误的
        模型/凭据。
        """
        if not self.provider:
            return self
        entry = self.providers.get(self.provider)
        if entry is None:
            available = ", ".join(sorted(self.providers)) or "<none>"
            raise ValueError(
                f"unknown model.provider {self.provider!r}, available: {available}"
            )
        return self.model_copy(
            update={
                "name": entry.name,
                "base_url": entry.base_url,
                "api_key": entry.api_key,
                "timeout": entry.timeout,
            }
        )


class CrawlerConfig(BaseSettings):
    github_token: str = ""
    atomgit_token: str = ""
    github_username: str = "git"
    max_tags_per_repo: int = 5


class SkillRepoEntry(BaseSettings):
    url: str
    branch: str | None = None


class SecurityConfig(BaseSettings):
    # Skillspector (Jenkins-based scanner)
    enable_audit: bool = False
    skillspector_jenkins_url: str = ""  # env: SECURITY__SKILLSPECTOR_JENKINS_URL
    skillspector_jenkins_user: str = ""  # env: SECURITY__SKILLSPECTOR_JENKINS_USER
    skillspector_jenkins_token: str = ""  # env: SECURITY__SKILLSPECTOR_JENKINS_TOKEN
    # 同步扫描等待 Jenkins 构建结束的超时（秒），默认 600（10 分钟）
    skillspector_timeout: float = 600.0  # env: SECURITY__SKILLSPECTOR_TIMEOUT
    # Jenkins 部署参数（skillspector 容器入口读取注入为 JENKINS_* 环境变量；
    # 后端仅解析 config.yaml，不消费这些字段）
    skillspector_jenkins_http_port: int = 8083
    skillspector_jenkins_num_executors: int = 10
    skillspector_jenkins_quiet_period: int = 5
    skillspector_repository_root: str = "/opt/wittyhub/skill-repositories"
    # 大模型复核参数（skillspector 容器入口读取后注入为
    # SKILLSPECTOR_* / OPENAI_* 环境变量；后端仅解析 config.yaml，不消费这些字段）
    skillspector_llm_nodes: str = "meta_analyzer"
    skillspector_model: str = ""
    skillspector_base_url: str = ""
    skillspector_api_key: str = ""
    skillspector_text_only: bool = True
    skillspector_rule_scope: bool = True
    skillspector_window_lines: int = 20
    skillspector_window_header_lines: int = 40
    skillspector_rpm: int = 1000
    skillspector_tpm: int = 80000
    skillspector_max_output_tokens: int = 4096
    skillspector_disable_thinking: bool = True
    skillspector_log_level: str = "INFO"
    skillspector_max_concurrency: int = 4
    skillspector_batch_timeout: int = 300
    skillspector_llm_timeout: int = 90
    skillspector_llm_budget_seconds: int = 540


class AppConfig(BaseSettings):
    cors_origins: list[str] = Field(default_factory=lambda: ["*"])
    admin_api_token: str = ""


class DiscoverSchedulerConfig(BaseModel):
    """后台 discover 任务配置。

    任务链的第一个任务，由统一时钟（``worker.start_time``）触发，每轮扫描
    仓库并落库，含扫描内的 license 增量判定。

    ``platforms`` 限制本轮扫描的 catalog 平台渠道（``personal`` /
    ``community`` / ``enterprise`` 的子集）；``None`` 或空列表表示不限制，
    扫描全部渠道。轻量测试 worker 时可用
    ``WORKER__DISCOVER__PLATFORMS=personal`` 只跑 personal，避免全量拉取。
    """
    enabled: bool = True
    platforms: list[str] | None = None
    # 单库增量落库的分块大小：扫描 latest skill / tag 版本时，每扫满 N 条就
    # commit 一次。这样即使整库扫描被 worker.end_time 取消，已提交的部分也能
    # 落在库里，下一轮靠 category/security 缓存续扫而不是从头重扫。
    # 可通过环境变量 WORKER__DISCOVER__SKILL_BATCH_SIZE 覆盖。
    skill_batch_size: int = 25


class RemediationSchedulerConfig(BaseModel):
    """后台 remediation 补齐任务配置。

    跟随上游任务（discover）每轮结束触发，对存量行补齐衍生字段；
    discover关闭时退化为跟随统一时钟（``worker.start_time``）触发。
    """
    enabled: bool = True


class LicenseRelicensingConfig(BaseModel):
    """后台 license 全量重判任务配置。

    跟随上游任务（remediation，未启用时为 discover）每轮结束触发；上游均
    关闭时退化为跟随统一时钟（``worker.start_time``）触发。对 skills /
    skill_versions 全部行重新判定 license 三态，让历史结论随准入清单刷新。
    成本较高（全量 git 物化 / 远程拉取），默认开启。
    """

    enabled: bool = True


class AuditLLMReviewConfig(BaseModel):
    """后台 LLM 复核任务配置。

    在 license 全量重判后触发；license 关闭时退化为跟随统一时钟
    （``worker.start_time``）触发。任务本身没有独立的时间窗口，跟随上游
    任务结束后立即开始，最多执行到 ``worker.end_time``。分批对已入库但尚未
    复核的 SkillSpector 风险项做误报判定，结果回写 security_audits 与
    skills/skill_versions。
    """

    enabled: bool = False
    # OpenAI 兼容接口。model/base_url/api_key 留空时复用 model.providers
    # 当前 provider（默认 siliconflow / Qwen3.5-4B），避免与主模型配置重复；
    # 需要为复核单独指定模型时再用 WORKER__AUDIT_LLM_REVIEW__* 覆盖。
    model: str = ""
    base_url: str = ""
    api_key: str = ""
    timeout: float = 90.0
    # 同一时刻最多并发的 LLM 请求数；硅基流动免费档实测可用并发约 3-4
    concurrency: int = 3
    # 单次请求最多送多少条命中；单轮 pass 单条审计最多复核多少条。
    # 一轮 pass 扫完后若窗口未结束且仍有剩余，会立即开始下一轮，
    # 因此队列空闲时单条审计当晚可连续推进多个批次（0 = 不限）。
    max_findings_per_call: int = 10
    max_findings_per_audit: int = 200
    # 复核上下文：本地 repo 缓存 -> 远端 raw -> 现有 snippet。
    # window 模式对小文件送全文，大文件按命中位置取窗口行。
    context_mode: Literal["snippet", "window", "full"] = "window"
    window_lines: int = 40
    window_header_lines: int = 40
    window_max_ranges: int = 24
    window_gap: int = 3
    full_file_max_bytes: int = 64 * 1024
    max_file_bytes: int = 512 * 1024
    max_context_chars: int = 60_000
    repo_cache_root: str = "/opt/wittyhub/skill-repositories"
    git_timeout: float = 20.0
    # 远端 raw 拉取（本地缓存缺失时）；失败/超时回退 snippet，不影响审计状态
    remote_fetch_enabled: bool = True
    remote_fetch_timeout: float = 15.0
    remote_fetch_max_bytes: int = 512 * 1024
    remote_fetch_max_files_per_audit: int = 40
    github_token: str = ""
    gitcode_token: str = ""
    gitlab_token: str = ""
    gitee_token: str = ""
    context_cache_max_bytes: int = 64 * 1024 * 1024
    max_output_tokens: int = 2048
    # 置信度门槛：模型确认命中但 confidence 低于该值时按上游口径丢弃；
    # 0 表示关闭，所有确认为真的命中都保留
    min_confidence: float = 0.6
    # 误报删除门槛：模型判定 is_vulnerability=false 但 confidence 低于该值时
    # 不删除、保留命中；HIGH/CRITICAL 使用更严格的 *_high 值。
    # 0 表示关闭该门槛（仅按模型结论删除）。
    min_false_positive_confidence: float = 0.85
    min_false_positive_confidence_high: float = 0.9
    # 单条审计复核失败的最大重试轮次（跨天累计），超过后不再自动重试
    max_attempts: int = 3
    # 客户端限流（与硅基流动免费档 1000 RPM / 80000 TPM 对齐；0 = 不限流）
    rpm: int = 1000
    tpm: int = 80000
    # 单次 LLM 调用耗时超过该值（秒）记为慢调用并打 warning；0 = 关闭
    slow_llm_seconds: float = 30.0
    # 客户端限流单次等待超过该值（秒）打 warning；0 = 关闭
    rate_limit_slow_wait_seconds: float = 30.0


class WorkerConfig(BaseModel):
    """worker 顺序任务链配置。

    所有任务共用 ``start_time`` / ``end_time`` / ``timezone``：``start_time``
    是任务链统一触发时刻，``end_time`` 是整条任务链的截止时刻（到点后不再
    开始新一轮/中止执行中的一轮）；每轮按 discover → remediation →
    license_relicensing → audit_llm_review 顺序执行，后续任务随上一任务结束
    后立即开始。某个任务 ``enabled=false`` 时直接跳过并执行下一个任务。
    """

    # 任务链统一触发时刻（HH:MM），按 timezone 解释；
    # 可用 WORKER__START_TIME / WORKER__END_TIME / WORKER__TIMEZONE 覆盖
    start_time: str = "00:00"
    # 整条任务链的截止时刻（HH:MM）：所有任务都不得越过该时刻
    end_time: str = "08:00"
    timezone: str = "Asia/Shanghai"
    # 结果输出（所有任务共用）：留空则用 storage.local_path/logs；
    # 各任务以不同文件名前缀写入同一目录
    result_dir: str = ""
    # 结果文件保留天数：按日期目录统一清理，0 表示不限制
    result_keep_days: int = 30
    discover: DiscoverSchedulerConfig = Field(default_factory=DiscoverSchedulerConfig)
    remediation: RemediationSchedulerConfig = Field(
        default_factory=RemediationSchedulerConfig
    )
    license_relicensing: LicenseRelicensingConfig = Field(
        default_factory=LicenseRelicensingConfig
    )
    audit_llm_review: AuditLLMReviewConfig = Field(
        default_factory=AuditLLMReviewConfig
    )


class LicenseGateConfig(BaseModel):
    """license 判定参数与准入清单。

    判定引擎与 openeuler-jenkins 门禁同源，但本平台只做三态标记、不删除。
    准入清单由 compliance SIG 维护，列出每个 license 的 oeApproved /
    lowRisk / black 属性；清单未收录的 license 默认判为 unknown（写 0）。
    """

    # 清单远端地址（AtomGit raw，无需鉴权）；本地缓存过期时回源拉取
    access_list_url: str = (
        "https://api.atomgit.com/api/v5/repos/openeuler/compliance/raw/"
        "doc/rule/Licenses_Access_List.yaml?ref=master"
    )
    # 清单本地缓存路径；空则使用 <storage.local_path>/license/Licenses_Access_List.yaml
    access_list_cache: str = ""
    # 缓存有效期（小时）；过期后优先回源，失败时降级使用过期缓存
    access_list_ttl_hours: int = 24
    # 远端拉取超时（秒）
    access_list_timeout: float = 30.0
    # 准入清单未收录、但允许分发的许可（不覆盖 black 判定）
    extra_allow: list[str] = Field(
        default_factory=lambda: [
            "CANN-2.0",
            "SUL-1.0",
            "FSL-1.1-Apache-2.0",
            "Convex-CPL",
            "CC-BY-3.0-US",
        ]
    )
    # 仅当 SKILL.md 声明无法解析（描述性占位）时是否回退到 LICENSE 文件；
    # 可解析的声明始终优先（声明优先原则，见 gate_engine.scan）。
    prefer_file: bool = True


class LicenseRepoConfig(BaseModel):
    """仓库文件树来源与远端拉取参数。

    优先级：``skill_repos.local_path`` 的本地 clone -> 远程缓存目录 ->
    按需浅克隆。discover 会为配置的仓库维护本地 clone，正常情况下从本地
    git 对象库物化 license 文件，不会触发完整远端 clone；本地文件树不可用
    时才使用这里的缓存/拉取配置。
    """

    # 远程缓存根目录；空则使用 <storage.local_path>/license-repos
    remote_cache_root: str = ""
    # 远程缓存有效期（天）；过期后重新拉取
    remote_cache_ttl_days: int = 7
    # 本地 clone 缺失时是否允许远端浅克隆（关闭后只使用本地/已有缓存）
    remote_fetch: bool = True
    # 单次 git 命令超时（秒）；超时按仓库不可用处理（该行保持原值）
    git_timeout: float = 60.0


class LicenseCheckConfig(BaseModel):
    """discover 扫描内的 license 增量判定配置。

    增量判定在扫描新入库/内容变化的 skill 时执行，写回：
    - ``license``：具体 license 类型（归一化 SPDX 表达式）；
    - ``license_compliant``：三态 1/0/NULL（失败保持原值）。

    ``license`` 仅作元数据记录；
    ``license_compliant`` 为三态标记，其中 0（不合规）通过 ``is_complete`` 联动
    使 skill 从列表/搜索/统计口径隐藏；
    """

    # 是否启用 license 增量判定；关闭后 discover 不写 license / license_compliant，
    # 两列均保留数据库已有值
    enabled: bool = True
    gate: LicenseGateConfig = Field(default_factory=LicenseGateConfig)
    repo: LicenseRepoConfig = Field(default_factory=LicenseRepoConfig)


class LoggingConfig(BaseSettings):
    level: str = "INFO"
    format: str = "json"
    # 日志时间展示时区；未配置时默认北京时间
    timezone: str = "Asia/Shanghai"
    # api.log 轮转：单文件上限（字节）与保留份数；max_bytes=0 表示不轮转
    max_bytes: int = 100 * 1024 * 1024
    backup_count: int = 5


class AIConfig(BaseSettings):
    embedding_model: str = "BAAI/bge-base-zh-v1.5"
    embedding_host: str = "http://localhost:8082"
    embedding_dimension: int = 768
    enable_semantic_search: bool = True


class Settings(BaseSettings):
    postgres: PostgresConfig = Field(default_factory=PostgresConfig)
    storage: StorageConfig = Field(default_factory=StorageConfig)
    model: ModelConfig = Field(default_factory=ModelConfig)
    crawler: CrawlerConfig = Field(default_factory=CrawlerConfig)
    security: SecurityConfig = Field(default_factory=SecurityConfig)
    app: AppConfig = Field(default_factory=AppConfig)
    worker: WorkerConfig = Field(default_factory=WorkerConfig)
    license_check: LicenseCheckConfig = Field(default_factory=LicenseCheckConfig)
    logging: LoggingConfig = Field(default_factory=LoggingConfig)
    ai: AIConfig = Field(default_factory=AIConfig)
    openeuler_repos: list[SkillRepoEntry] = Field(default_factory=list)
    personal_repos: list[SkillRepoEntry] = Field(default_factory=list)
    enterprise_repos: list[SkillRepoEntry] = Field(default_factory=list)

    @classmethod
    def from_yaml(cls, path: str | Path) -> "Settings":
        path = Path(path)
        data: dict[str, Any] = {}
        if path.exists():
            with open(path) as f:
                data = yaml.safe_load(f) or {}
        _apply_env_overrides(data)
        worker_data = data.get("worker", {}) or {}

        return cls(
            postgres=PostgresConfig(**data.get("postgres", {})),
            storage=StorageConfig(**data.get("storage", {})),
            model=ModelConfig(**data.get("model", {})).resolve(),
            crawler=CrawlerConfig(**data.get("crawler", {})),
            security=SecurityConfig(**data.get("security", {})),
            app=AppConfig(**data.get("app", {})),
            worker=WorkerConfig(
                start_time=str(worker_data.get("start_time", "00:00")),
                end_time=str(worker_data.get("end_time", "08:00")),
                timezone=str(worker_data.get("timezone", "Asia/Shanghai")),
                result_dir=str(worker_data.get("result_dir", "")),
                result_keep_days=int(worker_data.get("result_keep_days", 30)),
                discover=DiscoverSchedulerConfig(**worker_data.get("discover", {})),
                remediation=RemediationSchedulerConfig(
                    **worker_data.get("remediation", {})
                ),
                license_relicensing=LicenseRelicensingConfig(
                    **worker_data.get("license_relicensing", {})
                ),
                audit_llm_review=AuditLLMReviewConfig(
                    **worker_data.get("audit_llm_review", {})
                ),
            ),
            license_check=LicenseCheckConfig(**data.get("license_check", {})),
            logging=LoggingConfig(**data.get("logging", {})),
            ai=AIConfig(**data.get("ai", {})),
            openeuler_repos=data.get("openeuler_repos", []) or [],
            personal_repos=data.get("personal_repos", []) or [],
            enterprise_repos=data.get("enterprise_repos", []) or [],
        )


def _apply_env_overrides(data: dict[str, Any]) -> None:
    """把 ``A__B__C=value`` 形式的环境变量写入嵌套配置字典。

    例如 ``WORKER__DISCOVER__ENABLED=true`` 写入
    ``data["worker"]["discover"]["enabled"]``；``POSTGRES__PASSWORD`` 这类
    两段变量仍写入顶层段，语义与之前一致。
    """
    for key, value in os.environ.items():
        if "__" not in key:
            continue
        parts = [part.strip().lower() for part in key.split("__")]
        if not all(parts):
            continue
        section_data = data
        for part in parts[:-1]:
            child = section_data.get(part)
            if not isinstance(child, dict):
                child = {}
                section_data[part] = child
            section_data = child
        leaf = parts[-1]
        if leaf == "platforms":
            section_data[leaf] = _parse_env_list_value(value)
        else:
            section_data[leaf] = _parse_env_value(value, key=leaf)


_HHMM_PATTERN = re.compile(r"^\d{1,2}:\d{2}$")

# 需要始终按字符串保留的字段：凭据类值（token / api_key / password / secret）
# 一旦是纯数字、true/false/null 等，yaml.safe_load 会转成非字符串类型，
# 导致下游把 key 当数字或 None 使用。
_SENSITIVE_KEY_SUFFIXES = ("_token", "_key", "_password", "_secret")
_SENSITIVE_KEY_NAMES = {"token", "key", "secret", "password", "api_key"}


def _parse_env_value(value: str, key: str = "") -> Any:
    if value == "":
        return ""
    # 形如 "2:00" 的值在 YAML 1.1 里会被解析成六十进制整数（120），
    # 会让调度器的 HH:MM 解析失败；时间类配置一律保留字符串。
    if _HHMM_PATTERN.fullmatch(value.strip()):
        return value
    # 凭据类字段强制按字符串保留，避免被 safe_load 解析成 int/bool/None。
    lowered = key.strip().lower()
    if lowered.endswith(_SENSITIVE_KEY_SUFFIXES) or lowered in _SENSITIVE_KEY_NAMES:
        return value
    try:
        return yaml.safe_load(value)
    except yaml.YAMLError:
        return value


def _parse_env_list_value(value: str) -> list[str]:
    """把 ``WORKER__DISCOVER__PLATFORMS`` 环境变量解析成字符串列表。

    兼容逗号分隔（``personal,community``）与 YAML 列表（``[personal, community]``）
    两种写法；空字符串返回空列表。
    """
    if value == "":
        return []
    try:
        parsed = yaml.safe_load(value)
    except yaml.YAMLError:
        parsed = value
    if isinstance(parsed, list):
        return [str(item).strip() for item in parsed if str(item).strip()]
    if isinstance(parsed, str):
        return [part.strip() for part in parsed.split(",") if part.strip()]
    return [str(parsed).strip()] if str(parsed).strip() else []


@lru_cache
def get_settings() -> Settings:
    default_config_path = Path(__file__).resolve().parents[2] / "config.yaml"
    config_path = os.environ.get("WITTYHUB_CONFIG", str(default_config_path))
    return Settings.from_yaml(config_path)
