"""配置加载、动态密钥脱敏与带完整堆栈的日志初始化模块。"""
from __future__ import annotations

import os
import re
import sys
import tomllib
import traceback
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv
from loguru import logger

_REGISTERED_SECRETS: set[str] = set()


@dataclass(slots=True)
class Settings:
    project_root: Path
    vault_root: Path
    video_dir_name: str
    article_dir_name: str
    text_dir_name: str

    vext_exe: Path
    vext_python: Path
    cover_script: Path
    twitter_exe: Path
    ego_server_name: str

    proxy_override: str
    request_timeout_s: int

    llm_api_key: str
    llm_base_url: str
    llm_model: str
    llm_thinking_mode: str  # "deepseek" | "openai_effort" | "qianfan_enable" | "qianfan_disable" | "off"
    llm_reasoning_effort: str  # "" | "none" | "low" | "medium" | "high" | "xhigh" | "max"
    llm_use_proxy: str  # "system" | "off" | 自定义代理 URL
    video_thinking: bool
    article_thinking: bool
    text_thinking: bool
    long_timeline_chars: int
    llm_max_retries: int

    long_video_minutes: int
    long_video_mb: int
    pre_download_timeout_s: int

    feishu_app_id: str
    feishu_app_secret: str
    backfill_hours: int

    twitter_auth_token: str
    twitter_ct0: str

    # --- 向下兼容旧字段名 ---
    @property
    def deepseek_api_key(self) -> str:
        return self.llm_api_key

    @property
    def deepseek_base_url(self) -> str:
        return self.llm_base_url

    @property
    def deepseek_model(self) -> str:
        return self.llm_model

    @property
    def proxy(self) -> str:
        return self.proxy_override

    @property
    def data_dir(self) -> Path:
        return self.project_root / "data"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "state.db"

    @property
    def lock_path(self) -> Path:
        return self.data_dir / "daemon.lock"

    @property
    def tmp_dir(self) -> Path:
        return self.project_root / "tmp_work"

    @property
    def log_dir(self) -> Path:
        return self.project_root / "logs"

    @property
    def long_video_config(self) -> Path:
        return self.project_root / "config" / "vext_long_video.toml"

    def secret_values(self) -> list[str]:
        return [
            v
            for v in (
                self.llm_api_key,
                self.feishu_app_secret,
                self.twitter_auth_token,
                self.twitter_ct0,
            )
            if v and len(v) >= 6
        ]

    def category_dir(self, content_type: str) -> Path:
        mapping = {
            "video": self.video_dir_name,
            "article": self.article_dir_name,
            "text": self.text_dir_name,
        }
        if content_type not in mapping:
            raise ValueError(f"未知的笔记形态: {content_type}")
        return self.vault_root / mapping[content_type]


def register_log_secrets(*values: str) -> None:
    """注册需要动态脱敏的真实密钥字面量。"""
    for val in values:
        cleaned = (val or "").strip()
        if len(cleaned) >= 6:
            _REGISTERED_SECRETS.add(cleaned)


def clear_log_secrets() -> None:
    """清空动态注册密钥（主要用于单元测试隔离）。"""
    _REGISTERED_SECRETS.clear()


def sanitize_log_text(text: str) -> str:
    """脱敏日志中的多平台 API Key、Cookie、已加载密钥与 URL 临时签名参数。"""
    if not text:
        return text

    for secret in sorted(_REGISTERED_SECRETS, key=len, reverse=True):
        if secret in text:
            text = text.replace(secret, "***REDACTED***")

    # OpenAI / DeepSeek / 中转站 sk-...
    text = re.sub(r"sk-[A-Za-z0-9_-]{8,}", "sk-***REDACTED***", text)
    # Google AI Studio / Gemini AIza...
    text = re.sub(r"AIza[0-9A-Za-z_-]{16,}", "AIza***REDACTED***", text)
    # 百度千帆 bce-v3/...
    text = re.sub(r"bce-v3/[A-Za-z0-9/_-]{12,}", "bce-v3/***REDACTED***", text)
    # 常见键值对形态的凭据 / Cookie（auth_token、ct0、app_secret、api_key、Bearer）
    text = re.sub(
        r"(?i)\b(auth_token|ct0|app_secret|api_key|x-api-key)\s*([=:])\s*([^\s;,&'\"\n]{6,})",
        r"\1\2***REDACTED***",
        text,
    )
    text = re.sub(
        r"(?i)\b(Bearer\s+)([A-Za-z0-9._-]{12,})",
        r"\1***REDACTED***",
        text,
    )
    # URL 临时查询签名参数
    text = re.sub(r"(https?://[^\s?\]\)\'\"]+)\?[^\s\]\)\'\"]+", r"\1?[query_redacted]", text)
    return text


def _format_sanitized_exception(exc_info) -> str:
    if exc_info is None:
        return ""
    exc_type, exc_val, exc_tb = exc_info
    if exc_type is None:
        return ""
    raw_tb = "".join(traceback.format_exception(exc_type, exc_val, exc_tb)).rstrip()
    if not raw_tb:
        return ""
    return "\n" + sanitize_log_text(raw_tb)


def configure_logging(log_dir: Path, *, secrets: list[str] | None = None) -> None:
    """初始化控制台与本地轮转文件日志，完整输出脱敏后的消息与异常堆栈。"""
    if secrets:
        register_log_secrets(*secrets)

    log_dir.mkdir(parents=True, exist_ok=True)
    logger.remove()

    def _fmt(record: dict) -> str:
        record["extra"]["safe_msg"] = sanitize_log_text(str(record["message"]))
        record["extra"]["safe_exc"] = _format_sanitized_exception(record.get("exception"))
        return "{time:YYYY-MM-DD HH:mm:ss} | {level:<7} | {name}:{function}:{line} | {extra[safe_msg]}{extra[safe_exc]}\n"

    if sys.stderr is not None:
        logger.add(sys.stderr, level="INFO", format=_fmt, colorize=False)
    logger.add(
        str(log_dir / "daemon.log"),
        level="INFO",
        rotation="10 MB",
        retention="14 days",
        encoding="utf-8",
        format=_fmt,
    )


def _normalize_thinking_mode(raw: str, base_url: str) -> str:
    val = (raw or "").strip().lower()
    if val in {"deepseek", "on", "true", "enabled"}:
        return "deepseek"
    if val in {"openai_effort", "effort", "openai", "gemini"}:
        return "openai_effort"
    if val in {"qianfan_enable", "enable_thinking"}:
        return "qianfan_enable"
    if val in {"qianfan_disable"}:
        return "qianfan_disable"
    if val in {"off", "none", "false", "disabled"}:
        return "off"
    # 未显式指定时：仅对 DeepSeek 官方域名默认启用 deepseek thinking，其余默认标准 openai_effort（不塞多余字段）
    return "deepseek" if "deepseek.com" in (base_url or "").lower() else "openai_effort"


def _normalize_reasoning_effort(raw: str) -> str:
    val = (raw or "").strip().lower()
    if val in {"none", "minimal", "low", "medium", "high", "xhigh", "max"}:
        return val
    return ""


def load_settings(project_root: Path | None = None) -> Settings:
    """读取 settings.toml 与 .env 生成运行配置（优先通用 LLM_* 键名，向下兼容 DEEPSEEK_*）。"""
    root = (project_root or Path(__file__).resolve().parents[2]).resolve()
    load_dotenv(root / ".env", override=False)

    cfg_path = root / "config" / "settings.toml"
    if not cfg_path.is_file():
        raise FileNotFoundError(
            "未找到 config/settings.toml，请先复制 config/settings.example.toml 为 config/settings.toml 并填写本地路径。"
        )
    raw = tomllib.loads(cfg_path.read_text(encoding="utf-8"))

    vault = raw["vault"]
    tools = raw["tools"]
    net = raw["network"]
    llm = raw["llm"]
    video = raw["video"]
    feishu = raw["feishu"]

    llm_api_key = (
        os.environ.get("LLM_API_KEY", "").strip()
        or os.environ.get("DEEPSEEK_API_KEY", "").strip()
    )
    llm_base_url = (
        os.environ.get("LLM_BASE_URL", "").strip()
        or os.environ.get("DEEPSEEK_BASE_URL", "").strip()
        or str(llm.get("base_url", "https://api.deepseek.com")).strip()
    )
    llm_model = (
        os.environ.get("LLM_MODEL", "").strip()
        or os.environ.get("DEEPSEEK_MODEL", "").strip()
        or str(llm.get("model", "deepseek-flash")).strip()
    )
    llm_thinking_raw = (
        os.environ.get("LLM_THINKING_MODE", "").strip()
        or str(llm.get("thinking_mode", "")).strip()
    )
    llm_thinking_mode = _normalize_thinking_mode(llm_thinking_raw, llm_base_url)
    llm_reasoning_effort = _normalize_reasoning_effort(
        os.environ.get("LLM_REASONING_EFFORT", "").strip()
        or str(llm.get("reasoning_effort", "")).strip()
    )

    llm_use_proxy = (
        os.environ.get("LLM_USE_PROXY", "").strip()
        or str(llm.get("use_proxy", "system")).strip()
        or "system"
    )
    proxy_override = (
        os.environ.get("PROXY_OVERRIDE", "").strip()
        or str(net.get("proxy", "")).strip()
    )

    settings = Settings(
        project_root=root,
        vault_root=Path(vault["root"]),
        video_dir_name=vault["video_dir"],
        article_dir_name=vault["article_dir"],
        text_dir_name=vault["text_dir"],
        vext_exe=Path(tools["vext_exe"]),
        vext_python=Path(tools["vext_python"]),
        cover_script=Path(tools["cover_script"]),
        twitter_exe=Path(tools["twitter_exe"]),
        ego_server_name=str(tools["ego_server_name"]),
        proxy_override=proxy_override,
        request_timeout_s=int(net.get("request_timeout_s", 20)),
        llm_api_key=llm_api_key,
        llm_base_url=llm_base_url,
        llm_model=llm_model,
        llm_thinking_mode=llm_thinking_mode,
        llm_reasoning_effort=llm_reasoning_effort,
        llm_use_proxy=llm_use_proxy,
        video_thinking=bool(llm.get("video_thinking", True)),
        article_thinking=bool(llm.get("article_thinking", False)),
        text_thinking=bool(llm.get("text_thinking", False)),
        long_timeline_chars=int(llm.get("long_timeline_chars", 25000)),
        llm_max_retries=int(llm.get("max_retries", 3)),
        long_video_minutes=int(video.get("long_video_minutes", 45)),
        long_video_mb=int(video.get("long_video_mb", 400)),
        pre_download_timeout_s=int(video.get("pre_download_timeout_s", 1800)),
        feishu_app_id=os.environ.get("FEISHU_APP_ID", "").strip(),
        feishu_app_secret=os.environ.get("FEISHU_APP_SECRET", "").strip(),
        backfill_hours=int(feishu.get("backfill_hours", 72)),
        twitter_auth_token=os.environ.get("TWITTER_AUTH_TOKEN", "").strip(),
        twitter_ct0=os.environ.get("TWITTER_CT0", "").strip(),
    )
    register_log_secrets(*settings.secret_values())
    return settings
