"""64-Case Adversarial Real-to-Sim DR v2 A/B Benchmark, Recalibration & ONNX Export Suite
for Non-Gimbal MOD4v3-HW300N60-SCUT-V14.

Head-to-head compares:
  - ORIG_SymmetricE0        (original unmodified baseline)
  - R2S_v1_champ            (Phase-2 R2S-DR v1 champion: focused_p2_final_e0_r2s.pt)
  - R2S_DRv2_focused_best   (GPU 0 R2S-DR v2 focused best)
  - R2S_DRv2_focused_final  (GPU 0 R2S-DR v2 focused final)
  - R2S_DRv2_ultra_best     (GPU 1 R2S-DR v2 ultra-wide best)
  - R2S_DRv2_ultra_final    (GPU 1 R2S-DR v2 ultra-wide final)

Across 4 Full-Mesh CPU MuJoCo Plants x 16 Scenarios = 64 tests per policy (ZERO pitch_trim!):
  1. REAL_NX_1204            : Exact 12-04/12-05 identified hardware
  2. REAL_NX_WORST_STRESS    : Heavy + Kp=50 + Kd=1.05 + 3+3 delay + gyro_lpf=0.24
  3. REAL_NX_ADVERSARIAL_V2  : ALL 6 real-world hardware degradations SIMULTANEOUSLY!
                               (L/R spring & encoder asymmetry + 0.60 braking deficit +
                                22.5V battery sag + dynamic bus jitter/3% drop + 2deg slope + IMU bias)
  4. NOMINAL_CAD             : Original 14.29 kg nominal CAD plant (zero-regression check!)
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
from manual_fsm_model import SymmetricE0

sys.path.insert(0, r"F:\RMPOLAR-RL\MOD4_REAL2SIM_20261205\code")
from eval_and_export_r2s import (
    UnifiedSymmetricE0Export,
    measure_velocity_calibration_table,
    export_onnx_and_verify,
    ACTIVE_JNTS, ACT_NAMES, CLOSURE_SITES, Q_DEF, WHEEL_R,
    XML_PATH, DONOR_WEIGHTS, REAL_META, DELIV_DIR, REPORT_DIR, ROOT,
)

PLANT_CONFIGS_V2 = {
    "REAL_NX_1204": dict(
        dx_com=-0.04334, dy_com=0.0, base_mass_scale=0.70,
        gas_spring_l=1.007, gas_spring_r=1.007,
        wheel_damping=0.025, wheel_frictionloss=0.04, leg_damping=0.35, leg_frictionloss=0.08,
        tire_mu_l=0.80, tire_mu_r=0.80,
        q_zero_off=[0.0, 0.0, 0.0, 0.0],
        leg_kp=60.0, leg_kd=1.20, leg_gain=0.99, leg_plateau=34.0,
        wh_kd=0.48, wh_lpf_alpha=0.45, wh_gain=0.92, wh_brk_gain=1.00,
        wh_stall=13.5, wh_noload=54.8, wh_plateau=5.30,
        act_delay=2, can_delay=2, jitter=False, drop_prob=0.0,
        gyro_lpf_alpha=0.28, stagger_legs=True,
        slope_deg=0.0, imu_pitch_deg=0.0, imu_roll_deg=0.0,
    ),
    "REAL_NX_WORST_STRESS": dict(
        dx_com=-0.0480, dy_com=0.004, base_mass_scale=0.82,
        gas_spring_l=1.06, gas_spring_r=1.06,
        wheel_damping=0.035, wheel_frictionloss=0.06, leg_damping=0.45, leg_frictionloss=0.10,
        tire_mu_l=0.68, tire_mu_r=0.68,
        q_zero_off=[0.0, 0.0, 0.0, 0.0],
        leg_kp=50.0, leg_kd=1.05, leg_gain=0.94, leg_plateau=32.0,
        wh_kd=0.40, wh_lpf_alpha=0.40, wh_gain=0.86, wh_brk_gain=0.85,
        wh_stall=12.0, wh_noload=53.0, wh_plateau=5.05,
        act_delay=3, can_delay=3, jitter=False, drop_prob=0.0,
        gyro_lpf_alpha=0.24, stagger_legs=True,
        slope_deg=0.0, imu_pitch_deg=0.0, imu_roll_deg=0.0,
    ),
    "REAL_NX_ADVERSARIAL_V2": dict(
        dx_com=-0.0460, dy_com=0.008, base_mass_scale=0.76,
        gas_spring_l=1.08, gas_spring_r=0.93,              # DR-1: 15% L/R spring asymmetry!
        wheel_damping=0.032, wheel_frictionloss=0.06, leg_damping=0.42, leg_frictionloss=0.12,
        tire_mu_l=0.82, tire_mu_r=0.66,                    # DR-1: L/R tire friction mismatch!
        q_zero_off=[+0.024, -0.020, -0.018, +0.022],       # DR-1: +-0.024 rad encoder zero error!
        leg_kp=55.0, leg_kd=1.12, leg_gain=0.94, leg_plateau=27.0,  # DR-4: battery sag leg limit!
        wh_kd=0.44, wh_lpf_alpha=0.42, wh_gain=0.90, wh_brk_gain=0.60,  # DR-2: 60% braking efficiency!
        wh_stall=10.2, wh_noload=46.5, wh_plateau=4.70,    # DR-4: 22.5V battery sag back-EMF!
        act_delay=2, can_delay=2, jitter=True, drop_prob=0.03,  # DR-3: dynamic bus jitter + 3% packet drop!
        gyro_lpf_alpha=0.26, stagger_legs=True,
        slope_deg=2.0, imu_pitch_deg=1.4, imu_roll_deg=-1.0,  # DR-6: 2deg floor slope + IMU bias!
    ),
    "NOMINAL_CAD": dict(
        dx_com=0.0, dy_com=0.0, base_mass_scale=1.00,
        gas_spring_l=1.00, gas_spring_r=1.00,
        wheel_damping=0.015, wheel_frictionloss=0.0, leg_damping=0.20, leg_frictionloss=0.0,
        tire_mu_l=0.90, tire_mu_r=0.90,
        q_zero_off=[0.0, 0.0, 0.0, 0.0],
        leg_kp=60.0, leg_kd=2.00, leg_gain=1.00, leg_plateau=40.0,
        wh_kd=0.60, wh_lpf_alpha=1.00, wh_gain=1.00, wh_brk_gain=1.00,
        wh_stall=28.185254, wh_noload=55.355732, wh_plateau=5.775910,
        act_delay=0, can_delay=0, jitter=False, drop_prob=0.0,
        gyro_lpf_alpha=1.00, stagger_legs=False,
        slope_deg=0.0, imu_pitch_deg=0.0, imu_roll_deg=0.0,
    ),
}

SCENARIOS_V2 = [
    "quiet_028", "quiet_022_low", "quiet_038_tall", "push_recovery",
    "standup_handoff_fwd", "standup_handoff_rev",
    "drive_calm_055", "hard_reverse_065", "hard_reverse_110",
    "sprint_200_brake", "sprint_240_high", "reverse_150",
    "spintop_25", "spintop_60", "spintop_trans", "height_cycle_drive",
]


def build_plant_v2(cfg: dict) -> mj.MjModel:
    m = mj.MjModel.from_xml_path(str(XML_PATH))
    sl_j = mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, "left_spring2_joint")
    sr_j = mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, "right_spring2_joint")
    m.body_ipos[1, 0] += cfg["dx_com"]
    m.body_ipos[1, 1] += cfg["dy_com"]
    m.body_mass[1] *= cfg["base_mass_scale"]
    m.body_inertia[1] *= cfg["base_mass_scale"]
    m.jnt_stiffness[sl_j] *= cfg["gas_spring_l"]
    m.jnt_stiffness[sr_j] *= cfg["gas_spring_r"]
    for jn in ("left_wheel_joint", "right_wheel_joint"):
        did = m.jnt_dofadr[mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, jn)]
        m.dof_damping[did] = cfg["wheel_damping"]
        m.dof_frictionloss[did] = cfg["wheel_frictionloss"]
    for jn in ("left_front1_joint", "left_rear1_joint", "right_front1_joint", "right_rear1_joint"):
        did = m.jnt_dofadr[mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, jn)]
        m.dof_damping[did] = cfg["leg_damping"]
        m.dof_frictionloss[did] = cfg["leg_frictionloss"]
    m.geom_friction[mj.mj_name2id(m, mj.mjtObj.mjOBJ_GEOM, "left_tire"), 0] = cfg["tire_mu_l"]
    m.geom_friction[mj.mj_name2id(m, mj.mjtObj.mjOBJ_GEOM, "right_tire"), 0] = cfg["tire_mu_r"]
    m.geom_friction[mj.mj_name2id(m, mj.mjtObj.mjOBJ_GEOM, "ground"), 0] = 0.5 * (cfg["tire_mu_l"] + cfg["tire_mu_r"])
    return m


def init_standing_v2(m: mj.MjModel, h_init: float, pitch_deg: float = 0.0, roll_deg: float = 0.0,
                     vx0: float = 0.0, wy0: float = 0.0) -> mj.MjData:
    d = mj.MjData(m)
    mj.mj_resetData(m, d)
    qadr = [m.jnt_qposadr[mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, n)] for n in ACTIVE_JNTS]
    vadr = [m.jnt_dofadr[mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, n)] for n in ACTIVE_JNTS]
    drvs = [(m.jnt_qposadr[mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, n)], i)
            for i, n in enumerate(["left_front1_drive_joint", "left_rear1_drive_joint",
                                   "right_front1_drive_joint", "right_rear1_drive_joint"])]
    s = float(np.clip((0.338 - h_init) / 0.30, -0.23, 0.43))
    qf = Q_DEF[0] - s + 0.14
    qr = Q_DEF[1] + s + 0.14
    ql = [qf, qr, qf, qr]
    pr, rr = math.radians(pitch_deg), math.radians(roll_deg)
    cp, sp = math.cos(pr / 2), math.sin(pr / 2)
    cr, sr = math.cos(rr / 2), math.sin(rr / 2)
    quat = np.array([cr * cp, sr * cp, cr * sp, -sr * sp])

    g_save = m.opt.gravity.copy(); m.opt.gravity[:] = 0.0
    for _ in range(90):
        d.qpos[0:3] = [0.0, 0.0, 0.65]; d.qpos[3:7] = quat; d.qvel[0:6] = 0.0
        for i in range(4):
            d.qpos[qadr[i]] = ql[i]; d.qvel[vadr[i]] = 0.0
        for dq, src in drvs:
            d.qpos[dq] = ql[src]
        mj.mj_step(m, d)
    m.opt.gravity[:] = g_save; d.qvel[:] = 0.0; mj.mj_forward(m, d)
    lw = mj.mj_name2id(m, mj.mjtObj.mjOBJ_GEOM, "left_tire")
    rw = mj.mj_name2id(m, mj.mjtObj.mjOBJ_GEOM, "right_tire")
    d.qpos[2] -= min(d.geom_xpos[lw, 2], d.geom_xpos[rw, 2]) - WHEEL_R - 0.002
    d.qvel[0] = vx0
    d.qvel[4] = wy0
    d.qvel[vadr[4]] = vx0 / WHEEL_R
    d.qvel[vadr[5]] = vx0 / WHEEL_R
    mj.mj_forward(m, d)
    return d


def eval_scenario_v2(policy: nn.Module, m: mj.MjModel, cfg: dict, scenario: str) -> dict:
    h0, p0, r0, vx0, wy0 = 0.28, 0.0, 0.0, 0.0, 0.0
    if scenario == "quiet_022_low": h0 = 0.22
    elif scenario == "quiet_038_tall": h0 = 0.38
    elif scenario == "height_cycle_drive": h0 = 0.24
    elif scenario == "standup_handoff_fwd": p0, r0, vx0, wy0 = +15.0, +6.0, +0.90, +1.40
    elif scenario == "standup_handoff_rev": p0, r0, vx0, wy0 = -15.0, -6.0, -0.90, -1.40

    d = init_standing_v2(m, h0, pitch_deg=p0, roll_deg=r0, vx0=vx0, wy0=wy0)
    qadr = [m.jnt_qposadr[mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, n)] for n in ACTIVE_JNTS]
    vadr = [m.jnt_dofadr[mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, n)] for n in ACTIVE_JNTS]
    aids = [mj.mj_name2id(m, mj.mjtObj.mjOBJ_ACTUATOR, n) for n in ACT_NAMES]
    s_pairs = [(mj.mj_name2id(m, mj.mjtObj.mjOBJ_SITE, a), mj.mj_name2id(m, mj.mjtObj.mjOBJ_SITE, b)) for a, b in CLOSURE_SITES]
    q_off = np.array(cfg["q_zero_off"], dtype=np.float64)
    total_mass = float(m.body_mass.sum())
    slope_fx = total_mass * 9.81 * math.sin(math.radians(cfg["slope_deg"]))
    imu_p_rad = math.radians(cfg["imu_pitch_deg"])
    imu_r_rad = math.radians(cfg["imu_roll_deg"])

    rng = np.random.default_rng(20261205)  # deterministic jitter/drop across policies for fair A/B!
    act_fifo = [np.zeros(6, dtype=np.float32) for _ in range(10)]
    tau_fifo = [np.zeros(6, dtype=np.float64) for _ in range(8)]
    p_des_hold = np.array([d.qpos[qadr[i]] + q_off[i] for i in range(4)], dtype=np.float64)
    wh_tau_filt = np.zeros(2, dtype=np.float64)
    gyro_filt = d.qvel[3:6].copy()
    prev_a = np.zeros(6, dtype=np.float32)
    last_sensor = None

    n_ticks = 275  # 5.5 s
    pitches, rolls, v_errs, wz_errs, h_errs, vxs = [], [], [], [], [], []
    max_qd_w, max_closure_mm, max_pitch, max_roll = 0.0, 0.0, 0.0, 0.0
    fell = False

    for tick in range(n_ticks):
        t = tick * 0.02
        cmd_vx, cmd_wz, cmd_h = 0.0, 0.0, h0
        if scenario in ("quiet_028", "standup_handoff_fwd", "standup_handoff_rev"):
            cmd_vx, cmd_wz, cmd_h = 0.0, 0.0, 0.28
        elif scenario == "quiet_022_low": cmd_vx, cmd_wz, cmd_h = 0.0, 0.0, 0.22
        elif scenario == "quiet_038_tall": cmd_vx, cmd_wz, cmd_h = 0.0, 0.0, 0.38
        elif scenario == "push_recovery":
            cmd_vx, cmd_wz, cmd_h = 0.0, 0.0, 0.28
            if tick == 75: d.qvel[0] += 0.55; d.qvel[4] += 0.6
            elif tick == 150: d.qvel[0] -= 0.55; d.qvel[4] -= 0.6
        elif scenario == "drive_calm_055": cmd_vx = 0.55 if t < 2.8 else 0.0
        elif scenario == "hard_reverse_065": cmd_vx = 0.65 if t < 2.2 else -0.65
        elif scenario == "hard_reverse_110": cmd_vx = 1.10 if t < 2.2 else -1.10
        elif scenario == "sprint_200_brake": cmd_vx = 2.00 if t < 3.0 else 0.0
        elif scenario == "sprint_240_high": cmd_vx = 2.40 if t < 3.0 else 0.0
        elif scenario == "reverse_150": cmd_vx = -1.50 if t < 3.0 else 0.0
        elif scenario == "spintop_25": cmd_vx, cmd_wz = 0.30, 2.60
        elif scenario == "spintop_60": cmd_vx, cmd_wz = 0.0, 6.00
        elif scenario == "spintop_trans": cmd_vx, cmd_wz = 0.60, -4.50
        elif scenario == "height_cycle_drive":
            cmd_vx = 0.80
            cmd_h = 0.31 + 0.09 * math.sin(2.0 * math.pi * t / 3.0 - 0.8)

        r = d.xmat[1].reshape(3, 3)
        g_body = r.T @ np.array([0.0, 0.0, -1.0])
        g_obs = g_body + np.array([imu_p_rad, imu_r_rad, 0.0])
        g_obs /= max(1e-6, float(np.linalg.norm(g_obs)))
        q_enc = np.array([((d.qpos[qadr[i]] + q_off[i] - Q_DEF[i] + math.pi) % (2.0 * math.pi) - math.pi) for i in range(4)])
        qd_enc = np.array([d.qvel[vadr[i]] * 0.1 for i in range(6)])
        sensor_now = np.concatenate([gyro_filt * 0.5, g_obs, q_enc, np.zeros(2), qd_enc]).astype(np.float32)

        if last_sensor is not None and cfg["drop_prob"] > 0.0 and tick > 4 and rng.random() < cfg["drop_prob"]:
            sensor_used = last_sensor
        else:
            sensor_used = sensor_now
        last_sensor = sensor_used

        obs = np.zeros(35, dtype=np.float32)
        obs[0] = cmd_vx; obs[2] = cmd_wz; obs[3] = 5.0 * cmd_h
        obs[4:22] = sensor_used
        obs[22:28] = prev_a
        obs[28] = 1.0
        with torch.no_grad():
            new_a = policy(torch.from_numpy(obs)[None])[0].numpy().astype(np.float32)
        prev_a = new_a.copy()

        # Dynamic bus jitter for DR-3
        ad = int(cfg["act_delay"])
        cd = int(cfg["can_delay"])
        if cfg["jitter"]:
            u = rng.random()
            ad = int(np.clip(ad + (2 if u < 0.04 else (1 if u < 0.24 else (-1 if u < 0.38 else 0))), 0, 7))
            u2 = rng.random()
            cd = int(np.clip(cd + (1 if u2 < 0.20 else (-1 if u2 < 0.32 else 0)), 0, 5))

        for sub in range(8):
            raw_g = d.qvel[3:6].copy()
            ga = cfg["gyro_lpf_alpha"]
            gyro_filt[:2] = (1.0 - ga) * gyro_filt[:2] + ga * raw_g[:2]
            gyro_filt[2] = raw_g[2]

            act_fifo.append(new_a); act_fifo.pop(0)
            a_now = act_fifo[-1 - ad]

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
                qi_enc = d.qpos[qadr[i]] + q_off[i]
                qdi = d.qvel[vadr[i]]
                raw_t = cfg["leg_kp"] * (p_des_hold[i] - qi_enc) - cfg["leg_kd"] * qdi
                hi = min(max(53.333333 * (1.0 - qdi / 16.75516), 0.0), cfg["leg_plateau"]) * cfg["leg_gain"]
                lo = max(min(-53.333333 * (1.0 + qdi / 16.75516), 0.0), -cfg["leg_plateau"]) * cfg["leg_gain"]
                tau_now[i] = np.clip(raw_t * cfg["leg_gain"], lo, hi)
            for wi, i in enumerate((4, 5)):
                qdi = d.qvel[vadr[i]]
                v_t = float(np.clip(10.0 * a_now[i], -150.0, 150.0))
                raw_t = cfg["wh_kd"] * (v_t - qdi)
                wa = cfg["wh_lpf_alpha"]
                wh_tau_filt[wi] = (1.0 - wa) * wh_tau_filt[wi] + wa * raw_t
                eff = cfg["wh_gain"] * (cfg["wh_brk_gain"] if (wh_tau_filt[wi] * qdi < 0.0 and abs(qdi) > 2.0) else 1.0)
                hi = min(max(cfg["wh_stall"] * (1.0 - qdi / cfg["wh_noload"]), 0.0), cfg["wh_plateau"])
                lo = max(min(-cfg["wh_stall"] * (1.0 + qdi / cfg["wh_noload"]), 0.0), -cfg["wh_plateau"])
                tau_now[i] = np.clip(wh_tau_filt[wi] * eff, lo, hi)

            tau_fifo.append(tau_now); tau_fifo.pop(0)
            tau_apply = tau_fifo[-1 - cd]
            for i in range(6):
                d.ctrl[aids[i]] = tau_apply[i]
            d.xfrc_applied[1, 0] = slope_fx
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
        if tick >= 40:
            v_errs.append(abs(vx_b - cmd_vx))
            wz_errs.append(abs(wz_b - cmd_wz))
            h_errs.append(abs(float(d.qpos[2]) - cmd_h))
        if abs(pitch_deg) > 45.0 or abs(roll_deg) > 38.0 or d.qpos[2] < 0.13 or c_mm > 25.0 or not np.isfinite(d.qpos).all():
            fell = True
            break

    allow_ov = scenario in ("sprint_240_high",)
    ov_trip = (not allow_ov) and (max_qd_w > 38.0)
    vx_mae_val = float(np.mean(v_errs)) if v_errs else 9.9
    max_fwd_v = float(np.max(vxs)) if vxs else 0.0
    passed = (not fell) and (not ov_trip) and (max_closure_mm < 22.0)
    if scenario.startswith("quiet_"):
        # Allow slightly wider drift on 2deg slope adversarial plant (0.45m), strict 0.35m on flat!
        d_lim = 0.48 if abs(cfg["slope_deg"]) > 0.5 else 0.35
        v_lim = 0.12 if abs(cfg["slope_deg"]) > 0.5 else 0.08
        passed = passed and (float(np.mean(np.abs(vxs[65:]))) < v_lim) and (abs(float(d.qpos[0])) < d_lim)
    elif scenario.startswith("standup_handoff_"):
        # Must recover cleanly to quiet upright balance within 1.5s!
        passed = passed and (float(np.mean(np.abs(vxs[90:]))) < 0.12) and (float(np.mean(np.abs(pitches[90:]))) < 6.0)
    elif scenario == "drive_calm_055":
        passed = passed and (vx_mae_val < 0.16) and (max_fwd_v > 0.42)
    elif scenario == "sprint_200_brake":
        passed = passed and (vx_mae_val < 0.45) and (max_fwd_v > 1.50)
    elif scenario == "sprint_240_high":
        passed = passed and (max_fwd_v > 1.75)
    elif scenario == "reverse_150":
        passed = passed and (vx_mae_val < 0.35) and (float(np.min(vxs)) < -1.15)
    elif scenario in ("spintop_25", "spintop_60", "spintop_trans"):
        passed = passed and (float(np.mean(wz_errs)) < 0.45)

    return dict(
        passed=passed, fell=fell, ov38_trip=ov_trip,
        vx_mae=round(vx_mae_val, 3), max_fwd_v=round(max_fwd_v, 2),
        min_v=round(float(np.min(vxs)) if vxs else 0.0, 2),
        wz_mae=round(float(np.mean(wz_errs)) if wz_errs else 9.9, 3),
        h_mae_mm=round(float(np.mean(h_errs)) * 1000.0 if h_errs else 999.0, 1),
        mean_pitch=round(float(np.mean(pitches[55:])) if len(pitches) > 55 else float(np.mean(pitches)), 2),
        max_pitch=round(max_pitch, 1), max_roll=round(max_roll, 1),
        max_qd_w=round(max_qd_w, 1), end_x=round(float(d.qpos[0]), 2),
        max_clos_mm=round(max_closure_mm, 2),
    )


def main():
    torch.set_num_threads(4)
    e0_ck = torch.load(DONOR_WEIGHTS / "e0.pt", map_location="cpu", weights_only=False)
    e0b_ck = torch.load(DONOR_WEIGHTS / "e0_base.pt", map_location="cpu", weights_only=False)
    cal = json.loads((REAL_META / "E0_CALIBRATION.json").read_text(encoding="utf-8"))
    pol_orig = SymmetricE0().load_e0(e0_ck, e0b_ck).load_calibration(cal).eval()

    cand_dir = ROOT / "checkpoints"
    candidates = {"ORIG_SymmetricE0": (pol_orig, None)}
    for label, fn in [
        ("R2S_v1_champ", "focused_p2_final_e0_r2s.pt"),
        ("R2S_DRv2_focused_best", "drv2_focused_best_e0_r2s.pt"),
        ("R2S_DRv2_focused_final", "drv2_focused_final_e0_r2s.pt"),
        ("R2S_DRv2_ultra_best", "drv2_ultra_best_e0_r2s.pt"),
        ("R2S_DRv2_ultra_final", "drv2_ultra_final_e0_r2s.pt"),
    ]:
        p = cand_dir / fn
        if p.exists():
            candidates[label] = (UnifiedSymmetricE0Export(p).eval(), p)

    models = {pn: build_plant_v2(cfg) for pn, cfg in PLANT_CONFIGS_V2.items()}
    all_results, scores = {}, {}

    for cname, (pol, cpath) in candidates.items():
        print(f"\n================ EVALUATING {cname} (64 CASES) ================", flush=True)
        all_results[cname] = {}
        tot_p, real_p, adv_p, tot_n, real_n = 0, 0, 0, 0, 0
        falls, ovs = 0, 0
        vx_maes, q028_drifts, brake_qdws = [], [], []
        for pname, cfg in PLANT_CONFIGS_V2.items():
            m = models[pname]
            all_results[cname][pname] = {}
            pp = 0
            for sc in SCENARIOS_V2:
                res = eval_scenario_v2(pol, m, cfg, sc)
                all_results[cname][pname][sc] = res
                tot_n += 1
                if res["passed"]: tot_p += 1; pp += 1
                if res["fell"]: falls += 1
                if res["ov38_trip"]: ovs += 1
                if pname != "NOMINAL_CAD":
                    real_n += 1
                    if res["passed"]: real_p += 1
                    if pname == "REAL_NX_ADVERSARIAL_V2" and res["passed"]: adv_p += 1
                    if sc == "quiet_028": q028_drifts.append(abs(res["end_x"]))
                    if sc in ("hard_reverse_065", "hard_reverse_110", "sprint_200_brake"):
                        brake_qdws.append(res["max_qd_w"])
                    if not res["fell"]: vx_maes.append(res["vx_mae"])
            r_p = all_results[cname][pname]
            print(
                f"  [{pname:22s}] PASS={pp:2d}/{len(SCENARIOS_V2)} | "
                f"q028(x={r_p['quiet_028']['end_x']:+.2f}m,p={r_p['quiet_028']['mean_pitch']:+.1f}) | "
                f"su_f/r({int(r_p['standup_handoff_fwd']['passed'])}/{int(r_p['standup_handoff_rev']['passed'])}) | "
                f"rev065(qdw={r_p['hard_reverse_065']['max_qd_w']:4.1f}) | "
                f"sp200(v={r_p['sprint_200_brake']['max_fwd_v']:4.2f},qdw={r_p['sprint_200_brake']['max_qd_w']:4.1f}) | "
                f"spin60(wz={r_p['spintop_60']['wz_mae']:.2f})",
                flush=True,
            )
        avg_vx = float(np.mean(vx_maes)) if vx_maes else 9.9
        avg_dr = float(np.mean(q028_drifts)) if q028_drifts else 9.9
        pk_qdw = float(np.max(brake_qdws)) if brake_qdws else 99.0
        comp = real_p * 5.0 + adv_p * 3.0 + tot_p * 2.0 - falls * 20.0 - ovs * 8.0 - avg_vx * 10.0 - avg_dr * 4.0
        scores[cname] = dict(
            total_pass=f"{tot_p}/{tot_n}",
            real_pass=f"{real_p}/{real_n}",
            adversarial_pass=f"{adv_p}/{len(SCENARIOS_V2)}",
            falls=falls, ov38_trips=ovs,
            real_avg_vx_mae=round(avg_vx, 3),
            real_quiet028_drift_m=round(avg_dr, 3),
            real_brake_peak_qdw=round(pk_qdw, 1),
            composite_score=round(comp, 2),
            ckpt_path=str(cpath) if cpath else None,
        )
        print(f"  >>> SUMMARY {cname}: total={tot_p}/{tot_n} real={real_p}/{real_n} adv={adv_p}/16 falls={falls} ov38={ovs} vx_mae={avg_vx:.3f} score={comp:.2f}", flush=True)

    # Select overall champion across all R2S policies!
    r2s_cands = {k: v for k, v in scores.items() if k != "ORIG_SymmetricE0"}
    champ_name = max(r2s_cands, key=lambda k: r2s_cands[k]["composite_score"])
    champ_pol, champ_path = candidates[champ_name]
    print(f"\n================ OVERALL CHAMPION SELECTED: {champ_name} ({champ_path}) ================", flush=True)

    # Export updated drop-in deliverables!
    e0_out = DELIV_DIR / "e0.pt"
    e0b_out = DELIV_DIR / "e0_base.pt"
    shutil.copy2(champ_path, e0_out)
    shutil.copy2(champ_path, e0b_out)
    champ_sha = hashlib.sha256(e0_out.read_bytes()).hexdigest()

    onnx_out = DELIV_DIR / "e0_real2sim_symmetric.onnx"
    onnx_diff = export_onnx_and_verify(champ_pol, onnx_out)

    # Recalibrate E0_CALIBRATION.json on REAL_NX_1204
    cal_cfg = dict(PLANT_CONFIGS_V2["REAL_NX_1204"])
    cal_r2s = measure_velocity_calibration_table(champ_pol, models["REAL_NX_1204"], cal_cfg, champ_sha)
    cal_path = DELIV_DIR / "E0_CALIBRATION.json"
    cal_path.write_text(json.dumps(cal_r2s, indent=2), encoding="utf-8")

    # Drop-in equivalence check
    ck_loaded = torch.load(e0_out, map_location="cpu", weights_only=False)
    sym_check = SymmetricE0().load_e0(ck_loaded, ck_loaded).load_calibration(cal_r2s).eval()
    test_obs = torch.zeros(4, 35); test_obs[:, 3] = 5.0 * 0.28; test_obs[:, 9] = -1.0; test_obs[:, 28] = 1.0
    with torch.no_grad():
        dropin_diff = float((sym_check(test_obs) - champ_pol(test_obs)).abs().max().item())
    print(f"  [DROP-IN CHECK] SymmetricE0(e0.pt, e0_base.pt) max diff vs standalone = {dropin_diff:.2e}", flush=True)

    rep_path = REPORT_DIR / "REAL2SIM_DRV2_64CASE_REPORT.json"
    rep_path.write_text(json.dumps(dict(
        champion=champ_name,
        champion_sha256=champ_sha,
        onnx_max_diff=onnx_diff,
        dropin_zero_cmd_diff=dropin_diff,
        scores=scores,
        detailed_results=all_results,
    ), indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\nSaved 64-case R2S-DR v2 benchmark report to {rep_path}", flush=True)


if __name__ == "__main__":
    main()
