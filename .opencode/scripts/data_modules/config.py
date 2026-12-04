#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Data Modules - 配置文件

API 配置通过环境变量读取（支持 .env 文件）：
- EMBED_BASE_URL, EMBED_MODEL, EMBED_API_KEY
- RERANK_BASE_URL, RERANK_MODEL, RERANK_API_KEY
"""

import os
from pathlib import Path
from dataclasses import dataclass, field
from typing import Optional

from runtime_compat import normalize_windows_path

from .context_weights import TEMPLATE_WEIGHTS_DYNAMIC_DEFAULT

from project_locator import _get_user_config_root


def _parse_dotenv_value(raw: str) -> str:
    """把 `.env` 一行里 `=` 右侧的原文解析成真正的值。

    需要处理三种 dotenv 生态里常见、而本项目原先不支持的写法：

    1. **引号包裹**：`KEY="sk-abc"` / `KEY='sk-abc'`。
       原实现原样保留引号，于是 `api_client.py` 拼出的请求头变成
       `Authorization: Bearer "sk-abc"`，服务端 401。报错只说鉴权失败，
       不会提示"你的 .env 多了两个引号"——排查成本很高。
       本项目自己生成的 `.env.example` 不带引号，但用户常从教程复制、
       或被编辑器插件自动加引号（值含空格/`#` 时尤其常见）。

    2. **行内注释**：`KEY=value  # 说明`。原实现把注释拼进了值。

    3. 引号**内部**的 `#` 是值的一部分（如 `pass#word`），不能当注释切。

    引号不配对时按原样返回（多半是值本身含引号，不该瞎剥）。
    """
    value = raw.strip()

    # 引号包裹：成对的单/双引号才剥，剥完保留内部的一切（含 `#`）
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        quote = value[0]
        inner = value[1:-1]
        # 双引号内允许转义引号；单引号按字面处理（与 dotenv 语义一致）
        if quote == '"':
            inner = inner.replace('\\"', '"').replace("\\\\", "\\")
        return inner

    # 未被引号包裹：`#` 起行内注释，但要求 `#` 前是空白——
    # 否则 `URL=https://x/y#frag` 里的片段标识会被误切。
    for idx, ch in enumerate(value):
        if ch == "#" and idx > 0 and value[idx - 1] in (" ", "\t"):
            value = value[:idx]
            break

    return value.strip()


def _load_dotenv_file(env_path: Path, *, override: bool = False) -> bool:
    if not env_path.exists():
        return False
    try:
        with open(env_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    key, _, value = line.partition("=")
                    key = key.strip()
                    value = _parse_dotenv_value(value)
                    if not key:
                        continue
                    # 默认不覆盖已有环境变量（保持“显式 > .env”优先级）
                    if override or key not in os.environ:
                        os.environ[key] = value
        return True
    except Exception:
        return False



def _load_dotenv():
    """
    加载 .env 文件（best-effort）。

    约定：
    - 项目级 `.env`（当前工作目录下）优先；
    - 全局 `.env` 作为兜底：`~/.opencode/webnovel-writer/.env`（优先）或 `~/.claude/webnovel-writer/.env`（向后兼容）
    """
    # 1) 当前目录（常见：用户从项目根目录执行）
    _load_dotenv_file(Path.cwd() / ".env", override=False)

    # 2) 用户级全局（常见：skills/agents 全局安装，API key 放这里最省心）
    global_env = _get_user_config_root() / "webnovel-writer" / ".env"
    _load_dotenv_file(global_env, override=False)


def _load_project_dotenv(project_root: Path) -> None:
    """
    加载某个项目根目录下的 `.env`（best-effort）。
    注意：不覆盖已存在环境变量，避免意外串台。
    """
    try:
        _load_dotenv_file(Path(project_root) / ".env", override=False)
    except Exception:
        return

_load_dotenv()


def _default_context_template_weights_dynamic() -> dict[str, dict[str, dict[str, float]]]:
    return {
        stage: {
            template: dict(weights)
            for template, weights in templates.items()
        }
        for stage, templates in TEMPLATE_WEIGHTS_DYNAMIC_DEFAULT.items()
    }


def _env_int(name: str, default: int) -> int:
    """读正整数环境变量；缺失/非法/<=0 一律回落默认值（不抛异常）。

    环境变量是配置的逃生口，不该因为写错一个值让整个 CLI 启动失败。
    """
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        value = int(str(raw).strip())
    except ValueError:
        return default
    return value if value >= 1 else default


@dataclass
class DataModulesConfig:
    """数据模块配置"""

    # ================= 项目路径 =================
    project_root: Path = field(default_factory=lambda: Path.cwd())

    @property
    def webnovel_dir(self) -> Path:
        return self.project_root / ".webnovel"

    @property
    def state_file(self) -> Path:
        return self.webnovel_dir / "state.json"

    @property
    def scratchpad_file(self) -> Path:
        return self.webnovel_dir / "memory_scratchpad.json"

    @property
    def index_db(self) -> Path:
        return self.webnovel_dir / "index.db"

    # v5.1 引入: alias_index_file 已废弃，别名存储在 index.db aliases 表

    @property
    def chapters_dir(self) -> Path:
        return self.project_root / "正文"

    @property
    def settings_dir(self) -> Path:
        return self.project_root / "设定集"

    @property
    def outline_dir(self) -> Path:
        return self.project_root / "大纲"

    @property
    def story_system_dir(self) -> Path:
        return self.project_root / ".story-system"

    @property
    def story_system_chapters_dir(self) -> Path:
        return self.story_system_dir / "chapters"

    @property
    def story_system_master_json(self) -> Path:
        return self.story_system_dir / "MASTER_SETTING.json"

    @property
    def story_system_anti_patterns_json(self) -> Path:
        return self.story_system_dir / "anti_patterns.json"


    # ================= Embedding API 配置 =================
    embed_api_type: str = "openai"
    embed_base_url: str = field(default_factory=lambda: os.getenv("EMBED_BASE_URL", "https://api-inference.modelscope.cn/v1"))
    embed_model: str = field(default_factory=lambda: os.getenv("EMBED_MODEL", "Qwen/Qwen3-Embedding-8B"))
    embed_api_key: str = field(default_factory=lambda: os.getenv("EMBED_API_KEY", ""))

    @property
    def embed_url(self) -> str:
        return self.embed_base_url

    # ================= Rerank API 配置 =================
    rerank_api_type: str = "openai"
    rerank_base_url: str = field(default_factory=lambda: os.getenv("RERANK_BASE_URL", "https://api.jina.ai/v1"))
    rerank_model: str = field(default_factory=lambda: os.getenv("RERANK_MODEL", "jina-reranker-v3"))
    rerank_api_key: str = field(default_factory=lambda: os.getenv("RERANK_API_KEY", ""))

    @property
    def rerank_url(self) -> str:
        return self.rerank_base_url

    # ================= 并发配置 =================
    embed_concurrency: int = 64
    rerank_concurrency: int = 32
    embed_batch_size: int = 64

    # ================= 超时配置 =================
    cold_start_timeout: int = 300
    normal_timeout: int = 180

    # ================= 重试配置 =================
    api_max_retries: int = 3  # 最大重试次数
    api_retry_delay: float = 1.0  # 初始重试延迟（秒），使用指数退避

    # ================= 检索配置 =================
    vector_top_k: int = 30
    bm25_top_k: int = 20
    rerank_top_n: int = 10
    rrf_k: int = 60

    vector_full_scan_max_vectors: int = 500
    vector_prefilter_bm25_candidates: int = 200
    vector_prefilter_recent_candidates: int = 200

    # ================= Graph-RAG 配置 =================
    graph_rag_enabled: bool = False
    graph_rag_expand_hops: int = 1
    graph_rag_max_expanded_entities: int = 30
    graph_rag_candidate_limit: int = 150
    graph_rag_boost_same_entity: float = 0.2
    graph_rag_boost_related_entity: float = 0.1
    graph_rag_boost_recency: float = 0.05

    relationship_graph_from_index_enabled: bool = True

    # ================= 实体提取配置 =================
    extraction_confidence_high: float = 0.8
    extraction_confidence_medium: float = 0.5

    # ================= 列表截断限制 =================
    max_disambiguation_warnings: int = 500
    max_disambiguation_pending: int = 1000
    max_state_changes: int = 2000

    context_recent_summaries_window: int = 3
    context_recent_meta_window: int = 3
    context_alerts_slice: int = 10
    context_max_appearing_characters: int = 10
    context_max_urgent_foreshadowing: int = 5
    context_story_skeleton_interval: int = 20
    context_story_skeleton_max_samples: int = 5
    context_story_skeleton_snippet_chars: int = 400
    context_extra_section_budget: int = 800
    context_ranker_enabled: bool = True
    context_ranker_recency_weight: float = 0.7
    context_ranker_frequency_weight: float = 0.3
    context_ranker_hook_bonus: float = 0.2
    context_ranker_length_bonus_cap: float = 0.2
    context_ranker_alert_critical_keywords: tuple[str, ...] = (
        "冲突",
        "矛盾",
        "critical",
        "break",
        "违规",
        "断裂",
    )
    context_ranker_debug: bool = False
    context_reader_signal_enabled: bool = True
    context_reader_signal_recent_limit: int = 5
    context_reader_signal_window_chapters: int = 20
    context_reader_signal_review_window: int = 5
    context_reader_signal_include_debt: bool = False
    context_genre_profile_enabled: bool = True
    context_genre_profile_max_refs: int = 8
    # 上下文各段的**字符预算总额**（0 = 不裁剪，保持旧行为）。
    # 按 `TEMPLATE_WEIGHTS` 的权重切分到 core/scene/global 等段。
    # 为什么按字符而不是 token：本仓库没有分词依赖（`_count_chapter_words`
    # 同样以 len() 计），中文里二者近似线性。此前权重只做 `>0` 门控，
    # 对 payload 体积零影响 —— 「token 预算」是装饰。
    context_section_char_budget: int = 24000
    # 多采样评审：同一章调用 reviewer 的次数。**默认 1 = 现状不变**。
    # 开启后（>=2）由 skill 侧并行调用 N 次，再用
    # `review_schema.merge_review_samples()` 做多数合并、
    # `compute_review_divergence()` 记录分歧度。
    # 为什么默认关闭：审查成本随 N 线性上升，而"多采样轻度一致"并不等于
    # 正确（When LLMs Agree, Are They Right?）——是否值得由作者判断。
    review_samples: int = field(default_factory=lambda: _env_int("WEBNOVEL_REVIEW_SAMPLES", 1))
    context_genre_profile_fallback: str = "shuangwen"
    context_writing_guidance_enabled: bool = True
    context_writing_guidance_max_items: int = 6
    context_writing_guidance_low_score_threshold: float = 75.0
    context_writing_guidance_hook_diversify: bool = True
    context_methodology_enabled: bool = True
    context_methodology_genre_whitelist: tuple[str, ...] = ("*",)
    context_methodology_label: str = "digital-serial-v1"
    context_writing_checklist_enabled: bool = True
    context_writing_checklist_min_items: int = 3
    context_writing_checklist_max_items: int = 6
    context_writing_checklist_default_weight: float = 1.0
    context_writing_score_persist_enabled: bool = True
    context_writing_score_include_reader_trend: bool = True
    context_writing_score_trend_window: int = 10
    context_rag_assist_enabled: bool = True
    context_rag_assist_top_k: int = 4
    context_rag_assist_min_outline_chars: int = 40
    context_rag_assist_max_query_chars: int = 120
    context_dynamic_budget_enabled: bool = True
    context_dynamic_budget_early_chapter: int = 30
    context_dynamic_budget_late_chapter: int = 120
    context_dynamic_budget_early_core_bonus: float = 0.08
    context_dynamic_budget_early_scene_bonus: float = 0.04
    context_dynamic_budget_late_global_bonus: float = 0.08
    context_dynamic_budget_late_scene_penalty: float = 0.06
    context_template_weights_dynamic: dict[str, dict[str, dict[str, float]]] = field(
        default_factory=_default_context_template_weights_dynamic
    )
    context_genre_profile_support_composite: bool = True
    context_genre_profile_max_genres: int = 2
    context_genre_profile_separators: tuple[str, ...] = (
        "+",
        "/",
        "|",
        ",",
        "，",
        "、",
    )
    context_use_memory_orchestrator: bool = False
    memory_orchestrator_max_items: int = 30
    memory_orchestrator_recent_changes_limit: int = 10
    memory_orchestrator_source_window: int = 20
    memory_compactor_enabled: bool = True
    memory_compactor_threshold: int = 500

    export_recent_changes_slice: int = 20
    export_disambiguation_slice: int = 20

    # ================= 查询默认限制 =================
    query_recent_chapters_limit: int = 10
    query_scenes_by_location_limit: int = 20
    query_entity_appearances_limit: int = 50
    query_recent_appearances_limit: int = 20

    # ================= 伏笔紧急度 =================
    foreshadowing_urgency_pending_high: int = 100
    foreshadowing_urgency_pending_medium: int = 50
    foreshadowing_urgency_target_proximity: int = 5
    foreshadowing_urgency_score_high: int = 100
    foreshadowing_urgency_score_medium: int = 60
    foreshadowing_urgency_score_target: int = 80
    foreshadowing_urgency_score_low: int = 20
    foreshadowing_urgency_threshold_show: int = 60

    foreshadowing_tier_weight_core: float = 3.0
    foreshadowing_tier_weight_sub: float = 2.0
    foreshadowing_tier_weight_decor: float = 1.0

    # ================= 角色活跃度 =================
    character_absence_warning: int = 30
    character_absence_critical: int = 100
    character_candidates_limit: int = 800

    # ================= Strand Weave 节奏 =================
    strand_quest_max_consecutive: int = 5
    strand_fire_max_gap: int = 10
    strand_constellation_max_gap: int = 15

    strand_quest_ratio_min: int = 55
    strand_quest_ratio_max: int = 65
    strand_fire_ratio_min: int = 20
    strand_fire_ratio_max: int = 30
    strand_constellation_ratio_min: int = 10
    strand_constellation_ratio_max: int = 20

    # ================= 爽点节奏 =================
    pacing_segment_size: int = 100
    pacing_words_per_point_excellent: int = 1000
    pacing_words_per_point_good: int = 1500
    pacing_words_per_point_acceptable: int = 2000

    # ================= RAG 存储 =================
    @property
    def rag_db(self) -> Path:
        return self.webnovel_dir / "rag.db"

    @property
    def vector_db(self) -> Path:
        return self.webnovel_dir / "vectors.db"

    def ensure_dirs(self):
        self.webnovel_dir.mkdir(parents=True, exist_ok=True)

    @classmethod
    def from_project_root(cls, project_root: str | Path) -> "DataModulesConfig":
        """从项目根构造配置。

        空值必须显式拒绝：`normalize_windows_path("")` 返回 `Path("")`，而
        Python 的 `Path("")` 恒等于 `Path(".")`——**当前工作目录**。环境变量
        留空（`export WEBNOVEL_PROJECT_ROOT=`）、配置项留空、CLI 传空串都会
        走到这里；若静默接受，后续所有读写都作用在 CWD 上，而作者以为在操作
        自己的书。这类"写错书"比报错难发现得多。
        """
        if project_root is None or not str(project_root).strip():
            raise ValueError(
                "项目根路径为空。请通过 --project-root 指定书项目根目录，"
                "或设置 WEBNOVEL_PROJECT_ROOT 环境变量（不能为空串）。"
            )
        root = normalize_windows_path(project_root).expanduser().resolve()
        # 在构造配置前加载项目级 `.env`，以确保 EMBED_*/RERANK_* 等字段可生效
        _load_project_dotenv(root)
        return cls(project_root=root)


_default_config: Optional[DataModulesConfig] = None


def get_config(project_root: Optional[Path] = None) -> DataModulesConfig:
    global _default_config
    if project_root is not None:
        return DataModulesConfig.from_project_root(project_root)
    if _default_config is None:
        # 默认不要盲目以 CWD 作为 project_root（很容易写到错误目录）。
        # 使用统一的 project_locator 自动探测：
        # - 支持 WEBNOVEL_PROJECT_ROOT
        # - 支持 `.opencode/.webnovel-current-project` 指针文件
        # - 支持从当前目录/父目录寻找 `.webnovel/state.json`
        from project_locator import resolve_project_root

        root = resolve_project_root()
        _default_config = DataModulesConfig.from_project_root(root)
    return _default_config


def set_project_root(project_root: str | Path):
    global _default_config
    _default_config = DataModulesConfig.from_project_root(project_root)
