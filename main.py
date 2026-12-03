import tkinter as tk
from tkinter import ttk, messagebox
import threading
import time
import sys
import os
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
CURRENT_VERSION = "1.2.7"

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
                 confirm_x, confirm_y, confirm_color):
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
        self.confirm_x = confirm_x
        self.confirm_y = confirm_y
        self.confirm_color = tuple(confirm_color)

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

    def click_at(self, x, y):
        self.pico.moveTo(x, y)
        time.sleep(0.15)
        self.pico.mouseDown()
        time.sleep(0.08)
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
                        self.match_start_time = time.time()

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

                if self.state == State.LOBBY:
                    if time.time() - self.last_click_time > 5.0:
                        match = self.find_template(frame, self.templates.get("play"))
                        if match:
                            cx, cy, conf = match
                            self.log(f"  [lobby] Clicking Play at ({cx}, {cy})")
                            self.pico.moveTo(cx, cy)
                            time.sleep(0.15)
                            self.pico.click()
                            self.last_click_time = time.time()
                            self.games_played += 1
                            self.app.ui_callback("games", self.games_played)

                elif self.state == State.IN_MATCH:
                    self.last_in_match_time = time.time()
                    match_elapsed = time.time() - self.match_start_time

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
                            self.pico.moveTo(cx, cy)
                            time.sleep(0.15)
                            self.pico.click()
                            self.last_click_time = time.time()

                elif self.state == State.ERROR:
                    if time.time() - self.last_click_time > 5.0:
                        match = self.find_template(frame, self.templates.get("error"))
                        if match:
                            cx, cy, conf = match
                            self.log(f"  [error] Clicking Error Dismiss")
                            self.pico.moveTo(cx, cy)
                            time.sleep(0.15)
                            self.pico.click()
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
        # 1. open pause menu with Esc
        self.log("  [leave] pressing ESC")
        self.pico.press("esc")
        time.sleep(1.8)

        # 2. click the hamburger icon
        frame = self.screen.grab()
        if self.hamburger_x > 0 and self.hamburger_y > 0 and self.check_hamburger(frame):
            self.log(f"  [leave] clicking hamburger at ({self.hamburger_x}, {self.hamburger_y})")
            self.click_at(self.hamburger_x, self.hamburger_y)
            time.sleep(1.0)
        else:
            self.log("  [leave] hamburger icon not visible after ESC")
            return

        # 3. click Return to Lobby button
        frame = self.screen.grab()
        if self.leave_x > 0 and self.leave_y > 0 and self.check_leave_button(frame):
            self.log(f"  [leave] clicking Return to Lobby at ({self.leave_x}, {self.leave_y})")
            self.click_at(self.leave_x, self.leave_y)
            time.sleep(2.0)
        else:
            self.log("  [leave] Return to Lobby button not visible after hamburger click")
            return

        # 4. confirm dialog (may not appear if returning from pre-game)
        frame = self.screen.grab()
        if "play" in self.templates and self.find_template(frame, self.templates["play"]):
            self.log("  [leave] already in lobby, no confirm needed")
            return

        if self.confirm_x > 0 and self.confirm_y > 0 and self.check_confirm_button(frame):
            self.log(f"  [leave] clicking confirm at ({self.confirm_x}, {self.confirm_y})")
            self.click_at(self.confirm_x, self.confirm_y)
            time.sleep(2.5)
        else:
            self.log("  [leave] confirm not visible by pixel, pressing Enter as fallback")
            self.pico.press("enter")
            time.sleep(2.5)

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

        if self.pico.virtual_x < 200 or self.pico.virtual_x > 2359 or self.pico.virtual_y < 200 or self.pico.virtual_y > 879:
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

    def check_confirm_button(self, screen_bgr, tolerance=40):
        return self._pixel_matches(screen_bgr, self.confirm_x, self.confirm_y, self.confirm_color, tolerance)


class PicoHID:
    def __init__(self, port):
        self.ser = serial.Serial(port, 115200, timeout=1)
        time.sleep(2)
        self.virtual_x = 0
        self.virtual_y = 0
        self._send({"type": "mouse_move", "x": -9999, "y": -9999})
        time.sleep(0.5)

    def _send(self, cmd):
        try:
            self.ser.write((json.dumps(cmd) + '\n').encode())
        except Exception:
            pass

    def keyDown(self, key): self._send({"type": "key", "key": key, "action": "down"})
    def keyUp(self, key): self._send({"type": "key", "key": key, "action": "up"})
    def press(self, key): self._send({"type": "key", "key": key, "action": "press"})
    def click(self): self._send({"type": "mouse_click"})
    def mouseDown(self): self._send({"type": "mouse_down"})
    def mouseUp(self): self._send({"type": "mouse_up"})

    def moveRel(self, x, y):
        self._send({"type": "mouse_move", "x": int(x), "y": int(y)})
        self.virtual_x += int(x)
        self.virtual_y += int(y)

    def moveTo(self, target_x, target_y):
        self._send({"type": "mouse_move", "x": -9999, "y": -9999})
        time.sleep(0.1)
        self.virtual_x = 0
        self.virtual_y = 0

        dx = target_x
        dy = target_y
        distance = max(abs(dx), abs(dy))
        if distance < 10:
            self.moveRel(dx, dy)
            return

        steps = max(1, int(distance / 15))
        step_x = dx / steps
        step_y = dy / steps
        current_x = 0.0
        current_y = 0.0

        jitter_intensity = random.choice([0, 0, 1.0, 2.5, 4.0])

        for _ in range(steps):
            if jitter_intensity > 0:
                jitter_x = random.uniform(-jitter_intensity, jitter_intensity)
                jitter_y = random.uniform(-jitter_intensity, jitter_intensity)
            else:
                jitter_x, jitter_y = 0, 0

            next_x = current_x + step_x + jitter_x
            next_y = current_y + step_y + jitter_y

            move_x = int(next_x - self.virtual_x)
            move_y = int(next_y - self.virtual_y)

            if move_x != 0 or move_y != 0:
                self.moveRel(move_x, move_y)

            current_x = next_x
            current_y = next_y
            time.sleep(random.uniform(0.005, 0.015))

        final_dx = int(target_x - self.virtual_x)
        final_dy = int(target_y - self.virtual_y)
        if final_dx != 0 or final_dy != 0:
            self.moveRel(final_dx, final_dy)

    def close(self):
        try:
            self.ser.close()
        except Exception:
            pass


class Screen:
    def __init__(self):
        self.sct = mss.MSS()
        self.monitor = self.sct.monitors[1]

    def grab(self):
        raw = self.sct.grab(self.monitor)
        img = np.array(raw)
        return cv2.cvtColor(img, cv2.COLOR_BGRA2BGR)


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

        # health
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

        # map exit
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

        # hamburger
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

        # return to lobby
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

        # confirm
        cr = tk.Frame(coords, bg="#2b2b2b")
        cr.pack(fill="x", pady=3)
        tk.Label(cr, text="Confirm Leave:", bg="#2b2b2b", fg="white",
                 font=("Segoe UI", 10), width=14, anchor="w").pack(side="left")
        self.confirm_x_var = tk.StringVar()
        self.confirm_y_var = tk.StringVar()
        self.confirm_r_var = tk.StringVar()
        self.confirm_g_var = tk.StringVar()
        self.confirm_b_var = tk.StringVar()
        self._entry(cr, "X", self.confirm_x_var, width=6)
        self._entry(cr, "Y", self.confirm_y_var, width=6)
        self._entry(cr, "R", self.confirm_r_var, width=4)
        self._entry(cr, "G", self.confirm_g_var, width=4)
        self._entry(cr, "B", self.confirm_b_var, width=4)
        self.pick_confirm_btn = ttk.Button(cr, text="Pick", command=self.open_confirm_picker)
        self.pick_confirm_btn.pack(side="left", padx=(6, 0))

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
        self.confirm_x = 0
        self.confirm_y = 0
        self.confirm_color = [200, 200, 200]

        self.load_config()

        try:
            keyboard.add_hotkey('f8', self.stop_bot)
        except Exception as e:
            print(f"Failed to bind F8: {e}")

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
        self.confirm_x_var.set(str(self.confirm_x))
        self.confirm_y_var.set(str(self.confirm_y))
        self.confirm_r_var.set(str(self.confirm_color[0]))
        self.confirm_g_var.set(str(self.confirm_color[1]))
        self.confirm_b_var.set(str(self.confirm_color[2]))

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
        self.confirm_x = _i(self.confirm_x_var)
        self.confirm_y = _i(self.confirm_y_var)
        self.confirm_color = [_i(self.confirm_r_var, 200), _i(self.confirm_g_var, 200), _i(self.confirm_b_var, 200)]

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

    def open_confirm_picker(self):
        self.withdraw()
        CoordinatePicker(self, self.set_confirm_picked, grab_color=True,
                         hint="Click the 'Yes, Leave Match' confirmation button")

    def set_confirm_picked(self, r):
        self.deiconify()
        self.confirm_x = r["x"]
        self.confirm_y = r["y"]
        if "r" in r:
            self.confirm_color = [r["r"], r["g"], r["b"]]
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
                "confirm_x": self.confirm_x,
                "confirm_y": self.confirm_y,
                "confirm_color": self.confirm_color,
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
                self.confirm_x = config.get("confirm_x", 0)
                self.confirm_y = config.get("confirm_y", 0)
                self.confirm_color = config.get("confirm_color", [200, 200, 200])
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
            self.pick_confirm_btn.config(state="normal")
            self.webhook_entry.config(state="normal")
            self.ping_cb.config(state="normal")
            self.com_dropdown.config(state="readonly")

    def start_bot(self):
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
        self.pick_confirm_btn.config(state="disabled")
        self.webhook_entry.config(state="disabled")
        self.ping_cb.config(state="disabled")
        self.com_dropdown.config(state="disabled")

        self.bot_thread = FortniteBot(
            self, webhook, ping, com_port,
            self.health_x, self.health_y, self.health_color,
            self.map_exit_x, self.map_exit_y, self.map_exit_color,
            self.hamburger_x, self.hamburger_y, self.hamburger_color,
            self.leave_x, self.leave_y, self.leave_color,
            self.confirm_x, self.confirm_y, self.confirm_color,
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
