"""MOD4v3-HW300N60-SCUT-V14 (Non-Gimbal) MOD4v4-Style Full-Arena Mid-360 LiDAR + 3-Expert + Real2Sim Playground.

Faithful MOD4v4 two-window dark-theme console & 3D OpenGL player ported onto our Non-Gimbal Real-to-Sim MOD4v3:
  - Left Dark Tkinter Console (`560x920+18+25`, `#111922`):
      * 12 Full Arenas (RMUL2027 3v3, RMUC2027 5v5, Non-Gimbal Showcase, Proving Ground, 200/400mm Stairs, Ramps, Flat, Rough)
      * Interactive 2D Elevation Heatmap Minimap (click anywhere for live A* path planning!)
      * `自动冲占中央高地` / `全图巡航跑图` / `停车复位 R`
      * Full Action & Self-Rescue Bar: `小陀螺 X` | `跳跃 Space` | `倒地缓起立 F` | `猛撞自救 K` | `抛落自救 G`
      * Live Real-to-Sim Plant Switch (`REAL_NX_1204` / `NOMINAL_CAD` / `ADVERSARIAL_V2` / `WORST_STRESS`)
      * Live E0 Policy A/B Hot-Swap (`1` Real2Sim Champion | `2` DR v2 Alt | `3` Original Baseline)
      * Live `g_step` / `g_jump` / `Mid360` / `Route (E0 / E_stair / E_jump)` / `Pitch` / `qdw` HUD
  - Right Hardware OpenGL 3D Viewport (`1310x960` at `(582, 25)`):
      * Full-mesh non-gimbal MOD4v3 inside official arenas with live 3D Mid-360 height-colored point cloud (`P`),
        3D A* path, cyan/orange stair & jump markers, red kick force arrow, & crisp OpenGL HUD overlay!
"""
from __future__ import annotations

import argparse
import base64
import ctypes
from ctypes import wintypes
import io
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import time
import tkinter as tk
from tkinter import ttk

import glfw
import mujoco as mj
import numpy as np
from PIL import Image

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from mod4v3_full_nav_sim import (
    FALLEN_PRESETS,
    PLANT_LABELS,
    PLAYER_SUITES,
    Mod4v3FullNavSimulation,
    Mod4v3UnifiedPolicy,
)

VK = {
    **{c: ord(c.upper()) for c in "wasdqectvjrpfxkg123"},
    "space": 32,
    "escape": 27,
    "left": 0x25,
    "up": 0x26,
    "right": 0x27,
    "down": 0x28,
}
EDGE_KEYS = {"space", "j", "t", "r", "p", "f", "x", "v", "k", "g", "c", "1", "2", "3"}


def close_stale() -> list[int]:
    user = ctypes.windll.user32
    command = (
        "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; "
        "Get-CimInstance Win32_Process -Filter \"name = 'python.exe' OR name = 'pythonw.exe'\" "
        "| Select-Object ProcessId,ParentProcessId,CommandLine | ConvertTo-Json -Compress"
    )
    try:
        raw = subprocess.check_output(
            ["powershell.exe", "-NoProfile", "-Command", command],
            creationflags=subprocess.CREATE_NO_WINDOW,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
        records = json.loads((raw or "").strip() or "[]")
        records = records if isinstance(records, list) else [records]
    except Exception:
        return []
    parent_map = {int(r["ProcessId"]): int(r.get("ParentProcessId") or 0) for r in records if r.get("ProcessId")}
    protect = {os.getpid(), os.getppid()}
    cur = os.getpid()
    for _ in range(8):
        p = parent_map.get(cur, 0)
        if not p or p in protect:
            break
        protect.add(p)
        cur = p
    tags = ("play_mod4v3_r2s_rescue_wasd.py", "play_mod4v3_full_lidar_nav_wasd.py")
    ids = {
        int(row["ProcessId"])
        for row in records
        if int(row["ProcessId"]) not in protect
        and int(row.get("ParentProcessId") or 0) not in protect
        and any(tag in (row.get("CommandLine") or "") for tag in tags)
    }
    callback = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    @callback
    def visit(hwnd, _):
        pid = wintypes.DWORD()
        user.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value in ids:
            user.PostMessageW(hwnd, 0x0010, 0, 0)
        return True

    user.EnumWindows(visit, 0)
    if ids:
        time.sleep(0.35)
        for pid_old in ids:
            subprocess.run(
                ["taskkill", "/PID", str(pid_old), "/F"],
                creationflags=subprocess.CREATE_NO_WINDOW,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
    return sorted(ids)


class Mod4v3ArenaViewport:
    """Hardware OpenGL GLFW + MuJoCo 3D viewport with Mid-360 point cloud, A* path, stair/jump markers & HUD."""

    def __init__(self, m: mj.MjModel, d: mj.MjData, pos=(582, 25), size=(1310, 960), hide_group3: bool = False):
        if not glfw.init():
            raise RuntimeError("glfw.init() failed")
        glfw.window_hint(glfw.SAMPLES, 4)
        glfw.window_hint(glfw.VISIBLE, glfw.TRUE)
        glfw.window_hint(glfw.AUTO_ICONIFY, glfw.FALSE)
        self.win = glfw.create_window(int(size[0]), int(size[1]), "MOD4v3 无云台 · 全地形 Mid-360 LiDAR 3D 视口", None, None)
        if not self.win:
            raise RuntimeError("glfw.create_window() failed")
        glfw.set_window_pos(self.win, int(pos[0]), int(pos[1]))
        glfw.make_context_current(self.win)
        glfw.swap_interval(0)

        self.closed = False
        self.hide_group3 = hide_group3
        self.cam = mj.MjvCamera()
        self.opt = mj.MjvOption()
        self.pert = mj.MjvPerturb()
        mj.mjv_defaultCamera(self.cam)
        mj.mjv_defaultOption(self.opt)
        self.cam.type = mj.mjtCamera.mjCAMERA_FREE
        self.cam.azimuth = -22.0
        self.cam.elevation = -22.0
        self.cam.distance = 2.85
        self.cam.lookat[:] = [0.0, 0.0, 0.25]
        self.pan_offset = np.zeros(3, dtype=np.float64)
        self.lookat_smooth = np.array([0.0, 0.0, 0.25], dtype=np.float64)

        self._drag_btn = None
        self._last_xy = (0.0, 0.0)
        self.m = None
        self.d = None
        self.scn = None
        self.con = None
        self.user_geoms_count = 0
        self.bind_model(m, d, hide_group3=hide_group3)

        glfw.set_mouse_button_callback(self.win, self._cb_mouse)
        glfw.set_cursor_pos_callback(self.win, self._cb_cursor)
        glfw.set_scroll_callback(self.win, self._cb_scroll)

    def bind_model(self, m: mj.MjModel, d: mj.MjData, hide_group3: bool = False):
        glfw.make_context_current(self.win)
        self.m = m
        self.d = d
        self.hide_group3 = bool(hide_group3)
        self.opt.geomgroup[0] = 1
        self.opt.geomgroup[1] = 1
        self.opt.geomgroup[2] = 1  # MOD4v3 robot visual meshes
        self.opt.geomgroup[3] = 0 if self.hide_group3 else 1  # Arena collision / geometry
        self.opt.geomgroup[4] = 1  # RMUL2027 OBJ visual meshes
        self.opt.geomgroup[5] = 0  # Robot collision hulls hidden
        self.opt.sitegroup[:] = 0
        self.scn = mj.MjvScene(m, maxgeom=5000)
        self.con = mj.MjrContext(m, mj.mjtFontScale.mjFONTSCALE_150.value)

    def align_behind(self, x: float, y: float, z: float, yaw: float):
        self.cam.azimuth = (math.degrees(yaw) - 20.0) % 360.0
        self.cam.elevation = -22.0
        self.pan_offset[:] = 0.0
        self.lookat_smooth[:] = [x, y, z + 0.12]
        self.cam.lookat[:] = self.lookat_smooth

    def _cb_mouse(self, win, button, action, mods):
        if action == glfw.PRESS:
            self._drag_btn = button
            self._last_xy = glfw.get_cursor_pos(win)
        elif action == glfw.RELEASE and button == self._drag_btn:
            self._drag_btn = None

    def _cb_cursor(self, win, x, y):
        if self._drag_btn is None:
            return
        dx = x - self._last_xy[0]
        dy = y - self._last_xy[1]
        self._last_xy = (x, y)
        if self._drag_btn == glfw.MOUSE_BUTTON_LEFT:
            self.cam.azimuth = (self.cam.azimuth - dx * 0.28) % 360.0
            self.cam.elevation = float(np.clip(self.cam.elevation - dy * 0.22, -85.0, -3.0))
        elif self._drag_btn == glfw.MOUSE_BUTTON_RIGHT:
            az = math.radians(self.cam.azimuth)
            right_v = np.array([-math.sin(az), math.cos(az), 0.0])
            fwd_v = np.array([math.cos(az), math.sin(az), 0.0])
            sc = 0.0022 * self.cam.distance
            self.pan_offset += right_v * (dx * sc) + fwd_v * (dy * sc)

    def _cb_scroll(self, win, xoff, yoff):
        self.cam.distance = float(np.clip(self.cam.distance * (0.90 ** yoff), 1.0, 14.0))

    def is_running(self) -> bool:
        return (not self.closed) and (not glfw.window_should_close(self.win))

    def poll_events(self):
        if not self.closed:
            glfw.poll_events()

    def render(self, sim: Mod4v3FullNavSimulation, follow_enabled: bool, populate_user_geoms=None) -> bool:
        if self.closed:
            return False
        if glfw.window_should_close(self.win):
            self.closed = True
            return False
        glfw.make_context_current(self.win)
        w, h = glfw.get_framebuffer_size(self.win)
        if w <= 0 or h <= 0:
            return True

        hide_g3 = bool(sim.scene_meta.get("hide_group3"))
        if sim.m is not self.m or hide_g3 != self.hide_group3:
            self.bind_model(sim.m, sim.d, hide_group3=hide_g3)
        self.d = sim.d

        base_pos = sim.d.xpos[sim.base_id].copy()
        target = np.array([base_pos[0], base_pos[1], base_pos[2] + 0.05], dtype=np.float64) + self.pan_offset
        if follow_enabled:
            self.lookat_smooth = 0.84 * self.lookat_smooth + 0.16 * target
            self.cam.lookat[:] = self.lookat_smooth

        mj.mjv_updateScene(sim.m, sim.d, self.opt, self.pert, self.cam, mj.mjtCatBit.mjCAT_ALL.value, self.scn)
        n0 = self.scn.ngeom
        if populate_user_geoms is not None:
            populate_user_geoms(self.scn)
        self.user_geoms_count = max(0, self.scn.ngeom - n0)

        vp = mj.MjrRect(0, 0, w, h)
        mj.mjr_render(vp, self.scn, self.con)

        # Crisp top-left & bottom-left OpenGL overlays
        lm = sim.last_metrics
        tl_k = "ROUTE\nPLANT\nE0\nSPEED\nHEIGHT\nATTITUDE\nWHEEL"
        tl_v = (
            f"{lm['route']}  (Assist:{'ON' if sim.policy.assist else 'OFF'})\n"
            f"{sim.plant_key}\n"
            f"{sim.policy.e0_key}\n"
            f"vx {lm['vx']:+.2f} m/s  wz {lm['wz']:+.2f} r/s\n"
            f"h {lm['body_height']:.3f} m  (cmd {sim.cmd_h:.2f})\n"
            f"P {lm['pitch_deg']:+5.1f} deg   R {lm['roll_deg']:+5.1f} deg\n"
            f"qdw {lm['qdw']:4.1f} r/s   loop {lm['clos_mm']:.2f} mm"
        )
        mj.mjr_overlay(
            mj.mjtFont.mjFONT_NORMAL.value, mj.mjtGridPos.mjGRID_TOPLEFT.value, vp, tl_k, tl_v, self.con
        )
        bl_k = "WASD Drive | X SpinTop (V Flip) | Space Jump | T AutoStair | F Fallen | K Kick | G Drop | Q/E Height | P Cloud | R Reset"
        mj.mjr_overlay(
            mj.mjtFont.mjFONT_NORMAL.value, mj.mjtGridPos.mjGRID_BOTTOMLEFT.value, vp, bl_k, "", self.con
        )

        glfw.swap_buffers(self.win)
        return True

    def close(self):
        if self.closed:
            return
        self.closed = True
        try:
            glfw.destroy_window(self.win)
        except Exception:
            pass
        try:
            glfw.terminate()
        except Exception:
            pass


class Mod4v3FullPlayground:
    """MOD4v4-Style Dark Tkinter HUD + Click-to-Navigate 2D Heatmap + 3D OpenGL Arena Viewport."""

    def __init__(self, course: str = "suite_rmul2027", plant_key: str = "REAL_NX_1204", enable_log: bool = True):
        # IMPORTANT: Create & update Tkinter BEFORE initializing GLFW so Windows never deadlocks!
        self.root = tk.Tk()
        self.root.title("MOD4v3 无云台 · Mid-360 全地形 + 小陀螺/上台阶/跳跃/自救 控制台")
        scr_h = self.root.winfo_screenheight()
        hud_h = min(940, max(840, scr_h - 80))
        self.root.geometry(f"560x{hud_h}+18+25")
        self.root.configure(bg="#111922")
        self.root.resizable(False, False)

        self.policy = Mod4v3UnifiedPolicy()
        self.sim = Mod4v3FullNavSimulation(self.policy, plant_key=plant_key, sensor_mode="mid360_fusion", enable_log=enable_log)
        self.viewer: Mod4v3ArenaViewport | None = None
        self.course = course
        self.closed = False
        self.mission: list[tuple[float, float]] = []
        self.last_keyset: set[str] = set()
        self.status = "就绪 · 点击地图 A* 导航 · WASD 驾驶 · X 小陀螺 · Space 跳跃 · T 自动上台阶 · F 倒地缓起立 · K 猛撞"

        self.user = ctypes.windll.user32
        self.user.GetForegroundWindow.restype = wintypes.HWND
        self.user.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        self.user.GetAsyncKeyState.argtypes = [ctypes.c_int]
        self.user.GetAsyncKeyState.restype = ctypes.c_short

        self.start = time.monotonic()
        self.next_tick = self.start
        self.last_hud = 0.0
        self.frame_count = 0

        self.make_hud()
        self.root.update()  # Flush Tk window BEFORE glfw.init()!
        self.load_scene(course)
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self.root.after(1, self.tick)

    def make_hud(self):
        style = ttk.Style(self.root)
        style.theme_use("clam")
        style.configure("TCombobox", fieldbackground="#20303e", background="#263e4e", foreground="#e2eef5", padding=4)
        style.map("TCombobox", fieldbackground=[("readonly", "#20303e")], foreground=[("readonly", "#e2eef5")])
        self.widgets = []

        def label(text, font=("Microsoft YaHei UI", 10), color="#d8e5ee", pady=1):
            w = tk.Label(self.root, text=text, bg="#111922", fg=color, font=font, anchor="w")
            w.pack(fill="x", padx=16, pady=pady)
            self.widgets.append(w)
            return w

        stair_tag = "R2S" if "r2s" in self.policy.stair_ckpt_name.lower() else "1124"
        label(f"MOD4v3 无云台 · Real2Sim 全地形 LiDAR (E_stair:{stair_tag})", ("Segoe UI", 13, "bold"), "#7fe1db", pady=4)

        # Arena selector
        self.scene_box = ttk.Combobox(
            self.root, state="readonly", values=[n for n, _ in PLAYER_SUITES], font=("Microsoft YaHei UI", 10)
        )
        cur_idx = next((i for i, (_, c) in enumerate(PLAYER_SUITES) if c == self.course), 0)
        self.scene_box.current(cur_idx)
        self.scene_box.pack(fill="x", padx=16, pady=2)
        self.scene_box.bind("<<ComboboxSelected>>", lambda _: self.load_scene(PLAYER_SUITES[self.scene_box.current()][1]))
        self.widgets.append(self.scene_box)

        # Spawn selector
        self.spawn_box = ttk.Combobox(self.root, state="readonly", font=("Microsoft YaHei UI", 10))
        self.spawn_box.pack(fill="x", padx=16, pady=2)
        self.spawn_box.bind("<<ComboboxSelected>>", lambda _: self.reset())
        self.widgets.append(self.spawn_box)

        # Plant & E0 Strategy compact selector row
        pr = tk.Frame(self.root, bg="#111922")
        pr.pack(fill="x", padx=16, pady=3)
        self.widgets.append(pr)
        self._plant_keys = list(PLANT_LABELS.keys())
        self.plant_box = ttk.Combobox(
            pr, state="readonly", values=[PLANT_LABELS[k] for k in self._plant_keys], font=("Microsoft YaHei UI", 9), width=28
        )
        self.plant_box.current(self._plant_keys.index(self.sim.plant_key))
        self.plant_box.pack(side="left", fill="x", expand=True, padx=(0, 3))
        self.plant_box.bind("<<ComboboxSelected>>", lambda _: self.on_plant_change())

        self._e0_keys = list(self.policy.e0_policies.keys())
        self.e0_box = ttk.Combobox(
            pr, state="readonly", values=[self.policy.e0_policies[k][0] for k in self._e0_keys], font=("Microsoft YaHei UI", 9), width=24
        )
        self.e0_box.current(self._e0_keys.index(self.policy.e0_key))
        self.e0_box.pack(side="right", fill="x", expand=True, padx=(3, 0))
        self.e0_box.bind("<<ComboboxSelected>>", lambda _: self.on_e0_change())

        # Navigation & reset buttons (exact MOD4v4 style)
        row = tk.Frame(self.root, bg="#111922")
        row.pack(fill="x", padx=16, pady=3)
        self.widgets.append(row)
        for text, fn in [("自动冲占中央高地", self.assault), ("全图巡航跑图", self.patrol), ("停车 / 复位 R", self.reset)]:
            tk.Button(
                row, text=text, command=fn, bg="#254454", fg="#e2f6f5", activebackground="#346578",
                relief="flat", font=("Microsoft YaHei UI", 9), padx=6, pady=5,
            ).pack(side="left", expand=True, fill="x", padx=2)

        # Action & Self-Rescue Bar (Spin-Top, Jump, Random Fall, Kick, Air-Drop)
        arow = tk.Frame(self.root, bg="#111922")
        arow.pack(fill="x", padx=16, pady=3)
        self.widgets.append(arow)
        self.action_btns: dict[str, tk.Button] = {}
        for key, text, fn, col in [
            ("spin", "小陀螺 X", self.on_toggle_spin, "#1d3240"),
            ("jump", "跳跃 Space", self.on_jump, "#2a4452"),
            ("fall", "倒地缓起立 F", self.on_fallen, "#4a3324"),
            ("kick", "猛撞自救 K", self.on_kick, "#57292e"),
            ("drop", "抛落 G", self.on_airdrop, "#3f2d52"),
        ]:
            btn = tk.Button(
                arow, text=text, command=fn, bg=col, fg="#e5f2f8", activebackground="#38687c",
                relief="flat", font=("Microsoft YaHei UI", 9, "bold"), padx=3, pady=5,
            )
            btn.pack(side="left", expand=True, fill="x", padx=2)
            self.action_btns[key] = btn

        # Live telemetry lines (exact MOD4v4 Consolas dark-theme style)
        self.pose_label = label("x +0.00   y +0.00   yaw +0°   ·   Mid360 点云 0", ("Consolas", 10))
        self.g_label = label("g_step  [2.30, 0.00, 1.60, 0.00] m", ("Consolas", 10), "#7fe1db")
        self.route_label = label("E0  ·  v +0.00 m/s  ·  h 0.28 m  ·  pitch +0.0°  ·  qdw 0.0", ("Consolas", 10), "#b3c3ce")
        self.event_label = label("状态: 就绪", ("Microsoft YaHei UI", 9, "bold"), "#f5d782")

        # Interactive 2D Elevation Heatmap Canvas (click anywhere for A* nav!)
        self.canvas = tk.Canvas(self.root, width=524, height=270, bg="#19232e", highlightthickness=0)
        self.canvas.pack(padx=16, pady=4)
        self.canvas.bind("<Button-1>", self.map_click)
        self.widgets.append(self.canvas)

        # Speed & Height sliders
        self.speed = tk.DoubleVar(value=1.4)
        self.height = tk.DoubleVar(value=0.28)
        for title, var, low, high, res in [("速度 / m·s⁻¹", self.speed, 0.0, 3.0, 0.05), ("站高 / m", self.height, 0.225, 0.42, 0.005)]:
            frame = tk.Frame(self.root, bg="#111922")
            frame.pack(fill="x", padx=16, pady=1)
            self.widgets.append(frame)
            tk.Label(frame, text=title, bg="#111922", fg="#d8e5ee", width=13, anchor="w", font=("Microsoft YaHei UI", 9)).pack(side="left")
            tk.Scale(
                frame, variable=var, from_=low, to=high, resolution=res, orient="horizontal", length=370,
                bg="#111922", fg="#e1f4f2", highlightthickness=0, troughcolor="#31424e",
                activebackground="#54b3b0", font=("Consolas", 9),
            ).pack(side="right")

        # Toggles
        toggles = tk.Frame(self.root, bg="#111922")
        toggles.pack(fill="x", padx=16, pady=4)
        self.widgets.append(toggles)
        self.assist = tk.BooleanVar(value=True)
        self.follow = tk.BooleanVar(value=True)
        self.show_cloud = tk.BooleanVar(value=True)
        self.slow_mo = tk.BooleanVar(value=False)
        for txt, var, fg, cmd in [
            ("自动上台阶 T", self.assist, "#e5eef5", lambda: setattr(self.policy, "assist", self.assist.get())),
            ("跟随镜头 C", self.follow, "#e5eef5", None),
            ("Mid360点云 P", self.show_cloud, "#7fe1db", None),
            ("慢放 0.5x", self.slow_mo, "#f5d782", None),
        ]:
            tk.Checkbutton(
                toggles, text=txt, variable=var, command=cmd, bg="#111922", fg=fg,
                selectcolor="#253c4c", activebackground="#111922", activeforeground=fg,
            ).pack(side="left", padx=4)

        self.status_label = label(self.status, ("Microsoft YaHei UI", 9), "#9fb7c7", pady=2)
        self.status_label.configure(wraplength=524)
        label(
            "WASD 行驶/陀螺平移 · X 小陀螺(V反转) · Space 跳跃(跨桥/跳高台) · T 自动上台阶\n"
            "F 随机倒地缓起立 · K 猛撞自救 · G 抛落自救 · Q/E 站高 · P 点云 · 1/2/3 切换E0 · 鼠标左键拖拽旋转视角",
            ("Microsoft YaHei UI", 8), "#7b96a8", pady=2,
        )

    def on_plant_change(self):
        pk = self._plant_keys[self.plant_box.current()]
        self.sim.set_plant(pk, keep_course=True)
        self.status = f"已切换物理植物: {PLANT_LABELS[pk]}"

    def on_e0_change(self):
        ek = self._e0_keys[self.e0_box.current()]
        self.policy.set_e0(ek)
        self.status = f"已热切换 E0 策略: {self.policy.e0_policies[ek][0]}"

    def on_toggle_spin(self):
        cam_yaw = math.radians(self.viewer.cam.azimuth) if self.viewer else None
        on = self.sim.toggle_spin(ref_yaw=cam_yaw)
        self.status = "小陀螺已开启 (WASD 可相对视角陀螺平移，V 反转方向)" if on else "小陀螺已关闭"

    def on_jump(self):
        self.sim.request_jump()
        self.status = "跳跃已触发 (Space)：若前方有 270mm 桥台 / 380mm 高台将自动助跑起跳！"

    def on_fallen(self):
        self.status = self.sim.trigger_fallen("RANDOM")

    def on_kick(self):
        self.status = self.sim.trigger_kick("RANDOM")

    def on_airdrop(self):
        self.status = self.sim.trigger_airdrop()

    def load_scene(self, course: str):
        self.course = course
        self.sim.load_scene(course, height=self.height.get())
        self.mission = []
        spawns = self.sim.scene_meta.get("spawns", [{"name": "默认起点"}])
        self.spawn_box.configure(values=[s["name"] for s in spawns])
        self.spawn_box.current(0)

        scr_w = self.root.winfo_screenwidth()
        scr_h = self.root.winfo_screenheight()
        mj_w = min(1310, max(820, scr_w - 600))
        mj_h = min(960, max(720, scr_h - 80))
        hide_g3 = bool(self.sim.scene_meta.get("hide_group3"))
        if self.viewer is None:
            self.viewer = Mod4v3ArenaViewport(
                self.sim.m, self.sim.d, pos=(582, 25), size=(mj_w, mj_h), hide_group3=hide_g3,
            )
        else:
            self.viewer.bind_model(self.sim.m, self.sim.d, hide_group3=hide_g3)

        x, y, yaw = self.sim.pose()
        self.viewer.align_behind(x, y, float(self.sim.d.qpos[2]), yaw)
        self.draw_heatmap()
        self.next_tick = time.monotonic()
        self.status = f"场景已加载: {course} · 左键点击地图 A* 导航，或 WASD / X / Space / F / K 直接试玩"

    def reset(self):
        self.sim.target_h = self.height.get()
        self.sim.reset_at_spawn(max(0, self.spawn_box.current()))
        if self.viewer is not None:
            x, y, yaw = self.sim.pose()
            self.viewer.align_behind(x, y, float(self.sim.d.qpos[2]), yaw)
        self.mission = []
        self.status = "已复位 · WASD 驾驶 · X 小陀螺 · Space 跳跃 · T 自动上台阶 · F 倒地缓起立 · K 猛撞"

    def goals(self):
        if self.course == "suite_rmul2027":
            return [(-2.5, 0.8), (-2.5, 2.1), (-4.7, 2.1), (-4.9, -2.3)]
        if self.course == "suite_rmuc2027":
            return [(-14.0, -4.80), (-13.6, -4.45), (-16.8, -4.85)]
        if self.course == "suite_mod4v3":
            return [(6.0, -6.0), (0.0, -6.0), (6.5, -10.0)]
        return [(4.0, 0.0), (-1.0, 0.0)]

    def assault(self):
        self.mission = []
        self.dispatch(*self.goals()[0])

    def patrol(self):
        self.mission = list(self.goals())
        goal = self.mission.pop(0)
        self.dispatch(*goal)

    def dispatch(self, x: float, y: float):
        try:
            self.sim.navigate_to(x, y, min(1.35, max(0.45, self.speed.get())))
            self.status = f"自动 A* 导航 → ({x:.2f}, {y:.2f}) · 自动上台阶 · WASD 随时接管"
        except ValueError as error:
            self.status = str(error)

    def map_click(self, event):
        x, y = self.from_canvas(event.x, event.y)
        self.mission = []
        self.dispatch(x, y)

    def draw_heatmap(self):
        m = self.sim.elevation
        h = m.h
        self.scale = min(512.0 / max(0.1, m.x[-1] - m.x[0]), 258.0 / max(0.1, m.y[-1] - m.y[0]))
        self.map_w = max(1, int((m.x[-1] - m.x[0]) * self.scale))
        self.map_h = max(1, int((m.y[-1] - m.y[0]) * self.scale))
        self.map_left = (524 - self.map_w) / 2.0
        self.map_top = (270 - self.map_h) / 2.0
        t = np.clip(np.nan_to_num(h, nan=0.0) / 0.5, 0.0, 1.0)
        colors = np.stack((30 + 65 * t, 52 + 132 * t, 66 + 95 * t), -1).astype(np.uint8)
        colors[m.blocked | ~m.traversable] = [65, 68, 85]
        colors[m.semantic == 2] = [68, 145, 140]
        colors[m.ceiling < 0.36] = [195, 148, 52]
        colors[~m.valid] = [17, 25, 34]
        image = Image.fromarray(colors[::-1]).resize((self.map_w, self.map_h), Image.Resampling.NEAREST)
        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
        self.map_image = tk.PhotoImage(data=base64.b64encode(buffer.getvalue()).decode("ascii"))
        self.canvas.delete("all")
        self.canvas.create_image(self.map_left, self.map_top, image=self.map_image, anchor="nw", tags="heatmap")

    def to_canvas(self, x: float, y: float) -> tuple[float, float]:
        m = self.sim.elevation
        return self.map_left + (x - m.x[0]) * self.scale, self.map_top + (m.y[-1] - y) * self.scale

    def from_canvas(self, x: float, y: float) -> tuple[float, float]:
        m = self.sim.elevation
        return m.x[0] + (x - self.map_left) / self.scale, m.y[-1] - (y - self.map_top) / self.scale

    def draw_markers(self):
        self.canvas.delete("live")
        path = self.sim.planned_path
        det = self.sim.mid360_detector

        if det is not None and det.dyn_blocked is not None and det.last_dyn_cells_count > 0:
            ys, xs = np.nonzero(det.dyn_blocked)
            for iy, ix in zip(ys[::8], xs[::8]):
                cx, cy = self.to_canvas(float(self.sim.elevation.x[ix]), float(self.sim.elevation.y[iy]))
                self.canvas.create_rectangle(cx - 2, cy - 2, cx + 2, cy + 2, fill="#ff5964", outline="", tags="live")

        if len(path) > 1:
            points = [v for p in path for v in self.to_canvas(*p)]
            self.canvas.create_line(*points, fill="#61deb2", width=2, tags="live")

        x, y, yaw = self.sim.pose()
        px, py = self.to_canvas(x, y)
        self.canvas.create_oval(px - 4, py - 4, px + 4, py + 4, fill="#fbdf7c", outline="", tags="live")
        self.canvas.create_line(px, py, px + 16 * math.cos(yaw), py - 16 * math.sin(yaw), fill="#fbdf7c", width=3, tags="live")

    def _populate_3d_overlays(self, scn: mj.MjvScene):
        x, y, yaw = self.sim.pose()
        path = self.sim.planned_path
        det = self.sim.mid360_detector
        eye9 = np.eye(3).ravel()

        # 1. 3D A* Navigation Path spheres + green connectors
        for i, p in enumerate(path[:140]):
            if scn.ngeom >= scn.maxgeom - 260:
                break
            z = float(self.sim.elevation.sample(*p)) + 0.035
            if not np.isfinite(z):
                continue
            mj.mjv_initGeom(
                scn.geoms[scn.ngeom], mj.mjtGeom.mjGEOM_SPHERE,
                np.array([0.028, 0.028, 0.028]), np.array([p[0], p[1], z]), eye9,
                np.array([0.2, 0.95, 0.65, 0.9], np.float32),
            )
            scn.ngeom += 1
            if i and scn.ngeom < scn.maxgeom - 260:
                q = path[i - 1]
                qz = float(self.sim.elevation.sample(*q)) + 0.035
                mj.mjv_initGeom(
                    scn.geoms[scn.ngeom], mj.mjtGeom.mjGEOM_LINE, np.zeros(3), np.zeros(3), eye9,
                    np.array([0.2, 0.95, 0.65, 0.8], np.float32),
                )
                mj.mjv_connector(scn.geoms[scn.ngeom], mj.mjtGeom.mjGEOM_LINE, 3.0, np.array([q[0], q[1], qz]), np.array([p[0], p[1], z]))
                scn.ngeom += 1

        # 2. 3D Cyan g_step stair target spheres
        for d_step, h_step in np.asarray(self.sim.last_g).reshape(2, 2):
            if h_step > 0.06 and scn.ngeom < scn.maxgeom - 240:
                xx = x + float(d_step) * math.cos(yaw)
                yy = y + float(d_step) * math.sin(yaw)
                zz = float(self.sim.elevation.sample(xx, yy)) + 0.06
                if np.isfinite(zz):
                    mj.mjv_initGeom(
                        scn.geoms[scn.ngeom], mj.mjtGeom.mjGEOM_SPHERE,
                        np.array([0.055, 0.055, 0.055]), np.array([xx, yy, zz]), eye9,
                        np.array([0.15, 0.90, 1.0, 0.92], np.float32),
                    )
                    scn.ngeom += 1

        # 3. 3D Orange g_jump obstacle marker
        gj = self.sim.last_g_jump
        if float(self.sim.last_g[1]) <= 0.05 and float(gj[2]) > 0.08 and float(gj[0]) <= 2.20 and scn.ngeom < scn.maxgeom - 230:
            xx = x + float(gj[0]) * math.cos(yaw)
            yy = y + float(gj[0]) * math.sin(yaw)
            base_z = float(self.sim.elevation.sample(x, y))
            zz = (base_z if np.isfinite(base_z) else 0.0) + float(gj[2]) + 0.04
            mj.mjv_initGeom(
                scn.geoms[scn.ngeom], mj.mjtGeom.mjGEOM_SPHERE,
                np.array([0.055, 0.055, 0.055]), np.array([xx, yy, zz]), eye9,
                np.array([1.0, 0.58, 0.15, 0.92], np.float32),
            )
            scn.ngeom += 1

        # 4. Red 3D High-Impact Kick Arrow (`K`)
        if self.sim.impact_arrow is not None:
            p0, p1, exp_t = self.sim.impact_arrow
            if time.monotonic() <= exp_t and scn.ngeom < scn.maxgeom - 220:
                mj.mjv_initGeom(
                    scn.geoms[scn.ngeom], mj.mjtGeom.mjGEOM_ARROW, np.zeros(3), np.zeros(3), eye9,
                    np.array([1.0, 0.20, 0.24, 0.95], np.float32),
                )
                mj.mjv_connector(scn.geoms[scn.ngeom], mj.mjtGeom.mjGEOM_ARROW, 0.024, p0, p1)
                scn.ngeom += 1
            elif time.monotonic() > exp_t:
                self.sim.impact_arrow = None

        # 5. Live 3D Livox Mid-360 Height-Colored Point Cloud (`P` toggle!)
        if self.show_cloud.get() and det is not None and len(det.last_points_world) > 0:
            if scn.ngeom < scn.maxgeom - 2:
                mj.mjv_initGeom(
                    scn.geoms[scn.ngeom], mj.mjtGeom.mjGEOM_SPHERE,
                    np.array([0.022, 0.022, 0.022]), self.sim.last_sensor_origin_w.astype(np.float64), eye9,
                    np.array([0.1, 0.95, 1.0, 0.95], np.float32),
                )
                scn.ngeom += 1

            pw = det.last_points_world
            d2 = (pw[:, 0] - x) ** 2 + (pw[:, 1] - y) ** 2
            near = pw[(d2 <= 14.0) & (pw[:, 2] <= 1.25)]
            if len(near) > 0:
                max_pts = min(210, max(20, scn.maxgeom - scn.ngeom - 4))
                step_k = max(1, len(near) // max_pts)
                z0 = float(self.sim.ground_z(x, y))
                sz_pt = np.array([0.015, 0.015, 0.015])
                for pt in near[::step_k]:
                    if scn.ngeom >= scn.maxgeom - 2:
                        break
                    rz = float(pt[2]) - z0
                    if 0.06 <= rz <= 0.265:
                        rgba = np.array([0.18, 0.95, 1.0, 0.90], np.float32)  # cyan: climbable stair
                    elif 0.265 < rz <= 0.415:
                        rgba = np.array([1.0, 0.64, 0.18, 0.92], np.float32)  # orange: jumpable hurdle/platform
                    elif rz > 0.415:
                        rgba = np.array([1.0, 0.34, 0.38, 0.85], np.float32)  # red: high wall / ceiling
                    else:
                        rgba = np.array([0.35, 0.85, 0.70, 0.62], np.float32)  # teal: ground plane
                    mj.mjv_initGeom(
                        scn.geoms[scn.ngeom], mj.mjtGeom.mjGEOM_SPHERE, sz_pt, pt.astype(np.float64), eye9, rgba,
                    )
                    scn.ngeom += 1

    def poll_keys(self) -> set[str]:
        hwnd = self.user.GetForegroundWindow()
        pid = wintypes.DWORD()
        self.user.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value != os.getpid():
            return set()
        keys = set()
        for k, v in VK.items():
            st = self.user.GetAsyncKeyState(v)
            if (st & 0x8000) or (k in EDGE_KEYS and (st & 0x0001)):
                keys.add(k)
        return keys

    def tick(self):
        if self.closed:
            return
        try:
            if self.viewer is not None:
                self.viewer.poll_events()
                if not self.viewer.is_running():
                    self.close()
                    return

            now = time.monotonic()
            dt_tick = 0.04 if self.slow_mo.get() else 0.02
            if now >= self.next_tick:
                keys = self.poll_keys()
                rising = keys - self.last_keyset
                if "r" in rising:
                    self.reset()
                if "p" in rising:
                    self.show_cloud.set(not self.show_cloud.get())
                if "c" in rising:
                    self.follow.set(not self.follow.get())
                if "f" in rising:
                    self.on_fallen()
                if "k" in rising:
                    self.on_kick()
                if "g" in rising:
                    self.on_airdrop()
                for digit, idx in (("1", 0), ("2", 1), ("3", 2)):
                    if digit in rising and idx < len(self._e0_keys):
                        self.e0_box.current(idx)
                        self.on_e0_change()
                self.last_keyset = keys

                self.sim.max_vx = self.speed.get()
                self.sim.target_h = self.height.get()
                cam_yaw = math.radians(self.viewer.cam.azimuth) if self.viewer else None
                self.sim.step(keys, cam_fwd_yaw=cam_yaw)
                self.height.set(round(self.sim.target_h, 3))
                self.assist.set(self.policy.assist)
                self.frame_count += 1

                if self.sim.follower is not None and self.sim.follower.done and self.mission:
                    self.dispatch(*self.mission.pop(0))

                self.next_tick = max(self.next_tick + dt_tick, now - 0.04)

                if self.viewer is not None:
                    self.viewer.render(self.sim, follow_enabled=self.follow.get(), populate_user_geoms=self._populate_3d_overlays)

                if now - self.last_hud >= 0.08:
                    x, y, yaw = self.sim.pose()
                    lm = self.sim.last_metrics
                    g = self.sim.last_g
                    gj = self.sim.last_g_jump
                    pc_total = len(self.sim.mid360_detector.last_points_world) if self.sim.mid360_detector else 0
                    pc_stair = int(self.sim.mid360_detector.last_stair_pts_count) if self.sim.mid360_detector else 0
                    self.pose_label.configure(
                        text=f"x {x:+6.2f}   y {y:+6.2f}   yaw {math.degrees(yaw):+5.0f}°   ·   Mid360 点云 {pc_total} (台阶 {pc_stair})"
                    )
                    if self.sim.route["e2"] or (g[1] <= 0.05 and gj[2] > 0.08 and gj[0] <= 2.20):
                        self.g_label.configure(
                            text=f"g_jump [{gj[0]:+.2f}, {gj[1]:+.2f}, {gj[2]:.2f}, {gj[3]:.2f}] m · Space 跳跃",
                            fg="#f7b267",
                        )
                    else:
                        self.g_label.configure(
                            text=f"g_step [{g[0]:+.2f}, {g[1]:+.2f}, {g[2]:+.2f}, {g[3]:.2f}] m",
                            fg="#7fe1db",
                        )
                    self.route_label.configure(
                        text=f"{lm['route']:7s} · v {lm['vx']:+.2f} m/s · wz {lm['wz']:+.1f} · h {lm['body_height']:.2f}m · P {lm['pitch_deg']:+.1f}° · qdw {lm['qdw']:.0f}"
                    )
                    self.event_label.configure(text=f"状态: {self.sim.event_label}")
                    self.status_label.configure(text=self.status)
                    self.action_btns["spin"].configure(bg="#2a7a78" if self.sim.spin_mode else "#1d3240")
                    self.action_btns["jump"].configure(bg="#d9822b" if self.policy.jump_active else "#2a4452")
                    self.draw_markers()
                    self.last_hud = now
        except Exception as error:
            import traceback
            traceback.print_exc()
            self.status_label.configure(text=f"错误: {error}")
            self.close()
            raise
        self.root.after(1, self.tick)

    def close(self):
        if self.closed:
            return
        self.closed = True
        self.sim.close_log()
        if self.viewer is not None:
            self.viewer.close()
        try:
            self.root.destroy()
        except Exception:
            pass


def run_smoke_suite() -> dict:
    """Headlessly verify Spin-Top, Auto Stair Climbing, Jumping, and Fallen/Kick Self-Rescue on REAL_NX_1204 vs NOMINAL_CAD."""
    policy = Mod4v3UnifiedPolicy()
    results = {}

    for plant_key in ("REAL_NX_1204", "NOMINAL_CAD"):
        sim = Mod4v3FullNavSimulation(policy, plant_key=plant_key, sensor_mode="mid360_fusion", enable_log=False)
        pr = {}

        # 1. RMUL2027 Load + Mid-360 Point Cloud + A* Nav + Spin-Top (X) + Spin-Translation on Open Flat
        sim.load_scene("suite_rmul2027", spawn_idx=0, height=0.28)
        pts = len(sim.mid360_detector.last_points_world) if sim.mid360_detector else 0
        path = sim.navigate_to(-2.5, 0.8, 1.0)
        sim.load_scene("flat", spawn_idx=0, height=0.28)
        sim.toggle_spin(ref_yaw=0.0)
        wz_list, p_list = [], []
        x0, y0, _ = sim.pose()
        for t in range(150):
            keys = {"w"} if t >= 50 else set()
            sim.step(keys, cam_fwd_yaw=0.0)
            if t >= 30:
                wz_list.append(abs(sim.last_metrics["wz"]))
                p_list.append(abs(sim.last_metrics["pitch_deg"]))
        x1, y1, _ = sim.pose()
        pr["rmul_spin"] = dict(
            mid360_pts=pts,
            astar_len=len(path),
            mean_wz=round(float(np.mean(wz_list)), 2),
            max_pitch_deg=round(float(np.max(p_list)), 1),
            trans_m=round(math.hypot(x1 - x0, y1 - y0), 2),
            upright=bool(sim.last_metrics["up_now"]),
        )

        # 2. Auto Stair Climbing: 200 mm single step (`step_20`)
        sim.load_scene("step_20", spawn_idx=0, height=0.28)
        sim.max_vx = 1.15
        stair_ticks = 0
        max_z_base = 0.0
        top_t, brk_t = 0, 0
        for t in range(260):
            keys = set() if brk_t > 0 else {"w"}
            if brk_t > 0:
                brk_t += 1
            sim.step(keys)
            if sim.route["e1"] > 0.5:
                stair_ticks += 1
            max_z_base = max(max_z_base, float(sim.d.qpos[2]))
            xs_, ys_, _ = sim.pose()
            if sim.ground_z(xs_, ys_) >= 0.18 and sim.last_metrics["up_now"]:
                top_t += 1
                if top_t >= 25 and brk_t == 0:
                    brk_t = 1
            elif brk_t == 0:
                top_t = 0
            if brk_t >= 45:
                break
        x_s, y_s, _ = sim.pose()
        gz_s = sim.ground_z(x_s, y_s)
        pr["step_20_auto"] = dict(
            e_stair_ticks=stair_ticks,
            final_x=round(x_s, 2),
            final_ground_z=round(gz_s, 3),
            max_z=round(max_z_base, 3),
            upright=bool(sim.last_metrics["up_now"]),
            climbed=bool(gz_s >= 0.18 and sim.last_metrics["up_now"]),
        )

        # 3. Auto Stair Climbing: 400 mm continuous double stair (`rm27_west_400`)
        sim.load_scene("rm27_west_400", spawn_idx=0, height=0.28)
        sim.max_vx = 1.25
        stair_ticks2 = 0
        top_t2, brk_t2 = 0, 0
        for t in range(380):
            keys = set() if brk_t2 > 0 else {"w"}
            if brk_t2 > 0:
                brk_t2 += 1
            sim.step(keys)
            if sim.route["e1"] > 0.5:
                stair_ticks2 += 1
            xd_, yd_, _ = sim.pose()
            if sim.ground_z(xd_, yd_) >= 0.36 and sim.last_metrics["up_now"]:
                top_t2 += 1
                if top_t2 >= 25 and brk_t2 == 0:
                    brk_t2 = 1
            elif brk_t2 == 0:
                top_t2 = 0
            if brk_t2 >= 45:
                break
        x_d, y_d, _ = sim.pose()
        gz_d = sim.ground_z(x_d, y_d)
        pr["double_400_auto"] = dict(
            e_stair_ticks=stair_ticks2,
            final_x=round(x_d, 2),
            final_ground_z=round(gz_d, 3),
            upright=bool(sim.last_metrics["up_now"]),
            climbed=bool(gz_d >= 0.36 and sim.last_metrics["up_now"]),
        )

        # 4. Flat Jump (`flat`, moving 1.2 m/s + Space)
        sim.load_scene("flat", spawn_idx=0, height=0.28)
        sim.max_vx = 1.2
        air_ticks = 0
        max_clear = 0.0
        for t in range(180):
            keys = {"w", "space"} if t == 35 else ({"w"} if t < 110 else set())
            sim.step(keys)
            m = sim.measure()
            if m["airborne"]:
                air_ticks += 1
            max_clear = max(max_clear, float(m["lowest"]) - float(m["ground"]))
        pr["flat_jump"] = dict(
            air_ticks=air_ticks,
            max_clearance_cm=round(max_clear * 100.0, 1),
            upright_land=bool(sim.last_metrics["up_now"]),
        )

        # 5. Obstacle Vault Jump (`suite_mod4v3` spawn 2 = 270x352 mm orange bridge, press Space ~1.4 m ahead!)
        sim.load_scene("suite_mod4v3", spawn_idx=2, height=0.28)
        sim.max_vx = 1.85
        air_br = 0
        max_clr_br = 0.0
        pressed_br = False
        for t in range(230):
            xb, _, _ = sim.pose()
            keys = {"w"} if t < 165 else set()
            if (not pressed_br) and xb >= 1.55:
                keys.add("space")
                pressed_br = True
            sim.step(keys)
            m = sim.measure()
            if m["airborne"]:
                air_br += 1
            max_clr_br = max(max_clr_br, float(m["lowest"]))
        x_br, _, _ = sim.pose()
        pr["bridge270_jump"] = dict(
            air_ticks=air_br,
            peak_lowest_cm=round(max_clr_br * 100.0, 1),
            final_x=round(x_br, 2),
            cleared=bool(x_br > 3.55 and sim.last_metrics["up_now"]),
        )

        # 5b. 380 mm Solid High Platform Jump (`suite_mod4v3` spawn 3, press Space ~1.4 m ahead!)
        sim.load_scene("suite_mod4v3", spawn_idx=3, height=0.28)
        sim.max_vx = 1.75
        air_p38 = 0
        max_clr_p38 = 0.0
        pressed_p38 = False
        for t in range(230):
            xp, _, _ = sim.pose()
            keys = {"w"} if t < 165 else set()
            if (not pressed_p38) and xp >= 1.70:
                keys.add("space")
                pressed_p38 = True
            sim.step(keys)
            m = sim.measure()
            if m["airborne"]:
                air_p38 += 1
            max_clr_p38 = max(max_clr_p38, float(m["lowest"]))
        x_p38, y_p38, _ = sim.pose()
        gz_p38 = sim.ground_z(x_p38, y_p38)
        pr["plat380_jump"] = dict(
            air_ticks=air_p38,
            peak_lowest_cm=round(max_clr_p38 * 100.0, 1),
            final_x=round(x_p38, 2),
            final_ground_z=round(gz_p38, 3),
            landed_on_top=bool(gz_p38 >= 0.35 and sim.last_metrics["up_now"]),
        )

        # 6. Random Fallen Gentle Standup (`F`) on RMUL2027
        sim.load_scene("suite_rmul2027", spawn_idx=0, height=0.28)
        sim.standup_delay_s = 0.20
        sim.trigger_fallen("belly_rear")
        for _ in range(160):
            sim.step(set())
        pr["fallen_standup"] = dict(
            standup_s=sim.event_standup_time_s,
            upright=bool(sim.last_metrics["up_now"]),
            pitch_deg=round(sim.last_metrics["pitch_deg"], 1),
        )

        results[plant_key] = pr

    out_p = ROOT / "reports" / "FULL_PLAYER_SMOKE_REPORT.json"
    out_p.parent.mkdir(parents=True, exist_ok=True)
    out_p.write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(results, indent=2, ensure_ascii=False), flush=True)
    return results


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--course", default="suite_rmul2027")
    p.add_argument("--plant", default="REAL_NX_1204", choices=list(PLANT_LABELS.keys()))
    p.add_argument("--smoke", action="store_true")
    p.add_argument("--close-stale", action="store_true")
    p.add_argument("--no-log", action="store_true")
    args = p.parse_args()
    if args.close_stale:
        close_stale()
    if args.smoke:
        run_smoke_suite()
        return
    app = Mod4v3FullPlayground(course=args.course, plant_key=args.plant, enable_log=(not args.no_log))
    print(f"[MOD4v3 FULL PLAYER] LIVE! course={args.course} plant={args.plant} stair={app.policy.stair_ckpt_name} log={app.sim.log_path}", flush=True)
    app.root.mainloop()


if __name__ == "__main__":
    main()
