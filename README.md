# moveYourMouse 🖱️

**English** | [中文](README_zh.md) | [Français](README_fr.md)

A lightweight, single-file Windows automation tool that turns your repetitive mouse work into **step cards** and replays them for you. Supports mouse clicks, image-recognition clicks, keyboard input, and full mouse-trajectory recording — with per-step delays and a built-in SQLite workflow library.

## ✨ Features

- **Card-based step list** — every step is a rounded color-coded card: click a card to edit it on the right, **drag cards to reorder**, image steps show a live thumbnail of their template
- **Step types** — mouse click (left / double / right), mouse move, image click, text input (Unicode-safe via clipboard), key presses (single / combos), wait
- **Image-recognition clicks** — capture any button/icon on screen as a template, pick **exactly where on the template to click** (defaults to center), and the tool matches it on screen with ≥ threshold confidence (default 90 %), multi-scale matching, retries, and automatic DPI coordinate conversion
- **Trajectory recording** — hit **Record**, operate your mouse normally, press `Esc`. Your moves and clicks are **split into segments at every click**; name each segment and they become independent editable cards. Playback replays your exact movement rhythm
- **Track editing (timeline)** — every track step gets a video-editor-style timeline: click/drag to place the cursor, **cut before/after the cursor**, **split one take into two steps**, and **restore the full take** at any time (the original recording is kept safe). Playback speed per step: 0.5× – 2×
- **SQLite workflow library** — name, save, load and delete whole flows (`flows.db`); legacy JSON flows are migrated automatically
- **Per-step delay** — pause after each action to match page-load rhythm
- **Global hotkeys** — `F9` start, `F10` stop; slam the mouse into the top-left corner for an emergency abort
- **Loop playback** — run the whole flow N times; a failed step can be skipped instead of aborting the run
- **Diagnostics** — full execution log (`run.log`) and annotated match screenshots (`debug_last_match.png`: red box = match, green dot = click point)

## 🚀 Quick start

### Option 1 — run the exe (recommended)

1. Download `moveYourMouse.exe` and double-click (no Python required)
2. First launch unpacks itself and takes ~3–5 s — that is normal

### Option 2 — run from source

```bash
pip install -r requirements.txt   # 即 pyautogui pynput pyperclip opencv-python pillow numpy
python moveYourMouse.py
```

Requirements: Windows 10/11, Python 3.10+

## 📖 Usage

1. Pick a step type in the right-hand editor, fill in the parameters, click **Add** — a card appears on the left
2. **Image click**: choose the type, click **Capture** and drag a rectangle around the target button/icon. Then click **Pick click point** and choose where inside the template the click should land (default: center). Keep templates small and stable (the button itself, not the changing background around it)
3. **Click any card** to load it into the editor, change what you need, then **Update selected step**; **drag cards** up/down to reorder (arrow buttons also work)
4. **Recording**: click **Record** → operate your mouse → press `Esc`. Name each detected segment in the popup and add them all to the flow at once. A track step can only have its delay edited — re-record to change the motion itself
5. Type a **flow name** and click **Save to database**; pick one in the dropdown to **Load** or **Delete**
6. Click **▶ Start** (or `F9`) — playback begins after a 3-second countdown; set **Loop count** to repeat

## ⚠️ Notes

- **Elevated windows**: clicks sent to apps running as administrator are silently blocked by Windows — run this tool as administrator too (right-click the exe → Run as administrator)
- **Antivirus false positives**: the single-file exe bundles input-automation libraries; add a trust rule if flagged
- **Fixed coordinates**: prefer **image click** over fixed coordinates whenever the UI moves
- Primary monitor only; templates match screen appearance — re-capture after theme/resolution changes

## 🛠️ Build the exe from source

```bash
pip install pyinstaller
pyinstaller --noconfirm --onefile --windowed --name "moveYourMouse" \
  --hidden-import pynput.keyboard._win32 --hidden-import pynput.mouse._win32 \
  moveYourMouse.py
```

## 📁 Layout

```
moveYourMouse/
├── moveYourMouse.py    # source (plain Python, runs directly)
├── moveYourMouse.exe   # self-contained build, double-click to run
├── templates/          # image-click templates (auto-created)
├── examples/           # example flows (JSON, auto-migrated to SQLite on first start)
└── flows.db            # workflow database — stored in %APPDATA%\moveYourMouse at runtime
```

Generated at runtime: `run.log` (execution log), `debug_last_match.png` (annotated match), `flows.db` (workflow database) and `settings.json` (UI language) — all kept in `%APPDATA%\moveYourMouse`, so app updates never reset them.

## License

MIT
