"""飞书 → Obsidian 个人知识库轻量本地桌面配置面板（基于内置 tkinter / ttk）。"""
from __future__ import annotations

import copy
import ctypes
import os
import subprocess
import sys
import threading
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, ttk

from kb_daemon.config import register_log_secrets
from kb_daemon.config_store import (
    LLM_PRESETS,
    PRESET_BY_ID,
    CheckItem,
    TestResult,
    default_project_root,
    describe_network_route,
    fetch_available_models,
    get_daemon_status,
    load_llm_profiles_state,
    read_effective_env_config,
    read_recent_logs,
    read_settings_toml,
    restart_daemon,
    run_health_check_friendly,
    save_env_atomic,
    save_llm_profiles_state,
    start_daemon,
    stop_daemon,
    test_feishu_connection,
    test_llm_connection,
)
from kb_daemon.lock_utils import SingleInstanceLock

# 现代浅色配色体系
C_BG = "#F3F5F8"
C_CARD = "#FFFFFF"
C_BORDER = "#E2E8F0"
C_HEADER_BG = "#FFFFFF"
C_TEXT = "#0F172A"
C_MUTED = "#64748B"
C_PRIMARY = "#2563EB"
C_PRIMARY_HOVER = "#1D4ED8"
C_PRIMARY_SOFT = "#EFF6FF"
C_PRIMARY_BORDER = "#3B82F6"
C_BTN_SEC_BG = "#F1F5F9"
C_BTN_SEC_HOVER = "#E2E8F0"
C_OK_BG = "#DCFCE7"
C_OK_FG = "#166534"
C_WARN_BG = "#FEF3C7"
C_WARN_FG = "#92400E"
C_ERR_BG = "#FEE2E2"
C_ERR_FG = "#991B1B"
C_INFO_BG = "#E0F2FE"
C_INFO_FG = "#075985"
C_CODE_BG = "#F8FAFC"


def _enable_windows_dpi_awareness() -> None:
    if os.name != "nt":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def _create_app_icon() -> tk.PhotoImage:
    """绘制一个 32×32 的蓝白极简知识库图标，替代 Tk 默认羽毛图标。"""
    img = tk.PhotoImage(width=32, height=32)
    img.put("#2563EB", to=(2, 2, 30, 30))
    # 边角留圆角感
    for x, y in ((2, 2), (29, 2), (2, 29), (29, 29)):
        img.put(C_BG, to=(x, y, x + 1, y + 1))
    # 白色简约书页/卡片线条
    img.put("#FFFFFF", to=(8, 8, 24, 11))
    img.put("#FFFFFF", to=(8, 14, 24, 17))
    img.put("#FFFFFF", to=(8, 20, 19, 23))
    return img


def _open_path_in_explorer(target: Path, *, select_parent_if_missing: bool = False) -> None:
    if not target.exists() and select_parent_if_missing:
        target = target.parent
    if not target.exists():
        messagebox.showwarning("路径不存在", f"未找到目标路径：\n{target}")
        return
    if os.name == "nt":
        os.startfile(str(target))
    else:
        subprocess.Popen(["xdg-open", str(target)])


class ConfigApp:
    """轻量桌面配置面板主窗口。"""

    def __init__(self, root: tk.Tk, project_root: Path) -> None:
        self.root = root
        self.project_root = project_root

        # 计算 Windows 高 DPI 像素缩放系数（96 DPI 下 tk scaling 约为 1.3333）
        try:
            tk_scaling = float(self.root.tk.call("tk", "scaling"))
        except Exception:
            tk_scaling = 1.3333
        self.dpi_scale = max(1.0, tk_scaling / (96.0 / 72.0))

        self.font_family = "Microsoft YaHei UI"
        self.f_title = (self.font_family, 13, "bold")
        self.f_card_title = (self.font_family, 10, "bold")
        self.f_body = (self.font_family, 9)
        self.f_body_bold = (self.font_family, 9, "bold")
        self.f_small = (self.font_family, 8)
        self.f_mono = ("Consolas", 9)

        self._busy = False
        self._preset_cards: dict[str, dict[str, tk.Widget]] = {}
        self._check_row_widgets: list[tk.Widget] = []

        # 读取现有配置与记忆档案
        self.env_cfg = read_effective_env_config(self.project_root)
        self.profiles_state = load_llm_profiles_state(self.project_root)
        self._register_known_secrets()
        self.selected_preset: str = str(self.profiles_state.get("active_preset") or "deepseek")
        self.active_saved_preset: str = self.selected_preset

        self._init_tk_vars()
        self._configure_window()
        self._configure_styles()
        self._build_ui()
        self._load_preset_into_form(self.selected_preset)
        self._refresh_preset_cards_visual()
        self._refresh_global_status(deep_scan=False)
        self._refresh_logs()
        self._schedule_periodic_status_refresh()

    def px(self, val: int) -> int:
        return max(1, int(round(val * self.dpi_scale)))

    def _register_known_secrets(self) -> None:
        secrets: list[str] = [
            self.env_cfg.get("llm_api_key", ""),
            self.env_cfg.get("feishu_app_secret", ""),
            self.env_cfg.get("twitter_auth_token", ""),
            self.env_cfg.get("twitter_ct0", ""),
        ]
        for slot in (self.profiles_state.get("profiles") or {}).values():
            if isinstance(slot, dict):
                secrets.append(str(slot.get("api_key") or ""))
        register_log_secrets(*secrets)

    def _init_tk_vars(self) -> None:
        # 标签页 1：LLM 表单变量
        self.var_base_url = tk.StringVar()
        self.var_api_key = tk.StringVar()
        self.var_model = tk.StringVar()
        self.var_reasoning_choice = tk.StringVar()
        self._reasoning_choice_map: dict[str, tuple[str, str]] = {}
        self.var_llm_proxy_mode = tk.StringVar(value="system")
        self.var_llm_proxy_custom = tk.StringVar()
        self.var_show_llm_key = tk.BooleanVar(value=False)

        # 标签页 2：飞书、代理、Cookie
        self.var_feishu_id = tk.StringVar(value=self.env_cfg["feishu_app_id"])
        self.var_feishu_secret = tk.StringVar(value=self.env_cfg["feishu_app_secret"])
        self.var_show_feishu_secret = tk.BooleanVar(value=False)

        proxy_ov = self.env_cfg["proxy_override"]
        if proxy_ov.lower() in {"off", "none", "false", "direct", "0"}:
            g_mode, g_custom = "off", ""
        elif proxy_ov:
            g_mode, g_custom = "custom", proxy_ov
        else:
            g_mode, g_custom = "system", ""
        self.var_global_proxy_mode = tk.StringVar(value=g_mode)
        self.var_global_proxy_custom = tk.StringVar(value=g_custom)

        self.var_tw_auth = tk.StringVar(value=self.env_cfg["twitter_auth_token"])
        self.var_tw_ct0 = tk.StringVar(value=self.env_cfg["twitter_ct0"])
        self.var_show_tw_auth = tk.BooleanVar(value=False)
        self.var_show_tw_ct0 = tk.BooleanVar(value=False)

    def _configure_window(self) -> None:
        self.root.title("飞书 → Obsidian 知识库配置面板")
        self.root.configure(bg=C_BG)
        try:
            self._icon = _create_app_icon()
            self.root.iconphoto(True, self._icon)
        except Exception:
            pass

        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        win_w = min(self.px(950), int(sw * 0.90))
        win_h = min(self.px(750), int(sh * 0.88))
        min_w = min(self.px(820), int(sw * 0.82))
        min_h = min(self.px(640), int(sh * 0.78))
        pos_x = max(0, (sw - win_w) // 2)
        pos_y = max(0, (sh - win_h) // 2)
        self.root.geometry(f"{win_w}x{win_h}+{pos_x}+{pos_y}")
        self.root.minsize(min_w, min_h)

    def _configure_styles(self) -> None:
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except Exception:
            pass

        style.configure(".", font=self.f_body, background=C_CARD, foreground=C_TEXT)
        style.configure("TFrame", background=C_BG)
        style.configure("Card.TFrame", background=C_CARD)
        style.configure("TLabel", background=C_CARD, foreground=C_TEXT, font=self.f_body)
        style.configure("Muted.TLabel", background=C_CARD, foreground=C_MUTED, font=self.f_small)
        style.configure("TRadiobutton", background=C_CARD, foreground=C_TEXT, font=self.f_body)
        style.map("TRadiobutton", background=[("active", C_CARD)])

        style.configure(
            "TEntry",
            fieldbackground="#FFFFFF",
            bordercolor=C_BORDER,
            lightcolor=C_BORDER,
            darkcolor=C_BORDER,
            padding=(self.px(8), self.px(5)),
        )
        style.configure(
            "TCombobox",
            fieldbackground="#FFFFFF",
            background="#FFFFFF",
            bordercolor=C_BORDER,
            padding=(self.px(8), self.px(4)),
        )

        # Notebook 标签栏样式
        style.configure(
            "App.TNotebook",
            background=C_BG,
            borderwidth=0,
            tabmargins=(0, 0, 0, 0),
        )
        style.configure(
            "App.TNotebook.Tab",
            background="#E5E9F0",
            foreground=C_MUTED,
            font=self.f_body_bold,
            padding=(self.px(18), self.px(9)),
            borderwidth=0,
        )
        style.map(
            "App.TNotebook.Tab",
            background=[("selected", C_CARD), ("active", "#EDF2F7")],
            foreground=[("selected", C_PRIMARY), ("active", C_TEXT)],
        )

    def _make_card(self, parent: tk.Widget, title: str | None = None, subtitle: str | None = None) -> tk.Frame:
        outer = tk.Frame(parent, bg=C_BORDER, bd=0, highlightthickness=0)
        inner = tk.Frame(outer, bg=C_CARD, padx=self.px(16), pady=self.px(13))
        inner.pack(fill="both", expand=True, padx=1, pady=1)

        if title:
            hdr = tk.Frame(inner, bg=C_CARD)
            hdr.pack(fill="x", pady=(0, self.px(8)))
            tk.Label(hdr, text=title, font=self.f_card_title, bg=C_CARD, fg=C_TEXT).pack(side="left")
            if subtitle:
                tk.Label(hdr, text=f"  {subtitle}", font=self.f_small, bg=C_CARD, fg=C_MUTED).pack(
                    side="left", padx=(self.px(6), 0)
                )
        body = tk.Frame(inner, bg=C_CARD)
        body.pack(fill="both", expand=True)
        outer._inner = body  # type: ignore[attr-defined]
        return outer

    def _make_btn(
        self,
        parent: tk.Widget,
        text: str,
        command,
        *,
        primary: bool = False,
        tone: str = "neutral",
        padx: int = 14,
        pady: int = 6,
    ) -> tk.Button:
        if primary:
            bg, fg, hover = C_PRIMARY, "#FFFFFF", C_PRIMARY_HOVER
        elif tone == "danger":
            bg, fg, hover = C_ERR_BG, C_ERR_FG, "#FECACA"
        elif tone == "success":
            bg, fg, hover = C_OK_BG, C_OK_FG, "#BBF7D0"
        else:
            bg, fg, hover = C_BTN_SEC_BG, C_TEXT, C_BTN_SEC_HOVER

        btn = tk.Button(
            parent,
            text=text,
            command=command,
            font=self.f_body_bold if primary else self.f_body,
            bg=bg,
            fg=fg,
            activebackground=hover,
            activeforeground=fg,
            relief="flat",
            bd=0,
            cursor="hand2",
            padx=self.px(padx),
            pady=self.px(pady),
            highlightthickness=0,
        )
        btn._base_bg = bg  # type: ignore[attr-defined]
        btn._hover_bg = hover  # type: ignore[attr-defined]
        btn.bind("<Enter>", lambda _e, b=btn: b.configure(bg=b._hover_bg) if b["state"] != "disabled" else None)
        btn.bind("<Leave>", lambda _e, b=btn: b.configure(bg=b._base_bg) if b["state"] != "disabled" else None)
        return btn

    def _build_ui(self) -> None:
        # 1. 顶部全局状态栏
        top_border = tk.Frame(self.root, bg=C_BORDER)
        top_border.pack(fill="x")
        top_bar = tk.Frame(top_border, bg=C_HEADER_BG, padx=self.px(18), pady=self.px(12))
        top_bar.pack(fill="x", pady=(0, 1))

        top_left = tk.Frame(top_bar, bg=C_HEADER_BG)
        top_left.pack(side="left", fill="x", expand=True)

        tk.Label(
            top_left,
            text="飞书 → Obsidian 个人知识库配置面板",
            font=self.f_title,
            bg=C_HEADER_BG,
            fg=C_TEXT,
        ).pack(anchor="w")

        badge_row = tk.Frame(top_left, bg=C_HEADER_BG)
        badge_row.pack(anchor="w", pady=(self.px(6), 0))

        self.lbl_status_daemon = tk.Label(
            badge_row,
            text="● 检测服务状态...",
            font=self.f_small,
            bg=C_BTN_SEC_BG,
            fg=C_MUTED,
            padx=self.px(10),
            pady=self.px(3),
        )
        self.lbl_status_daemon.pack(side="left", padx=(0, self.px(8)))

        self.lbl_status_model = tk.Label(
            badge_row,
            text="模型：加载中",
            font=self.f_small,
            bg=C_PRIMARY_SOFT,
            fg=C_PRIMARY,
            padx=self.px(10),
            pady=self.px(3),
        )
        self.lbl_status_model.pack(side="left", padx=(0, self.px(8)))

        self.lbl_status_proxy = tk.Label(
            badge_row,
            text="网络：检测中",
            font=self.f_small,
            bg=C_BTN_SEC_BG,
            fg=C_TEXT,
            padx=self.px(10),
            pady=self.px(3),
        )
        self.lbl_status_proxy.pack(side="left")

        top_right = tk.Frame(top_bar, bg=C_HEADER_BG)
        top_right.pack(side="right", anchor="center")

        self.btn_restart_top = self._make_btn(top_right, "一键重启服务", self._on_restart_daemon, primary=True, padx=12, pady=6)
        self.btn_restart_top.pack(side="left", padx=(0, self.px(8)))

        self.btn_toggle_top = self._make_btn(top_right, "停止服务", self._on_toggle_daemon, tone="danger", padx=12, pady=6)
        self.btn_toggle_top.pack(side="left", padx=(0, self.px(8)))

        self.btn_open_vault = self._make_btn(top_right, "打开知识库目录", self._on_open_vault, padx=12, pady=6)
        self.btn_open_vault.pack(side="left")

        # 2. 主体 Notebook 区域
        main_wrap = tk.Frame(self.root, bg=C_BG, padx=self.px(16), pady=self.px(12))
        main_wrap.pack(fill="both", expand=True)

        self.notebook = ttk.Notebook(main_wrap, style="App.TNotebook")
        self.notebook.pack(fill="both", expand=True)

        self.tab_llm = tk.Frame(self.notebook, bg=C_BG, pady=self.px(10))
        self.tab_feishu = tk.Frame(self.notebook, bg=C_BG, pady=self.px(10))
        self.tab_logs = tk.Frame(self.notebook, bg=C_BG, pady=self.px(10))

        self.notebook.add(self.tab_llm, text="  模型与 API 配置  ")
        self.notebook.add(self.tab_feishu, text="  飞书、网络与可选增强  ")
        self.notebook.add(self.tab_logs, text="  运行日志与一键体检  ")

        self._build_tab_llm()
        self._build_tab_feishu()
        self._build_tab_logs()

    # ------------------------------------------------------------------
    # 标签页 1：模型与 API 配置
    # ------------------------------------------------------------------
    def _build_tab_llm(self) -> None:
        # 卡片 1：4 套预设一键切换
        preset_card = self._make_card(
            self.tab_llm,
            title="选择大模型平台（一键切换 · 自动记住各自密钥）",
            subtitle="点选即可切换配置，切走再切回来不用重新复制 API Key",
        )
        preset_card.pack(fill="x", pady=(0, self.px(10)))
        p_inner = preset_card._inner  # type: ignore[attr-defined]

        grid_box = tk.Frame(p_inner, bg=C_CARD)
        grid_box.pack(fill="x")
        for col_idx, preset in enumerate(LLM_PRESETS):
            grid_box.columnconfigure(col_idx, weight=1, uniform="preset_col")
            card_border = tk.Frame(grid_box, bg=C_BORDER, cursor="hand2")
            card_border.grid(
                row=0,
                column=col_idx,
                sticky="nsew",
                padx=(0 if col_idx == 0 else self.px(8), 0),
            )
            card_body = tk.Frame(card_border, bg=C_CARD, padx=self.px(11), pady=self.px(9), cursor="hand2")
            card_body.pack(fill="both", expand=True, padx=2, pady=2)

            lbl_title = tk.Label(card_body, text=preset.short_title, font=self.f_body_bold, bg=C_CARD, fg=C_TEXT, anchor="w", cursor="hand2")
            lbl_title.pack(fill="x")

            lbl_desc = tk.Label(card_body, text=preset.badge_desc, font=self.f_small, bg=C_CARD, fg=C_MUTED, anchor="w", cursor="hand2")
            lbl_desc.pack(fill="x", pady=(self.px(2), self.px(4)))

            lbl_state = tk.Label(card_body, text="", font=self.f_small, bg=C_CARD, fg=C_MUTED, anchor="w", cursor="hand2")
            lbl_state.pack(fill="x")

            for widget in (card_border, card_body, lbl_title, lbl_desc, lbl_state):
                widget.bind("<Button-1>", lambda _e, pid=preset.preset_id: self._on_select_preset(pid))

            self._preset_cards[preset.preset_id] = {
                "border": card_border,
                "body": card_body,
                "title": lbl_title,
                "desc": lbl_desc,
                "state": lbl_state,
            }

        self.lbl_preset_guide = tk.Label(
            p_inner,
            text="",
            font=self.f_small,
            bg=C_CARD,
            fg=C_MUTED,
            anchor="w",
            justify="left",
        )
        self.lbl_preset_guide.pack(fill="x", pady=(self.px(8), 0))

        # 卡片 2：详细表单
        form_card = self._make_card(self.tab_llm, title="当前平台连接参数")
        form_card.pack(fill="both", expand=True, pady=(0, self.px(10)))
        f_inner = form_card._inner  # type: ignore[attr-defined]
        f_inner.columnconfigure(1, weight=1)

        label_w = 16

        # Row 0: 接口地址
        tk.Label(f_inner, text="接口地址 (Base URL)", width=label_w, anchor="w", font=self.f_body_bold, bg=C_CARD, fg=C_TEXT).grid(
            row=0, column=0, sticky="w", pady=self.px(6)
        )
        url_row = tk.Frame(f_inner, bg=C_CARD)
        url_row.grid(row=0, column=1, sticky="ew", pady=self.px(6))
        ttk.Entry(url_row, textvariable=self.var_base_url).pack(side="left", fill="x", expand=True)
        self._make_btn(url_row, "恢复推荐地址", self._on_reset_preset_defaults, padx=10, pady=4).pack(
            side="left", padx=(self.px(8), 0)
        )

        # Row 1: API Key
        tk.Label(f_inner, text="API 密钥 (Key)", width=label_w, anchor="w", font=self.f_body_bold, bg=C_CARD, fg=C_TEXT).grid(
            row=1, column=0, sticky="w", pady=self.px(6)
        )
        key_row = tk.Frame(f_inner, bg=C_CARD)
        key_row.grid(row=1, column=1, sticky="ew", pady=self.px(6))
        self.entry_llm_key = ttk.Entry(key_row, textvariable=self.var_api_key, show="•")
        self.entry_llm_key.pack(side="left", fill="x", expand=True)
        self.btn_toggle_llm_key = self._make_btn(
            key_row,
            "显示密钥",
            lambda: self._toggle_secret_entry(self.entry_llm_key, self.var_show_llm_key, self.btn_toggle_llm_key, "密钥"),
            padx=10,
            pady=4,
        )
        self.btn_toggle_llm_key.pack(side="left", padx=(self.px(8), 0))

        # Row 2: 模型名称
        tk.Label(f_inner, text="模型名称 (Model)", width=label_w, anchor="w", font=self.f_body_bold, bg=C_CARD, fg=C_TEXT).grid(
            row=2, column=0, sticky="w", pady=self.px(6)
        )
        model_row = tk.Frame(f_inner, bg=C_CARD)
        model_row.grid(row=2, column=1, sticky="ew", pady=self.px(6))
        self.combo_model = ttk.Combobox(model_row, textvariable=self.var_model)
        self.combo_model.pack(side="left", fill="x", expand=True)
        self.combo_model.bind("<<ComboboxSelected>>", lambda _e: self._update_thinking_hint())
        self.btn_fetch_models = self._make_btn(model_row, "拉取可用模型", self._on_fetch_models, padx=10, pady=4)
        self.btn_fetch_models.pack(side="left", padx=(self.px(8), 0))

        # Row 3: 思考与推理强度（按当前平台动态适配）
        tk.Label(f_inner, text="思考与推理强度", width=label_w, anchor="w", font=self.f_body_bold, bg=C_CARD, fg=C_TEXT).grid(
            row=3, column=0, sticky="nw", pady=self.px(7)
        )
        think_box = tk.Frame(f_inner, bg=C_CARD)
        think_box.grid(row=3, column=1, sticky="ew", pady=self.px(6))
        self.combo_reasoning = ttk.Combobox(
            think_box,
            textvariable=self.var_reasoning_choice,
            state="readonly",
        )
        self.combo_reasoning.pack(fill="x")
        self.combo_reasoning.bind("<<ComboboxSelected>>", lambda _e: self._update_thinking_hint())

        self.lbl_thinking_hint = tk.Label(
            think_box,
            text="",
            font=self.f_small,
            bg=C_CARD,
            fg=C_MUTED,
            anchor="w",
            justify="left",
            wraplength=self.px(560),
        )
        self.lbl_thinking_hint.pack(anchor="w", pady=(self.px(4), 0))

        # Row 4: 大模型网络策略
        tk.Label(f_inner, text="大模型网络策略", width=label_w, anchor="w", font=self.f_body_bold, bg=C_CARD, fg=C_TEXT).grid(
            row=4, column=0, sticky="w", pady=self.px(6)
        )
        proxy_row = tk.Frame(f_inner, bg=C_CARD)
        proxy_row.grid(row=4, column=1, sticky="ew", pady=self.px(6))
        ttk.Radiobutton(
            proxy_row,
            text="跟随系统梯子（推荐）",
            value="system",
            variable=self.var_llm_proxy_mode,
            command=self._update_proxy_entry_states,
        ).pack(side="left", padx=(0, self.px(14)))
        ttk.Radiobutton(
            proxy_row,
            text="强制直连",
            value="off",
            variable=self.var_llm_proxy_mode,
            command=self._update_proxy_entry_states,
        ).pack(side="left", padx=(0, self.px(14)))
        ttk.Radiobutton(
            proxy_row,
            text="自定义代理：",
            value="custom",
            variable=self.var_llm_proxy_mode,
            command=self._update_proxy_entry_states,
        ).pack(side="left")
        self.entry_llm_proxy_custom = ttk.Entry(proxy_row, textvariable=self.var_llm_proxy_custom, width=22)
        self.entry_llm_proxy_custom.pack(side="left", padx=(self.px(4), 0), fill="x", expand=True)

        # 底部操作与反馈条
        action_card = self._make_card(self.tab_llm)
        action_card.pack(fill="x")
        a_inner = action_card._inner  # type: ignore[attr-defined]

        self.lbl_llm_feedback = tk.Label(
            a_inner,
            text="填写好参数后，建议先点「测试连通性」验证是否通畅，再保存并重启后台服务生效。",
            font=self.f_body,
            bg=C_CARD,
            fg=C_MUTED,
            anchor="w",
            justify="left",
            wraplength=self.px(560),
        )
        self.lbl_llm_feedback.pack(side="left", fill="x", expand=True, padx=(0, self.px(12)))

        btn_box = tk.Frame(a_inner, bg=C_CARD)
        btn_box.pack(side="right")
        self.btn_test_llm = self._make_btn(btn_box, "测试连通性", self._on_test_llm, padx=14, pady=8)
        self.btn_test_llm.pack(side="left", padx=(0, self.px(10)))
        self.btn_save_llm = self._make_btn(btn_box, "保存并自动重启生效", self._on_save_and_restart, primary=True, padx=16, pady=8)
        self.btn_save_llm.pack(side="left")

    # ------------------------------------------------------------------
    # 标签页 2：飞书、网络与可选增强
    # ------------------------------------------------------------------
    def _build_tab_feishu(self) -> None:
        # 卡片 1：飞书自建应用凭证
        fs_card = self._make_card(
            self.tab_feishu,
            title="飞书自建应用凭证",
            subtitle="在飞书开放平台「凭证与基础信息」页面复制",
        )
        fs_card.pack(fill="x", pady=(0, self.px(10)))
        fs_inner = fs_card._inner  # type: ignore[attr-defined]
        fs_inner.columnconfigure(1, weight=1)

        tk.Label(fs_inner, text="App ID", width=16, anchor="w", font=self.f_body_bold, bg=C_CARD, fg=C_TEXT).grid(
            row=0, column=0, sticky="w", pady=self.px(5)
        )
        ttk.Entry(fs_inner, textvariable=self.var_feishu_id).grid(row=0, column=1, sticky="ew", pady=self.px(5))

        tk.Label(fs_inner, text="App Secret", width=16, anchor="w", font=self.f_body_bold, bg=C_CARD, fg=C_TEXT).grid(
            row=1, column=0, sticky="w", pady=self.px(5)
        )
        sec_row = tk.Frame(fs_inner, bg=C_CARD)
        sec_row.grid(row=1, column=1, sticky="ew", pady=self.px(5))
        self.entry_feishu_secret = ttk.Entry(sec_row, textvariable=self.var_feishu_secret, show="•")
        self.entry_feishu_secret.pack(side="left", fill="x", expand=True)
        self.btn_toggle_fs_secret = self._make_btn(
            sec_row,
            "显示密钥",
            lambda: self._toggle_secret_entry(
                self.entry_feishu_secret, self.var_show_feishu_secret, self.btn_toggle_fs_secret, "密钥"
            ),
            padx=10,
            pady=4,
        )
        self.btn_toggle_fs_secret.pack(side="left", padx=(self.px(8), 0))

        fs_test_row = tk.Frame(fs_inner, bg=C_CARD)
        fs_test_row.grid(row=2, column=1, sticky="ew", pady=(self.px(4), 0))
        self.btn_test_feishu = self._make_btn(fs_test_row, "测试飞书连通", self._on_test_feishu, padx=12, pady=5)
        self.btn_test_feishu.pack(side="left")
        self.lbl_feishu_feedback = tk.Label(
            fs_test_row,
            text="可随时点击校验飞书 App ID 与 Secret 是否有效",
            font=self.f_small,
            bg=C_CARD,
            fg=C_MUTED,
            anchor="w",
        )
        self.lbl_feishu_feedback.pack(side="left", padx=(self.px(12), 0), fill="x", expand=True)

        # 卡片 2：全局网络代理方式
        net_card = self._make_card(
            self.tab_feishu,
            title="全局网络代理策略",
            subtitle="控制飞书长连接及视频/网页抓取时的网络通道",
        )
        net_card.pack(fill="x", pady=(0, self.px(10)))
        net_inner = net_card._inner  # type: ignore[attr-defined]

        ttk.Radiobutton(
            net_inner,
            text="自动跟随 Windows 系统代理（推荐：开梯子自动走代理，关梯子或开 TUN 自动直连）",
            value="system",
            variable=self.var_global_proxy_mode,
            command=self._update_proxy_entry_states,
        ).pack(anchor="w", pady=self.px(3))
        ttk.Radiobutton(
            net_inner,
            text="全局强制直连（忽略系统代理开关，全部直接联网）",
            value="off",
            variable=self.var_global_proxy_mode,
            command=self._update_proxy_entry_states,
        ).pack(anchor="w", pady=self.px(3))

        custom_net_row = tk.Frame(net_inner, bg=C_CARD)
        custom_net_row.pack(fill="x", pady=self.px(3))
        ttk.Radiobutton(
            custom_net_row,
            text="手动固定代理地址：",
            value="custom",
            variable=self.var_global_proxy_mode,
            command=self._update_proxy_entry_states,
        ).pack(side="left")
        self.entry_global_proxy_custom = ttk.Entry(custom_net_row, textvariable=self.var_global_proxy_custom, width=30)
        self.entry_global_proxy_custom.pack(side="left", padx=(self.px(6), 0))
        tk.Label(custom_net_row, text="例如 http://127.0.0.1:7897", font=self.f_small, bg=C_CARD, fg=C_MUTED).pack(
            side="left", padx=(self.px(10), 0)
        )

        # 卡片 3：X (Twitter) 可选 Cookie
        tw_card = self._make_card(
            self.tab_feishu,
            title="X (Twitter) 抓取增强 Cookie（可选）",
            subtitle="留空时也会自动调用本地 Ego 浏览器抓取，无需强求填写",
        )
        tw_card.pack(fill="x", pady=(0, self.px(10)))
        tw_inner = tw_card._inner  # type: ignore[attr-defined]
        tw_inner.columnconfigure(1, weight=1)

        tk.Label(tw_inner, text="auth_token", width=16, anchor="w", font=self.f_body_bold, bg=C_CARD, fg=C_TEXT).grid(
            row=0, column=0, sticky="w", pady=self.px(4)
        )
        r_auth = tk.Frame(tw_inner, bg=C_CARD)
        r_auth.grid(row=0, column=1, sticky="ew", pady=self.px(4))
        self.entry_tw_auth = ttk.Entry(r_auth, textvariable=self.var_tw_auth, show="•")
        self.entry_tw_auth.pack(side="left", fill="x", expand=True)
        self.btn_toggle_tw_auth = self._make_btn(
            r_auth,
            "显示",
            lambda: self._toggle_secret_entry(self.entry_tw_auth, self.var_show_tw_auth, self.btn_toggle_tw_auth, ""),
            padx=10,
            pady=3,
        )
        self.btn_toggle_tw_auth.pack(side="left", padx=(self.px(8), 0))

        tk.Label(tw_inner, text="ct0", width=16, anchor="w", font=self.f_body_bold, bg=C_CARD, fg=C_TEXT).grid(
            row=1, column=0, sticky="w", pady=self.px(4)
        )
        r_ct0 = tk.Frame(tw_inner, bg=C_CARD)
        r_ct0.grid(row=1, column=1, sticky="ew", pady=self.px(4))
        self.entry_tw_ct0 = ttk.Entry(r_ct0, textvariable=self.var_tw_ct0, show="•")
        self.entry_tw_ct0.pack(side="left", fill="x", expand=True)
        self.btn_toggle_tw_ct0 = self._make_btn(
            r_ct0,
            "显示",
            lambda: self._toggle_secret_entry(self.entry_tw_ct0, self.var_show_tw_ct0, self.btn_toggle_tw_ct0, ""),
            padx=10,
            pady=3,
        )
        self.btn_toggle_tw_ct0.pack(side="left", padx=(self.px(8), 0))

        # 底部快捷打开与保存栏
        bottom_card = self._make_card(self.tab_feishu)
        bottom_card.pack(fill="x")
        b_inner = bottom_card._inner  # type: ignore[attr-defined]

        left_links = tk.Frame(b_inner, bg=C_CARD)
        left_links.pack(side="left")
        self._make_btn(
            left_links,
            "打开使用手册 USAGE.md",
            lambda: _open_path_in_explorer(self.project_root / "USAGE.md"),
            padx=10,
            pady=6,
        ).pack(side="left", padx=(0, self.px(8)))
        self._make_btn(
            left_links,
            "打开程序文件夹",
            lambda: _open_path_in_explorer(self.project_root),
            padx=10,
            pady=6,
        ).pack(side="left", padx=(0, self.px(8)))
        self._make_btn(
            left_links,
            "打开开机自启文件夹",
            self._on_open_startup_dir,
            padx=10,
            pady=6,
        ).pack(side="left")

        self.btn_save_feishu = self._make_btn(
            b_inner,
            "保存全部设置并重启生效",
            self._on_save_and_restart,
            primary=True,
            padx=16,
            pady=7,
        )
        self.btn_save_feishu.pack(side="right")

    # ------------------------------------------------------------------
    # 标签页 3：运行日志与一键体检
    # ------------------------------------------------------------------
    def _build_tab_logs(self) -> None:
        bar_card = self._make_card(self.tab_logs)
        bar_card.pack(fill="x", pady=(0, self.px(10)))
        bar_inner = bar_card._inner  # type: ignore[attr-defined]

        self.btn_health_check = self._make_btn(bar_inner, "一键全面体检", self._on_run_health_check, primary=True, padx=14, pady=6)
        self.btn_health_check.pack(side="left", padx=(0, self.px(8)))

        self._make_btn(bar_inner, "刷新日志", self._refresh_logs, padx=12, pady=6).pack(side="left", padx=(0, self.px(8)))
        self._make_btn(bar_inner, "用记事本打开完整日志", self._on_open_log_notepad, padx=12, pady=6).pack(side="left")

        tk.Label(
            bar_inner,
            text="默认展示 logs/daemon.log 最新 80 行（UTF-8 · 自动隐藏敏感密钥）",
            font=self.f_small,
            bg=C_CARD,
            fg=C_MUTED,
        ).pack(side="right")

        # 体检结果卡片
        check_card = self._make_card(self.tab_logs, title="系统体检报告", subtitle="点击「一键全面体检」可实时核验飞书凭证、大模型与工具链")
        check_card.pack(fill="x", pady=(0, self.px(10)))
        self.check_box = check_card._inner  # type: ignore[attr-defined]
        self._render_check_placeholder("尚未运行全面体检：点击上方「一键全面体检」即可生成中文诊断卡。")

        # 日志文本框卡片
        log_card = self._make_card(self.tab_logs, title="最新运行日志")
        log_card.pack(fill="both", expand=True)
        l_inner = log_card._inner  # type: ignore[attr-defined]

        txt_wrap = tk.Frame(l_inner, bg=C_BORDER)
        txt_wrap.pack(fill="both", expand=True)

        self.txt_logs = tk.Text(
            txt_wrap,
            wrap="none",
            font=self.f_mono,
            bg=C_CODE_BG,
            fg=C_TEXT,
            relief="flat",
            bd=0,
            padx=self.px(10),
            pady=self.px(8),
            state="disabled",
        )
        y_scroll = ttk.Scrollbar(txt_wrap, orient="vertical", command=self.txt_logs.yview)
        x_scroll = ttk.Scrollbar(txt_wrap, orient="horizontal", command=self.txt_logs.xview)
        self.txt_logs.configure(yscrollcommand=y_scroll.set, xscrollcommand=x_scroll.set)

        y_scroll.pack(side="right", fill="y", padx=(0, 1), pady=1)
        x_scroll.pack(side="bottom", fill="x", padx=1, pady=(0, 1))
        self.txt_logs.pack(side="left", fill="both", expand=True, padx=(1, 0), pady=(1, 0))

        self.txt_logs.tag_configure("ERR", foreground=C_ERR_FG, background="#FEF2F2")
        self.txt_logs.tag_configure("WARN", foreground=C_WARN_FG)
        self.txt_logs.tag_configure("INFO", foreground=C_TEXT)

    # ------------------------------------------------------------------
    # 表单与预设记忆逻辑
    # ------------------------------------------------------------------
    def _current_thinking_pair(self) -> tuple[str, str]:
        label = self.var_reasoning_choice.get().strip()
        if label in self._reasoning_choice_map:
            return self._reasoning_choice_map[label]
        meta = PRESET_BY_ID[self.selected_preset]
        return meta.default_thinking_mode, meta.default_reasoning_effort

    def _capture_form_into_profile(self, preset_id: str) -> None:
        profiles = self.profiles_state.setdefault("profiles", {})
        use_proxy_mode = self.var_llm_proxy_mode.get()
        if use_proxy_mode == "custom":
            use_proxy = self.var_llm_proxy_custom.get().strip() or "system"
        else:
            use_proxy = use_proxy_mode or "system"

        thinking_mode, reasoning_effort = self._current_thinking_pair()
        profiles[preset_id] = {
            "base_url": self.var_base_url.get().strip(),
            "api_key": self.var_api_key.get().strip(),
            "model": self.var_model.get().strip(),
            "thinking_mode": thinking_mode,
            "reasoning_effort": reasoning_effort,
            "use_proxy": use_proxy,
        }

    def _load_preset_into_form(self, preset_id: str) -> None:
        meta = PRESET_BY_ID[preset_id]
        slot = self.profiles_state.get("profiles", {}).get(preset_id, {})

        self.var_base_url.set(slot.get("base_url") or meta.default_base_url)
        self.var_api_key.set(slot.get("api_key") or "")
        self.var_model.set(slot.get("model") or meta.default_model)
        self.combo_model.configure(values=list(meta.suggested_models))

        # 重建当前平台的思考与推理下拉选项
        self._reasoning_choice_map = {lbl: (t_mode, r_eff) for lbl, t_mode, r_eff in meta.reasoning_options}
        option_labels = [lbl for lbl, _, _ in meta.reasoning_options]
        self.combo_reasoning.configure(values=option_labels)

        saved_mode = (slot.get("thinking_mode") or meta.default_thinking_mode).strip().lower()
        saved_effort = (slot.get("reasoning_effort") or "").strip().lower()
        matched_label = option_labels[0]
        for lbl, t_mode, r_eff in meta.reasoning_options:
            if t_mode == saved_mode and r_eff == saved_effort:
                matched_label = lbl
                break
        else:
            for lbl, t_mode, r_eff in meta.reasoning_options:
                if r_eff and r_eff == saved_effort:
                    matched_label = lbl
                    break
        self.var_reasoning_choice.set(matched_label)

        use_proxy = (slot.get("use_proxy") or meta.default_use_proxy).strip()
        low_p = use_proxy.lower()
        if low_p in {"", "system"}:
            self.var_llm_proxy_mode.set("system")
            self.var_llm_proxy_custom.set("")
        elif low_p in {"off", "none", "false", "direct", "0"}:
            self.var_llm_proxy_mode.set("off")
            self.var_llm_proxy_custom.set("")
        else:
            self.var_llm_proxy_mode.set("custom")
            self.var_llm_proxy_custom.set(use_proxy)

        self.lbl_preset_guide.configure(text=f"平台说明：{meta.guide_text}")
        self._update_thinking_hint()
        self._update_proxy_entry_states()

    def _on_select_preset(self, target_preset_id: str) -> None:
        if self._busy or target_preset_id == self.selected_preset:
            return
        self._capture_form_into_profile(self.selected_preset)
        # 切换预设时立即将各预设草稿持久化到 data/llm_profiles.json（不改 .env 与 active_preset）
        try:
            save_llm_profiles_state(self.project_root, self.profiles_state)
        except Exception:
            pass
        self.selected_preset = target_preset_id
        self._load_preset_into_form(target_preset_id)
        self._refresh_preset_cards_visual()
        meta = PRESET_BY_ID[target_preset_id]
        self._set_llm_feedback("info", f"已切换到「{meta.short_title}」模板。若之前填过密钥已自动回填，点「保存并自动重启生效」即可启用。")

    def _on_reset_preset_defaults(self) -> None:
        if self._busy:
            return
        meta = PRESET_BY_ID[self.selected_preset]
        self.var_base_url.set(meta.default_base_url)
        if not self.var_model.get().strip():
            self.var_model.set(meta.default_model)
        if meta.reasoning_options:
            self.var_reasoning_choice.set(meta.reasoning_options[0][0])
        self._update_thinking_hint()
        self._set_llm_feedback("info", f"已恢复「{meta.short_title}」的默认接口地址与推理设置（密钥保留不变）。")

    def _refresh_preset_cards_visual(self) -> None:
        profiles = self.profiles_state.get("profiles", {})
        for preset in LLM_PRESETS:
            pid = preset.preset_id
            w = self._preset_cards[pid]
            is_selected = pid == self.selected_preset
            is_active_saved = pid == self.active_saved_preset
            has_key = bool((profiles.get(pid, {}).get("api_key") or "").strip())

            bg = C_PRIMARY_SOFT if is_selected else C_CARD
            border_c = C_PRIMARY_BORDER if is_selected else C_BORDER
            title_fg = C_PRIMARY if is_selected else C_TEXT

            w["border"].configure(bg=border_c)
            w["body"].configure(bg=bg)
            w["title"].configure(bg=bg, fg=title_fg)
            w["desc"].configure(bg=bg)

            if is_active_saved and has_key:
                state_txt = "✓ 当前使用中 · 已存密钥"
                state_fg = C_OK_FG
            elif is_active_saved:
                state_txt = "✓ 当前使用中 · 未填密钥"
                state_fg = C_WARN_FG
            elif has_key:
                state_txt = "● 已记住密钥（可秒切）"
                state_fg = C_OK_FG
            else:
                state_txt = "○ 暂未填密钥"
                state_fg = C_MUTED
            w["state"].configure(bg=bg, fg=state_fg, text=state_txt)

    def _toggle_secret_entry(self, entry: ttk.Entry, flag_var: tk.BooleanVar, btn: tk.Button, noun: str) -> None:
        show_now = not flag_var.get()
        flag_var.set(show_now)
        entry.configure(show="" if show_now else "•")
        btn.configure(text=f"隐藏{noun}" if show_now else f"显示{noun}")

    def _update_thinking_hint(self) -> None:
        t_mode, r_eff = self._current_thinking_pair()
        model_low = self.var_model.get().strip().lower()
        if self.selected_preset == "gemini" and r_eff == "none" and ("gemini-4" in model_low or "gemini-3" in model_low or "2.5-pro" in model_low):
            self.lbl_thinking_hint.configure(
                text="⚠ 注意：Gemini 3 / 4 与 2.5 Pro 不支持关闭思考 (none)，请改选「平台默认」或 low / medium / high / xhigh！",
                fg=C_ERR_FG,
            )
            return
        if self.selected_preset == "gemini":
            self.lbl_thinking_hint.configure(
                text="说明：Gemini 4 内置思考默认开启，可自由调节 low / medium / high / xhigh，也可留「平台默认」由模型自适应。",
                fg=C_MUTED,
            )
        elif self.selected_preset == "deepseek":
            self.lbl_thinking_hint.configure(
                text="说明：DeepSeek 推荐选「智能按任务（视频开启 · 图文关闭）」，也可指定 low / high / max 推理深度。",
                fg=C_MUTED,
            )
        elif self.selected_preset == "qianfan":
            self.lbl_thinking_hint.configure(
                text="说明：千帆 V2 支持 standard reasoning_effort (low/medium/high/max)，部分混合模型支持开关 enable_thinking。",
                fg=C_MUTED,
            )
        else:
            self.lbl_thinking_hint.configure(
                text="说明：ChatGPT / OpenAI 与兼容中转站使用标准 reasoning_effort，默认不传参可兼容绝大多数模型。",
                fg=C_MUTED,
            )

    def _update_proxy_entry_states(self) -> None:
        llm_custom = self.var_llm_proxy_mode.get() == "custom"
        self.entry_llm_proxy_custom.configure(state="normal" if llm_custom else "disabled")
        g_custom = self.var_global_proxy_mode.get() == "custom"
        self.entry_global_proxy_custom.configure(state="normal" if g_custom else "disabled")

    def _collect_global_proxy_override(self) -> str:
        mode = self.var_global_proxy_mode.get()
        if mode == "off":
            return "off"
        if mode == "custom":
            return self.var_global_proxy_custom.get().strip()
        return ""

    def _collect_llm_proxy_setting(self) -> str:
        mode = self.var_llm_proxy_mode.get()
        if mode == "custom":
            return self.var_llm_proxy_custom.get().strip() or "system"
        return mode or "system"

    def _set_llm_feedback(self, level: str, text: str) -> None:
        fg_map = {"ok": C_OK_FG, "err": C_ERR_FG, "warn": C_WARN_FG, "info": C_PRIMARY}
        self.lbl_llm_feedback.configure(text=text, fg=fg_map.get(level, C_MUTED))

    # ------------------------------------------------------------------
    # 状态刷新与异步操作
    # ------------------------------------------------------------------
    def _refresh_global_status(self, *, deep_scan: bool = False) -> None:
        status = get_daemon_status(self.project_root, deep_scan=deep_scan)
        if status.running:
            pid_txt = ", ".join(map(str, status.pids)) if status.pids else "已加锁"
            self.lbl_status_daemon.configure(
                text=f"● 后台运行中 · PID {pid_txt}",
                bg=C_OK_BG,
                fg=C_OK_FG,
            )
            self.btn_toggle_top.configure(text="停止服务", bg=C_ERR_BG, fg=C_ERR_FG, activebackground="#FECACA", activeforeground=C_ERR_FG)
            self.btn_toggle_top._base_bg = C_ERR_BG  # type: ignore[attr-defined]
            self.btn_toggle_top._hover_bg = "#FECACA"  # type: ignore[attr-defined]
        else:
            self.lbl_status_daemon.configure(
                text="● 后台已停止",
                bg=C_ERR_BG,
                fg=C_ERR_FG,
            )
            self.btn_toggle_top.configure(text="启动服务", bg=C_OK_BG, fg=C_OK_FG, activebackground="#BBF7D0", activeforeground=C_OK_FG)
            self.btn_toggle_top._base_bg = C_OK_BG  # type: ignore[attr-defined]
            self.btn_toggle_top._hover_bg = "#BBF7D0"  # type: ignore[attr-defined]

        env_cfg = read_effective_env_config(self.project_root)
        p_name = PRESET_BY_ID[self.active_saved_preset].short_title
        model_name = env_cfg["llm_model"] or "未设置"
        self.lbl_status_model.configure(text=f"生效模型：{model_name}（{p_name}）")

        net_info = describe_network_route(env_cfg["proxy_override"], env_cfg["llm_use_proxy"])
        self.lbl_status_proxy.configure(text=f"网络：{net_info['global_label']}")

    def _schedule_periodic_status_refresh(self) -> None:
        try:
            self._refresh_global_status(deep_scan=False)
        except Exception:
            pass
        self.root.after(4000, self._schedule_periodic_status_refresh)

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        state = "disabled" if busy else "normal"
        for btn in (
            self.btn_restart_top,
            self.btn_toggle_top,
            self.btn_fetch_models,
            self.btn_test_llm,
            self.btn_save_llm,
            self.btn_test_feishu,
            self.btn_save_feishu,
            self.btn_health_check,
        ):
            btn.configure(state=state)

    def _run_bg(self, work_fn, done_fn) -> None:
        if self._busy:
            return
        self._set_busy(True)

        def _worker():
            try:
                res = work_fn()
                try:
                    self.root.after(0, lambda: self._finish_bg(done_fn, res, None))
                except Exception:
                    pass
            except Exception as exc:
                try:
                    self.root.after(0, lambda e=exc: self._finish_bg(done_fn, None, e))
                except Exception:
                    pass

        threading.Thread(target=_worker, daemon=True).start()

    def _finish_bg(self, done_fn, res, exc: Exception | None) -> None:
        self._set_busy(False)
        try:
            done_fn(res, exc)
        finally:
            self._refresh_global_status(deep_scan=False)

    # ------------------------------------------------------------------
    # 按钮事件处理
    # ------------------------------------------------------------------
    def _on_fetch_models(self) -> None:
        base_url = self.var_base_url.get().strip()
        api_key = self.var_api_key.get().strip()
        use_proxy = self._collect_llm_proxy_setting()
        proxy_ov = self._collect_global_proxy_override()
        meta = PRESET_BY_ID[self.selected_preset]
        self._set_llm_feedback("info", f"正在从「{meta.short_title}」接口实时拉取最新模型列表，请稍候...")

        def _work() -> tuple[bool, list[str], str]:
            return fetch_available_models(
                base_url=base_url,
                api_key=api_key,
                use_proxy=use_proxy,
                proxy_override=proxy_ov,
            )

        def _done(res: tuple[bool, list[str], str] | None, exc: Exception | None) -> None:
            if exc is not None or res is None:
                self._set_llm_feedback("err", f"拉取模型异常：{exc}")
                return
            ok, models, msg = res
            if ok and models:
                # 将推荐模型排在前面、接口实时模型全量跟在后面去重
                merged = list(dict.fromkeys([*meta.suggested_models, *models]))
                self.combo_model.configure(values=merged)
                self._set_llm_feedback("ok", f"✓ {msg}")
            else:
                self._set_llm_feedback("err", f"✕ {msg}")

        self._run_bg(_work, _done)

    def _on_test_llm(self) -> None:
        self._capture_form_into_profile(self.selected_preset)
        try:
            save_llm_profiles_state(self.project_root, self.profiles_state)
        except Exception:
            pass
        self._refresh_preset_cards_visual()

        base_url = self.var_base_url.get().strip()
        api_key = self.var_api_key.get().strip()
        model = self.var_model.get().strip()
        thinking, effort = self._current_thinking_pair()
        use_proxy = self._collect_llm_proxy_setting()
        proxy_ov = self._collect_global_proxy_override()

        self._set_llm_feedback("info", "正在发送极简测试消息探测大模型连通性，请稍候（约 1~8 秒）...")

        def _work() -> TestResult:
            return test_llm_connection(
                base_url=base_url,
                api_key=api_key,
                model=model,
                thinking_mode=thinking,
                reasoning_effort=effort,
                use_proxy=use_proxy,
                proxy_override=proxy_ov,
            )

        def _done(res: TestResult | None, exc: Exception | None) -> None:
            if exc is not None or res is None:
                self._set_llm_feedback("err", f"测速过程出错：{exc}")
                return
            if res.ok:
                self._set_llm_feedback("ok", f"✓ {res.title} — {res.detail}")
            else:
                self._set_llm_feedback("err", f"✕ {res.title}：{res.detail}")

        self._run_bg(_work, _done)

    def _on_test_feishu(self) -> None:
        app_id = self.var_feishu_id.get().strip()
        app_secret = self.var_feishu_secret.get().strip()
        proxy_ov = self._collect_global_proxy_override()
        self.lbl_feishu_feedback.configure(text="正在连接飞书服务器校验凭证...", fg=C_PRIMARY)

        def _work() -> TestResult:
            return test_feishu_connection(app_id=app_id, app_secret=app_secret, proxy_override=proxy_ov)

        def _done(res: TestResult | None, exc: Exception | None) -> None:
            if exc is not None or res is None:
                self.lbl_feishu_feedback.configure(text=f"校验异常：{exc}", fg=C_ERR_FG)
                return
            if res.ok:
                self.lbl_feishu_feedback.configure(text=f"✓ {res.title} — {res.detail}", fg=C_OK_FG)
            else:
                self.lbl_feishu_feedback.configure(text=f"✕ {res.title}：{res.detail}", fg=C_ERR_FG)

        self._run_bg(_work, _done)

    def _on_save_and_restart(self) -> None:
        base_url = self.var_base_url.get().strip()
        api_key = self.var_api_key.get().strip()
        model = self.var_model.get().strip()
        thinking, effort = self._current_thinking_pair()
        use_proxy = self._collect_llm_proxy_setting()
        feishu_id = self.var_feishu_id.get().strip()
        feishu_secret = self.var_feishu_secret.get().strip()
        proxy_ov = self._collect_global_proxy_override()
        tw_auth = self.var_tw_auth.get().strip()
        tw_ct0 = self.var_tw_ct0.get().strip()

        if not base_url or not model:
            messagebox.showwarning("参数不完整", "请填写大模型的「接口地址」和「模型名称」。")
            return
        if not api_key:
            messagebox.showwarning("缺少 API Key", "当前选中的大模型平台尚未填写 API Key，无法启动服务。")
            return
        if not feishu_id or not feishu_secret:
            messagebox.showwarning("缺少飞书凭证", "请在「飞书、网络与增强」标签页补全 App ID 和 App Secret。")
            return
        if self.var_global_proxy_mode.get() == "custom" and not proxy_ov:
            messagebox.showwarning("代理地址为空", "您选择了「手动固定代理地址」，请填入地址或切回「跟随系统代理」。")
            return
        if self.var_llm_proxy_mode.get() == "custom" and not self.var_llm_proxy_custom.get().strip():
            messagebox.showwarning("自定义代理为空", "大模型网络策略选择了「自定义代理」，请填入地址或改选其他项。")
            return

        register_log_secrets(api_key, feishu_secret, tw_auth, tw_ct0)
        self._capture_form_into_profile(self.selected_preset)
        self.profiles_state["active_preset"] = self.selected_preset
        self.active_saved_preset = self.selected_preset
        self._refresh_preset_cards_visual()
        self._set_llm_feedback("info", "正在安全保存配置并自动重启后台守护服务...")
        profiles_snapshot = copy.deepcopy(self.profiles_state)

        def _work() -> tuple[bool, str]:
            save_llm_profiles_state(self.project_root, profiles_snapshot)
            save_env_atomic(
                self.project_root,
                feishu_app_id=feishu_id,
                feishu_app_secret=feishu_secret,
                llm_base_url=base_url,
                llm_api_key=api_key,
                llm_model=model,
                llm_thinking_mode=thinking,
                llm_reasoning_effort=effort,
                llm_use_proxy=use_proxy,
                proxy_override=proxy_ov,
                twitter_auth_token=tw_auth,
                twitter_ct0=tw_ct0,
            )
            return restart_daemon(self.project_root)

        def _done(res: tuple[bool, str] | None, exc: Exception | None) -> None:
            if exc is not None or res is None:
                self._set_llm_feedback("err", f"保存或重启失败：{exc}")
                messagebox.showerror("保存失败", f"保存配置或重启服务时出错：\n{exc}")
                return
            ok, msg = res
            if ok:
                self._set_llm_feedback("ok", f"✓ 配置已保存！{msg}")
                self._refresh_logs()
            else:
                self._set_llm_feedback("warn", f"配置已保存，但重启服务遇到问题：{msg}")
                messagebox.showwarning("服务重启提醒", f"配置已写入 .env，但重启后台服务失败：\n{msg}")

        self._run_bg(_work, _done)

    def _on_restart_daemon(self) -> None:
        self._set_llm_feedback("info", "正在重启后台守护服务，请稍候...")

        def _work() -> tuple[bool, str]:
            return restart_daemon(self.project_root)

        def _done(res: tuple[bool, str] | None, exc: Exception | None) -> None:
            if exc is not None or res is None:
                self._set_llm_feedback("err", f"重启服务失败：{exc}")
                return
            ok, msg = res
            self._set_llm_feedback("ok" if ok else "err", msg)
            self._refresh_logs()

        self._run_bg(_work, _done)

    def _on_toggle_daemon(self) -> None:
        status = get_daemon_status(self.project_root, deep_scan=False)
        if status.running:
            self._set_llm_feedback("info", "正在停止后台守护服务...")
            work = lambda: stop_daemon(self.project_root)
        else:
            self._set_llm_feedback("info", "正在无黑框启动后台守护服务...")
            work = lambda: start_daemon(self.project_root)

        def _done(res: tuple[bool, str] | None, exc: Exception | None) -> None:
            if exc is not None or res is None:
                self._set_llm_feedback("err", f"操作失败：{exc}")
                return
            ok, msg = res
            self._set_llm_feedback("ok" if ok else "err", msg)
            self._refresh_logs()

        self._run_bg(work, _done)

    def _render_check_placeholder(self, text: str) -> None:
        for w in self._check_row_widgets:
            w.destroy()
        self._check_row_widgets.clear()
        lbl = tk.Label(self.check_box, text=text, font=self.f_body, bg=C_CARD, fg=C_MUTED, anchor="w")
        lbl.pack(fill="x", pady=self.px(4))
        self._check_row_widgets.append(lbl)

    def _render_check_items(self, items: list[CheckItem]) -> None:
        for w in self._check_row_widgets:
            w.destroy()
        self._check_row_widgets.clear()

        badge_styles = {
            "ok": ("正常", C_OK_BG, C_OK_FG),
            "warn": ("注意", C_WARN_BG, C_WARN_FG),
            "err": ("异常", C_ERR_BG, C_ERR_FG),
        }
        grid_f = tk.Frame(self.check_box, bg=C_CARD)
        grid_f.pack(fill="x")
        grid_f.columnconfigure(2, weight=1)
        self._check_row_widgets.append(grid_f)

        for idx, item in enumerate(items):
            badge_txt, bg_c, fg_c = badge_styles.get(item.level, ("未知", C_BTN_SEC_BG, C_MUTED))
            lbl_badge = tk.Label(
                grid_f,
                text=badge_txt,
                font=self.f_small,
                bg=bg_c,
                fg=fg_c,
                padx=self.px(8),
                pady=self.px(2),
            )
            lbl_badge.grid(row=idx, column=0, sticky="w", pady=self.px(3), padx=(0, self.px(10)))

            lbl_name = tk.Label(grid_f, text=item.name, font=self.f_body_bold, bg=C_CARD, fg=C_TEXT, width=17, anchor="w")
            lbl_name.grid(row=idx, column=1, sticky="w", pady=self.px(3), padx=(0, self.px(8)))

            full_desc = item.summary if not item.detail else f"{item.summary} — {item.detail}"
            lbl_desc = tk.Label(grid_f, text=full_desc, font=self.f_small, bg=C_CARD, fg=C_MUTED, anchor="w", justify="left")
            lbl_desc.grid(row=idx, column=2, sticky="ew", pady=self.px(3))

    def _on_run_health_check(self) -> None:
        self._render_check_placeholder("正在逐项体检（后台服务、飞书凭证、大模型、网络代理与本地工具链）...")

        def _work() -> list[CheckItem]:
            return run_health_check_friendly(self.project_root)

        def _done(res: list[CheckItem] | None, exc: Exception | None) -> None:
            if exc is not None or res is None:
                self._render_check_placeholder(f"体检失败：{exc}")
                return
            self._render_check_items(res)
            self._refresh_logs()

        self._run_bg(_work, _done)

    def _refresh_logs(self) -> None:
        text = read_recent_logs(self.project_root, max_lines=80)
        self.txt_logs.configure(state="normal")
        self.txt_logs.delete("1.0", "end")
        for line in text.splitlines():
            tag = "INFO"
            if "| ERROR" in line or "| CRITICAL" in line or "Traceback" in line:
                tag = "ERR"
            elif "| WARNING" in line:
                tag = "WARN"
            self.txt_logs.insert("end", line + "\n", tag)
        self.txt_logs.see("end")
        self.txt_logs.configure(state="disabled")

    def _on_open_vault(self) -> None:
        toml_raw = read_settings_toml(self.project_root)
        vault_root = Path(str(toml_raw.get("vault", {}).get("root", "")))
        _open_path_in_explorer(vault_root)

    def _on_open_startup_dir(self) -> None:
        appdata = os.environ.get("APPDATA", "")
        startup_dir = Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
        _open_path_in_explorer(startup_dir)

    def _on_open_log_notepad(self) -> None:
        log_file = self.project_root / "logs" / "daemon.log"
        if not log_file.is_file():
            messagebox.showinfo("暂无日志", "当前还没有 logs/daemon.log 文件，启动后台服务后会自动生成。")
            return
        if os.name == "nt":
            subprocess.Popen(["notepad.exe", str(log_file)])
        else:
            _open_path_in_explorer(log_file)


def main() -> int:
    _enable_windows_dpi_awareness()
    project_root = default_project_root()

    # 防止同时打开多个配置窗口互相覆盖配置文件
    gui_lock = SingleInstanceLock(project_root / "data" / "config_gui.lock")
    if not gui_lock.acquire():
        tmp_root = tk.Tk()
        tmp_root.withdraw()
        messagebox.showinfo("配置面板已在运行", "「飞书知识库配置面板」已经打开，请查看桌面或任务栏窗口。")
        tmp_root.destroy()
        return 0

    try:
        root = tk.Tk()
        ConfigApp(root, project_root)
        root.deiconify()
        root.lift()
        root.mainloop()
        return 0
    finally:
        gui_lock.release()


if __name__ == "__main__":
    raise SystemExit(main())
