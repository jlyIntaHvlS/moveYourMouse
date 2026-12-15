#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""moveYourMouse —— customizable mouse/keyboard automation flows

Features:
- Step types: mouse click / mouse move / image click / type text / press keys / wait
- Step list as rounded cards: click to edit, drag to reorder, thumbnails for image steps
- Per-step "delay after" seconds
- Coordinate picking: move the mouse, left-click to confirm (live coordinates), Esc/right-click to cancel
- Image click: screen-capture a template, click when similarity >= threshold, multi-scale / retries / DPI aware
- Global hotkeys: F9 start, F10 stop; move mouse to the top-left corner for emergency stop
- Flows stored in SQLite (flows.db), named save/load/delete, auto-migrates legacy JSON
- Full execution log in run.log, image match debug image in debug_last_match.png
- UI languages: English (default) / 中文 / Français — switchable in-app, persisted across restarts
"""
import ctypes
import json
import os
import queue
import shutil
import sqlite3
import subprocess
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


def _imread_u(path, flags=None):
    """D-02: Windows 下 cv2.imread 只认 ANSI 码页路径——中文目录/中文用户名直接返回
    None（文件明明存在）。改为 Python 读字节 + cv2.imdecode，任意 Unicode 路径可用。"""
    flags = cv2.IMREAD_GRAYSCALE if flags is None else flags
    try:
        with open(path, "rb") as f:
            buf = np.frombuffer(f.read(), dtype=np.uint8)
        if buf.size == 0:
            return None
        return cv2.imdecode(buf, flags)
    except Exception:
        return None


def _imwrite_u(path, img):
    """D-02: 与 _imread_u 对应——imencode 后由 Python 写文件，规避非 ASCII 路径失效。"""
    try:
        ok, buf = cv2.imencode(".png", img)
        if not ok:
            return False
        with open(path, "wb") as f:
            f.write(buf.tobytes())
        return True
    except Exception:
        return False


def _resolve_template(path):
    """D-09(只读兼容): 旧流程/examples 存的是录机绝对路径，换机必坏。
    原路径不存在时按文件名回退当前模板目录 → 旧程序目录 → 用户数据目录。
    不改存储格式（完整修复涉及格式迁移，留待人工决策），只保证运行时能找到图。"""
    if not path:
        return path
    if os.path.isfile(path):
        return path
    name = os.path.basename(path.replace("\\", "/"))
    if name:
        for d in (TEMPLATE_DIR, LEGACY_TEMPLATE_DIR, os.path.join(DATA_DIR, "templates")):
            cand = os.path.join(d, name)
            if os.path.isfile(cand):
                return cand
    return path

MOVE_DURATION = 0.1  # all mouse moves finish within 100ms
# When packaged as exe, __file__ points to the temp extraction dir;
# logs/templates/db must follow the exe directory
if getattr(sys, "frozen", False):
    APP_DIR = os.path.dirname(os.path.abspath(sys.executable))
else:
    APP_DIR = os.path.dirname(os.path.abspath(__file__))
# Persistent data lives in a fixed user-data directory, decoupled from the exe
# location — updating/moving the exe never resets your flows
_data_root = os.environ.get("APPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Roaming")
DATA_DIR = os.path.join(_data_root, "moveYourMouse")
DB_PATH = os.path.join(DATA_DIR, "flows.db")
SETTINGS_PATH = os.path.join(DATA_DIR, "settings.json")
LOCK_PATH = os.path.join(DATA_DIR, "app.lock")


def _is_writable_dir(d):
    """目录可创建且可写？装进 Program Files 等只读位置时返回 False（D-13）。"""
    try:
        os.makedirs(d, exist_ok=True)
        probe = os.path.join(d, ".wym_write_test")
        with open(probe, "w", encoding="utf-8") as f:
            f.write("1")
        os.remove(probe)
        return True
    except Exception:
        return False


# D-13: 日志/模板/调试图优先程序目录（保持旧行为）；程序目录只读时整体回退到
# 用户数据目录——此前装 Program Files 会导致日志静默全丢、截屏取图必败。
# 旧位置模板仍可命中（见 _resolve_template）。
_RES_DIR = APP_DIR if _is_writable_dir(APP_DIR) else DATA_DIR
try:  # D-13: 回退目录须即刻确保存在，否则首条日志写入失败会触发 D-19 熔断、日志全灭
    os.makedirs(_RES_DIR, exist_ok=True)
except Exception:
    pass
LEGACY_TEMPLATE_DIR = os.path.join(APP_DIR, "templates")
TEMPLATE_DIR = os.path.join(_RES_DIR, "templates")
LOG_PATH = os.path.join(_RES_DIR, "run.log")
DEBUG_IMG = os.path.join(_RES_DIR, "debug_last_match.png")

# ---------------- i18n ----------------
LANG_CHOICES = ("en", "zh", "fr")
LANG_DISPLAY = {"en": "English", "zh": "中文", "fr": "Français"}
LANG_D2K = {v: k for k, v in LANG_DISPLAY.items()}


def _load_settings():
    try:
        with open(SETTINGS_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        # D-14: 文件是合法 JSON 但不是对象（列表/字符串/null）时，
        # 旧代码 .get 直接 AttributeError、模块级崩溃
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_setting(key, value):
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        st = _load_settings()
        st[key] = value
        with open(SETTINGS_PATH, "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False)
    except Exception:
        pass


def _pid_alive(pid):
    """D-07: 判断 PID 存活。Windows 用 OpenProcess（os.kill 在 NT 上语义不可靠），
    POSIX 用 signal 0。"""
    if pid <= 0:
        return False
    if sys.platform == "win32":
        try:
            k32 = ctypes.windll.kernel32
            h = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
            if not h:
                return False
            code = ctypes.c_ulong()
            ok = k32.GetExitCodeProcess(h, ctypes.byref(code))
            k32.CloseHandle(h)
            return bool(ok) and code.value == 259  # STILL_ACTIVE
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _acquire_single_instance():
    """D-07: 锁文件单实例守卫；False=另一实例在运行。
    语言重启的子进程读到 'restart <pid>' 标记时，最多等 8 秒让旧实例退出再接管，
    避免把合法重启误杀；守卫自身异常一律放行（宁可双开也不锁死用户）。"""
    try:
        raw = ""
        try:
            with open(LOCK_PATH, "r", encoding="utf-8") as f:
                raw = f.read().strip()
        except OSError:
            raw = ""
        parts = raw.split()
        pid = int(parts[-1]) if parts and parts[-1].lstrip("-").isdigit() else -1
        if pid > 0 and pid != os.getpid() and _pid_alive(pid):
            if len(parts) < 2 or parts[0] != "restart":
                return False
            deadline = time.time() + 8.0
            while _pid_alive(pid) and time.time() < deadline:
                time.sleep(0.2)
            if _pid_alive(pid):
                return False
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(LOCK_PATH, "w", encoding="utf-8") as f:
            f.write(str(os.getpid()))
        return True
    except Exception:
        return True


def _release_single_instance():
    """D-07: 退出时释放锁（仅当锁属于本进程才删，避免误删重启子进程的新锁）。"""
    try:
        with open(LOCK_PATH, "r", encoding="utf-8") as f:
            if f.read().strip() == str(os.getpid()):
                os.remove(LOCK_PATH)
    except Exception:
        pass


LANG = _load_settings().get("lang", "en")
if LANG not in LANG_CHOICES:
    LANG = "en"

STRINGS = {
    "en": {
        "app_title": "moveYourMouse Mouse Flow Helper",
        "type_click": "Mouse Click", "type_move": "Mouse Move", "type_image": "Image Click",
        "type_text": "Type Text", "type_key": "Press Keys", "type_wait": "Wait", "type_track": "Track Replay",
        "btn_left": "Left Click", "btn_double": "Double Click", "btn_right": "Right Click",
        "start_play": "▶ Start", "stop": "■ Stop", "hint_hotkeys": "(F9=Start  F10=Stop  Esc=Stop recording)  ",
        "rec": "● Record", "stop_rec": "■ Stop recording (Esc)",
        "skip_on_error": "Skip errors", "loops": "Loops: ",
        "clear_all": "Clear all", "flow_name": "  Flow name:", "default_flow": "My Flow",
        "save_db": "Save", "existing_flows": " Saved flows:", "load": "Load", "delete": "Delete",
        "stored_note": "  (flows.db)",
        "steps_frame": "Steps (click to edit · drag to reorder)", "edit_frame": "Step Editor",
        "step_type": "Step type:", "step_name": "Step name:", "xy": "X / Y coords:",
        "pick_coord": "Pick coords", "mouse_button": "Mouse action:", "content": "Content:",
        "text_content": "Text:", "key_hint": "Keys (e.g. enter / ctrl+s):",
        "wait_secs": "Wait seconds:", "retry_wait_lbl": "Retry interval (s):",
        "template": "Template image:", "grab": "Capture", "choose_point": "Click point",
        "threshold": "Match threshold:", "retries": "Retries:", "delay": "Delay after (s):",
        "no_template": "(no template yet)", "no_template_hint": "(no template — use Capture)",
        "click_point": "Click point", "click_point_center": "Click point: template center",
        "add_step": "Add as new step", "update_step": "Update selected", "delete_step": "Delete selected",
        "move_up": "Up", "move_down": "Down", "try_run": "Test selected step",
        "tip_text": "Tip: text is typed via clipboard\npaste (supports any language).\nFor Image Click: pick the type,\nthen Capture and drag a box\naround the target on screen.",
        "status_ready": "Ready. Add steps, then press F9 or click ▶ Start.",
        "need_template_msg": "Capture a template image first (Capture button).",
        "choose_point_title": "Choose click position",
        "click_on_zoom": "Click the desired position on the zoomed image:",
        "current_point": "Current click point: ({}, {})", "selected_point": "Selected: ({}, {})",
        "ok": "OK",
        "track_info": "Track steps are created with the ● Record button: operate the mouse, then press Esc to finish recording.",
        "img_need_grab": "Image Click needs a template — click Capture first.",
        "empty_text": "Text is empty.", "empty_key": "Keys are empty (e.g. enter / ctrl+s).",
        "select_card": "Click a step card on the left to select it first.",
        "track_updated": "Track step updated (the track itself must be re-recorded).",
        "confirm_clear": "Clear all steps?",
        "pick_title": "Pick coordinates",
        "pick_prompt": "Move the mouse to the target, left-click to confirm; press Esc to cancel.\nCurrent: ({}, {})",
        "coord_selected": "Coordinates set: ({}, {})",
        "grab_hint": "Hold left button and drag to box-select the target, release to capture; press Esc to cancel",
        "too_small": "Selection too small — cancelled.",
        "grab_failed": "Capture failed: {}",
        "template_saved": "Template captured: ({},{}) {}×{} px (click point defaults to center — use Click point to change)",
        "empty_flow": "The flow is empty — add steps first.",
        "select_step": "Select a step in the list first.",
        "playing_stop_first": "A flow is playing — stop it before recording.",
        "recording_status": "Recording: all mouse moves & clicks are captured; press Esc or click this button to finish.",
        "rec_progress": "Recording… {} move points / {} clicks captured",
        "rec_empty": "Nothing recorded — cancelled.",
        "rec_invalid": "No valid content recorded — cancelled.",
        "name_segs_title": "Name track segments",
        "name_segs_prompt": "Recording done: split into {} segments by clicks — name each one:",
        "move_only": "Move only (no click)",
        "seg_label": "Segment {}", "track_default": "Track {}",
        "add_all": "Add all to flow", "cancel_discard": "Cancel (discard)",
        "rec_done_status": "Recording done: split into {} track steps — click each card to edit.",
        "tpl_read_failed": "Cannot read template image: {}",
        "tpl_solid": "Template is nearly solid color with no usable features; recapture it",
        "track_empty": "Track data is empty — re-record",
        "tpl_missing": "Template image not found: {}",
        "img_match_ok": "Image matched: {} — clicked ({}, {}).",
        "img_nomatch_hard": "Template cannot match (corrupt or featureless image) — recapture it",
        "img_nomatch": "No target with similarity ≥{} (best {}, see debug_last_match.png)",
        "countdown": "Starting in {}s (move mouse to the top-left corner for emergency stop)…",
        "step_label": "Step {}({})", "round_msg": "Round {}/{} · {}: {}",
        "failsafe": "Emergency stop triggered (mouse at top-left corner).",
        "step_error": "{} failed: {}", "skipped_cont": " — skipped, continuing with next steps.",
        "not_skipped": " (Skip errors unchecked — flow stopped)",
        "play_done": "Playback finished ({} round(s)).",
        "exec_error": "Execution error: {}",
        "db_init_failed": "Failed to initialize the flow database: {}\nPath: {}",
        "need_name": "Enter a flow name first.",
        "overwrite": "Flow \"{}\" already exists. Overwrite?",
        "flow_saved": "Flow \"{}\" saved ({} steps).",
        "choose_load": "Pick a flow from the Saved flows dropdown first.",
        "not_found": "No flow named \"{}\" in the database.",
        "flow_loaded": "Loaded flow \"{}\": {} steps.",
        "choose_delete": "Pick a flow from the Saved flows dropdown first.",
        "confirm_delete": "Delete flow \"{}\"? This cannot be undone.",
        "flow_deleted": "Flow \"{}\" deleted.",
        "move_to": "Move to ({}, {})",
        "img_summary": "Image[{}] ≥{}{} {} retry {}",
        "center": "center", "secs_sum": "{} s",
        "track_summary": "Track {} pts / {} clicks / {} s",
        "lang_restart": "Language changed. The application will restart to apply it.",
        "track_editor": "Track Editor — click / drag on the timeline to place the cursor",
        "tl_cut_before": "Cut before cursor", "tl_cut_after": "Cut after cursor",
        "tl_split": "Split at cursor", "tl_restore": "Restore full take",
        "tl_speed": "Playback speed:",
        "tl_info": "Cursor {}s / total {}s · {} pts · {} clicks",
        "tl_too_short": "Resulting track would be too short — cancelled.",
        "tl_no_orig": "No original take kept yet — nothing to restore.",
        "rec_playing_conflict": "Recording in progress — stop it first (Esc) before playback.",
        "already_running": "moveYourMouse is already running — only one instance is allowed.",
        "stop_pending": "Previous run is stopping — try again in a moment.",
        "key_unknown": "Unknown key(s): {} — check the spelling (e.g. enter, ctrl+s).",
        "db_unavailable": "Flow database unavailable (init failed); Save/Load/Delete are disabled.\nPath: {}\nReason: {}",
        "flow_save_failed": "Saving the flow failed: {}",
        "flow_load_failed": "Loading the flow failed: {}",
        "flow_delete_failed": "Deleting the flow failed: {}",
        "tpl_small": "Template image is too small ({}x{}) — capture a larger area (at least 8 px per side).",
    },
    "zh": {
        "app_title": "moveYourMouse 鼠标流程助手",
        "type_click": "鼠标点击", "type_move": "鼠标移动", "type_image": "图像点击",
        "type_text": "输入文本", "type_key": "按键", "type_wait": "等待", "type_track": "轨迹回放",
        "btn_left": "左键单击", "btn_double": "双击", "btn_right": "右键单击",
        "start_play": "▶ 开始播放", "stop": "■ 停止", "hint_hotkeys": "(F9=开始  F10=停止  Esc=停止录制)  ",
        "rec": "● 录制", "stop_rec": "■ 停止录制 (Esc)",
        "skip_on_error": "出错跳过继续", "loops": "循环次数: ",
        "clear_all": "清空全部", "flow_name": "  流程名称:", "default_flow": "我的流程",
        "save_db": "保存到数据库", "existing_flows": " 已有流程:", "load": "加载", "delete": "删除",
        "stored_note": "  (存于 flows.db)",
        "steps_frame": "流程步骤（点击编辑 · 拖动换位）", "edit_frame": "步骤编辑",
        "step_type": "步骤类型:", "step_name": "步骤名称:", "xy": "X / Y 坐标:",
        "pick_coord": "选取坐标", "mouse_button": "鼠标方式:", "content": "内容:",
        "text_content": "文本内容:", "key_hint": "按键(如 enter / ctrl+s):",
        "wait_secs": "等待秒数:", "retry_wait_lbl": "重试间隔(秒):",
        "template": "模板图片:", "grab": "截屏取图", "choose_point": "选点击位置",
        "threshold": "匹配阈值:", "retries": "重试次数:", "delay": "完成后延迟(秒):",
        "no_template": "（尚无模板）", "no_template_hint": "（尚无模板，点「截屏取图」）",
        "click_point": "点击点", "click_point_center": "点击点: 模板中心",
        "add_step": "添加为新步骤", "update_step": "更新选中步骤", "delete_step": "删除选中步骤",
        "move_up": "上移", "move_down": "下移", "try_run": "试运行选中步骤",
        "tip_text": "提示：输入文本通过剪贴板\n粘贴，可支持中文。「图像点击」\n先选类型再点「截屏取图」，\n在屏幕上框选要点击的目标。",
        "status_ready": "就绪。添加步骤后按 F9 或点击【开始播放】。",
        "need_template_msg": "请先「截屏取图」截取模板。",
        "choose_point_title": "选择点击位置",
        "click_on_zoom": "在放大图上单击要点击的位置：",
        "current_point": "当前点击点: ({}, {})", "selected_point": "已选点击点: ({}, {})",
        "ok": "确定",
        "track_info": "「轨迹回放」通过顶部「● 录制」按钮生成，请操作鼠标后按 Esc 结束录制。",
        "img_need_grab": "图像点击需要先点「截屏取图」截取模板。",
        "empty_text": "文本内容为空。", "empty_key": "按键内容为空（如 enter / ctrl+s）。",
        "select_card": "请先点击左侧步骤卡片选中一个步骤。",
        "track_updated": "轨迹步骤已更新（轨迹内容需重新录制生成）。",
        "confirm_clear": "确定清空全部步骤？",
        "pick_title": "选取坐标",
        "pick_prompt": "移动鼠标到目标位置，单击左键确认；按 Esc 取消。\n当前坐标：({}, {})",
        "coord_selected": "已选取坐标：({}, {})",
        "grab_hint": "按住左键拖动框选要点击的目标，松开即完成截取；按 Esc 取消",
        "too_small": "截取区域太小，已取消。",
        "grab_failed": "截屏失败：{}",
        "template_saved": "已截取模板：({},{}) {}×{} 像素（点击点默认模板中心，可点「选点击位置」修改）",
        "empty_flow": "流程为空，请先添加步骤。",
        "select_step": "请先在列表中选中一个步骤。",
        "playing_stop_first": "流程正在播放，请先停止播放再录制。",
        "recording_status": "录制中：操作鼠标，所有移动与点击将被记录；按 Esc 或点此按钮结束。",
        "rec_progress": "录制中… 已记录 {} 个移动点 / {} 次点击",
        "rec_empty": "未录到任何鼠标操作，已取消。",
        "rec_invalid": "未录到有效内容，已取消。",
        "name_segs_title": "命名轨迹段",
        "name_segs_prompt": "录制完成：按点击切分为 {} 段，为每段起个名字：",
        "move_only": "仅移动（无点击）",
        "seg_label": "段{}", "track_default": "轨迹{}",
        "add_all": "全部添加到流程", "cancel_discard": "取消（丢弃录制）",
        "rec_done_status": "录制完成：已按点击切分为 {} 个轨迹步骤，可逐个点击编辑。",
        "tpl_read_failed": "无法读取模板图片：{}",
        "tpl_solid": "模板近乎纯色、无可辨特征，无法可靠定位，请重新截屏取图",
        "track_empty": "轨迹数据为空，请重新录制",
        "tpl_missing": "模板图片不存在：{}",
        "img_match_ok": "图像匹配成功：相似度 {}，已点击 ({}, {})。",
        "img_nomatch_hard": "模板无法匹配（图片异常或纯色无特征），请重新截屏取图",
        "img_nomatch": "未找到相似度≥{}的目标（最高 {}，可查看 debug_last_match.png）",
        "countdown": "{} 秒后开始执行（鼠标移到屏幕左上角可紧急中止）…",
        "step_label": "步骤{}({})", "round_msg": "第 {}/{} 轮 · {}：{}",
        "failsafe": "触发紧急中止（鼠标移到屏幕左上角）。",
        "step_error": "{} 出错：{}", "skipped_cont": " —— 已跳过，继续执行后面步骤。",
        "not_skipped": "（未勾选「出错跳过继续」，流程停止）",
        "play_done": "播放完成（共 {} 轮）。",
        "exec_error": "执行出错：{}",
        "db_init_failed": "流程数据库初始化失败：{}\n路径：{}",
        "need_name": "请先填写流程名称。",
        "overwrite": "流程「{}」已存在，覆盖？",
        "flow_saved": "流程「{}」已保存（{} 个步骤）。",
        "choose_load": "请先在「已有流程」下拉框选择要加载的流程。",
        "not_found": "数据库中没有名为「{}」的流程。",
        "flow_loaded": "已加载流程「{}」：{} 个步骤。",
        "choose_delete": "请先在「已有流程」下拉框选择要删除的流程。",
        "confirm_delete": "确定删除流程「{}」？此操作不可恢复。",
        "flow_deleted": "流程「{}」已删除。",
        "move_to": "移动到 ({}, {})",
        "img_summary": "图像[{}] 相似度≥{}{} {} 重试{}次",
        "center": "中心", "secs_sum": "{} 秒",
        "track_summary": "轨迹 {} 点 / {} 击 / {} 秒",
        "lang_restart": "语言已切换，程序将重启以生效。",
        "track_editor": "轨迹剪辑 — 点击/拖动时间轴放置光标",
        "tl_cut_before": "删除光标之前", "tl_cut_after": "删除光标之后",
        "tl_split": "在光标处分割", "tl_restore": "还原全程",
        "tl_speed": "回放速度:",
        "tl_info": "光标 {}s / 总长 {}s · {} 点 · {} 击",
        "tl_too_short": "裁剪后轨迹太短，已取消。",
        "tl_no_orig": "没有可还原的原始轨迹（尚未剪辑过）。",
        "rec_playing_conflict": "正在录制中，请先停止录制（Esc）再播放。",
        "already_running": "moveYourMouse 已在运行——本程序仅允许单实例。",
        "stop_pending": "上一轮播放正在停止，请稍候片刻再试。",
        "key_unknown": "未知按键：{} ——请检查拼写（如 enter、ctrl+s）。",
        "db_unavailable": "流程数据库不可用（初始化失败），保存/加载/删除已禁用。\n路径：{}\n原因：{}",
        "flow_save_failed": "保存流程失败：{}",
        "flow_load_failed": "加载流程失败：{}",
        "flow_delete_failed": "删除流程失败：{}",
        "tpl_small": "模板图片过小（{}x{}）——请框选更大的区域（每边至少 8 像素）。",
    },
    "fr": {
        "app_title": "moveYourMouse Assistant de flux souris",
        "type_click": "Clic souris", "type_move": "Déplacer souris", "type_image": "Clic image",
        "type_text": "Saisir texte", "type_key": "Touches", "type_wait": "Attente", "type_track": "Rejouer trajectoire",
        "btn_left": "Clic gauche", "btn_double": "Double-clic", "btn_right": "Clic droit",
        "start_play": "▶ Démarrer", "stop": "■ Arrêter", "hint_hotkeys": "(F9=Démarrer  F10=Arrêter  Échap=Arrêter l'enregistrement)  ",
        "rec": "● Enregistrer", "stop_rec": "■ Arrêter l'enregistrement (Échap)",
        "skip_on_error": "Ignorer les erreurs", "loops": "Répétitions: ",
        "clear_all": "Tout effacer", "flow_name": "  Nom du flux:", "default_flow": "Mon flux",
        "save_db": "Enregistrer", "existing_flows": " Flux enregistrés:", "load": "Charger", "delete": "Supprimer",
        "stored_note": "  (flows.db)",
        "steps_frame": "Étapes (cliquer pour modifier · glisser pour réordonner)", "edit_frame": "Éditeur d'étape",
        "step_type": "Type d'étape:", "step_name": "Nom de l'étape:", "xy": "Coordonnées X / Y :",
        "pick_coord": "Choisir coord.", "mouse_button": "Action souris:", "content": "Contenu:",
        "text_content": "Texte :", "key_hint": "Touches (ex. enter / ctrl+s) :",
        "wait_secs": "Attente (s) :", "retry_wait_lbl": "Intervalle essai (s) :",
        "template": "Image modèle :", "grab": "Capture", "choose_point": "Point de clic",
        "threshold": "Seuil :", "retries": "Essais :", "delay": "Délai après (s) :",
        "no_template": "(pas encore de modèle)", "no_template_hint": "(pas de modèle — utilisez Capture)",
        "click_point": "Point de clic", "click_point_center": "Point de clic : centre du modèle",
        "add_step": "Ajouter comme nouvelle étape", "update_step": "Mettre à jour la sélection", "delete_step": "Supprimer la sélection",
        "move_up": "Monter", "move_down": "Descendre", "try_run": "Tester l'étape sélectionnée",
        "tip_text": "Astuce : le texte est saisi via le presse-papiers\n(colle, toutes langues). Pour un Clic image :\nchoisissez le type, puis Capture,\net encadrez la cible à l'écran.",
        "status_ready": "Prêt. Ajoutez des étapes puis appuyez sur F9 ou cliquez sur ▶ Démarrer.",
        "need_template_msg": "Capturez d'abord une image modèle (bouton Capture).",
        "choose_point_title": "Choisir la position du clic",
        "click_on_zoom": "Cliquez la position souhaitée sur l'image agrandie :",
        "current_point": "Point de clic actuel : ({}, {})", "selected_point": "Choisi : ({}, {})",
        "ok": "OK",
        "track_info": "Les étapes de trajectoire se créent avec ● Enregistrer : manipulez la souris puis appuyez sur Échap pour terminer.",
        "img_need_grab": "Le clic image nécessite un modèle — cliquez d'abord sur Capture.",
        "empty_text": "Le texte est vide.", "empty_key": "Les touches sont vides (ex. enter / ctrl+s).",
        "select_card": "Cliquez d'abord une carte d'étape à gauche pour la sélectionner.",
        "track_updated": "Étape de trajectoire mise à jour (la trajectoire doit être réenregistrée).",
        "confirm_clear": "Effacer toutes les étapes ?",
        "pick_title": "Choisir des coordonnées",
        "pick_prompt": "Déplacez la souris vers la cible, clic gauche pour confirmer ; Échap pour annuler.\nPosition actuelle : ({}, {})",
        "coord_selected": "Coordonnées définies : ({}, {})",
        "grab_hint": "Maintenez le bouton gauche et glissez pour encadrer la cible, relâchez pour capturer ; Échap pour annuler",
        "too_small": "Sélection trop petite — annulé.",
        "grab_failed": "Échec de la capture : {}",
        "template_saved": "Modèle capturé : ({},{}) {}×{} px (point de clic par défaut : centre — modifiable via Point de clic)",
        "empty_flow": "Le flux est vide — ajoutez d'abord des étapes.",
        "select_step": "Sélectionnez d'abord une étape dans la liste.",
        "playing_stop_first": "Un flux est en cours — arrêtez-le avant d'enregistrer.",
        "recording_status": "Enregistrement : tous les mouvements et clics sont capturés ; Échap ou ce bouton pour terminer.",
        "rec_progress": "Enregistrement… {} points / {} clics capturés",
        "rec_empty": "Rien d'enregistré — annulé.",
        "rec_invalid": "Aucun contenu valide — annulé.",
        "name_segs_title": "Nommer les segments",
        "name_segs_prompt": "Enregistrement terminé : découpé en {} segments par clics — nommez chacun :",
        "move_only": "Déplacement seul (sans clic)",
        "seg_label": "Segment {}", "track_default": "Trajectoire {}",
        "add_all": "Tout ajouter au flux", "cancel_discard": "Annuler (abandonner)",
        "rec_done_status": "Terminé : découpé en {} étapes de trajectoire — cliquez chaque carte pour l'éditer.",
        "tpl_read_failed": "Impossible de lire l'image modèle : {}",
        "tpl_solid": "Le modèle est presque uni, sans caractéristiques exploitables ; recapturez-le",
        "track_empty": "Données de trajectoire vides — réenregistrez",
        "tpl_missing": "Image modèle introuvable : {}",
        "img_match_ok": "Image trouvée : {} — clic sur ({}, {}).",
        "img_nomatch_hard": "Le modèle ne peut correspondre (image corrompue ou unie) — recapturez-le",
        "img_nomatch": "Aucune cible ≥{} (meilleur {}, voir debug_last_match.png)",
        "countdown": "Départ dans {} s (souris en haut à gauche pour arrêt d'urgence)…",
        "step_label": "Étape {}({})", "round_msg": "Tour {}/{} · {} : {}",
        "failsafe": "Arrêt d'urgence déclenché (souris en haut à gauche).",
        "step_error": "{} a échoué : {}", "skipped_cont": " — ignoré, poursuite des étapes suivantes.",
        "not_skipped": " (Ignorer les erreurs non coché — flux arrêté)",
        "play_done": "Lecture terminée ({} tour(s)).",
        "exec_error": "Erreur d'exécution : {}",
        "db_init_failed": "Échec d'initialisation de la base de flux : {}\nChemin : {}",
        "need_name": "Saisissez d'abord un nom de flux.",
        "overwrite": "Le flux « {} » existe déjà. Le remplacer ?",
        "flow_saved": "Flux « {} » enregistré ({} étapes).",
        "choose_load": "Choisissez d'abord un flux dans la liste des flux enregistrés.",
        "not_found": "Aucun flux nommé « {} » dans la base.",
        "flow_loaded": "Flux « {} » chargé : {} étapes.",
        "choose_delete": "Choisissez d'abord un flux dans la liste des flux enregistrés.",
        "confirm_delete": "Supprimer le flux « {} » ? Opération irréversible.",
        "flow_deleted": "Flux « {} » supprimé.",
        "move_to": "Déplacer vers ({}, {})",
        "img_summary": "Image[{}] ≥{}{} {} essai {}",
        "center": "centre", "secs_sum": "{} s",
        "track_summary": "Trajectoire {} pts / {} clics / {} s",
        "lang_restart": "Langue modifiée. L'application va redémarrer pour l'appliquer.",
        "track_editor": "Montage de trajectoire — cliquez / glissez sur la chronologie pour placer le curseur",
        "tl_cut_before": "Couper avant le curseur", "tl_cut_after": "Couper après le curseur",
        "tl_split": "Scinder au curseur", "tl_restore": "Restaurer la prise entière",
        "tl_speed": "Vitesse de lecture :",
        "tl_info": "Curseur {}s / durée {}s · {} pts · {} clics",
        "tl_too_short": "La trajectoire résultante serait trop courte — annulé.",
        "tl_no_orig": "Aucune prise d'origine conservée — rien à restaurer.",
        "rec_playing_conflict": "Enregistrement en cours — arrêtez-le d'abord (Échap) avant la lecture.",
        "already_running": "moveYourMouse est déjà ouvert — une seule instance est autorisée.",
        "stop_pending": "L'exécution précédente s'arrête — réessayez dans un instant.",
        "key_unknown": "Touche(s) inconnue(s) : {} — vérifiez l'orthographe (ex. enter, ctrl+s).",
        "db_unavailable": "Base de flux indisponible (échec d'initialisation) ; Enregistrer/Charger/Supprimer désactivés.\nChemin : {}\nMotif : {}",
        "flow_save_failed": "Échec de l'enregistrement du flux : {}",
        "flow_load_failed": "Échec du chargement du flux : {}",
        "flow_delete_failed": "Échec de la suppression du flux : {}",
        "tpl_small": "Image modèle trop petite ({}x{}) — capturez une zone plus grande (8 px minimum par côté).",
    },
}


def S(key):
    return STRINGS[LANG][key]


APP_TITLE = S("app_title")
TYPE_LABELS = {"click": S("type_click"), "move": S("type_move"), "image": S("type_image"),
               "text": S("type_text"), "key": S("type_key"), "wait": S("type_wait"), "track": S("type_track")}
# 表单里可选的类型（track 只能通过录制生成）；var_type 存显示名、经 LABEL2TYPE 还原为 key，跨语言稳定
FORM_TYPES = ("click", "move", "image", "text", "key", "wait")
LABEL2TYPE = {v: k for k, v in TYPE_LABELS.items()}
BUTTON_LABELS = {"left": S("btn_left"), "double": S("btn_double"), "right": S("btn_right")}
# D-01: 下拉框存的是本地化显示名，此反向映射把显示名换回内部键（left/double/right），
# 未知值统一回退 "left"——修复 UI 永远造不出右键/双击步骤的断链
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
        # D-03: 每轮播放持有独立停止事件与线程引用，不再共用裸布尔——
        # F10→F9 快速切换不会双 worker 并踩鼠标，旧轮 finally 也掐不死新轮
        self._run_stop = None
        self._run_thread = None
        self.status_q = queue.Queue()
        self._ui_q = queue.Queue()   # D-04: 监听线程 → 主线程任务队列
        self._rec_win_rect = None    # D-04: 主窗口矩形快照（主线程刷新，监听回调只读）
        self._pick_top = None
        self._m_listener = None
        self._k_listener = None
        self._build_ui()
        self._init_db()
        self.after(100, self._poll_status)
        # D-17: 保留热键监听引用，退出时 stop，卸掉残留的全局 F9/F10 钩子
        self._hk_listener = pkbd.Listener(on_press=self._on_hotkey)
        self._hk_listener.daemon = True
        self._hk_listener.start()
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    # ---------------- UI ----------------
    def _build_ui(self):
        bar = ttk.Frame(self, padding=(8, 6))
        bar.pack(fill="x")
        self.btn_start = ttk.Button(bar, text=S("start_play"), command=self._start_run)
        self.btn_start.pack(side="right")
        self.btn_stop = ttk.Button(bar, text=S("stop"), command=self._stop_run, state="disabled")
        self.btn_stop.pack(side="right", padx=4)
        ttk.Label(bar, text=S("hint_hotkeys")).pack(side="right")
        self.btn_rec = ttk.Button(bar, text=S("rec"), command=self._toggle_record)
        self.btn_rec.pack(side="right", padx=6)
        self.var_skip = tk.BooleanVar(value=True)
        ttk.Checkbutton(bar, text=S("skip_on_error"), variable=self.var_skip).pack(side="right", padx=6)
        ttk.Label(bar, text=S("loops")).pack(side="right")
        self.var_loops = tk.StringVar(value="1")
        ttk.Spinbox(bar, from_=1, to=9999, width=5, textvariable=self.var_loops).pack(side="right")
        self.var_lang = tk.StringVar(value=LANG_DISPLAY[LANG])
        cbb_lang = ttk.Combobox(bar, textvariable=self.var_lang, state="readonly",
                                values=[LANG_DISPLAY[k] for k in LANG_CHOICES], width=9)
        cbb_lang.pack(side="left")
        cbb_lang.bind("<<ComboboxSelected>>", self._change_lang)

        bar2 = ttk.Frame(self, padding=(8, 0, 8, 6))
        bar2.pack(fill="x")
        ttk.Button(bar2, text=S("clear_all"), command=self._clear_all).pack(side="left")
        ttk.Label(bar2, text=S("flow_name")).pack(side="left")
        self.var_flowname = tk.StringVar(value=S("default_flow"))
        ttk.Entry(bar2, textvariable=self.var_flowname, width=14).pack(side="left")
        self.btn_save_flow = ttk.Button(bar2, text=S("save_db"), command=self._save_workflow)
        self.btn_save_flow.pack(side="left", padx=4)
        ttk.Label(bar2, text=S("existing_flows")).pack(side="left")
        self.cbb_flows = ttk.Combobox(bar2, state="readonly", width=14, values=[])
        self.cbb_flows.pack(side="left")
        self.btn_load_flow = ttk.Button(bar2, text=S("load"), command=self._load_workflow)
        self.btn_load_flow.pack(side="left", padx=4)
        self.btn_del_flow = ttk.Button(bar2, text=S("delete"), command=self._delete_workflow)
        self.btn_del_flow.pack(side="left")
        ttk.Label(bar2, text=S("stored_note")).pack(side="left")

        main = ttk.Frame(self, padding=(8, 0, 8, 4))
        main.pack(fill="both", expand=True)

        # 左侧：流程卡片（点击编辑 · 拖动换位）
        left = ttk.LabelFrame(main, text=S("steps_frame"), padding=4)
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
        form = ttk.LabelFrame(main, text=S("edit_frame"), padding=8)
        form.pack(side="right", fill="y", padx=(8, 0))

        ttk.Label(form, text=S("step_type")).grid(row=0, column=0, sticky="e", pady=3)
        self.var_type = tk.StringVar(value=TYPE_LABELS["click"])
        cb = ttk.Combobox(form, textvariable=self.var_type, state="readonly",
                          values=[TYPE_LABELS[k] for k in FORM_TYPES], width=16)
        cb.grid(row=0, column=1, sticky="w", pady=3)
        cb.bind("<<ComboboxSelected>>", lambda e: self._refresh_form_fields())

        ttk.Label(form, text=S("step_name")).grid(row=1, column=0, sticky="e", pady=3)
        self.var_stepname = tk.StringVar()
        self.ent_stepname = ttk.Entry(form, textvariable=self.var_stepname, width=18)
        self.ent_stepname.grid(row=1, column=1, sticky="w", pady=3)

        self.lbl_xy = ttk.Label(form, text=S("xy"))
        self.lbl_xy.grid(row=2, column=0, sticky="e", pady=3)
        xybox = ttk.Frame(form)
        xybox.grid(row=2, column=1, sticky="w", pady=3)
        self.var_x = tk.StringVar(value="0")
        self.var_y = tk.StringVar(value="0")
        ttk.Spinbox(xybox, from_=-99999, to=99999, width=6, textvariable=self.var_x).pack(side="left")
        ttk.Spinbox(xybox, from_=-99999, to=99999, width=6, textvariable=self.var_y).pack(side="left", padx=4)
        self.btn_pick = ttk.Button(xybox, text=S("pick_coord"), command=self._pick_coord)
        self.btn_pick.pack(side="left")

        self.lbl_btn = ttk.Label(form, text=S("mouse_button"))
        self.lbl_btn.grid(row=3, column=0, sticky="e", pady=3)
        self.var_btn = tk.StringVar(value=BUTTON_LABELS["left"])  # D-01: 与下拉 values 同为显示名
        self.cbb_btn = ttk.Combobox(form, textvariable=self.var_btn, state="readonly",
                                    values=[BUTTON_LABELS[k] for k in ("left", "double", "right")], width=16)
        self.cbb_btn.grid(row=3, column=1, sticky="w", pady=3)

        self.lbl_text = ttk.Label(form, text=S("content"))
        self.lbl_text.grid(row=4, column=0, sticky="e", pady=3)
        self.var_text = tk.StringVar()
        self.ent_text = ttk.Entry(form, textvariable=self.var_text, width=24)
        self.ent_text.grid(row=4, column=1, sticky="w", pady=3)

        self.lbl_secs = ttk.Label(form, text=S("wait_secs"))
        self.lbl_secs.grid(row=5, column=0, sticky="e", pady=3)
        self.var_secs = tk.StringVar(value="1.0")
        self.ent_secs = ttk.Entry(form, textvariable=self.var_secs, width=10)
        self.ent_secs.grid(row=5, column=1, sticky="w", pady=3)

        self.lbl_img = ttk.Label(form, text=S("template"))
        self.lbl_img.grid(row=7, column=0, sticky="e", pady=3)
        self.imgbox = ttk.Frame(form)
        self.imgbox.grid(row=7, column=1, sticky="w", pady=3)
        self.var_img = tk.StringVar()
        self.var_cx = tk.StringVar(value="")
        self.var_cy = tk.StringVar(value="")
        ttk.Entry(self.imgbox, textvariable=self.var_img, width=14, state="readonly").pack(side="left")
        ttk.Button(self.imgbox, text=S("grab"), command=self._grab_region).pack(side="left", padx=2)
        ttk.Button(self.imgbox, text=S("choose_point"), command=self._choose_click_point).pack(side="left", padx=2)

        self.lbl_thresh = ttk.Label(form, text=S("threshold"))
        self.lbl_thresh.grid(row=8, column=0, sticky="e", pady=3)
        self.var_thresh = tk.StringVar(value="0.9")
        self.ent_thresh = ttk.Entry(form, textvariable=self.var_thresh, width=8)
        self.ent_thresh.grid(row=8, column=1, sticky="w", pady=3)

        self.lbl_retry = ttk.Label(form, text=S("retries"))
        self.lbl_retry.grid(row=9, column=0, sticky="e", pady=3)
        self.var_retry = tk.StringVar(value="3")
        self.ent_retry = ttk.Entry(form, textvariable=self.var_retry, width=8)
        self.ent_retry.grid(row=9, column=1, sticky="w", pady=3)

        self.var_delay = tk.StringVar(value="0.5")
        ttk.Label(form, text=S("delay")).grid(row=6, column=0, sticky="e", pady=3)
        ttk.Entry(form, textvariable=self.var_delay, width=10).grid(row=6, column=1, sticky="w", pady=3)

        pf = ttk.Frame(form)
        pf.grid(row=10, column=0, columnspan=2, pady=(6, 0))
        self.lbl_preview = tk.Label(pf, text=S("no_template"), fg="#999999", bg="#ffffff")
        self.lbl_preview.pack()
        self.lbl_preview_2 = tk.Label(pf, text="", fg="#666666")
        self.lbl_preview_2.pack()

        btns = ttk.Frame(form)
        btns.grid(row=11, column=0, columnspan=2, pady=(10, 2))
        ttk.Button(btns, text=S("add_step"), command=self._add_step).grid(row=0, column=0, sticky="we", pady=2)
        ttk.Button(btns, text=S("update_step"), command=self._update_step).grid(row=1, column=0, sticky="we", pady=2)
        ttk.Button(btns, text=S("delete_step"), command=self._delete_step).grid(row=2, column=0, sticky="we", pady=2)
        ttk.Button(btns, text=S("move_up"), width=9, command=lambda: self._move_step(-1)).grid(row=3, column=0, sticky="we", pady=2)
        ttk.Button(btns, text=S("move_down"), width=9, command=lambda: self._move_step(1)).grid(row=3, column=1, sticky="we", pady=2, padx=(4, 0))
        ttk.Button(btns, text=S("try_run"), command=self._try_run_selected).grid(row=4, column=0, sticky="we", pady=2)

        self.lbl_tip = ttk.Label(form, text=S("tip_text"), foreground="#666")
        self.lbl_tip.grid(row=12, column=0, columnspan=2, sticky="sw", pady=(14, 0))

        # —— 轨迹剪辑器（仅轨迹步骤显示）——
        self.track_canvas = tk.Canvas(form, width=300, height=86, bg="#ffffff",
                                      highlightthickness=1, highlightbackground="#bbbbbb")
        self.track_canvas.grid(row=13, column=0, columnspan=2, sticky="we", pady=(8, 0))
        self.track_canvas.bind("<Button-1>", self._tl_seek)
        self.track_canvas.bind("<B1-Motion>", self._tl_seek)
        self.track_info_var = tk.StringVar(value="")
        self.lbl_tinfo = ttk.Label(form, textvariable=self.track_info_var, foreground="#666")
        self.lbl_tinfo.grid(row=14, column=0, columnspan=2, sticky="w")
        self.tbf = ttk.Frame(form)
        self.tbf.grid(row=15, column=0, columnspan=2, pady=(4, 0))
        ttk.Button(self.tbf, text=S("tl_cut_before"), width=14, command=self._tl_cut_before).grid(row=0, column=0, pady=2)
        ttk.Button(self.tbf, text=S("tl_cut_after"), width=14, command=self._tl_cut_after).grid(row=0, column=1, padx=4, pady=2)
        ttk.Button(self.tbf, text=S("tl_split"), width=14, command=self._tl_split).grid(row=1, column=0, pady=2)
        ttk.Button(self.tbf, text=S("tl_restore"), width=14, command=self._tl_restore).grid(row=1, column=1, padx=4, pady=2)
        self.lbl_tspeed = ttk.Label(form, text=S("tl_speed"))
        self.lbl_tspeed.grid(row=16, column=0, sticky="e", pady=3)
        self.var_tspeed = tk.StringVar(value="1x")
        self.cbb_tspeed = ttk.Combobox(form, textvariable=self.var_tspeed, state="readonly",
                                       values=("0.5x", "1x", "1.5x", "2x"), width=6)
        self.cbb_tspeed.grid(row=16, column=1, sticky="w", pady=3)
        self._tl_cursor_ms = None  # 光标在时间轴上的位置（毫秒）

        self.status_var = tk.StringVar(value=S("status_ready"))
        ttk.Label(self, textvariable=self.status_var, relief="sunken", anchor="w", padding=(6, 2)).pack(fill="x", side="bottom")
        self._refresh_form_fields()

    def _refresh_form_fields(self):
        t = LABEL2TYPE.get(self.var_type.get(), self.var_type.get())
        is_track = (t == "track")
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
        for w in (self.track_canvas, self.lbl_tinfo, self.tbf, self.lbl_tspeed, self.cbb_tspeed):
            if is_track:
                w.grid()
            else:
                w.grid_remove()
        if is_track:
            self.lbl_tip.grid_remove()
        else:
            self.lbl_tip.grid()
        self.lbl_text.config(text=S("text_content") if t == "text" else S("key_hint"))
        self.lbl_secs.config(text=S("wait_secs") if t == "wait" else S("retry_wait_lbl"))
        if show["img"]:
            self.lbl_preview.pack()
            self.lbl_preview_2.pack()
            self._update_preview()
        else:
            self.lbl_preview.pack_forget()
            self.lbl_preview_2.pack_forget()
        if is_track:
            self._tl_redraw()
        else:
            self._tl_cursor_ms = None

    # ---------------- 卡片列表 ----------------
    @staticmethod
    def _round_rect(c, x0, y0, x1, y1, r, **kw):
        pts = [x0 + r, y0, x1 - r, y0, x1, y0, x1, y0 + r, x1, y1 - r, x1, y1,
               x1 - r, y1, x0 + r, y1, x0, y1, x0, y1 - r, x0, y0 + r, x0, y0]
        return c.create_polygon(pts, smooth=True, **kw)

    def _get_thumb(self, path):
        """D-21: 缓存键含文件 mtime——同名文件被替换后自动失效；上限 200 防无界增长。"""
        try:
            path = _resolve_template(path)  # D-09: 旧流程绝对路径在他机也能命中模板目录
            if not path or not os.path.isfile(path):
                return None
            key = (path, os.path.getmtime(path))
            cached = self._thumb_cache.get(key)
            if cached is not None:
                return cached
            img = Image.open(path)
            img.thumbnail((72, 46))
            ph = ImageTk.PhotoImage(img)
            if len(self._thumb_cache) >= 200:
                self._thumb_cache.clear()
            self._thumb_cache[key] = ph
            return ph
        except Exception:
            return None

    def _update_preview(self):
        path = self.var_img.get().strip()
        try:
            img = Image.open(path).convert("RGB")
        except Exception:
            self.lbl_preview.config(image="", text=S("no_template_hint"), fg="#999999", bg="#ffffff")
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
        if self.var_cx.get().strip() or self.var_cy.get().strip():
            where = f"{S('click_point')} ({pt[0]}, {pt[1]})"
        else:
            where = S("click_point_center")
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
            messagebox.showinfo(APP_TITLE, S("need_template_msg"))
            return
        w, h = img.size
        scale = max(1, min(6, 260 // max(1, max(w, h)) or 2))  # D-16: 大图不再强制 2 倍虚放大，比例与点击命中一致
        disp = img.resize((w * scale, h * scale), Image.NEAREST)
        pt = self._get_click_point(img.size)

        top = tk.Toplevel(self)
        top.title(S("choose_point_title"))
        top.transient(self)
        top.grab_set()
        top.attributes("-topmost", True)
        ttk.Label(top, text=S("click_on_zoom"), padding=(8, 4)).pack(anchor="w")
        cvar = tk.StringVar(value=S("current_point").format(pt[0], pt[1]))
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
            cvar.set(S("selected_point").format(cx, cy))

        c.bind("<Button-1>", on_click)

        def apply():
            self._update_preview()
            top.destroy()

        ttk.Button(top, text=S("ok"), command=apply).pack(pady=(0, 8))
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

    @staticmethod
    def _wheel_step(delta):
        """D-25: 滚轮格数归一。Windows 鼠标 delta=±120/格；Linux/mac 触控板常见 ±1。
        旧公式假定 120 的倍数，触控板上恒为 0、滚不动。"""
        if not delta:
            return 0
        a = abs(int(delta))
        if a >= 120:
            return max(1, a // 120 * 8)
        if a >= 60:
            return 4
        return 1

    def _card_wheel(self, e):
        self.flow.yview_scroll(-1 * self._wheel_step(e.delta), "units")

    def _selected_index(self):
        if self._sel_idx is not None and 0 <= self._sel_idx < len(self.steps):
            return self._sel_idx
        return None

    # ---------------- 工具 ----------------
    _log_broken = False  # D-19: 日志首次失败后不再重试，避免每条日志抛异常拖死性能

    @staticmethod
    def _log(msg):
        if App._log_broken:
            return
        try:
            # D-19: run.log 原先无限追加；超 2MB 轮转一代（.1），防日志膨胀占盘
            try:
                if os.path.getsize(LOG_PATH) > 2 * 1024 * 1024:
                    os.replace(LOG_PATH, LOG_PATH + ".1")
            except OSError:
                pass  # 首次写入（文件不存在）或轮转失败：继续正常追加
            with open(LOG_PATH, "a", encoding="utf-8") as f:
                f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')}  {msg}\n")
        except Exception:
            App._log_broken = True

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
        t = LABEL2TYPE.get(self.var_type.get(), self.var_type.get())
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
        self.var_type.set(TYPE_LABELS.get(s["type"], TYPE_LABELS["click"]))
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
        try:
            self.var_tspeed.set(f"{float(s.get('speed', 1.0)):g}x")
        except Exception:
            self.var_tspeed.set("1x")

    @staticmethod
    def _summarize(s):
        t = s["type"]
        if t == "click":
            return f"({s.get('x', 0)}, {s.get('y', 0)})  {BUTTON_LABELS.get(s.get('button', 'left'), '')}"
        if t == "move":
            return S("move_to").format(s.get('x', 0), s.get('y', 0))
        if t == "image":
            cx, cy = s.get("cx"), s.get("cy")
            cpt = f" {S('click_point')}({cx},{cy})" if cx is not None else f" {S('click_point')}:{S('center')}"
            return S("img_summary").format(
                os.path.basename(s.get('path', '')),
                f"{s.get('threshold', 0.9):.0%}", cpt,
                BUTTON_LABELS.get(s.get('button', 'left'), ''),
                s.get('retries', 3))
        if t == "text":
            txt = s.get("text", "")
            return txt[:40] + ("…" if len(txt) > 40 else "")
        if t == "key":
            return s.get("key", "")
        if t == "wait":
            return S("secs_sum").format(s.get('seconds', 1))
        if t == "track":
            pts = s.get("points", [])
            dur = (pts[-1][0] / 1000.0) if pts else 0
            base = S("track_summary").format(len(pts), len(s.get('clicks', [])), f"{dur:.1f}")
            spd = s.get("speed", 1.0)
            return base + (f" @{spd:g}x" if spd != 1.0 else "")
        return ""

    # ---------------- 步骤操作 ----------------
    def _collect_validated(self):
        """收集表单并做前置校验，非法返回 None 并弹窗提示。"""
        s = self._collect_form()
        if s["type"] == "track":
            messagebox.showinfo(APP_TITLE, S("track_info"))
            return None
        if s["type"] == "image" and not s.get("path"):
            messagebox.showwarning(APP_TITLE, S("img_need_grab"))
            return None
        if s["type"] == "text" and not s.get("text"):
            messagebox.showwarning(APP_TITLE, S("empty_text"))
            return None
        if s["type"] == "key" and not s.get("key"):
            messagebox.showwarning(APP_TITLE, S("empty_key"))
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
            messagebox.showinfo(APP_TITLE, S("select_card"))
            return
        if self.steps[idx]["type"] == "track":
            # 轨迹步骤可改名称、延迟与回放速度，轨迹本身通过时间轴剪辑
            self.steps[idx]["name"] = self.var_stepname.get().strip()
            self.steps[idx]["delay"] = max(0.0, self._to_float(self.var_delay.get(), 0.0))
            try:
                self.steps[idx]["speed"] = float(self.var_tspeed.get().rstrip("x"))
            except Exception:
                self.steps[idx]["speed"] = 1.0
            self._refresh_tree()
            self.status_var.set(S("track_updated"))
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
        removed = self.steps.pop(idx)
        # D-21: 删掉的图像步骤缩略图主动出缓存，不再随编辑堆积
        tp = removed.get("path")
        if tp:
            for k in [k for k in self._thumb_cache if k[0] == tp]:
                self._thumb_cache.pop(k, None)
        if self.steps:
            self._sel_idx = min(idx, len(self.steps) - 1)
            # D-08: 删除后无条件把表单刷成新选中步骤——原先删末卡不刷表单，
            # 「选中」与「表单」脱同步，再点更新会把旧数据覆写到无辜步骤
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
        if self.steps and not messagebox.askyesno(APP_TITLE, S("confirm_clear")):
            return
        self.steps = []
        self._sel_idx = None
        self._refresh_tree()

    # ---------------- 坐标选取 ----------------
    def _pick_coord(self):
        if self._pick_top is not None and self._pick_top.winfo_exists():
            return
        top = tk.Toplevel(self)
        top.title(S("pick_title"))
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
            var.set(S("pick_prompt").format(x, y))
            top.after(80, poll)

        poll()

    def _on_pick_click(self, x, y, button, pressed):
        if not pressed:
            return
        if button == pmouse.Button.left:
            px, py = pyautogui.position()
            self._ui_q.put(lambda: self._pick_done(px, py))
        elif button == pmouse.Button.right:
            self._ui_q.put(self._pick_cancel)

    def _on_pick_key(self, key):
        if key == pkbd.Key.esc:
            self._ui_q.put(self._pick_cancel)

    def _pick_done(self, x, y):
        self.var_x.set(str(x))
        self.var_y.set(str(y))
        self._pick_close()
        self.status_var.set(S("coord_selected").format(x, y))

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
                       text=S("grab_hint"),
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
            self.status_var.set(S("too_small"))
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
            messagebox.showerror(APP_TITLE, S("grab_failed").format(e))
            return
        self._restore_main()
        self.var_img.set(dst)
        self.var_cx.set("")
        self.var_cy.set("")
        self.status_var.set(S("template_saved").format(x, y, w, h))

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

    # ---------------- 语言切换 ----------------
    def _change_lang(self, _e=None):
        new = LANG_D2K.get(self.var_lang.get())
        if not new or new == LANG:
            return
        # D-05: 原先在用户确认前就落盘——点「否」后下次重启语言照样变。
        # 现在确认之后才写盘，重启失败还会回滚。
        if not messagebox.askyesno(APP_TITLE, S("lang_restart")):
            self.var_lang.set(LANG_DISPLAY[LANG])
            return
        _save_setting("lang", new)
        exe = sys.executable
        if getattr(sys, "frozen", False):
            args = [exe]
        else:
            args = [exe, os.path.abspath(sys.argv[0])]
        try:
            # 关键：剥掉 PyInstaller 引导进程传下来的环境变量（_MEIPASS2 / _PYI_*）。
            # 否则 onefile 子进程会误继承父进程的临时解压目录，父进程退出时删除该目录，
            # 子进程模块加载到一半即报 ImportError（pynput 等动态导入的库必现）。
            env = dict(os.environ)
            env.pop("_MEIPASS2", None)
            for k in [k for k in env if k.startswith("_PYI_")]:
                env.pop(k, None)
            # D-07: 重启场景先写标记锁，子进程据此等待旧实例退出而不是判「双开」
            try:
                with open(LOCK_PATH, "w", encoding="utf-8") as f:
                    f.write(f"restart {os.getpid()}")
            except Exception:
                pass
            subprocess.Popen(args, close_fds=True, env=env)
        except Exception:
            # 重启失败：回滚已落盘的新语言与下拉框，避免半应用状态
            _save_setting("lang", LANG)
            self.var_lang.set(LANG_DISPLAY[LANG])
            return
        self._on_close()

    # ---------------- 播放 ----------------
    def _on_hotkey(self, key):
        if self._closing:
            return
        try:
            # D-04: 监听线程里不直接碰 after/Tcl（跨线程契约外，偶发崩溃源），
            # 改为投递 _ui_q，由 _poll_status 在主线程统一执行
            if key == pkbd.Key.f9:
                self._ui_q.put(self._start_run)
            elif key == pkbd.Key.f10:
                self._ui_q.put(self._stop_run)
        except Exception:
            pass

    def _own_window_rect(self):
        """D-04: 主线程读取主窗口矩形，缓存给录制点击过滤器使用。"""
        try:
            return (self.winfo_rootx(), self.winfo_rooty(),
                    self.winfo_width(), self.winfo_height())
        except Exception:
            return self._rec_win_rect

    def _start_run(self):
        if self._recording:
            self.status_var.set(S("rec_playing_conflict"))
            return
        if self.running or not self.steps:
            if not self.steps:
                self.status_var.set(S("empty_flow"))
            return
        try:
            loops = max(1, int(float(self.var_loops.get())))
        except Exception:
            loops = 1
        prev = self._run_thread
        if prev is not None and prev.is_alive():
            self.status_var.set(S("stop_pending"))  # D-03: 上一轮未退出，拒绝并起双 worker
            return
        self.running = True
        self._run_stop = threading.Event()
        self.btn_start.config(state="disabled")
        self.btn_stop.config(state="normal")
        self._run_thread = threading.Thread(
            target=self._run_worker,
            args=(list(self.steps), loops, bool(self.var_skip.get()), self._run_stop),
            daemon=True)
        self._run_thread.start()

    def _stop_run(self):
        self.running = False
        # D-03: 停止走事件唤醒；短暂 join 收敛退出窗口，消除 F10→F9 竞态
        if self._run_stop is not None:
            self._run_stop.set()
        t = self._run_thread
        if t is not None and t.is_alive():
            t.join(timeout=1.5)

    def _try_run_selected(self):
        if self._recording:
            self.status_var.set(S("rec_playing_conflict"))
            return
        idx = self._selected_index()
        if idx is None:
            messagebox.showinfo(APP_TITLE, S("select_step"))
            return
        if self.running:
            return
        prev = self._run_thread
        if prev is not None and prev.is_alive():
            self.status_var.set(S("stop_pending"))  # D-03: 同 _start_run，防双 worker
            return
        self.running = True
        self._run_stop = threading.Event()
        self.btn_start.config(state="disabled")
        self.btn_stop.config(state="normal")
        self._run_thread = threading.Thread(
            target=self._run_worker,
            args=([self.steps[idx]], 1, bool(self.var_skip.get()), self._run_stop),
            daemon=True)
        self._run_thread.start()

    def _is_stop(self, stop_ev):
        """D-03: 统一停止谓词——优先本轮事件；无事件（兼容旧调用）退回 running 布尔。"""
        if stop_ev is not None:
            return stop_ev.is_set()
        return not self.running

    def _sleep_stoppable(self, seconds, stop_ev=None):
        ev = stop_ev if stop_ev is not None else self._run_stop
        end = time.time() + seconds
        while time.time() < end:
            if self._is_stop(ev):
                return
            time.sleep(min(0.1, max(0.01, end - time.time())))

    def _exec_step(self, s, stop_ev=None):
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
            self._exec_image_step(s, stop_ev)
        elif t == "text":
            pyperclip.copy(s["text"])
            pyautogui.hotkey("ctrl", "v")
            self._log(f"输入文本 len={len(s.get('text', ''))}")
        elif t == "key":
            parts = [p.strip().lower() for p in s.get("key", "").split("+") if p.strip()]
            # D-11: Windows 后端对未知键静默 return 且日志反记成功——本地先校验，
            # 未知键抛错交由 skip/stop 分支如实处理（行为变更：原静默假成功，现如实报错）
            bad = [p for p in parts if p not in pyautogui.KEYBOARD_KEYS]
            if bad:
                raise RuntimeError(S("key_unknown").format(", ".join(bad)))
            if len(parts) > 1:
                pyautogui.hotkey(*parts)
            elif parts:
                pyautogui.press(parts[0])
            self._log(f"按键 {s.get('key', '')}")
        elif t == "wait":
            self._sleep_stoppable(float(s.get("seconds", 1.0)), stop_ev)
            self._log(f"等待 {s.get('seconds', 1.0)} 秒")
        elif t == "track":
            self._exec_track(s, stop_ev)

    # ---------------- 轨迹回放 ----------------
    def _exec_track(self, s, stop_ev=None):
        pts = s.get("points", [])
        clicks = s.get("clicks", [])
        if len(pts) < 2:
            raise RuntimeError(S("track_empty"))
        try:
            speed = max(0.1, float(s.get("speed", 1.0) or 1.0))
        except Exception:
            speed = 1.0
        events = [(t, "m", (x, y)) for t, x, y in pts[1:]]
        events += [(t, "c", (x, y, b)) for t, x, y, b in clicks]
        events.sort(key=lambda ev: ev[0])
        prev_t = pts[0][0]
        for t, kind, payload in events:
            dt = (t - prev_t) / 1000.0 / speed
            prev_t = t
            if dt > 0:
                self._sleep_stoppable(dt, stop_ev)
                if self._is_stop(stop_ev):
                    return
            if kind == "m":
                x, y = payload
                if (x, y) == (0, 0):
                    continue  # 避免触发左上角紧急中止
                pyautogui.moveTo(x, y, duration=0, _pause=False)
            else:
                x, y, b = payload
                # D-22: 点击执行前最后一步检查停止位——F10 之后不再漏点
                if self._is_stop(stop_ev):
                    return
                pyautogui.moveTo(x, y, duration=0.05, _pause=False)
                if b == "double":  # D-01 连带：录制到的双击按双击回放（此前落回单击）
                    pyautogui.doubleClick()
                elif b == "right":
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
        """忽略录制期间发生在本程序窗口内的点击。
        D-04: 只读主线程维护的矩形快照，不再在 pynput 监听线程里调 winfo_*。"""
        rect = self._rec_win_rect
        if rect is None:
            return False
        rx, ry, w, h = rect
        return rx - 40 <= x < rx + w + 40 and ry - 40 <= y < ry + h + 40

    def _start_record(self):
        if self._recording:
            return
        if self.running:
            messagebox.showinfo(APP_TITLE, S("playing_stop_first"))
            return
        self._recording = True
        self._rec_points = []
        self._rec_clicks = []
        self._rec_t0 = time.time()
        self._rec_win_rect = self._own_window_rect()  # D-04: 开录时先取一次窗口矩形
        p = pyautogui.position()
        self._rec_points.append([0, p[0], p[1]])
        self.btn_rec.config(text=S("stop_rec"))
        self.status_var.set(S("recording_status"))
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
                self.status_q.put(S("rec_progress").format(len(self._rec_points), len(self._rec_clicks)))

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
            self._ui_q.put(self._stop_record)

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
        self.btn_rec.config(text=S("rec"))
        points, clicks = self._rec_points, self._rec_clicks
        if len(points) < 2 and not clicks:
            self.status_var.set(S("rec_empty"))
            self._log("录制取消（无内容）")
            return
        segments = self._split_track_by_clicks(points, clicks)
        if not segments:
            self.status_var.set(S("rec_invalid"))
            return
        names = self._ask_segment_names(segments)
        if names is None:
            self.status_var.set(S("rec_invalid"))
            self._log("录制丢弃")
            return
        added = 0
        for name, sg in zip(names, segments):
            self.steps.append({"type": "track", "name": name,
                               "points": sg["points"], "clicks": sg["clicks"], "delay": 0.5})
            added += 1
        self._sel_idx = len(self.steps) - added
        self._refresh_tree()
        if self.steps:
            # D-08: 录制结束同样让表单与选中保持一致（此前表单还停在上一步内容）
            self._fill_form(self.steps[self._sel_idx])
        self.status_var.set(S("rec_done_status").format(added))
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
        top.title(S("name_segs_title"))
        top.transient(self)
        top.grab_set()
        top.attributes("-topmost", True)
        ttk.Label(top, text=S("name_segs_prompt").format(len(segments)),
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
            inner.bind("<MouseWheel>", lambda e: inner.yview_scroll(-1 * self._wheel_step(e.delta), "units"))
            parent = holder
        else:
            parent = wrap
        entries = []
        for i, sg in enumerate(segments, 1):
            if sg["clicks"]:
                _t, x, y, b = sg["clicks"][0]
                desc = f"{BUTTON_LABELS.get(b, b)} @ ({x}, {y})"
            else:
                desc = S("move_only")
            ttk.Label(parent, text=f"{S('seg_label').format(i)} · {desc}").grid(row=i - 1, column=0, sticky="w", pady=4, padx=(0, 8))
            var = tk.StringVar(value=S("track_default").format(i))
            ttk.Entry(parent, textvariable=var, width=22).grid(row=i - 1, column=1, sticky="w", pady=4)
            entries.append(var)
        result = []
        done = {"v": False}

        def confirm():
            result.extend(v.get().strip() or S("track_default").format(i + 1) for i, v in enumerate(entries))
            done["v"] = True
            top.destroy()

        bf = ttk.Frame(top, padding=(10, 8))
        bf.pack(fill="x")
        ttk.Button(bf, text=S("add_all"), command=confirm).pack(side="right")
        ttk.Button(bf, text=S("cancel_discard"), command=top.destroy).pack(side="right", padx=6)
        top.update_idletasks()
        top.geometry(f"+{self.winfo_rootx() + 140}+{self.winfo_rooty() + 90}")
        self.wait_window(top)
        return result if done["v"] else None

    # ---------------- 轨迹剪辑（时间轴） ----------------
    def _cur_track(self):
        idx = self._selected_index()
        if idx is not None and 0 <= idx < len(self.steps) and self.steps[idx]["type"] == "track":
            return idx, self.steps[idx]
        return None, None

    @staticmethod
    def _track_duration(s):
        pts = s.get("points", [])
        t_end = pts[-1][0] if pts else 0
        for c in s.get("clicks", []):
            t_end = max(t_end, c[0])
        return max(t_end, 1)

    def _tl_seek(self, e):
        _idx, s = self._cur_track()
        if s is None:
            return
        W = max(self.track_canvas.winfo_width(), 1)
        frac = min(max(e.x / W, 0.0), 1.0)
        self._tl_cursor_ms = int(frac * self._track_duration(s))
        self._tl_redraw()

    def _tl_redraw(self):
        _idx, s = self._cur_track()
        c = self.track_canvas
        c.delete("all")
        if s is None:
            return
        W = max(c.winfo_width(), 300)
        H = max(c.winfo_height(), 86)
        D = self._track_duration(s)
        y1, y0 = 26, H - 22  # 时间轴条底部区域
        c.create_text(8, 4, anchor="nw", text="0s", fill="#888888", font=("Microsoft YaHei UI", 8))
        c.create_text(W - 8, 4, anchor="ne", text=f"{D / 1000.0:.1f}s", fill="#888888", font=("Microsoft YaHei UI", 8))
        c.create_text(W // 2, 4, anchor="n", text=S("track_editor"), fill="#666666", font=("Microsoft YaHei UI", 8))
        # 时间轴底条
        c.create_rectangle(6, y0, W - 6, y0 + 8, fill="#dfe7f2", outline="#9fb7d4")
        # 移动点：灰点纵坐标按屏幕 X 位置展开，能看出轨迹的空间形态
        pts = s.get("points", [])
        if len(pts) >= 2:
            xs = [p[1] for p in pts]
            lo, hi = min(xs), max(xs)
            span = max(1, hi - lo)
            step = max(1, len(pts) // 400)
            for t, x, _y in pts[::step]:
                px = 6 + int((t / D) * (W - 12))
                py = y0 - 6 - int((x - lo) / span * (y0 - y1 - 10))
                c.create_oval(px - 1, py - 1, px + 1, py + 1, fill="#8aa2bd", outline="")
        # 点击：红竖线
        for t, _x, _y, _b in s.get("clicks", []):
            px = 6 + int((t / D) * (W - 12))
            c.create_line(px, y1, px, y0 + 8, fill="#d43a3a", width=2)
        # 光标
        if self._tl_cursor_ms is None:
            self._tl_cursor_ms = D // 2
        cx_ = 6 + int((min(self._tl_cursor_ms, D) / D) * (W - 12))
        c.create_line(cx_, y1 - 4, cx_, y0 + 10, fill="#2266cc", width=2)
        c.create_oval(cx_ - 4, y1 - 8, cx_ + 4, y1, fill="#2266cc", outline="")
        self.lbl_tinfo.config(text=S("tl_info").format(
            f"{self._tl_cursor_ms / 1000.0:.1f}", f"{D / 1000.0:.1f}",
            len(pts), len(s.get("clicks", []))))

    @staticmethod
    def _tl_slice(points, clicks, t0, t1):
        """截取 [t0, t1] 毫秒区间并重定时刻（首点归零）；保留 t0 前最近一个点作锚点，保证位置连续。"""
        pts = []
        pre = [p for p in points if p[0] < t0]
        if pre:
            a = pre[-1]
            pts.append([0, a[1], a[2]])
        pts += [[p[0] - t0, p[1], p[2]] for p in points if t0 <= p[0] <= t1]
        cls = [[c[0] - t0, c[1], c[2], c[3]] for c in clicks if t0 <= c[0] <= t1]
        return pts, cls

    def _tl_edit(self, t0, t1):
        idx, s = self._cur_track()
        if s is None:
            return
        D = self._track_duration(s)
        t0 = max(0, min(int(t0), D))
        t1 = max(t0, min(int(t1) if t1 is not None else D, D))
        if t1 - t0 < 120:  # 至少保留 0.12 秒内容
            self.status_var.set(S("tl_too_short"))
            return
        pts, cls = self._tl_slice(s["points"], s["clicks"], t0, t1)
        if len(pts) < 2 and not cls:
            self.status_var.set(S("tl_too_short"))
            return
        if "orig_points" not in s:
            s["orig_points"] = s["points"]
            s["orig_clicks"] = s["clicks"]
        s["points"], s["clicks"] = pts, cls
        self._tl_cursor_ms = None
        self._tl_redraw()
        self._refresh_tree()
        self._log(f"轨迹剪辑 步骤{idx + 1} 保留[{t0},{t1}]ms → {len(pts)}点 {len(cls)}击")

    def _tl_cut_before(self):
        if self._tl_cursor_ms is None:
            return
        self._tl_edit(self._tl_cursor_ms, None)

    def _tl_cut_after(self):
        if self._tl_cursor_ms is None:
            return
        self._tl_edit(0, self._tl_cursor_ms)

    def _tl_split(self):
        idx, s = self._cur_track()
        if s is None or self._tl_cursor_ms is None:
            return
        D = self._track_duration(s)
        cut = min(max(self._tl_cursor_ms, 1), D - 1)
        # 恰好落在分割点上的点击只归后一段，避免两段重复点击
        left_pts, left_cls = self._tl_slice(s["points"], [c for c in s["clicks"] if c[0] < cut], 0, cut)
        right_pts, right_cls = self._tl_slice(s["points"], s["clicks"], cut, D)
        if (len(left_pts) < 2 and not left_cls) or (len(right_pts) < 2 and not right_cls):
            self.status_var.set(S("tl_too_short"))
            return
        if "orig_points" not in s:
            s["orig_points"] = s["points"]
            s["orig_clicks"] = s["clicks"]
        name = s.get("name") or S("track_default").format(idx + 1)
        s["points"], s["clicks"] = left_pts, left_cls
        new_step = {"type": "track", "name": name + " ②",
                    "points": right_pts, "clicks": right_cls,
                    "delay": s.get("delay", 0.5), "speed": s.get("speed", 1.0)}
        self.steps.insert(idx + 1, new_step)
        self._tl_cursor_ms = None
        self._tl_redraw()
        self._refresh_tree()
        self._log(f"轨迹分割 步骤{idx + 1}@{cut}ms → 两段")

    def _tl_restore(self):
        _idx, s = self._cur_track()
        if s is None:
            return
        if "orig_points" not in s:
            self.status_var.set(S("tl_no_orig"))
            return
        s["points"] = s["orig_points"]
        s["clicks"] = s["orig_clicks"]
        s.pop("orig_points", None)
        s.pop("orig_clicks", None)
        self._tl_cursor_ms = None
        self._tl_redraw()
        self._refresh_tree()

    # ---------------- 图像识别点击 ----------------
    def _find_on_screen(self, path, thresh=None):
        """截屏并查找模板。优先原尺寸匹配（达标即返回），否则多尺度兜底。
        返回 (相似度, 左上角坐标, (高, 宽), 使用缩放, (光标空间换算比x, y))"""
        scr = pyautogui.size()
        color = cv2.cvtColor(np.array(pyautogui.screenshot()), cv2.COLOR_RGB2BGR)
        screen = cv2.cvtColor(color, cv2.COLOR_BGR2GRAY)
        tpl_img = _imread_u(path)
        if tpl_img is None:
            raise RuntimeError(S("tpl_read_failed").format(path))
        if min(tpl_img.shape[:2]) < 8:
            # D-23: 过小模板在 8x8 滑窗下无区分度，之前报「未找到」误导方向；现如实报尺寸不足
            raise RuntimeError(S("tpl_small").format(tpl_img.shape[1], tpl_img.shape[0]))
        if float(tpl_img.std()) < 3.0:
            raise RuntimeError(S("tpl_solid"))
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
            _imwrite_u(DEBUG_IMG, dbg)
        except Exception:
            pass
        # 截图空间 → 光标空间 换算比（DPI 缩放不一致时自动校正）
        sx = scr.width / color.shape[1]
        sy = scr.height / color.shape[0]
        self._log(f"图像匹配 {os.path.basename(path)} 相似度={score:.1%} 缩放={scale:.2f} "
                  f"位置({px},{py}) 尺寸{tw}x{th} 屏幕{scr.width}x{scr.height} 截图{color.shape[1]}x{color.shape[0]}")
        return best + ((sx, sy), (tpl_img.shape[1], tpl_img.shape[0]))

    def _exec_image_step(self, s, stop_ev=None):
        path = _resolve_template(s.get("path", ""))
        if not path or not os.path.isfile(path):
            raise RuntimeError(S("tpl_missing").format(path))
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
                self.status_q.put(S("img_match_ok").format(f"{score:.0%}", cx_cur, cy_cur))
                return
            best_score = max(best_score, score)
            if attempt < retries:
                self._sleep_stoppable(float(s.get("retry_wait", 1.0)), stop_ev)
                if self._is_stop(stop_ev):
                    return
        if best_score <= 0:
            raise RuntimeError(S("img_nomatch_hard"))
        raise RuntimeError(S("img_nomatch").format(f"{thresh:.0%}", f"{best_score:.0%}"))

    def _run_worker(self, steps, loops, skip_on_fail, stop_ev=None):
        try:
            try:
                shot = pyautogui.screenshot()
                self._log(f"=== 开始播放 {loops} 轮 x {len(steps)} 步 | 屏幕{pyautogui.size().width}x{pyautogui.size().height} 截图{shot.size[0]}x{shot.size[1]} ===")
            except Exception:
                pass
            for i in range(3, 0, -1):
                self.status_q.put(S("countdown").format(i))
                self._sleep_stoppable(1.0, stop_ev)
                if self._is_stop(stop_ev):
                    return
            for lp in range(loops):
                for i, s in enumerate(steps, 1):
                    if self._is_stop(stop_ev):
                        return
                    label = S("step_label").format(i, s.get('name') or TYPE_LABELS[s['type']])
                    self.status_q.put(S("round_msg").format(lp + 1, loops, label, self._summarize(s)))
                    try:
                        self._exec_step(s, stop_ev)
                    except pyautogui.FailSafeException:
                        self.status_q.put(S("failsafe"))
                        self._log("紧急中止（鼠标移到屏幕左上角）")
                        # D-03: 置本轮事件（只停自己），running 布尔兜底旧路径
                        if stop_ev is not None:
                            stop_ev.set()
                        self.running = False
                        return
                    except Exception as e:
                        msg = S("step_error").format(label, e)
                        self._log(msg)
                        if skip_on_fail:
                            self.status_q.put(msg + S("skipped_cont"))
                            self._sleep_stoppable(float(s.get("delay", 0.0)), stop_ev)
                            continue
                        self.status_q.put(msg + S("not_skipped"))
                        return
                    self._sleep_stoppable(float(s.get("delay", 0.0)), stop_ev)
            self.status_q.put(S("play_done").format(loops))
            self._log("=== 播放完成 ===")
        except Exception as e:
            self.status_q.put(S("exec_error").format(e))
            self._log(f"执行出错: {e}")
        finally:
            # D-03: 只清自己这轮的标志——旧 worker 退出绝不再掐死已开始的新轮
            if stop_ev is None or self._run_stop is stop_ev:
                self.running = False
            self.status_q.put("__DONE__")

    def _poll_status(self):
        try:  # D-04: 监听线程排队的动作在主线程执行，Tk 保持单线程
            while True:
                fn = self._ui_q.get_nowait()
                try:
                    fn()
                except Exception as e:
                    self._log(f"UI 任务执行异常: {e}")
        except queue.Empty:
            pass
        if self._recording:
            self._rec_win_rect = self._own_window_rect()  # D-04: 窗口矩形随移动/缩放保鲜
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
            # D-06: 失败时置 None、禁用保存/加载/删除按钮并给状态提示——
            # 此前 db 属性缺失，三个按钮变静默死钮（windowed 下无 traceback）
            self.db = None
            for b in (getattr(self, "btn_save_flow", None), getattr(self, "btn_load_flow", None),
                      getattr(self, "btn_del_flow", None)):
                if b is not None:
                    try:
                        b.config(state="disabled")
                    except Exception:
                        pass
            self.status_var.set(S("db_unavailable").format(DB_PATH, e))
            messagebox.showerror(APP_TITLE, S("db_init_failed").format(e, DB_PATH))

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
        if self.db is None:  # D-06: 库不可用时列表直接清空，不炸
            try:
                self.cbb_flows["values"] = []
            except Exception:
                pass
            return
        rows = self.db.execute("SELECT name FROM workflows ORDER BY updated_at DESC").fetchall()
        self.cbb_flows["values"] = [r[0] for r in rows]
        if rows and not self.cbb_flows.get():
            self.cbb_flows.set(rows[0][0])

    def _save_workflow(self):
        if self.db is None:
            messagebox.showerror(APP_TITLE, S("db_unavailable").format(DB_PATH, "-"))
            return
        name = self.var_flowname.get().strip() or self.cbb_flows.get().strip()
        if not name:
            messagebox.showinfo(APP_TITLE, S("need_name"))
            return
        if not self.steps:
            messagebox.showinfo(APP_TITLE, S("empty_flow"))
            return
        if self.db.execute("SELECT 1 FROM workflows WHERE name=?", (name,)).fetchone():
            if not messagebox.askyesno(APP_TITLE, S("overwrite").format(name)):
                return
        try:
            self.db.execute(
                "INSERT INTO workflows(name, steps, updated_at) VALUES(?,?,?) "
                "ON CONFLICT(name) DO UPDATE SET steps=excluded.steps, updated_at=excluded.updated_at",
                (name, json.dumps(self.steps, ensure_ascii=False), time.strftime("%Y-%m-%d %H:%M:%S")))
            self.db.commit()
        except Exception as e:
            # D-06: 磁盘满/库损坏不再只 traceback 到黑洞 stderr，弹窗如实报错
            self._log(f"保存流程失败: {e}")
            messagebox.showerror(APP_TITLE, S("flow_save_failed").format(e))
            return
        self.var_flowname.set(name)
        self.cbb_flows.set(name)
        self._refresh_flow_list()
        self.status_var.set(S("flow_saved").format(name, len(self.steps)))
        self._log(f"流程保存: {name} ({len(self.steps)} 步)")

    def _load_workflow(self):
        if self.db is None:
            messagebox.showerror(APP_TITLE, S("db_unavailable").format(DB_PATH, "-"))
            return
        name = self.cbb_flows.get().strip() or self.var_flowname.get().strip()
        if not name:
            messagebox.showinfo(APP_TITLE, S("choose_load"))
            return
        try:
            row = self.db.execute("SELECT steps FROM workflows WHERE name=?", (name,)).fetchone()
        except Exception as e:
            self._log(f"加载流程失败: {e}")
            messagebox.showerror(APP_TITLE, S("flow_load_failed").format(e))
            return
        if not row:
            messagebox.showinfo(APP_TITLE, S("not_found").format(name))
            return
        steps = json.loads(row[0])
        self.steps = [s for s in steps if isinstance(s, dict) and s.get("type") in TYPE_LABELS]
        self._sel_idx = 0 if self.steps else None
        if self.steps:
            self._fill_form(self.steps[0])
        self._refresh_tree()
        self.status_var.set(S("flow_loaded").format(name, len(self.steps)))

    def _delete_workflow(self):
        if self.db is None:
            messagebox.showerror(APP_TITLE, S("db_unavailable").format(DB_PATH, "-"))
            return
        name = self.cbb_flows.get().strip()
        if not name:
            messagebox.showinfo(APP_TITLE, S("choose_delete"))
            return
        if not messagebox.askyesno(APP_TITLE, S("confirm_delete").format(name)):
            return
        try:
            self.db.execute("DELETE FROM workflows WHERE name=?", (name,))
            self.db.commit()
        except Exception as e:
            self._log(f"删除流程失败: {e}")
            messagebox.showerror(APP_TITLE, S("flow_delete_failed").format(e))
            return
        self._refresh_flow_list()
        self.status_var.set(S("flow_deleted").format(name))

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
        if self._run_stop is not None:
            self._run_stop.set()  # D-03: 退出前显式叫醒还在跑的 worker
        # D-17: 停全局热键监听，退出后不再残留 F9/F10 系统钩子
        if self._hk_listener is not None:
            try:
                self._hk_listener.stop()
            except Exception:
                pass
            self._hk_listener = None
        try:
            self.db.close()
        except Exception:
            pass
        _release_single_instance()  # D-07: 释放单实例锁
        self.destroy()


if __name__ == "__main__":
    if not _acquire_single_instance():  # D-07: 双开=全局热键互踩 + SQLite 写冲突，一律拦截
        _r = tk.Tk()
        _r.withdraw()
        messagebox.showinfo(APP_TITLE, S("already_running"))
        _r.destroy()
        sys.exit(0)
    App().mainloop()
