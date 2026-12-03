"""服务主入口：支持 --check 自检、--ws-probe 长连接探测、单实例锁与守护运行。"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import threading
import time
from pathlib import Path

from loguru import logger

from kb_daemon.config import configure_logging, load_settings
from kb_daemon.db import StateDB
from kb_daemon.feishu_bot import FeishuBotService
from kb_daemon.llm_deepseek import DeepSeekClient
from kb_daemon.lock_utils import SingleInstanceLock
from kb_daemon.net_proxy import (
    clean_process_proxy_env,
    read_windows_system_proxy,
    resolve_active_proxy,
    resolve_llm_proxy,
    wait_for_system_proxy_on_startup,
)
from kb_daemon.queues import TaskScheduler


def cleanup_stale_tmp_work(tmp_dir: Path) -> int:
    """清理上次异常断电或强杀可能残留的历史 tmp_work 子目录。"""
    if not tmp_dir.is_dir():
        return 0
    removed = 0
    for child in list(tmp_dir.iterdir()):
        try:
            if child.is_dir():
                shutil.rmtree(child, ignore_errors=True)
            else:
                child.unlink(missing_ok=True)
            removed += 1
        except Exception as exc:
            logger.debug(f"清理历史临时产物失败 ({child}): {exc}")
    return removed


def _is_daemon_lock_busy(lock_path: Path) -> bool:
    return SingleInstanceLock.is_locked(lock_path)


def run_check() -> int:
    clean_process_proxy_env()
    settings = load_settings()
    configure_logging(settings.log_dir, secrets=settings.secret_values())
    db = StateDB(settings.db_path)
    bot = FeishuBotService(settings, db)
    feishu_auth = bot.check_credentials()
    sys_enabled, sys_raw = read_windows_system_proxy()
    active_proxy = resolve_active_proxy(settings.proxy_override)
    llm_active_proxy = resolve_llm_proxy(settings.llm_use_proxy, settings.proxy_override)

    report = {
        "vault_root_exists": settings.vault_root.exists(),
        "vext_exe_exists": settings.vext_exe.is_file(),
        "cover_script_exists": settings.cover_script.is_file(),
        "twitter_exe_exists": settings.twitter_exe.is_file(),
        "llm_base_url": settings.llm_base_url,
        "llm_model": settings.llm_model,
        "llm_thinking_mode": settings.llm_thinking_mode,
        "llm_reasoning_effort": settings.llm_reasoning_effort or "(default)",
        "llm_use_proxy": settings.llm_use_proxy,
        "llm_key_configured": bool(settings.llm_api_key),
        "proxy_override": settings.proxy_override or "(跟随系统)",
        "system_proxy_enabled": sys_enabled,
        "system_proxy_server": sys_raw or "(未配置)",
        "active_proxy": active_proxy or "(直连/TUN)",
        "llm_active_proxy": llm_active_proxy or "(直连/TUN)",
        "daemon_already_running": _is_daemon_lock_busy(settings.lock_path),
        "feishu_auth": feishu_auth,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    db.close()
    return 0 if feishu_auth.get("code") == 0 else 1


def run_ws_probe(seconds: int) -> int:
    clean_process_proxy_env()
    settings = load_settings()
    configure_logging(settings.log_dir, secrets=settings.secret_values())
    db = StateDB(settings.db_path)
    bot = FeishuBotService(settings, db)
    ws_client = bot.build_ws_client()

    err_holder: list[str] = []

    def _run():
        try:
            ws_client.start()
        except Exception as exc:
            err_holder.append(repr(exc))

    th = threading.Thread(target=_run, daemon=True)
    th.start()
    time.sleep(seconds)
    alive = th.is_alive()
    print(json.dumps({"ws_thread_alive": alive, "errors": err_holder, "probed_seconds": seconds}, ensure_ascii=False))
    db.close()
    return 0 if (alive and not err_holder) else 1


def run_daemon() -> int:
    clean_process_proxy_env()
    settings = load_settings()
    configure_logging(settings.log_dir, secrets=settings.secret_values())

    instance_lock = SingleInstanceLock(settings.lock_path)
    if not instance_lock.acquire():
        logger.warning(f"检测到已有飞书知识库守护进程在运行（锁文件被占用: {settings.lock_path}），本次启动自动退出防双开")
        return 2

    db: StateDB | None = None
    llm: DeepSeekClient | None = None
    scheduler: TaskScheduler | None = None
    try:
        cleaned = cleanup_stale_tmp_work(settings.tmp_dir)
        if cleaned > 0:
            logger.info(f"已清理上次异常遗留的 {cleaned} 个 tmp_work 临时项")

        active_proxy = wait_for_system_proxy_on_startup(settings.proxy_override, max_wait_s=6.0)
        logger.info(f"当前网络出口模式: {active_proxy if active_proxy else '直连 / TUN 虚拟网卡'}")
        logger.info(
            f"当前 LLM 配置: model={settings.llm_model} | base_url={settings.llm_base_url} | "
            f"thinking={settings.llm_thinking_mode} | effort={settings.llm_reasoning_effort or 'default'} | "
            f"llm_proxy={settings.llm_use_proxy}"
        )

        db = StateDB(settings.db_path)
        llm = DeepSeekClient(
            api_key=settings.llm_api_key,
            base_url=settings.llm_base_url,
            model=settings.llm_model,
            max_retries=settings.llm_max_retries,
            thinking_mode=settings.llm_thinking_mode,
            reasoning_effort=settings.llm_reasoning_effort,
            llm_use_proxy=settings.llm_use_proxy,
            proxy_override=settings.proxy_override,
        )
        bot = FeishuBotService(settings, db)
        scheduler = TaskScheduler(settings=settings, db=db, llm=llm, reply_fn=bot.reply_message)
        bot.attach_scheduler(scheduler)

        logger.info("检查上次异常中断遗留的未完成任务...")
        try:
            scheduler.replay_unfinished_tasks(resolver_fn=bot._resolve_parent)
        except Exception as exc:
            logger.warning(f"恢复未完成任务异常: {exc}")

        logger.info("飞书知识库守护服务启动，开始 72 小时开机回补...")
        try:
            bot.backfill_recent_messages()
        except Exception as exc:
            logger.warning(f"开机回补阶段异常（不影响实时监听）: {exc}")

        logger.info("正在建立飞书 WebSocket 长连接...")
        bot.start_ws_forever()
        return 0
    except KeyboardInterrupt:
        logger.info("收到停止信号，正在安全退出守护服务...")
        return 0
    finally:
        if scheduler is not None:
            scheduler.shutdown()
        if llm is not None:
            llm.close()
        if db is not None:
            db.close()
        instance_lock.release()


def main(argv: list[str] | None = None) -> int:
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8", errors="replace")
    elif hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8", errors="replace")
    elif hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description="飞书 -> Obsidian 个人知识库常驻守护服务")
    parser.add_argument("--check", action="store_true", help="检查环境、工具链、LLM、代理与飞书凭证有效性")
    parser.add_argument("--ws-probe", type=int, default=0, help="探测飞书长连接握手指定秒数后退出")
    args = parser.parse_args(argv)

    if args.check:
        return run_check()
    if args.ws_probe > 0:
        return run_ws_probe(args.ws_probe)
    return run_daemon()


if __name__ == "__main__":
    raise SystemExit(main())
