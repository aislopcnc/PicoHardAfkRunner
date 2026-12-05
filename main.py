import tkinter as tk
from tkinter import ttk, messagebox
import threading
import time
import sys
import os
import ctypes
import cv2
import numpy as np
import mss
import random
import serial
import json
import requests
import keyboard
from enum import Enum

# ── Config ──────────────────────────────────────────────────────────
CURRENT_VERSION = "1.3.4"

if getattr(sys, 'frozen', False):
    SCRIPT_DIR = os.path.dirname(sys.executable)
else:
    SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))

TEMPLATE_DIR = os.path.join(SCRIPT_DIR, "templates")
CONFIG_FILE = os.path.join(SCRIPT_DIR, "config.json")

CONFIDENCE = 0.80
SCAN_FPS = 3.0
AFK_PULSE_MIN = 3.0
AFK_PULSE_MAX = 8.0
GRACE_PERIOD = 15.0
STUCK_TIMEOUT = 180
MATCH_LEAVE_AFTER = 8 * 60
LEAVE_ATTEMPT_INTERVAL = 15.0

try:
    ctypes.windll.user32.SetProcessDPIAware()
except Exception:
    pass

class State(Enum):
    UNKNOWN = 0
    LOBBY = 1
    QUEUEING = 2
    IN_MATCH = 3
    RESULTS = 4
    ERROR = 5


class FortniteBot(threading.Thread):
    def __init__(self, app, webhook_url, ping_on_error, com_port,
                 health_x, health_y, health_color,
                 map_exit_x, map_exit_y, map_exit_color,
                 hamburger_x, hamburger_y, hamburger_color,
                 leave_x, leave_y, leave_color,
                 claim_x, claim_y, claim_color):
        super().__init__()
        self.app = app
        self.webhook_url = webhook_url
        self.ping_on_error = ping_on_error
        self.com_port = com_port
        self.health_x = health_x
        self.health_y = health_y
        self.health_color = tuple(health_color)
        self.map_exit_x = map_exit_x
        self.map_exit_y = map_exit_y
        self.map_exit_color = tuple(map_exit_color)
        self.hamburger_x = hamburger_x
        self.hamburger_y = hamburger_y
        self.hamburger_color = tuple(hamburger_color)
        self.leave_x = leave_x
        self.leave_y = leave_y
        self.leave_color = tuple(leave_color)
        self.claim_x = claim_x
        self.claim_y = claim_y
        self.claim_color = tuple(claim_color)

        self.running = True
        self.games_played = 0

        self.pico = None
        self.state = State.UNKNOWN
        self.last_afk = time.time()
        self.last_click_time = 0
        self.last_in_match_time = 0
        self.last_state_change = time.time()
        self.last_recovery_time = 0
        self.match_start_time = 0
        self.last_leave_attempt = 0
        self.last_claim_time = 0
        self.templates = {}
        self.screen = None

    def log(self, msg):
        print(msg)
        self.app.ui_callback("log", msg)

    def send_discord_alert(self, message, image_bgr=None, is_error=False):
        if not self.webhook_url:
            return
        self.log(f"[*] Discord: {message}")
        ping = "@everyone " if (is_error and self.ping_on_error) else ""
        payload = {"content": f"{ping}{message}"}
        try:
            if image_bgr is not None:
                _, buffer = cv2.imencode('.jpg', image_bgr)
                files = {'file': ('screenshot.jpg', buffer.tobytes(), 'image/jpeg')}
                requests.post(self.webhook_url, data=payload, files=files, timeout=10)
            else:
                requests.post(self.webhook_url, data=payload, timeout=10)
        except Exception as e:
            self.log(f"[!] Webhook failed: {e}")

    def click_at(self, x, y, spread=6):
        before = self.pico._cursor_pos()
        self.pico.moveTo(x, y, spread=spread)
        after = self.pico._cursor_pos()
        self.log(f"  [click] cursor ({before[0]},{before[1]}) -> ({after[0]},{after[1]}) target=({x},{y})")
        time.sleep(random.uniform(0.08, 0.22))
        self.pico.mouseDown()
        time.sleep(random.uniform(0.06, 0.14))
        self.pico.mouseUp()

    def run(self):
        self.log("[*] Starting Bot Thread...")

        try:
            self.log(f"[*] Connecting to Pico on {self.com_port}...")
            self.pico = PicoHID(self.com_port)
            self.log("[*] Pico connected!")
        except Exception as e:
            self.log(f"[!] Failed to connect to Pico: {e}")
            self.send_discord_alert(f"⚠️ **Bot Failed to Start**\nCould not connect to Pico on {self.com_port}.", is_error=True)
            self.app.ui_callback("status", "Error: No Pico")
            self.app.ui_callback("enable_ui")
            return

        self.templates = self.load_templates(TEMPLATE_DIR)
        if not self.templates:
            self.log("[!] Missing templates folder or images.")
            self.send_discord_alert("⚠️ **Bot Failed to Start**\nTemplates not found.", is_error=True)
            self.app.ui_callback("status", "Error: No Templates")
            self.app.ui_callback("enable_ui")
            return

        self.screen = Screen()
        boot_frame = self.screen.grab()
        self.send_discord_alert("✅ **Bot Started**\nPico connected. Standing by.", boot_frame)
        self.app.ui_callback("status", "Running")

        while self.running:
            try:
                frame = self.screen.grab()
                prev_state = self.state

                if "error" in self.templates and self.find_template(frame, self.templates["error"]):
                    self.state = State.ERROR
                elif "results" in self.templates and self.find_template(frame, self.templates["results"]):
                    self.state = State.RESULTS
                elif "play" in self.templates and self.find_template(frame, self.templates["play"]):
                    self.state = State.LOBBY
                elif "queueing" in self.templates and self.find_template(frame, self.templates["queueing"]):
                    self.state = State.QUEUEING
                elif self.check_health_pixel(frame, self.health_x, self.health_y):
                    self.state = State.IN_MATCH
                else:
                    self.state = State.UNKNOWN

                if self.state != prev_state:
                    self.log(f"[state] {prev_state.name} -> {self.state.name}")
                    self.last_state_change = time.time()

                    if self.state == State.IN_MATCH:
                        if self.match_start_time == 0 or prev_state in (State.LOBBY, State.QUEUEING):
                            self.match_start_time = time.time()
                            self.log("[*] match timer started")
                    elif self.state in (State.LOBBY, State.RESULTS):
                        if self.match_start_time > 0:
                            self.log("[*] match timer cleared")
                            self.match_start_time = 0

                    if self.state == State.IN_MATCH:
                        self.send_discord_alert("🎮 **Match Loaded**\nBot is in-game.", frame)
                    elif self.state == State.LOBBY:
                        self.send_discord_alert("🏠 **Returned to Lobby**\nSending lobby screenshot.", frame)

                if time.time() - self.last_state_change > STUCK_TIMEOUT and self.state != State.IN_MATCH:
                    self.log("[!] STUCK DETECTED. Stopping.")
                    self.send_discord_alert(f"⚠️ **Bot Stuck!**\nStuck in `{self.state.name}` for {STUCK_TIMEOUT}s. Stopping.", frame, is_error=True)
                    self.app.ui_callback("status", "Stuck - Stopped")
                    self.running = False
                    break

                # high-priority: claim-all button anywhere outside a match
                if (self.state != State.IN_MATCH
                        and self.claim_x > 0 and self.claim_y > 0
                        and time.time() - self.last_claim_time > 1.0
                        and self.check_claim_all(frame)):
                    self.log("  [claim] Clicking Claim All")
                    self.click_at(self.claim_x, self.claim_y)
                    self.last_claim_time = time.time()
                    time.sleep(0.5)
                    continue

                if self.state == State.LOBBY:
                    if time.time() - self.last_click_time > 5.0:
                        match = self.find_template(frame, self.templates.get("play"))
                        if match:
                            cx, cy, conf = match
                            self.log(f"  [lobby] Clicking Play at ({cx}, {cy})")
                            self.click_at(cx, cy)
                            self.last_click_time = time.time()
                            self.games_played += 1
                            self.app.ui_callback("games", self.games_played)

                elif self.state == State.IN_MATCH:
                    self.last_in_match_time = time.time()
                    match_elapsed = (time.time() - self.match_start_time) if self.match_start_time else 0

                    if match_elapsed > MATCH_LEAVE_AFTER:
                        if time.time() - self.last_leave_attempt > LEAVE_ATTEMPT_INTERVAL:
                            self.log(f"[*] match elapsed {int(match_elapsed)}s — leaving to requeue")
                            self.leave_match()
                            self.last_leave_attempt = time.time()
                    else:
                        now = time.time()
                        if now - self.last_afk > random.uniform(AFK_PULSE_MIN, AFK_PULSE_MAX):
                            self.afk_pulse()
                            self.last_afk = now

                elif self.state == State.RESULTS:
                    if time.time() - self.last_state_change > 3.0 and time.time() - self.last_click_time > 5.0:
                        match = self.find_template(frame, self.templates.get("results"))
                        if match:
                            cx, cy, conf = match
                            self.log(f"  [results] Clicking Return to Lobby")
                            self.send_discord_alert("💀 **Match Over**\nResults screen loaded.", frame)
                            self.click_at(cx, cy)
                            self.last_click_time = time.time()

                elif self.state == State.ERROR:
                    if time.time() - self.last_click_time > 5.0:
                        match = self.find_template(frame, self.templates.get("error"))
                        if match:
                            cx, cy, conf = match
                            self.log(f"  [error] Clicking Error Dismiss")
                            self.click_at(cx, cy)
                            time.sleep(2.0)
                            self.last_click_time = time.time()

                elif self.state == State.UNKNOWN:
                    now = time.time()
                    if now - self.last_recovery_time > 5.0:
                        if self.map_exit_x > 0 and self.map_exit_y > 0 and self.check_map_exit(frame):
                            self.log("  [recovery] map exit visible, clicking")
                            self.click_at(self.map_exit_x, self.map_exit_y)
                        self.last_recovery_time = now

                time.sleep(1.0 / SCAN_FPS)

            except Exception as e:
                self.log(f"[!] Loop Error: {e}")
                time.sleep(1)

        self.log("[*] Bot Stopped.")
        if self.pico:
            try:
                self.pico.close()
            except Exception:
                pass
        self.app.ui_callback("status", "Stopped")
        self.app.ui_callback("enable_ui")

    def leave_match(self):
        self.log("  [leave] pressing ESC")
        self.pico.press("esc")
        time.sleep(1.8)

        frame = self.screen.grab()
        if self.hamburger_x > 0 and self.hamburger_y > 0 and self.check_hamburger(frame):
            self.log(f"  [leave] clicking hamburger at ({self.hamburger_x}, {self.hamburger_y})")
            self.click_at(self.hamburger_x, self.hamburger_y)
            time.sleep(1.0)
        else:
            self.log("  [leave] hamburger icon not visible after ESC")
            return

        frame = self.screen.grab()
        if self.leave_x > 0 and self.leave_y > 0 and self.check_leave_button(frame):
            self.log(f"  [leave] clicking Return to Lobby at ({self.leave_x}, {self.leave_y})")
            self.click_at(self.leave_x, self.leave_y)
            time.sleep(2.5)
        else:
            self.log("  [leave] Return to Lobby button not visible after hamburger click")
            return

    def afk_pulse(self):
        self.log("  [bot] acting like a confused player")
        self.pico.keyDown("w")

        end_time = time.time() + random.uniform(4.0, 8.0)
        while time.time() < end_time and self.running:
            target_x = random.randint(-200, 200)
            target_y = random.randint(10, 80)

            steps = random.randint(5, 15)
            step_x = target_x / steps
            step_y = target_y / steps

            jitter_intensity = random.choice([0, 0, 1.5, 3.0, 5.0])

            for _ in range(steps):
                if jitter_intensity > 0:
                    jitter_x = random.uniform(-jitter_intensity, jitter_intensity)
                    jitter_y = random.uniform(-jitter_intensity, jitter_intensity)
                else:
                    jitter_x, jitter_y = 0, 0

                self.pico.moveRel(int(step_x + jitter_x), int(step_y + jitter_y))
                time.sleep(random.uniform(0.01, 0.03))

            if random.random() < 0.08:
                self.pico.press("space")

            time.sleep(random.uniform(0.05, 0.15))

            roll = random.random()
            if roll < 0.60:
                continue
            elif roll < 0.65:
                self.pico.press("space")
            elif roll < 0.72:
                self.pico.press("1")
                time.sleep(random.uniform(0.2, 0.4))
                self.pico.mouseDown()
                time.sleep(random.uniform(0.5, 1.5))
                self.pico.mouseUp()
            elif roll < 0.77:
                self.pico.press("`")
                time.sleep(random.uniform(0.3, 0.7))
                self.pico.mouseDown()
                time.sleep(random.uniform(0.05, 0.15))
                self.pico.mouseUp()
            elif roll < 0.82:
                self.pico.press("b")
                time.sleep(random.uniform(2.5, 5.0))
                self.pico.press("b")
            elif roll < 0.827:
                self.log("  [bot] opening map")
                self.pico.press("m")
                time.sleep(random.uniform(2.0, 3.0))

                map_closed = False
                for attempt in range(3):
                    frame = self.screen.grab()

                    if self.check_health_pixel(frame, self.health_x, self.health_y):
                        self.log("  [bot] map closed, health bar visible.")
                        map_closed = True
                        break

                    if self.map_exit_x > 0 and self.map_exit_y > 0 and self.check_map_exit(frame):
                        self.log(f"  [bot] clicking map exit at ({self.map_exit_x}, {self.map_exit_y})")
                        self.click_at(self.map_exit_x, self.map_exit_y)
                        time.sleep(1.5)
                        frame = self.screen.grab()
                        if self.check_health_pixel(frame, self.health_x, self.health_y):
                            self.log("  [bot] map closed via exit click.")
                            map_closed = True
                            break
                    elif "exit" in self.templates:
                        match = self.find_template(frame, self.templates["exit"])
                        if match:
                            cx, cy, conf = match
                            self.log(f"  [bot] clicking exit template at ({cx}, {cy})")
                            self.click_at(cx, cy)
                            time.sleep(1.5)
                            map_closed = True
                            break
                    else:
                        self.log(f"  [bot] no map exit configured, pressing M (Attempt {attempt+1})")
                        self.pico.press("m")
                        time.sleep(1.5)

                if not map_closed:
                    self.log("  [bot] map still open, last-resort M press")
                    self.pico.press("m")
                    time.sleep(1.5)
            elif roll < 0.95:
                self.pico.keyUp("w")
                new_key = random.choice(["a", "s", "d", "w"])
                self.pico.keyDown(new_key)

        self.pico.keyUp("w")
        self.pico.keyUp("a")
        self.pico.keyUp("s")
        self.pico.keyUp("d")

        if random.random() < 0.25 and self.running:
            self.pico.press("1")
            time.sleep(0.3)
            self.pico.mouseDown()
            time.sleep(random.uniform(0.5, 1.2))
            self.pico.mouseUp()

        cx, cy = self.pico._cursor_pos()
        if cx < 200 or cx > 2359 or cy < 200 or cy > 879:
            self.pico.moveTo(1279, 539)

    def load_templates(self, path):
        templates = {}
        if not os.path.isdir(path):
            return templates
        for fname in os.listdir(path):
            if fname.endswith(".png"):
                key = fname[:-4].lower()
                img = cv2.imread(os.path.join(path, fname), cv2.IMREAD_COLOR)
                if img is not None:
                    templates[key] = img
        return templates

    def find_template(self, screen_bgr, template, threshold=CONFIDENCE):
        if template is None or template.shape[0] > screen_bgr.shape[0] or template.shape[1] > screen_bgr.shape[1]:
            return None
        result = cv2.matchTemplate(screen_bgr, template, cv2.TM_CCOEFF_NORMED)
        _, max_val, _, max_loc = cv2.minMaxLoc(result)
        if max_val >= threshold:
            h, w = template.shape[:2]
            return (max_loc[0] + w // 2, max_loc[1] + h // 2, max_val)
        return None

    def _pixel_matches(self, screen_bgr, x, y, rgb, tolerance=40):
        if x <= 0 or y <= 0:
            return False
        if y >= screen_bgr.shape[0] or x >= screen_bgr.shape[1]:
            return False
        b, g, r = screen_bgr[y, x]
        tr, tg, tb = rgb
        return (abs(int(r) - tr) <= tolerance and
                abs(int(g) - tg) <= tolerance and
                abs(int(b) - tb) <= tolerance)

    def check_health_pixel(self, screen_bgr, x, y, tolerance=40):
        return self._pixel_matches(screen_bgr, x, y, self.health_color, tolerance)

    def check_map_exit(self, screen_bgr, tolerance=40):
        return self._pixel_matches(screen_bgr, self.map_exit_x, self.map_exit_y, self.map_exit_color, tolerance)

    def check_hamburger(self, screen_bgr, tolerance=40):
        return self._pixel_matches(screen_bgr, self.hamburger_x, self.hamburger_y, self.hamburger_color, tolerance)

    def check_leave_button(self, screen_bgr, tolerance=40):
        return self._pixel_matches(screen_bgr, self.leave_x, self.leave_y, self.leave_color, tolerance)

    def check_claim_all(self, screen_bgr, tolerance=40):
        return self._pixel_matches(screen_bgr, self.claim_x, self.claim_y, self.claim_color, tolerance)


# ── Pico HID ────────────────────────────────────────────────────────
class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class PicoHID:
    def __init__(self, port):
        self._port = port
        self._lock = threading.Lock()
        self._consecutive_failures = 0
        self.ser = self._open_port()

        try:
            self.ser.timeout = 0.3
            pending = self.ser.read(1024)
            if pending:
                txt = pending.decode(errors="ignore").strip()
                print(f"[*] Pico said: {txt}")
            self.ser.timeout = 1
        except Exception:
            pass

        try:
            sw = ctypes.windll.user32.GetSystemMetrics(0)
            sh = ctypes.windll.user32.GetSystemMetrics(1)
            cx_target, cy_target = sw // 2, sh // 2
            ok = False
            for _ in range(4):
                try:
                    self.moveTo(cx_target, cy_target)
                    time.sleep(0.2)
                    ax, ay = self._cursor_pos()
                    if abs(ax - cx_target) <= 30 and abs(ay - cy_target) <= 30:
                        print(f"[*] Pico handshake OK — cursor moved to ({ax},{ay})")
                        ok = True
                        break
                except Exception:
                    pass
                time.sleep(0.1)
            if not ok:
                ax, ay = self._cursor_pos()
                print(f"[!] Pico handshake warning — cursor at ({ax},{ay}), "
                      f"expected ≈({cx_target},{cy_target}). Continuing anyway.")
        except Exception as e:
            print(f"[!] Pico handshake error: {e} — continuing anyway")

    def _open_port(self):
        try:
            s = serial.Serial()
            s.port = self._port
            s.baudrate = 115200
            s.timeout = 1
            s.dsrdtr = False
            s.rtscts = False
            s.xonxoff = False
            s.dtr = False
            s.rts = False
            s.open()
        except Exception:
            s = serial.Serial(self._port, 115200, timeout=1)

        time.sleep(0.3)
        try:
            s.dtr = False
            s.rts = False
        except Exception:
            pass
        time.sleep(1.0)
        try:
            s.reset_input_buffer()
            s.reset_output_buffer()
        except Exception:
            pass
        return s

    def _send(self, cmd):
        payload = (json.dumps(cmd) + '\n').encode()
        with self._lock:
            try:
                self.ser.write(payload)
                self.ser.flush()
                self._consecutive_failures = 0
            except Exception as e:
                self._consecutive_failures += 1
                if self._consecutive_failures == 1:
                    print(f"[!] serial write failed: {e}")
                if self._consecutive_failures >= 5:
                    print(f"[!] serial has failed {self._consecutive_failures} times in a row — Pico may be disconnected")

    def _cursor_pos(self):
        pt = _POINT()
        ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
        return pt.x, pt.y

    def keyDown(self, key): self._send({"type": "key", "key": key, "action": "down"})
    def keyUp(self, key): self._send({"type": "key", "key": key, "action": "up"})
    def press(self, key): self._send({"type": "key", "key": key, "action": "press"})
    def click(self): self._send({"type": "mouse_click"})
    def mouseDown(self): self._send({"type": "mouse_down"})
    def mouseUp(self): self._send({"type": "mouse_up"})

    def moveRel(self, x, y):
        self._send({"type": "mouse_move", "x": int(x), "y": int(y)})

    def moveTo(self, target_x, target_y, spread=0):
        if spread > 0:
            target_x += random.randint(-spread, spread)
            target_y += random.randint(-spread, spread)

        tx = int(target_x)
        ty = int(target_y)

        for _ in range(3):
            cx, cy = self._cursor_pos()
            dx = tx - cx
            dy = ty - cy

            if abs(dx) <= 6 and abs(dy) <= 6:
                return

            while dx != 0 or dy != 0:
                sx = max(-127, min(127, dx))
                sy = max(-127, min(127, dy))

                if random.random() < 0.3:
                    sx = max(-127, min(127, sx + random.randint(-3, 3)))
                    sy = max(-127, min(127, sy + random.randint(-3, 3)))

                self._send({"type": "mouse_move", "x": sx, "y": sy})
                dx -= sx
                dy -= sy
                time.sleep(random.uniform(0.005, 0.015))
            time.sleep(0.02)

    def close(self):
        try:
            self.ser.close()
        except Exception:
            pass


# ── Screen ──────────────────────────────────────────────────────────
class Screen:
    def __init__(self):
        self.sct = mss.MSS()
        self.monitor = self.sct.monitors[1]

    def grab(self):
        raw = self.sct.grab(self.monitor)
        img = np.array(raw)
        return cv2.cvtColor(img, cv2.COLOR_BGRA2BGR)


# ── Pixel picker ────────────────────────────────────────────────────
class CoordinatePicker(tk.Toplevel):
    def __init__(self, parent, callback, grab_color=True, hint="Click the target pixel"):
        super().__init__(parent)
        self.parent = parent
        self.callback = callback
        self.grab_color = grab_color

        self.withdraw()
        self._frame = None
        if grab_color:
            try:
                sct = mss.MSS()
                raw = sct.grab(sct.monitors[1])
                arr = np.array(raw)
                self._frame = cv2.cvtColor(arr, cv2.COLOR_BGRA2BGR)
                sct.close()
            except Exception:
                self._frame = None

        self.attributes("-fullscreen", True)
        self.attributes("-alpha", 0.35)
        self.attributes("-topmost", True)
        self.configure(cursor="crosshair", bg="black")

        tk.Label(
            self,
            text=f"{hint}\nPress ESC to cancel",
            font=("Segoe UI", 22, "bold"),
            fg="white", bg="black", padx=20, pady=10,
        ).place(relx=0.5, rely=0.1, anchor="center")

        self.bind("<Button-1>", self.on_click)
        self.bind("<Escape>", self.on_cancel)

        self.deiconify()
        self.lift()
        self.focus_force()

    def on_click(self, event):
        x, y = int(event.x_root), int(event.y_root)
        result = {"x": x, "y": y}
        if self.grab_color and self._frame is not None:
            h, w = self._frame.shape[:2]
            if 0 <= y < h and 0 <= x < w:
                b, g, r = self._frame[y, x]
                result["r"] = int(r)
                result["g"] = int(g)
                result["b"] = int(b)
        self.destroy()
        self.callback(result)

    def on_cancel(self, event):
        self.destroy()
        try:
            self.parent.deiconify()
        except Exception:
            pass


# ── GUI ─────────────────────────────────────────────────────────────
class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(f"Fortnite Auto-Requeue v{CURRENT_VERSION}")
        self.geometry("580x880")
        self.configure(bg="#2b2b2b")
        self.bot_thread = None

        style = ttk.Style(self)
        style.theme_use("clam")
        style.configure("TLabel", background="#2b2b2b", foreground="white", font=("Segoe UI", 10))
        style.configure("TButton", font=("Segoe UI", 10, "bold"))
        style.configure("TCheckbutton", background="#2b2b2b", foreground="white", font=("Segoe UI", 10))

        ttk.Label(self, text="Discord Webhook URL:").pack(pady=(15, 5), anchor="w", padx=20)
        self.webhook_var = tk.StringVar()
        self.webhook_var.trace_add("write", self.auto_save)
        self.webhook_entry = tk.Entry(self, textvariable=self.webhook_var, width=60,
                                      bg="#1e1e1e", fg="white", insertbackground="white")
        self.webhook_entry.pack(padx=20, fill="x")

        self.ping_var = tk.BooleanVar(value=True)
        self.ping_cb = ttk.Checkbutton(self, text="Ping @everyone on major errors",
                                       variable=self.ping_var, command=self.auto_save)
        self.ping_cb.pack(pady=10, anchor="w", padx=20)

        ttk.Label(self, text="Pico COM Port:").pack(pady=(5, 5), anchor="w", padx=20)
        self.com_var = tk.StringVar(value="COM3")
        self.com_var.trace_add("write", self.auto_save)
        self.com_dropdown = ttk.Combobox(self, textvariable=self.com_var,
                                         values=[f"COM{i}" for i in range(1, 20)],
                                         state="readonly", width=10)
        self.com_dropdown.pack(anchor="w", padx=20)

        coords = tk.Frame(self, bg="#2b2b2b")
        coords.pack(pady=10, fill="x", padx=20)

        hr = tk.Frame(coords, bg="#2b2b2b")
        hr.pack(fill="x", pady=3)
        tk.Label(hr, text="Health Pixel:", bg="#2b2b2b", fg="white",
                 font=("Segoe UI", 10), width=14, anchor="w").pack(side="left")
        self.health_x_var = tk.StringVar()
        self.health_y_var = tk.StringVar()
        self.health_r_var = tk.StringVar()
        self.health_g_var = tk.StringVar()
        self.health_b_var = tk.StringVar()
        self._entry(hr, "X", self.health_x_var, width=6)
        self._entry(hr, "Y", self.health_y_var, width=6)
        self._entry(hr, "R", self.health_r_var, width=4)
        self._entry(hr, "G", self.health_g_var, width=4)
        self._entry(hr, "B", self.health_b_var, width=4)
        self.pick_health_btn = ttk.Button(hr, text="Pick", command=self.open_health_picker)
        self.pick_health_btn.pack(side="left", padx=(6, 0))

        mr = tk.Frame(coords, bg="#2b2b2b")
        mr.pack(fill="x", pady=3)
        tk.Label(mr, text="Map Exit:", bg="#2b2b2b", fg="white",
                 font=("Segoe UI", 10), width=14, anchor="w").pack(side="left")
        self.map_x_var = tk.StringVar()
        self.map_y_var = tk.StringVar()
        self.map_r_var = tk.StringVar()
        self.map_g_var = tk.StringVar()
        self.map_b_var = tk.StringVar()
        self._entry(mr, "X", self.map_x_var, width=6)
        self._entry(mr, "Y", self.map_y_var, width=6)
        self._entry(mr, "R", self.map_r_var, width=4)
        self._entry(mr, "G", self.map_g_var, width=4)
        self._entry(mr, "B", self.map_b_var, width=4)
        self.pick_map_btn = ttk.Button(mr, text="Pick", command=self.open_map_picker)
        self.pick_map_btn.pack(side="left", padx=(6, 0))

        hr2 = tk.Frame(coords, bg="#2b2b2b")
        hr2.pack(fill="x", pady=3)
        tk.Label(hr2, text="Hamburger Icon:", bg="#2b2b2b", fg="white",
                 font=("Segoe UI", 10), width=14, anchor="w").pack(side="left")
        self.hamburger_x_var = tk.StringVar()
        self.hamburger_y_var = tk.StringVar()
        self.hamburger_r_var = tk.StringVar()
        self.hamburger_g_var = tk.StringVar()
        self.hamburger_b_var = tk.StringVar()
        self._entry(hr2, "X", self.hamburger_x_var, width=6)
        self._entry(hr2, "Y", self.hamburger_y_var, width=6)
        self._entry(hr2, "R", self.hamburger_r_var, width=4)
        self._entry(hr2, "G", self.hamburger_g_var, width=4)
        self._entry(hr2, "B", self.hamburger_b_var, width=4)
        self.pick_hamburger_btn = ttk.Button(hr2, text="Pick", command=self.open_hamburger_picker)
        self.pick_hamburger_btn.pack(side="left", padx=(6, 0))

        lr = tk.Frame(coords, bg="#2b2b2b")
        lr.pack(fill="x", pady=3)
        tk.Label(lr, text="Return to Lobby:", bg="#2b2b2b", fg="white",
                 font=("Segoe UI", 10), width=14, anchor="w").pack(side="left")
        self.leave_x_var = tk.StringVar()
        self.leave_y_var = tk.StringVar()
        self.leave_r_var = tk.StringVar()
        self.leave_g_var = tk.StringVar()
        self.leave_b_var = tk.StringVar()
        self._entry(lr, "X", self.leave_x_var, width=6)
        self._entry(lr, "Y", self.leave_y_var, width=6)
        self._entry(lr, "R", self.leave_r_var, width=4)
        self._entry(lr, "G", self.leave_g_var, width=4)
        self._entry(lr, "B", self.leave_b_var, width=4)
        self.pick_leave_btn = ttk.Button(lr, text="Pick", command=self.open_leave_picker)
        self.pick_leave_btn.pack(side="left", padx=(6, 0))

        cr = tk.Frame(coords, bg="#2b2b2b")
        cr.pack(fill="x", pady=3)
        tk.Label(cr, text="Claim All:", bg="#2b2b2b", fg="white",
                 font=("Segoe UI", 10), width=14, anchor="w").pack(side="left")
        self.claim_x_var = tk.StringVar()
        self.claim_y_var = tk.StringVar()
        self.claim_r_var = tk.StringVar()
        self.claim_g_var = tk.StringVar()
        self.claim_b_var = tk.StringVar()
        self._entry(cr, "X", self.claim_x_var, width=6)
        self._entry(cr, "Y", self.claim_y_var, width=6)
        self._entry(cr, "R", self.claim_r_var, width=4)
        self._entry(cr, "G", self.claim_g_var, width=4)
        self._entry(cr, "B", self.claim_b_var, width=4)
        self.pick_claim_btn = ttk.Button(cr, text="Pick", command=self.open_claim_picker)
        self.pick_claim_btn.pack(side="left", padx=(6, 0))

        stats_frame = tk.Frame(self, bg="#2b2b2b")
        stats_frame.pack(pady=10, fill="x", padx=20)
        self.status_label = ttk.Label(stats_frame, text="Status: Idle",
                                      font=("Segoe UI", 12, "bold"), foreground="#aaaaaa")
        self.status_label.pack(side="left")
        self.games_label = ttk.Label(stats_frame, text="Games Played: 0",
                                     font=("Segoe UI", 12, "bold"), foreground="#4caf50")
        self.games_label.pack(side="right")

        btn_frame = tk.Frame(self, bg="#2b2b2b")
        btn_frame.pack(pady=5)
        self.start_btn = ttk.Button(btn_frame, text="Start Bot", command=self.start_bot)
        self.start_btn.pack(side="left", padx=5)
        self.stop_btn = ttk.Button(btn_frame, text="Stop Bot", command=self.stop_bot, state="disabled")
        self.stop_btn.pack(side="left", padx=5)

        self.log_box = tk.Text(self, height=10, bg="#1e1e1e", fg="#00ff00",
                               font=("Consolas", 9), state="disabled")
        self.log_box.pack(padx=20, pady=10, fill="both", expand=True)

        self.health_x = 52
        self.health_y = 1002
        self.health_color = [254, 252, 253]
        self.map_exit_x = 2401
        self.map_exit_y = 1028
        self.map_exit_color = [255, 255, 255]
        self.hamburger_x = 0
        self.hamburger_y = 0
        self.hamburger_color = [200, 200, 200]
        self.leave_x = 0
        self.leave_y = 0
        self.leave_color = [200, 200, 200]
        self.claim_x = 0
        self.claim_y = 0
        self.claim_color = [200, 200, 200]

        self.load_config()

        try:
            keyboard.add_hotkey('f7', lambda: self.after(0, self.start_bot))
            keyboard.add_hotkey('f8', lambda: self.after(0, self.stop_bot))
        except Exception as e:
            print(f"Failed to bind hotkeys: {e}")

    def _entry(self, parent, label, var, width=6):
        tk.Label(parent, text=label, bg="#2b2b2b", fg="white",
                 font=("Segoe UI", 10)).pack(side="left", padx=(4, 0))
        tk.Entry(parent, textvariable=var, width=width,
                 bg="#1e1e1e", fg="white", insertbackground="white").pack(side="left", padx=(2, 2))

    def _refresh_fields(self):
        self.health_x_var.set(str(self.health_x))
        self.health_y_var.set(str(self.health_y))
        self.health_r_var.set(str(self.health_color[0]))
        self.health_g_var.set(str(self.health_color[1]))
        self.health_b_var.set(str(self.health_color[2]))
        self.map_x_var.set(str(self.map_exit_x))
        self.map_y_var.set(str(self.map_exit_y))
        self.map_r_var.set(str(self.map_exit_color[0]))
        self.map_g_var.set(str(self.map_exit_color[1]))
        self.map_b_var.set(str(self.map_exit_color[2]))
        self.hamburger_x_var.set(str(self.hamburger_x))
        self.hamburger_y_var.set(str(self.hamburger_y))
        self.hamburger_r_var.set(str(self.hamburger_color[0]))
        self.hamburger_g_var.set(str(self.hamburger_color[1]))
        self.hamburger_b_var.set(str(self.hamburger_color[2]))
        self.leave_x_var.set(str(self.leave_x))
        self.leave_y_var.set(str(self.leave_y))
        self.leave_r_var.set(str(self.leave_color[0]))
        self.leave_g_var.set(str(self.leave_color[1]))
        self.leave_b_var.set(str(self.leave_color[2]))
        self.claim_x_var.set(str(self.claim_x))
        self.claim_y_var.set(str(self.claim_y))
        self.claim_r_var.set(str(self.claim_color[0]))
        self.claim_g_var.set(str(self.claim_color[1]))
        self.claim_b_var.set(str(self.claim_color[2]))

    def _read_fields(self):
        def _i(var, default=0):
            try:
                return int(var.get())
            except Exception:
                return default

        self.health_x = _i(self.health_x_var)
        self.health_y = _i(self.health_y_var)
        self.health_color = [_i(self.health_r_var, 255), _i(self.health_g_var, 255), _i(self.health_b_var, 255)]
        self.map_exit_x = _i(self.map_x_var)
        self.map_exit_y = _i(self.map_y_var)
        self.map_exit_color = [_i(self.map_r_var, 255), _i(self.map_g_var, 255), _i(self.map_b_var, 255)]
        self.hamburger_x = _i(self.hamburger_x_var)
        self.hamburger_y = _i(self.hamburger_y_var)
        self.hamburger_color = [_i(self.hamburger_r_var, 200), _i(self.hamburger_g_var, 200), _i(self.hamburger_b_var, 200)]
        self.leave_x = _i(self.leave_x_var)
        self.leave_y = _i(self.leave_y_var)
        self.leave_color = [_i(self.leave_r_var, 200), _i(self.leave_g_var, 200), _i(self.leave_b_var, 200)]
        self.claim_x = _i(self.claim_x_var)
        self.claim_y = _i(self.claim_y_var)
        self.claim_color = [_i(self.claim_r_var, 200), _i(self.claim_g_var, 200), _i(self.claim_b_var, 200)]

    def open_health_picker(self):
        self.withdraw()
        CoordinatePicker(self, self.set_health_picked, grab_color=True,
                         hint="Click the solid white health/shield icon")

    def set_health_picked(self, r):
        self.deiconify()
        self.health_x = r["x"]
        self.health_y = r["y"]
        if "r" in r:
            self.health_color = [r["r"], r["g"], r["b"]]
        self._refresh_fields()
        self.auto_save()

    def open_map_picker(self):
        self.withdraw()
        CoordinatePicker(self, self.set_map_picked, grab_color=True,
                         hint="Click the map 'exit' close button")

    def set_map_picked(self, r):
        self.deiconify()
        self.map_exit_x = r["x"]
        self.map_exit_y = r["y"]
        if "r" in r:
            self.map_exit_color = [r["r"], r["g"], r["b"]]
        self._refresh_fields()
        self.auto_save()

    def open_hamburger_picker(self):
        self.withdraw()
        CoordinatePicker(self, self.set_hamburger_picked, grab_color=True,
                         hint="Press ESC in-game first. Then click the three-lines hamburger icon")

    def set_hamburger_picked(self, r):
        self.deiconify()
        self.hamburger_x = r["x"]
        self.hamburger_y = r["y"]
        if "r" in r:
            self.hamburger_color = [r["r"], r["g"], r["b"]]
        self._refresh_fields()
        self.auto_save()

    def open_leave_picker(self):
        self.withdraw()
        CoordinatePicker(self, self.set_leave_picked, grab_color=True,
                         hint="Open the hamburger menu, then click the 'Return to Lobby' button")

    def set_leave_picked(self, r):
        self.deiconify()
        self.leave_x = r["x"]
        self.leave_y = r["y"]
        if "r" in r:
            self.leave_color = [r["r"], r["g"], r["b"]]
        self._refresh_fields()
        self.auto_save()

    def open_claim_picker(self):
        self.withdraw()
        CoordinatePicker(self, self.set_claim_picked, grab_color=True,
                         hint="Click the 'Claim All' button on the post-match rewards screen")

    def set_claim_picked(self, r):
        self.deiconify()
        self.claim_x = r["x"]
        self.claim_y = r["y"]
        if "r" in r:
            self.claim_color = [r["r"], r["g"], r["b"]]
        self._refresh_fields()
        self.auto_save()

    def auto_save(self, *args):
        self._read_fields()
        try:
            config = {
                "config_version": CURRENT_VERSION,
                "webhook": self.webhook_var.get().strip(),
                "ping": bool(self.ping_var.get()),
                "com_port": self.com_var.get(),
                "health_x": self.health_x,
                "health_y": self.health_y,
                "health_color": self.health_color,
                "map_exit_x": self.map_exit_x,
                "map_exit_y": self.map_exit_y,
                "map_exit_color": self.map_exit_color,
                "hamburger_x": self.hamburger_x,
                "hamburger_y": self.hamburger_y,
                "hamburger_color": self.hamburger_color,
                "leave_x": self.leave_x,
                "leave_y": self.leave_y,
                "leave_color": self.leave_color,
                "claim_x": self.claim_x,
                "claim_y": self.claim_y,
                "claim_color": self.claim_color,
            }
            with open(CONFIG_FILE, "w", encoding="utf-8") as f:
                json.dump(config, f, indent=2)
        except Exception:
            pass

    def load_config(self):
        if os.path.exists(CONFIG_FILE):
            try:
                with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                    config = json.load(f)
                self.webhook_var.set(config.get("webhook", ""))
                self.ping_var.set(config.get("ping", True))
                self.com_var.set(config.get("com_port", "COM3"))
                self.health_x = config.get("health_x", 52)
                self.health_y = config.get("health_y", 1002)
                self.health_color = config.get("health_color", [254, 252, 253])
                self.map_exit_x = config.get("map_exit_x", 2401)
                self.map_exit_y = config.get("map_exit_y", 1028)
                self.map_exit_color = config.get("map_exit_color", [255, 255, 255])
                self.hamburger_x = config.get("hamburger_x", 0)
                self.hamburger_y = config.get("hamburger_y", 0)
                self.hamburger_color = config.get("hamburger_color", [200, 200, 200])
                self.leave_x = config.get("leave_x", 0)
                self.leave_y = config.get("leave_y", 0)
                self.leave_color = config.get("leave_color", [200, 200, 200])
                self.claim_x = config.get("claim_x", 0)
                self.claim_y = config.get("claim_y", 0)
                self.claim_color = config.get("claim_color", [200, 200, 200])
            except Exception as e:
                print(f"Failed to load config: {e}")

        self._refresh_fields()
        self.auto_save()

    def ui_callback(self, action, data=None):
        self.after(0, self._process_ui_update, action, data)

    def _process_ui_update(self, action, data):
        if action == "log":
            self.log_box.config(state="normal")
            self.log_box.insert("end", str(data) + "\n")
            self.log_box.see("end")
            self.log_box.config(state="disabled")
        elif action == "status":
            color = "#4caf50" if data == "Running" else ("#f44336" if "Error" in data else "#aaaaaa")
            self.status_label.config(text=f"Status: {data}", foreground=color)
        elif action == "games":
            self.games_label.config(text=f"Games Played: {data}")
        elif action == "enable_ui":
            self.start_btn.config(state="normal")
            self.stop_btn.config(state="disabled")
            self.pick_health_btn.config(state="normal")
            self.pick_map_btn.config(state="normal")
            self.pick_hamburger_btn.config(state="normal")
            self.pick_leave_btn.config(state="normal")
            self.pick_claim_btn.config(state="normal")
            self.webhook_entry.config(state="normal")
            self.ping_cb.config(state="normal")
            self.com_dropdown.config(state="readonly")

    def start_bot(self):
        if self.bot_thread and self.bot_thread.is_alive():
            return

        self._read_fields()
        self.auto_save()

        webhook = self.webhook_var.get().strip()
        ping = self.ping_var.get()
        com_port = self.com_var.get()

        if webhook and not webhook.startswith("https://discord.com/api/webhooks/"):
            messagebox.showerror("Error", "Please enter a valid Discord Webhook URL.")
            return

        self.start_btn.config(state="disabled")
        self.stop_btn.config(state="normal")
        self.pick_health_btn.config(state="disabled")
        self.pick_map_btn.config(state="disabled")
        self.pick_hamburger_btn.config(state="disabled")
        self.pick_leave_btn.config(state="disabled")
        self.pick_claim_btn.config(state="disabled")
        self.webhook_entry.config(state="disabled")
        self.ping_cb.config(state="disabled")
        self.com_dropdown.config(state="disabled")

        self.bot_thread = FortniteBot(
            self, webhook, ping, com_port,
            self.health_x, self.health_y, self.health_color,
            self.map_exit_x, self.map_exit_y, self.map_exit_color,
            self.hamburger_x, self.hamburger_y, self.hamburger_color,
            self.leave_x, self.leave_y, self.leave_color,
            self.claim_x, self.claim_y, self.claim_color,
        )
        self.bot_thread.daemon = True
        self.bot_thread.start()

    def stop_bot(self):
        if self.bot_thread and self.bot_thread.running:
            self.bot_thread.running = False
            self.stop_btn.config(state="disabled")
            self.ui_callback("status", "Stopping...")


if __name__ == "__main__":
    app = App()
    app.mainloop()