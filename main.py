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
from enum import Enum

# ── Config ──────────────────────────────────────────────────────────
CURRENT_VERSION = "1.1.3"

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

class State(Enum):
    UNKNOWN = 0
    LOBBY = 1
    QUEUEING = 2
    IN_MATCH = 3
    RESULTS = 4
    ERROR = 5

class FortniteBot(threading.Thread):
    def __init__(self, app, webhook_url, ping_on_error, com_port, health_x, health_y, map_exit_x, map_exit_y, map_exit_color):
        super().__init__()
        self.app = app
        self.webhook_url = webhook_url
        self.ping_on_error = ping_on_error
        self.com_port = com_port
        
        self.health_x = health_x
        self.health_y = health_y
        self.map_exit_x = map_exit_x
        self.map_exit_y = map_exit_y
        self.map_exit_color = map_exit_color
        
        self.running = True
        self.games_played = 0
        
        self.pico = None
        self.state = State.UNKNOWN
        self.last_afk = time.time()
        self.last_click_time = 0  
        self.last_in_match_time = 0  
        self.last_state_change = time.time()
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
                        self.send_discord_alert("🎮 **Match Loaded**\nBot is in-game.", frame)
                    elif self.state == State.LOBBY:
                        self.send_discord_alert("🏠 **Returned to Lobby**\nSending lobby screenshot.", frame)

                if (self.state == State.LOBBY or self.state == State.RESULTS) and self.app.pending_update:
                    self.log("[*] Applying update and restarting...")
                    self.app.destroy()
                    os.execl(sys.executable, sys.executable, *sys.argv)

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
            
            jitter_intensity = random.choice([0, 0, 1.5, 3.0, 5.0])
            
            for _ in range(steps):
                if jitter_intensity > 0:
                    jitter_x = random.uniform(-jitter_intensity, jitter_intensity)
                    jitter_y = random.uniform(-jitter_intensity, jitter_intensity)
                else:
                    jitter_x, jitter_y = 0, 0
                    
                self.pico.moveRel(int(step_x + jitter_x), int(step_y + jitter_y))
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
                time.sleep(random.uniform(2.0, 3.0))
                
                map_closed = False
                for attempt in range(3):
                    frame = self.screen.grab()
                    
                    if self.check_health_pixel(frame, self.health_x, self.health_y):
                        self.log("  [bot] map closed, health bar visible.")
                        map_closed = True
                        break
                        
                    if self.check_map_exit(frame):
                        self.log(f"  [bot] clicking map exit at ({self.map_exit_x}, {self.map_exit_y})")
                        self.pico.moveTo(self.map_exit_x, self.map_exit_y)
                        time.sleep(0.15)
                        self.pico.click()
                        time.sleep(1.5) 
                        map_closed = True
                        break
                        
                    self.log(f"  [bot] map exit not found, pressing M (Attempt {attempt+1})")
                    self.pico.press("m")
                    time.sleep(1.5)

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
            
