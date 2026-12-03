"""Windows 系统代理实时探测、陈旧环境变量屏蔽与海外超时诊断模块。"""
from __future__ import annotations

import os
import socket
import time
from urllib.parse import urlparse

from loguru import logger

_PROXY_ENV_KEYS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
)

_DISABLE_TOKENS = {"off", "none", "false", "direct", "0"}

_OVERSEAS_HOSTS = (
    "x.com",
    "twitter.com",
    "t.co",
    "twimg.com",
    "youtube.com",
    "youtu.be",
    "googlevideo.com",
    "googleapis.com",
    "openai.com",
    "anthropic.com",
    "tiktok.com",
    "github.com",
    "raw.githubusercontent.com",
)


def normalize_proxy_url(raw: str) -> str:
    """规范化单个代理地址（缺省补 http://）。"""
    val = (raw or "").strip()
    if not val or val.lower() in _DISABLE_TOKENS:
        return ""
    if "://" not in val:
        val = f"http://{val}"
    return val


def parse_windows_proxy_server(raw: str) -> str:
    """解析 Windows 注册表 ProxyServer 字段。

    兼容：
    - 简单格式：`127.0.0.1:7897` / `http://127.0.0.1:7897`
    - 分协议格式：`http=127.0.0.1:7897;https=127.0.0.1:7897;ftp=...` / `socks=127.0.0.1:7898`
    """
    text = (raw or "").strip()
    if not text:
        return ""
    if "=" not in text and ";" not in text:
        return normalize_proxy_url(text)

    entries: dict[str, str] = {}
    for seg in text.split(";"):
        seg = seg.strip()
        if not seg:
            continue
        if "=" in seg:
            k, v = seg.split("=", 1)
            k = k.strip().lower()
            v = v.strip()
            if k and v:
                entries[k] = v
        elif "default" not in entries:
            entries["default"] = seg

    for key in ("https", "http", "default"):
        if key in entries:
            return normalize_proxy_url(entries[key])
    if "socks" in entries:
        val = entries["socks"]
        return val if "://" in val else f"socks5://{val}"
    return ""


def read_windows_system_proxy() -> tuple[bool, str]:
    """实时读取 HKCU Windows Internet Settings 中的系统代理开关与地址。"""
    if os.name != "nt":
        return False, ""
    try:
        import winreg

        subkey = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey) as key:
            try:
                enabled_val, _ = winreg.QueryValueEx(key, "ProxyEnable")
                enabled = bool(int(enabled_val))
            except OSError:
                enabled = False
            try:
                server_raw, _ = winreg.QueryValueEx(key, "ProxyServer")
                server_url = parse_windows_proxy_server(str(server_raw or ""))
            except OSError:
                server_url = ""
            return enabled, server_url
    except Exception as exc:
        logger.debug(f"读取 Windows 系统代理注册表失败: {exc}")
        return False, ""


def is_proxy_port_alive(proxy_url: str, timeout_s: float = 0.3) -> bool:
    """对代理 host:port 做短超时 TCP 探活，避免连向已关闭的死端口。"""
    if not proxy_url:
        return False
    parsed = urlparse(proxy_url)
    host = parsed.hostname
    if not host:
        return False
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        with socket.create_connection((host, port), timeout=timeout_s):
            return True
    except OSError:
        return False


def resolve_active_proxy(
    override: str = "",
    *,
    probe_timeout_s: float = 0.3,
    check_alive: bool = True,
) -> str:
    """实时计算当前应使用的代理 URL（空字符串表示直连 / 走 TUN）。

    优先级：
    1. override 为 off/none/direct/false -> 强制禁用（返回 ""）
    2. override 为具体地址 -> 规范化并探活
    3. override 为空 -> 实时读取 Windows 系统代理并探活
    """
    ov = (override or "").strip()
    if ov:
        if ov.lower() in _DISABLE_TOKENS:
            return ""
        cand = normalize_proxy_url(ov)
        if not cand:
            return ""
        if check_alive and not is_proxy_port_alive(cand, timeout_s=probe_timeout_s):
            logger.debug(f"手动覆盖代理 {cand} 当前未监听，自动回退直连")
            return ""
        return cand

    enabled, sys_proxy = read_windows_system_proxy()
    if not enabled or not sys_proxy:
        return ""
    if check_alive and not is_proxy_port_alive(sys_proxy, timeout_s=probe_timeout_s):
        logger.debug(f"系统代理 {sys_proxy} 已启用但端口未监听，自动回退直连")
        return ""
    return sys_proxy


def resolve_llm_proxy(
    llm_use_proxy: str = "system",
    proxy_override: str = "",
    *,
    probe_timeout_s: float = 0.3,
    check_alive: bool = True,
) -> str:
    """按 LLM_USE_PROXY 配置解析本次 LLM 调用的实时代理。"""
    mode = (llm_use_proxy or "system").strip()
    low = mode.lower()
    if not low or low == "system":
        return resolve_active_proxy(proxy_override, probe_timeout_s=probe_timeout_s, check_alive=check_alive)
    if low in _DISABLE_TOKENS:
        return ""
    cand = normalize_proxy_url(mode)
    if not cand:
        return ""
    if check_alive and not is_proxy_port_alive(cand, timeout_s=probe_timeout_s):
        logger.debug(f"LLM 自定义代理 {cand} 当前未监听，自动回退直连")
        return ""
    return cand


def wait_for_system_proxy_on_startup(override: str = "", max_wait_s: float = 6.0) -> str:
    """启动时温和检查系统代理：仅当已开启但端口未就绪时最多等 max_wait_s 秒。"""
    ov = (override or "").strip()
    if ov:
        if ov.lower() in _DISABLE_TOKENS:
            return ""
        target = normalize_proxy_url(ov)
    else:
        enabled, target = read_windows_system_proxy()
        if not enabled or not target:
            return ""

    if not target:
        return ""
    if is_proxy_port_alive(target, timeout_s=0.3):
        return target

    logger.info(f"检测到代理 {target} 已开启但端口尚未就绪，温和等待最多 {int(max_wait_s)}s...")
    deadline = time.monotonic() + max_wait_s
    while time.monotonic() < deadline:
        time.sleep(0.5)
        if is_proxy_port_alive(target, timeout_s=0.3):
            logger.info(f"代理 {target} 已就绪")
            return target
    logger.warning(f"代理 {target} 在 {int(max_wait_s)}s 内未就绪，继续以直连/TUN 模式启动")
    return ""


def clean_process_proxy_env() -> None:
    """清理当前进程继承的陈旧静态代理环境变量，防止第三方库误连失效端口。"""
    removed = []
    for k in _PROXY_ENV_KEYS:
        if k in os.environ:
            os.environ.pop(k, None)
            removed.append(k)
    if removed:
        logger.info(f"已屏蔽进程内陈旧代理环境变量: {', '.join(removed)}")


def build_clean_subprocess_env(
    base_env: dict[str, str] | None = None,
    *,
    active_proxy: str = "",
) -> dict[str, str]:
    """构造子进程干净环境：先清除陈旧代理变量，再按实时结果注入或留空。"""
    env = dict(os.environ if base_env is None else base_env)
    for k in _PROXY_ENV_KEYS:
        env.pop(k, None)
    if active_proxy:
        env["HTTP_PROXY"] = active_proxy
        env["HTTPS_PROXY"] = active_proxy
        env["http_proxy"] = active_proxy
        env["https_proxy"] = active_proxy
    return env


def is_overseas_url(url: str) -> bool:
    """判断目标 URL 是否属于依赖代理或 TUN 的常见海外服务。"""
    host = (urlparse(url).hostname or "").lower()
    if not host:
        return False
    return any(host == d or host.endswith(f".{d}") for d in _OVERSEAS_HOSTS)


def is_network_timeout_or_conn_error(exc: Exception) -> bool:
    """判断异常是否为网络连接超时、握手重置或不可达错误。"""
    msg = f"{type(exc).__name__}: {exc}".lower()
    keywords = (
        "timed out",
        "timeout",
        "connecttimeout",
        "connectionerror",
        "apiconnectionerror",
        "apitimeouterror",
        "connection refused",
        "connection reset",
        "could not resolve",
        "failed to connect",
        "curl: (28)",
        "curl: (7)",
        "curl: (35)",
        "curl: (56)",
        "err_connection_timed_out",
        "err_connection_reset",
        "err_timed_out",
        "net::err_",
        "ssl_connect",
        "proxyerror",
    )
    return any(k in msg for k in keywords)


def format_overseas_timeout_hint(url: str, exc: Exception, *, active_proxy: str) -> str | None:
    """当访问海外站点超时且当前无活动系统代理时，生成明确可执行的中文提示。"""
    if active_proxy:
        return None
    if is_overseas_url(url) and is_network_timeout_or_conn_error(exc):
        return "连接海外超时，请确认代理或 TUN 已开启后重发"
    return None
