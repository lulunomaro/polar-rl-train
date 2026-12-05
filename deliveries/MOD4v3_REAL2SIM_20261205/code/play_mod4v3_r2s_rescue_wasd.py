"""MOD4v3-HW300N60-SCUT-V14 (Non-Gimbal) Interactive Real-to-Sim + Self-Rescue + Gentle Standup Playground.

Features:
  - Authentic 400 Hz Real-to-Sim physics matching Orin NX hardware (REAL_NX_1204 / ADVERSARIAL_V2 / WORST_STRESS / NOMINAL_CAD)
  - Live Policy Hot-Swap A/B comparison (`1` Unified Rescue+Standup 90/96 Champion | `2` R2S-DR v2 Only | `3` Original Baseline)
  - Random Fallen Gentle Standup (`F`) + 8 specific real-world fallen poses + configurable wait-before-wakeup timer
  - High-Impact Random / Directional Kick Self-Rescue (`K`) with 3D impact arrow + strength slider
  - Random Air-Drop Tumble Self-Rescue (`G`) & Continuous Chaos Mode (`L`)
  - Responsive 50 Hz WASD driving + Spin-Top (`X`) + Stance Height (`Q/E`) + Slow-Motion (`0.25x / 0.5x / 1.0x`)
  - Dual-window dark telemetry HUD + native GLFW Hardware OpenGL MuJoCo 3D viewport with real-time waveform strip!
"""
from __future__ import annotations

import argparse
from collections import deque
import ctypes
from ctypes import wintypes
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import time
import tkinter as tk
from tkinter import ttk
import xml.etree.ElementTree as ET

import glfw
import mujoco as mj
import numpy as np
import torch

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
DONOR_SRC = Path(r"F:\RMPOLAR-RL\MOD4V4_POSTTRAIN_20261204\src_donor")
DONOR_WEIGHTS = Path(r"F:\RMPOLAR-RL\MOD4V4_POSTTRAIN_20261204\deliverable")
REAL_META = Path(r"F:\RMPOLAR-RL\MOD4_REAL2SIM_20261205\real_data\real2sim_nx_20261205\meta")

for p in (HERE, DONOR_SRC):
    s = str(p)
    if p.is_dir() and s not in sys.path:
        sys.path.insert(0, s)

from manual_fsm_model import SymmetricE0
from eval_and_export_r2s import (
    UnifiedSymmetricE0Export,
    ACTIVE_JNTS, ACT_NAMES, CLOSURE_SITES, Q_DEF, WHEEL_R, XML_PATH, DELIV_DIR,
)
from eval_and_export_drv2 import PLANT_CONFIGS_V2, init_standing_v2
from eval_and_export_rescue import FALLEN_CASES, init_fallen_data

VK = {
    **{c: ord(c.upper()) for c in "wasdqexrfkglpcv123"},
    "space": 32,
    "left": 0x25,
    "up": 0x26,
    "right": 0x27,
    "down": 0x28,
}
EDGE_KEYS = {"x", "r", "f", "k", "g", "l", "p", "c", "v", "1", "2", "3"}

FALLEN_PRESETS = [
    ("belly_rear",   "后摆趴地",   [+2.54, +0.90, +2.54, +0.90],   0.0,    0.0, 200),
    ("belly_front",  "前摆趴地",   [-0.60, -2.35, -0.60, -2.35],   0.0,    0.0, 200),
    ("tail_slump",   "尾倾-32°",   [+0.62, -1.12, +0.68, -1.08], -32.0,    0.0,  60),
    ("nose_slump",   "前倾+34°",   [+1.15, +0.05, +1.15, +0.05], +34.0,    0.0,  60),
    ("asym_side45",  "侧倒-42°",   [+2.60, +1.02, +1.60, -0.15],  -4.0,  -42.0,  70),
    ("side85_left",  "左躺-85°",   [+1.20, -0.35, +1.35, -0.25],  -8.0,  -85.0, 170),
    ("side85_right", "右躺+85°",   [+1.35, -0.25, +1.20, -0.35],  -8.0,  +85.0, 170),
    ("inverted_155", "倒扣+155°",  [+1.50, -0.20, +1.45, -0.25],  -5.0, +155.0, 190),
]

PLANT_LABELS = {
    "REAL_NX_1204": "实车辨识 REAL_NX_1204 (默认)",
    "REAL_NX_ADVERSARIAL_V2": "极端对抗 ADVERSARIAL_V2 (欠压/偏置/斜坡/丢包)",
    "REAL_NX_WORST_STRESS": "重压滞后 WORST_STRESS (3+3延迟/弱Kp)",
    "NOMINAL_CAD": "理想名义 NOMINAL_CAD (14.29kg)",
}


def close_stale_players() -> list[int]:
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
    tag = "play_mod4v3_r2s_rescue_wasd.py"
    ids = {
        int(row["ProcessId"])
        for row in records
        if int(row["ProcessId"]) not in protect
        and int(row.get("ParentProcessId") or 0) not in protect
        and tag in (row.get("CommandLine") or "")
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
        time.sleep(0.3)
        for pid_old in ids:
            subprocess.run(
                ["taskkill", "/PID", str(pid_old), "/F"],
                creationflags=subprocess.CREATE_NO_WINDOW,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
    return sorted(ids)


def prepare_playground_xml() -> Path:
    cache_dir = ROOT / "cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    out_xml = cache_dir / "mod4v3_playground_arena.xml"

    tree = ET.parse(XML_PATH)
    root = tree.getroot()
    comp = root.find("compiler")
    if comp is not None:
        comp.set("meshdir", str((XML_PATH.parent / "assets").resolve()))

    # Enhance visual quality & studio checkerboard floor
    vis = root.find("visual")
    if vis is None:
        vis = ET.SubElement(root, "visual")
    headlight = vis.find("headlight")
    if headlight is None:
        headlight = ET.SubElement(vis, "headlight")
    headlight.set("ambient", "0.28 0.30 0.34")
    headlight.set("diffuse", "0.60 0.62 0.66")
    headlight.set("specular", "0.25 0.25 0.28")

    asset = root.find("asset")
    if asset is not None:
        ET.SubElement(
            asset, "texture",
            name="skybox_grad", type="skybox", builtin="gradient",
            rgb1="0.11 0.16 0.23", rgb2="0.04 0.06 0.10", width="256", height="256",
        )
        ET.SubElement(
            asset, "texture",
            name="arena_grid_tex", type="2d", builtin="checker",
            rgb1="0.16 0.21 0.27", rgb2="0.22 0.28 0.35",
            mark="edge", markrgb="0.33 0.43 0.54", width="512", height="512",
        )
        ET.SubElement(
            asset, "material",
            name="arena_grid_mat", texture="arena_grid_tex",
            texrepeat="1 1", texuniform="true", reflectance="0.06",
            specular="0.18", shininess="0.25",
        )

    world = root.find("worldbody")
    if world is not None:
        for l in list(world.findall("light")):
            world.remove(l)
        ET.SubElement(world, "light", pos="0 -2 5", dir="0 0.3 -1", directional="true",
                      ambient="0.32 0.34 0.38", diffuse="0.85 0.85 0.88", specular="0.30 0.30 0.32", castshadow="true")
        ET.SubElement(world, "light", pos="4 4 4", dir="-1 -1 -1.2", directional="true",
                      diffuse="0.45 0.48 0.52", specular="0.15 0.15 0.18", castshadow="false")
        gnd = world.find("geom[@name='ground']")
        if gnd is not None:
            gnd.set("size", "60 60 0.1")
            gnd.set("material", "arena_grid_mat")
            gnd.attrib.pop("rgba", None)

    tree.write(out_xml, encoding="utf-8", xml_declaration=True)
    return out_xml


def build_playground_plant(arena_xml: Path, cfg: dict) -> mj.MjModel:
    m = mj.MjModel.from_xml_path(str(arena_xml))
    sl_j = mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, "left_spring2_joint")
    sr_j = mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, "right_spring2_joint")
    m.body_ipos[1, 0] += cfg["dx_com"]
    m.body_ipos[1, 1] += cfg["dy_com"]
    m.body_mass[1] *= cfg["base_mass_scale"]
    m.body_inertia[1] *= cfg["base_mass_scale"]
    m.jnt_stiffness[sl_j] *= cfg["gas_spring_l"]
    m.jnt_stiffness[sr_j] *= cfg["gas_spring_r"]
    for jn in ("left_wheel_joint", "right_wheel_joint"):
        va = m.jnt_dofadr[mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, jn)]
        m.dof_damping[va] = cfg["wheel_damping"]
        m.dof_frictionloss[va] = cfg["wheel_frictionloss"]
    for jn in ACTIVE_JNTS[:4]:
        va = m.jnt_dofadr[mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, jn)]
        m.dof_damping[va] = cfg["leg_damping"]
        m.dof_frictionloss[va] = cfg["leg_frictionloss"]
    lw_gid = mj.mj_name2id(m, mj.mjtObj.mjOBJ_GEOM, "left_tire")
    rw_gid = mj.mj_name2id(m, mj.mjtObj.mjOBJ_GEOM, "right_tire")
    gnd_gid = mj.mj_name2id(m, mj.mjtObj.mjOBJ_GEOM, "ground")
    m.geom_friction[lw_gid, 0] = cfg["tire_mu_l"]
    m.geom_friction[rw_gid, 0] = cfg["tire_mu_r"]
    m.geom_friction[gnd_gid, 0] = 0.5 * (cfg["tire_mu_l"] + cfg["tire_mu_r"])
    return m


def load_policies() -> dict[str, tuple[str, torch.nn.Module]]:
    pols = {}
    champ_p = DELIV_DIR / "e0.pt"
    if champ_p.is_file():
        pols["RESCUE_NOBONK"] = ("★ 零磕地平盘+自救+缓起立冠军 (FLAT 8/8, HITS=0)", UnifiedSymmetricE0Export(champ_p).eval())
    p3_p = ROOT / "checkpoints" / "rescue_p3_flat_focused_final_e0_rescue.pt"
    if p3_p.is_file():
        pols["RESCUE_P3_OLD"] = ("旧版 Phase-3 (急刹会磕导轮, 用于对比)", UnifiedSymmetricE0Export(p3_p).eval())
    alt_p = DELIV_DIR / "e0_drv2_upright_alt.pt"
    if alt_p.is_file():
        pols["DRV2_ALT"] = ("仅行驶稳态版 R2S-DR v2", UnifiedSymmetricE0Export(alt_p).eval())
    orig_e0 = DONOR_WEIGHTS / "e0.pt"
    orig_e0b = DONOR_WEIGHTS / "e0_base.pt"
    cal_p = REAL_META / "E0_CALIBRATION.json"
    if orig_e0.is_file() and orig_e0b.is_file() and cal_p.is_file():
        e0_ck = torch.load(orig_e0, map_location="cpu", weights_only=False)
        e0b_ck = torch.load(orig_e0b, map_location="cpu", weights_only=False)
        cal = json.loads(cal_p.read_text(encoding="utf-8"))
        pols["ORIG_E0"] = ("原始基线 ORIG_SymmetricE0 (30/96)", SymmetricE0().load_e0(e0_ck, e0b_ck).load_calibration(cal).eval())
    return pols


class Mod4v3Real2SimSim:
    """Interactive 50 Hz policy / 400 Hz Real-to-Sim physics simulator for Non-Gimbal MOD4v3."""

    def __init__(self, arena_xml: Path, policies: dict[str, tuple[str, torch.nn.Module]], enable_log: bool = True):
        self.arena_xml = arena_xml
        self.policies = policies
        self.policy_key = "RESCUE_NOBONK" if "RESCUE_NOBONK" in policies else next(iter(policies))
        self.log_fp = None
        self.log_path: Path | None = None
        if enable_log:
            log_dir = ROOT / "logs"
            log_dir.mkdir(parents=True, exist_ok=True)
            self.log_path = log_dir / f"play_{time.strftime('%Y%m%d_%H%M%S')}.csv"
            self.log_fp = self.log_path.open("w", encoding="utf-8", newline="")
            self.log_fp.write("tick,t_s,policy,plant,mode,cmd_vx,cmd_wz,cmd_h,vx,wz,z,pitch_deg,roll_deg,qdw,tau_leg,clos_mm\n")
        self.plant_key = "REAL_NX_1204"
        self.models: dict[str, mj.MjModel] = {}
        self.fallen_cache: dict[tuple[str, str], np.ndarray] = {}
        self.rng = np.random.default_rng()

        self.cmd_vx = 0.0
        self.cmd_wz = 0.0
        self.cmd_h = 0.28
        self.cmd_h_target = 0.28
        self.spin_mode = False
        self.chaos_mode = False
        self.next_chaos_t = 0.0
        self.kick_strength = 1.0
        self.standup_delay_s = 0.50

        # Active visual / event state
        self.wait_limp_ticks = 0
        self.event_label = "站立就绪"
        self.event_start_tick = 0
        self.event_standup_time_s: float | None = None
        self.event_peak_qdw = 0.0
        self.event_peak_tl = 0.0
        self.event_peak_vz = 0.0
        self.event_need_standup = False
        self.upright_streak = 0

        # Impact visual arrow (start_xyz, vec_xyz, expire_monotonic)
        self.impact_arrow: tuple[np.ndarray, np.ndarray, float] | None = None

        # Telemetry history (150 ticks = 3.0s at 50 Hz)
        self.hist_pitch = deque(maxlen=150)
        self.hist_roll = deque(maxlen=150)
        self.hist_qdw = deque(maxlen=150)
        self.hist_tl = deque(maxlen=150)
        self.hist_vx = deque(maxlen=150)

        self.tick = 0
        self.last_metrics = dict(
            mode="BALANCE", vx=0.0, wz=0.0, z=0.28, pitch=0.0, roll=0.0,
            qdw=0.0, tau_leg=0.0, clos_mm=0.0,
        )

        self.set_plant(self.plant_key, reset_standing=True)

    def _get_model(self, plant_key: str) -> mj.MjModel:
        if plant_key not in self.models:
            self.models[plant_key] = build_playground_plant(self.arena_xml, PLANT_CONFIGS_V2[plant_key])
        return self.models[plant_key]

    def set_plant(self, plant_key: str, reset_standing: bool = True):
        self.plant_key = plant_key
        self.cfg = PLANT_CONFIGS_V2[plant_key]
        self.m = self._get_model(plant_key)
        self.qadr = [self.m.jnt_qposadr[mj.mj_name2id(self.m, mj.mjtObj.mjOBJ_JOINT, n)] for n in ACTIVE_JNTS]
        self.vadr = [self.m.jnt_dofadr[mj.mj_name2id(self.m, mj.mjtObj.mjOBJ_JOINT, n)] for n in ACTIVE_JNTS]
        self.aids = [mj.mj_name2id(self.m, mj.mjtObj.mjOBJ_ACTUATOR, n) for n in ACT_NAMES]
        self.s_pairs = [(mj.mj_name2id(self.m, mj.mjtObj.mjOBJ_SITE, a),
                         mj.mj_name2id(self.m, mj.mjtObj.mjOBJ_SITE, b)) for a, b in CLOSURE_SITES]
        self.q_off = np.array(self.cfg["q_zero_off"], dtype=np.float64)
        self.total_mass = float(self.m.body_mass.sum())
        self.slope_fx = self.total_mass * 9.81 * math.sin(math.radians(self.cfg["slope_deg"]))
        self.imu_p_rad = math.radians(self.cfg["imu_pitch_deg"])
        self.imu_r_rad = math.radians(self.cfg["imu_roll_deg"])
        if reset_standing or not hasattr(self, "d"):
            self.reset_standing()

    def _reset_controller_buffers(self, is_fallen: bool = False):
        q_enc0 = np.array([self.d.qpos[self.qadr[i]] + self.q_off[i] for i in range(4)], dtype=np.float64)
        a0 = np.zeros(6, dtype=np.float32)
        if is_fallen:
            a0[:4] = np.clip((((q_enc0 - Q_DEF[:4] + math.pi) % (2.0 * math.pi) - math.pi) * 2.0), -6.0, 6.0)
        self.act_fifo = [a0.copy() for _ in range(10)]
        self.tau_fifo = [np.zeros(6, dtype=np.float64) for _ in range(8)]
        self.p_des_hold = q_enc0.copy()
        self.wh_tau_filt = np.zeros(2, dtype=np.float64)
        self.gyro_filt = self.d.qvel[3:6].copy()
        self.prev_a = a0.copy()
        self.last_sensor = None

    def _begin_event(self, label: str, need_standup: bool = False):
        self.event_label = label
        self.event_start_tick = self.tick
        self.event_standup_time_s = None
        self.event_peak_qdw = 0.0
        self.event_peak_tl = 0.0
        self.event_peak_vz = 0.0
        self.event_need_standup = need_standup
        self.upright_streak = 0

    def reset_standing(self, keep_xy: bool = False):
        old_xy = self.d.qpos[:2].copy() if (keep_xy and hasattr(self, "d")) else np.zeros(2)
        self.d = init_standing_v2(self.m, self.cmd_h_target)
        if keep_xy:
            self.d.qpos[0] = old_xy[0]
            self.d.qpos[1] = old_xy[1]
        mj.mj_forward(self.m, self.d)
        self.cmd_h = self.cmd_h_target
        self.cmd_vx = 0.0
        self.cmd_wz = 0.0
        self.spin_mode = False
        self.wait_limp_ticks = 0
        self._reset_controller_buffers(is_fallen=False)
        self._begin_event("站立复位", need_standup=False)

    def _get_fallen_preset_qpos(self, preset_key: str) -> np.ndarray:
        ck = (self.plant_key, preset_key)
        if ck not in self.fallen_cache:
            match = [p for p in FALLEN_PRESETS if p[0] == preset_key][0]
            _, _, ql, pd, rd, st = match
            d0 = init_fallen_data(self.m, ql, pd, rd, st)
            self.fallen_cache[ck] = d0.qpos.copy()
        return self.fallen_cache[ck].copy()

    def spawn_fallen_pose(self, preset_key: str | None = None, random_yaw: bool = True):
        """Spawn the robot in a physically-settled fallen pose at its current (x, y) and trigger gentle standup!"""
        cur_xy = self.d.qpos[:2].copy() if hasattr(self, "d") else np.zeros(2)
        if preset_key is None:
            # Random across all 7 physically-recoverable real-world fallen classes!
            choices = [p[0] for p in FALLEN_PRESETS[:-1]]
            preset_key = str(self.rng.choice(choices))
            # 35% chance to synthesize a brand-new perturbed random fall pose on the fly!
            if self.rng.random() < 0.35:
                cat = int(self.rng.integers(0, 4))
                if cat == 0:  # random belly rear/front
                    sgn = 1.0 if self.rng.random() < 0.65 else -1.0
                    qr = float(self.rng.uniform(0.4, 1.05)) if sgn > 0 else float(self.rng.uniform(-2.4, -1.7))
                    dl = float(self.rng.uniform(1.15, 1.65))
                    ql = [qr + dl, qr, qr + dl + float(self.rng.uniform(-0.15, 0.15)), qr + float(self.rng.uniform(-0.15, 0.15))]
                    pd, rd, st = float(self.rng.uniform(-18, 18)), float(self.rng.uniform(-15, 15)), 150
                    label = "随机趴地倒地"
                elif cat == 1:  # random slump
                    qr = float(self.rng.uniform(-1.15, 0.25))
                    dl = float(self.rng.uniform(0.65, 1.55))
                    ql = [qr + dl, qr, qr + dl + float(self.rng.uniform(-0.2, 0.2)), qr + float(self.rng.uniform(-0.2, 0.2))]
                    sgn = 1.0 if self.rng.random() < 0.5 else -1.0
                    pd, rd, st = sgn * float(self.rng.uniform(25, 46)), float(self.rng.uniform(-14, 14)), 55
                    label = f"随机{'前' if sgn > 0 else '尾'}倾倒地({pd:+.0f}°)"
                else:  # random asymmetric side fall (35..90 deg)
                    qr1 = float(self.rng.uniform(-1.2, 0.9))
                    qr2 = float(self.rng.uniform(-1.2, 0.9))
                    ql = [qr1 + float(self.rng.uniform(0.7, 1.6)), qr1, qr2 + float(self.rng.uniform(0.7, 1.6)), qr2]
                    sgn = 1.0 if self.rng.random() < 0.5 else -1.0
                    pd, rd, st = float(self.rng.uniform(-16, 16)), sgn * float(self.rng.uniform(38, 88)), 120
                    label = f"随机{'右' if sgn > 0 else '左'}侧倒({rd:+.0f}°)"
                d_new = init_fallen_data(self.m, ql, pd, rd, st)
                qp = d_new.qpos.copy()
            else:
                qp = self._get_fallen_preset_qpos(preset_key)
                cn = [p[1] for p in FALLEN_PRESETS if p[0] == preset_key][0]
                label = f"随机倒地 · {cn}"
        else:
            qp = self._get_fallen_preset_qpos(preset_key)
            cn = [p[1] for p in FALLEN_PRESETS if p[0] == preset_key][0]
            label = f"指定倒地 · {cn}"

        if random_yaw:
            yf = float(self.rng.uniform(-math.pi, math.pi))
            cy, sy = math.cos(0.5 * yf), math.sin(0.5 * yf)
            fw, fx, fy, fz = qp[3], qp[4], qp[5], qp[6]
            qp[3] = cy * fw - sy * fz
            qp[4] = cy * fx - sy * fy
            qp[5] = cy * fy + sy * fx
            qp[6] = cy * fz + sy * fw

        qp[0] = float(np.clip(cur_xy[0], -18.0, 18.0))
        qp[1] = float(np.clip(cur_xy[1], -18.0, 18.0))
        self.d = mj.MjData(self.m)
        self.d.qpos[:] = qp
        self.d.qvel[:] = 0.0
        mj.mj_forward(self.m, self.d)
        self.spin_mode = False
        self.cmd_vx = 0.0
        self.cmd_wz = 0.0
        self.wait_limp_ticks = int(round(self.standup_delay_s * 50.0))
        self._reset_controller_buffers(is_fallen=True)
        self._begin_event(label, need_standup=True)

    def spawn_air_drop(self):
        """Drop robot from random 0.55..0.85m height with random roll/pitch/spin so it lands & self-rescues!"""
        cur_xy = self.d.qpos[:2].copy()
        d0 = init_standing_v2(self.m, float(self.rng.uniform(0.22, 0.36)))
        qp = d0.qpos.copy()
        qp[0] = float(np.clip(cur_xy[0], -18.0, 18.0))
        qp[1] = float(np.clip(cur_xy[1], -18.0, 18.0))
        qp[2] = float(self.rng.uniform(0.58, 0.86))
        pd = float(self.rng.uniform(-42.0, 42.0))
        rd = float(self.rng.uniform(-72.0, 72.0))
        yd = float(self.rng.uniform(-180.0, 180.0))
        cp, sp = math.cos(math.radians(pd) * 0.5), math.sin(math.radians(pd) * 0.5)
        cr, sr = math.cos(math.radians(rd) * 0.5), math.sin(math.radians(rd) * 0.5)
        cy, sy = math.cos(math.radians(yd) * 0.5), math.sin(math.radians(yd) * 0.5)
        qp[3] = cr * cp * cy + sr * sp * sy
        qp[4] = sr * cp * cy - cr * sp * sy
        qp[5] = cr * sp * cy + sr * cp * sy
        qp[6] = cr * cp * sy - sr * sp * cy
        self.d = mj.MjData(self.m)
        self.d.qpos[:] = qp
        self.d.qvel[:] = 0.0
        self.d.qvel[0] = float(self.rng.uniform(-0.8, 0.8))
        self.d.qvel[1] = float(self.rng.uniform(-0.6, 0.6))
        self.d.qvel[3] = float(self.rng.uniform(-2.0, 2.0))
        self.d.qvel[4] = float(self.rng.uniform(-2.0, 2.0))
        mj.mj_forward(self.m, self.d)
        self.wait_limp_ticks = 0
        self._reset_controller_buffers(is_fallen=True)
        self._begin_event(f"高空抛落自救 (z={qp[2]:.2f}m, r={rd:+.0f}°)", need_standup=True)

    def apply_kick(self, direction: str = "random"):
        """Apply a high-impact velocity + angular shock in world/body frame and draw 3D force arrow."""
        s = float(self.kick_strength)
        r = self.d.xmat[1].reshape(3, 3)
        fwd = r[:, 0]
        left = r[:, 1]
        if direction == "random":
            direction = str(self.rng.choice(["fwd", "rev", "left", "right", "oblique"]))
        if direction == "fwd":
            dv_body = np.array([+1.65 * s, 0.0, 0.18 * s])
            dw = np.array([0.0, +3.6 * s, 0.0])
            tag = "前向猛撞"
        elif direction == "rev":
            dv_body = np.array([-1.65 * s, 0.0, 0.18 * s])
            dw = np.array([0.0, -3.6 * s, 0.0])
            tag = "后方追尾撞"
        elif direction == "left":
            dv_body = np.array([0.0, +1.05 * s, 0.15 * s])
            dw = np.array([+3.7 * s, 0.0, 0.0])
            tag = "右侧猛撞"
        elif direction == "right":
            dv_body = np.array([0.0, -1.05 * s, 0.15 * s])
            dw = np.array([-3.7 * s, 0.0, 0.0])
            tag = "左侧猛撞"
        else:
            ang = float(self.rng.uniform(-math.pi, math.pi))
            dv_body = np.array([1.45 * s * math.cos(ang), 0.95 * s * math.sin(ang), 0.22 * s])
            dw = np.array([3.2 * s * math.sin(ang), 3.4 * s * math.cos(ang), float(self.rng.uniform(-1.5, 1.5))])
            tag = "斜向翻滚猛撞"

        dv_world = fwd * dv_body[0] + left * dv_body[1] + np.array([0.0, 0.0, dv_body[2]])
        self.d.qvel[0:3] += dv_world
        self.d.qvel[3:6] += dw

        p_base = self.d.xpos[1].copy()
        arrow_dir = dv_world / max(1e-3, float(np.linalg.norm(dv_world)))
        arrow_len = float(np.clip(0.55 * s, 0.35, 1.10))
        self.impact_arrow = (p_base - arrow_dir * (arrow_len + 0.12), arrow_dir * arrow_len, time.monotonic() + 0.85)
        self.wait_limp_ticks = 0
        self._begin_event(f"{tag} ({s:.1f}x)", need_standup=False)

    def step_50hz(self, cmd_vx: float, cmd_wz: float, cmd_h_target: float):
        self.cmd_vx = float(cmd_vx)
        self.cmd_wz = float(cmd_wz)
        self.cmd_h_target = float(np.clip(cmd_h_target, 0.20, 0.40))
        dh = float(np.clip(self.cmd_h_target - self.cmd_h, -0.003, 0.003))
        self.cmd_h += dh

        if self.chaos_mode and time.monotonic() >= self.next_chaos_t:
            self.apply_kick("random")
            self.next_chaos_t = time.monotonic() + 2.4

        # Check limp wait period after spawning fallen so user clearly observes grounded pose before wakeup!
        limp_now = self.wait_limp_ticks > 0
        if limp_now:
            self.wait_limp_ticks -= 1
            if self.wait_limp_ticks == 0:
                self._reset_controller_buffers(is_fallen=True)
                self.event_start_tick = self.tick  # start standup timer at policy wakeup!

        # Build exact 35D observation
        r = self.d.xmat[1].reshape(3, 3)
        g_body = r.T @ np.array([0.0, 0.0, -1.0])
        g_obs = g_body + np.array([self.imu_p_rad, self.imu_r_rad, 0.0])
        g_obs /= max(1e-6, float(np.linalg.norm(g_obs)))
        q_enc = np.array([((self.d.qpos[self.qadr[i]] + self.q_off[i] - Q_DEF[i] + math.pi) % (2.0 * math.pi) - math.pi)
                          for i in range(4)])
        qd_enc = np.array([self.d.qvel[self.vadr[i]] * 0.1 for i in range(6)])
        sensor_now = np.concatenate([self.gyro_filt * 0.5, g_obs, q_enc, np.zeros(2), qd_enc]).astype(np.float32)

        if self.last_sensor is not None and self.cfg["drop_prob"] > 0.0 and self.rng.random() < self.cfg["drop_prob"]:
            sensor_used = self.last_sensor
        else:
            sensor_used = sensor_now
        self.last_sensor = sensor_used

        obs = np.zeros(35, dtype=np.float32)
        obs[0] = 0.0 if limp_now else self.cmd_vx
        obs[2] = 0.0 if limp_now else self.cmd_wz
        obs[3] = 5.0 * self.cmd_h
        obs[4:22] = sensor_used
        obs[22:28] = self.prev_a
        obs[28] = 1.0

        pol = self.policies[self.policy_key][1]
        if limp_now:
            new_a = self.prev_a.copy()
        else:
            with torch.no_grad():
                new_a = pol(torch.from_numpy(obs)[None])[0].numpy().astype(np.float32)
            self.prev_a = new_a.copy()

        ad = int(self.cfg["act_delay"])
        cd = int(self.cfg["can_delay"])
        if self.cfg["jitter"]:
            u = self.rng.random()
            ad = int(np.clip(ad + (2 if u < 0.04 else (1 if u < 0.24 else (-1 if u < 0.38 else 0))), 0, 7))
            u2 = self.rng.random()
            cd = int(np.clip(cd + (1 if u2 < 0.20 else (-1 if u2 < 0.32 else 0)), 0, 5))

        sub_max_qdw = 0.0
        sub_max_tl = 0.0
        sub_max_vz = 0.0
        for sub in range(8):
            raw_g = self.d.qvel[3:6].copy()
            ga = self.cfg["gyro_lpf_alpha"]
            self.gyro_filt[:2] = (1.0 - ga) * self.gyro_filt[:2] + ga * raw_g[:2]
            self.gyro_filt[2] = raw_g[2]

            if limp_now:
                tau_apply = np.zeros(6)
            else:
                self.act_fifo.append(new_a)
                self.act_fifo.pop(0)
                a_now = self.act_fifo[-1 - ad]
                if self.cfg["stagger_legs"]:
                    leg_slot = (self.tick * 8 + sub) % 4
                    for fi, ri in [(0, 1), (2, 3)]:
                        fg = Q_DEF[fi] + 0.5 * a_now[fi]
                        rg = Q_DEF[ri] + 0.5 * a_now[ri]
                        delta = float(np.clip(fg - rg, 0.17265192458887935, 1.7508937980913823))
                        if leg_slot == fi:
                            self.p_des_hold[fi] = rg + delta
                        if leg_slot == ri:
                            self.p_des_hold[ri] = rg
                else:
                    if sub % 4 == 0:
                        for fi, ri in [(0, 1), (2, 3)]:
                            fg = Q_DEF[fi] + 0.5 * a_now[fi]
                            rg = Q_DEF[ri] + 0.5 * a_now[ri]
                            delta = float(np.clip(fg - rg, 0.17265192458887935, 1.7508937980913823))
                            self.p_des_hold[fi] = rg + delta
                            self.p_des_hold[ri] = rg

                tau_now = np.zeros(6)
                for i in range(4):
                    qi_enc = self.d.qpos[self.qadr[i]] + self.q_off[i]
                    qdi = self.d.qvel[self.vadr[i]]
                    raw_t = self.cfg["leg_kp"] * (self.p_des_hold[i] - qi_enc) - self.cfg["leg_kd"] * qdi
                    hi = min(max(53.333333 * (1.0 - qdi / 16.75516), 0.0), self.cfg["leg_plateau"]) * self.cfg["leg_gain"]
                    lo = max(min(-53.333333 * (1.0 + qdi / 16.75516), 0.0), -self.cfg["leg_plateau"]) * self.cfg["leg_gain"]
                    tau_now[i] = np.clip(raw_t * self.cfg["leg_gain"], lo, hi)
                for wi, i in enumerate((4, 5)):
                    qdi = self.d.qvel[self.vadr[i]]
                    v_t = float(np.clip(10.0 * a_now[i], -150.0, 150.0))
                    raw_t = self.cfg["wh_kd"] * (v_t - qdi)
                    wa = self.cfg["wh_lpf_alpha"]
                    self.wh_tau_filt[wi] = (1.0 - wa) * self.wh_tau_filt[wi] + wa * raw_t
                    eff = self.cfg["wh_gain"] * (self.cfg["wh_brk_gain"] if (self.wh_tau_filt[wi] * qdi < 0.0 and abs(qdi) > 2.0) else 1.0)
                    hi = min(max(self.cfg["wh_stall"] * (1.0 - qdi / self.cfg["wh_noload"]), 0.0), self.cfg["wh_plateau"])
                    lo = max(min(-self.cfg["wh_stall"] * (1.0 + qdi / self.cfg["wh_noload"]), 0.0), -self.cfg["wh_plateau"])
                    tau_now[i] = np.clip(self.wh_tau_filt[wi] * eff, lo, hi)

                self.tau_fifo.append(tau_now)
                self.tau_fifo.pop(0)
                tau_apply = self.tau_fifo[-1 - cd]

            for i in range(6):
                self.d.ctrl[self.aids[i]] = tau_apply[i]
            self.d.xfrc_applied[1, 0] = self.slope_fx
            mj.mj_step(self.m, self.d)
            sub_max_qdw = max(sub_max_qdw, abs(float(self.d.qvel[self.vadr[4]])), abs(float(self.d.qvel[self.vadr[5]])))
            sub_max_tl = max(sub_max_tl, float(np.max(np.abs(tau_apply[:4]))))
            sub_max_vz = max(sub_max_vz, abs(float(self.d.qvel[2])))

        # Safety reset if numerical blowup or ran off 55m arena
        if (not np.isfinite(self.d.qpos).all()) or (abs(self.d.qpos[0]) > 54.0) or (abs(self.d.qpos[1]) > 54.0):
            self.reset_standing(keep_xy=False)
            return

        self.tick += 1
        r = self.d.xmat[1].reshape(3, 3)
        vx_body = float(r[:, 0] @ self.d.qvel[0:3])
        wz = float(self.d.qvel[5])
        z = float(self.d.qpos[2])
        pitch_deg = math.degrees(math.asin(float(np.clip(-r[2, 0], -1.0, 1.0))))
        roll_deg = math.degrees(math.atan2(float(r[2, 1]), float(r[2, 2])))
        clos_mm = 1000.0 * max(float(np.linalg.norm(self.d.site_xpos[a] - self.d.site_xpos[b])) for a, b in self.s_pairs)

        if not limp_now:
            self.event_peak_qdw = max(self.event_peak_qdw, sub_max_qdw)
            self.event_peak_tl = max(self.event_peak_tl, sub_max_tl)
            self.event_peak_vz = max(self.event_peak_vz, sub_max_vz)

        up_now = (abs(pitch_deg) < 15.0) and (abs(roll_deg) < 12.0) and (z > 0.215)
        if not limp_now and self.event_need_standup:
            if up_now:
                self.upright_streak += 1
                if self.event_standup_time_s is None and self.upright_streak >= 20:
                    self.event_standup_time_s = round((self.tick - self.event_start_tick - 20) * 0.02, 2)
            else:
                self.upright_streak = 0

        if limp_now:
            mode = f"FALLEN WAIT ({self.wait_limp_ticks * 0.02:.2f}s)"
        elif not up_now:
            mode = "GENTLE STANDUP" if self.event_need_standup else "SELF-RESCUE"
        elif self.spin_mode or abs(self.cmd_wz) > 2.2:
            mode = "SPIN TOP"
        elif abs(self.cmd_vx) > 0.05 or abs(self.cmd_wz) > 0.05:
            mode = "DRIVING"
        else:
            mode = "BALANCING"

        self.hist_pitch.append(pitch_deg)
        self.hist_roll.append(roll_deg)
        self.hist_qdw.append(sub_max_qdw)
        self.hist_tl.append(sub_max_tl)
        self.hist_vx.append(vx_body)
        self.last_metrics = dict(
            mode=mode, vx=vx_body, wz=wz, z=z, pitch=pitch_deg, roll=roll_deg,
            qdw=sub_max_qdw, tau_leg=sub_max_tl, clos_mm=clos_mm, up_now=up_now,
        )
        if self.log_fp is not None:
            self.log_fp.write(
                f"{self.tick},{self.tick*0.02:.2f},{self.policy_key},{self.plant_key},{mode},"
                f"{self.cmd_vx:.3f},{self.cmd_wz:.3f},{self.cmd_h:.3f},"
                f"{vx_body:.3f},{wz:.3f},{z:.4f},{pitch_deg:.2f},{roll_deg:.2f},"
                f"{sub_max_qdw:.2f},{sub_max_tl:.2f},{clos_mm:.3f}\n"
            )
            if self.tick % 50 == 0:
                self.log_fp.flush()

    def close_log(self):
        if self.log_fp is not None:
            try:
                self.log_fp.flush()
                self.log_fp.close()
            except Exception:
                pass
            self.log_fp = None


class Mod4v3GLViewport:
    """Clean hardware OpenGL GLFW + MuJoCo 3D viewport with mouse orbit/zoom, chase-follow, & 3D force arrows."""

    def __init__(self, m: mj.MjModel, d: mj.MjData, pos=(490, 25), size=(1360, 900)):
        if not glfw.init():
            raise RuntimeError("glfw.init() failed")
        glfw.window_hint(glfw.SAMPLES, 4)
        glfw.window_hint(glfw.VISIBLE, glfw.TRUE)
        glfw.window_hint(glfw.AUTO_ICONIFY, glfw.FALSE)
        self.win = glfw.create_window(int(size[0]), int(size[1]), "MOD4v3 无云台 · Real2Sim 自救与缓起立 3D 视口", None, None)
        if not self.win:
            raise RuntimeError("glfw.create_window() failed")
        glfw.set_window_pos(self.win, int(pos[0]), int(pos[1]))
        glfw.make_context_current(self.win)
        glfw.swap_interval(0)

        self.closed = False
        self.chase_follow = True
        self.show_collision = False
        self.cam = mj.MjvCamera()
        self.opt = mj.MjvOption()
        self.pert = mj.MjvPerturb()
        mj.mjv_defaultCamera(self.cam)
        mj.mjv_defaultOption(self.opt)
        self.cam.type = mj.mjtCamera.mjCAMERA_FREE
        self.cam.azimuth = 135.0
        self.cam.elevation = -22.0
        self.cam.distance = 2.45
        self.cam.lookat[:] = [0.0, 0.0, 0.25]
        self.pan_offset = np.zeros(3, dtype=np.float64)
        self.lookat_smooth = np.array([0.0, 0.0, 0.25], dtype=np.float64)

        self._drag_btn = None
        self._last_xy = (0.0, 0.0)
        self.scn = None
        self.con = None
        self.bind_model(m, d)

        glfw.set_mouse_button_callback(self.win, self._cb_mouse)
        glfw.set_cursor_pos_callback(self.win, self._cb_cursor)
        glfw.set_scroll_callback(self.win, self._cb_scroll)

    def bind_model(self, m: mj.MjModel, d: mj.MjData):
        glfw.make_context_current(self.win)
        self.m = m
        self.d = d
        self.opt.geomgroup[2] = 1  # Visual CAD meshes ON
        self.opt.geomgroup[3] = 1 if self.show_collision else 0  # Collision proxies toggleable
        self.opt.sitegroup[4] = 0
        self.scn = mj.MjvScene(m, maxgeom=4000)
        self.con = mj.MjrContext(m, mj.mjtFontScale.mjFONTSCALE_150.value)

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
        self.cam.distance = float(np.clip(self.cam.distance * (0.90 ** yoff), 1.0, 8.0))

    def _add_arrow(self, p0: np.ndarray, p1: np.ndarray, radius: float, rgba):
        if self.scn.ngeom >= self.scn.maxgeom:
            return
        g = self.scn.geoms[self.scn.ngeom]
        mj.mjv_initGeom(g, mj.mjtGeom.mjGEOM_ARROW, np.zeros(3), np.zeros(3), np.eye(3).ravel(), np.array(rgba, dtype=np.float32))
        mj.mjv_connector(g, mj.mjtGeom.mjGEOM_ARROW, float(radius), np.asarray(p0, dtype=np.float64), np.asarray(p1, dtype=np.float64))
        self.scn.ngeom += 1

    def render(self, sim: Mod4v3Real2SimSim):
        if self.closed:
            return False
        if glfw.window_should_close(self.win):
            self.closed = True
            return False
        glfw.poll_events()
        glfw.make_context_current(self.win)
        w, h = glfw.get_framebuffer_size(self.win)
        if w <= 0 or h <= 0:
            return True

        if sim.m is not self.m:
            self.bind_model(sim.m, sim.d)
        self.d = sim.d
        self.opt.geomgroup[3] = 1 if self.show_collision else 0
        base_pos = sim.d.xpos[1].copy()
        target = np.array([base_pos[0], base_pos[1], max(0.18, min(0.45, base_pos[2]))], dtype=np.float64) + self.pan_offset
        if self.chase_follow:
            self.lookat_smooth = 0.84 * self.lookat_smooth + 0.16 * target
            self.cam.lookat[:] = self.lookat_smooth

        mj.mjv_updateScene(sim.m, sim.d, self.opt, self.pert, self.cam, mj.mjtCatBit.mjCAT_ALL.value, self.scn)

        # Draw 3D Commanded Velocity Arrow (Cyan)
        if abs(sim.cmd_vx) > 0.08:
            r = sim.d.xmat[1].reshape(3, 3)
            fwd = r[:, 0].copy()
            fwd[2] = 0.0
            nrm = float(np.linalg.norm(fwd))
            if nrm > 1e-3:
                fwd /= nrm
                p0 = np.array([base_pos[0], base_pos[1], 0.04])
                p1 = p0 + fwd * (0.28 * sim.cmd_vx)
                self._add_arrow(p0, p1, 0.016, [0.15, 0.85, 1.0, 0.85])

        # Draw 3D High-Impact Kick Arrow (Bright Crimson/Orange)
        if sim.impact_arrow is not None:
            p0, vec, t_exp = sim.impact_arrow
            if time.monotonic() < t_exp:
                self._add_arrow(p0, p0 + vec, 0.028, [1.0, 0.22, 0.12, 0.95])
            else:
                sim.impact_arrow = None

        rect = mj.MjrRect(0, 0, w, h)
        mj.mjr_render(rect, self.scn, self.con)

        # Native crisp MuJoCo HUD overlay inside the 3D window
        lm = sim.last_metrics
        pol_name = sim.policies[sim.policy_key][0]
        su_str = f"{sim.event_standup_time_s:.2f}s" if sim.event_standup_time_s is not None else ("--")
        tl_left = (
            f"MODE\nPOLICY\nPLANT\nSPEED\nHEIGHT\nATTITUDE\nWHEEL MAX\nLEG TORQUE\nSTANDUP T"
        )
        tl_right = (
            f"{lm['mode']}\n"
            f"{sim.policy_key}\n"
            f"{sim.plant_key}\n"
            f"{lm['vx']:+.2f} / {sim.cmd_vx:+.2f} m/s\n"
            f"{lm['z']:.3f} / {sim.cmd_h:.2f} m\n"
            f"P {lm['pitch']:+5.1f} deg | R {lm['roll']:+5.1f} deg\n"
            f"{lm['qdw']:4.1f} (peak {sim.event_peak_qdw:4.1f}) rad/s\n"
            f"{lm['tau_leg']:4.1f} (peak {sim.event_peak_tl:4.1f}) Nm\n"
            f"{su_str}"
        )
        mj.mjr_overlay(mj.mjtFont.mjFONT_NORMAL.value, mj.mjtGridPos.mjGRID_TOPLEFT.value, rect, tl_left, tl_right, self.con)

        bot_str = "[WASD] Drive | [X] Spin | [Q/E] Height | [F] Random Fall Standup | [K] Random Kick | [G] Air Drop | [L] Chaos | [R] Reset | [1/2/3] Policy A/B"
        mj.mjr_overlay(mj.mjtFont.mjFONT_NORMAL.value, mj.mjtGridPos.mjGRID_BOTTOMLEFT.value, rect, bot_str, "", self.con)

        glfw.swap_buffers(self.win)
        return True

    def close(self):
        if not self.closed:
            self.closed = True
            try:
                glfw.destroy_window(self.win)
            except Exception:
                pass
        try:
            glfw.terminate()
        except Exception:
            pass


class PlaygroundApp:
    def __init__(self, sim: Mod4v3Real2SimSim):
        self.sim = sim
        self.user32 = ctypes.windll.user32
        self.prev_keys = {k: False for k in VK}
        self.paused = False
        self.time_scale = 1.0
        self.sim_accum = 0.0
        self.last_wall = time.monotonic()

        # Create Tkinter root BEFORE GLFW OpenGL window (prevents Windows Win32/Tk/GLFW init deadlock!)
        self.root = tk.Tk()
        self.root.title("MOD4v3 无云台 · Real2Sim 自救与随机倒地缓起立控制台")
        self.root.geometry("465x900+15+25")
        self.root.configure(bg="#111922")
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        self._build_ui()
        self.root.update()
        self.vp = Mod4v3GLViewport(sim.m, sim.d)
        self.vp.render(self.sim)
        print("[MOD4v3 PLAYER] Both HUD and 3D OpenGL windows are LIVE!", flush=True)
        self.root.after(10, self._loop)

    def _build_ui(self):
        bg = "#111922"
        card = "#182330"
        fg = "#E6EDF3"
        muted = "#8BA0B5"

        hdr = tk.Frame(self.root, bg="#0C131A", pady=8, padx=12)
        hdr.pack(fill="x")
        tk.Label(hdr, text="MOD4v3 无云台 · Real2Sim 试玩控制台", bg="#0C131A", fg="#4CC9F0",
                 font=("Microsoft YaHei UI", 12, "bold")).pack(anchor="w")
        tk.Label(hdr, text="零磕地平盘 (FLAT 8/8, HITS=0, 急刹6°) + R2S-DR v2 + 自救 + 随机倒地缓起立",
                 bg="#0C131A", fg=muted, font=("Microsoft YaHei UI", 8)).pack(anchor="w")

        # 1. Policy & Plant Selector Card
        c1 = tk.Frame(self.root, bg=card, padx=10, pady=8)
        c1.pack(fill="x", padx=10, pady=(8, 4))

        tk.Label(c1, text="策略实时热切换 (按键 1 / 2 / 3)", bg=card, fg=muted, font=("Microsoft YaHei UI", 8, "bold")).pack(anchor="w")
        self.pol_var = tk.StringVar(value=self.sim.policies[self.sim.policy_key][0])
        pol_vals = [v[0] for v in self.sim.policies.values()]
        self.pol_cb = ttk.Combobox(c1, textvariable=self.pol_var, values=pol_vals, state="readonly")
        self.pol_cb.pack(fill="x", pady=(2, 6))
        self.pol_cb.bind("<<ComboboxSelected>>", self._on_policy_select)

        tk.Label(c1, text="实车动力学环境 (Real-to-Sim Plant)", bg=card, fg=muted, font=("Microsoft YaHei UI", 8, "bold")).pack(anchor="w")
        self.plant_var = tk.StringVar(value=PLANT_LABELS[self.sim.plant_key])
        self.plant_cb = ttk.Combobox(c1, textvariable=self.plant_var, values=list(PLANT_LABELS.values()), state="readonly")
        self.plant_cb.pack(fill="x", pady=(2, 0))
        self.plant_cb.bind("<<ComboboxSelected>>", self._on_plant_select)

        # 2. Core Showcase Buttons (Random Fall / Random Kick / Air Drop / Chaos)
        c2 = tk.Frame(self.root, bg=card, padx=10, pady=8)
        c2.pack(fill="x", padx=10, pady=4)
        tk.Label(c2, text="核心自救与倒地考验功能", bg=card, fg="#FFB703", font=("Microsoft YaHei UI", 9, "bold")).pack(anchor="w", pady=(0, 5))

        row_a = tk.Frame(c2, bg=card)
        row_a.pack(fill="x", pady=2)
        tk.Button(row_a, text="🎲 随机倒地缓起立 [F]", bg="#D97706", fg="white", activebackground="#B45309",
                  relief="flat", font=("Microsoft YaHei UI", 9, "bold"), pady=6,
                  command=lambda: self.sim.spawn_fallen_pose(None)).pack(side="left", expand=True, fill="x", padx=(0, 3))
        tk.Button(row_a, text="💥 随机猛撞自救 [K]", bg="#DC2626", fg="white", activebackground="#B91C1C",
                  relief="flat", font=("Microsoft YaHei UI", 9, "bold"), pady=6,
                  command=lambda: self.sim.apply_kick("random")).pack(side="left", expand=True, fill="x", padx=(3, 0))

        row_b = tk.Frame(c2, bg=card)
        row_b.pack(fill="x", pady=2)
        tk.Button(row_b, text="🪂 高空抛落自救 [G]", bg="#0284C7", fg="white", activebackground="#0369A1",
                  relief="flat", font=("Microsoft YaHei UI", 9, "bold"), pady=5,
                  command=self.sim.spawn_air_drop).pack(side="left", expand=True, fill="x", padx=(0, 3))
        self.chaos_btn = tk.Button(row_b, text="⚡ 连环猛撞: 关 [L]", bg="#334155", fg="white",
                                   relief="flat", font=("Microsoft YaHei UI", 9, "bold"), pady=5,
                                   command=self._toggle_chaos)
        self.chaos_btn.pack(side="left", expand=True, fill="x", padx=(3, 0))

        # Directional Kick micro-bar
        row_k = tk.Frame(c2, bg=card)
        row_k.pack(fill="x", pady=(4, 2))
        for label, dkey in [("前撞", "fwd"), ("后追尾", "rev"), ("左撞", "right"), ("右撞", "left")]:
            tk.Button(row_k, text=label, bg="#263445", fg="#FCA5A5", relief="flat",
                      font=("Microsoft YaHei UI", 8), pady=3,
                      command=lambda dk=dkey: self.sim.apply_kick(dk)).pack(side="left", expand=True, fill="x", padx=2)

        # 8 Specific Fallen Poses Grid
        tk.Label(c2, text="指定倒地姿态测试 (实车日志 + 极限侧翻)", bg=card, fg=muted, font=("Microsoft YaHei UI", 8)).pack(anchor="w", pady=(5, 2))
        g_frame = tk.Frame(c2, bg=card)
        g_frame.pack(fill="x")
        for idx, (pkey, cn, *_) in enumerate(FALLEN_PRESETS):
            r_i, c_i = divmod(idx, 4)
            btn_fg = "#FDE68A" if pkey != "inverted_155" else "#94A3B8"
            tk.Button(g_frame, text=cn, bg="#223042", fg=btn_fg, relief="flat",
                      font=("Microsoft YaHei UI", 8), pady=3,
                      command=lambda pk=pkey: self.sim.spawn_fallen_pose(pk)).grid(row=r_i, column=c_i, sticky="ew", padx=2, pady=2)
        for ci in range(4):
            g_frame.grid_columnconfigure(ci, weight=1)

        # Basic drive/sim controls bar
        row_c = tk.Frame(c2, bg=card)
        row_c.pack(fill="x", pady=(6, 0))
        tk.Button(row_c, text="站立复位 [R]", bg="#1E3A5F", fg="white", relief="flat", font=("Microsoft YaHei UI", 8, "bold"),
                  pady=4, command=lambda: self.sim.reset_standing(keep_xy=True)).pack(side="left", expand=True, fill="x", padx=2)
        self.spin_btn = tk.Button(row_c, text="小陀螺 [X]", bg="#263445", fg="white", relief="flat", font=("Microsoft YaHei UI", 8, "bold"),
                                  pady=4, command=self._toggle_spin)
        self.spin_btn.pack(side="left", expand=True, fill="x", padx=2)
        self.pause_btn = tk.Button(row_c, text="暂停 [P]", bg="#263445", fg="white", relief="flat", font=("Microsoft YaHei UI", 8, "bold"),
                                   pady=4, command=self._toggle_pause)
        self.pause_btn.pack(side="left", expand=True, fill="x", padx=2)
        self.cam_btn = tk.Button(row_c, text="追尾视角 [C]", bg="#1E40AF", fg="white", relief="flat", font=("Microsoft YaHei UI", 8, "bold"),
                                 pady=4, command=self._toggle_chase)
        self.cam_btn.pack(side="left", expand=True, fill="x", padx=2)

        # 3. Sliders Card
        c3 = tk.Frame(self.root, bg=card, padx=10, pady=6)
        c3.pack(fill="x", padx=10, pady=4)

        self.speed_var = tk.DoubleVar(value=1.50)
        self.height_var = tk.DoubleVar(value=0.28)
        self.kick_var = tk.DoubleVar(value=1.00)
        self.delay_var = tk.DoubleVar(value=0.50)

        def add_slider(parent, title, var, lo, hi, res, fmt):
            rf = tk.Frame(parent, bg=card)
            rf.pack(fill="x", pady=1)
            tk.Label(rf, text=title, bg=card, fg=muted, font=("Microsoft YaHei UI", 8), width=15, anchor="w").pack(side="left")
            val_lbl = tk.Label(rf, text=fmt.format(var.get()), bg=card, fg="#38BDF8", font=("Consolas", 8, "bold"), width=7, anchor="e")
            val_lbl.pack(side="right")
            sc = tk.Scale(rf, from_=lo, to=hi, resolution=res, orient="horizontal", variable=var,
                          showvalue=False, bg=card, fg=fg, troughcolor="#0F172A", highlightthickness=0, bd=0,
                          command=lambda v, l=val_lbl, f=fmt: l.config(text=f.format(float(v))))
            sc.pack(side="left", fill="x", expand=True, padx=4)

        add_slider(c3, "WASD 速度 m/s", self.speed_var, 0.40, 2.20, 0.10, "{:.2f}")
        add_slider(c3, "目标站高 m [Q/E]", self.height_var, 0.20, 0.40, 0.01, "{:.2f}")
        add_slider(c3, "猛撞冲击倍率", self.kick_var, 0.50, 1.60, 0.10, "{:.1f}x")
        add_slider(c3, "倒地延时唤醒 s", self.delay_var, 0.00, 1.20, 0.10, "{:.1f}s")

        # Slow-motion selector + collision proxy toggle
        sm_row = tk.Frame(c3, bg=card)
        sm_row.pack(fill="x", pady=(4, 0))
        tk.Label(sm_row, text="慢动作倍速:", bg=card, fg=muted, font=("Microsoft YaHei UI", 8)).pack(side="left")
        self.ts_btns = {}
        for ts, txt in [(1.0, "1.0x"), (0.5, "0.5x"), (0.25, "0.25x")]:
            b = tk.Button(sm_row, text=txt, bg="#0284C7" if ts == 1.0 else "#263445", fg="white",
                          relief="flat", font=("Consolas", 8, "bold"), padx=8, pady=2,
                          command=lambda t=ts: self._set_time_scale(t))
            b.pack(side="left", padx=3)
            self.ts_btns[ts] = b
        self.col_var = tk.BooleanVar(value=False)
        tk.Checkbutton(sm_row, text="碰撞盒 [V]", variable=self.col_var, bg=card, fg=muted,
                       selectcolor="#0F172A", activebackground=card, font=("Microsoft YaHei UI", 8),
                       command=self._toggle_col).pack(side="right")

        # 4. Live Telemetry & Event Readout Card
        c4 = tk.Frame(self.root, bg=card, padx=10, pady=8)
        c4.pack(fill="x", padx=10, pady=4)
        self.status_lbl = tk.Label(c4, text="● BALANCING · 站立就绪", bg=card, fg="#22C55E",
                                   font=("Microsoft YaHei UI", 10, "bold"), anchor="w")
        self.status_lbl.pack(fill="x")
        self.telem_lbl = tk.Label(c4, text="", bg=card, fg=fg, font=("Consolas", 9), justify="left", anchor="w")
        self.telem_lbl.pack(fill="x", pady=(3, 0))

        # 5. Rolling Real-Time Waveform Strip (Canvas)
        c5 = tk.Frame(self.root, bg=card, padx=10, pady=6)
        c5.pack(fill="both", expand=True, padx=10, pady=(4, 8))
        tk.Label(c5, text="实时波形: 青=Pitch  黄=Roll  绿=轮速(红线38)  紫=腿力矩(34Nm)",
                 bg=card, fg=muted, font=("Microsoft YaHei UI", 8)).pack(anchor="w")
        self.wave = tk.Canvas(c5, bg="#0B1219", height=150, highlightthickness=1, highlightbackground="#25364A")
        self.wave.pack(fill="both", expand=True, pady=(3, 0))

        # Footer quick help
        tk.Label(self.root, text="WASD驾驶 | Space急停 | 鼠标左键旋转/右键平移/滚轮缩放 (双窗口按键通用)",
                 bg=bg, fg="#64748B", font=("Microsoft YaHei UI", 8)).pack(pady=(0, 6))

    def _on_policy_select(self, _evt=None):
        sel = self.pol_var.get()
        for k, (label, _) in self.sim.policies.items():
            if label == sel:
                self.sim.policy_key = k
                break

    def _select_policy_idx(self, idx: int):
        keys = list(self.sim.policies.keys())
        if 0 <= idx < len(keys):
            self.sim.policy_key = keys[idx]
            self.pol_var.set(self.sim.policies[keys[idx]][0])

    def _on_plant_select(self, _evt=None):
        sel = self.plant_var.get()
        for k, label in PLANT_LABELS.items():
            if label == sel:
                self.sim.set_plant(k, reset_standing=True)
                self.vp.bind_model(self.sim.m, self.sim.d)
                break

    def _toggle_chaos(self):
        self.sim.chaos_mode = not self.sim.chaos_mode
        if self.sim.chaos_mode:
            self.sim.next_chaos_t = time.monotonic() + 0.4
            self.chaos_btn.config(text="⚡ 连环猛撞: 开 [L]", bg="#B91C1C")
        else:
            self.chaos_btn.config(text="⚡ 连环猛撞: 关 [L]", bg="#334155")

    def _toggle_spin(self):
        self.sim.spin_mode = not self.sim.spin_mode
        self.spin_btn.config(bg="#7C3AED" if self.sim.spin_mode else "#263445")

    def _toggle_pause(self):
        self.paused = not self.paused
        self.pause_btn.config(text="继续 [P]" if self.paused else "暂停 [P]",
                              bg="#D97706" if self.paused else "#263445")

    def _toggle_chase(self):
        self.vp.chase_follow = not self.vp.chase_follow
        self.cam_btn.config(text="追尾视角 [C]" if self.vp.chase_follow else "自由视角 [C]",
                            bg="#1E40AF" if self.vp.chase_follow else "#334155")

    def _toggle_col(self):
        self.vp.show_collision = bool(self.col_var.get())

    def _set_time_scale(self, ts: float):
        self.time_scale = ts
        for k, b in self.ts_btns.items():
            b.config(bg="#0284C7" if abs(k - ts) < 1e-4 else "#263445")

    def _poll_keys(self):
        fg_pid = wintypes.DWORD()
        self.user32.GetWindowThreadProcessId(self.user32.GetForegroundWindow(), ctypes.byref(fg_pid))
        if fg_pid.value != os.getpid():
            self.prev_keys = {k: False for k in VK}
            return 0.0, (4.5 if self.sim.spin_mode else 0.0)
        now = {k: bool(self.user32.GetAsyncKeyState(vk) & 0x8000) for k, vk in VK.items()}
        edges = {k for k in EDGE_KEYS if now[k] and not self.prev_keys[k]}
        self.prev_keys = now

        if "f" in edges:
            self.sim.spawn_fallen_pose(None)
        if "k" in edges:
            self.sim.apply_kick("random")
        if "g" in edges:
            self.sim.spawn_air_drop()
        if "l" in edges:
            self._toggle_chaos()
        if "r" in edges:
            self.sim.reset_standing(keep_xy=True)
        if "x" in edges:
            self._toggle_spin()
        if "p" in edges:
            self._toggle_pause()
        if "c" in edges:
            self._toggle_chase()
        if "v" in edges:
            self.col_var.set(not self.col_var.get())
            self._toggle_col()
        if "1" in edges:
            self._select_policy_idx(0)
        if "2" in edges:
            self._select_policy_idx(1)
        if "3" in edges:
            self._select_policy_idx(2)

        if now["q"]:
            self.height_var.set(round(min(0.40, self.height_var.get() + 0.004), 3))
        if now["e"]:
            self.height_var.set(round(max(0.20, self.height_var.get() - 0.004), 3))

        spd = float(self.speed_var.get())
        vx = 0.0
        wz = 0.0
        if not now["space"]:
            if now["w"] or now["up"]:
                vx += spd
            if now["s"] or now["down"]:
                vx -= min(spd, 1.50)
            if now["a"] or now["left"]:
                wz += 2.2
            if now["d"] or now["right"]:
                wz -= 2.2
            if self.sim.spin_mode:
                wz = 4.5
        else:
            self.sim.spin_mode = False
            self.spin_btn.config(bg="#263445")

        return vx, wz

    def _draw_wave(self):
        c = self.wave
        w = max(100, c.winfo_width())
        h = max(80, c.winfo_height())
        c.delete("all")
        # Midline + 38 rad/s reference line
        mid_y = h * 0.5
        c.create_line(0, mid_y, w, mid_y, fill="#1E293B", dash=(2, 4))
        y38 = h - (38.0 / 55.0) * (h - 10) - 5
        c.create_line(0, y38, w, y38, fill="#EF4444", dash=(4, 3))
        c.create_text(w - 6, y38 - 7, text="38 rad/s", fill="#F87171", font=("Consolas", 7), anchor="e")

        def plot(buf, vmin, vmax, color):
            n = len(buf)
            if n < 2:
                return
            pts = []
            for i, val in enumerate(buf):
                x = (i / 149.0) * (w - 4) + 2
                u = (float(val) - vmin) / max(1e-6, (vmax - vmin))
                y = (1.0 - max(0.0, min(1.0, u))) * (h - 10) + 5
                pts.extend((x, y))
            c.create_line(*pts, fill=color, width=1.6)

        plot(self.sim.hist_pitch, -60.0, 60.0, "#38BDF8")
        plot(self.sim.hist_roll, -90.0, 90.0, "#FACC15")
        plot(self.sim.hist_qdw, 0.0, 55.0, "#4ADE80")
        plot(self.sim.hist_tl, 0.0, 42.0, "#C084FC")

    def _update_ui(self):
        lm = self.sim.last_metrics
        m = lm["mode"]
        col = "#22C55E" if m in ("BALANCING", "DRIVING", "SPIN TOP") else ("#F59E0B" if "WAIT" in m else "#38BDF8")
        self.status_lbl.config(text=f"● {m}  |  {self.sim.event_label}", fg=col)
        su_t = f"{self.sim.event_standup_time_s:.2f} s" if self.sim.event_standup_time_s is not None else "进行中 / --"
        ov_tag = " [超38!]" if self.sim.event_peak_qdw > 38.0 else " [安全]"
        self.telem_lbl.config(
            text=(
                f"速度 vx : {lm['vx']:+5.2f} m/s (目标 {self.sim.cmd_vx:+5.2f})   偏航 wz: {lm['wz']:+5.2f}\n"
                f"站高 z  : {lm['z']:.3f} m    (目标 {self.sim.cmd_h:.2f})   闭合误差: {lm['clos_mm']:.2f} mm\n"
                f"姿态角  : Pitch {lm['pitch']:+6.1f}°  |  Roll {lm['roll']:+6.1f}°\n"
                f"轮速峰值: {self.sim.event_peak_qdw:5.1f} rad/s{ov_tag}   当前: {lm['qdw']:5.1f}\n"
                f"腿矩峰值: {self.sim.event_peak_tl:5.1f} N·m        起立耗时: {su_t}"
            )
        )
        self._draw_wave()

    def _loop(self):
        if self.vp.closed:
            self._on_close()
            return
        now = time.monotonic()
        dt = min(0.06, now - self.last_wall)
        self.last_wall = now

        self.sim.kick_strength = float(self.kick_var.get())
        self.sim.standup_delay_s = float(self.delay_var.get())
        vx, wz = self._poll_keys()

        if not self.paused:
            self.sim_accum += dt * self.time_scale
            steps = 0
            while self.sim_accum >= 0.02 and steps < 3:
                self.sim.step_50hz(vx, wz, float(self.height_var.get()))
                self.sim_accum -= 0.02
                steps += 1
        else:
            self.sim_accum = 0.0

        ok = self.vp.render(self.sim)
        if not ok:
            self._on_close()
            return

        if self.sim.tick % 2 == 0 or self.paused:
            self._update_ui()

        self.root.after(14, self._loop)

    def _on_close(self):
        self.sim.close_log()
        self.vp.close()
        try:
            self.root.destroy()
        except Exception:
            pass

    def run(self):
        self.root.mainloop()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--close-stale", action="store_true")
    ap.add_argument("--start-fallen", action="store_true", help="Start directly in a random fallen pose to showcase gentle standup!")
    args = ap.parse_args()

    if args.close_stale:
        close_stale_players()

    torch.set_num_threads(2)
    arena_xml = prepare_playground_xml()
    policies = load_policies()
    if not policies:
        raise RuntimeError(f"No policy checkpoints found in {DELIV_DIR}")

    sim = Mod4v3Real2SimSim(arena_xml, policies)
    if args.start_fallen:
        sim.spawn_fallen_pose("asym_side45")
    app = PlaygroundApp(sim)
    app.run()


if __name__ == "__main__":
    main()
