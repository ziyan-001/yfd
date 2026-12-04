# -*- coding: utf-8 -*-
"""capture-mcp 交互层：Tkinter UI 线程、区域选区、多选项浮窗、全局热键、剪贴板监听、通知。

线程模型：
  - Tkinter 不是线程安全的，所有 Tk 调用必须在创建 root 的同一线程。这里用单例 TkRunner
    在独立 daemon 线程跑 mainloop，其他线程通过 submit() / submit_async() 把 UI 任务投递给它。
  - 全局热键需要一个带消息循环的线程；HotkeyManager 自建线程用 PeekMessage 循环分发 WM_HOTKEY，
    热键触发的回调在该线程执行，再通过 TkRunner 投递 UI / 通过 store 落库。
  - store 连接 check_same_thread=False，任意线程可读写。
"""
from __future__ import annotations

import concurrent.futures
import ctypes
import queue
import threading
import time
from typing import Any, Callable, Optional

from .models import Capture, UserIntent, ExperienceType
from .store import CaptureStore, get_store

# win32 依赖延迟导入（非 Windows 环境导入本模块不应报错，便于在其他平台做静态检查）
try:
    import win32con  # noqa: F401
    import win32gui  # noqa: F401
    import win32clipboard  # noqa: F401
    import win32api  # noqa: F401
    _WIN32 = True
except Exception:  # pragma: no cover - 非 Windows
    _WIN32 = False


# ===========================================================================
# Tkinter 单线程运行器
# ===========================================================================
class TkRunner:
    """在独立 daemon 线程运行 Tk mainloop，其他线程 submit 任务获取结果。"""

    def __init__(self) -> None:
        self._root: Any = None
        self._q: "queue.Queue[tuple[Callable, concurrent.futures.Future]]" = queue.Queue()
        self._started = False
        self._lock = threading.Lock()

    def start(self) -> None:
        with self._lock:
            if self._started:
                return
            self._started = True
            t = threading.Thread(target=self._run, name="capture-tk", daemon=True)
            t.start()
            while self._root is None:
                time.sleep(0.02)

    def _run(self) -> None:
        try:
            import tkinter as tk
            self._root = tk.Tk()
            self._root.withdraw()  # 隐藏主窗口，只用 Toplevel
            self._poll()
            self._root.mainloop()
        except Exception:  # noqa: BLE001
            # Tk 初始化失败时标记，避免 submit 永久阻塞
            self._root = "failed"

    def _poll(self) -> None:
        try:
            while True:
                fn, fut = self._q.get_nowait()
                try:
                    fut.set_result(fn())
                except Exception as e:  # noqa: BLE001
                    fut.set_exception(e)
        except queue.Empty:
            pass
        self._root.after(80, self._poll)

    def submit(self, fn: Callable) -> Any:
        """在 Tk 线程同步执行 fn，返回其结果（阻塞调用线程）。"""
        self.start()
        if self._root == "failed":
            raise RuntimeError("Tkinter 初始化失败")
        fut: concurrent.futures.Future = concurrent.futures.Future()
        self._q.put((fn, fut))
        return fut.result()

    def submit_async(self, fn: Callable) -> concurrent.futures.Future:
        """在 Tk 线程异步执行 fn，不阻塞调用线程。"""
        self.start()
        if self._root == "failed":
            raise RuntimeError("Tkinter 初始化失败")
        fut: concurrent.futures.Future = concurrent.futures.Future()
        self._q.put((fn, fut))
        return fut


tk_runner = TkRunner()


# ===========================================================================
# 区域选区（截图前由用户框选）
# ===========================================================================
def select_region() -> Optional[tuple[int, int, int, int]]:
    """全屏置顶蒙层，鼠标拖拽选矩形，返回屏幕坐标 bbox=(l,t,r,b)；Esc/取消返回 None。

    必须在 Tk 线程调用（通过 tk_runner.submit）。
    """
    import tkinter as tk

    root = tk_runner._root
    state: dict[str, Any] = {"bbox": None, "start_x": 0, "start_y": 0, "rect": None}

    top = tk.Toplevel(root)
    top.attributes("-fullscreen", True)
    top.attributes("-topmost", True)
    top.attributes("-alpha", 0.25)
    top.configure(bg="black")
    cvs = tk.Canvas(top, bg="black", highlightthickness=0, cursor="cross")
    cvs.pack(fill="both", expand=True)

    def on_press(e):
        state["start_x"], state["start_y"] = e.x, e.y
        state["rect"] = cvs.create_rectangle(e.x, e.y, e.x, e.y, outline="#00e676", width=2)

    def on_drag(e):
        if state["rect"] is not None:
            cvs.coords(state["rect"], state["start_x"], state["start_y"], e.x, e.y)

    def on_release(e):
        x0, y0 = state["start_x"], state["start_y"]
        # e.x_root/e.y_root 是屏幕坐标，ImageGrab 需要屏幕坐标
        rx0, ry0 = top.winfo_rootx() + x0, top.winfo_rooty() + y0
        rx1, ry1 = e.x_root, e.y_root
        bbox = (min(rx0, rx1), min(ry0, ry1), max(rx0, rx1), max(ry0, ry1))
        if bbox[2] - bbox[0] > 5 and bbox[3] - bbox[1] > 5:
            state["bbox"] = bbox
        top.destroy()

    def on_escape(_e):
        top.destroy()

    cvs.bind("<ButtonPress-1>", on_press)
    cvs.bind("<B1-Motion>", on_drag)
    cvs.bind("<ButtonRelease-1>", on_release)
    top.bind("<Escape>", on_escape)
    top.focus_force()
    top.wait_window()
    return state["bbox"]


# ===========================================================================
# 截图确认：比例裁剪 / 缩小 / 确定 / 取消
# ===========================================================================
def review_capture_image(img):
    """框选完成后展示预览，支持比例裁剪、缩小、确定、取消。

    Returns: (PIL.Image, meta_dict) 或 None（取消）。必须在 Tk 线程调用。
    """
    import tkinter as tk
    from tkinter import ttk
    from PIL import Image, ImageTk

    root = tk_runner._root
    state: dict[str, Any] = {"result": None}
    scale = {"v": 1.0}
    ratio_var = tk.StringVar(value="原始")
    ratio_map = {"原始": None, "1:1": 1.0, "4:3": 4 / 3, "16:9": 16 / 9}

    win = tk.Toplevel(root)
    win.title("截图确认")
    win.attributes("-topmost", True)
    win.resizable(False, False)

    tk.Label(win, text="框选完成：可裁剪比例、缩小或重新选择",
             font=("Microsoft YaHei", 10, "bold")).pack(pady=(10, 4))
    preview = tk.Label(win, bg="#111")
    preview.pack(padx=12, pady=8)

    controls = tk.Frame(win)
    controls.pack(fill="x", padx=12, pady=(0, 6))
    tk.Label(controls, text="比例", font=("Microsoft YaHei", 9)).pack(side="left")
    combo = ttk.Combobox(controls, textvariable=ratio_var, width=8, state="readonly",
                         values=["原始", "1:1", "4:3", "16:9"])
    combo.pack(side="left", padx=(4, 12))
    scale_btn = tk.Button(controls, text="缩小 100%", width=12)
    scale_btn.pack(side="left")

    photo_holder: dict[str, Any] = {}

    def transform():
        im = img
        ratio = ratio_map.get(ratio_var.get())
        if ratio:
            w, h = im.size
            if w / h > ratio:
                nw = max(1, int(h * ratio))
                left = (w - nw) // 2
                im = im.crop((left, 0, left + nw, h))
            else:
                nh = max(1, int(w / ratio))
                top = (h - nh) // 2
                im = im.crop((0, top, w, top + nh))
        if scale["v"] < 1:
            im = im.resize((max(1, int(im.width * scale["v"])),
                            max(1, int(im.height * scale["v"]))), Image.LANCZOS)
        return im

    def refresh():
        im = transform()
        disp = im.copy()
        disp.thumbnail((760, 500), Image.LANCZOS)
        photo = ImageTk.PhotoImage(disp)
        photo_holder["p"] = photo
        preview.configure(image=photo, width=disp.width, height=disp.height)

    def on_ratio(_event=None):
        refresh()

    def on_scale():
        order = [1.0, 0.75, 0.5]
        scale["v"] = order[(order.index(scale["v"]) + 1) % len(order)]
        scale_btn.configure(text=f"缩小 {int(scale['v'] * 100)}%")
        refresh()

    combo.bind("<<ComboboxSelected>>", on_ratio)
    scale_btn.configure(command=on_scale)

    btns = tk.Frame(win)
    btns.pack(pady=(2, 12))

    def ok():
        state["result"] = (transform(), {"crop_ratio": ratio_var.get(), "scale": scale["v"]})
        win.destroy()

    def cancel():
        state["result"] = None
        win.destroy()

    tk.Button(btns, text="确定", width=10, bg="#00c853", fg="white",
              command=ok).pack(side="left", padx=6)
    tk.Button(btns, text="取消", width=10, command=cancel).pack(side="left", padx=6)

    win.protocol("WM_DELETE_WINDOW", cancel)
    win.bind("<Escape>", lambda _e: cancel())
    refresh()
    win.update_idletasks()
    w = max(win.winfo_width(), 420)
    h = win.winfo_height()
    x = (win.winfo_screenwidth() - w) // 2
    y = (win.winfo_screenheight() - h) // 2
    win.geometry(f"{w}x{h}+{x}+{y}")
    win.focus_force()
    win.wait_window()
    return state["result"]


# ===========================================================================
# 微信式截图：全屏冻结画面 + 框选 + 悬浮工具条（比例/缩小/去向）
# ===========================================================================
def capture_region_overlay(full_img, initial_bbox=None, ask_destination: bool = True):
    """全屏蒙层内完成框选与调整，工具条直接浮在选区旁（非独立弹窗）。

    Args:
      full_img: 截图前的整屏 PIL.Image。
      initial_bbox: 可选初始选区（屏幕坐标）。
      ask_destination: True 时提供「存入碎片库 / 提为经验」，False 时仅「确定」。
    Returns: (PIL.Image, meta) 或 None（取消）。meta 含 bbox/crop_ratio/scale/destination。
    """
    import tkinter as tk
    from PIL import ImageTk

    root = tk_runner._root
    W = int(root.winfo_screenwidth())
    H = int(root.winfo_screenheight())
    iw, ih = full_img.size
    sx, sy = iw / W, ih / H
    disp = full_img if (iw, ih) == (W, H) else full_img.resize((W, H))

    state: dict[str, Any] = {
        "result": None, "ratio": "原始", "scale": 1.0,
        "x0": 0, "y0": 0, "x1": 0, "y1": 0, "base": None, "dragging": False,
    }
    ratio_map = {"原始": None, "1:1": 1.0, "4:3": 4 / 3, "16:9": 16 / 9}
    order_ratio = ["原始", "1:1", "4:3", "16:9"]
    order_scale = [1.0, 0.75, 0.5]

    top = tk.Toplevel(root)
    top.overrideredirect(True)
    top.geometry(f"{W}x{H}+0+0")
    top.attributes("-topmost", True)
    top.configure(bg="black")
    photo = ImageTk.PhotoImage(disp)
    cvs = tk.Canvas(top, width=W, height=H, highlightthickness=0, cursor="cross")
    cvs.pack(fill="both", expand=True)
    cvs.create_image(0, 0, anchor="nw", image=photo)
    toolbar = {"w": None}
    dim_ids: list[int] = []

    def clamp_rect(x0, y0, x1, y1):
        x0, x1 = max(0, min(x0, W)), max(0, min(x1, W))
        y0, y1 = max(0, min(y0, H)), max(0, min(y1, H))
        if x1 < x0:
            x0, x1 = x1, x0
        if y1 < y0:
            y0, y1 = y1, y0
        return x0, y0, x1, y1

    def draw():
        for i in dim_ids:
            cvs.delete(i)
        dim_ids.clear()
        cvs.delete("sel")
        x0, y0, x1, y1 = state["x0"], state["y0"], state["x1"], state["y1"]
        if x1 - x0 < 3 or y1 - y0 < 3:
            return
        for d in ((0, 0, W, y0), (0, y1, W, H), (0, y0, x0, y1), (x1, y0, W, y1)):
            if d[2] > d[0] and d[3] > d[1]:
                dim_ids.append(cvs.create_rectangle(
                    *d, fill="black", stipple="gray50", outline=""))
        cvs.create_rectangle(x0, y0, x1, y1, outline="#00e676", width=2, tags="sel")
        cvs.create_text(x0 + 4, y0 + 4, anchor="nw", fill="#00e676", tags="sel",
                        text=f"{x1 - x0} × {y1 - y0}")

    def compute_rect():
        if not state["base"]:
            return
        x0, y0, x1, y1 = state["base"]
        ratio = ratio_map[state["ratio"]]
        if ratio and (x1 - x0) > 0 and (y1 - y0) > 0:
            w, h = x1 - x0, y1 - y0
            if w / h > ratio:
                nw = max(1, int(h * ratio))
                cx = (x0 + x1) // 2
                x0, x1 = cx - nw // 2, cx - nw // 2 + nw
            else:
                nh = max(1, int(w / ratio))
                cy = (y0 + y1) // 2
                y0, y1 = cy - nh // 2, cy - nh // 2 + nh
        s = state["scale"]
        if s < 1:
            cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
            w, h = (x1 - x0) * s, (y1 - y0) * s
            x0, y0, x1, y1 = cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2
        state["x0"], state["y0"], state["x1"], state["y1"] = clamp_rect(
            int(x0), int(y0), int(x1), int(y1))

    def close_toolbar():
        if toolbar["w"] is not None:
            try:
                toolbar["w"].destroy()
            except Exception:
                pass
            toolbar["w"] = None

    def finish(dest: str):
        x0, y0, x1, y1 = state["x0"], state["y0"], state["x1"], state["y1"]
        if x1 - x0 < 3 or y1 - y0 < 3:
            return
        box = (int(x0 * sx), int(y0 * sy), int(x1 * sx), int(y1 * sy))
        state["result"] = (
            full_img.crop(box),
            {"bbox": list(box), "crop_ratio": state["ratio"],
             "scale": state["scale"], "destination": dest},
        )
        top.destroy()

    def cancel():
        state["result"] = None
        top.destroy()

    def cycle_ratio():
        state["ratio"] = order_ratio[(order_ratio.index(state["ratio"]) + 1) % len(order_ratio)]
        compute_rect()
        draw()
        rebuild_toolbar()

    def cycle_scale():
        state["scale"] = order_scale[(order_scale.index(state["scale"]) + 1) % len(order_scale)]
        compute_rect()
        draw()
        rebuild_toolbar()

    def mk_btn(parent, text, cmd, bg=None, fg=None):
        return tk.Button(parent, text=text, command=cmd, relief="flat", bd=0,
                         padx=9, pady=4, cursor="hand2",
                         bg=bg or "#333333", fg=fg or "#ffffff",
                         activebackground=bg or "#444444",
                         activeforeground=fg or "#ffffff")

    def rebuild_toolbar():
        close_toolbar()
        x0, y0, x1, y1 = state["x0"], state["y0"], state["x1"], state["y1"]
        if x1 - x0 < 3 or y1 - y0 < 3:
            return
        f = tk.Frame(top, bg="#1f1f1f", padx=6, pady=4)
        mk_btn(f, f"比例 {state['ratio']}", cycle_ratio).pack(side="left", padx=2)
        mk_btn(f, f"缩小 {int(state['scale'] * 100)}%", cycle_scale).pack(side="left", padx=2)
        if ask_destination:
            mk_btn(f, "存入碎片库", lambda: finish("fragment"), "#2f6fed").pack(side="left", padx=2)
            mk_btn(f, "提为经验", lambda: finish("extract"), "#00a152").pack(side="left", padx=2)
        else:
            mk_btn(f, "确定", lambda: finish("fragment"), "#00a152").pack(side="left", padx=2)
        mk_btn(f, "取消", cancel).pack(side="left", padx=2)
        tx = min(max(x0, 4), max(4, W - 520))
        ty = y1 + 8 if y1 + 50 < H else max(0, y0 - 46)
        f.place(x=tx, y=ty)
        toolbar["w"] = f

    def on_press(e):
        close_toolbar()
        cvs.delete("sel")
        state["dragging"] = True
        state["x0"], state["y0"] = e.x, e.y
        state["x1"], state["y1"] = e.x, e.y
        draw()

    def on_drag(e):
        if not state["dragging"]:
            return
        state["x1"], state["y1"] = e.x, e.y
        draw()

    def on_release(e):
        if not state["dragging"]:
            return
        state["dragging"] = False
        state["x1"], state["y1"] = e.x, e.y
        x0, y0, x1, y1 = clamp_rect(state["x0"], state["y0"], state["x1"], state["y1"])
        state["x0"], state["y0"], state["x1"], state["y1"] = x0, y0, x1, y1
        if x1 - x0 > 5 and y1 - y0 > 5:
            state["base"] = (x0, y0, x1, y1)
            state["ratio"] = "原始"
            state["scale"] = 1.0
            draw()
            rebuild_toolbar()
        else:
            state["base"] = None
            draw()

    cvs.bind("<ButtonPress-1>", on_press)
    cvs.bind("<B1-Motion>", on_drag)
    cvs.bind("<ButtonRelease-1>", on_release)
    top.bind("<Escape>", lambda _e: cancel())
    top.focus_force()

    if initial_bbox and len(initial_bbox) == 4:
        x0, y0, x1, y1 = clamp_rect(int(initial_bbox[0]), int(initial_bbox[1]),
                                    int(initial_bbox[2]), int(initial_bbox[3]))
        state["x0"], state["y0"], state["x1"], state["y1"] = x0, y0, x1, y1
        state["base"] = (x0, y0, x1, y1)
        top.update_idletasks()
        draw()
        rebuild_toolbar()

    top.wait_window()
    return state["result"]


# ===========================================================================
# 文本采集去向选择（提为经验 / 存入碎片库 / 忽略）
# ===========================================================================
def choose_destination(capture: Capture) -> Optional[str]:
    """采集文本后选择去向，返回 'extract' / 'fragment' / None（忽略）。Tk 线程调用。"""
    import tkinter as tk

    root = tk_runner._root
    state: dict[str, Any] = {"choice": None}
    win = tk.Toplevel(root)
    win.title("采集去向")
    win.attributes("-topmost", True)
    win.resizable(False, False)
    win.configure(bg="#1f1f1f")

    tk.Label(win, text="已采集内容，选择去向", bg="#1f1f1f", fg="#ffffff",
             font=("Microsoft YaHei", 11, "bold")).pack(pady=(12, 4))
    tk.Label(win, text=(capture.preview(220) or "（无文本）"), bg="#2b2b2b", fg="#dddddd",
             wraplength=340, justify="left", font=("Microsoft YaHei", 9),
             padx=8, pady=6).pack(fill="x", padx=14, pady=6)

    def choose(v):
        state["choice"] = v
        win.destroy()

    btns = tk.Frame(win, bg="#1f1f1f")
    btns.pack(pady=(4, 12))
    kw = dict(relief="flat", bd=0, padx=12, pady=6, cursor="hand2",
              font=("Microsoft YaHei", 9), fg="#ffffff")
    tk.Button(btns, text="提为经验", command=lambda: choose("extract"),
              bg="#00a152", activebackground="#00c853", **kw).pack(side="left", padx=4)
    tk.Button(btns, text="存入碎片库", command=lambda: choose("fragment"),
              bg="#2f6fed", activebackground="#4285f4", **kw).pack(side="left", padx=4)
    tk.Button(btns, text="忽略", command=lambda: choose(None),
              bg="#444444", activebackground="#555555", **kw).pack(side="left", padx=4)

    win.protocol("WM_DELETE_WINDOW", lambda: choose(None))
    win.bind("<Escape>", lambda _e: choose(None))
    win.update_idletasks()
    w = win.winfo_width()
    h = win.winfo_height()
    x = (win.winfo_screenwidth() - w) // 2
    y = (win.winfo_screenheight() - h) // 3
    win.geometry(f"{w}x{h}+{x}+{y}")
    win.focus_force()
    win.wait_window()
    return state["choice"]



_INTENT_LABELS = [
    ("加入知识库", UserIntent.ADD_KB, "#00e676"),
    ("加入并标记待办", UserIntent.ADD_TODO, "#ffb300"),
    ("仅保存图片", UserIntent.SAVE_IMAGE, "#42a5f5"),
    ("忽略", UserIntent.DISCARD, "#9e9e9e"),
]


def show_intent_window(capture: Capture, store: Optional[CaptureStore] = None) -> None:
    """在光标附近弹置顶小窗，4 个选项 + 可选 topic/experience_type。点击即落盘。

    必须在 Tk 线程调用（通过 tk_runner.submit_async），不阻塞。
    """
    import tkinter as tk
    from tkinter import ttk

    store = store or get_store()
    root = tk_runner._root
    cap_id = capture.capture_id
    preview = capture.preview(140)

    win = tk.Toplevel(root)
    win.title("采集确认")
    win.attributes("-topmost", True)
    win.resizable(False, False)

    # 定位到光标附近
    try:
        cx, cy = win32api.GetCursorPos()
    except Exception:
        cx, cy = 400, 300
    w, h = 340, 290
    win.geometry(f"{w}x{h}+{cx - w // 2}+{cy - 30}")

    tk.Label(win, text="已捕获，是否加入知识库？", font=("Microsoft YaHei", 11, "bold")).pack(pady=(10, 2))
    tk.Label(win, text=f"来源: {capture.source_app or capture.source_type.value}", fg="#666",
             font=("Microsoft YaHei", 8)).pack()
    prev = tk.Label(win, text=preview, wraplength=310, justify="left",
                    bg="#f5f5f5", fg="#333", font=("Microsoft YaHei", 8))
    prev.pack(fill="x", padx=12, pady=6)

    row = tk.Frame(win)
    row.pack(fill="x", padx=12)
    tk.Label(row, text="topic", font=("Microsoft YaHei", 8)).pack(side="left")
    topic_var = tk.StringVar(value=capture.topic or "")
    tk.Entry(row, textvariable=topic_var, width=22).pack(side="left", padx=4)
    tk.Label(row, text="类型", font=("Microsoft YaHei", 8)).pack(side="left", padx=(6, 0))
    type_var = tk.StringVar(value=capture.experience_type or "")
    cb = ttk.Combobox(row, textvariable=type_var, width=10, state="readonly",
                         values=["", ExperienceType.DECISION.value, ExperienceType.PITFALL.value,
                                 ExperienceType.RESULT.value, ExperienceType.REFLECTION.value])
    cb.pack(side="left", padx=4)

    btns = tk.Frame(win)
    btns.pack(pady=10)

    def choose(intent: UserIntent):
        try:
            store.confirm_capture(
                cap_id, intent,
                topic=topic_var.get().strip() or None,
                experience_type=type_var.get().strip() or None,
            )
        except Exception:  # noqa: BLE001
            pass
        win.destroy()

    for label, intent, color in _INTENT_LABELS:
        b = tk.Button(btns, text=label, width=12,
                      command=lambda i=intent: choose(i))
        b.pack(side="left", padx=3, pady=2)

    win.protocol("WM_DELETE_WINDOW", lambda: None)  # 禁用关闭，强制选择（或超时忽略）
    # 120s 自动关闭（不选择则保持 raw，待后续在 Trae 内处理）
    win.after(120_000, win.destroy)


# ===========================================================================
# 系统 / 剪贴板工具
# ===========================================================================
def get_foreground_app() -> str:
    """当前前台窗口标题（用作来源应用 / 黑名单匹配）。"""
    if not _WIN32:
        return ""
    try:
        hwnd = win32gui.GetForegroundWindow()
        return win32gui.GetWindowText(hwnd) or ""
    except Exception:
        return ""


def read_clipboard_text() -> str:
    if not _WIN32:
        return ""
    try:
        win32clipboard.OpenClipboard()
        if win32clipboard.IsClipboardFormatAvailable(win32con.CF_UNICODETEXT):
            data = win32clipboard.GetClipboardData(win32con.CF_UNICODETEXT)
            return data or ""
    except Exception:
        return ""
    finally:
        try:
            win32clipboard.CloseClipboard()
        except Exception:
            pass
    return ""


def read_clipboard_image():
    """返回 PIL.Image 或 None。优先走 Pillow 的 grabclipboard。"""
    try:
        from PIL import ImageGrab
        img = ImageGrab.grabclipboard()
        if isinstance(img, list):  # grabclipboard 可能返回文件路径列表
            return None
        return img
    except Exception:
        return None


def clipboard_seq() -> int:
    if not _WIN32:
        return 0
    try:
        win32clipboard.OpenClipboard()
        return win32clipboard.GetClipboardSequenceNumber()
    except Exception:
        return 0
    finally:
        try:
            win32clipboard.CloseClipboard()
        except Exception:
            pass


def send_ctrl_c() -> None:
    """模拟 Ctrl+C，把当前选中复制到剪贴板。调用方随后需稍等再读剪贴板。"""
    if not _WIN32:
        return
    VK_CONTROL = 0x11
    VK_C = ord("C")
    KEYEVENTF_KEYUP = 0x0002
    ctypes.windll.user32.keybd_event(VK_CONTROL, 0, 0, 0)
    time.sleep(0.03)
    ctypes.windll.user32.keybd_event(VK_C, 0, 0, 0)
    time.sleep(0.03)
    ctypes.windll.user32.keybd_event(VK_C, 0, KEYEVENTF_KEYUP, 0)
    ctypes.windll.user32.keybd_event(VK_CONTROL, 0, KEYEVENTF_KEYUP, 0)


# ===========================================================================
# winotify 通知（供后续日报 / 经验提炼调用，截图复制本身不用）
# ===========================================================================
def notify(title: str, message: str, app_id: str = "capture-mcp") -> bool:
    """弹一个 Windows Toast 通知。返回是否成功。"""
    try:
        from winotify import Notification
        n = Notification(app_id=app_id, title=title, msg=message)
        n.show()
        return True
    except Exception:  # noqa: BLE001
        return False


# ===========================================================================
# 全局热键管理
# ===========================================================================
_MOD_MAP = {"ctrl": 0x0002, "alt": 0x0001, "shift": 0x0004, "win": 0x0008}
_WM_HOTKEY = 0x0312
_PM_REMOVE = 0x0001


def _vk_for_key(name: str) -> Optional[int]:
    name = (name or "").strip().lower()
    if len(name) == 1 and name.isalnum():
        return ord(name.upper())
    fkeys = {f"f{i}": 0x6F + i for i in range(1, 13)}
    special = {
        "space": 0x20, "enter": 0x0D, "return": 0x0D, "esc": 0x1B, "escape": 0x1B,
        "tab": 0x09, "backspace": 0x08, "delete": 0x2E, "del": 0x2E,
        "insert": 0x2D, "ins": 0x2D, "home": 0x24, "end": 0x23,
        "pgup": 0x21, "pageup": 0x21, "pgdn": 0x22, "pagedown": 0x22,
        "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28,
        "printscreen": 0x2C, "prtsc": 0x2C,
    }
    return fkeys.get(name) or special.get(name)


class HotkeyManager:
    """后台线程注册全局热键并分发；支持运行时改键。"""

    def __init__(self) -> None:
        self._thread: Optional[threading.Thread] = None
        self._running = False
        self._callbacks: dict[str, Callable] = {}
        self._desired: dict[str, str] = {}        # action -> combo
        self._bound: dict[str, tuple[int, int, int]] = {}  # action -> (id, mods, vk)
        self._id2action: dict[int, str] = {}
        self._next_id = 1
        self._lock = threading.Lock()

    def set_callback(self, action: str, cb: Callable) -> None:
        self._callbacks[action] = cb

    def bind(self, action: str, combo: str) -> bool:
        mods, vk = self._parse(combo)
        if vk is None:
            return False
        with self._lock:
            self._desired[action] = combo
        return True

    def unbind(self, action: str) -> None:
        with self._lock:
            self._desired.pop(action, None)

    def get_binds(self) -> dict[str, str]:
        with self._lock:
            return dict(self._desired)

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(target=self._loop, name="capture-hotkey", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._running = False

    def _parse(self, combo: str) -> tuple[int, Optional[int]]:
        mods = 0
        vk: Optional[int] = None
        for p in (combo or "").split("+"):
            p = p.strip().lower()
            if not p:
                continue
            if p in _MOD_MAP:
                mods |= _MOD_MAP[p]
            else:
                vk = _vk_for_key(p)
        return mods, vk

    def _reconcile(self) -> None:
        """在热键线程内对比 desired 与 bound，执行 Register/Unregister。"""
        with self._lock:
            desired = dict(self._desired)
        # 解绑已删除或变更的
        for action in list(self._bound.keys()):
            want = desired.get(action)
            cur = self._bound[action]
            if want is None:
                mods, vk = self._parse(want or "")
                if cur[1] != mods or cur[2] != vk:
                    self._unregister(cur[0])
                    del self._bound[action]
                    self._id2action.pop(cur[0], None)
            else:
                mods, vk = self._parse(want)
                if cur[1] != mods or cur[2] != vk:
                    self._unregister(cur[0])
                    del self._bound[action]
                    self._id2action.pop(cur[0], None)
        # 绑定新增的
        for action, combo in desired.items():
            if action in self._bound:
                continue
            mods, vk = self._parse(combo)
            if vk is None:
                continue
            hid = self._next_id
            self._next_id += 1
            ok = ctypes.windll.user32.RegisterHotKey(None, hid, mods, vk)
            if ok:
                self._bound[action] = (hid, mods, vk)
                self._id2action[hid] = action

    def _unregister(self, hid: int) -> None:
        try:
            ctypes.windll.user32.UnregisterHotKey(None, hid)
        except Exception:
            pass

    def _dispatch(self, hid: int) -> None:
        action = self._id2action.get(hid)
        cb = self._callbacks.get(action) if action else None
        if cb:
            try:
                cb()
            except Exception:  # noqa: BLE001 - 热键回调异常不应搞崩消息循环
                pass

    def _loop(self) -> None:
        user32 = ctypes.windll.user32
        msg = ctypes.wintypes.MSG() if False else None  # placeholder
        import ctypes.wintypes as wt
        while self._running:
            self._reconcile()
            m = wt.MSG()
            res = user32.PeekMessageW(ctypes.byref(m), None, 0, 0, _PM_REMOVE)
            if res:
                if m.message == _WM_HOTKEY:
                    self._dispatch(m.wParam)
                else:
                    user32.TranslateMessage(ctypes.byref(m))
                    user32.DispatchMessageW(ctypes.byref(m))
            else:
                time.sleep(0.05)
        # 退出前解绑全部
        for hid in list(self._id2action.keys()):
            self._unregister(hid)


hotkey_manager = HotkeyManager()


# ===========================================================================
# 可选剪贴板变化监听（默认关闭，隐私优先）
# ===========================================================================
class ClipboardMonitor:
    def __init__(self) -> None:
        self._thread: Optional[threading.Thread] = None
        self._running = False
        self._last_seq = 0
        self._on_change: Optional[Callable] = None

    def set_callback(self, cb: Callable) -> None:
        self._on_change = cb

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._last_seq = clipboard_seq()
        self._thread = threading.Thread(target=self._loop, name="capture-clip-mon", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._running = False

    @property
    def is_running(self) -> bool:
        return self._running

    def _loop(self) -> None:
        while self._running:
            try:
                seq = clipboard_seq()
                if seq and seq != self._last_seq:
                    self._last_seq = seq
                    if self._on_change:
                        self._on_change()
            except Exception:
                pass
            time.sleep(0.6)


clipboard_monitor = ClipboardMonitor()
