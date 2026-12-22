# -*- coding: utf-8 -*-
"""
ฉากสแกน "ดำลง -> สำรวจ -> ขึ้นผิวน้ำ" (งานแสดงผลล้วน ไม่แตะไฟล์ใดๆ)
"""
import ctypes
import math
import random
import time
import tkinter as tk

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageTk

BG = "#14171c"
ACCENT = "#2f8cff"
MID = "#0d3b66"
DEEP = "#04121f"
SHALLOW = "#2b86c5"
SKY_TOP = "#eef9ff"
SKY_LOW = "#bfe5fb"
INK = "#0b2a45"

DIVE_SEC = 1.0
RISE_SEC = 1.2
PAUSE_SEC = 0.35
REVEAL_SEC = 0.4
RETURN_SEC = 0.5


def rgb(c):
    return tuple(int(c[i:i + 2], 16) for i in (1, 3, 5))


def mix(a, b, t):
    t = max(0.0, min(1.0, t))
    return "#%02x%02x%02x" % tuple(round(x + (y - x) * t) for x, y in zip(rgb(a), rgb(b)))


def ease_in_out(t):
    return 4 * t * t * t if t < .5 else 1 - (-2 * t + 2) ** 3 / 2


def ease_out(t):
    return 1 - (1 - t) ** 3


def windows_reduce_motion() -> bool:
    """True ถ้าผู้ใช้ปิด 'Animation effects' ใน Windows"""
    value = ctypes.c_int(1)
    try:
        ctypes.windll.user32.SystemParametersInfoW(0x1042, 0, ctypes.byref(value), 0)
    except Exception:
        return False
    return not value.value


# ---------------------------------------------------------------- ภาพที่เรนเดอร์ล่วงหน้า
def gradient(w, h, stops):
    col = Image.new("RGB", (1, h))
    for y in range(h):
        for (y0, c0), (y1, c1) in zip(stops, stops[1:]):
            if y0 <= y <= y1:
                col.putpixel((0, y), rgb(mix(c0, c1, (y - y0) / max(1, y1 - y0))))
                break
    return col.resize((w, h))


def light_layer(w, h, surface_y):
    layer = Image.new("L", (w, h), 0)
    d = ImageDraw.Draw(layer)
    for cx, spread, alpha in ((.22, .10, 46), (.48, .16, 60), (.74, .08, 38)):
        x = int(w * cx)
        d.polygon([(x - w * .03, surface_y), (x + w * .03, surface_y),
                   (x + w * spread, surface_y + h * .22), (x - w * spread * .4, surface_y + h * .22)], fill=alpha)
    layer = layer.filter(ImageFilter.GaussianBlur(w * .025))
    ramp = Image.new("L", (1, h), 0)  # จางลงตามความลึก
    for y in range(surface_y, min(h, surface_y + int(h * .23))):
        ramp.putpixel((0, y), int(255 * (1 - (y - surface_y) / (h * .23))))
    return ImageChops.multiply(layer, ramp.resize((w, h)))


def water_image(w, h, above_top, above_low):
    """ภาพสูง 3 จอ: เหนือน้ำ / ผิวน้ำถึงน้ำกลาง / น้ำลึก"""
    img = gradient(w, h * 3, [(0, above_top), (h - 1, above_low), (h, SHALLOW),
                              (2 * h, MID), (3 * h - 1, DEEP)])
    img.paste(Image.new("RGB", img.size, "#bfe9ff"), (0, 0), light_layer(w, h * 3, h))
    d = ImageDraw.Draw(img)
    wave = [(x, h * 1.015 + math.sin(x / w * math.tau * 2.5) * h * .008) for x in range(0, w + 8, 8)]
    d.line(wave, fill=rgb("#e6f7ff"), width=max(2, h // 240))
    return img


def bubble_sprite(r):
    r, s = max(2, r), 4
    img = Image.new("RGBA", (r * 2 * s, r * 2 * s))
    d = ImageDraw.Draw(img)
    d.ellipse((s, s, r * 2 * s - s, r * 2 * s - s), outline=(190, 230, 255, 120), width=s,
              fill=(150, 210, 255, 28))
    d.ellipse((r * s * .55, r * s * .45, r * s * .9, r * s * .8), fill=(235, 250, 255, 150))
    return img.resize((r * 2, r * 2), Image.LANCZOS)


def ring_sprite(size, phase):
    s = 3
    n = size * s
    img = Image.new("RGBA", (n, n))
    d = ImageDraw.Draw(img)
    r = n * (.34 + .07 * phase)
    c = n / 2
    for extra, alpha in ((n * .065, 18), (n * .035, 34)):
        d.ellipse((c - r - extra, c - r - extra, c + r + extra, c + r + extra), fill=(90, 180, 255, alpha))
    d.ellipse((c - r, c - r, c + r, c + r), fill=(8, 40, 70, 170),
              outline=(150, 215, 255, 230), width=s * 3)
    return img.resize((size, size), Image.LANCZOS)


def pill(w, h, fill, outline):
    s = 3
    img = Image.new("RGBA", (w * s, h * s))
    ImageDraw.Draw(img).rounded_rectangle((s, s, w * s - s, h * s - s), h * s // 2,
                                          fill=fill, outline=outline, width=s)
    return img.resize((w, h), Image.LANCZOS)


# ---------------------------------------------------------------- ฉาก
class ScanScene(tk.Canvas):
    """
    phase: None, dive, explore, rise, pause, reveal, result, return
    on_cancel()      ผู้ใช้กดยกเลิก
    on_surface()     สแกนเสร็จและเริ่มขึ้นผิวน้ำ (ยกเลิกไม่ได้แล้ว)
    on_closed(msg)   ฉากกลับถึง Dashboard หลังยกเลิก/ผิดพลาด
    on_review()      กดปุ่ม "ตรวจสอบรายการ"
    """

    def __init__(self, master, face, scaling, on_cancel, on_surface, on_closed, on_review):
        super().__init__(master, highlightthickness=0, bd=0, bg=BG)
        self.face, self.scaling = face, scaling
        self.on_cancel, self.on_surface = on_cancel, on_surface
        self.on_closed, self.on_review = on_closed, on_review
        self.phase = None
        self.cache = {}
        self.cw = self.ch = 0
        self.s = 1.0
        self.job = None
        self.bind("<Configure>", self._resized)
        self.tag_bind("cancel", "<Button-1>", lambda e: self.on_cancel())
        self.tag_bind("review", "<Button-1>", lambda e: self.on_review())

    def font(self, px, weight="normal"):
        return (self.face, -int(px * self.s), weight)

    # ---------- คำสั่งจากแอป ----------
    def start(self, land, reduce):
        """land = รายการวาดเงาของ Dashboard: ('rect', x0,y0,x1,y1,color) / ('text', x,y,text,color,px,weight)"""
        self.close()
        self.reduce = reduce
        self.s = self.scaling()
        self.cw, self.ch = max(100, self.winfo_width()), max(100, self.winfo_height())
        self._build_images()
        self.cam = 0.0
        self.progress = (0, 1, "กำลังเตรียม", 0)
        self.result = None
        self.configure(bg=BG)
        self.bg_item = None
        if not reduce:
            self.bg_item = self.create_image(0, 0, anchor="nw", image=self.cache["dive"])
            for item in land:
                if item[0] == "rect":
                    self.create_rectangle(*item[1:5], fill=item[5], width=0, tags="land")
                else:
                    _, x, y, text, color, px, weight = item
                    self.create_text(x, y, text=text, anchor="w", fill=color,
                                     font=self.font(px, weight), tags="land")
        self.bubbles = []
        self._enter("dive")
        self.last = time.perf_counter()
        self._tick()

    def set_progress(self, done, total, label, found):
        self.progress = (done, total, label, found)

    def finish(self, headline, amount, note):
        self.result = (headline, amount, note)

    def abort(self, message):
        """ออกจากฉากอย่างนุ่มนวล (ยกเลิก/ผิดพลาด)"""
        if self.phase not in ("dive", "explore"):
            return
        self.message = message
        self.return_from = self.cam
        self.delete("hud", "bubble")
        self._enter("return")

    def close(self):
        if self.job is not None:
            self.after_cancel(self.job)
            self.job = None
        self.phase = None
        self.delete("all")

    # ---------- ภายใน ----------
    def _build_images(self):
        w, h, s = self.cw, self.ch, self.s
        if self.cache.get("size") == (w, h, s):
            return
        self.cache = {
            "size": (w, h, s),
            "dive": ImageTk.PhotoImage(water_image(w, h, BG, BG)),
            "rise": ImageTk.PhotoImage(water_image(w, h, SKY_TOP, SKY_LOW)),
            "bubbles": [ImageTk.PhotoImage(bubble_sprite(int(r * s))) for r in (4, 6, 9, 13, 18)],
            "rings": [ImageTk.PhotoImage(ring_sprite(int(270 * s), i / 29)) for i in range(30)],
            "cancel": ImageTk.PhotoImage(pill(int(190 * s), int(42 * s),
                                              (255, 255, 255, 22), (200, 232, 255, 170))),
            "review": ImageTk.PhotoImage(pill(int(220 * s), int(46 * s),
                                              (*rgb(ACCENT), 255), (*rgb(ACCENT), 255))),
        }

    def _resized(self, event):
        if self.phase is None or (event.width, event.height) == (self.cw, self.ch):
            return
        self.cw, self.ch = max(100, event.width), max(100, event.height)
        self._build_images()
        self.delete("land")
        if self.phase in ("dive", "explore", "return"):
            image, cam = "dive", 2 * self.ch
        else:
            image, cam = "rise", 0
        if self.bg_item is not None:
            self.itemconfigure(self.bg_item, image=self.cache[image])
            self._set_cam(cam)
        if self.phase == "explore":
            self.delete("hud", "bubble")
            self._build_hud()
        elif self.phase in ("pause", "reveal", "result"):
            self.delete("res", "review")
            self._build_result()
            self._enter("reveal")
            if self.job is None:
                self._tick()

    def _enter(self, phase):
        self.phase = phase
        self.t0 = time.perf_counter()

    def _set_cam(self, cam):
        if self.bg_item is None:
            return
        self.move("land", 0, self.cam - cam)
        self.cam = cam
        self.coords(self.bg_item, 0, -cam)

    def _build_hud(self):
        w, h, s = self.cw, self.ch, self.s
        cx, cy = w / 2, h * .42
        self.ring = self.create_image(cx, cy, image=self.cache["rings"][0], tags="hud")
        self.pct = self.create_text(cx, cy - 8 * s, fill="white", font=self.font(34, "bold"), tags="hud")
        self.found = self.create_text(cx, cy + 34 * s, fill="#b9dcf7", font=self.font(13), tags="hud")
        self.cat = self.create_text(cx, cy + 178 * s, fill="white", font=self.font(16), tags="hud",
                                    width=w - 80 * s, justify="center")
        by = h - 62 * s
        self.create_image(cx, by, image=self.cache["cancel"], tags=("hud", "cancel"))
        self.create_text(cx, by, text="ยกเลิก (Esc)", fill="white", font=self.font(14),
                         tags=("hud", "cancel"))
        self.bubbles = []
        if not self.reduce:
            for _ in range(22):
                k = random.randrange(5)
                x, y = random.uniform(0, w), random.uniform(0, h * 1.2)
                item = self.create_image(x, y, image=self.cache["bubbles"][k], tags="bubble")
                self.bubbles.append([item, x, y, (16 + k * 9) * s, random.uniform(0, 6)])
            self.tag_raise("hud")

    def _update_hud(self, t, dt):
        done, total, label, found = self.progress
        breath = .5 if self.reduce else (1 - math.cos(t * math.tau / 5.0)) / 2
        self.itemconfigure(self.ring, image=self.cache["rings"][int(breath * 29)])
        self.itemconfigure(self.pct, text=f"{done * 100 // total}%")
        self.itemconfigure(self.found, text=f"ตรวจแล้ว {done}/{total} หมวด · พบ {found:,} ไฟล์")
        self.itemconfigure(self.cat, text=f"กำลังตรวจ: {label}")
        for b in self.bubbles:
            item, x, y, speed, phase = b
            y -= speed * dt
            if y < -30:
                y = self.ch + 30
            b[2] = y
            self.coords(item, x + math.sin(t * .8 + phase) * 6 * self.s, y)

    def _build_result(self):
        w, h = self.cw, self.ch
        cx = w / 2
        headline, amount, note = self.result
        self.texts = []  # (item, สี, y)
        for y, text, px, weight, color in ((.36, "สแกนเสร็จแล้ว", 30, "bold", INK),
                                           (.45, headline, 16, "normal", INK),
                                           (.55, amount, 52, "bold", "#0a5fb4"),
                                           (.65, note, 13, "normal", "#35607f")):
            item = self.create_text(cx, h * y, text=text, font=self.font(px, weight),
                                    tags="res", state="hidden")
            self.texts.append((item, color, h * y))
        by = h * .76
        self.create_image(cx, by, image=self.cache["review"], tags="review", state="hidden")
        self.create_text(cx, by, text="ตรวจสอบรายการ", fill="white", font=self.font(15, "bold"),
                         tags="review", state="hidden")

    def _tick(self):
        self.job = None
        now = time.perf_counter()
        dt, self.last = now - self.last, now
        t = now - self.t0
        h, reduce = self.ch, self.reduce
        if self.phase == "dive":
            p = min(1, t / DIVE_SEC)
            if reduce:
                self.configure(bg=mix(BG, MID, p))
            else:
                self._set_cam(2 * h * ease_in_out(p))
            if p >= 1:
                self.delete("land")
                self._build_hud()
                self._enter("explore")
        elif self.phase == "explore":
            self._update_hud(t, dt)
            if self.result is not None:
                self.delete("hud", "bubble")
                if self.bg_item is not None:
                    self.itemconfigure(self.bg_item, image=self.cache["rise"])
                self._enter("rise")
                self.on_surface()
        elif self.phase == "rise":
            p = min(1, t / RISE_SEC)
            if reduce:
                self.configure(bg=mix(MID, SKY_LOW, p))
            else:
                self._set_cam(2 * h * (1 - ease_out(p)))
            if p >= 1:
                self._build_result()
                self._enter("pause")
        elif self.phase == "pause" and t >= PAUSE_SEC:
            self._enter("reveal")
        elif self.phase == "reveal":
            p = min(1, t / REVEAL_SEC)
            lift = 0 if reduce else (1 - ease_out(p)) * 10 * self.s
            for item, color, y in self.texts:
                self.coords(item, self.cw / 2, y + lift)
                self.itemconfigure(item, state="normal", fill=mix(SKY_LOW, color, p))
            if p >= 1:
                self.itemconfigure("review", state="normal")
                self.phase = "result"
                return  # ภาพนิ่งแล้ว หยุดวงรอบ
        elif self.phase == "return":
            p = min(1, t / RETURN_SEC)
            if reduce or self.bg_item is None:
                self.configure(bg=mix(MID, BG, p))
            else:
                self._set_cam(self.return_from * (1 - ease_out(p)))
            if p >= 1:
                message = self.message
                self.close()
                self.on_closed(message)
                return
        self.job = self.after(10, self._tick)
