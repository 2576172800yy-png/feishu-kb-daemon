"""桌面配置面板背后的配置存取、多平台预设记忆、进程启停与连通性体检模块。"""
from __future__ import annotations

import copy
import ctypes
import json
import os
import re
import subprocess
import time
import tomllib
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from dotenv import dotenv_values

from kb_daemon.config import register_log_secrets, sanitize_log_text
from kb_daemon.lock_utils import SingleInstanceLock
from kb_daemon.net_proxy import (
    is_network_timeout_or_conn_error,
    is_overseas_url,
    is_proxy_port_alive,
    normalize_proxy_url,
    read_windows_system_proxy,
    resolve_active_proxy,
    resolve_llm_proxy,
)

# Windows 进程创建标志：无控制台黑框
_CREATE_NO_WINDOW = 0x08000000
_DETACHED_PROCESS = 0x00000008
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259

# 启动守护进程时需剥离的环境变量，防止继承旧配置或陈旧代理
_CLEAN_ENV_STRIP_KEYS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "NO_PROXY",
    "no_proxy",
    "LLM_API_KEY",
    "LLM_BASE_URL",
    "LLM_MODEL",
    "LLM_THINKING_MODE",
    "LLM_REASONING_EFFORT",
    "LLM_USE_PROXY",
    "DEEPSEEK_API_KEY",
    "DEEPSEEK_BASE_URL",
    "DEEPSEEK_MODEL",
    "PROXY_OVERRIDE",
    "FEISHU_APP_ID",
    "FEISHU_APP_SECRET",
    "TWITTER_AUTH_TOKEN",
    "TWITTER_CT0",
)


@dataclass(frozen=True, slots=True)
class LLMPresetMeta:
    preset_id: str
    title: str
    short_title: str
    badge_desc: str
    default_base_url: str
    default_model: str
    default_thinking_mode: str
    default_reasoning_effort: str
    default_use_proxy: str
    suggested_models: tuple[str, ...]
    # 每项为: (中文展示名, thinking_mode, reasoning_effort)
    reasoning_options: tuple[tuple[str, str, str], ...]
    guide_text: str


LLM_PRESETS: tuple[LLMPresetMeta, ...] = (
    LLMPresetMeta(
        preset_id="deepseek",
        title="DeepSeek 官方（默认）",
        short_title="DeepSeek 官方",
        badge_desc="推荐 · 支持深度思考",
        default_base_url="https://api.deepseek.com",
        default_model="deepseek-flash",
        default_thinking_mode="deepseek",
        default_reasoning_effort="",
        default_use_proxy="system",
        suggested_models=("deepseek-flash", "deepseek-v4-pro", "deepseek-chat", "deepseek-reasoner"),
        reasoning_options=(
            ("智能按任务（视频开启 · 图文关闭）[推荐]", "deepseek", ""),
            ("开启思考 · 低强度 (low)", "deepseek", "low"),
            ("开启思考 · 高强度 (high)", "deepseek", "high"),
            ("开启思考 · 极高 (max)", "deepseek", "max"),
            ("完全关闭思考（不传 thinking 参数）", "off", ""),
        ),
        guide_text="官方接口支持多模态视频解析与深度思考，支持按 low / high / max 调节推理深度。",
    ),
    LLMPresetMeta(
        preset_id="gemini",
        title="Google Gemini",
        short_title="Google Gemini",
        badge_desc="AI Studio 兼容",
        default_base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
        default_model="gemini-4-hydrogen",
        default_thinking_mode="openai_effort",
        default_reasoning_effort="",
        default_use_proxy="system",
        suggested_models=(
            "gemini-4-hydrogen",
            "gemini-4-argon",
            "gemini-4-neon",
            "gemini-4-carbon",
            "gemini-3.8-flash",
            "gemini-2.5-flash",
            "gemini-2.5-pro",
        ),
        reasoning_options=(
            ("平台默认（不额外传参，兼容全系列）[推荐]", "openai_effort", ""),
            ("低强度 / 快速 (low)", "openai_effort", "low"),
            ("中强度 / 均衡 (medium)", "openai_effort", "medium"),
            ("高强度 / 深度 (high)", "openai_effort", "high"),
            ("极高强度 (xhigh · 仅 4 Neon / Hydrogen)", "openai_effort", "xhigh"),
            ("关闭思考 (none · 仅 2.5 Flash 支持，3/4 系列不可选)", "openai_effort", "none"),
        ),
        guide_text="需使用非香港/澳门/大陆的海外代理节点（如美/日/新/台）；Gemini 4 内置思考，选「平台默认」或 low/medium/high/xhigh。",
    ),
    LLMPresetMeta(
        preset_id="qianfan",
        title="百度千帆",
        short_title="百度千帆",
        badge_desc="国内 V2 接口",
        default_base_url="https://qianfan.baidubce.com/v2",
        default_model="ernie-5.5-flash-preview",
        default_thinking_mode="openai_effort",
        default_reasoning_effort="",
        default_use_proxy="system",
        suggested_models=(
            "ernie-5.5-flash-preview",
            "ernie-light-dt-1.0",
            "ernie-5.1",
            "ernie-4.5-turbo-vl-32k",
            "deepseek-v4.1-flash",
            "deepseek-v4-pro",
            "qwen3-235b-a22b",
        ),
        reasoning_options=(
            ("平台默认（不额外传参）[推荐]", "openai_effort", ""),
            ("低强度推理 (low)", "openai_effort", "low"),
            ("中强度推理 (medium)", "openai_effort", "medium"),
            ("高强度推理 (high)", "openai_effort", "high"),
            ("极高强度推理 (max)", "openai_effort", "max"),
            ("开启混合思考 (enable_thinking=true)", "qianfan_enable", ""),
            ("关闭混合思考 (enable_thinking=false)", "qianfan_disable", ""),
        ),
        guide_text="国内节点稳定快速；支持标准推理强度 low/medium/high/max，部分混合模型（如 Qwen3/ERNIE 5.1）支持开关混合思考。",
    ),
    LLMPresetMeta(
        preset_id="relay",
        title="ChatGPT / OpenAI（及通用中转站）",
        short_title="ChatGPT / 中转站",
        badge_desc="OpenAI 官方或聚合中转",
        default_base_url="https://api.openai.com/v1",
        default_model="gpt-6.2-sol",
        default_thinking_mode="openai_effort",
        default_reasoning_effort="",
        default_use_proxy="system",
        suggested_models=(
            "gpt-6.2-sol",
            "gpt-6.2-astra",
            "gpt-6.1-terra",
            "gpt-6-luna",
            "gpt-5",
            "gpt-4.1",
            "gpt-4o-mini",
        ),
        reasoning_options=(
            ("平台默认（不额外传参）[推荐]", "openai_effort", ""),
            ("关闭推理 / 极速 (none)", "openai_effort", "none"),
            ("极简推理 (minimal)", "openai_effort", "minimal"),
            ("低强度推理 (low)", "openai_effort", "low"),
            ("中强度推理 (medium)", "openai_effort", "medium"),
            ("高强度推理 (high)", "openai_effort", "high"),
            ("极高强度推理 (xhigh)", "openai_effort", "xhigh"),
        ),
        guide_text="支持 OpenAI 官方（需海外代理）及各类 OneAPI / NewAPI / OpenRouter 中转站，支持点「拉取模型」获取最新列表。",
    ),
)

PRESET_BY_ID: dict[str, LLMPresetMeta] = {p.preset_id: p for p in LLM_PRESETS}


@dataclass(slots=True)
class DaemonStatus:
    running: bool
    pids: list[int]
    lock_busy: bool


@dataclass(slots=True)
class CheckItem:
    name: str
    level: str  # "ok" | "warn" | "err"
    summary: str
    detail: str = ""


@dataclass(slots=True)
class TestResult:
    ok: bool
    title: str
    detail: str
    elapsed_ms: int = 0


def default_project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def infer_preset_id(base_url: str) -> str:
    """根据接口地址自动归类到对应预设平台。"""
    low = (base_url or "").strip().lower()
    if not low or "deepseek.com" in low:
        return "deepseek"
    if "generativelanguage.googleapis.com" in low or "googleapis.com" in low:
        return "gemini"
    if "qianfan.baidubce.com" in low or "baidubce.com" in low:
        return "qianfan"
    return "relay"


def _normalize_thinking_value(raw: str, base_url: str) -> str:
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
    return "deepseek" if "deepseek.com" in (base_url or "").lower() else "openai_effort"


def _normalize_reasoning_effort(raw: str) -> str:
    val = (raw or "").strip().lower()
    if val in {"none", "minimal", "low", "medium", "high", "xhigh", "max"}:
        return val
    return ""


def _default_profiles_dict() -> dict[str, dict[str, str]]:
    return {
        p.preset_id: {
            "base_url": p.default_base_url,
            "api_key": "",
            "model": p.default_model,
            "thinking_mode": p.default_thinking_mode,
            "reasoning_effort": p.default_reasoning_effort,
            "use_proxy": p.default_use_proxy,
        }
        for p in LLM_PRESETS
    }


def parse_env_file(env_path: Path) -> dict[str, str]:
    """安全解析 .env 文件内容，不修改当前进程的 os.environ。"""
    if not env_path.is_file():
        return {}
    raw = dotenv_values(env_path, encoding="utf-8")
    result: dict[str, str] = {}
    for k, v in raw.items():
        if not k:
            continue
        result[str(k).strip()] = ("" if v is None else str(v)).strip()
    return result


def read_settings_toml(project_root: Path) -> dict[str, Any]:
    cfg_path = project_root / "config" / "settings.toml"
    if not cfg_path.is_file():
        example_path = project_root / "config" / "settings.example.toml"
        if not example_path.is_file():
            return {}
        cfg_path = example_path
    return tomllib.loads(cfg_path.read_text(encoding="utf-8"))


def read_effective_env_config(project_root: Path) -> dict[str, str]:
    """读取当前 .env + settings.toml 默认值的合并视图（纯只读，绝不污染进程环境）。"""
    env_map = parse_env_file(project_root / ".env")
    toml_raw = read_settings_toml(project_root)
    llm_cfg = toml_raw.get("llm", {})
    net_cfg = toml_raw.get("network", {})

    base_url = (
        env_map.get("LLM_BASE_URL", "")
        or env_map.get("DEEPSEEK_BASE_URL", "")
        or str(llm_cfg.get("base_url", "https://api.deepseek.com"))
    ).strip()
    api_key = (
        env_map.get("LLM_API_KEY", "")
        or env_map.get("DEEPSEEK_API_KEY", "")
    ).strip()
    model = (
        env_map.get("LLM_MODEL", "")
        or env_map.get("DEEPSEEK_MODEL", "")
        or str(llm_cfg.get("model", "deepseek-flash"))
    ).strip()
    thinking_raw = (
        env_map.get("LLM_THINKING_MODE", "")
        or str(llm_cfg.get("thinking_mode", ""))
    ).strip()
    thinking_mode = _normalize_thinking_value(thinking_raw, base_url)
    reasoning_effort = _normalize_reasoning_effort(
        env_map.get("LLM_REASONING_EFFORT", "")
        or str(llm_cfg.get("reasoning_effort", ""))
    )
    use_proxy = (
        env_map.get("LLM_USE_PROXY", "")
        or str(llm_cfg.get("use_proxy", "system"))
        or "system"
    ).strip()
    proxy_override = (
        env_map.get("PROXY_OVERRIDE", "")
        or str(net_cfg.get("proxy", ""))
    ).strip()

    return {
        "feishu_app_id": env_map.get("FEISHU_APP_ID", "").strip(),
        "feishu_app_secret": env_map.get("FEISHU_APP_SECRET", "").strip(),
        "llm_base_url": base_url,
        "llm_api_key": api_key,
        "llm_model": model,
        "llm_thinking_mode": thinking_mode,
        "llm_reasoning_effort": reasoning_effort,
        "llm_use_proxy": use_proxy,
        "proxy_override": proxy_override,
        "twitter_auth_token": env_map.get("TWITTER_AUTH_TOKEN", "").strip(),
        "twitter_ct0": env_map.get("TWITTER_CT0", "").strip(),
    }


def _atomic_write_text(target_path: Path, text: str) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target_path.parent / f".{target_path.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}"
    try:
        with open(tmp_path, "w", encoding="utf-8", newline="\n") as fp:
            fp.write(text)
            fp.flush()
            os.fsync(fp.fileno())
        os.replace(tmp_path, target_path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _format_env_value(val: str) -> str:
    """规范化单行环境变量值，防止换行注入并妥善处理空格/特殊字符。"""
    cleaned = str(val or "").replace("\r", "").replace("\n", "").strip()
    if not cleaned:
        return ""
    needs_quotes = any(ch in cleaned for ch in (" ", "\t", "#", '"', "'", "$", "`"))
    if needs_quotes:
        escaped = cleaned.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return cleaned


def save_env_atomic(
    project_root: Path,
    *,
    feishu_app_id: str,
    feishu_app_secret: str,
    llm_base_url: str,
    llm_api_key: str,
    llm_model: str,
    llm_thinking_mode: str,
    llm_reasoning_effort: str = "",
    llm_use_proxy: str,
    proxy_override: str,
    twitter_auth_token: str,
    twitter_ct0: str,
) -> Path:
    """将全量核心配置原子写回 .env，同时清理陈旧 DEEPSEEK_* 键避免回退冲突。"""
    env_path = project_root / ".env"
    existing = parse_env_file(env_path)

    managed_keys = {
        "FEISHU_APP_ID",
        "FEISHU_APP_SECRET",
        "LLM_BASE_URL",
        "LLM_API_KEY",
        "LLM_MODEL",
        "LLM_THINKING_MODE",
        "LLM_REASONING_EFFORT",
        "LLM_USE_PROXY",
        "PROXY_OVERRIDE",
        "TWITTER_AUTH_TOKEN",
        "TWITTER_CT0",
        # 迁移清理旧版键，统一使用 LLM_*
        "DEEPSEEK_API_KEY",
        "DEEPSEEK_BASE_URL",
        "DEEPSEEK_MODEL",
    }
    extra_items = [(k, v) for k, v in existing.items() if k not in managed_keys]

    lines = [
        "# ==============================================================================",
        "# 飞书 -> Obsidian 个人知识库自动化守护进程 生效配置 (.env)",
        "# 由「飞书知识库配置面板」自动维护，也可按需手动微调",
        "# ==============================================================================",
        "",
        "# 1. 飞书自建应用凭证",
        f"FEISHU_APP_ID={_format_env_value(feishu_app_id)}",
        f"FEISHU_APP_SECRET={_format_env_value(feishu_app_secret)}",
        "",
        "# 2. 当前生效大模型 API 配置",
        f"LLM_BASE_URL={_format_env_value(llm_base_url)}",
        f"LLM_API_KEY={_format_env_value(llm_api_key)}",
        f"LLM_MODEL={_format_env_value(llm_model)}",
        f"LLM_THINKING_MODE={_format_env_value(llm_thinking_mode)}",
        f"LLM_REASONING_EFFORT={_format_env_value(llm_reasoning_effort)}",
        f"LLM_USE_PROXY={_format_env_value(llm_use_proxy or 'system')}",
        "",
        "# 3. 全局代理覆盖（留空=自动跟随 Windows 系统代理；off=强制直连；或填固定代理 URL）",
        f"PROXY_OVERRIDE={_format_env_value(proxy_override)}",
        "",
        "# 4. X / Twitter 无头抓取 Cookie（可选，留空自动使用 Ego 浏览器）",
        f"TWITTER_AUTH_TOKEN={_format_env_value(twitter_auth_token)}",
        f"TWITTER_CT0={_format_env_value(twitter_ct0)}",
    ]

    if extra_items:
        lines.extend(["", "# 5. 其他自定义保留项"])
        for k, v in extra_items:
            lines.append(f"{k}={_format_env_value(v)}")

    lines.append("")
    _atomic_write_text(env_path, "\n".join(lines))
    return env_path


def load_llm_profiles_state(project_root: Path) -> dict[str, Any]:
    """加载多平台记忆档案；若首次使用则自动从当前 .env 导入并保存。"""
    profiles_path = project_root / "data" / "llm_profiles.json"
    env_cfg = read_effective_env_config(project_root)

    defaults = _default_profiles_dict()
    loaded: dict[str, Any] = {}
    file_existed = profiles_path.is_file()
    if file_existed:
        try:
            raw = json.loads(profiles_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                loaded = raw
        except Exception:
            loaded = {}

    raw_profiles = loaded.get("profiles") if isinstance(loaded.get("profiles"), dict) else {}
    profiles: dict[str, dict[str, str]] = {}
    for preset in LLM_PRESETS:
        pid = preset.preset_id
        merged = copy.deepcopy(defaults[pid])
        src = raw_profiles.get(pid)
        if isinstance(src, dict):
            for field in ("base_url", "api_key", "model", "thinking_mode", "reasoning_effort", "use_proxy"):
                if field in src and src[field] is not None:
                    merged[field] = str(src[field]).strip()
        # 平滑迁移老版空白占位符
        if pid == "relay" and merged["base_url"] == "https://your-relay-domain.com/v1" and not merged["api_key"]:
            merged["base_url"] = preset.default_base_url
            merged["model"] = preset.default_model
        if pid != "deepseek" and merged["thinking_mode"] == "off" and not merged["reasoning_effort"]:
            merged["thinking_mode"] = preset.default_thinking_mode
        if not merged["base_url"]:
            merged["base_url"] = preset.default_base_url
        if not merged["model"]:
            merged["model"] = preset.default_model
        if not merged["use_proxy"]:
            merged["use_proxy"] = preset.default_use_proxy
        merged["thinking_mode"] = _normalize_thinking_value(merged["thinking_mode"], merged["base_url"])
        merged["reasoning_effort"] = _normalize_reasoning_effort(merged.get("reasoning_effort", ""))
        profiles[pid] = merged

    env_preset = infer_preset_id(env_cfg["llm_base_url"])
    active_preset = str(loaded.get("active_preset") or "").strip()
    if active_preset not in PRESET_BY_ID:
        active_preset = env_preset

    # 当首次导入，或当前 .env 实际值与记录不一致时，同步当前生效的 .env 进对应预设槽位
    should_sync_env = (not file_existed) or bool(env_cfg["llm_api_key"])
    if should_sync_env:
        active_preset = env_preset
        slot = profiles[env_preset]
        if env_cfg["llm_base_url"]:
            slot["base_url"] = env_cfg["llm_base_url"]
        if env_cfg["llm_api_key"] or not file_existed:
            slot["api_key"] = env_cfg["llm_api_key"]
        if env_cfg["llm_model"]:
            slot["model"] = env_cfg["llm_model"]
        slot["thinking_mode"] = env_cfg["llm_thinking_mode"]
        slot["reasoning_effort"] = env_cfg["llm_reasoning_effort"]
        slot["use_proxy"] = env_cfg["llm_use_proxy"] or "system"

    state = {
        "version": 1,
        "active_preset": active_preset,
        "profiles": profiles,
    }
    if not file_existed:
        save_llm_profiles_state(project_root, state)
    return state


def save_llm_profiles_state(project_root: Path, state: dict[str, Any]) -> Path:
    profiles_path = project_root / "data" / "llm_profiles.json"
    clean_profiles = _default_profiles_dict()
    raw_profiles = state.get("profiles") if isinstance(state.get("profiles"), dict) else {}
    for preset in LLM_PRESETS:
        pid = preset.preset_id
        src = raw_profiles.get(pid)
        if isinstance(src, dict):
            for field in ("base_url", "api_key", "model", "thinking_mode", "reasoning_effort", "use_proxy"):
                if field in src and src[field] is not None:
                    clean_profiles[pid][field] = str(src[field]).strip()
            clean_profiles[pid]["thinking_mode"] = _normalize_thinking_value(
                clean_profiles[pid]["thinking_mode"],
                clean_profiles[pid]["base_url"],
            )
            clean_profiles[pid]["reasoning_effort"] = _normalize_reasoning_effort(
                clean_profiles[pid].get("reasoning_effort", "")
            )

    active = str(state.get("active_preset") or "deepseek").strip()
    if active not in PRESET_BY_ID:
        active = "deepseek"

    payload = {
        "version": 1,
        "active_preset": active,
        "profiles": clean_profiles,
    }
    _atomic_write_text(profiles_path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    return profiles_path


def _is_pid_alive_fast(pid: int) -> bool:
    """毫秒级判断 Windows 进程 PID 是否仍在运行（无任何子进程与黑框）。"""
    if pid <= 0:
        return False
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return False
    try:
        exit_code = ctypes.c_ulong()
        if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return exit_code.value == _STILL_ACTIVE
        return False
    finally:
        kernel32.CloseHandle(handle)


def _read_lock_pid(lock_path: Path) -> int | None:
    if not lock_path.is_file():
        return None
    try:
        raw = lock_path.read_text(encoding="ascii", errors="ignore").strip()
        if raw.startswith(":"):
            raw = raw[1:].strip()
        if raw.isdigit():
            return int(raw)
    except OSError:
        # Windows 下字节 0 被 msvcrt 强制锁定时，从字节 1 起读取 " :<pid>"
        try:
            with open(lock_path, "rb") as fp:
                fp.seek(1)
                tail = fp.read(64).decode("ascii", errors="ignore").strip()
            if tail.startswith(":"):
                pid_str = tail[1:].strip()
                if pid_str.isdigit():
                    return int(pid_str)
        except OSError:
            pass
    return None


def _is_lock_busy(lock_path: Path) -> bool:
    return SingleInstanceLock.is_locked(lock_path)


def _find_daemon_pids_via_wmi(project_root: Path) -> list[int]:
    """精确查找当前工程的 kb_daemon.main 守护进程 PID（排除 --check / --ws-probe / GUI）。"""
    if os.name != "nt":
        return []
    root_escaped = str(project_root).replace("\\", "\\\\")
    ps_script = (
        "Get-CimInstance Win32_Process | Where-Object { "
        "$_.Name -match '^pythonw?\\.exe$' -and "
        "$_.CommandLine -match 'kb_daemon\\.main' -and "
        f"$_.CommandLine -match '{root_escaped}' -and "
        "$_.CommandLine -notmatch '--check|--ws-probe|config_gui' "
        "} | Select-Object -ExpandProperty ProcessId"
    )
    try:
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command", ps_script],
            capture_output=True,
            text=True,
            timeout=6,
            creationflags=_CREATE_NO_WINDOW,
        )
        pids: list[int] = []
        for line in (proc.stdout or "").splitlines():
            s = line.strip()
            if s.isdigit():
                pids.append(int(s))
        return sorted(set(pids))
    except Exception:
        return []


def get_daemon_status(project_root: Path, *, deep_scan: bool = False) -> DaemonStatus:
    """获取守护进程运行态；默认仅通过文件锁+内核句柄毫秒级探活，零黑框零卡顿。"""
    lock_path = project_root / "data" / "daemon.lock"
    lock_busy = _is_lock_busy(lock_path) if lock_path.exists() else False
    pids: list[int] = []
    if lock_busy:
        lock_pid = _read_lock_pid(lock_path)
        if lock_pid and _is_pid_alive_fast(lock_pid):
            pids.append(lock_pid)
    if deep_scan or (lock_busy and not pids):
        scanned = _find_daemon_pids_via_wmi(project_root)
        if scanned:
            pids = sorted(set([*pids, *scanned]))
    return DaemonStatus(running=(lock_busy or bool(pids)), pids=pids, lock_busy=lock_busy)


def _build_clean_daemon_env(project_root: Path) -> dict[str, str]:
    env = dict(os.environ)
    for k in _CLEAN_ENV_STRIP_KEYS:
        env.pop(k, None)
    env["PYTHONPATH"] = str(project_root / "src")
    return env


def stop_daemon(project_root: Path, timeout_s: float = 5.0) -> tuple[bool, str]:
    """温和强制停止所有运行中的守护进程（含 uv shim 进程树）并等待文件锁释放。"""
    status = get_daemon_status(project_root, deep_scan=True)
    if not status.running and not status.pids:
        return True, "后台服务原本已处于停止状态。"

    lock_path = project_root / "data" / "daemon.lock"
    pids = list(status.pids)
    lock_pid = _read_lock_pid(lock_path)
    if lock_pid and _is_pid_alive_fast(lock_pid) and lock_pid not in pids:
        pids.append(lock_pid)
    if not pids:
        pids = _find_daemon_pids_via_wmi(project_root)

    for pid in pids:
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                capture_output=True,
                text=True,
                timeout=5,
                creationflags=_CREATE_NO_WINDOW,
            )
        except Exception:
            pass

    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if not _is_lock_busy(lock_path) and not _find_daemon_pids_via_wmi(project_root):
            return True, f"已停止后台服务（原 PID: {', '.join(map(str, pids)) or '未知'}）。"
        time.sleep(0.25)

    return False, "停止后台服务超时，daemon.lock 仍被占用，请稍后重试。"


def start_daemon(project_root: Path, wait_ready_s: float = 4.0) -> tuple[bool, str]:
    """无黑框静默拉起守护进程，并核实单实例锁就绪。"""
    current = get_daemon_status(project_root, deep_scan=False)
    if current.running:
        pid_txt = ", ".join(map(str, current.pids)) if current.pids else "运行中"
        return True, f"后台服务已在运行中（PID: {pid_txt}）。"

    pythonw_exe = project_root / ".venv" / "Scripts" / "pythonw.exe"
    if not pythonw_exe.is_file():
        pythonw_exe = project_root / ".venv" / "Scripts" / "python.exe"
    if not pythonw_exe.is_file():
        return False, f"找不到虚拟环境解释器：{pythonw_exe}"

    proc = subprocess.Popen(
        [str(pythonw_exe), "-m", "kb_daemon.main"],
        cwd=str(project_root),
        env=_build_clean_daemon_env(project_root),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=_DETACHED_PROCESS | _CREATE_NO_WINDOW,
        close_fds=True,
    )

    lock_path = project_root / "data" / "daemon.lock"
    deadline = time.monotonic() + wait_ready_s
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return False, f"后台服务启动后意外退出（退出码 {proc.returncode}），请查看运行日志。"
        if _is_lock_busy(lock_path):
            real_pid = _read_lock_pid(lock_path) or proc.pid
            return True, f"后台服务已成功启动（PID: {real_pid}）。"
        time.sleep(0.2)

    if proc.poll() is None:
        return True, f"后台服务已拉起（PID: {proc.pid}），正在初始化飞书长连接。"
    return False, f"后台服务未能保持运行（退出码 {proc.returncode}），请检查配置或日志。"


def restart_daemon(project_root: Path) -> tuple[bool, str]:
    """停旧拉新静默重启后台守护进程。"""
    stopped, stop_msg = stop_daemon(project_root)
    if not stopped:
        return False, stop_msg
    time.sleep(0.2)
    started, start_msg = start_daemon(project_root)
    if not started:
        return False, start_msg
    return True, f"已自动重启服务生效：{start_msg}"


def describe_network_route(proxy_override: str = "", llm_use_proxy: str = "system") -> dict[str, str]:
    """生成小白易懂的网络出口与系统代理状态描述。"""
    sys_enabled, sys_raw = read_windows_system_proxy()
    sys_alive = bool(sys_enabled and sys_raw and is_proxy_port_alive(sys_raw, timeout_s=0.3))
    active_global = resolve_active_proxy(proxy_override, probe_timeout_s=0.3, check_alive=True)
    active_llm = resolve_llm_proxy(llm_use_proxy, proxy_override, probe_timeout_s=0.3, check_alive=True)

    ov = (proxy_override or "").strip()
    if ov.lower() in {"off", "none", "false", "direct", "0"}:
        global_label = "全局强制直连"
    elif ov:
        global_label = f"固定代理 {active_global}" if active_global else f"固定代理未监听，已回退直连 ({ov})"
    elif sys_enabled and sys_raw:
        if sys_alive:
            global_label = f"系统代理 {sys_raw}"
        else:
            global_label = "系统代理端口未开 · 已自动切直连"
    else:
        global_label = "直连 / TUN 模式"

    llm_mode = (llm_use_proxy or "system").strip()
    if llm_mode.lower() in {"off", "none", "false", "direct", "0"}:
        llm_label = "强制直连"
    elif llm_mode.lower() in {"", "system"}:
        llm_label = f"跟随系统（当前：{active_llm or '直连/TUN'}）"
    else:
        llm_label = f"自定义代理（当前：{active_llm or '端口未开，已回退直连'}）"

    return {
        "global_label": global_label,
        "llm_label": llm_label,
        "active_global": active_global,
        "active_llm": active_llm,
        "system_proxy_enabled": "1" if sys_enabled else "0",
        "system_proxy_raw": sys_raw,
        "system_proxy_alive": "1" if sys_alive else "0",
    }


def _extract_api_error_detail(exc: Exception) -> str:
    """从 OpenAI SDK 异常中提取平台返回的最真实报错原文并脱敏。"""
    candidates: list[str] = []
    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        err_obj = body.get("error")
        if isinstance(err_obj, dict) and err_obj.get("message"):
            candidates.append(str(err_obj["message"]))
        elif isinstance(err_obj, str) and err_obj.strip():
            candidates.append(err_obj.strip())
        elif body.get("message"):
            candidates.append(str(body["message"]))
        elif body.get("error_msg"):
            candidates.append(str(body["error_msg"]))
        elif body.get("msg"):
            candidates.append(str(body["msg"]))
    elif isinstance(body, list) and body:
        first = body[0]
        if isinstance(first, dict):
            err_obj = first.get("error")
            if isinstance(err_obj, dict) and err_obj.get("message"):
                candidates.append(str(err_obj["message"]))
            elif isinstance(err_obj, str) and err_obj.strip():
                candidates.append(err_obj.strip())
            elif first.get("message"):
                candidates.append(str(first["message"]))
    elif isinstance(body, str) and body.strip():
        candidates.append(body.strip())

    resp = getattr(exc, "response", None)
    if not candidates and resp is not None:
        try:
            txt = (getattr(resp, "text", "") or "").strip()
            if txt:
                candidates.append(txt[:260])
        except Exception:
            pass

    if not candidates:
        msg = str(getattr(exc, "message", "") or exc or "").strip()
        if msg:
            candidates.append(msg)

    raw = " | ".join(dict.fromkeys(c.strip() for c in candidates if c and c.strip()))
    return sanitize_log_text(raw)[:260]


def _translate_llm_error(exc: Exception, base_url: str, active_proxy: str) -> str:
    from openai import APIConnectionError, APIStatusError, APITimeoutError, AuthenticationError, RateLimitError

    detail = _extract_api_error_detail(exc)
    low_detail = detail.lower()
    low_url = (base_url or "").lower()

    if "user location is not supported" in low_detail or "location is not supported" in low_detail:
        return (
            "代理节点地区受限：Google API 不支持香港、澳门及中国大陆 IP，请在代理软件中切换到"
            f"「美国 / 日本 / 新加坡 / 台湾」节点后重试。（平台原文：{detail}）"
        )

    if isinstance(exc, AuthenticationError):
        return f"API Key 无效或已过期（HTTP 401），请检查是否复制完整。（平台原文：{detail}）"
    if isinstance(exc, RateLimitError):
        return f"触发平台限流或账号额度不足（HTTP 429），请检查账户余额或稍后再试。（平台原文：{detail}）"
    if isinstance(exc, APIStatusError):
        code = exc.status_code
        if code in (401, 403):
            return f"API Key 无效或无权访问该模型（HTTP {code}）。（平台原文：{detail}）"
        if code == 404:
            return f"接口地址或模型名称不存在（HTTP 404），可点「拉取模型」核对准确 ID。（平台原文：{detail}）"
        if code == 400:
            if "thinking" in low_detail or "reasoning" in low_detail:
                return f"思考/推理参数不被该模型支持（HTTP 400），请改选「平台默认」或切换对应档位。（平台原文：{detail}）"
            if "googleapis.com" in low_url:
                return (
                    "请求被 Google 拒绝（HTTP 400）：最常见原因① 代理节点落在了香港/澳门（请换美/日/新/台节点）；"
                    f"② 所选模型不支持当前推理档位。（平台原文：{detail}）"
                )
            return f"请求参数被接口拒绝（HTTP 400）。（平台原文：{detail}）"
        if code == 503 or "overloaded" in low_detail or "unavailable" in low_detail or "high demand" in low_detail:
            return (
                "平台服务器临时过载或当前节点繁忙（HTTP 503），可稍等几秒重试、换用其他模型，"
                f"或切换代理节点。（平台原文：{detail}）"
            )
        return f"大模型平台返回错误（HTTP {code}）：{detail}"
    if isinstance(exc, (APITimeoutError, APIConnectionError)) or is_network_timeout_or_conn_error(exc):
        if not active_proxy and is_overseas_url(base_url):
            extra = f"（详情：{detail}）" if detail else ""
            return f"连接海外大模型超时：检测到当前未开启系统代理。请先打开代理软件或 TUN 模式后再试。{extra}"
        return f"网络连接失败或超时（出口：{active_proxy or '直连/TUN'}）：{detail or type(exc).__name__}"
    return f"连接失败：{detail or type(exc).__name__}"


def test_llm_connection(
    *,
    base_url: str,
    api_key: str,
    model: str,
    thinking_mode: str,
    reasoning_effort: str = "",
    use_proxy: str,
    proxy_override: str = "",
) -> TestResult:
    """用极简文本对话测试大模型接口连通性与密钥有效性（与后台实际请求参数完全一致）。"""
    clean_url = (base_url or "").strip()
    clean_key = (api_key or "").strip()
    clean_model = (model or "").strip()
    if clean_key:
        register_log_secrets(clean_key)
    if not clean_url:
        return TestResult(ok=False, title="未填写接口地址", detail="请先填写接口地址（Base URL）。")
    if not clean_key:
        return TestResult(ok=False, title="未填写 API Key", detail="请先填入对应平台的 API Key 后再测试。")
    if not clean_model:
        return TestResult(ok=False, title="未填写模型名称", detail="请先填写要使用的模型名称（Model）。")

    norm_mode = _normalize_thinking_value(thinking_mode, clean_url)
    norm_effort = _normalize_reasoning_effort(reasoning_effort)
    active_proxy = resolve_llm_proxy(use_proxy, proxy_override, probe_timeout_s=0.4, check_alive=True)
    t0 = time.perf_counter()
    http_client = None
    try:
        import httpx
        from openai import OpenAI

        from kb_daemon.llm_deepseek import build_openai_chat_kwargs

        http_client = httpx.Client(proxy=active_proxy or None, trust_env=False, timeout=15.0)
        client = OpenAI(api_key=clean_key, base_url=clean_url, http_client=http_client, timeout=15.0, max_retries=0)
        kwargs = build_openai_chat_kwargs(
            model=clean_model,
            messages=[{"role": "user", "content": "请仅回复 OK"}],
            max_tokens=256,
            thinking_mode=norm_mode,
            reasoning_effort=norm_effort,
            task_thinking=(norm_mode != "deepseek"),
        )
        resp = client.chat.completions.create(**kwargs)
        elapsed_ms = int((time.perf_counter() - t0) * 1000)
        reply = ""
        if resp.choices and resp.choices[0].message:
            reply = (resp.choices[0].message.content or "").strip()
        proxy_desc = active_proxy or "直连/TUN"
        effort_desc = f" ｜ 推理：{norm_effort}" if norm_effort else ""
        preview = f" ｜ 返回：{reply[:24]}" if reply else ""
        return TestResult(
            ok=True,
            title=f"大模型连通成功（{elapsed_ms} ms）",
            detail=f"出口：{proxy_desc} ｜ 模型：{clean_model}{effort_desc}{preview}",
            elapsed_ms=elapsed_ms,
        )
    except Exception as exc:
        elapsed_ms = int((time.perf_counter() - t0) * 1000)
        return TestResult(
            ok=False,
            title=f"大模型连通失败（{elapsed_ms} ms）",
            detail=_translate_llm_error(exc, clean_url, active_proxy),
            elapsed_ms=elapsed_ms,
        )
    finally:
        if http_client is not None:
            try:
                http_client.close()
            except Exception:
                pass


def fetch_available_models(
    *,
    base_url: str,
    api_key: str,
    use_proxy: str,
    proxy_override: str = "",
) -> tuple[bool, list[str], str]:
    """从 OpenAI 兼容接口 /models 实时拉取可用模型列表，用于补充下拉菜单。"""
    clean_url = (base_url or "").strip()
    clean_key = (api_key or "").strip()
    if clean_key:
        register_log_secrets(clean_key)
    if not clean_url or not clean_key:
        return False, [], "请先填写接口地址和 API Key 再拉取模型列表。"

    active_proxy = resolve_llm_proxy(use_proxy, proxy_override, probe_timeout_s=0.4, check_alive=True)
    http_client = None
    try:
        import httpx
        from openai import OpenAI

        http_client = httpx.Client(proxy=active_proxy or None, trust_env=False, timeout=12.0)
        client = OpenAI(api_key=clean_key, base_url=clean_url, http_client=http_client, timeout=12.0, max_retries=0)
        page = client.models.list()
        ids: list[str] = []
        seen: set[str] = set()
        for item in getattr(page, "data", []) or []:
            mid = str(getattr(item, "id", "") or "").strip()
            if mid.startswith("models/"):
                mid = mid[len("models/") :]
            if mid and mid not in seen:
                seen.add(mid)
                ids.append(mid)
        if not ids:
            return False, [], "接口返回成功，但模型列表为空。"
        return True, ids, f"已从接口拉取 {len(ids)} 个可用模型，请在下拉框中选择。"
    except Exception as exc:
        return False, [], f"拉取模型失败：{_translate_llm_error(exc, clean_url, active_proxy)}"
    finally:
        if http_client is not None:
            try:
                http_client.close()
            except Exception:
                pass


def test_feishu_connection(
    *,
    app_id: str,
    app_secret: str,
    proxy_override: str = "",
) -> TestResult:
    """验证飞书自建应用的 App ID 与 App Secret 是否有效。"""
    clean_id = (app_id or "").strip()
    clean_secret = (app_secret or "").strip()
    if clean_secret:
        register_log_secrets(clean_secret)
    if not clean_id or not clean_secret:
        return TestResult(ok=False, title="凭证未填写完整", detail="请同时填写飞书 App ID 和 App Secret。")

    active_proxy = resolve_active_proxy(proxy_override, probe_timeout_s=0.4, check_alive=True)
    proxies = {"http": active_proxy, "https": active_proxy} if active_proxy else {}
    t0 = time.perf_counter()
    import requests

    sess = requests.Session()
    sess.trust_env = False
    try:
        r = sess.post(
            "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
            json={"app_id": clean_id, "app_secret": clean_secret},
            proxies=proxies,
            timeout=12,
        )
        elapsed_ms = int((time.perf_counter() - t0) * 1000)
        data = r.json()
        code = data.get("code")
        if code == 0:
            expire_min = int(data.get("expire", 0) or 0) // 60
            return TestResult(
                ok=True,
                title=f"飞书凭证验证通过（{elapsed_ms} ms）",
                detail=f"App ID 有效，Token 有效期约 {expire_min} 分钟（出口：{active_proxy or '直连/TUN'}）。",
                elapsed_ms=elapsed_ms,
            )
        err_msg = sanitize_log_text(str(data.get("msg") or "未知错误"))
        if code in (10003, 10014, 10002):
            friendly = "App ID 或 App Secret 填写有误，请到飞书开放平台重新核对复制。"
        else:
            friendly = f"飞书接口返回异常（code={code}）：{err_msg}"
        return TestResult(ok=False, title="飞书凭证验证失败", detail=friendly, elapsed_ms=elapsed_ms)
    except Exception as exc:
        elapsed_ms = int((time.perf_counter() - t0) * 1000)
        return TestResult(
            ok=False,
            title="飞书连接失败",
            detail=f"请求飞书服务器出错：{sanitize_log_text(str(exc))[:160]}",
            elapsed_ms=elapsed_ms,
        )
    finally:
        sess.close()


def read_recent_logs(project_root: Path, max_lines: int = 80) -> str:
    """安全读取最新日志行并二次脱敏，防止界面显示任何密钥。"""
    log_path = project_root / "logs" / "daemon.log"
    if not log_path.is_file():
        return "（暂无运行日志文件 logs/daemon.log，启动后台服务后会自动生成）"
    try:
        raw = log_path.read_bytes()
    except OSError as exc:
        return f"（读取日志失败：{exc}）"

    # 若日志较大，仅取尾部 128 KB 切片解码，避免卡顿
    if len(raw) > 131072:
        raw = raw[-131072:]
        nl = raw.find(b"\n")
        if nl != -1:
            raw = raw[nl + 1 :]
    text = raw.decode("utf-8", errors="replace")
    lines = text.splitlines()[-max_lines:]
    if not lines:
        return "（日志文件当前为空）"
    return sanitize_log_text("\n".join(lines))


def run_health_check_friendly(project_root: Path) -> list[CheckItem]:
    """执行易懂版中文全面体检，对应 --check 核心核验项。"""
    items: list[CheckItem] = []
    env_cfg = read_effective_env_config(project_root)
    toml_raw = read_settings_toml(project_root)
    vault_cfg = toml_raw.get("vault", {})
    tools_cfg = toml_raw.get("tools", {})

    # 1. 后台守护服务
    daemon = get_daemon_status(project_root, deep_scan=True)
    if daemon.running:
        pid_str = ", ".join(map(str, daemon.pids)) if daemon.pids else "已加锁"
        items.append(CheckItem("后台守护服务", "ok", f"正在运行（PID: {pid_str}）", "7×24 小时监听飞书消息中"))
    else:
        items.append(CheckItem("后台守护服务", "err", "当前未运行", "请点击顶部「启动服务」按钮拉起后台守护进程"))

    # 2. 飞书凭证
    feishu_res = test_feishu_connection(
        app_id=env_cfg["feishu_app_id"],
        app_secret=env_cfg["feishu_app_secret"],
        proxy_override=env_cfg["proxy_override"],
    )
    items.append(
        CheckItem(
            "飞书机器人凭证",
            "ok" if feishu_res.ok else "err",
            feishu_res.title,
            feishu_res.detail,
        )
    )

    # 3. 大模型配置检查（静态检查 + 思考模式匹配提醒）
    preset_id = infer_preset_id(env_cfg["llm_base_url"])
    preset_name = PRESET_BY_ID[preset_id].short_title
    host = urlparse(env_cfg["llm_base_url"]).netloc or env_cfg["llm_base_url"]
    if not env_cfg["llm_api_key"]:
        items.append(CheckItem("大模型 API 配置", "err", f"{preset_name} · 未填写 API Key", "请在「模型与 API 配置」页填入密钥并保存"))
    elif preset_id != "deepseek" and env_cfg["llm_thinking_mode"] == "deepseek":
        items.append(
            CheckItem(
                "大模型 API 配置",
                "warn",
                f"{preset_name}（{env_cfg['llm_model']}）· 思考模式可能不兼容",
                "当前非 DeepSeek 官方接口却开启了深度思考，建议改为「关闭」并保存",
            )
        )
    else:
        effort_label = env_cfg["llm_reasoning_effort"] or "平台默认"
        mode_labels = {
            "deepseek": "DeepSeek 按任务开关",
            "openai_effort": f"OpenAI 标准推理({effort_label})",
            "qianfan_enable": "千帆开启混合思考",
            "qianfan_disable": "千帆关闭混合思考",
            "off": "关闭思考",
        }
        mode_txt = mode_labels.get(env_cfg["llm_thinking_mode"], env_cfg["llm_thinking_mode"])
        items.append(
            CheckItem(
                "大模型 API 配置",
                "ok",
                f"{preset_name} · {env_cfg['llm_model']}",
                f"接口：{host} ｜ 思考与推理：{mode_txt}",
            )
        )

    # 4. 网络代理状态
    net_info = describe_network_route(env_cfg["proxy_override"], env_cfg["llm_use_proxy"])
    net_level = "ok"
    if net_info["system_proxy_enabled"] == "1" and net_info["system_proxy_alive"] == "0" and not env_cfg["proxy_override"]:
        net_level = "warn"
    items.append(
        CheckItem(
            "网络与代理出口",
            net_level,
            net_info["global_label"],
            f"大模型出口：{net_info['llm_label']}",
        )
    )

    # 5. Obsidian 知识库目录
    vault_root = Path(str(vault_cfg.get("root", "")))
    if vault_root.is_dir():
        items.append(CheckItem("Obsidian 知识库目录", "ok", "目录存在且可访问", str(vault_root)))
    else:
        items.append(CheckItem("Obsidian 知识库目录", "err", "未找到知识库目录", f"请确认路径是否存在：{vault_root}"))

    # 6. 视频与抓图外部工具链
    vext_ok = Path(str(tools_cfg.get("vext_exe", ""))).is_file()
    cover_ok = Path(str(tools_cfg.get("cover_script", ""))).is_file()
    tw_ok = Path(str(tools_cfg.get("twitter_exe", ""))).is_file()
    if vext_ok and cover_ok:
        extra = "X 加速组件就绪" if tw_ok else "X 抓取将使用 Ego 浏览器兜底"
        items.append(CheckItem("视频解析工具链", "ok", "vext 与封面脚本均已就绪", extra))
    else:
        missing = []
        if not vext_ok:
            missing.append("vext.exe")
        if not cover_ok:
            missing.append("封面脚本")
        items.append(CheckItem("视频解析工具链", "err", f"缺少必要组件：{', '.join(missing)}", "请核对 config/settings.toml 中的工具路径"))

    return items
