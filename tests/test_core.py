from __future__ import annotations

import json
import os
import tomllib
import types
from pathlib import Path

from loguru import logger

from kb_daemon.config import (
    Settings,
    clear_log_secrets,
    configure_logging,
    load_settings,
    register_log_secrets,
    sanitize_log_text,
)
from kb_daemon.db import StateDB
from kb_daemon.feishu_bot import describe_unsupported_msg_type, extract_feishu_text
from kb_daemon.llm_deepseek import DeepSeekClient, VideoAnalysisResult, _build_local_quote_block
from kb_daemon.main import SingleInstanceLock, cleanup_stale_tmp_work
from kb_daemon.net_proxy import (
    build_clean_subprocess_env,
    format_overseas_timeout_hint,
    parse_windows_proxy_server,
    resolve_active_proxy,
    resolve_llm_proxy,
)
from kb_daemon.processors import video_pipeline
from kb_daemon.queues import TaskScheduler
from kb_daemon.router import canonicalize_url, classify_url, parse_message
from kb_daemon.scrapers.ego_worker import EgoVideoResult
from kb_daemon.scrapers.web_headless import _build_orig_and_fallback_url, _resolve_platform_referer
from kb_daemon.vault_writer import (
    STEM_PLACEHOLDER,
    append_remark_to_note,
    commit_note_atomically,
)


def _make_settings(tmp_path: Path, **overrides) -> Settings:
    defaults = dict(
        project_root=tmp_path / "proj",
        vault_root=tmp_path / "vault",
        video_dir_name="视频解析文件夹",
        article_dir_name="图文收藏文件夹",
        text_dir_name="文字摘录文件夹",
        vext_exe=tmp_path / "vext.exe",
        vext_python=tmp_path / "python.exe",
        cover_script=tmp_path / "cover.py",
        twitter_exe=tmp_path / "twitter.exe",
        ego_server_name="",
        proxy_override="",
        request_timeout_s=20,
        llm_api_key="sk-test-1234567890",
        llm_base_url="https://api.deepseek.com",
        llm_model="deepseek-flash",
        llm_thinking_mode="deepseek",
        llm_reasoning_effort="",
        llm_use_proxy="system",
        video_thinking=True,
        article_thinking=False,
        text_thinking=False,
        long_timeline_chars=25000,
        llm_max_retries=1,
        long_video_minutes=45,
        long_video_mb=400,
        pre_download_timeout_s=60,
        feishu_app_id="cli_x",
        feishu_app_secret="sec_x_secret_999",
        backfill_hours=72,
        twitter_auth_token="",
        twitter_ct0="",
    )
    defaults.update(overrides)
    return Settings(**defaults)


def test_parse_message_remark_and_dirty_share_noise():
    msg1 = "0.79 复制打开抖音，看看【某UP的作品】 https://v.douyin.com/abc123/ // 这个架构图很实用"
    p1 = parse_message(msg1)
    assert p1.urls == ["https://v.douyin.com/abc123/"]
    assert p1.remark == "这个架构图很实用"
    assert "复制打开抖音" not in p1.clean_text

    msg2 = "https://www.bilibili.com/video/BV1MJVb6cETR/"
    p2 = parse_message(msg2)
    assert p2.urls == ["https://www.bilibili.com/video/BV1MJVb6cETR/"]
    assert p2.remark is None

    msg3 = "看看这两篇 https://x.com/a/status/1 和 https://www.xiaoheihe.cn/app/bbs/link/2 // 对比一下"
    p3 = parse_message(msg3)
    assert len(p3.urls) == 2
    assert p3.remark == "对比一下"

    msg4 = "https://v.douyin.com/s0pYiAbl_9M/ 复制此链接，打开Dou音搜索，直接观看视频！//示例备注测试"
    p4 = parse_message(msg4)
    assert p4.urls == ["https://v.douyin.com/s0pYiAbl_9M/"]
    assert p4.remark == "示例备注测试"

    msg5 = "https://example.com/a//b"
    p5 = parse_message(msg5)
    assert p5.urls == ["https://example.com/a//b"]
    assert p5.remark is None


def test_canonicalize_and_classify():
    u1 = canonicalize_url("https://www.bilibili.com/video/BV1MJVb6cETR/?spm_id_from=333.1007&p=2")
    assert u1 == "https://www.bilibili.com/video/BV1MJVb6cETR?p=2"
    assert classify_url(u1) == "video"

    u2 = canonicalize_url("https://mp.weixin.qq.com/s?__biz=MzA=&mid=123&idx=1&sn=abc&chksm=xyz")
    assert "mid=123" in u2 and "chksm" not in u2
    assert classify_url(u2) == "article"

    assert classify_url("https://www.bilibili.com/opus/1234567890") == "article"
    assert classify_url("https://www.douyin.com/note/73829102") == "article"


def test_vault_writer_remark_positions_and_sentinel_safety(tmp_path: Path):
    # 1. 无逐字稿块的图文笔记：备注落在文档最末尾，且正文里的 {stem} 字面量不受影响
    art_dir = tmp_path / "图文收藏文件夹"
    img_src = tmp_path / "pic.jpg"
    img_src.write_bytes(b"fake_jpg_bytes")

    md_art = (
        "# 测试笔记一\n\n"
        "> [!info] 图文档案\n"
        "> - **原标题**：测试\n\n"
        "---\n\n"
        f"正文示例代码：`f'{{stem}}.md'` ![图](./assets/{STEM_PLACEHOLDER}_img_01.jpg)\n"
    )
    p1, assets1 = commit_note_atomically(
        target_dir=art_dir,
        title_for_filename="测试 笔记/一：全角《书名号》？",
        markdown_template=md_art,
        staged_assets=[(img_src, f"{STEM_PLACEHOLDER}_img_01.jpg")],
    )
    assert p1.name == "001_测试_笔记_一_全角_书名号.md"
    assert assets1 is not None and (assets1 / "001_测试_笔记_一_全角_书名号_img_01.jpg").is_file()
    content1 = p1.read_text(encoding="utf-8")
    assert not content1.startswith("---")
    assert "`f'{stem}.md'`" in content1
    assert "![图](./assets/001_测试_笔记_一_全角_书名号_img_01.jpg)" in content1

    # 无逐字稿块时追加两次备注，都落在文档末尾且只生成一个 [!tip] 块
    assert append_remark_to_note(p1, "第一条追评", ts_label="2026-12-03 01:00")
    assert append_remark_to_note(p1, "第二条追评", ts_label="2026-12-03 01:05")
    updated_art = p1.read_text(encoding="utf-8")
    assert updated_art.count("> [!tip] 我的灵感与备注") == 1
    assert updated_art.index("正文示例代码") < updated_art.index("> [!tip] 我的灵感与备注")
    assert updated_art.rstrip().endswith("> - `2026-12-03 01:05` 第二条追评")

    # 2. 有 > [!quote]- 逐字稿的视频笔记：事后追加备注插在 > [!quote]- 正上方
    vid_dir = tmp_path / "视频解析文件夹"
    md_vid = (
        "# 视频测试\n\n"
        "> [!info] 视频档案\n"
        "> - **原视频标题**：视频\n\n"
        "## 一、 核心内容\n\n正文内容。\n\n"
        "---\n\n"
        "> [!quote]- 原始解析数据参考（完整口播与画面细节，点击展开）\n"
        "> - `[00:00]` 第一句。\n"
    )
    pv, _ = commit_note_atomically(
        target_dir=vid_dir,
        title_for_filename="视频测试",
        markdown_template=md_vid,
    )
    assert append_remark_to_note(pv, "视频灵感A", ts_label="2026-12-03 01:10")
    assert append_remark_to_note(pv, "视频灵感B", ts_label="2026-12-03 01:12")
    updated_vid = pv.read_text(encoding="utf-8")
    assert updated_vid.count("> [!tip] 我的灵感与备注") == 1
    pos_body = updated_vid.index("正文内容。")
    pos_tip = updated_vid.index("> [!tip] 我的灵感与备注")
    pos_quote = updated_vid.index("> [!quote]- 原始解析数据参考")
    assert pos_body < pos_tip < pos_quote
    assert "> - `2026-12-03 01:10` 视频灵感A" in updated_vid
    assert "> - `2026-12-03 01:12` 视频灵感B" in updated_vid

    # 序号顺延至 002
    p2, _ = commit_note_atomically(
        target_dir=art_dir,
        title_for_filename="第二篇",
        markdown_template="# 第二篇\n",
    )
    assert p2.name == "002_第二篇.md"


def test_state_db_idempotency_and_multi_notes(tmp_path: Path):
    db = StateDB(tmp_path / "state.db")
    try:
        assert db.enqueue_task_if_new(feishu_msg_id="om_1", chat_id="oc_1", parent_msg_id=None, raw_text="hi")
        assert not db.enqueue_task_if_new(feishu_msg_id="om_1", chat_id="oc_1", parent_msg_id=None, raw_text="hi")
        assert db.get_task_status("om_1") == "pending"

        db.record_note(
            feishu_msg_id="om_1",
            canonical_url="https://example.com/1",
            content_type="article",
            title="A",
            note_path=tmp_path / "001_A.md",
            asset_dir=None,
        )
        db.record_note(
            feishu_msg_id="om_1",
            canonical_url="https://example.com/2",
            content_type="article",
            title="B",
            note_path=tmp_path / "002_B.md",
            asset_dir=None,
        )
        notes = db.find_notes_by_msg_id("om_1")
        assert len(notes) == 2
        assert db.find_note_by_any_url(["https://missing", "https://example.com/2"]) is not None
        db.set_kv("p2p_chat_id", "oc_1")
        assert db.get_kv("p2p_chat_id") == "oc_1"

        db.record_bot_reply("om_bot_reply_1", "om_1")
        matched_notes, matched_user_id = db.find_notes_by_msg_or_reply("om_bot_reply_1")
        assert matched_user_id == "om_1"
        assert len(matched_notes) == 2

        db.update_task_status("om_1", "running")
        assert db.get_task_status("om_1") == "running"
        recovered = db.recover_unfinished_tasks()
        assert len(recovered) == 1 and recovered[0]["feishu_msg_id"] == "om_1"
    finally:
        db.close()


def test_image_orig_url_and_platform_referer():
    orig_x, raw_x = _build_orig_and_fallback_url("https://pbs.twimg.com/media/AbcDef?format=jpg&name=medium")
    assert "name=orig" in orig_x and "name=medium" in raw_x
    assert _resolve_platform_referer(orig_x, "") == "https://x.com/"

    # 小红书不硬砍 !nd_...，仅去掉 ?imageView2
    orig_xhs, raw_xhs = _build_orig_and_fallback_url("https://sns-webpic-qc.xhscdn.com/2026/abc!nd_dft_wlteh_webp_3?imageView2/2/w/1080")
    assert "!nd_dft_wlteh_webp_3" in orig_xhs and "imageView2" not in orig_xhs
    assert _resolve_platform_referer(orig_xhs, "") == "https://www.xiaohongshu.com/"

    assert _resolve_platform_referer("https://i0.hdslb.com/bfs/new_dyn/1.jpg", "") == "https://www.bilibili.com/"
    assert _resolve_platform_referer("https://mmbiz.qpic.cn/sz_mmbiz_jpg/1/640?wx_fmt=jpeg&tp=webp", "") == "https://mp.weixin.qq.com/"


def test_classify_url_douyin_variants():
    assert classify_url("https://v.douyin.com/abc123/") == "video"
    assert classify_url("https://m.douyin.com/share/video/73829102") == "video"
    assert classify_url("https://www.iesdouyin.com/share/video/73829102/") == "video"
    assert classify_url("https://www.douyin.com/note/73829102") == "article"


def test_quote_block_no_dead_links_and_visual_notes():
    timeline_md = (
        "# 测试标题\n\n"
        "### [#001 · 00:00]（scene · `contact_sheet_01.jpg` [0,0] · [原图](frames/frame_001.jpg)）\n"
        "- `00:00` 第一句口播内容。\n"
        "- `00:18` 第二句讲架构设计。\n"
        "- *（该画面窗口内无口播/字幕）*\n"
    )
    block = _build_local_quote_block(
        timeline_md,
        {"width": 1080, "height": 1920, "fps": 30.0, "text_route": "asr"},
        visual_notes=[{"ts": "00:19", "note": "展示三层架构对比图"}],
        asr_note="已校对专业词",
    )
    assert "frames/frame_001.jpg" not in block
    assert "无口播/字幕" not in block
    assert "> - `[00:00]` 第一句口播内容。" in block
    assert "> - `[00:18]` 第二句讲架构设计。 `[画面：展示三层架构对比图]`" in block
    assert "已校对专业词" in block


def test_ensure_four_timestamps():
    ts = video_pipeline._ensure_four_timestamps(["00:05"], duration_s=100.0)
    assert len(ts) == 4
    assert ts == sorted(ts)


def test_dynamic_proxy_parsing_resolution_and_env(monkeypatch):
    from kb_daemon import net_proxy

    # 1. 多格式 ProxyServer 解析
    assert parse_windows_proxy_server("127.0.0.1:7897") == "http://127.0.0.1:7897"
    assert parse_windows_proxy_server("http://127.0.0.1:10808") == "http://127.0.0.1:10808"
    assert parse_windows_proxy_server("http=127.0.0.1:7890;https=127.0.0.1:7891;ftp=127.0.0.1:7892") == "http://127.0.0.1:7891"
    assert parse_windows_proxy_server("socks=127.0.0.1:1080") == "socks5://127.0.0.1:1080"
    assert parse_windows_proxy_server("") == ""

    # 2. 跟随系统：开启且端口存活 -> 返回系统代理
    monkeypatch.setattr(net_proxy, "read_windows_system_proxy", lambda: (True, "http://127.0.0.1:17897"))
    monkeypatch.setattr(net_proxy, "is_proxy_port_alive", lambda url, timeout_s=0.3: url == "http://127.0.0.1:17897")
    assert resolve_active_proxy("") == "http://127.0.0.1:17897"

    # 3. 跟随系统：开启但端口死掉 -> 自动回退直连
    monkeypatch.setattr(net_proxy, "is_proxy_port_alive", lambda url, timeout_s=0.3: False)
    assert resolve_active_proxy("") == ""

    # 4. 系统代理关闭 -> 直连
    monkeypatch.setattr(net_proxy, "read_windows_system_proxy", lambda: (False, "http://127.0.0.1:17897"))
    monkeypatch.setattr(net_proxy, "is_proxy_port_alive", lambda url, timeout_s=0.3: True)
    assert resolve_active_proxy("") == ""

    # 5. 手动覆盖模式（off 强制直连 / 自定义端口）
    monkeypatch.setattr(net_proxy, "read_windows_system_proxy", lambda: (True, "http://127.0.0.1:7897"))
    assert resolve_active_proxy("off") == ""
    assert resolve_active_proxy("127.0.0.1:20809") == "http://127.0.0.1:20809"

    # 6. LLM_USE_PROXY（system / off / 自定义）
    assert resolve_llm_proxy("system", "") == "http://127.0.0.1:7897"
    assert resolve_llm_proxy("off", "") == ""
    assert resolve_llm_proxy("http://127.0.0.1:19999", "") == "http://127.0.0.1:19999"

    # 7. 子进程环境屏蔽陈旧变量
    dirty_base = {"HTTP_PROXY": "http://127.0.0.1:9999", "https_proxy": "http://127.0.0.1:9999", "PATH": "C:\\Windows"}
    clean_direct = build_clean_subprocess_env(dirty_base, active_proxy="")
    assert "HTTP_PROXY" not in clean_direct and "https_proxy" not in clean_direct
    clean_proxied = build_clean_subprocess_env(dirty_base, active_proxy="http://127.0.0.1:10808")
    assert clean_proxied["HTTPS_PROXY"] == "http://127.0.0.1:10808"

    # 8. 海外连接超时提示
    hint = format_overseas_timeout_hint("https://x.com/user/status/1", TimeoutError("timed out"), active_proxy="")
    assert hint == "连接海外超时，请确认代理或 TUN 已开启后重发"
    assert format_overseas_timeout_hint("https://www.bilibili.com/video/BV1", TimeoutError("timed out"), active_proxy="") is None
    assert format_overseas_timeout_hint("https://x.com/user/status/1", TimeoutError("timed out"), active_proxy="http://127.0.0.1:7897") is None


def test_generic_llm_config_and_thinking_mode(tmp_path: Path, monkeypatch):
    # 验证通用 LLM_* 优先于旧 DEEPSEEK_*，以及非 deepseek 平台绝不注入 extra_body
    proj = tmp_path / "proj"
    (proj / "config").mkdir(parents=True, exist_ok=True)
    (proj / "config" / "settings.toml").write_text(
        """
[vault]
root = "C:\\\\tmp"
video_dir = "v"
article_dir = "a"
text_dir = "t"
[tools]
vext_exe = "vext.exe"
vext_python = "python.exe"
cover_script = "cover.py"
twitter_exe = "twitter.exe"
ego_server_name = ""
[network]
proxy = ""
[llm]
base_url = "https://api.deepseek.com"
model = "deepseek-flash"
thinking_mode = "deepseek"
use_proxy = "system"
[video]
long_video_minutes = 45
[feishu]
backfill_hours = 72
""",
        encoding="utf-8",
    )
    gemini_fake_key = "AIzaSy" + "GenericGeminiKey1234567890"
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-legacy-11111111")
    monkeypatch.setenv("LLM_API_KEY", gemini_fake_key)
    monkeypatch.setenv("LLM_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/openai/")
    monkeypatch.setenv("LLM_MODEL", "gemini-2.5-flash")
    monkeypatch.setenv("LLM_THINKING_MODE", "off")
    monkeypatch.setenv("LLM_USE_PROXY", "off")

    s = load_settings(proj)
    assert s.llm_api_key == gemini_fake_key
    assert s.llm_base_url == "https://generativelanguage.googleapis.com/v1beta/openai/"
    assert s.llm_model == "gemini-2.5-flash"
    assert s.llm_thinking_mode == "off"
    assert s.llm_use_proxy == "off"

    gemini_client = DeepSeekClient(
        api_key=s.llm_api_key,
        base_url=s.llm_base_url,
        model=s.llm_model,
        thinking_mode="off",
    )
    kw_off = gemini_client._build_chat_kwargs([{"role": "user", "content": "hi"}], thinking=True, max_tokens=1024)
    assert "extra_body" not in kw_off

    ds_client = DeepSeekClient(
        api_key="sk-ds-123456789",
        base_url="https://api.deepseek.com",
        model="deepseek-flash",
        thinking_mode="deepseek",
    )
    kw_on = ds_client._build_chat_kwargs([{"role": "user", "content": "hi"}], thinking=True, max_tokens=1024)
    assert kw_on["extra_body"] == {"thinking": {"type": "enabled"}}
    kw_disabled = ds_client._build_chat_kwargs([{"role": "user", "content": "hi"}], thinking=False, max_tokens=1024)
    assert kw_disabled["extra_body"] == {"thinking": {"type": "disabled"}}


def test_log_sanitization_and_exception_traceback(tmp_path: Path):
    clear_log_secrets()
    register_log_secrets("my_feishu_secret_987654")
    fake_g_key = "AIzaSy" + "AbcDefGhIjKlMnOpQrStUv"
    try:
        raw = (
            "key1=sk-abcdef1234567890 "
            f"key2={fake_g_key} "
            "key3=bce-v3/ALTAK-123456789/abcdef123456 "
            "sec=my_feishu_secret_987654 "
            "auth_token=tok_secret_value_123 ct0=ct0_secret_value_456 "
            "url=https://example.com/a?token=secret123"
        )
        safe = sanitize_log_text(raw)
        assert "sk-abcdef" not in safe
        assert "AIzaSyAbc" not in safe
        assert "ALTAK-123456" not in safe
        assert "my_feishu_secret_987654" not in safe
        assert "tok_secret_value_123" not in safe
        assert "ct0_secret_value_456" not in safe
        assert "token=secret123" not in safe

        log_dir = tmp_path / "logs"
        configure_logging(log_dir, secrets=["my_feishu_secret_987654"])
        try:
            raise ValueError(f"boom with {fake_g_key} and my_feishu_secret_987654")
        except ValueError:
            logger.exception("测试异常堆栈落盘")

        log_text = (log_dir / "daemon.log").read_text(encoding="utf-8")
        assert "Traceback (most recent call last):" in log_text
        assert "ValueError: boom with" in log_text
        assert fake_g_key not in log_text
        assert "my_feishu_secret_987654" not in log_text
    finally:
        logger.remove()
        clear_log_secrets()


def test_single_instance_lock_and_tmp_cleanup(tmp_path: Path):
    lock_file = tmp_path / "data" / "daemon.lock"
    lock1 = SingleInstanceLock(lock_file)
    lock2 = SingleInstanceLock(lock_file)
    assert lock1.acquire() is True
    try:
        assert lock2.acquire() is False
    finally:
        lock1.release()
    assert lock2.acquire() is True
    lock2.release()

    tmp_work = tmp_path / "tmp_work"
    (tmp_work / "vid_stale").mkdir(parents=True)
    (tmp_work / "vid_stale" / "big.mp4").write_bytes(b"123")
    assert cleanup_stale_tmp_work(tmp_work) == 1
    assert list(tmp_work.iterdir()) == []


def test_feishu_extract_post_lang_and_interactive_card():
    post_wrapped = json.dumps(
        {
            "zh_cn": {
                "title": "标题测试",
                "content": [
                    [{"tag": "text", "text": "看这篇文章 "}, {"tag": "a", "text": "链接", "href": "https://example.com/post"}]
                ],
            }
        },
        ensure_ascii=False,
    )
    txt = extract_feishu_text("post", post_wrapped)
    assert "标题测试" in txt and "https://example.com/post" in txt

    card_json = json.dumps(
        {
            "header": {"title": {"tag": "plain_text", "content": "分享卡片标题"}},
            "elements": [
                {"tag": "markdown", "content": "卡片正文简介"},
                {"tag": "action", "actions": [{"tag": "button", "url": "https://www.bilibili.com/video/BV1xx411c7mD"}]},
            ],
        },
        ensure_ascii=False,
    )
    card_txt = extract_feishu_text("interactive", card_json)
    assert "分享卡片标题" in card_txt and "https://www.bilibili.com/video/BV1xx411c7mD" in card_txt
    assert describe_unsupported_msg_type("image") == "图片"


def test_reply_while_parent_running_and_unsupported_msg(tmp_path: Path, monkeypatch):
    db = StateDB(tmp_path / "state.db")
    replies: list[tuple[str, str]] = []
    settings = _make_settings(tmp_path)
    sched = TaskScheduler(
        settings=settings,
        db=db,
        llm=None,
        reply_fn=lambda mid, text: (replies.append((mid, text)), "om_bot_1")[1],
    )
    try:
        # 1. 原消息仍在 running，引用追评应提示等待，不重复派发解析
        db.enqueue_task_if_new(feishu_msg_id="om_vid", chat_id="oc_1", parent_msg_id=None, raw_text="https://www.bilibili.com/video/BV1xx")
        db.update_task_status("om_vid", "running")

        dispatched_urls = []
        monkeypatch.setattr(sched, "_dispatch_urls_task", lambda **kw: dispatched_urls.append(kw))
        sched.submit_message(
            feishu_msg_id="om_reply_early",
            chat_id="oc_1",
            raw_text="早点补个备注",
            parent_msg_id="om_vid",
            parent_raw_text="https://www.bilibili.com/video/BV1xx",
        )
        sched.fast_pool.shutdown(wait=True)
        assert dispatched_urls == []
        assert any("仍在解析中" in txt for _, txt in replies)

        # 2. 不支持类型（如图片）幂等提示一次
        sched2 = TaskScheduler(
            settings=settings,
            db=db,
            llm=None,
            reply_fn=lambda mid, text: (replies.append((mid, text)), "om_bot_2")[1],
        )
        try:
            assert sched2.submit_unsupported_message(feishu_msg_id="om_img", chat_id="oc_1", msg_type="image", label="图片") is True
            assert sched2.submit_unsupported_message(feishu_msg_id="om_img", chat_id="oc_1", msg_type="image", label="图片") is False
            sched2.fast_pool.shutdown(wait=True)
            assert any("暂不支持处理「图片」消息" in txt for _, txt in replies)
        finally:
            sched2.shutdown()
    finally:
        sched.shutdown()
        db.close()


def test_vext_runtime_config_dynamic_proxy(tmp_path: Path):
    settings = _make_settings(tmp_path)
    (settings.project_root / "config").mkdir(parents=True, exist_ok=True)
    settings.long_video_config.write_text("[fetcher]\nmax_height = 480\n", encoding="utf-8")

    cfg_on = video_pipeline._build_vext_runtime_config(
        tmp_path / "run_on.toml",
        active_proxy="http://127.0.0.1:10808",
        is_long=True,
        settings=settings,
    )
    parsed_on = tomllib.loads(cfg_on.read_text(encoding="utf-8"))
    assert parsed_on["network"]["proxy"] == "http://127.0.0.1:10808"
    assert parsed_on["fetcher"]["max_height"] == 480

    cfg_off = video_pipeline._build_vext_runtime_config(
        tmp_path / "run_off.toml",
        active_proxy="",
        is_long=False,
        settings=settings,
    )
    parsed_off = tomllib.loads(cfg_off.read_text(encoding="utf-8"))
    assert parsed_off["network"]["proxy"] == ""


def test_video_pipeline_douyin_403_fallback_and_tip_position(tmp_path: Path, monkeypatch):
    settings = _make_settings(tmp_path)
    monkeypatch.setattr(video_pipeline, "_probe_video_meta", lambda url, s: {})

    def fake_download_ego(url: str, work_dir: Path, **kwargs):
        work_dir.mkdir(parents=True, exist_ok=True)
        vid = work_dir / "douyin_ego.mp4"
        vid.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"0" * 70000)
        return EgoVideoResult(
            video_path=vid,
            title="Ego抓取抖音原标题",
            canonical_url="https://www.douyin.com/video/7400000001",
            platform="抖音",
        )

    monkeypatch.setattr(video_pipeline, "download_douyin_video_with_ego", fake_download_ego)

    def fake_run_vext(*, source: str, extract_dir: Path, settings: Settings, **kwargs):
        if source.startswith("http"):
            raise RuntimeError("vext 提取失败: HTTP Error 403: Forbidden")
        extract_dir.mkdir(parents=True, exist_ok=True)
        (extract_dir / "sheets").mkdir(parents=True, exist_ok=True)
        (extract_dir / "timeline.md").write_text("- `00:01` 测试口播内容。\n", encoding="utf-8")
        return {
            "source": {"platform": "local", "title": "douyin_ego", "canonical_url": ""},
            "media": {"duration_s": 60.0, "width": 720, "height": 1280, "fps": 30.0},
            "routes": {"text_route": "asr"},
        }

    monkeypatch.setattr(video_pipeline, "_run_vext", fake_run_vext)
    monkeypatch.setattr(video_pipeline, "_generate_cover", lambda **kwargs: None)

    class DummyLLM:
        def analyze_video(self, **kwargs):
            return VideoAnalysisResult(
                title="抖音测试解析",
                tags=["AI", "测试"],
                cover_timestamps=["00:05"],
                body_markdown="> **全片主线**：主线。\n\n---\n\n## 一、 核心观点\n\n内容。",
                timeline_quote_block="> [!quote]- 原始解析数据参考（完整口播与画面细节，点击展开）\n> - `[00:01]` 测试口播内容。",
            )

    note_path, _asset_dir, title, final_canon = video_pipeline.process_video(
        url="https://v.douyin.com/jdbGlb6EV0g/",
        remark="好视频",
        settings=settings,
        llm=DummyLLM(),
    )
    assert title == "抖音测试解析"
    assert final_canon == "https://www.douyin.com/video/7400000001"
    assert note_path.parent == settings.vault_root / "视频解析文件夹"
    content = note_path.read_text(encoding="utf-8")
    assert "Ego抓取抖音原标题" in content
    assert "抖音 ｜ 时长 `01:00`" in content
    assert "https://www.douyin.com/video/7400000001" in content
    assert "douyin_ego" not in content
    # 验证初始 // 备注落在正文之后、文末折叠逐字稿 (> [!quote]-) 正上方
    assert content.index("## 一、 核心观点") < content.index("> [!tip] 我的灵感与备注") < content.index("> [!quote]- 原始解析数据参考")
    assert list(settings.tmp_dir.glob("*")) == []


def test_bili_long_video_upos_fallback(tmp_path: Path, monkeypatch):
    settings = _make_settings(tmp_path)
    monkeypatch.setattr(video_pipeline, "_resolve_vext_ffmpeg", lambda s: "C:/fake/ffmpeg.exe")
    monkeypatch.setattr(
        video_pipeline.subprocess,
        "run",
        lambda *args, **kwargs: types.SimpleNamespace(
            returncode=1,
            stdout="",
            stderr="ERROR: unable to download video data: HTTP Error 403: Forbidden",
        ),
    )

    def fake_upos(meta, dl_dir: Path, ffmpeg_exe, s):
        out = dl_dir / "source.mkv"
        out.write_bytes(b"fake_mkv")
        return out

    monkeypatch.setattr(video_pipeline, "_bili_upos_pre_download", fake_upos)
    dl_dir = tmp_path / "pre_dl"
    media_path, sub_path = video_pipeline._pre_download_long_video(
        "https://www.bilibili.com/video/BV1qR4y1w7k7",
        dl_dir,
        settings,
        meta={"formats": [{"url": "https://example.com/v.m4s", "vcodec": "avc1", "height": 480}]},
    )
    assert media_path == dl_dir / "source.mkv"
    assert sub_path is None


def test_backfill_floor_ts_and_submit_bool(tmp_path: Path, monkeypatch):
    db = StateDB(tmp_path / "state.db")
    try:
        db.set_kv("backfill_floor_ts", "1700000000")
        assert db.get_kv("backfill_floor_ts") == "1700000000"

        settings = _make_settings(tmp_path)
        sched = TaskScheduler(settings=settings, db=db, llm=None, reply_fn=lambda *a: None)
        monkeypatch.setattr(sched.fast_pool, "submit", lambda *a, **kw: None)
        try:
            assert sched.submit_message(feishu_msg_id="om_new", chat_id="oc_1", raw_text="测试回补") is True
            assert sched.submit_message(feishu_msg_id="om_new", chat_id="oc_1", raw_text="测试回补") is False
        finally:
            sched.shutdown()
    finally:
        db.close()


def test_x_video_redirect_and_fallback_flow(tmp_path: Path, monkeypatch):
    import pytest
    from kb_daemon import queues as queues_mod
    from kb_daemon.llm_deepseek import ArticleFormatResult
    from kb_daemon.processors import article_pipeline
    from kb_daemon.scrapers.web_headless import ScrapedArticle

    # 1. 平台名归一化支持 X / Twitter
    assert video_pipeline._normalize_platform_name("", "https://x.com/SUOHA_AI/status/123") == "X (Twitter)"

    settings = _make_settings(tmp_path)
    sample_x_video = ScrapedArticle(
        platform="X (Twitter)",
        url="https://x.com/SUOHA_AI/status/2127671743905231056",
        title="梭哈.AI的X动态：感受一下",
        author="梭哈.AI",
        body_with_placeholders="原帖文字说明\n\n{{IMG_01}}",
        image_urls=[],
        referer="https://x.com/",
        has_video=True,
    )
    sample_x_text = ScrapedArticle(
        platform="X (Twitter)",
        url="https://x.com/SUOHA_AI/status/999",
        title="纯图文动态",
        author="梭哈.AI",
        body_with_placeholders="纯图文正文",
        image_urls=[],
        referer="https://x.com/",
        has_video=False,
    )

    class DummyArticleLLM:
        def format_article(self, **kwargs):
            return ArticleFormatResult(
                title="纯图文整理标题",
                tags=["AI"],
                summary="摘要",
                body_markdown="纯图文正文",
            )

    monkeypatch.setattr(article_pipeline, "download_and_verify_images", lambda *a, **kw: {})

    # 2. has_video=True 且 allow_video_redirect=True 抛出 RedirectToVideoError
    monkeypatch.setattr(article_pipeline, "_fetch_article_content", lambda *a, **kw: sample_x_video)
    with pytest.raises(article_pipeline.RedirectToVideoError) as exc_info:
        article_pipeline.process_article(
            url="https://x.com/SUOHA_AI/status/2127671743905231056?s=20",
            remark="X视频",
            settings=settings,
            llm=DummyArticleLLM(),
        )
    assert exc_info.value.url == "https://x.com/SUOHA_AI/status/2127671743905231056"

    # 3. has_video=False 或 allow_video_redirect=False 正常走图文落盘
    monkeypatch.setattr(article_pipeline, "_fetch_article_content", lambda *a, **kw: sample_x_text)
    p_art, _, _, _ = article_pipeline.process_article(
        url="https://x.com/SUOHA_AI/status/999",
        remark=None,
        settings=settings,
        llm=DummyArticleLLM(),
    )
    assert p_art.is_file()

    p_art_forced, _, _, _ = article_pipeline.process_article(
        url="https://x.com/SUOHA_AI/status/2127671743905231056",
        remark=None,
        settings=settings,
        llm=DummyArticleLLM(),
        allow_video_redirect=False,
        pre_scraped=sample_x_video,
    )
    assert p_art_forced.is_file()

    # 4. TaskScheduler 端到端：X 视频推文自动转视频队列并透传 extra_context
    db = StateDB(tmp_path / "state.db")
    replies: list[tuple[str, str]] = []
    captured_video_calls: list[dict] = []

    def fake_process_article(**kwargs):
        if kwargs.get("allow_video_redirect", True):
            raise article_pipeline.RedirectToVideoError(
                "https://x.com/SUOHA_AI/status/2127671743905231056",
                sample_x_video,
            )
        p = settings.category_dir("article") / "003_降级图文.md"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("# 降级图文\n", encoding="utf-8")
        return p, None, "降级图文", kwargs["url"]

    def fake_process_video(**kwargs):
        captured_video_calls.append(kwargs)
        p = settings.category_dir("video") / "001_X视频解析.md"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("# X视频解析\n", encoding="utf-8")
        return p, None, "X视频解析", kwargs["url"]

    monkeypatch.setattr(queues_mod, "process_article", fake_process_article)
    monkeypatch.setattr(queues_mod, "process_video", fake_process_video)

    sched = TaskScheduler(
        settings=settings,
        db=db,
        llm=DummyArticleLLM(),
        reply_fn=lambda mid, txt: (replies.append((mid, txt)), "om_bot_r1")[1],
    )
    try:
        sched.submit_message(
            feishu_msg_id="om_x_vid_1",
            chat_id="oc_1",
            raw_text="https://x.com/SUOHA_AI/status/2127671743905231056?s=20 // X视频",
        )
        sched.fast_pool.shutdown(wait=True)
        sched.video_pool.shutdown(wait=True)

        assert len(captured_video_calls) == 1
        assert captured_video_calls[0]["extra_context"] == "原帖文字说明"
        assert "{{IMG_01}}" not in captured_video_calls[0]["extra_context"]
        assert any("视频已解析：001_X视频解析.md" in t for _, t in replies)
        assert db.find_note_by_url("https://x.com/SUOHA_AI/status/2127671743905231056").content_type == "video"
    finally:
        db.close()

    # 5. TaskScheduler 端到端：X 视频流提取失败（非海外超时）时自动平滑降级回图文收藏
    db2 = StateDB(tmp_path / "state2.db")
    replies2: list[tuple[str, str]] = []
    monkeypatch.setattr(queues_mod, "process_video", lambda **kwargs: (_ for _ in ()).throw(RuntimeError("ffmpeg mux failed")))
    sched2 = TaskScheduler(
        settings=settings,
        db=db2,
        llm=DummyArticleLLM(),
        reply_fn=lambda mid, txt: (replies2.append((mid, txt)), "om_bot_r2")[1],
    )
    try:
        sched2.submit_message(
            feishu_msg_id="om_x_vid_2",
            chat_id="oc_1",
            raw_text="https://x.com/SUOHA_AI/status/2127671743905231056?s=20",
        )
        sched2.fast_pool.shutdown(wait=True)
        sched2.video_pool.shutdown(wait=True)

        assert any("已降级为图文收藏：003_降级图文.md" in t for _, t in replies2)
        assert db2.find_note_by_url("https://x.com/SUOHA_AI/status/2127671743905231056").content_type == "article"
    finally:
        db2.close()


def test_config_store_profiles_memory_and_atomic_env(tmp_path: Path):
    from kb_daemon.config_store import (
        infer_preset_id,
        load_llm_profiles_state,
        parse_env_file,
        read_effective_env_config,
        save_env_atomic,
        save_llm_profiles_state,
    )

    proj = tmp_path / "proj"
    (proj / "config").mkdir(parents=True, exist_ok=True)
    (proj / "config" / "settings.toml").write_text(
        '[network]\nproxy = ""\n[llm]\nbase_url = "https://api.deepseek.com"\nmodel = "deepseek-flash"\n',
        encoding="utf-8",
    )
    old_ds_key = "sk-" + "old-ds-secret-111111"
    gem_test_key = "AIzaSy" + "GeminiTestKey987654321"
    # 1. 模拟老版本 .env（仅含 DEEPSEEK_API_KEY 与自定义保留项）
    (proj / ".env").write_text(
        "FEISHU_APP_ID=cli_demo_123\n"
        "FEISHU_APP_SECRET=sec_demo_999\n"
        f"DEEPSEEK_API_KEY={old_ds_key}\n"
        "CUSTOM_EXTRA_FLAG=keep_me\n",
        encoding="utf-8",
    )

    eff = read_effective_env_config(proj)
    assert eff["llm_api_key"] == old_ds_key
    assert eff["llm_base_url"] == "https://api.deepseek.com"
    assert eff["llm_thinking_mode"] == "deepseek"

    # 首次加载自动从 .env 导入到 data/llm_profiles.json
    state = load_llm_profiles_state(proj)
    assert state["active_preset"] == "deepseek"
    assert state["profiles"]["deepseek"]["api_key"] == old_ds_key
    assert (proj / "data" / "llm_profiles.json").is_file()

    # 2. 切到 Gemini 填写新 Key 并保存生效，应完整记住 DeepSeek 的旧 Key
    state["profiles"]["gemini"]["api_key"] = gem_test_key
    state["profiles"]["gemini"]["model"] = "gemini-2.5-flash"
    state["active_preset"] = "gemini"
    save_llm_profiles_state(proj, state)

    save_env_atomic(
        proj,
        feishu_app_id="cli_demo_123",
        feishu_app_secret="sec_demo_999",
        llm_base_url=state["profiles"]["gemini"]["base_url"],
        llm_api_key=state["profiles"]["gemini"]["api_key"],
        llm_model="gemini-2.5-flash",
        llm_thinking_mode="off",
        llm_use_proxy="system",
        proxy_override="",
        twitter_auth_token="tok_val_12345",
        twitter_ct0="ct0_val_67890",
    )

    parsed_after = parse_env_file(proj / ".env")
    assert parsed_after["LLM_API_KEY"] == gem_test_key
    assert parsed_after["LLM_THINKING_MODE"] == "off"
    assert parsed_after["CUSTOM_EXTRA_FLAG"] == "keep_me"
    # 旧版 DEEPSEEK_* 键已被清理，避免切换/清空时产生回退污染
    assert "DEEPSEEK_API_KEY" not in parsed_after

    # 重新加载，DeepSeek 密钥依然稳稳记住，且当前激活为 Gemini
    reloaded = load_llm_profiles_state(proj)
    assert reloaded["active_preset"] == "gemini"
    assert reloaded["profiles"]["deepseek"]["api_key"] == old_ds_key
    assert reloaded["profiles"]["gemini"]["api_key"] == gem_test_key

    assert infer_preset_id("https://qianfan.baidubce.com/v2") == "qianfan"
    assert infer_preset_id("https://relay.example.com/v1") == "relay"


def test_config_store_secret_redaction_and_error_translation(tmp_path: Path):
    from kb_daemon.config_store import _translate_llm_error, read_recent_logs

    proj = tmp_path / "proj"
    log_dir = proj / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    leak_sk = "sk-" + "shouldnotleak123456"
    leak_gem = "AIzaSy" + "SecretKey123456789012345"
    never_sk = "sk-" + "neverexpose987654321"
    (log_dir / "daemon.log").write_text(
        f"2026-12-03 02:00:00 | INFO | test | key={leak_sk}\n"
        f"2026-12-03 02:00:01 | ERROR | test | gemini={leak_gem}\n",
        encoding="utf-8",
    )
    safe_logs = read_recent_logs(proj, max_lines=10)
    assert leak_sk not in safe_logs
    assert leak_gem not in safe_logs
    assert "REDACTED" in safe_logs

    msg = _translate_llm_error(
        RuntimeError(f"auth failed with {never_sk}"),
        "https://api.deepseek.com",
        "",
    )
    assert never_sk not in msg


def test_config_gui_preset_switch_and_health_render(tmp_path: Path):
    import tkinter as tk

    from kb_daemon.config import clear_log_secrets, sanitize_log_text
    from kb_daemon.config_gui import ConfigApp
    from kb_daemon.config_store import CheckItem

    clear_log_secrets()
    proj = tmp_path / "proj"
    gui_ds_key = "sk-" + "gui-ds-secret-111111"
    gui_gem_key = "AIzaSy" + "GuiGeminiTempKey123456"
    (proj / "config").mkdir(parents=True, exist_ok=True)
    (proj / "config" / "settings.toml").write_text(
        '[vault]\nroot = "C:\\\\tmp"\n[network]\nproxy = ""\n[llm]\nbase_url = "https://api.deepseek.com"\nmodel = "deepseek-flash"\n',
        encoding="utf-8",
    )
    (proj / ".env").write_text(
        "FEISHU_APP_ID=cli_test_1\n"
        "FEISHU_APP_SECRET=sec_test_secret_999\n"
        "LLM_BASE_URL=https://api.deepseek.com\n"
        f"LLM_API_KEY={gui_ds_key}\n"
        "LLM_MODEL=deepseek-flash\n"
        "LLM_THINKING_MODE=deepseek\n",
        encoding="utf-8",
    )

    root = tk.Tk()
    root.withdraw()
    try:
        app = ConfigApp(root, proj)
        # 默认密钥输入框处于隐藏状态
        assert app.entry_llm_key.cget("show") == "•"
        assert app.entry_feishu_secret.cget("show") == "•"
        assert app.selected_preset == "deepseek"
        assert app.var_api_key.get() == gui_ds_key

        # 切换到 Gemini 填入新 Key 并切换推理强度，切回 DeepSeek 各自记忆不丢失
        app._on_select_preset("gemini")
        assert app.selected_preset == "gemini"
        assert app._current_thinking_pair() == ("openai_effort", "")
        assert "gemini-4-hydrogen" in list(app.combo_model.cget("values"))
        app.var_reasoning_choice.set("高强度 / 深度 (high)")
        assert app._current_thinking_pair() == ("openai_effort", "high")
        app.var_api_key.set(gui_gem_key)

        app._on_select_preset("deepseek")
        assert app.var_api_key.get() == gui_ds_key
        assert app._current_thinking_pair() == ("deepseek", "")
        app._on_select_preset("gemini")
        assert app.var_api_key.get() == gui_gem_key
        assert app._current_thinking_pair() == ("openai_effort", "high")

        # 第 4 套预设已升级为 ChatGPT / 中转站
        app._on_select_preset("relay")
        assert "gpt-6.2-sol" in list(app.combo_model.cget("values"))

        # 忙碌期间禁止切换预设卡与重置表单，防止并发修改 profiles_state
        app._busy = True
        app._on_select_preset("gemini")
        assert app.selected_preset == "relay"
        app.var_base_url.set("https://custom.example.com/v1")
        app._on_reset_preset_defaults()
        assert app.var_base_url.get() == "https://custom.example.com/v1"
        app._busy = False

        # 体检报告渲染 6 项无异常
        app._render_check_items(
            [
                CheckItem("后台守护服务", "ok", "正在运行"),
                CheckItem("飞书机器人凭证", "ok", "验证通过"),
                CheckItem("大模型 API 配置", "ok", "DeepSeek 官方"),
                CheckItem("网络与代理出口", "ok", "系统代理"),
                CheckItem("Obsidian 知识库目录", "ok", "可访问"),
                CheckItem("视频解析工具链", "ok", "已就绪"),
            ]
        )
        root.update_idletasks()
        assert len(app._check_row_widgets) == 1

        # 同一 Tk 会话中用 Toplevel 验证无前缀中转站密钥的动态脱敏注册
        proj2 = tmp_path / "proj_relay"
        (proj2 / "config").mkdir(parents=True, exist_ok=True)
        (proj2 / "config" / "settings.toml").write_text(
            '[vault]\nroot = "C:\\\\tmp"\n[network]\nproxy = ""\n[llm]\nbase_url = "https://api.deepseek.com"\nmodel = "deepseek-flash"\n',
            encoding="utf-8",
        )
        (proj2 / ".env").write_text(
            "FEISHU_APP_ID=cli_test_2\n"
            "FEISHU_APP_SECRET=custom_feishu_secret_xyz123\n"
            "LLM_BASE_URL=https://relay.example.com/v1\n"
            "LLM_API_KEY=relay_non_prefix_token_987654\n"
            "LLM_MODEL=gpt-6.2-sol\n",
            encoding="utf-8",
        )
        top = tk.Toplevel(root)
        top.withdraw()
        app2 = ConfigApp(top, proj2)
        assert app2.selected_preset == "relay"
        masked = sanitize_log_text("leaked=relay_non_prefix_token_987654 fs=custom_feishu_secret_xyz123")
        assert "relay_non_prefix_token_987654" not in masked
        assert "custom_feishu_secret_xyz123" not in masked
    finally:
        root.destroy()
        clear_log_secrets()


def test_multi_platform_reasoning_kwargs_and_error_detail():
    import httpx
    from openai import APIStatusError

    from kb_daemon.config_store import _translate_llm_error
    from kb_daemon.llm_deepseek import build_openai_chat_kwargs

    msgs = [{"role": "user", "content": "hi"}]

    # 1. Google Gemini / ChatGPT 默认（不塞任何 extra_body 或多余字段）
    kw_gem_def = build_openai_chat_kwargs(
        model="gemini-4-hydrogen",
        messages=msgs,
        max_tokens=256,
        thinking_mode="openai_effort",
        reasoning_effort="",
    )
    assert "extra_body" not in kw_gem_def
    assert "reasoning_effort" not in kw_gem_def

    # 2. Gemini 4 调节 high / xhigh
    kw_gem_hi = build_openai_chat_kwargs(
        model="gemini-4-hydrogen",
        messages=msgs,
        max_tokens=256,
        thinking_mode="openai_effort",
        reasoning_effort="xhigh",
    )
    assert "extra_body" not in kw_gem_hi
    assert kw_gem_hi["reasoning_effort"] == "xhigh"

    # 3. DeepSeek 开启思考 + high 推理强度
    kw_ds = build_openai_chat_kwargs(
        model="deepseek-flash",
        messages=msgs,
        max_tokens=256,
        thinking_mode="deepseek",
        reasoning_effort="high",
        task_thinking=True,
    )
    assert kw_ds["extra_body"] == {"thinking": {"type": "enabled"}}
    assert kw_ds["reasoning_effort"] == "high"

    # 4. 百度千帆混合思考开关
    kw_qf = build_openai_chat_kwargs(
        model="ernie-5.1",
        messages=msgs,
        max_tokens=256,
        thinking_mode="qianfan_enable",
    )
    assert kw_qf["extra_body"] == {"enable_thinking": True}

    # 5. Google 400 / 503 真实原文不被遮蔽且地区受限能给出清晰引导
    req = httpx.Request("POST", "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions")
    resp_400 = httpx.Response(400, request=req)
    err_loc = APIStatusError(
        "Error code: 400",
        response=resp_400,
        body=[{"error": {"code": 400, "message": "User location is not supported for the API use.", "status": "FAILED_PRECONDITION"}}],
    )
    msg_loc = _translate_llm_error(err_loc, "https://generativelanguage.googleapis.com/v1beta/openai/", "http://127.0.0.1:7897")
    assert "美国 / 日本 / 新加坡 / 台湾" in msg_loc
    assert "User location is not supported for the API use." in msg_loc

    resp_503 = httpx.Response(503, request=req)
    err_503 = APIStatusError(
        "Error code: 503",
        response=resp_503,
        body={"error": {"code": 503, "message": "The model is overloaded. Please try again later."}},
    )
    msg_503 = _translate_llm_error(err_503, "https://generativelanguage.googleapis.com/v1beta/openai/", "http://127.0.0.1:7897")
    assert "503" in msg_503
    assert "The model is overloaded. Please try again later." in msg_503


def test_lock_probe_no_growth_and_locked_pid_readable(tmp_path: Path):
    from kb_daemon.config_store import _read_lock_pid

    lock_file = tmp_path / "data" / "daemon.lock"
    lock1 = SingleInstanceLock(lock_file)
    assert lock1.acquire() is True
    try:
        size_before = lock_file.stat().st_size
        # 反复只读探测不得导致锁文件增长或被改写，且在 Windows 强制锁期间仍能读出真实 PID
        for _ in range(5):
            assert SingleInstanceLock.is_locked(lock_file) is True
            assert SingleInstanceLock(lock_file).acquire() is False
        assert lock_file.stat().st_size == size_before
        assert _read_lock_pid(lock_file) == os.getpid()
    finally:
        lock1.release()

    assert SingleInstanceLock.is_locked(lock_file) is False
    assert _read_lock_pid(lock_file) == os.getpid()

    # 兼容老版本无 ":" 前缀的锁文件：Windows 下字节 0 被锁时不误返回截断 PID，解锁后可正常读取
    legacy_file = tmp_path / "data" / "legacy.lock"
    legacy_file.write_text("98765\n", encoding="ascii")
    assert _read_lock_pid(legacy_file) == 98765
    if os.name == "nt":
        import msvcrt

        fp = open(legacy_file, "r+b")
        try:
            fp.seek(0)
            msvcrt.locking(fp.fileno(), msvcrt.LK_NBLCK, 1)
            assert _read_lock_pid(legacy_file) is None
        finally:
            fp.seek(0)
            msvcrt.locking(fp.fileno(), msvcrt.LK_UNLCK, 1)
            fp.close()


def test_stop_daemon_tree_kill_and_error_detail_preservation(tmp_path: Path, monkeypatch):
    import httpx
    from openai import APIStatusError

    from kb_daemon import config_store

    # 1. stop_daemon 对 uv shim + 真实子进程使用 /T 树杀并保留锁 PID
    proj = tmp_path / "proj"
    (proj / "data").mkdir(parents=True)
    lock_file = proj / "data" / "daemon.lock"
    lock1 = SingleInstanceLock(lock_file)
    assert lock1.acquire() is True
    try:
        monkeypatch.setattr(config_store, "_find_daemon_pids_via_wmi", lambda root: [999999] if lock1._fp is not None else [])
        st = config_store.get_daemon_status(proj, deep_scan=True)
        assert os.getpid() in st.pids and 999999 in st.pids

        killed_cmds: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            killed_cmds.append(cmd)
            if str(os.getpid()) in cmd:
                lock1.release()
            return types.SimpleNamespace(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(config_store.subprocess, "run", fake_run)
        ok, msg = config_store.stop_daemon(proj, timeout_s=2.0)
        assert ok is True, msg
        assert any("/T" in cmd for cmd in killed_cmds)
    finally:
        lock1.release()

    # 2. 海外域名上的非网络异常不得被误判为“未开启系统代理”并吞掉详情
    err_non_net = ValueError("unexpected response schema from relay")
    msg_non_net = config_store._translate_llm_error(err_non_net, "https://api.openai.com/v1", "")
    assert "unexpected response schema from relay" in msg_non_net
    assert "未开启系统代理" not in msg_non_net

    # 3. 兼容 {"error": "字符串"} 与 {"error_msg": "..."} 并保留脱敏后原文
    req = httpx.Request("POST", "https://qianfan.baidubce.com/v2/chat/completions")
    err_str = APIStatusError(
        "Error code: 403",
        response=httpx.Response(403, request=req),
        body={"error": "access denied for bce-v3/ALTAK-123456789/abcdef123456"},
    )
    msg_str = config_store._translate_llm_error(err_str, "https://qianfan.baidubce.com/v2", "")
    assert "403" in msg_str and "access denied" in msg_str and "ALTAK-123456789" not in msg_str

    err_qf = APIStatusError(
        "Error code: 401",
        response=httpx.Response(401, request=req),
        body={"error_code": 110, "error_msg": "Access token invalid"},
    )
    msg_qf = config_store._translate_llm_error(err_qf, "https://qianfan.baidubce.com/v2", "")
    assert "401" in msg_qf and "Access token invalid" in msg_qf


