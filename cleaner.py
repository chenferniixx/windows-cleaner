# -*- coding: utf-8 -*-
"""
Windows Cleaner  -  CustomTkinter (Dark Mode)
ล้างไฟล์ขยะ + ล้างอัตโนมัติเมื่อพื้นที่ไดรฟ์ C: เหลือน้อย + System Tray + Startup
"""
import ctypes
import json
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tkinter.font as tkfont
from ctypes import wintypes
from pathlib import Path
from tkinter import messagebox
from xml.sax.saxutils import escape as xml_escape

import customtkinter as ctk
import pystray
from PIL import Image, ImageDraw

from scene import ScanScene, windows_reduce_motion

try:
    from _version import VERSION  # สร้างโดย build.ps1
except ImportError:
    VERSION = "dev"

APP_NAME = "WinCleaner"
TASK_NAME = "WinCleanerStartup"
DRIVE = "C:\\"
CONFIG_DIR = Path(os.environ.get("APPDATA", str(Path.home()))) / APP_NAME
CONFIG_FILE = CONFIG_DIR / "config.json"
AUTO_CHECK_SECONDS = 60          # ตรวจพื้นที่ว่างทุก 60 วินาที
AUTO_COOLDOWN_SECONDS = 30 * 60  # ล้างอัตโนมัติซ้ำได้อย่างเร็วทุก 30 นาที
OLD_FILE_DAYS = 30
NO_WINDOW = 0x08000000           # CREATE_NO_WINDOW


# ----------------------------------------------------------------------------
# 1) Administrator / UAC
# ----------------------------------------------------------------------------
def is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def relaunch_as_admin() -> None:
    """เปิดตัวเองใหม่ด้วยสิทธิ์ Administrator (แสดงหน้าต่าง UAC)"""
    if getattr(sys, "frozen", False):
        exe, params = sys.executable, subprocess.list2cmdline(sys.argv[1:])
    else:
        exe = sys.executable
        params = subprocess.list2cmdline([os.path.abspath(sys.argv[0])] + sys.argv[1:])
    ret = ctypes.windll.shell32.ShellExecuteW(None, "runas", exe, params, None, 1)
    if ret <= 32:  # ผู้ใช้กด "No" ที่ UAC หรือเกิดข้อผิดพลาด
        ctypes.windll.user32.MessageBoxW(
            None, "โปรแกรมต้องการสิทธิ์ Administrator เพื่อล้างไฟล์ระบบ", APP_NAME, 0x10)


def ensure_single_instance():
    h = ctypes.windll.kernel32.CreateMutexW(None, False, "Global\\WinCleaner_Mutex")
    if ctypes.windll.kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        ctypes.windll.user32.MessageBoxW(None, "โปรแกรมกำลังทำงานอยู่แล้ว (ดูที่ System Tray)", APP_NAME, 0x40)
        sys.exit(0)
    return h


# ----------------------------------------------------------------------------
# 2) Config
# ----------------------------------------------------------------------------
DEFAULT_CONFIG = {
    "auto_clean": False,
    "threshold_gb": 10,
    "close_to_tray": True,
    "reduce_motion": False,
    "selected": {"user_temp": True, "win_temp": True, "prefetch": True,
                 "recycle": True, "browser": True, "downloads": False},
}


def load_config() -> dict:
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        sel = data.pop("selected", {})
        cfg.update(data)
        cfg["selected"].update(sel)
    except (OSError, ValueError):
        pass
    return cfg


def save_config(cfg: dict) -> None:
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
    except OSError:
        pass


# ----------------------------------------------------------------------------
# 3) Scanner / Cleaner
# ----------------------------------------------------------------------------
def fmt_size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.2f} {unit}"
        n /= 1024


def walk_files(root, cancel=None):
    """เดินไล่ไฟล์ทั้งหมดใต้ root; ข้ามสิ่งที่เข้าไม่ได้ และข้ามโฟลเดอร์ของโปรแกรมเอง (_MEI)"""
    own = getattr(sys, "_MEIPASS", None)
    stack = [str(root)]
    while stack:
        if cancel is not None and cancel.is_set():
            return
        d = stack.pop()
        try:
            it = os.scandir(d)
        except (PermissionError, OSError):
            continue
        with it:
            for e in it:
                if cancel is not None and cancel.is_set():
                    return
                try:
                    if e.is_symlink():
                        continue
                    if e.is_dir(follow_symlinks=False):
                        if e.name.startswith("_MEI") or (own and os.path.normcase(e.path) == os.path.normcase(own)):
                            continue
                        stack.append(e.path)
                    else:
                        yield e.path, e.stat(follow_symlinks=False).st_size
                except (PermissionError, OSError):
                    continue


def scan_dirs(dirs, cancel=None):
    items = []
    for d in dirs:
        if os.path.isdir(d):
            items.extend(walk_files(d, cancel))
    return items


def browser_cache_dirs():
    local = os.environ.get("LOCALAPPDATA", "")
    bases = [os.path.join(local, "Google", "Chrome", "User Data"),
             os.path.join(local, "Microsoft", "Edge", "User Data")]
    subs = ("Cache", "Code Cache", "GPUCache", os.path.join("Service Worker", "CacheStorage"))
    out = []
    for base in bases:
        if not os.path.isdir(base):
            continue
        try:
            profiles = [p for p in os.listdir(base) if p == "Default" or p.startswith("Profile ")]
        except OSError:
            continue
        for p in profiles:
            for s in subs:
                out.append(os.path.join(base, p, s))
    return out


def old_downloads():
    d = Path.home() / "Downloads"
    limit = time.time() - OLD_FILE_DAYS * 86400
    items = []
    try:
        with os.scandir(d) as it:
            for e in it:
                try:
                    if (e.is_file(follow_symlinks=False)
                            and e.name.lower().endswith((".exe", ".msi", ".zip"))):
                        st = e.stat()
                        if st.st_mtime < limit:
                            items.append((e.path, st.st_size))
                except OSError:
                    continue
    except OSError:
        pass
    return items


# --- Recycle Bin (Shell API) ---
class SHQUERYRBINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("i64Size", ctypes.c_longlong),
                ("i64NumItems", ctypes.c_longlong)]


def recycle_bin_size() -> int:
    info = SHQUERYRBINFO()
    info.cbSize = ctypes.sizeof(SHQUERYRBINFO)
    try:
        if ctypes.windll.shell32.SHQueryRecycleBinW(None, ctypes.byref(info)) == 0:
            return int(info.i64Size)
    except Exception:
        pass
    return 0


def empty_recycle_bin() -> bool:
    # NOCONFIRMATION | NOPROGRESSUI | NOSOUND
    try:
        return ctypes.windll.shell32.SHEmptyRecycleBinW(None, None, 0x7) == 0
    except Exception:
        return False


CATEGORIES = [
    ("user_temp", "User Temp (%TEMP%)"),
    ("win_temp",  r"Windows Temp (C:\Windows\Temp)"),
    ("prefetch",  r"Windows Prefetch (C:\Windows\Prefetch)"),
    ("recycle",   "ถังขยะ (Recycle Bin)"),
    ("browser",   "แคชเบราว์เซอร์ (Chrome + Edge)"),
    ("downloads", f"ไฟล์ติดตั้งเก่าใน Downloads (.exe .msi .zip เกิน {OLD_FILE_DAYS} วัน)"),
]


def scan_category(key, cancel=None):
    """คืน (items[(path,size)], total_bytes)"""
    if key == "user_temp":
        items = scan_dirs([tempfile.gettempdir()], cancel)
    elif key == "win_temp":
        items = scan_dirs([os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "Temp")], cancel)
    elif key == "prefetch":
        items = scan_dirs([os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "Prefetch")], cancel)
    elif key == "recycle":
        return [], recycle_bin_size()
    elif key == "browser":
        items = scan_dirs(browser_cache_dirs(), cancel)
    elif key == "downloads":
        items = old_downloads()
    else:
        items = []
    return items, sum(s for _, s in items)


def prune_empty_dirs(roots):
    for root in roots:
        for dp, _, _ in os.walk(root, topdown=False):
            if dp == root:
                continue
            try:
                os.rmdir(dp)  # ลบได้เฉพาะโฟลเดอร์ว่าง
            except OSError:
                pass


def delete_items(items):
    """ลบไฟล์ทีละไฟล์ ข้ามไฟล์ที่ถูกใช้งานอยู่ คืน (bytes_freed, skipped_count)"""
    freed = skipped = 0
    for path, size in items:
        try:
            os.remove(path)
            freed += size
        except PermissionError:
            try:  # อาจเป็นไฟล์ read-only
                os.chmod(path, 0o666)
                os.remove(path)
                freed += size
            except OSError:
                skipped += 1
        except OSError:
            skipped += 1
    return freed, skipped


def category_roots(key):
    if key == "user_temp":
        return [tempfile.gettempdir()]
    if key == "win_temp":
        return [os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "Temp")]
    if key == "browser":
        return [d for d in browser_cache_dirs() if os.path.isdir(d)]
    return []


def clean_category(key, items, total):
    if key == "recycle":
        return (total, 0) if empty_recycle_bin() else (0, 1)
    freed, skipped = delete_items(items)
    prune_empty_dirs(category_roots(key))
    return freed, skipped


# ----------------------------------------------------------------------------
# 4) Startup (Task Scheduler - รันแบบ Admin ตอนเปิดเครื่อง โดยไม่เด้ง UAC)
# ----------------------------------------------------------------------------
def _run(args):
    return subprocess.run(args, capture_output=True, text=True, creationflags=NO_WINDOW)


def startup_enabled() -> bool:
    return _run(["schtasks", "/query", "/tn", TASK_NAME]).returncode == 0


def set_startup(enable: bool) -> bool:
    if not enable:
        _run(["schtasks", "/delete", "/tn", TASK_NAME, "/f"])
        return True
    if getattr(sys, "frozen", False):
        command, args = sys.executable, "--tray"
    else:
        pyw = Path(sys.executable).with_name("pythonw.exe")
        command = str(pyw if pyw.exists() else sys.executable)
        args = subprocess.list2cmdline([os.path.abspath(sys.argv[0]), "--tray"])
    user = f"{os.environ.get('USERDOMAIN', '')}\\{os.environ.get('USERNAME', '')}"
    xml = f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <Triggers><LogonTrigger><Enabled>true</Enabled><UserId>{xml_escape(user)}</UserId></LogonTrigger></Triggers>
  <Principals><Principal id="A"><UserId>{xml_escape(user)}</UserId>
    <LogonType>InteractiveToken</LogonType><RunLevel>HighestAvailable</RunLevel></Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
  </Settings>
  <Actions Context="A"><Exec><Command>{xml_escape(command)}</Command>
    <Arguments>{xml_escape(args)}</Arguments></Exec></Actions>
</Task>"""
    tmp = Path(tempfile.gettempdir()) / "wincleaner_task.xml"
    try:
        tmp.write_text(xml, encoding="utf-16")
        ok = _run(["schtasks", "/create", "/tn", TASK_NAME, "/xml", str(tmp), "/f"]).returncode == 0
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass
    return ok


# ----------------------------------------------------------------------------
# 5) GUI
# ----------------------------------------------------------------------------
ctk.set_appearance_mode("dark")
ctk.set_default_color_theme("blue")
FONT = "Segoe UI"


def make_tray_image() -> Image.Image:
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((4, 4, 60, 60), 14, fill=(31, 106, 165, 255))
    d.rectangle((20, 22, 44, 48), fill=(255, 255, 255, 255))
    d.rectangle((17, 17, 47, 21), fill=(255, 255, 255, 255))
    d.rectangle((27, 13, 37, 17), fill=(255, 255, 255, 255))
    return img


class App(ctk.CTk):
    def __init__(self, start_hidden=False):
        super().__init__()
        self.cfg = load_config()
        self.q = queue.Queue()
        self.busy = threading.Lock()
        self.results = {}       # key -> (items, total)
        self.last_auto = 0.0
        self.quitting = False
        self.cancel_event = threading.Event()
        self.pending = None     # ผลสแกนที่รอขึ้นผิวน้ำ
        self.face = "Noto Sans Thai" if "Noto Sans Thai" in tkfont.families() else "Leelawadee UI"

        self.title(f"Windows Cleaner v{VERSION}")
        self.geometry("960x720")
        self.minsize(860, 660)
        self.protocol("WM_DELETE_WINDOW", self.on_close)

        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(0, weight=1)
        self.build_sidebar()
        self.pages = {}
        for name, build in (("Dashboard", self.build_dashboard), ("Settings", self.build_settings)):
            page = ctk.CTkFrame(self, corner_radius=0, fg_color="#14171c")
            body = ctk.CTkFrame(page, fg_color="transparent")
            body.pack(fill="both", expand=True, padx=20, pady=14)
            build(body)
            self.pages[name] = page
        self.scene = ScanScene(self, self.face, self.scene_scaling, on_cancel=self.cancel_scan,
                               on_surface=self.commit_scan, on_closed=self.scan_aborted,
                               on_review=lambda: self.show_page("Dashboard"))
        self.bind("<Escape>", lambda e: self.cancel_scan())
        self.show_page("Dashboard")

        self.start_tray()
        self.update_disk()
        self.after(100, self.poll_queue)
        threading.Thread(target=self.auto_worker, daemon=True).start()
        if start_hidden:
            self.withdraw()

    # ---------- Sidebar / หน้า ----------
    def build_sidebar(self):
        side = ctk.CTkFrame(self, width=190, corner_radius=0, fg_color="#101318")
        side.grid(row=0, column=0, sticky="ns")
        side.pack_propagate(False)
        ctk.CTkLabel(side, text="Windows Cleaner", font=(FONT, 16, "bold")).pack(pady=(22, 20))
        self.nav = {}
        for name in ("Dashboard", "Settings"):
            btn = ctk.CTkButton(side, text=name, fg_color="transparent", hover_color="#1f242c",
                                command=lambda n=name: self.show_page(n))
            btn.pack(fill="x", padx=14, pady=4)
            self.nav[name] = btn
        ctk.CTkLabel(side, text=f"v{VERSION}", text_color="gray60",
                     font=(FONT, 12)).pack(side="bottom", pady=14)

    def show_page(self, name):
        if self.scene.phase in ("dive", "explore", "rise", "return"):
            return  # กำลังสแกน ให้กดยกเลิกก่อน
        self.scene.close()
        self.scene.grid_remove()
        for key, page in self.pages.items():
            if key == name:
                page.grid(row=0, column=1, sticky="nsew")
            else:
                page.grid_remove()
            self.nav[key].configure(fg_color="#1f242c" if key == name else "transparent")

    # ---------- Dashboard ----------
    def build_dashboard(self, tab):
        card = self.disk_card = ctk.CTkFrame(tab, corner_radius=12)
        card.pack(fill="x", pady=(4, 10))
        self.disk_title = ctk.CTkLabel(card, text=f"ไดรฟ์ {DRIVE[:2]}", font=(FONT, 16, "bold"))
        self.disk_title.pack(anchor="w", padx=16, pady=(12, 0))
        self.disk_bar = ctk.CTkProgressBar(card, height=16)
        self.disk_bar.pack(fill="x", padx=16, pady=8)
        self.disk_lbl = ctk.CTkLabel(card, text="", font=(FONT, 13))
        self.disk_lbl.pack(anchor="w", padx=16, pady=(0, 12))

        box = self.cat_box = ctk.CTkFrame(tab, corner_radius=12)
        box.pack(fill="x", pady=(0, 10))
        self.vars, self.size_lbls, self.checks = {}, {}, {}
        for key, label in CATEGORIES:
            row = ctk.CTkFrame(box, fg_color="transparent")
            row.pack(fill="x", padx=12, pady=5)
            var = ctk.BooleanVar(value=self.cfg["selected"].get(key, True))
            self.vars[key] = var
            chk = ctk.CTkCheckBox(row, text=label, variable=var, font=(FONT, 13),
                                  command=self.save_selection)
            chk.pack(side="left")
            self.checks[key] = chk
            lbl = ctk.CTkLabel(row, text="-", font=(FONT, 13, "bold"), text_color="#4aa3ff")
            lbl.pack(side="right", padx=6)
            self.size_lbls[key] = lbl

        self.total_lbl = ctk.CTkLabel(tab, text="รวมที่เลือก: -", font=(FONT, 15, "bold"))
        self.total_lbl.pack(anchor="e", padx=14)

        btns = ctk.CTkFrame(tab, fg_color="transparent")
        btns.pack(fill="x", pady=8)
        self.scan_btn = ctk.CTkButton(btns, text="🔍 สแกนหาขยะ (Scan)", height=40, font=(FONT, 14, "bold"),
                                      command=self.start_scan)
        self.scan_btn.pack(side="left", expand=True, fill="x", padx=(0, 6))
        self.clean_btn = ctk.CTkButton(btns, text="🧹 ล้างขยะที่เลือก (Clean Now)", height=40,
                                       font=(FONT, 14, "bold"), fg_color="#c0392b", hover_color="#992d22",
                                       command=self.start_clean)
        self.clean_btn.pack(side="left", expand=True, fill="x", padx=(6, 0))

        self.progress = ctk.CTkProgressBar(tab, height=14)
        self.progress.set(0)
        self.progress.pack(fill="x", pady=(4, 6))
        self.log = ctk.CTkTextbox(tab, height=120, font=("Consolas", 12), state="disabled")
        self.log.pack(fill="both", expand=True)

    # ---------- Settings ----------
    def build_settings(self, tab):
        self.auto_var = ctk.BooleanVar(value=self.cfg["auto_clean"])
        ctk.CTkSwitch(tab, text="ล้างขยะอัตโนมัติเมื่อพื้นที่ไดรฟ์ C: เหลือน้อยกว่าเกณฑ์",
                      variable=self.auto_var, font=(FONT, 14), command=self.save_settings
                      ).pack(anchor="w", padx=16, pady=(18, 6))

        row = ctk.CTkFrame(tab, fg_color="transparent")
        row.pack(anchor="w", padx=16, pady=4)
        ctk.CTkLabel(row, text="เกณฑ์พื้นที่ว่าง (GB):", font=(FONT, 13)).pack(side="left")
        self.thr_var = ctk.StringVar(value=str(self.cfg["threshold_gb"]))
        ent = ctk.CTkEntry(row, width=70, textvariable=self.thr_var)
        ent.pack(side="left", padx=8)
        ent.bind("<FocusOut>", lambda e: self.save_settings())
        ent.bind("<Return>", lambda e: self.save_settings())

        ctk.CTkLabel(tab,
                     text="* ล้างอัตโนมัติจะใช้หมวดหมู่ที่ติ๊กไว้ในหน้า Dashboard (ค่าเริ่มต้นไม่รวม Downloads)",
                     font=(FONT, 12), text_color="gray70").pack(anchor="w", padx=16, pady=(0, 14))

        self.tray_var = ctk.BooleanVar(value=self.cfg["close_to_tray"])
        ctk.CTkSwitch(tab, text="กดปิด (X) แล้วย่อไปซ่อนที่ System Tray",
                      variable=self.tray_var, font=(FONT, 14), command=self.save_settings
                      ).pack(anchor="w", padx=16, pady=6)

        self.startup_var = ctk.BooleanVar(value=startup_enabled())
        ctk.CTkSwitch(tab, text="เปิดโปรแกรมพร้อมเปิดเครื่อง (Startup, ซ่อนที่ Tray)",
                      variable=self.startup_var, font=(FONT, 14), command=self.toggle_startup
                      ).pack(anchor="w", padx=16, pady=6)

        self.motion_var = ctk.BooleanVar(value=self.cfg["reduce_motion"])
        ctk.CTkSwitch(tab, text="ลดการเคลื่อนไหว (ใช้การไล่สีแทนอนิเมชันดำน้ำ)",
                      variable=self.motion_var, font=(FONT, 14), command=self.save_settings
                      ).pack(anchor="w", padx=16, pady=6)

        ctk.CTkButton(tab, text="ย่อไปซ่อนที่ System Tray ตอนนี้", command=self.hide_window
                      ).pack(anchor="w", padx=16, pady=18)

    def save_selection(self):
        self.cfg["selected"] = {k: v.get() for k, v in self.vars.items()}
        save_config(self.cfg)
        self.update_total()

    def save_settings(self):
        try:
            self.cfg["threshold_gb"] = max(1, float(self.thr_var.get().replace(",", ".")))
        except ValueError:
            self.thr_var.set(str(self.cfg["threshold_gb"]))
        self.cfg["auto_clean"] = self.auto_var.get()
        self.cfg["close_to_tray"] = self.tray_var.get()
        self.cfg["reduce_motion"] = self.motion_var.get()
        save_config(self.cfg)

    def toggle_startup(self):
        want = self.startup_var.get()
        if not set_startup(want):
            messagebox.showerror(APP_NAME, "ตั้งค่า Startup ไม่สำเร็จ (ต้องรันด้วยสิทธิ์ Administrator)")
        self.startup_var.set(startup_enabled())

    # ---------- Disk ----------
    def update_disk(self):
        try:
            u = shutil.disk_usage(DRIVE)
            self.disk_bar.set(u.used / u.total)
            self.disk_lbl.configure(
                text=f"ใช้ไป {fmt_size(u.used)}   |   ว่าง {fmt_size(u.free)}   |   ทั้งหมด {fmt_size(u.total)}")
        except OSError:
            pass
        self.after(2000, self.update_disk)

    # ---------- Log / queue ----------
    def log_msg(self, text):
        self.log.configure(state="normal")
        self.log.insert("end", f"[{time.strftime('%H:%M:%S')}] {text}\n")
        self.log.see("end")
        self.log.configure(state="disabled")

    def poll_queue(self):
        try:
            while True:
                msg = self.q.get_nowait()
                kind = msg[0]
                if kind == "log":
                    self.log_msg(msg[1])
                elif kind == "size":
                    self.size_lbls[msg[1]].configure(text=fmt_size(msg[2]))
                    self.update_total()
                elif kind == "progress":
                    self.progress.set(msg[1])
                elif kind == "busy":
                    st = "disabled" if msg[1] else "normal"
                    self.scan_btn.configure(state=st)
                    self.clean_btn.configure(state=st)
                elif kind == "scan_progress":
                    if msg[1] is self.cancel_event and not msg[1].is_set():
                        self.scene.set_progress(*msg[2:])
                elif kind == "scan_done":
                    if msg[1] is self.cancel_event and not msg[1].is_set():
                        self.on_scan_done(msg[2])
                elif kind == "scan_error":
                    if msg[1] is self.cancel_event and not msg[1].is_set():
                        msg[1].set()
                        self.scene.abort(f"สแกนไม่สำเร็จ: {msg[2]}")
                elif kind == "show":
                    self.show_window()
                elif kind == "clean_now":
                    self.show_window()
                    if self.scene.phase in (None, "result"):
                        self.show_page("Dashboard")
                        self.start_clean(confirm=False)
                elif kind == "exit":
                    self.quit_app()
                    return
        except queue.Empty:
            pass
        self.after(100, self.poll_queue)

    def update_total(self):
        total = sum(self.results[k][1] for k, v in self.vars.items() if v.get() and k in self.results)
        self.total_lbl.configure(text=f"รวมที่เลือก: {fmt_size(total)}")

    def selected_keys(self):
        return [k for k, v in self.vars.items() if v.get()]

    # ---------- Scan / Clean ----------
    def start_scan(self):
        if not self.busy.acquire(blocking=False):
            return
        self.cancel_event = threading.Event()
        self.pending = None
        land = self.land_snapshot()
        for page in self.pages.values():
            page.grid_remove()
        self.nav["Settings"].configure(state="disabled")
        self.scene.grid(row=0, column=1, sticky="nsew")
        self.update_idletasks()
        self.scene.start(land, self.cfg["reduce_motion"] or windows_reduce_motion())
        threading.Thread(target=self._scan_job, args=(self.cancel_event,), daemon=True).start()

    def _scan_job(self, cancel):
        try:
            self.q.put(("busy", True))
            self.q.put(("log", "เริ่มสแกน..."))
            results, found, n = {}, 0, len(CATEGORIES)
            for i, (key, label) in enumerate(CATEGORIES):
                self.q.put(("scan_progress", cancel, i, n, label, found))
                res = scan_category(key, cancel)
                if cancel.is_set():
                    return
                results[key] = res
                found += len(res[0])
                self.q.put(("log", f"{label}: {fmt_size(res[1])} ({len(res[0])} ไฟล์)"))
            self.q.put(("scan_progress", cancel, n, n, "เสร็จแล้ว", found))
            self.q.put(("scan_done", cancel, results))
        except Exception as e:  # ป้องกันโปรแกรมเด้งปิด
            self.q.put(("log", f"เกิดข้อผิดพลาด: {e}"))
            self.q.put(("scan_error", cancel, str(e)))
        finally:
            self.q.put(("busy", False))
            self.busy.release()

    def on_scan_done(self, results):
        self.pending = results
        total = sum(results[k][1] for k in self.selected_keys() if k in results)
        self.scene.finish("พบพื้นที่ที่เลือกคืนได้", fmt_size(total), "ยังไม่มีไฟล์ใดถูกลบ")

    def commit_scan(self):
        """เรียกตอนเริ่มขึ้นผิวน้ำ: รับผลสแกนเข้าหน้า Dashboard"""
        self.results = self.pending or {}
        for key, (_, size) in self.results.items():
            self.size_lbls[key].configure(text=fmt_size(size))
        self.update_total()
        self.progress.set(1)
        self.nav["Settings"].configure(state="normal")
        self.log_msg("สแกนเสร็จสิ้น")

    def cancel_scan(self):
        if self.scene.phase in ("dive", "explore"):
            self.cancel_event.set()
            self.scene.abort("ยกเลิกการสแกนแล้ว")

    def scan_aborted(self, message):
        self.nav["Settings"].configure(state="normal")
        self.show_page("Dashboard")
        self.log_msg(message)

    def scene_scaling(self):
        return ctk.ScalingTracker.get_widget_scaling(self)

    def land_snapshot(self):
        """ตำแหน่งจริงของ Dashboard เพื่อให้ฉากเลื่อนต่อเนื่องตอนเริ่มดำ"""
        page = self.pages["Dashboard"]
        if not page.winfo_ismapped():
            return []
        ox, oy = page.winfo_rootx(), page.winfo_rooty()

        def box(w):
            x, y = w.winfo_rootx() - ox, w.winfo_rooty() - oy
            return x, y, x + w.winfo_width(), y + w.winfo_height()

        items = [("rect", *box(self.disk_card), "#2b2b2b"), ("rect", *box(self.cat_box), "#2b2b2b")]
        x0, y0, x1, y1 = box(self.disk_title)
        items.append(("text", x0, (y0 + y1) / 2, self.disk_title.cget("text"), "white", 16, "bold"))
        x0, y0, x1, y1 = box(self.disk_bar)
        items.append(("rect", x0, y0 + 4, x0 + (x1 - x0) * self.disk_bar.get(), y1 - 4, "#1f6aa5"))
        for key, label in CATEGORIES:
            x0, y0, x1, y1 = box(self.checks[key])
            items.append(("text", x0 + 34, (y0 + y1) / 2, label, "#dce4ee", 13, "normal"))
        for widget, color in ((self.scan_btn, "#1f6aa5"), (self.clean_btn, "#c0392b"),
                              (self.progress, "#4a4d50"), (self.log, "#1d1e1e")):
            items.append(("rect", *box(widget), color))
        return items

    def start_clean(self, confirm=True):
        keys = self.selected_keys()
        if not keys:
            messagebox.showinfo(APP_NAME, "กรุณาเลือกหมวดหมู่อย่างน้อย 1 รายการ")
            return
        if confirm and not messagebox.askyesno(
                APP_NAME, "ต้องการลบไฟล์ในหมวดหมู่ที่เลือกใช่หรือไม่?\n(การลบไม่สามารถย้อนกลับได้)"):
            return
        if not self.busy.acquire(blocking=False):
            return
        threading.Thread(target=self._clean_job, args=(keys, False), daemon=True).start()

    def _clean_job(self, keys, auto):
        """ต้องเรียกหลัง acquire self.busy แล้ว"""
        try:
            self.q.put(("busy", True))
            self.q.put(("progress", 0))
            self.q.put(("log", ("[อัตโนมัติ] " if auto else "") + "เริ่มล้างขยะ..."))
            total_freed = total_skipped = 0
            for i, key in enumerate(keys):
                label = dict(CATEGORIES)[key]
                # ล้างเอง: ใช้รายการที่ผู้ใช้เพิ่งตรวจ / ล้างอัตโนมัติ: สแกนใหม่เสมอ
                items, total = (None if auto else self.results.get(key)) or scan_category(key)
                freed, skipped = clean_category(key, items, total)
                total_freed += freed
                total_skipped += skipped
                self.results.pop(key, None)  # ครั้งหน้าต้องสแกนใหม่
                self.q.put(("size", key, 0))
                self.q.put(("progress", (i + 1) / len(keys)))
                self.q.put(("log", f"{label}: ล้าง {fmt_size(freed)}" + (f" (ข้าม {skipped} ไฟล์ที่ใช้งานอยู่)" if skipped else "")))
            summary = f"เสร็จสิ้น! ได้พื้นที่คืน {fmt_size(total_freed)}"
            self.q.put(("log", summary))
            if auto and self.icon:
                try:
                    self.icon.notify(summary, "Windows Cleaner")
                except Exception:
                    pass
        except Exception as e:  # ป้องกันโปรแกรมเด้งปิด
            self.q.put(("log", f"เกิดข้อผิดพลาด: {e}"))
        finally:
            self.q.put(("busy", False))
            self.busy.release()

    # ---------- Auto clean ----------
    def auto_worker(self):
        while not self.quitting:
            time.sleep(AUTO_CHECK_SECONDS)
            try:
                if not self.cfg["auto_clean"]:
                    continue
                if time.time() - self.last_auto < AUTO_COOLDOWN_SECONDS:
                    continue
                free_gb = shutil.disk_usage(DRIVE).free / 1024 ** 3
                if free_gb >= float(self.cfg["threshold_gb"]):
                    continue
                keys = [k for k, v in self.cfg["selected"].items() if v]
                if keys and self.busy.acquire(blocking=False):
                    self.last_auto = time.time()
                    self._clean_job(keys, True)
            except Exception:
                pass

    # ---------- Tray ----------
    def start_tray(self):
        menu = pystray.Menu(
            pystray.MenuItem("เปิดหน้าต่าง", lambda: self.q.put(("show",)), default=True),
            pystray.MenuItem("ล้างขยะที่เลือกทันที", lambda: self.q.put(("clean_now",))),
            pystray.MenuItem("ออกจากโปรแกรม", lambda: self.q.put(("exit",))),
        )
        self.icon = pystray.Icon(APP_NAME, make_tray_image(), "Windows Cleaner", menu)
        self.icon.run_detached()

    def hide_window(self):
        self.withdraw()

    def show_window(self):
        self.deiconify()
        self.lift()
        self.focus_force()

    def on_close(self):
        if self.cfg["close_to_tray"]:
            self.hide_window()
        else:
            self.quit_app()

    def quit_app(self):
        self.quitting = True
        self.cancel_event.set()
        self.scene.close()
        try:
            self.icon.stop()
        except Exception:
            pass
        self.destroy()


# ----------------------------------------------------------------------------
if __name__ == "__main__":
    if os.name != "nt":
        sys.exit("โปรแกรมนี้ใช้ได้เฉพาะ Windows")
    if not is_admin():
        relaunch_as_admin()
        sys.exit(0)
    _mutex = ensure_single_instance()
    App(start_hidden="--tray" in sys.argv).mainloop()
