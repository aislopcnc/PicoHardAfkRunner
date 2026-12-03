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
import urllib.request
import re
import keyboard
import subprocess
from enum import Enum

# ── Config ──────────────────────────────────────────────────────────
CURRENT_VERSION = "1.1.0"

try:
    GITHUB_RAW_URL = LOADER_URL
except NameError:
    GITHUB_RAW_URL = "https://raw.githubusercontent.com/aislopcnc/PicoHardAfkRunner/refs/heads/main/main.py"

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

def get_remote_version(code):
    # Try regex first
    match = re.search(r'CURRENT_VERSION\s*=\s*[\'"]([^\'"]+)[\'"]', code)
    if match:
        return match.group(1)
    
    # Fallback: scan the first 50 lines for the specific line
    for line in code.splitlines()[:50]:
        if "CURRENT_VERSION" in line:
            parts = line.split("=")
            if len(parts) >= 2:
                return parts[1].strip().strip('"').strip("'")
    return None

class State(Enum):
    UNKNOWN = 0
    LOBBY = 1
    QUEUEING = 2
    IN_MATCH = 3
    RESULTS = 4
    ERROR = 5

class FortniteBot(threading.Thread):
    def __init__(self, app, webhook_url, ping_on_error, com_port, health_x, health_y):
        super().__init__()
        self.app = app
        self.webhook_url = webhook_url
        self.ping_on_error = ping_on_error
        self.com_port = com_port
        self.health_x = health_x
        self.health_y = health_y
        self.running = True
        self.games_played = 0
        
        self.pico = None
        self.state = State.UNKNOWN
        self.last_afk = time.time()
        self.last_click_time = 0  
        self.last_in_match_time = 0  
        self.last_state_change = time.time()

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

        templates = self.load_templates(TEMPLATE_DIR)
        if not templates:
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

                if "error" in templates and self.find_template(frame, templates["error"]):
                    self.state = State.ERROR
                elif "results" in templates and self.find_template(frame, templates["results"]):
                    self.state = State.RESULTS
                elif "play" in templates and self.find_template(frame, templates["play"]):
                    self.state = State.LOBBY
                elif "queueing" in templates and self.find_template(frame, templates["queueing"]):
                    self.state = State.QUEUEING
                elif self.check_health_pixel(frame, self.health_x, self.health_y):
                    self.state = State.IN_MATCH
                else:
                    self.state = State.UNKNOWN

                if self.state != prev_state:
                    self.log(f"[state] {prev_state.name} -> {self.state.name}")
                    self.last_state_change = time.time()
                    
                    if self.state == State.IN_MATCH:
                        self.send_discord_alert("🎮 **Match Loaded**\nBot is in-game.", frame)
                    elif self.state == State.LOBBY:
                        self.send_discord_alert("🏠 **Returned to Lobby**\nSending lobby screenshot.", frame)

                if (self.state == State.LOBBY or self.state == State.RESULTS) and self.app.pending_update:
                    self.log("[*] Applying update and restarting...")
                    self.app.destroy()
                    subprocess.Popen([sys.executable])
                    os._exit(0)

                if time.time() - self.last_state_change > STUCK_TIMEOUT and self.state != State.IN_MATCH:
                    self.log("[!] STUCK DETECTED. Stopping.")
                    self.send_discord_alert(f"⚠️ **Bot Stuck!**\nStuck in `{self.state.name}` for {STUCK_TIMEOUT}s. Stopping.", frame, is_error=True)
                    self.app.ui_callback("status", "Stuck - Stopped")
                    self.running = False
                    break

                if self.state == State.LOBBY:
                    if time.time() - self.last_click_time > 5.0:
                        match = self.find_template(frame, templates.get("play"))
                        if match:
                            cx, cy, conf = match
                            self.log(f"  [lobby] Clicking Play at ({cx}, {cy})")
                            self.pico.moveTo(cx, cy)
                            time.sleep(0.1)
                            self.pico.click()
                            self.last_click_time = time.time()
                            
                            self.games_played += 1
                            self.app.ui_callback("games", self.games_played)

                elif self.state == State.IN_MATCH:
                    self.last_in_match_time = time.time()
                    now = time.time()
                    if now - self.last_afk > random.uniform(AFK_PULSE_MIN, AFK_PULSE_MAX):
                        self.afk_pulse()
                        self.last_afk = now

                elif self.state == State.RESULTS:
                    if time.time() - self.last_state_change > 3.0 and time.time() - self.last_click_time > 5.0:
                        match = self.find_template(frame, templates.get("results"))
                        if match:
                            cx, cy, conf = match
                            self.log(f"  [results] Clicking Return to Lobby")
                            self.send_discord_alert("💀 **Match Over**\nResults screen loaded.", frame)
                            self.pico.moveTo(cx, cy)
                            time.sleep(0.1)
                            self.pico.click()
                            self.last_click_time = time.time()

                elif self.state == State.ERROR:
                    if time.time() - self.last_click_time > 5.0:
                        match = self.find_template(frame, templates.get("error"))
                        if match:
                            cx, cy, conf = match
                            self.log(f"  [error] Clicking Error Dismiss")
                            self.pico.moveTo(cx, cy)
                            time.sleep(0.1)
                            self.pico.click()
                            time.sleep(2.0)
                            self.last_click_time = time.time()

                elif self.state == State.UNKNOWN:
                    if (time.time() - self.last_in_match_time) < GRACE_PERIOD:
                        now = time.time()
                        if now - self.last_afk > 5.0:
                            self.log("  [recovery] Map or menu might be stuck. Pressing M.")
                            self.pico.press("m")
                            self.last_afk = now

                time.sleep(1.0 / SCAN_FPS)

            except Exception as e:
                self.log(f"[!] Loop Error: {e}")
                time.sleep(1)

        self.log("[*] Bot Stopped.")
        self.app.ui_callback("status", "Stopped")
        self.app.ui_callback("enable_ui")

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
            
            for _ in range(steps):
                self.pico.moveRel(int(step_x), int(step_y))
                time.sleep(random.uniform(0.01, 0.03))
            
            time.sleep(random.uniform(0.05, 0.15))
            
            roll = random.random()
            if roll < 0.10:
                self.pico.press("space")
            elif roll < 0.20:
                self.pico.mouseDown()
                time.sleep(0.1)
                self.pico.mouseUp()
            elif roll < 0.30:
                self.pico.press("`")
            elif roll < 0.40:
                self.pico.press("b")
                time.sleep(random.uniform(0.8, 1.5))
                self.pico.press("b") 
            elif roll < 0.50:
                self.log("  [bot] opening map")
                self.pico.press("m")
                time.sleep(random.uniform(2.5, 3.5)) 
                
                for attempt in range(3):
                    frame = self.screen.grab()
                    if self.check_health_pixel(frame, self.health_x, self.health_y):
                        self.log("  [bot] map closed, health bar visible.")
                        break
                    else:
                        self.log(f"  [bot] map still open. pressing M (Attempt {attempt+1})")
                        self.pico.press("m")
                        time.sleep(random.uniform(2.0, 3.0))
            elif roll < 0.65:
                self.pico.keyUp("w")
                new_key = random.choice(["a", "s", "d", "w"])
                self.pico.keyDown(new_key)
                
        self.pico.keyUp("w")
        self.pico.keyUp("a")
        self.pico.keyUp("s")
        self.pico.keyUp("d")
        
        if random.random() < 0.5 and self.running:
            self.pico.press("3")
            time.sleep(0.4)
            self.pico.mouseDown()
            time.sleep(random.uniform(0.2, 0.5))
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

    def check_health_pixel(self, screen_bgr, x, y, tolerance=25):
        if y >= screen_bgr.shape[0] or x >= screen_bgr.shape[1]:
            return False
        pixel = screen_bgr[y, x]
        b, g, r = int(pixel[0]), int(pixel[1]), int(pixel[2])
        return (abs(r - 255) <= tolerance and abs(g - 255) <= tolerance and abs(b - 255) <= tolerance)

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
        except:
            pass

    def keyDown(self, key): self._send({"type": "key", "key": key, "action": "down"})
    def keyUp(self, key): self._send({"type": "key", "key": key, "action": "up"})
    def press(self, key): self._send({"type": "key", "key": key, "action": "press"})
    def click(self): self._send({"type": "mouse_click"})
    def mouseDown(self): self._send({"type": "mouse_down"})
    def mouseUp(self): self._send({"type": "mouse_up"})
    
    def moveRel(self, x, y):
        self._send({"type": "mouse_move", "x": x, "y": y})
        self.virtual_x += x
        self.virtual_y += y

    def moveTo(self, target_x, target_y):
        self._send({"type": "mouse_move", "x": -9999, "y": -9999})
        time.sleep(0.1)
        self.virtual_x = 0
        self.virtual_y = 0

        dx = target_x - self.virtual_x
        dy = target_y - self.virtual_y
        distance = max(abs(dx), abs(dy))
        if distance < 10:
            self.moveRel(int(dx), int(dy))
            return

        steps = max(1, int(distance / 15))
        step_x = dx / steps
        step_y = dy / steps
        current_x = self.virtual_x
        current_y = self.virtual_y

        for i in range(steps):
            next_x = current_x + step_x
            next_y = current_y + step_y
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

class Screen:
    def __init__(self):
        self.sct = mss.MSS() 
        self.monitor = self.sct.monitors[1]

    def grab(self):
        raw = self.sct.grab(self.monitor)
        img = np.array(raw)
        return cv2.cvtColor(img, cv2.COLOR_BGRA2BGR)

class CoordinatePicker(tk.Toplevel):
    def __init__(self, parent, callback):
        super().__init__(parent)
        self.parent = parent
        self.callback = callback
        self.attributes("-fullscreen", True)
        self.attributes("-alpha", 0.3)
        self.attributes("-topmost", True)
        self.configure(cursor="crosshair")
        self.configure(bg="black")
        
        self.label = tk.Label(self, text="Click the solid white health/shield icon\nPress ESC to cancel", font=("Segoe UI", 24, "bold"), fg="white", bg="black")
        self.label.place(relx=0.5, rely=0.1, anchor="center")
        
        self.bind("<Button-1>", self.on_click)
        self.bind("<Escape>", self.on_cancel)

    def on_click(self, event):
        x, y = event.x_root, event.y_root
        self.destroy()
        self.callback(x, y)

    def on_cancel(self, event):
        self.parent.deiconify()
        self.destroy()

class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(f"Fortnite Auto-Requeue v{CURRENT_VERSION}")
        self.geometry("500x650")
        self.configure(bg="#2b2b2b")
        self.bot_thread = None
        self.pending_update = False

        style = ttk.Style(self)
        style.theme_use("clam")
        style.configure("TLabel", background="#2b2b2b", foreground="white", font=("Segoe UI", 10))
        style.configure("TButton", font=("Segoe UI", 10, "bold"))
        style.configure("TCheckbutton", background="#2b2b2b", foreground="white", font=("Segoe UI", 10))

        ttk.Label(self, text="Discord Webhook URL:").pack(pady=(15, 5), anchor="w", padx=20)
        self.webhook_var = tk.StringVar()
        self.webhook_var.trace_add("write", self.auto_save)
        self.webhook_entry = tk.Entry(self, textvariable=self.webhook_var, width=60, bg="#1e1e1e", fg="white", insertbackground="white")
        self.webhook_entry.pack(padx=20, fill="x")

        self.ping_var = tk.BooleanVar(value=True)
        self.ping_cb = ttk.Checkbutton(self, text="Ping @everyone on major errors", variable=self.ping_var, command=self.auto_save)
        self.ping_cb.pack(pady=10, anchor="w", padx=20)

        ttk.Label(self, text="Pico COM Port:").pack(pady=(5, 5), anchor="w", padx=20)
        self.com_var = tk.StringVar(value="COM3")
        self.com_var.trace_add("write", self.auto_save)
        self.com_dropdown = ttk.Combobox(self, textvariable=self.com_var, values=[f"COM{i}" for i in range(1, 20)], state="readonly", width=10)
        self.com_dropdown.pack(anchor="w", padx=20)

        coord_frame = tk.Frame(self, bg="#2b2b2b")
        coord_frame.pack(pady=10, anchor="w", padx=20, fill="x")
        
        self.coord_label = ttk.Label(coord_frame, text="Health Pixel: (52, 1003)")
        self.coord_label.pack(side="left")
        
        self.pick_btn = ttk.Button(coord_frame, text="Pick Pixel", command=self.open_picker)
        self.pick_btn.pack(side="right")

        self.health_x = 52
        self.health_y = 1003

        stats_frame = tk.Frame(self, bg="#2b2b2b")
        stats_frame.pack(pady=10, fill="x", padx=20)
        self.status_label = ttk.Label(stats_frame, text="Status: Idle", font=("Segoe UI", 12, "bold"), foreground="#aaaaaa")
        self.status_label.pack(side="left")
        self.games_label = ttk.Label(stats_frame, text="Games Played: 0", font=("Segoe UI", 12, "bold"), foreground="#4caf50")
        self.games_label.pack(side="right")

        btn_frame = tk.Frame(self, bg="#2b2b2b")
        btn_frame.pack(pady=5)
        
        self.start_btn = ttk.Button(btn_frame, text="Start Bot", command=self.start_bot)
        self.start_btn.pack(side="left", padx=5)
        
        self.stop_btn = ttk.Button(btn_frame, text="Stop Bot", command=self.stop_bot, state="disabled")
        self.stop_btn.pack(side="left", padx=5)
        
        self.update_btn = ttk.Button(btn_frame, text="Check for Updates", command=self.manual_update_check)
        self.update_btn.pack(side="left", padx=5)

        self.log_box = tk.Text(self, height=10, bg="#1e1e1e", fg="#00ff00", font=("Consolas", 9), state="disabled")
        self.log_box.pack(padx=20, pady=10, fill="both", expand=True)

        self.load_config()
        
        threading.Thread(target=self.check_for_updates, daemon=True).start()
        
        try:
            keyboard.add_hotkey('f8', self.stop_bot)
        except Exception as e:
            print(f"Failed to bind F8: {e}")

    def check_for_updates(self):
        time.sleep(1800)
        while not self.pending_update:
            try:
                req = urllib.request.Request(GITHUB_RAW_URL, headers={'User-Agent': 'Mozilla/5.0'})
                with urllib.request.urlopen(req, timeout=10) as response:
                    remote_code = response.read().decode('utf-8')
                
                remote_version = get_remote_version(remote_code)
                if remote_version and remote_version != CURRENT_VERSION:
                    self.ui_callback("log", f"[*] Update found on GitHub: {remote_version}. Will apply when in lobby.")
                    self.pending_update = True
                    break 
            except Exception as e:
                self.ui_callback("log", f"[!] Auto-update check failed: {e}")
            time.sleep(1800)

    def manual_update_check(self):
        self.update_btn.config(state="disabled")
        self.ui_callback("log", "[*] Manually checking for updates...")
        threading.Thread(target=self._do_manual_update_check, daemon=True).start()

    def _do_manual_update_check(self):
        try:
            req = urllib.request.Request(GITHUB_RAW_URL, headers={'User-Agent': 'Mozilla/5.0'})
            with urllib.request.urlopen(req, timeout=10) as response:
                remote_code = response.read().decode('utf-8')
            
            remote_version = get_remote_version(remote_code)
            if remote_version:
                if remote_version != CURRENT_VERSION:
                    self.ui_callback("log", f"[*] Update found: {remote_version}.")
                    self.pending_update = True
                    
                    if self.bot_thread and self.bot_thread.running:
                        self.ui_callback("log", "[*] Bot is running. Update will apply when in lobby.")
                    else:
                        self.ui_callback("log", "[*] Applying update and restarting...")
                        self.after(0, self.destroy)
                        subprocess.Popen([sys.executable])
                        os._exit(0)
                else:
                    self.ui_callback("log", "[*] Software is up to date.")
            else:
                self.ui_callback("log", "[!] Could not parse version from remote code.")
        except Exception as e:
            self.ui_callback("log", f"[!] Manual update check failed: {e}")
        finally:
            if self.winfo_exists():
                self.after(0, lambda: self.update_btn.config(state="normal"))

    def open_picker(self):
        self.withdraw() 
        picker = CoordinatePicker(self, self.set_picked_coords)

    def set_picked_coords(self, x, y):
        self.deiconify()
        self.health_x = x
        self.health_y = y
        self.coord_label.config(text=f"Health Pixel: ({x}, {y})")
        self.auto_save()

    def auto_save(self, *args):
        webhook = self.webhook_var.get().strip()
        ping = self.ping_var.get()
        com_port = self.com_var.get()
        try:
            config = {
                "webhook": webhook, 
                "ping": ping, 
                "com_port": com_port,
                "health_x": self.health_x,
                "health_y": self.health_y
            }
            with open(CONFIG_FILE, "w") as f:
                json.dump(config, f)
        except:
            pass

    def load_config(self):
        if os.path.exists(CONFIG_FILE):
            try:
                with open(CONFIG_FILE, "r") as f:
                    config = json.load(f)
                    webhook = config.get("webhook", "")
                    ping = config.get("ping", True)
                    com_port = config.get("com_port", "COM3")
                    self.health_x = config.get("health_x", 52)
                    self.health_y = config.get("health_y", 1003)
                    
                    self.webhook_var.set(webhook)
                    self.ping_var.set(ping)
                    self.com_var.set(com_port)
                    self.coord_label.config(text=f"Health Pixel: ({self.health_x}, {self.health_y})")
            except Exception as e:
                print(f"Failed to load config: {e}")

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
            self.pick_btn.config(state="normal")
            self.webhook_entry.config(state="normal")
            self.ping_cb.config(state="normal")
            self.com_dropdown.config(state="readonly")

    def start_bot(self):
        webhook = self.webhook_var.get().strip()
        ping = self.ping_var.get()
        com_port = self.com_var.get()
        
        if webhook and not webhook.startswith("https://discord.com/api/webhooks/"):
            messagebox.showerror("Error", "Please enter a valid Discord Webhook URL.")
            return

        self.start_btn.config(state="disabled")
        self.stop_btn.config(state="normal")
        self.pick_btn.config(state="disabled")
        self.webhook_entry.config(state="disabled")
        self.ping_cb.config(state="disabled")
        self.com_dropdown.config(state="disabled")
        
        self.bot_thread = FortniteBot(self, webhook, ping, com_port, self.health_x, self.health_y)
        self.bot_thread.start()

    def stop_bot(self):
        if self.bot_thread and self.bot_thread.running:
            self.bot_thread.running = False
            self.stop_btn.config(state="disabled")
            self.ui_callback("status", "Stopping...")

if __name__ == "__main__":
    app = App()
    app.mainloop()
