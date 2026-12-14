#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""moveYourMouse —— 可定制鼠标/键盘自动化流程

功能：
- 步骤类型：鼠标点击 / 鼠标移动 / 图像点击 / 输入文本 / 按键 / 等待
- 步骤列表为圆角卡片：点击卡片载入右侧编辑，拖动卡片换位，图像步骤显示模板缩略图
- 每个步骤可设置"完成后延迟"秒数
- 选取坐标：移动鼠标到目标位置，单击左键确认（实时显示坐标），Esc 或右键取消
- 图像点击：截屏框选模板，屏幕匹配相似度≥阈值后点击，支持多尺度/重试/DPI 坐标换算
- 全局热键：F9 开始播放，F10 停止；鼠标移到屏幕左上角紧急中止
- 流程存储：SQLite 数据库（flows.db，同目录），支持命名保存/加载/删除，自动迁移旧 JSON
- 执行全程写入 run.log，图像匹配结果存 debug_last_match.png
"""
import ctypes
import json
import os
import queue
import shutil
import sqlite3
import sys
import threading
import time
import uuid


def _set_dpi_aware():
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


_set_dpi_aware()

import tkinter as tk
from tkinter import ttk, messagebox

import pyautogui
import cv2
import numpy as np
import pyperclip
from PIL import Image, ImageDraw, ImageTk
from pynput import keyboard as pkbd
from pynput import mouse as pmouse

pyautogui.FAILSAFE = True
pyautogui.PAUSE = 0.05

MOVE_DURATION = 0.1  # 鼠标移动统一 100ms 内完成
# 打包成 exe 后 __file__ 指向临时解压目录，日志/模板/数据库必须跟随 exe 所在目录
if getattr(sys, "frozen", False):
    APP_DIR = os.path.dirname(os.path.abspath(sys.executable))
else:
    APP_DIR = os.path.dirname(os.path.abspath(__file__))
TEMPLATE_DIR = os.path.join(APP_DIR, "templates")
LOG_PATH = os.path.join(APP_DIR, "run.log")
DEBUG_IMG = os.path.join(APP_DIR, "debug_last_match.png")
# 数据库放在固定的用户数据目录，与 exe 位置解耦——更新/移动 exe 不会重置流程库
_data_root = os.environ.get("APPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Roaming")
DATA_DIR = os.path.join(_data_root, "moveYourMouse")
DB_PATH = os.path.join(DATA_DIR, "flows.db")

APP_TITLE = "moveYourMouse 鼠标流程助手"
TYPE_LABELS = {"click": "鼠标点击", "move": "鼠标移动", "image": "图像点击",
               "text": "输入文本", "key": "按键", "wait": "等待", "track": "轨迹回放"}
LABEL2TYPE = {v: k for k, v in TYPE_LABELS.items()}
# 表单里可选的类型（track 只能通过录制生成）
FORM_TYPES = ("click", "move", "image", "text", "key", "wait")
BUTTON_LABELS = {"left": "左键单击", "double": "双击", "right": "右键单击"}
LABEL2BUTTON = {v: k for k, v in BUTTON_LABELS.items()}

# 卡片外观（浅色主题）
CARD_H = 58
CARD_GAP = 8
CARD_COLORS = {"click": "#dbe8f7", "move": "#e6def5", "image": "#d9f0e2",
               "text": "#fbeeda", "key": "#fadfe5", "wait": "#e4e7eb",
               "track": "#dcf1f4"}
CARD_EDGE = {"click": "#4a7fc1", "move": "#7b61c9", "image": "#2fa36b",
             "text": "#d98f2b", "key": "#c94a6b", "wait": "#8899aa",
             "track": "#2b9faf"}


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(APP_TITLE)
        self.geometry("880x580")
        self.minsize(760, 500)
        self.steps = []
        self._sel_idx = None
        self._drag = None
        self._card_bounds = []
        self._thumb_cache = {}
        self._preview_ref = None
        self._recording = False
        self._rec_points = []
        self._rec_clicks = []
        self._rec_t0 = 0.0
        self._rec_listener_m = None
        self._rec_listener_k = None
        self.running = False
        self._closing = False
        self.status_q = queue.Queue()
        self._pick_top = None
        self._m_listener = None
        self._k_listener = None
        self._build_ui()
        self._init_db()
        self.after(100, self._poll_status)
        hk = pkbd.Listener(on_press=self._on_hotkey)
        hk.daemon = True
        hk.start()
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    # ---------------- UI ----------------
    def _build_ui(self):
        bar = ttk.Frame(self, padding=(8, 6))
        bar.pack(fill="x")
        self.btn_start = ttk.Button(bar, text="▶ 开始播放", command=self._start_run)
        self.btn_start.pack(side="right")
        self.btn_stop = ttk.Button(bar, text="■ 停止", command=self._stop_run, state="disabled")
        self.btn_stop.pack(side="right", padx=4)
        ttk.Label(bar, text="(F9=开始  F10=停止  Esc=停止录制)  ").pack(side="right")
        self.btn_rec = ttk.Button(bar, text="● 录制", command=self._toggle_record)
        self.btn_rec.pack(side="right", padx=6)
        self.var_skip = tk.BooleanVar(value=True)
        ttk.Checkbutton(bar, text="出错跳过继续", variable=self.var_skip).pack(side="right", padx=6)
        ttk.Label(bar, text="循环次数: ").pack(side="right")
        self.var_loops = tk.StringVar(value="1")
        ttk.Spinbox(bar, from_=1, to=9999, width=5, textvariable=self.var_loops).pack(side="right")

        bar2 = ttk.Frame(self, padding=(8, 0, 8, 6))
        bar2.pack(fill="x")
        ttk.Button(bar2, text="清空全部", command=self._clear_all).pack(side="left")
        ttk.Label(bar2, text="  流程名称:").pack(side="left")
        self.var_flowname = tk.StringVar(value="我的流程")
        ttk.Entry(bar2, textvariable=self.var_flowname, width=14).pack(side="left")
        ttk.Button(bar2, text="保存到数据库", command=self._save_workflow).pack(side="left", padx=4)
        ttk.Label(bar2, text=" 已有流程:").pack(side="left")
        self.cbb_flows = ttk.Combobox(bar2, state="readonly", width=14, values=[])
        self.cbb_flows.pack(side="left")
        ttk.Button(bar2, text="加载", command=self._load_workflow).pack(side="left", padx=4)
        ttk.Button(bar2, text="删除", command=self._delete_workflow).pack(side="left")
        ttk.Label(bar2, text="  (存于同目录 flows.db)").pack(side="left")

        main = ttk.Frame(self, padding=(8, 0, 8, 4))
        main.pack(fill="both", expand=True)

        # 左侧：流程卡片（点击编辑 · 拖动换位）
        left = ttk.LabelFrame(main, text="流程步骤（点击编辑 · 拖动换位）", padding=4)
        left.pack(side="left", fill="both", expand=True)
        self.flow = tk.Canvas(left, bg="#f4f4f4", highlightthickness=0, yscrollincrement=1)
        self.flow_vsb = ttk.Scrollbar(left, orient="vertical", command=self.flow.yview)
        self.flow.configure(yscrollcommand=self.flow_vsb.set)
        self.flow.grid(row=0, column=0, sticky="nsew")
        self.flow_vsb.grid(row=0, column=1, sticky="ns")
        left.rowconfigure(0, weight=1)
        left.columnconfigure(0, weight=1)
        self.flow.bind("<Button-1>", self._card_press)
        self.flow.bind("<B1-Motion>", self._card_motion)
        self.flow.bind("<ButtonRelease-1>", self._card_release)
        self.flow.bind("<MouseWheel>", self._card_wheel)
        self.flow.bind("<Configure>", lambda e: self._refresh_tree())

        # 右侧：步骤编辑区
        form = ttk.LabelFrame(main, text="步骤编辑", padding=8)
        form.pack(side="right", fill="y", padx=(8, 0))

        ttk.Label(form, text="步骤类型:").grid(row=0, column=0, sticky="e", pady=3)
        self.var_type = tk.StringVar(value=TYPE_LABELS["click"])
        cb = ttk.Combobox(form, textvariable=self.var_type, state="readonly",
                          values=[TYPE_LABELS[k] for k in FORM_TYPES], width=16)
        cb.grid(row=0, column=1, sticky="w", pady=3)
        cb.bind("<<ComboboxSelected>>", lambda e: self._refresh_form_fields())

        ttk.Label(form, text="步骤名称:").grid(row=1, column=0, sticky="e", pady=3)
        self.var_stepname = tk.StringVar()
        self.ent_stepname = ttk.Entry(form, textvariable=self.var_stepname, width=18)
        self.ent_stepname.grid(row=1, column=1, sticky="w", pady=3)

        self.lbl_xy = ttk.Label(form, text="X / Y 坐标:")
        self.lbl_xy.grid(row=2, column=0, sticky="e", pady=3)
        xybox = ttk.Frame(form)
        xybox.grid(row=2, column=1, sticky="w", pady=3)
        self.var_x = tk.StringVar(value="0")
        self.var_y = tk.StringVar(value="0")
        ttk.Spinbox(xybox, from_=-99999, to=99999, width=6, textvariable=self.var_x).pack(side="left")
        ttk.Spinbox(xybox, from_=-99999, to=99999, width=6, textvariable=self.var_y).pack(side="left", padx=4)
        self.btn_pick = ttk.Button(xybox, text="选取坐标", command=self._pick_coord)
        self.btn_pick.pack(side="left")

        self.lbl_btn = ttk.Label(form, text="鼠标方式:")
        self.lbl_btn.grid(row=3, column=0, sticky="e", pady=3)
        self.var_btn = tk.StringVar(value=BUTTON_LABELS["left"])
        self.cbb_btn = ttk.Combobox(form, textvariable=self.var_btn, state="readonly",
                                    values=list(BUTTON_LABELS.values()), width=16)
        self.cbb_btn.grid(row=3, column=1, sticky="w", pady=3)

        self.lbl_text = ttk.Label(form, text="内容:")
        self.lbl_text.grid(row=4, column=0, sticky="e", pady=3)
        self.var_text = tk.StringVar()
        self.ent_text = ttk.Entry(form, textvariable=self.var_text, width=24)
        self.ent_text.grid(row=4, column=1, sticky="w", pady=3)

        self.lbl_secs = ttk.Label(form, text="等待秒数:")
        self.lbl_secs.grid(row=5, column=0, sticky="e", pady=3)
        self.var_secs = tk.StringVar(value="1.0")
        self.ent_secs = ttk.Entry(form, textvariable=self.var_secs, width=10)
        self.ent_secs.grid(row=5, column=1, sticky="w", pady=3)

        self.lbl_img = ttk.Label(form, text="模板图片:")
        self.lbl_img.grid(row=7, column=0, sticky="e", pady=3)
        self.imgbox = ttk.Frame(form)
        self.imgbox.grid(row=7, column=1, sticky="w", pady=3)
        self.var_img = tk.StringVar()
        self.var_cx = tk.StringVar(value="")
        self.var_cy = tk.StringVar(value="")
        ttk.Entry(self.imgbox, textvariable=self.var_img, width=14, state="readonly").pack(side="left")
        ttk.Button(self.imgbox, text="截屏取图", command=self._grab_region).pack(side="left", padx=2)
        ttk.Button(self.imgbox, text="选点击位置", command=self._choose_click_point).pack(side="left", padx=2)

        self.lbl_thresh = ttk.Label(form, text="匹配阈值:")
        self.lbl_thresh.grid(row=8, column=0, sticky="e", pady=3)
        self.var_thresh = tk.StringVar(value="0.9")
        self.ent_thresh = ttk.Entry(form, textvariable=self.var_thresh, width=8)
        self.ent_thresh.grid(row=8, column=1, sticky="w", pady=3)

        self.lbl_retry = ttk.Label(form, text="重试次数:")
        self.lbl_retry.grid(row=9, column=0, sticky="e", pady=3)
        self.var_retry = tk.StringVar(value="3")
        self.ent_retry = ttk.Entry(form, textvariable=self.var_retry, width=8)
        self.ent_retry.grid(row=9, column=1, sticky="w", pady=3)

        self.var_delay = tk.StringVar(value="0.5")
        ttk.Label(form, text="完成后延迟(秒):").grid(row=6, column=0, sticky="e", pady=3)
        ttk.Entry(form, textvariable=self.var_delay, width=10).grid(row=6, column=1, sticky="w", pady=3)

        pf = ttk.Frame(form)
        pf.grid(row=10, column=0, columnspan=2, pady=(6, 0))
        self.lbl_preview = tk.Label(pf, text="（尚无模板）", fg="#999999", bg="#ffffff")
        self.lbl_preview.pack()
        self.lbl_preview_2 = tk.Label(pf, text="", fg="#666666")
        self.lbl_preview_2.pack()

        btns = ttk.Frame(form)
        btns.grid(row=11, column=0, columnspan=2, pady=(10, 2))
        ttk.Button(btns, text="添加为新步骤", command=self._add_step).grid(row=0, column=0, sticky="we", pady=2)
        ttk.Button(btns, text="更新选中步骤", command=self._update_step).grid(row=1, column=0, sticky="we", pady=2)
        ttk.Button(btns, text="删除选中步骤", command=self._delete_step).grid(row=2, column=0, sticky="we", pady=2)
        ttk.Button(btns, text="上移", width=9, command=lambda: self._move_step(-1)).grid(row=3, column=0, sticky="w", pady=2)
        ttk.Button(btns, text="下移", width=9, command=lambda: self._move_step(1)).grid(row=3, column=0, sticky="e", pady=2)
        ttk.Button(btns, text="试运行选中步骤", command=self._try_run_selected).grid(row=4, column=0, sticky="we", pady=2)

        ttk.Label(form, text="提示：输入文本通过剪贴板\n粘贴，可支持中文。「图像点击」\n先选类型再点「截屏取图」，\n在屏幕上框选要点击的目标。", foreground="#666").grid(row=12, column=0, columnspan=2, sticky="sw", pady=(14, 0))

        self.status_var = tk.StringVar(value="就绪。添加步骤后按 F9 或点击【开始播放】。")
        ttk.Label(self, textvariable=self.status_var, relief="sunken", anchor="w", padding=(6, 2)).pack(fill="x", side="bottom")
        self._refresh_form_fields()

    def _refresh_form_fields(self):
        t = LABEL2TYPE[self.var_type.get()]
        show = {"xy": t in ("click", "move"), "btn": t in ("click", "image"),
                "text": t in ("text", "key"), "secs": t in ("wait", "image"),
                "img": t == "image", "thresh": t == "image", "retry": t == "image"}
        for w, on in ((self.lbl_xy, show["xy"]), (self.btn_pick.master, show["xy"]),
                      (self.lbl_btn, show["btn"]), (self.cbb_btn, show["btn"]),
                      (self.lbl_text, show["text"]), (self.ent_text, show["text"]),
                      (self.lbl_secs, show["secs"]), (self.ent_secs, show["secs"]),
                      (self.lbl_img, show["img"]), (self.imgbox, show["img"]),
                      (self.lbl_thresh, show["thresh"]), (self.ent_thresh, show["thresh"]),
                      (self.lbl_retry, show["retry"]), (self.ent_retry, show["retry"])):
            if on:
                w.grid()
            else:
                w.grid_remove()
        self.lbl_text.config(text="文本内容:" if t == "text" else "按键(如 enter / ctrl+s):")
        self.lbl_secs.config(text="等待秒数:" if t == "wait" else "重试间隔(秒):")
        if show["img"]:
            self.lbl_preview.pack()
            self.lbl_preview_2.pack()
            self._update_preview()
        else:
            self.lbl_preview.pack_forget()
            self.lbl_preview_2.pack_forget()

    # ---------------- 卡片列表 ----------------
    @staticmethod
    def _round_rect(c, x0, y0, x1, y1, r, **kw):
        pts = [x0 + r, y0, x1 - r, y0, x1, y0, x1, y0 + r, x1, y1 - r, x1, y1,
               x1 - r, y1, x0 + r, y1, x0, y1, x0, y1 - r, x0, y0 + r, x0, y0]
        return c.create_polygon(pts, smooth=True, **kw)

    def _get_thumb(self, path):
        try:
            if path in self._thumb_cache:
                return self._thumb_cache[path]
            if not path or not os.path.isfile(path):
                return None
            img = Image.open(path)
            img.thumbnail((72, 46))
            ph = ImageTk.PhotoImage(img)
            self._thumb_cache[path] = ph
            return ph
        except Exception:
            return None

    def _update_preview(self):
        path = self.var_img.get().strip()
        try:
            img = Image.open(path).convert("RGB")
        except Exception:
            self.lbl_preview.config(image="", text="（尚无模板，点「截屏取图」）", fg="#999999", bg="#ffffff")
            return
        w, h = img.size
        pt = self._get_click_point(img.size)
        draw = ImageDraw.Draw(img)
        r = max(2, min(w, h) // 10)
        draw.ellipse([pt[0] - r, pt[1] - r, pt[0] + r, pt[1] + r], outline=(230, 40, 40), width=2)
        draw.line([pt[0] - r - 3, pt[1], pt[0] + r + 3, pt[1]], fill=(230, 40, 40), width=1)
        draw.line([pt[0], pt[1] - r - 3, pt[0], pt[1] + r + 3], fill=(230, 40, 40), width=1)
        img.thumbnail((72, 46))
        ph = ImageTk.PhotoImage(img)
        self._preview_ref = ph
        where = f"点击点 ({pt[0]}, {pt[1]})" if (self.var_cx.get().strip() or self.var_cy.get().strip()) else "点击点: 模板中心"
        self.lbl_preview.config(image=ph, text="", fg="#999999", bg="#ffffff")
        self.lbl_preview_2.config(text=where, fg="#666666")

    def _get_click_point(self, size):
        """从表单取自定义点击点（模板内像素坐标）；未设置返回中心。"""
        w, h = size
        try:
            cx = int(self.var_cx.get().strip())
            cy = int(self.var_cy.get().strip())
            return (min(max(cx, 0), w - 1), min(max(cy, 0), h - 1))
        except Exception:
            return (w // 2, h // 2)

    def _choose_click_point(self):
        path = self.var_img.get().strip()
        try:
            img = Image.open(path).convert("RGB")
        except Exception:
            messagebox.showinfo(APP_TITLE, "请先「截屏取图」截取模板。")
            return
        w, h = img.size
        scale = max(2, min(6, 260 // max(1, max(w, h)) or 2))
        disp = img.resize((w * scale, h * scale), Image.NEAREST)
        pt = self._get_click_point(img.size)

        top = tk.Toplevel(self)
        top.title("选择点击位置")
        top.transient(self)
        top.grab_set()
        top.attributes("-topmost", True)
        ttk.Label(top, text="在放大图上单击要点击的位置：", padding=(8, 4)).pack(anchor="w")
        cvar = tk.StringVar(value=f"当前点击点: ({pt[0]}, {pt[1]})")
        ttk.Label(top, textvariable=cvar, padding=(8, 0)).pack(anchor="w")
        c = tk.Canvas(top, width=disp.width, height=disp.height, highlightthickness=1,
                      highlightbackground="#999999", cursor="crosshair")
        ph = ImageTk.PhotoImage(disp)
        c.create_image(0, 0, anchor="nw", image=ph)
        c.create_oval(pt[0] * scale - 4, pt[1] * scale - 4, pt[0] * scale + 4, pt[1] * scale + 4,
                      outline="#e62828", width=2)
        c.pack(padx=8, pady=6)

        def on_click(e):
            cx = min(max(int(e.x / scale), 0), w - 1)
            cy = min(max(int(e.y / scale), 0), h - 1)
            self.var_cx.set(str(cx))
            self.var_cy.set(str(cy))
            cvar.set(f"已选点击点: ({cx}, {cy})")

        c.bind("<Button-1>", on_click)

        def apply():
            self._update_preview()
            top.destroy()

        ttk.Button(top, text="确定", command=apply).pack(pady=(0, 8))
        top.update_idletasks()
        top.geometry(f"+{self.winfo_rootx() + 200}+{self.winfo_rooty() + 60}")

    def _refresh_tree(self):
        c = self.flow
        c.delete("all")
        self._card_bounds = []
        w = max(c.winfo_width(), 340)
        x0, x1 = 10, w - 26
        y = 8
        for i, s in enumerate(self.steps):
            sel = (i == self._sel_idx)
            fill = CARD_COLORS.get(s["type"], "#eeeeee")
            edge = CARD_EDGE.get(s["type"], "#bbbbbb")
            if sel:
                edge, width = "#e04848", 2
            else:
                width = 1
            y1 = y + CARD_H
            self._round_rect(c, x0, y, x1, y1, 12, fill=fill, outline=edge, width=width)
            c.create_rectangle(x0 + 8, y + 10, x0 + 15, y1 - 10, fill=edge, outline=edge)
            title = s.get("name") or TYPE_LABELS[s["type"]]
            c.create_text(x0 + 26, y + 10, anchor="nw", text=f"{i + 1}. {title}",
                          font=("Microsoft YaHei UI", 10, "bold"), fill="#333333")
            param = self._summarize(s)
            max_chars = max(8, int((x1 - x0 - (110 if s["type"] == "image" else 42)) / 7.5))
            if len(param) > max_chars:
                param = param[:max_chars] + "…"
            c.create_text(x0 + 26, y + 33, anchor="nw", text=param,
                          font=("Microsoft YaHei UI", 9), fill="#666666")
            if s["type"] == "image":
                ph = self._get_thumb(s.get("path", ""))
                if ph:
                    c.create_image(x1 - 10 - ph.width(), y + (CARD_H - ph.height()) // 2,
                                   anchor="nw", image=ph)
            self._card_bounds.append((i, y, y1))
            y = y1 + CARD_GAP
        c.configure(scrollregion=(0, 0, w, y + 8))

    def _card_at(self, cy):
        for idx, y0, y1 in self._card_bounds:
            if y0 <= cy <= y1:
                return idx
        return None

    def _card_press(self, e):
        idx = self._card_at(self.flow.canvasy(e.y))
        self._drag = {"idx": idx, "y": e.y, "moved": False}
        if idx is not None:
            self._sel_idx = idx
            self._fill_form(self.steps[idx])
            self._refresh_tree()

    def _card_motion(self, e):
        d = self._drag
        if not d or d["idx"] is None:
            return
        if not d["moved"]:
            if abs(e.y - d["y"]) < 6:
                return
            d["moved"] = True
        target = self._card_at(self.flow.canvasy(e.y))
        if target is None:
            if self._card_bounds and self.flow.canvasy(e.y) > self._card_bounds[-1][2]:
                target = len(self.steps) - 1
        cur = d["idx"]
        if target is not None and target != cur:
            s = self.steps.pop(cur)
            self.steps.insert(target, s)
            d["idx"] = target
            self._sel_idx = target
            self._refresh_tree()

    def _card_release(self, _e):
        if self._drag and self._drag["moved"]:
            self._log("步骤拖动换位")
        self._drag = None

    def _card_wheel(self, e):
        self.flow.yview_scroll(-1 * int(e.delta / 120 * 8), "units")

    def _selected_index(self):
        if self._sel_idx is not None and 0 <= self._sel_idx < len(self.steps):
            return self._sel_idx
        return None

    # ---------------- 工具 ----------------
    @staticmethod
    def _log(msg):
        try:
            with open(LOG_PATH, "a", encoding="utf-8") as f:
                f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')}  {msg}\n")
        except Exception:
            pass

    @staticmethod
    def _to_float(v, d):
        try:
            return float(str(v).strip())
        except Exception:
            return d

    @staticmethod
    def _to_int(v, d):
        try:
            return int(float(str(v).strip()))
        except Exception:
            return d

    def _collect_form(self):
        t = LABEL2TYPE[self.var_type.get()]
        s = {"type": t,
             "name": self.var_stepname.get().strip(),
             "delay": max(0.0, self._to_float(self.var_delay.get(), 0.0))}
        if t in ("click", "move"):
            s["x"] = self._to_int(self.var_x.get(), 0)
            s["y"] = self._to_int(self.var_y.get(), 0)
        if t == "click":
            s["button"] = LABEL2BUTTON.get(self.var_btn.get(), "left")
        if t == "image":
            s["path"] = self.var_img.get().strip()
            s["threshold"] = min(1.0, max(0.5, self._to_float(self.var_thresh.get(), 0.9)))
            s["button"] = LABEL2BUTTON.get(self.var_btn.get(), "left")
            s["retries"] = min(20, max(1, self._to_int(self.var_retry.get(), 3)))
            s["retry_wait"] = max(0.0, self._to_float(self.var_secs.get(), 1.0))
            try:
                s["cx"] = int(self.var_cx.get().strip())
                s["cy"] = int(self.var_cy.get().strip())
            except Exception:
                s["cx"] = None
                s["cy"] = None
        if t == "text":
            s["text"] = self.var_text.get()
        if t == "key":
            s["key"] = self.var_text.get().strip()
        if t == "wait":
            s["seconds"] = max(0.0, self._to_float(self.var_secs.get(), 1.0))
        return s

    def _fill_form(self, s):
        self.var_type.set(TYPE_LABELS[s["type"]])
        self._refresh_form_fields()
        self.var_stepname.set(s.get("name", ""))
        self.var_x.set(str(s.get("x", 0)))
        self.var_y.set(str(s.get("y", 0)))
        self.var_btn.set(BUTTON_LABELS.get(s.get("button", "left"), BUTTON_LABELS["left"]))
        self.var_text.set(s.get("text", s.get("key", "")))
        self.var_secs.set(str(s.get("seconds", s.get("retry_wait", 1.0))))
        self.var_img.set(s.get("path", ""))
        self.var_cx.set("" if s.get("cx") is None else str(s.get("cx")))
        self.var_cy.set("" if s.get("cy") is None else str(s.get("cy")))
        self.var_thresh.set(str(s.get("threshold", 0.9)))
        self.var_retry.set(str(s.get("retries", 3)))
        self.var_delay.set(str(s.get("delay", 0.0)))

    @staticmethod
    def _summarize(s):
        t = s["type"]
        if t == "click":
            return f"({s.get('x', 0)}, {s.get('y', 0)})  {BUTTON_LABELS.get(s.get('button', 'left'))}"
        if t == "move":
            return f"移动到 ({s.get('x', 0)}, {s.get('y', 0)})"
        if t == "image":
            cx, cy = s.get("cx"), s.get("cy")
            cpt = f" 点击点({cx},{cy})" if cx is not None else " 点击点:中心"
            return (f"图像[{os.path.basename(s.get('path', ''))}] 相似度≥{s.get('threshold', 0.9):.0%}{cpt} "
                    f"{BUTTON_LABELS.get(s.get('button', 'left'))} 重试{s.get('retries', 3)}次")
        if t == "text":
            txt = s.get("text", "")
            return txt[:40] + ("…" if len(txt) > 40 else "")
        if t == "key":
            return s.get("key", "")
        if t == "wait":
            return f"{s.get('seconds', 1)} 秒"
        if t == "track":
            pts = s.get("points", [])
            dur = (pts[-1][0] / 1000.0) if pts else 0
            return f"轨迹 {len(pts)} 点 / {len(s.get('clicks', []))} 击 / {dur:.1f} 秒"
        return ""

    # ---------------- 步骤操作 ----------------
    def _collect_validated(self):
        """收集表单并做前置校验，非法返回 None 并弹窗提示。"""
        s = self._collect_form()
        if s["type"] == "track":
            messagebox.showinfo(APP_TITLE, "「轨迹回放」通过顶部「● 录制」按钮生成，请操作鼠标后按 Esc 结束录制。")
            return None
        if s["type"] == "image" and not s.get("path"):
            messagebox.showwarning(APP_TITLE, "图像点击需要先点「截屏取图」截取模板。")
            return None
        if s["type"] == "text" and not s.get("text"):
            messagebox.showwarning(APP_TITLE, "文本内容为空。")
            return None
        if s["type"] == "key" and not s.get("key"):
            messagebox.showwarning(APP_TITLE, "按键内容为空（如 enter / ctrl+s）。")
            return None
        return s

    def _add_step(self):
        s = self._collect_validated()
        if s is None:
            return
        self.steps.append(s)
        self._sel_idx = len(self.steps) - 1
        self._refresh_tree()

    def _update_step(self):
        idx = self._selected_index()
        if idx is None:
            messagebox.showinfo(APP_TITLE, "请先点击左侧步骤卡片选中一个步骤。")
            return
        if self.steps[idx]["type"] == "track":
            # 轨迹步骤只允许改名称与"完成后延迟"，轨迹本身需重新录制
            self.steps[idx]["name"] = self.var_stepname.get().strip()
            self.steps[idx]["delay"] = max(0.0, self._to_float(self.var_delay.get(), 0.0))
            self._refresh_tree()
            self.status_var.set("轨迹步骤已更新（轨迹内容需重新录制生成）。")
            return
        s = self._collect_validated()
        if s is None:
            return
        self.steps[idx] = s
        self._refresh_tree()

    def _delete_step(self):
        idx = self._selected_index()
        if idx is None:
            return
        del self.steps[idx]
        if self.steps:
            self._sel_idx = min(idx, len(self.steps) - 1)
            if idx < len(self.steps):
                self._fill_form(self.steps[self._sel_idx])
        else:
            self._sel_idx = None
        self._refresh_tree()

    def _move_step(self, d):
        idx = self._selected_index()
        if idx is None or not (0 <= idx + d < len(self.steps)):
            return
        self.steps[idx], self.steps[idx + d] = self.steps[idx + d], self.steps[idx]
        self._sel_idx = idx + d
        self._refresh_tree()

    def _clear_all(self):
        if self.steps and not messagebox.askyesno(APP_TITLE, "确定清空全部步骤？"):
            return
        self.steps = []
        self._sel_idx = None
        self._refresh_tree()

    # ---------------- 坐标选取 ----------------
    def _pick_coord(self):
        if self._pick_top is not None and self._pick_top.winfo_exists():
            return
        top = tk.Toplevel(self)
        top.title("选取坐标")
        top.attributes("-topmost", True)
        top.resizable(False, False)
        var = tk.StringVar()
        tk.Label(top, textvariable=var, padx=16, pady=10, font=("Microsoft YaHei UI", 10)).pack()
        self._pick_top = top
        self._pick_var = var

        self._m_listener = pmouse.Listener(on_click=self._on_pick_click)
        self._k_listener = pkbd.Listener(on_press=self._on_pick_key)
        self._m_listener.daemon = True
        self._k_listener.daemon = True
        self._m_listener.start()
        self._k_listener.start()
        top.protocol("WM_DELETE_WINDOW", self._pick_cancel)

        def poll():
            if not top.winfo_exists():
                return
            x, y = pyautogui.position()
            var.set(f"移动鼠标到目标位置，单击左键确认；按 Esc 取消。\n当前坐标：({x}, {y})")
            top.after(80, poll)

        poll()

    def _on_pick_click(self, x, y, button, pressed):
        if not pressed:
            return
        if button == pmouse.Button.left:
            px, py = pyautogui.position()
            self.after(0, lambda: self._pick_done(px, py))
        elif button == pmouse.Button.right:
            self.after(0, self._pick_cancel)

    def _on_pick_key(self, key):
        if key == pkbd.Key.esc:
            self.after(0, self._pick_cancel)

    def _pick_done(self, x, y):
        self.var_x.set(str(x))
        self.var_y.set(str(y))
        self._pick_close()
        self.status_var.set(f"已选取坐标：({x}, {y})")

    def _pick_cancel(self):
        self._pick_close()

    def _pick_close(self):
        for ln in (self._m_listener, self._k_listener):
            if ln is not None:
                try:
                    ln.stop()
                except Exception:
                    pass
        self._m_listener = None
        self._k_listener = None
        if self._pick_top is not None and self._pick_top.winfo_exists():
            self._pick_top.destroy()
        self._pick_top = None

    # ---------------- 框选截屏（图像点击模板） ----------------
    def _grab_region(self):
        if getattr(self, "_grab_top", None) is not None and self._grab_top.winfo_exists():
            return
        self.iconify()
        scr = pyautogui.size()
        top = tk.Toplevel(self)
        top.overrideredirect(True)
        top.geometry(f"{scr.width}x{scr.height}+0+0")
        top.attributes("-topmost", True)
        top.attributes("-alpha", 0.35)
        top.configure(bg="black")
        cv = tk.Canvas(top, bg="black", highlightthickness=0, cursor="crosshair")
        cv.pack(fill="both", expand=True)
        cv.create_text(scr.width // 2, 40,
                       text="按住左键拖动框选要点击的目标，松开即完成截取；按 Esc 取消",
                       fill="white", font=("Microsoft YaHei UI", 14))
        self._grab_top = top
        self._grab_canvas = cv
        self._grab_start = None
        self._grab_rect = None
        self._grab_cursor_start = None
        cv.bind("<ButtonPress-1>", self._grab_press)
        cv.bind("<B1-Motion>", self._grab_motion)
        cv.bind("<ButtonRelease-1>", self._grab_release)
        top.bind("<Escape>", lambda e: self._grab_close())
        top.focus_force()
        cv.focus_force()

    def _grab_press(self, e):
        self._grab_start = (e.x, e.y)
        self._grab_cursor_start = pyautogui.position()

    def _grab_motion(self, e):
        if not self._grab_start:
            return
        if self._grab_rect:
            self._grab_canvas.delete(self._grab_rect)
        self._grab_rect = self._grab_canvas.create_rectangle(
            self._grab_start[0], self._grab_start[1], e.x, e.y,
            outline="red", width=2)

    def _grab_release(self, e):
        if not self._grab_start:
            return
        # 用光标真实坐标（而非窗口画布坐标）计算区域，避免界面坐标与截屏坐标不一致
        c2 = pyautogui.position()
        c1 = self._grab_cursor_start or (e.x, e.y)
        self._log(f"截屏取图 画布坐标({self._grab_start[0]},{self._grab_start[1]})-({e.x},{e.y}) "
                  f"光标坐标{tuple(c1)}-{tuple(c2)}")
        x1, y1 = min(c1[0], c2[0]), min(c1[1], c2[1])
        x2, y2 = max(c1[0], c2[0]), max(c1[1], c2[1])
        w, h = x2 - x1, y2 - y1
        self._grab_close(restore=False)
        if w < 5 or h < 5:
            self._restore_main()
            self.status_var.set("截取区域太小，已取消。")
            return
        self.after(300, lambda: self._save_grab(x1, y1, w, h))

    def _save_grab(self, x, y, w, h):
        try:
            os.makedirs(TEMPLATE_DIR, exist_ok=True)
            dst = os.path.join(TEMPLATE_DIR, uuid.uuid4().hex[:10] + ".png")
            shot = pyautogui.screenshot()
            sx = shot.size[0] / pyautogui.size().width
            sy = shot.size[1] / pyautogui.size().height
            box = (int(x * sx), int(y * sy), int((x + w) * sx), int((y + h) * sy))
            img = shot.crop(box)
            img.save(dst)
            self._log(f"模板已保存 {os.path.basename(dst)} 区域({x},{y}) {w}x{h} 截图空间box={box}")
        except Exception as e:
            self._restore_main()
            messagebox.showerror(APP_TITLE, f"截屏失败：{e}")
            return
        self._restore_main()
        self.var_img.set(dst)
        self.var_cx.set("")
        self.var_cy.set("")
        self.status_var.set(f"已截取模板：({x},{y}) {w}×{h} 像素（点击点默认模板中心，可点「选点击位置」修改）")

    def _restore_main(self):
        try:
            self.deiconify()
            self.lift()
        except Exception:
            pass

    def _grab_close(self, restore=True):
        t = getattr(self, "_grab_top", None)
        if t is not None and t.winfo_exists():
            t.destroy()
        self._grab_top = None
        self._grab_start = None
        self._grab_rect = None
        self._grab_cursor_start = None
        if restore:
            self._restore_main()

    # ---------------- 播放 ----------------
    def _on_hotkey(self, key):
        if self._closing:
            return
        try:
            if key == pkbd.Key.f9:
                self.after(0, self._start_run)
            elif key == pkbd.Key.f10:
                self.after(0, self._stop_run)
        except Exception:
            pass

    def _start_run(self):
        if self.running or not self.steps:
            if not self.steps:
                self.status_var.set("流程为空，请先添加步骤。")
            return
        try:
            loops = max(1, int(float(self.var_loops.get())))
        except Exception:
            loops = 1
        self.running = True
        self.btn_start.config(state="disabled")
        self.btn_stop.config(state="normal")
        threading.Thread(target=self._run_worker,
                         args=(list(self.steps), loops, bool(self.var_skip.get())),
                         daemon=True).start()

    def _stop_run(self):
        self.running = False

    def _try_run_selected(self):
        idx = self._selected_index()
        if idx is None:
            messagebox.showinfo(APP_TITLE, "请先在列表中选中一个步骤。")
            return
        if self.running:
            return
        self.running = True
        self.btn_start.config(state="disabled")
        self.btn_stop.config(state="normal")
        threading.Thread(target=self._run_worker,
                         args=([self.steps[idx]], 1, bool(self.var_skip.get())),
                         daemon=True).start()

    def _sleep_stoppable(self, seconds):
        end = time.time() + seconds
        while self.running and time.time() < end:
            time.sleep(min(0.1, max(0.01, end - time.time())))

    def _exec_step(self, s):
        t = s["type"]
        if t == "click":
            pyautogui.moveTo(s["x"], s["y"], duration=MOVE_DURATION)
            time.sleep(0.08)  # 等目标稳定响应 hover，避免点击被吞
            real = pyautogui.position()
            b = s.get("button", "left")
            if b == "double":
                pyautogui.doubleClick()
            elif b == "right":
                pyautogui.rightClick()
            else:
                pyautogui.click()
            self._log(f"鼠标点击 请求({s['x']}, {s['y']}) 实际光标{tuple(real)} 方式={b}")
        elif t == "move":
            pyautogui.moveTo(s["x"], s["y"], duration=MOVE_DURATION)
            self._log(f"鼠标移动 ({s['x']}, {s['y']}) 实际{tuple(pyautogui.position())}")
        elif t == "image":
            self._exec_image_step(s)
        elif t == "text":
            pyperclip.copy(s["text"])
            pyautogui.hotkey("ctrl", "v")
            self._log(f"输入文本 len={len(s.get('text', ''))}")
        elif t == "key":
            parts = [p.strip().lower() for p in s.get("key", "").split("+") if p.strip()]
            if len(parts) > 1:
                pyautogui.hotkey(*parts)
            elif parts:
                pyautogui.press(parts[0])
            self._log(f"按键 {s.get('key', '')}")
        elif t == "wait":
            self._sleep_stoppable(float(s.get("seconds", 1.0)))
            self._log(f"等待 {s.get('seconds', 1.0)} 秒")
        elif t == "track":
            self._exec_track(s)

    # ---------------- 轨迹回放 ----------------
    def _exec_track(self, s):
        pts = s.get("points", [])
        clicks = s.get("clicks", [])
        if len(pts) < 2:
            raise RuntimeError("轨迹数据为空，请重新录制")
        events = [(t, "m", (x, y)) for t, x, y in pts[1:]]
        events += [(t, "c", (x, y, b)) for t, x, y, b in clicks]
        events.sort(key=lambda ev: ev[0])
        prev_t = pts[0][0]
        for t, kind, payload in events:
            dt = (t - prev_t) / 1000.0
            prev_t = t
            if dt > 0:
                self._sleep_stoppable(dt)
                if not self.running:
                    return
            if kind == "m":
                x, y = payload
                if (x, y) == (0, 0):
                    continue  # 避免触发左上角紧急中止
                pyautogui.moveTo(x, y, duration=0, _pause=False)
            else:
                x, y, b = payload
                pyautogui.moveTo(x, y, duration=0.05, _pause=False)
                if b == "right":
                    pyautogui.rightClick()
                else:
                    pyautogui.click()
        self._log(f"轨迹回放完成 {len(events)} 事件")

    # ---------------- 轨迹录制 ----------------
    def _toggle_record(self):
        if self._recording:
            self._stop_record()
        else:
            self._start_record()

    def _in_own_window(self, x, y):
        """忽略录制期间发生在本程序窗口内的点击。"""
        try:
            rx, ry = self.winfo_rootx(), self.winfo_rooty()
            return rx - 40 <= x < rx + self.winfo_width() + 40 and ry - 40 <= y < ry + self.winfo_height() + 40
        except Exception:
            return False

    def _start_record(self):
        if self._recording:
            return
        if self.running:
            messagebox.showinfo(APP_TITLE, "流程正在播放，请先停止播放再录制。")
            return
        self._recording = True
        self._rec_points = []
        self._rec_clicks = []
        self._rec_t0 = time.time()
        p = pyautogui.position()
        self._rec_points.append([0, p[0], p[1]])
        self.btn_rec.config(text="■ 停止录制 (Esc)")
        self.status_var.set("录制中：操作鼠标，所有移动与点击将被记录；按 Esc 或点此按钮结束。")
        self._log("=== 开始录制 ===")
        self._rec_listener_m = pmouse.Listener(on_click=self._rec_on_click)
        self._rec_listener_k = pkbd.Listener(on_press=self._rec_on_key)
        self._rec_listener_m.daemon = True
        self._rec_listener_k.daemon = True
        self._rec_listener_m.start()
        self._rec_listener_k.start()
        threading.Thread(target=self._rec_worker, daemon=True).start()

    def _rec_worker(self):
        last = pyautogui.position()
        counter = 0
        while self._recording:
            time.sleep(0.04)
            p = pyautogui.position()
            if p != last:
                last = p
                self._rec_points.append([int((time.time() - self._rec_t0) * 1000), p[0], p[1]])
            counter += 1
            if counter % 25 == 0:  # 约每秒更新一次状态
                self.status_q.put(f"录制中… 已记录 {len(self._rec_points)} 个移动点 / {len(self._rec_clicks)} 次点击")

    def _rec_on_click(self, x, y, button, pressed):
        if not pressed or not self._recording:
            return
        if self._in_own_window(x, y):
            return
        if button == pmouse.Button.left:
            b = "left"
        elif button == pmouse.Button.right:
            b = "right"
        else:
            return
        self._rec_clicks.append([int((time.time() - self._rec_t0) * 1000), x, y, b])

    def _rec_on_key(self, key):
        if key == pkbd.Key.esc:
            self.after(0, self._stop_record)

    def _stop_record(self):
        if not self._recording:
            return
        self._recording = False
        for ln in (self._rec_listener_m, self._rec_listener_k):
            if ln is not None:
                try:
                    ln.stop()
                except Exception:
                    pass
        self._rec_listener_m = None
        self._rec_listener_k = None
        p = pyautogui.position()
        self._rec_points.append([int((time.time() - self._rec_t0) * 1000), p[0], p[1]])
        self.btn_rec.config(text="● 录制")
        points, clicks = self._rec_points, self._rec_clicks
        if len(points) < 2 and not clicks:
            self.status_var.set("未录到任何鼠标操作，已取消。")
            self._log("录制取消（无内容）")
            return
        segments = self._split_track_by_clicks(points, clicks)
        if not segments:
            self.status_var.set("未录到有效内容，已取消。")
            return
        names = self._ask_segment_names(segments)
        if names is None:
            self.status_var.set("录制已丢弃。")
            self._log("录制丢弃")
            return
        added = 0
        for name, sg in zip(names, segments):
            self.steps.append({"type": "track", "name": name,
                               "points": sg["points"], "clicks": sg["clicks"], "delay": 0.5})
            added += 1
        self._sel_idx = len(self.steps) - added
        self._refresh_tree()
        self.status_var.set(f"录制完成：已按点击切分为 {added} 个轨迹步骤，可逐个点击编辑。")
        self._log(f"录制完成: {len(points)}点 {len(clicks)}击 → {added} 段")

    @staticmethod
    def _split_track_by_clicks(points, clicks):
        """按点击把轨迹切段：每段 = 从上次点击后移动到本次点击位置 + 该次点击；
        最后一段为末次点击之后的收尾移动（无点击）。"""
        segments = []
        pi = 1
        seg_pts = [points[0]] if points else []
        for t, x, y, b in clicks:
            while pi < len(points) and points[pi][0] <= t:
                seg_pts.append(points[pi])
                pi += 1
            seg_pts.append([t, x, y])
            segments.append({"points": seg_pts, "clicks": [[t, x, y, b]]})
            seg_pts = [[t, x, y]]
        while pi < len(points):
            seg_pts.append(points[pi])
            pi += 1
        if len(seg_pts) > 1:
            segments.append({"points": seg_pts, "clicks": []})
        return [sg for sg in segments if sg["clicks"] or len(sg["points"]) > 1]

    def _ask_segment_names(self, segments):
        """命名对话框：为每段轨迹填自定义名称。返回名称列表；取消返回 None。"""
        top = tk.Toplevel(self)
        top.title("命名轨迹段")
        top.transient(self)
        top.grab_set()
        top.attributes("-topmost", True)
        ttk.Label(top, text=f"录制完成：按点击切分为 {len(segments)} 段，为每段起个名字：",
                  padding=(12, 8)).pack(anchor="w")
        wrap = ttk.Frame(top)
        wrap.pack(fill="both", expand=True, padx=12)
        if len(segments) > 8:
            inner = tk.Canvas(wrap, highlightthickness=0, height=280)
            sb = ttk.Scrollbar(wrap, orient="vertical", command=inner.yview)
            holder = ttk.Frame(inner)
            inner.create_window((0, 0), window=holder, anchor="nw")
            holder.bind("<Configure>", lambda e: inner.configure(scrollregion=inner.bbox("all")))
            inner.configure(yscrollcommand=sb.set)
            inner.pack(side="left", fill="both", expand=True)
            sb.pack(side="right", fill="y")
            inner.bind("<MouseWheel>", lambda e: inner.yview_scroll(-1 * int(e.delta / 120 * 8), "units"))
            parent = holder
        else:
            parent = wrap
        entries = []
        for i, sg in enumerate(segments, 1):
            if sg["clicks"]:
                _t, x, y, b = sg["clicks"][0]
                desc = f"{BUTTON_LABELS.get(b, b)} @ ({x}, {y})"
            else:
                desc = "仅移动（无点击）"
            ttk.Label(parent, text=f"段{i} · {desc}").grid(row=i - 1, column=0, sticky="w", pady=4, padx=(0, 8))
            var = tk.StringVar(value=f"轨迹{i}")
            ttk.Entry(parent, textvariable=var, width=22).grid(row=i - 1, column=1, sticky="w", pady=4)
            entries.append(var)
        result = []
        done = {"v": False}

        def confirm():
            result.extend(v.get().strip() or f"轨迹{i + 1}" for i, v in enumerate(entries))
            done["v"] = True
            top.destroy()

        bf = ttk.Frame(top, padding=(10, 8))
        bf.pack(fill="x")
        ttk.Button(bf, text="全部添加到流程", command=confirm).pack(side="right")
        ttk.Button(bf, text="取消（丢弃录制）", command=top.destroy).pack(side="right", padx=6)
        top.update_idletasks()
        top.geometry(f"+{self.winfo_rootx() + 140}+{self.winfo_rooty() + 90}")
        self.wait_window(top)
        return result if done["v"] else None

    # ---------------- 图像识别点击 ----------------
    def _find_on_screen(self, path, thresh=None):
        """截屏并查找模板。优先原尺寸匹配（达标即返回），否则多尺度兜底。
        返回 (相似度, 左上角坐标, (高, 宽), 使用缩放, (光标空间换算比x, y))"""
        scr = pyautogui.size()
        color = cv2.cvtColor(np.array(pyautogui.screenshot()), cv2.COLOR_RGB2BGR)
        screen = cv2.cvtColor(color, cv2.COLOR_BGR2GRAY)
        tpl_img = cv2.imread(path, cv2.IMREAD_GRAYSCALE)
        if tpl_img is None:
            raise RuntimeError(f"无法读取模板图片：{path}")
        if float(tpl_img.std()) < 3.0:
            raise RuntimeError("模板近乎纯色、无可辨特征，无法可靠定位，请重新截屏取图")
        best = (-1.0, (0, 0), tpl_img.shape, 1.0)

        def try_scale(scale):
            nonlocal best
            th, tw = int(tpl_img.shape[0] * scale), int(tpl_img.shape[1] * scale)
            if th < 8 or tw < 8 or th > screen.shape[0] or tw > screen.shape[1]:
                return
            tpl = cv2.resize(tpl_img, (tw, th),
                             interpolation=cv2.INTER_AREA if scale < 1 else cv2.INTER_LINEAR)
            res = cv2.matchTemplate(screen, tpl, cv2.TM_CCOEFF_NORMED)
            _, mv, _, ml = cv2.minMaxLoc(res)
            if np.isfinite(mv) and mv > best[0]:
                best = (float(mv), ml, (th, tw), scale)

        try_scale(1.0)
        if thresh is None or best[0] < thresh:
            for scale in (0.95, 1.05, 0.9, 1.1, 0.85, 1.15):
                try_scale(scale)
        score, (px, py), (th, tw), scale = best
        # 调试图：标出匹配位置与中心点，偏差时直接看此图定位原因
        try:
            dbg = color.copy()
            cv2.rectangle(dbg, (px, py), (px + tw, py + th), (0, 0, 255), 2)
            cv2.circle(dbg, (px + tw // 2, py + th // 2), 5, (0, 255, 0), -1)
            cv2.putText(dbg, f"{score:.2f} x{scale:.2f}", (px, max(14, py - 6)),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 255, 255), 1)
            cv2.imwrite(DEBUG_IMG, dbg)
        except Exception:
            pass
        # 截图空间 → 光标空间 换算比（DPI 缩放不一致时自动校正）
        sx = scr.width / color.shape[1]
        sy = scr.height / color.shape[0]
        self._log(f"图像匹配 {os.path.basename(path)} 相似度={score:.1%} 缩放={scale:.2f} "
                  f"位置({px},{py}) 尺寸{tw}x{th} 屏幕{scr.width}x{scr.height} 截图{color.shape[1]}x{color.shape[0]}")
        return best + ((sx, sy), (tpl_img.shape[1], tpl_img.shape[0]))

    def _exec_image_step(self, s):
        path = s.get("path", "")
        if not path or not os.path.isfile(path):
            raise RuntimeError(f"模板图片不存在：{path}")
        thresh = float(s.get("threshold", 0.9))
        retries = int(s.get("retries", 3))
        b = s.get("button", "left")
        best_score = 0.0
        for attempt in range(1, retries + 1):
            score, (px, py), (th, tw), scale, (sx, sy), (ow, oh) = self._find_on_screen(path, thresh)
            if score >= thresh:
                # 点击点：模板内自定义偏移（未设置则中心），随匹配缩放换算
                cx, cy = s.get("cx"), s.get("cy")
                if cx is None or cy is None:
                    ox, oy = tw / 2.0, th / 2.0
                else:
                    ox, oy = cx * (tw / float(ow)), cy * (th / float(oh))
                cx_cur = int((px + ox) * sx)
                cy_cur = int((py + oy) * sy)
                pyautogui.moveTo(cx_cur, cy_cur, duration=MOVE_DURATION)
                time.sleep(0.08)
                real = pyautogui.position()
                if b == "double":
                    pyautogui.doubleClick()
                elif b == "right":
                    pyautogui.rightClick()
                else:
                    pyautogui.click()
                self._log(f"图像点击 → 计算({cx_cur},{cy_cur}) 实际光标{tuple(real)} 方式={b}")
                if abs(real[0] - cx_cur) > 2 or abs(real[1] - cy_cur) > 2:
                    self._log("警告：实际光标与目标不一致，存在坐标空间偏移！")
                self.status_q.put(f"图像匹配成功：相似度 {score:.0%}，已点击 ({cx_cur}, {cy_cur})。")
                return
            best_score = max(best_score, score)
            if attempt < retries:
                self._sleep_stoppable(float(s.get("retry_wait", 1.0)))
                if not self.running:
                    return
        if best_score <= 0:
            raise RuntimeError("模板无法匹配（图片异常或纯色无特征），请重新截屏取图")
        raise RuntimeError(f"未找到相似度≥{thresh:.0%}的目标（最高 {best_score:.0%}，可查看 debug_last_match.png）")

    def _run_worker(self, steps, loops, skip_on_fail):
        try:
            try:
                shot = pyautogui.screenshot()
                self._log(f"=== 开始播放 {loops} 轮 x {len(steps)} 步 | 屏幕{pyautogui.size().width}x{pyautogui.size().height} 截图{shot.size[0]}x{shot.size[1]} ===")
            except Exception:
                pass
            for i in range(3, 0, -1):
                self.status_q.put(f"{i} 秒后开始执行（鼠标移到屏幕左上角可紧急中止）…")
                self._sleep_stoppable(1.0)
                if not self.running:
                    return
            for lp in range(loops):
                for i, s in enumerate(steps, 1):
                    if not self.running:
                        return
                    label = f"步骤{i}({s.get('name') or TYPE_LABELS[s['type']]})"
                    self.status_q.put(f"第 {lp + 1}/{loops} 轮 · {label}：{self._summarize(s)}")
                    try:
                        self._exec_step(s)
                    except pyautogui.FailSafeException:
                        self.status_q.put("触发紧急中止（鼠标移到屏幕左上角）。")
                        self._log("紧急中止（鼠标移到屏幕左上角）")
                        self.running = False
                        return
                    except Exception as e:
                        msg = f"{label} 出错：{e}"
                        self._log(msg)
                        if skip_on_fail:
                            self.status_q.put(msg + " —— 已跳过，继续执行后面步骤。")
                            self._sleep_stoppable(float(s.get("delay", 0.0)))
                            continue
                        self.status_q.put(msg + "（未勾选「出错跳过继续」，流程停止）")
                        return
                    self._sleep_stoppable(float(s.get("delay", 0.0)))
            self.status_q.put(f"播放完成（共 {loops} 轮）。")
            self._log("=== 播放完成 ===")
        except Exception as e:
            self.status_q.put(f"执行出错：{e}")
            self._log(f"执行出错: {e}")
        finally:
            self.running = False
            self.status_q.put("__DONE__")

    def _poll_status(self):
        try:
            while True:
                msg = self.status_q.get_nowait()
                if msg == "__DONE__":
                    self.btn_start.config(state="normal")
                    self.btn_stop.config(state="disabled")
                else:
                    self.status_var.set(msg)
        except queue.Empty:
            pass
        if not self.running and str(self.btn_stop["state"]) == "normal":
            self.btn_start.config(state="normal")
            self.btn_stop.config(state="disabled")
        self.after(120, self._poll_status)

    # ---------------- 流程数据库（SQLite） ----------------
    def _init_db(self):
        try:
            os.makedirs(DATA_DIR, exist_ok=True)
            if not os.path.isfile(DB_PATH):
                legacy = os.path.join(APP_DIR, "flows.db")
                if os.path.isfile(legacy):
                    # 兼容旧版：exe 同目录的流程库整体迁移到用户数据目录，不丢数据
                    shutil.copyfile(legacy, DB_PATH)
                    self._log(f"旧流程库已迁移: {legacy} → {DB_PATH}")
            self.db = sqlite3.connect(DB_PATH)
            self.db.execute("""CREATE TABLE IF NOT EXISTS workflows (
                name TEXT PRIMARY KEY,
                steps TEXT NOT NULL,
                updated_at TEXT)""")
            self.db.commit()
            empty = self.db.execute("SELECT COUNT(*) FROM workflows").fetchone()[0] == 0
            if empty:
                self._migrate_json_flows()
            self._refresh_flow_list()
        except Exception as e:
            messagebox.showerror(APP_TITLE, f"流程数据库初始化失败：{e}\n路径：{DB_PATH}")

    def _migrate_json_flows(self):
        """首次启动时把旧 JSON 流程自动导入数据库。"""
        imported = 0
        for d in (APP_DIR, TEMPLATE_DIR):
            try:
                names = os.listdir(d)
            except Exception:
                continue
            for fn in names:
                if not fn.lower().endswith(".json"):
                    continue
                try:
                    with open(os.path.join(d, fn), "r", encoding="utf-8") as f:
                        data = json.load(f)
                    steps = data.get("steps", data) if isinstance(data, dict) else data
                    steps = [s for s in steps if isinstance(s, dict) and s.get("type") in TYPE_LABELS]
                    if not steps:
                        continue
                    self.db.execute(
                        "INSERT INTO workflows(name, steps, updated_at) VALUES(?,?,?) "
                        "ON CONFLICT(name) DO UPDATE SET steps=excluded.steps, updated_at=excluded.updated_at",
                        (os.path.splitext(fn)[0], json.dumps(steps, ensure_ascii=False),
                         time.strftime("%Y-%m-%d %H:%M:%S")))
                    imported += 1
                except Exception:
                    continue
        if imported:
            self.db.commit()
            self._log(f"自动迁移 {imported} 个 JSON 流程到数据库")

    def _refresh_flow_list(self):
        rows = self.db.execute("SELECT name FROM workflows ORDER BY updated_at DESC").fetchall()
        self.cbb_flows["values"] = [r[0] for r in rows]
        if rows and not self.cbb_flows.get():
            self.cbb_flows.set(rows[0][0])

    def _save_workflow(self):
        name = self.var_flowname.get().strip() or self.cbb_flows.get().strip()
        if not name:
            messagebox.showinfo(APP_TITLE, "请先填写流程名称。")
            return
        if not self.steps:
            messagebox.showinfo(APP_TITLE, "流程为空，请先添加步骤。")
            return
        if self.db.execute("SELECT 1 FROM workflows WHERE name=?", (name,)).fetchone():
            if not messagebox.askyesno(APP_TITLE, f"流程「{name}」已存在，覆盖？"):
                return
        self.db.execute(
            "INSERT INTO workflows(name, steps, updated_at) VALUES(?,?,?) "
            "ON CONFLICT(name) DO UPDATE SET steps=excluded.steps, updated_at=excluded.updated_at",
            (name, json.dumps(self.steps, ensure_ascii=False), time.strftime("%Y-%m-%d %H:%M:%S")))
        self.db.commit()
        self.var_flowname.set(name)
        self.cbb_flows.set(name)
        self._refresh_flow_list()
        self.status_var.set(f"流程「{name}」已保存（{len(self.steps)} 个步骤）。")
        self._log(f"流程保存: {name} ({len(self.steps)} 步)")

    def _load_workflow(self):
        name = self.cbb_flows.get().strip() or self.var_flowname.get().strip()
        if not name:
            messagebox.showinfo(APP_TITLE, "请先在「已有流程」下拉框选择要加载的流程。")
            return
        row = self.db.execute("SELECT steps FROM workflows WHERE name=?", (name,)).fetchone()
        if not row:
            messagebox.showinfo(APP_TITLE, f"数据库中没有名为「{name}」的流程。")
            return
        steps = json.loads(row[0])
        self.steps = [s for s in steps if isinstance(s, dict) and s.get("type") in TYPE_LABELS]
        self._sel_idx = 0 if self.steps else None
        if self.steps:
            self._fill_form(self.steps[0])
        self._refresh_tree()
        self.status_var.set(f"已加载流程「{name}」：{len(self.steps)} 个步骤。")

    def _delete_workflow(self):
        name = self.cbb_flows.get().strip()
        if not name:
            messagebox.showinfo(APP_TITLE, "请先在「已有流程」下拉框选择要删除的流程。")
            return
        if not messagebox.askyesno(APP_TITLE, f"确定删除流程「{name}」？此操作不可恢复。"):
            return
        self.db.execute("DELETE FROM workflows WHERE name=?", (name,))
        self.db.commit()
        self._refresh_flow_list()
        self.status_var.set(f"流程「{name}」已删除。")

    def _on_close(self):
        self._closing = True
        self.running = False
        if self._recording:
            self._recording = False
            for ln in (self._rec_listener_m, self._rec_listener_k):
                if ln is not None:
                    try:
                        ln.stop()
                    except Exception:
                        pass
        self._pick_close()
        try:
            self.db.close()
        except Exception:
            pass
        self.destroy()


if __name__ == "__main__":
    App().mainloop()
