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
CURRENT_VERSION = "1.2.6"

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
MATCH_LEAVE_AFTER = 8 * 60          # seconds in match before leaving
LEAVE_ATTEMPT_INTERVAL = 15.0        # retry every 15s if leave failed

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
                            self.pico.moveTo(self.map_exit_x, self.map_exit_y)
                            time.sleep(0.15)
                            self.pico.mouseDown()
                            time.sleep(0.08)
                            self.pico.mouseUp()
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
        if self.leave_x > 0 and self.leave_y > 0 and self.check_leave_button(frame):
            self.log(f"  [leave] clicking leave button at ({self.leave_x}, {self.leave_y})")
            self.pico.moveTo(self.leave_x, self.leave_y)
            time.sleep(0.15)
            self.pico.mouseDown()
            time.sleep(0.08)
            self.pico.mouseUp()
            time.sleep(1.8)
        else:
            self.log("  [leave] leave button not visible after ESC (check leave pixel + firmware ESC)")
            return

        frame = self.screen.grab()
        if self.confirm_x > 0 and self.confirm_y > 0 and self.check_confirm_button(frame):
            self.log(f"  [leave] clicking confirm at ({self.confirm_x}, {self.confirm_y})")
            self.pico.moveTo(self.confirm_x, self.confirm_y)
            time.sleep(0.15)
            self.pico.mouseDown()
            time.sleep(0.08)
            self.pico.mouseUp()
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
                time
