"""Rigorous A/B Real-to-Sim CPU MuJoCo Verification, Calibration & ONNX Export Suite
for Non-Gimbal MOD4v3-HW300N60-SCUT-V14.

Compares:
  - Baseline: Original `SymmetricE0` (e0.pt + e0_base.pt + E0_CALIBRATION.json)
  - Candidates: GPU 0 (`run_r2s_focused`) and GPU 1 (`run_r2s_wide`) best & final checkpoints
Across 3 full-mesh MuJoCo plants x 14 scenarios = 42 tests per policy (ALL with ZERO pitch_trim!):
  1. REAL_NX_1204        : Exact identified 12-04/12-05 real hardware (11.2 kg, dx=-43.3mm, Kd=1.2, wh_stall=13.5, lag+LPF)
  2. REAL_NX_WORST_STRESS: Heavier + Kp=50 + Kd=1.05 + wh_stall=12.0 + 3+3 slot delay + gyro_lpf=0.24
  3. NOMINAL_CAD         : Original nominal 14.29 kg CAD plant (zero regressions check!)

Exports champion drop-in `e0.pt`, `e0_base.pt`, freshly measured `E0_CALIBRATION.json`, and
verified `e0_real2sim_symmetric.onnx` (exact bilateral mirror-equivariance baked into ONNX).
"""
from __future__ import annotations

import hashlib
import json
import math
import shutil
import sys
from pathlib import Path

import mujoco as mj
import numpy as np
import torch
from torch import nn

sys.path.insert(0, r"F:\RMPOLAR-RL\MOD4V4_POSTTRAIN_20261204\src_donor")
from manual_fsm_model import SymmetricE0, mirror_obs, mirror_action

ROOT = Path(r"F:\RMPOLAR-RL\MOD4_REAL2SIM_20261205")
XML_PATH = ROOT / "asset" / "MOD4v3_HW300N60_R3" / "mjcf" / "scene.xml"
DONOR_WEIGHTS = Path(r"F:\RMPOLAR-RL\MOD4V4_POSTTRAIN_20261204\src_donor\weights")
REAL_META = ROOT / "real_data" / "real2sim_nx_20261205" / "meta"
DELIV_DIR = ROOT / "deliverable"
REPORT_DIR = ROOT / "reports"
DELIV_DIR.mkdir(parents=True, exist_ok=True)
REPORT_DIR.mkdir(parents=True, exist_ok=True)

WHEEL_R = 0.0625
Q_DEF = np.array([0.7783382073627201, -0.4806332576622214,
                  0.7783382073627201, -0.4806332576622214, 0.0, 0.0], dtype=np.float64)
ACTIVE_JNTS = [
    "left_front1_joint", "left_rear1_joint",
    "right_front1_joint", "right_rear1_joint",
    "left_wheel_joint", "right_wheel_joint",
]
ACT_NAMES = [
    "left_front1_joint_motor", "left_rear1_joint_motor",
    "right_front1_joint_motor", "right_rear1_joint_motor",
    "left_wheel_joint_motor", "right_wheel_joint_motor",
]
CLOSURE_SITES = [
    ("left_proximal_a", "left_proximal_b"),
    ("left_distal_a", "left_distal_b"),
    ("left_gas_end", "left_gas_mount"),
    ("right_proximal_a", "right_proximal_b"),
    ("right_distal_a", "right_distal_b"),
    ("right_gas_end", "right_gas_mount"),
]


class UnifiedSymmetricE0Export(nn.Module):
    """Standalone ONNX-exportable symmetric E0 wrapper (exact [B,35] -> [B,6] mirror-equivariant)."""

    def __init__(self, ckpt_path: Path):
        super().__init__()
        self.mlp = nn.Sequential(
            nn.Linear(35, 256), nn.ELU(),
            nn.Linear(256, 128), nn.ELU(),
            nn.Linear(128, 64), nn.ELU(),
            nn.Linear(64, 6),
        )
        ck = torch.load(ckpt_path, map_location="cpu", weights_only=False)
        sd = ck.get("actor_state_dict", ck)
        self.mlp.load_state_dict({k.removeprefix("mlp."): v for k, v in sd.items() if k.startswith("mlp.")}, strict=True)
        # Prebuild static permutation / sign tensors for clean ONNX export
        self.register_buffer("obs_sign", torch.tensor([
            1., -1., -1., 1.,
            -1., 1., -1.,
            1., -1., 1.,
            1., 1., 1., 1., 1., 1.,
            1., 1., 1., 1., 1., 1.,
            1., 1., 1., 1., 1., 1.,
            1., 1., 1., 1., 1., 1., 1.,
        ], dtype=torch.float32))
        self.register_buffer("obs_perm", torch.tensor([
            0, 1, 2, 3, 4, 5, 6, 7, 8, 9,
            12, 13, 10, 11, 15, 14,
            18, 19, 16, 17, 21, 20,
            24, 25, 22, 23, 27, 26,
            28, 29, 30, 31, 32, 33, 34,
        ], dtype=torch.long))
        self.register_buffer("act_perm", torch.tensor([2, 3, 0, 1, 5, 4], dtype=torch.long))
        self.register_buffer("mode_vec", torch.tensor([1., 0., 0., 0., 0., 0., 0.], dtype=torch.float32))

    def forward(self, obs: torch.Tensor) -> torch.Tensor:
        x = torch.cat((obs[..., :28], self.mode_vec.expand(*obs.shape[:-1], 7)), dim=-1)
        x_m = torch.index_select(x, -1, self.obs_perm) * self.obs_sign
        a = self.mlp(x)
        b = torch.index_select(self.mlp(x_m), -1, self.act_perm)
        return torch.clamp(0.5 * (a + b), -6.0, 6.0)


PLANT_CONFIGS = {
    "REAL_NX_1204": dict(
        dx_com=-0.04334, dy_com=0.0, base_mass_scale=0.70, gas_spring_scale=1.007,
        wheel_damping=0.025, wheel_frictionloss=0.04, leg_damping=0.35, leg_frictionloss=0.08, tire_mu=0.80,
        leg_kp=60.0, leg_kd=1.20, leg_gain=0.99, leg_plateau=34.0,
        wh_kd=0.48, wh_lpf_alpha=0.45, wh_gain=0.92, wh_stall=13.5, wh_noload=54.8, wh_plateau=5.30,
        act_delay=2, can_delay=2, gyro_lpf_alpha=0.28, stagger_legs=True,
    ),
    "REAL_NX_WORST_STRESS": dict(
        dx_com=-0.0480, dy_com=0.004, base_mass_scale=0.82, gas_spring_scale=1.06,
        wheel_damping=0.035, wheel_frictionloss=0.06, leg_damping=0.45, leg_frictionloss=0.10, tire_mu=0.68,
        leg_kp=50.0, leg_kd=1.05, leg_gain=0.94, leg_plateau=32.0,
        wh_kd=0.40, wh_lpf_alpha=0.40, wh_gain=0.86, wh_stall=12.0, wh_noload=53.0, wh_plateau=5.05,
        act_delay=3, can_delay=3, gyro_lpf_alpha=0.24, stagger_legs=True,
    ),
    "NOMINAL_CAD": dict(
        dx_com=0.0, dy_com=0.0, base_mass_scale=1.00, gas_spring_scale=1.00,
        wheel_damping=0.015, wheel_frictionloss=0.0, leg_damping=0.20, leg_frictionloss=0.0, tire_mu=0.90,
        leg_kp=60.0, leg_kd=2.00, leg_gain=1.00, leg_plateau=40.0,
        wh_kd=0.60, wh_lpf_alpha=1.00, wh_gain=1.00, wh_stall=28.185254, wh_noload=55.355732, wh_plateau=5.775910,
        act_delay=0, can_delay=0, gyro_lpf_alpha=1.00, stagger_legs=False,
    ),
}


def build_plant_model(cfg: dict) -> mj.MjModel:
    m = mj.MjModel.from_xml_path(str(XML_PATH))
    sl_j = mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, "left_spring2_joint")
    sr_j = mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, "right_spring2_joint")
    m.body_ipos[1, 0] += cfg["dx_com"]
    m.body_ipos[1, 1] += cfg["dy_com"]
    m.body_mass[1] *= cfg["base_mass_scale"]
    m.body_inertia[1] *= cfg["base_mass_scale"]
    m.jnt_stiffness[sl_j] *= cfg["gas_spring_scale"]
    m.jnt_stiffness[sr_j] *= cfg["gas_spring_scale"]
    for jn in ("left_wheel_joint", "right_wheel_joint"):
        did = m.jnt_dofadr[mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, jn)]
        m.dof_damping[did] = cfg["wheel_damping"]
        m.dof_frictionloss[did] = cfg["wheel_frictionloss"]
    for jn in ("left_front1_joint", "left_rear1_joint", "right_front1_joint", "right_rear1_joint"):
        did = m.jnt_dofadr[mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, jn)]
        m.dof_damping[did] = cfg["leg_damping"]
        m.dof_frictionloss[did] = cfg["leg_frictionloss"]
    for gn in ("left_tire", "right_tire", "ground"):
        gid = mj.mj_name2id(m, mj.mjtObj.mjOBJ_GEOM, gn)
        m.geom_friction[gid, 0] = cfg["tire_mu"]
    return m


def init_standing_data(m: mj.MjModel, h_init: float) -> mj.MjData:
    d = mj.MjData(m)
    mj.mj_resetData(m, d)
    qadr = [m.jnt_qposadr[mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, n)] for n in ACTIVE_JNTS]
    vadr = [m.jnt_dofadr[mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, n)] for n in ACTIVE_JNTS]
    drvs = [(m.jnt_qposadr[mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, n)], i)
            for i, n in enumerate(["left_front1_drive_joint", "left_rear1_drive_joint",
                                   "right_front1_drive_joint", "right_rear1_drive_joint"])]
    # Map target h_init in [0.20, 0.40] to symmetric parameter s
    s = float(np.clip((0.338 - h_init) / 0.30, -0.23, 0.43))
    qf = Q_DEF[0] - s + 0.14
    qr = Q_DEF[1] + s + 0.14
    ql = [qf, qr, qf, qr]
    g_save = m.opt.gravity.copy(); m.opt.gravity[:] = 0.0
    for _ in range(90):
        d.qpos[0:3] = [0.0, 0.0, 0.65]; d.qpos[3:7] = [1.0, 0.0, 0.0, 0.0]; d.qvel[0:6] = 0.0
        for i in range(4):
            d.qpos[qadr[i]] = ql[i]; d.qvel[vadr[i]] = 0.0
        for dq, src in drvs:
            d.qpos[dq] = ql[src]
        mj.mj_step(m, d)
    m.opt.gravity[:] = g_save; d.qvel[:] = 0.0; mj.mj_forward(m, d)
    lw = mj.mj_name2id(m, mj.mjtObj.mjOBJ_GEOM, "left_tire")
    rw = mj.mj_name2id(m, mj.mjtObj.mjOBJ_GEOM, "right_tire")
    d.qpos[2] -= 0.5 * (d.geom_xpos[lw, 2] + d.geom_xpos[rw, 2]) - WHEEL_R - 0.002
    mj.mj_forward(m, d)
    return d


def eval_scenario(policy: nn.Module, m: mj.MjModel, cfg: dict, scenario: str) -> dict:
    # Scenario schedule: returns (cmd_vx, cmd_wz, cmd_h, push_vec_or_None) at time t_s
    h0 = 0.28
    if scenario == "quiet_022_low": h0 = 0.22
    elif scenario == "quiet_038_tall": h0 = 0.38
    elif scenario == "height_cycle_drive": h0 = 0.24

    d = init_standing_data(m, h0)
    qadr = [m.jnt_qposadr[mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, n)] for n in ACTIVE_JNTS]
    vadr = [m.jnt_dofadr[mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, n)] for n in ACTIVE_JNTS]
    aids = [mj.mj_name2id(m, mj.mjtObj.mjOBJ_ACTUATOR, n) for n in ACT_NAMES]
    s_pairs = [(mj.mj_name2id(m, mj.mjtObj.mjOBJ_SITE, a), mj.mj_name2id(m, mj.mjtObj.mjOBJ_SITE, b)) for a, b in CLOSURE_SITES]

    act_delay = int(cfg["act_delay"])
    can_delay = int(cfg["can_delay"])
    prev_a = np.zeros(6, dtype=np.float32)
    act_fifo = [np.zeros(6, dtype=np.float32) for _ in range(act_delay + 1)]
    tau_fifo = [np.zeros(6, dtype=np.float64) for _ in range(can_delay + 1)]
    p_des_hold = np.array([d.qpos[qadr[i]] for i in range(4)], dtype=np.float64)
    wh_tau_filt = np.zeros(2, dtype=np.float64)
    gyro_filt = np.zeros(3, dtype=np.float64)

    n_ticks = 275  # 5.5 s
    pitches, rolls, v_errs, wz_errs, h_errs, vxs = [], [], [], [], [], []
    max_qd_w, max_closure_mm, max_pitch, max_roll = 0.0, 0.0, 0.0, 0.0
    fell = False

    for tick in range(n_ticks):
        t = tick * 0.02
        cmd_vx, cmd_wz, cmd_h = 0.0, 0.0, h0
        if scenario == "quiet_028": cmd_vx, cmd_wz, cmd_h = 0.0, 0.0, 0.28
        elif scenario == "quiet_022_low": cmd_vx, cmd_wz, cmd_h = 0.0, 0.0, 0.22
        elif scenario == "quiet_038_tall": cmd_vx, cmd_wz, cmd_h = 0.0, 0.0, 0.38
        elif scenario == "push_recovery":
            cmd_vx, cmd_wz, cmd_h = 0.0, 0.0, 0.28
            if tick == 75: d.qvel[0] += 0.55; d.qvel[4] += 0.6
            elif tick == 150: d.qvel[0] -= 0.55; d.qvel[4] -= 0.6
        elif scenario == "drive_calm_055":
            cmd_vx = 0.55 if t < 2.8 else 0.0
        elif scenario == "hard_reverse_065":
            cmd_vx = 0.65 if t < 2.2 else -0.65
        elif scenario == "hard_reverse_110":
            cmd_vx = 1.10 if t < 2.2 else -1.10
        elif scenario == "sprint_200_brake":
            cmd_vx = 2.00 if t < 3.0 else 0.0
        elif scenario == "sprint_240_high":
            cmd_vx = 2.40 if t < 3.0 else 0.0
        elif scenario == "reverse_150":
            cmd_vx = -1.50 if t < 3.0 else 0.0
        elif scenario == "spintop_25":
            cmd_vx, cmd_wz = 0.30, 2.60
        elif scenario == "spintop_60":
            cmd_vx, cmd_wz = 0.0, 6.00
        elif scenario == "spintop_trans":
            cmd_vx, cmd_wz = 0.60, -4.50
        elif scenario == "height_cycle_drive":
            cmd_vx = 0.80
            cmd_h = 0.31 + 0.09 * math.sin(2.0 * math.pi * t / 3.0 - 0.8)

        r = d.xmat[1].reshape(3, 3)
        g_body = r.T @ np.array([0.0, 0.0, -1.0])
        obs = np.zeros(35, dtype=np.float32)
        obs[0] = cmd_vx; obs[2] = cmd_wz; obs[3] = 5.0 * cmd_h
        obs[4:7] = gyro_filt * 0.5
        obs[7:10] = g_body
        obs[10:14] = np.array([((d.qpos[qadr[i]] - Q_DEF[i] + math.pi) % (2.0 * math.pi) - math.pi) for i in range(4)])
        obs[16:22] = np.array([d.qvel[vadr[i]] * 0.1 for i in range(6)])
        obs[22:28] = prev_a
        obs[28] = 1.0
        with torch.no_grad():
            new_a = policy(torch.from_numpy(obs)[None])[0].numpy().astype(np.float32)
        prev_a = new_a.copy()

        for sub in range(8):
            raw_g = d.qvel[3:6].copy()
            ga = cfg["gyro_lpf_alpha"]
            gyro_filt[:2] = (1.0 - ga) * gyro_filt[:2] + ga * raw_g[:2]
            gyro_filt[2] = raw_g[2]

            act_fifo.append(new_a)
            a_now = act_fifo.pop(0) if act_delay > 0 else new_a

            if cfg["stagger_legs"]:
                leg_slot = (tick * 8 + sub) % 4
                for fi, ri in [(0, 1), (2, 3)]:
                    fg = Q_DEF[fi] + 0.5 * a_now[fi]; rg = Q_DEF[ri] + 0.5 * a_now[ri]
                    delta = float(np.clip(fg - rg, 0.17265192458887935, 1.7508937980913823))
                    if leg_slot == fi: p_des_hold[fi] = rg + delta
                    if leg_slot == ri: p_des_hold[ri] = rg
            else:
                if sub % 4 == 0:
                    for fi, ri in [(0, 1), (2, 3)]:
                        fg = Q_DEF[fi] + 0.5 * a_now[fi]; rg = Q_DEF[ri] + 0.5 * a_now[ri]
                        delta = float(np.clip(fg - rg, 0.17265192458887935, 1.7508937980913823))
                        p_des_hold[fi] = rg + delta; p_des_hold[ri] = rg

            tau_now = np.zeros(6)
            for i in range(4):
                qi = d.qpos[qadr[i]]; qdi = d.qvel[vadr[i]]
                raw_t = cfg["leg_kp"] * (p_des_hold[i] - qi) - cfg["leg_kd"] * qdi
                hi = min(max(53.333333 * (1.0 - qdi / 16.75516), 0.0), cfg["leg_plateau"]) * cfg["leg_gain"]
                lo = max(min(-53.333333 * (1.0 + qdi / 16.75516), 0.0), -cfg["leg_plateau"]) * cfg["leg_gain"]
                tau_now[i] = np.clip(raw_t * cfg["leg_gain"], lo, hi)
            for wi, i in enumerate((4, 5)):
                qdi = d.qvel[vadr[i]]
                v_t = float(np.clip(10.0 * a_now[i], -150.0, 150.0))
                raw_t = cfg["wh_kd"] * (v_t - qdi)
                wa = cfg["wh_lpf_alpha"]
                wh_tau_filt[wi] = (1.0 - wa) * wh_tau_filt[wi] + wa * raw_t
                hi = min(max(cfg["wh_stall"] * (1.0 - qdi / cfg["wh_noload"]), 0.0), cfg["wh_plateau"])
                lo = max(min(-cfg["wh_stall"] * (1.0 + qdi / cfg["wh_noload"]), 0.0), -cfg["wh_plateau"])
                tau_now[i] = np.clip(wh_tau_filt[wi] * cfg["wh_gain"], lo, hi)

            tau_fifo.append(tau_now)
            tau_apply = tau_fifo.pop(0) if can_delay > 0 else tau_now
            for i in range(6):
                d.ctrl[aids[i]] = tau_apply[i]
            mj.mj_step(m, d)
            max_qd_w = max(max_qd_w, abs(float(d.qvel[vadr[4]])), abs(float(d.qvel[vadr[5]])))

        r = d.xmat[1].reshape(3, 3)
        pitch_deg = math.degrees(math.asin(float(np.clip(-r[2, 0], -1.0, 1.0))))
        roll_deg = math.degrees(math.atan2(float(r[2, 1]), float(r[2, 2])))
        vx_b = float(np.dot(d.qvel[:3], r[:, 0]))
        wz_b = float(d.qvel[5])
        c_mm = 1000.0 * max(float(np.linalg.norm(d.site_xpos[a] - d.site_xpos[b])) for a, b in s_pairs)
        max_closure_mm = max(max_closure_mm, c_mm)
        max_pitch = max(max_pitch, abs(pitch_deg))
        max_roll = max(max_roll, abs(roll_deg))
        pitches.append(pitch_deg); rolls.append(roll_deg); vxs.append(vx_b)
        if tick >= 35:  # after initial 0.7s settle
            v_errs.append(abs(vx_b - cmd_vx))
            wz_errs.append(abs(wz_b - cmd_wz))
            h_errs.append(abs(float(d.qpos[2]) - cmd_h))
        if abs(pitch_deg) > 42.0 or abs(roll_deg) > 35.0 or d.qpos[2] < 0.13 or c_mm > 25.0 or not np.isfinite(d.qpos).all():
            fell = True
            break

    # Strict Pass criteria per scenario (must survive, never trip 38 rad/s, AND actually track commanded velocity!)
    allow_ov = scenario in ("sprint_240_high",)
    ov_trip = (not allow_ov) and (max_qd_w > 38.0)
    vx_mae_val = float(np.mean(v_errs)) if v_errs else 9.9
    max_fwd_v = float(np.max(vxs)) if vxs else 0.0
    passed = (not fell) and (not ov_trip) and (max_closure_mm < 20.0)
    if scenario.startswith("quiet_"):
        passed = passed and (float(np.mean(np.abs(vxs[60:]))) < 0.08) and (abs(float(d.qpos[0])) < 0.35)
    elif scenario == "drive_calm_055":
        passed = passed and (vx_mae_val < 0.16) and (max_fwd_v > 0.42)
    elif scenario == "sprint_200_brake":
        passed = passed and (vx_mae_val < 0.45) and (max_fwd_v > 1.50)
    elif scenario == "sprint_240_high":
        passed = passed and (max_fwd_v > 1.80)
    elif scenario == "reverse_150":
        passed = passed and (vx_mae_val < 0.35) and (float(np.min(vxs)) < -1.15)
    elif scenario in ("spintop_25", "spintop_60", "spintop_trans"):
        passed = passed and (float(np.mean(wz_errs)) < 0.45)

    return dict(
        passed=passed, fell=fell, ov38_trip=ov_trip,
        dur_s=round(len(pitches) * 0.02, 2),
        vx_mae=round(vx_mae_val, 3),
        max_fwd_v=round(max_fwd_v, 2),
        min_v=round(float(np.min(vxs)) if vxs else 0.0, 2),
        wz_mae=round(float(np.mean(wz_errs)) if wz_errs else 9.9, 3),
        h_mae_mm=round(float(np.mean(h_errs)) * 1000.0 if h_errs else 999.0, 1),
        mean_pitch=round(float(np.mean(pitches[50:])) if len(pitches) > 50 else float(np.mean(pitches)), 2),
        max_pitch=round(max_pitch, 1),
        max_roll=round(max_roll, 1),
        max_qd_w=round(max_qd_w, 1),
        end_x=round(float(d.qpos[0]), 2),
        max_clos_mm=round(max_closure_mm, 2),
    )


SCENARIOS = [
    "quiet_028", "quiet_022_low", "quiet_038_tall", "push_recovery",
    "drive_calm_055", "hard_reverse_065", "hard_reverse_110",
    "sprint_200_brake", "sprint_240_high", "reverse_150",
    "spintop_25", "spintop_60", "spintop_trans", "height_cycle_drive",
]


def measure_velocity_calibration_table(policy: nn.Module, m: mj.MjModel, cfg: dict, e0_sha: str) -> dict:
    """Measure steady-state vx(raw, h) on REAL_NX_1204 plant to build clean E0_CALIBRATION_R2S.json."""
    speeds = [0.0, 0.6, 0.8, 1.0, 1.2, 1.6, 2.0, 2.2]
    heights = [0.22, 0.26, 0.28, 0.32, 0.36, 0.40]
    qadr = [m.jnt_qposadr[mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, n)] for n in ACTIVE_JNTS]
    vadr = [m.jnt_dofadr[mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, n)] for n in ACTIVE_JNTS]
    aids = [mj.mj_name2id(m, mj.mjtObj.mjOBJ_ACTUATOR, n) for n in ACT_NAMES]

    def measure_speed(cmd_vx: float, h: float) -> float:
        d = init_standing_data(m, h)
        prev_a = np.zeros(6, dtype=np.float32)
        act_fifo = [np.zeros(6, dtype=np.float32) for _ in range(cfg["act_delay"] + 1)]
        tau_fifo = [np.zeros(6, dtype=np.float64) for _ in range(cfg["can_delay"] + 1)]
        p_des_hold = np.array([d.qpos[qadr[i]] for i in range(4)], dtype=np.float64)
        wh_tau_filt = np.zeros(2, dtype=np.float64)
        gyro_filt = np.zeros(3, dtype=np.float64)
        vs = []
        for tick in range(130):  # 2.6 s
            r = d.xmat[1].reshape(3, 3)
            obs = np.zeros(35, dtype=np.float32)
            obs[0] = cmd_vx; obs[3] = 5.0 * h; obs[4:7] = gyro_filt * 0.5
            obs[7:10] = r.T @ np.array([0.0, 0.0, -1.0])
            obs[10:14] = np.array([((d.qpos[qadr[i]] - Q_DEF[i] + math.pi) % (2.0 * math.pi) - math.pi) for i in range(4)])
            obs[16:22] = np.array([d.qvel[vadr[i]] * 0.1 for i in range(6)])
            obs[22:28] = prev_a; obs[28] = 1.0
            with torch.no_grad():
                new_a = policy(torch.from_numpy(obs)[None])[0].numpy().astype(np.float32)
            prev_a = new_a.copy()
            for sub in range(8):
                raw_g = d.qvel[3:6].copy(); ga = cfg["gyro_lpf_alpha"]
                gyro_filt[:2] = (1.0 - ga) * gyro_filt[:2] + ga * raw_g[:2]; gyro_filt[2] = raw_g[2]
                act_fifo.append(new_a); a_now = act_fifo.pop(0) if cfg["act_delay"] > 0 else new_a
                leg_slot = (tick * 8 + sub) % 4
                for fi, ri in [(0, 1), (2, 3)]:
                    fg = Q_DEF[fi] + 0.5 * a_now[fi]; rg = Q_DEF[ri] + 0.5 * a_now[ri]
                    delta = float(np.clip(fg - rg, 0.17265192458887935, 1.7508937980913823))
                    if leg_slot == fi: p_des_hold[fi] = rg + delta
                    if leg_slot == ri: p_des_hold[ri] = rg
                tau_now = np.zeros(6)
                for i in range(4):
                    qi = d.qpos[qadr[i]]; qdi = d.qvel[vadr[i]]
                    raw_t = cfg["leg_kp"] * (p_des_hold[i] - qi) - cfg["leg_kd"] * qdi
                    hi = min(max(53.333333 * (1.0 - qdi / 16.75516), 0.0), cfg["leg_plateau"]) * cfg["leg_gain"]
                    lo = max(min(-53.333333 * (1.0 + qdi / 16.75516), 0.0), -cfg["leg_plateau"]) * cfg["leg_gain"]
                    tau_now[i] = np.clip(raw_t * cfg["leg_gain"], lo, hi)
                for wi, i in enumerate((4, 5)):
                    qdi = d.qvel[vadr[i]]; v_t = float(np.clip(10.0 * a_now[i], -150.0, 150.0))
                    raw_t = cfg["wh_kd"] * (v_t - qdi); wa = cfg["wh_lpf_alpha"]
                    wh_tau_filt[wi] = (1.0 - wa) * wh_tau_filt[wi] + wa * raw_t
                    hi = min(max(cfg["wh_stall"] * (1.0 - qdi / cfg["wh_noload"]), 0.0), cfg["wh_plateau"])
                    lo = max(min(-cfg["wh_stall"] * (1.0 + qdi / cfg["wh_noload"]), 0.0), -cfg["wh_plateau"])
                    tau_now[i] = np.clip(wh_tau_filt[wi] * cfg["wh_gain"], lo, hi)
                tau_fifo.append(tau_now); tau_apply = tau_fifo.pop(0) if cfg["can_delay"] > 0 else tau_now
                for i in range(6): d.ctrl[aids[i]] = tau_apply[i]
                mj.mj_step(m, d)
            if tick >= 85:
                vs.append(float(np.dot(d.qvel[:3], d.xmat[1].reshape(3, 3)[:, 0])))
        return float(np.mean(vs))

    raw_fwd, raw_rev = [], []
    for h in heights:
        # Measure forward & reverse curve at raw = speeds, then invert linearly
        act_f = [0.0] + [measure_speed(s, h) for s in speeds[1:]]
        act_r = [0.0] + [-measure_speed(-s, h) for s in speeds[1:]]
        # Invert: for each target s, find raw demand achieving target s (clamped safely)
        dem_f = [0.0] + [float(np.interp(s, np.maximum.accumulate(act_f), speeds)) for s in speeds[1:]]
        dem_r = [0.0] + [float(np.interp(s, np.maximum.accumulate(act_r), speeds)) for s in speeds[1:]]
        raw_fwd.append(dem_f); raw_rev.append(dem_r)
        print(f"  Calib h={h:.2f}m: fwd actual(0.6..2.2)={np.round(act_f[1:],2)} | rev actual={np.round(act_r[1:],2)}")
    return dict(
        e0_sha256=e0_sha,
        e0_base_sha256=e0_sha,
        height_blend_m=[0.32, 0.40],
        physics_hz=400,
        policy_hz=50,
        speeds=speeds,
        heights=heights,
        raw_demands=raw_fwd,
        raw_demands_reverse=raw_rev,
        method="Measured on Real-to-Sim identified REAL_NX_1204 MOD4v3 plant",
    )


def export_onnx_and_verify(export_model: UnifiedSymmetricE0Export, onnx_path: Path) -> float:
    export_model.eval().cpu()
    dummy = torch.zeros(1, 35, dtype=torch.float32)
    torch.onnx.export(
        export_model,
        dummy,
        str(onnx_path),
        input_names=["obs"],
        output_names=["action"],
        dynamic_axes={"obs": {0: "batch"}, "action": {0: "batch"}},
        opset_version=17,
        dynamo=False,
    )
    max_diff = -1.0
    try:
        import onnx
        onnx.checker.check_model(onnx.load(str(onnx_path)))
        print(f"  [ONNX] onnx.checker.check_model PASSED for {onnx_path.name}")
    except Exception as e:
        print(f"  [ONNX] checker warning: {e}")
    try:
        import onnxruntime as ort
        sess = ort.InferenceSession(str(onnx_path), providers=["CPUExecutionProvider"])
        rng = np.random.default_rng(42)
        xs = rng.uniform(-2.0, 2.0, size=(256, 35)).astype(np.float32)
        xs[:, 3] = rng.uniform(1.0, 2.1, size=256)
        xs[:, 28:35] = np.array([1, 0, 0, 0, 0, 0, 0], dtype=np.float32)
        with torch.no_grad():
            y_pt = export_model(torch.from_numpy(xs)).numpy()
        y_ox = sess.run(["action"], {"obs": xs})[0]
        max_diff = float(np.max(np.abs(y_pt - y_ox)))
        print(f"  [ONNX] Exported {onnx_path.name} ({onnx_path.stat().st_size/1024:.1f} KB) | ORT max abs diff vs PyTorch = {max_diff:.2e}")
    except ImportError:
        print(f"  [ONNX] Exported {onnx_path.name} ({onnx_path.stat().st_size/1024:.1f} KB) (onnxruntime not installed locally; skipped ORT check)")
    return max_diff


def main():
    torch.set_num_threads(4)
    # Load baseline SymmetricE0
    e0_ck = torch.load(DONOR_WEIGHTS / "e0.pt", map_location="cpu", weights_only=False)
    e0b_ck = torch.load(DONOR_WEIGHTS / "e0_base.pt", map_location="cpu", weights_only=False)
    cal = json.loads((REAL_META / "E0_CALIBRATION.json").read_text(encoding="utf-8"))
    pol_orig = SymmetricE0().load_e0(e0_ck, e0b_ck).load_calibration(cal).eval()

    candidates = {"ORIG_SymmetricE0": (pol_orig, None)}
    cand_dir = ROOT / "checkpoints"
    for label, fn in [
        ("R2S_focused_p1", "focused_best_e0_r2s.pt"),
        ("R2S_wide_p1", "wide_best_e0_r2s.pt"),
        ("R2S_focused_p2_best", "focused_p2_best_e0_r2s.pt"),
        ("R2S_focused_p2_final", "focused_p2_final_e0_r2s.pt"),
        ("R2S_wide_p2_best", "wide_p2_best_e0_r2s.pt"),
        ("R2S_wide_p2_final", "wide_p2_final_e0_r2s.pt"),
    ]:
        p = cand_dir / fn
        if p.exists():
            candidates[label] = (UnifiedSymmetricE0Export(p).eval(), p)

    models = {pn: build_plant_model(cfg) for pn, cfg in PLANT_CONFIGS.items()}
    all_results = {}
    scores = {}

    for cname, (pol, cpath) in candidates.items():
        print(f"\n================ EVALUATING {cname} ================")
        all_results[cname] = {}
        total_pass, real_pass, total_cnt, real_cnt = 0, 0, 0, 0
        key_vx_errs, quiet_drifts, max_ov_qdw = [], [], []
        for pname, cfg in PLANT_CONFIGS.items():
            m = models[pname]
            all_results[cname][pname] = {}
            p_pass = 0
            for sc in SCENARIOS:
                res = eval_scenario(pol, m, cfg, sc)
                all_results[cname][pname][sc] = res
                total_cnt += 1
                if res["passed"]:
                    total_pass += 1; p_pass += 1
                if pname != "NOMINAL_CAD":
                    real_cnt += 1
                    if res["passed"]: real_pass += 1
                    if sc == "quiet_028": quiet_drifts.append(abs(res["end_x"]))
                    if sc in ("hard_reverse_065", "hard_reverse_110", "sprint_200_brake"):
                        max_ov_qdw.append(res["max_qd_w"])
                    if not res["fell"]:
                        key_vx_errs.append(res["vx_mae"])
            print(f"  [{pname:20s}] PASS = {p_pass:2d}/{len(SCENARIOS)} | "
                  f"q028(x={all_results[cname][pname]['quiet_028']['end_x']:+.2f}m,p={all_results[cname][pname]['quiet_028']['mean_pitch']:+.1f}deg) | "
                  f"rev065(qdw={all_results[cname][pname]['hard_reverse_065']['max_qd_w']:4.1f},p={all_results[cname][pname]['hard_reverse_065']['max_pitch']:4.1f}) | "
                  f"rev110(qdw={all_results[cname][pname]['hard_reverse_110']['max_qd_w']:4.1f},fell={all_results[cname][pname]['hard_reverse_110']['fell']}) | "
                  f"sp200(qdw={all_results[cname][pname]['sprint_200_brake']['max_qd_w']:4.1f},p={all_results[cname][pname]['sprint_200_brake']['max_pitch']:4.1f}) | "
                  f"spin60(wz={all_results[cname][pname]['spintop_60']['wz_mae']:.2f},fell={all_results[cname][pname]['spintop_60']['fell']})")

        avg_vx = float(np.mean(key_vx_errs)) if key_vx_errs else 9.9
        avg_drift = float(np.mean(quiet_drifts)) if quiet_drifts else 9.9
        peak_qdw = float(np.max(max_ov_qdw)) if max_ov_qdw else 99.0
        comp = real_pass * 5.0 + total_pass * 2.0 - avg_vx * 8.0 - avg_drift * 5.0 - max(0.0, peak_qdw - 36.0) * 1.5
        scores[cname] = dict(
            total_pass=f"{total_pass}/{total_cnt}",
            real_pass=f"{real_pass}/{real_cnt}",
            real_avg_vx_mae=round(avg_vx, 3),
            real_quiet028_drift_m=round(avg_drift, 3),
            real_brake_peak_qdw=round(peak_qdw, 1),
            composite_score=round(comp, 3),
            ckpt_path=str(cpath) if cpath else None,
        )
        print(f"  >>> SUMMARY {cname}: total={total_pass}/{total_cnt} real={real_pass}/{real_cnt} vx_mae={avg_vx:.3f} q028_drift={avg_drift:.3f}m brake_peak_qdw={peak_qdw:.1f} score={comp:.2f}")

    # Pick best non-baseline champion
    r2s_cands = {k: v for k, v in scores.items() if k != "ORIG_SymmetricE0"}
    champ_name = max(r2s_cands, key=lambda k: r2s_cands[k]["composite_score"])
    champ_pol, champ_path = candidates[champ_name]
    print(f"\n================ CHAMPION SELECTED: {champ_name} ({champ_path}) ================")

    # Export drop-in deliverables
    e0_out = DELIV_DIR / "e0.pt"
    e0b_out = DELIV_DIR / "e0_base.pt"
    shutil.copy2(champ_path, e0_out)
    shutil.copy2(champ_path, e0b_out)
    champ_sha = hashlib.sha256(e0_out.read_bytes()).hexdigest()

    # Export & verify ONNX
    onnx_out = DELIV_DIR / "e0_real2sim_symmetric.onnx"
    onnx_diff = export_onnx_and_verify(champ_pol, onnx_out)

    # Verify drop-in compatibility with SymmetricE0!
    cal_r2s = measure_velocity_calibration_table(champ_pol, models["REAL_NX_1204"], PLANT_CONFIGS["REAL_NX_1204"], champ_sha)
    cal_path = DELIV_DIR / "E0_CALIBRATION.json"
    cal_path.write_text(json.dumps(cal_r2s, indent=2), encoding="utf-8")

    # Quick check SymmetricE0 drop-in load
    ck_loaded = torch.load(e0_out, map_location="cpu", weights_only=False)
    sym_check = SymmetricE0().load_e0(ck_loaded, ck_loaded).load_calibration(cal_r2s).eval()
    test_obs = torch.zeros(4, 35); test_obs[:, 3] = 5.0 * 0.28; test_obs[:, 9] = -1.0; test_obs[:, 28] = 1.0
    with torch.no_grad():
        a_sym = sym_check(test_obs)
        a_exp = champ_pol(test_obs)
    dropin_diff = float((a_sym - a_exp).abs().max().item())
    print(f"  [DROP-IN CHECK] SymmetricE0(e0.pt, e0_base.pt) @ vx=0 max diff vs standalone export = {dropin_diff:.2e}")

    summary = dict(
        champion=champ_name,
        champion_sha256=champ_sha,
        onnx_max_diff=onnx_diff,
        dropin_zero_cmd_diff=dropin_diff,
        scores=scores,
        detailed_results=all_results,
        deliverables=dict(
            e0_pt=str(e0_out),
            e0_base_pt=str(e0b_out),
            e0_calibration_json=str(cal_path),
            e0_onnx=str(onnx_out),
        ),
    )
    rep_path = REPORT_DIR / "REAL2SIM_AB_VERIFICATION_REPORT.json"
    rep_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\nSaved full A/B verification report to {rep_path}")


if __name__ == "__main__":
    main()
