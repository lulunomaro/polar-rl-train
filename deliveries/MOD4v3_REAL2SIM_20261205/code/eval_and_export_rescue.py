"""96-Case Unified Real-to-Sim Driving + High-Impact Self-Rescue + Random Fallen Gentle Standup
Full-Mesh CPU MuJoCo A/B Benchmark & Drop-In ONNX/PT Export Suite for Non-Gimbal MOD4v3.

Compares:
  - ORIG_SymmetricE0        (original unmodified baseline)
  - R2S_DRv2_champ          (previous 61/64 driving champion BEFORE standup/rescue training)
  - RESCUE_focused_best     (GPU 0 unified focused best)
  - RESCUE_focused_final    (GPU 0 unified focused final)
  - RESCUE_ultra_best       (GPU 1 unified ultra-wide best)
  - RESCUE_ultra_final      (GPU 1 unified ultra-wide final)

96 Tests per policy (ALL with ZERO pitch_trim!):
  - Part A (64 cases): 4 Plants (REAL_NX_1204, WORST_STRESS, ADVERSARIAL_V2, NOMINAL_CAD) x 16 Driving/Balance/Spin/Handoff
  - Part B (16 cases): 2 Real Plants (REAL_NX_1204, ADVERSARIAL_V2) x 8 Physically-Settled Random Fallen Gentle Standup poses
                       (belly_rear, belly_front, tail_slump, nose_slump, asym_side45, side85_L, side85_R, inverted_155)
  - Part C (16 cases): 2 Real Plants (REAL_NX_1204, ADVERSARIAL_V2) x 8 High-Impact Mid-Motion Self-Rescue shocks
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
from eval_and_export_drv2 import (
    PLANT_CONFIGS_V2,
    SCENARIOS_V2,
    build_plant_v2,
    init_standing_v2,
    eval_scenario_v2,
)

# 8 Physically-settled Fallen Test Cases matching real logs + full roll/inverted range
FALLEN_CASES = [
    ("fall_belly_rear",   [+2.54, +0.90, +2.54, +0.90],   0.0,    0.0, 220),
    ("fall_belly_front",  [-0.60, -2.35, -0.60, -2.35],   0.0,    0.0, 220),
    ("fall_tail_slump",   [+0.62, -1.12, +0.68, -1.08], -32.0,    0.0,  60),
    ("fall_nose_slump",   [+1.15, +0.05, +1.15, +0.05], +34.0,    0.0,  60),
    ("fall_asym_side45",  [+2.60, +1.02, +1.60, -0.15],  -4.0,  -42.0,  70),
    ("fall_side85_left",  [+1.20, -0.35, +1.35, -0.25],  -8.0,  -85.0, 180),
    ("fall_side85_right", [+1.35, -0.25, +1.20, -0.35],  -8.0,  +85.0, 180),
    ("fall_inverted_155", [+1.50, -0.20, +1.45, -0.25],  -5.0, +155.0, 200),
]

# 8 High-Impact Mid-Motion Self-Rescue Shocks: (name, cmd_vx, cmd_wz, shocks=[(tick, dvx, dvy, dvz, dwx, dwy)])
RESCUE_CASES = [
    ("rescue_fwd_slam",    0.0,  0.0, [(60, +1.70,  0.00, +0.20,  0.0, +3.8)]),
    ("rescue_rev_slam",    0.0,  0.0, [(60, -1.70,  0.00, +0.20,  0.0, -3.8)]),
    ("rescue_side_left",   0.0,  0.0, [(60,  0.00, -1.00, +0.15, -3.8, +0.8)]),
    ("rescue_side_right", +1.0,  0.0, [(75,  0.00, +1.00, +0.15, +3.8, -0.8)]),
    ("rescue_drive_head", +1.2,  0.0, [(75, -1.60,  0.20, +0.25, +1.0, +3.6)]),
    ("rescue_drive_rear", +0.8,  0.0, [(75, +1.60, -0.20, +0.25, -1.0, -3.6)]),
    ("rescue_spin_hit",    0.0, +4.0, [(75, +1.30, +0.60, +0.20, +2.5, +3.2)]),
    ("rescue_double_hit", +0.4,  0.0, [(60, +1.40, -0.60, +0.15, -2.6, +3.2),
                                       (175, -1.50, +0.60, +0.15, +2.6, -3.2)]),
]


def init_fallen_data(m: mj.MjModel, ql, pitch_deg: float, roll_deg: float, settle_steps: int) -> mj.MjData:
    d = mj.MjData(m)
    mj.mj_resetData(m, d)
    qadr = [m.jnt_qposadr[mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, n)] for n in ACTIVE_JNTS]
    vadr = [m.jnt_dofadr[mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, n)] for n in ACTIVE_JNTS]
    drvs = [(m.jnt_qposadr[mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, n)], i)
            for i, n in enumerate(["left_front1_drive_joint", "left_rear1_drive_joint",
                                   "right_front1_drive_joint", "right_rear1_drive_joint"])]
    pr, rr = math.radians(pitch_deg), math.radians(roll_deg)
    cp, sp = math.cos(pr * 0.5), math.sin(pr * 0.5)
    cr, sr = math.cos(rr * 0.5), math.sin(rr * 0.5)
    quat = np.array([cr * cp, sr * cp, cr * sp, -sr * sp])
    g_save = m.opt.gravity.copy(); m.opt.gravity[:] = 0.0
    for _ in range(90):
        d.qpos[0:3] = [0.0, 0.0, 0.85]; d.qpos[3:7] = quat; d.qvel[0:6] = 0.0
        for i in range(4):
            d.qpos[qadr[i]] = ql[i]; d.qvel[vadr[i]] = 0.0
        for dq, src in drvs:
            d.qpos[dq] = ql[src]
        mj.mj_step(m, d)
    m.opt.gravity[:] = g_save; d.qvel[:] = 0.0; mj.mj_forward(m, d)
    z_min = float(np.min(d.geom_xpos[1:, 2])) - 0.068
    d.qpos[2] -= z_min - 0.015
    mj.mj_forward(m, d)
    for _ in range(settle_steps):
        d.ctrl[:] = 0.0
        mj.mj_step(m, d)
    d.qvel[:] = 0.0
    mj.mj_forward(m, d)
    return d


def run_unified_episode(policy: nn.Module, m: mj.MjModel, cfg: dict, d_init: mj.MjData,
                        cmd_vx: float, cmd_wz: float, cmd_h: float, n_ticks: int,
                        shocks: list | None = None, is_standup: bool = False) -> dict:
    d = mj.MjData(m)
    d.qpos[:] = d_init.qpos
    d.qvel[:] = d_init.qvel
    mj.mj_forward(m, d)

    qadr = [m.jnt_qposadr[mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, n)] for n in ACTIVE_JNTS]
    vadr = [m.jnt_dofadr[mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, n)] for n in ACTIVE_JNTS]
    aids = [mj.mj_name2id(m, mj.mjtObj.mjOBJ_ACTUATOR, n) for n in ACT_NAMES]
    s_pairs = [(mj.mj_name2id(m, mj.mjtObj.mjOBJ_SITE, a), mj.mj_name2id(m, mj.mjtObj.mjOBJ_SITE, b)) for a, b in CLOSURE_SITES]
    q_off = np.array(cfg["q_zero_off"], dtype=np.float64)
    total_mass = float(m.body_mass.sum())
    slope_fx = total_mass * 9.81 * math.sin(math.radians(cfg["slope_deg"]))
    imu_p_rad = math.radians(cfg["imu_pitch_deg"])
    imu_r_rad = math.radians(cfg["imu_roll_deg"])

    rng = np.random.default_rng(20261235)
    q_enc0 = np.array([d.qpos[qadr[i]] + q_off[i] for i in range(4)], dtype=np.float64)
    a0 = np.zeros(6, dtype=np.float32)
    if is_standup:
        a0[:4] = np.clip((((q_enc0 - Q_DEF[:4] + math.pi) % (2.0 * math.pi) - math.pi) * 2.0), -6.0, 6.0)
    act_fifo = [a0.copy() for _ in range(10)]
    tau_fifo = [np.zeros(6, dtype=np.float64) for _ in range(8)]
    p_des_hold = q_enc0.copy()
    wh_tau_filt = np.zeros(2, dtype=np.float64)
    gyro_filt = d.qvel[3:6].copy()
    prev_a = a0.copy()
    last_sensor = None

    shock_map = {tk: vals for tk, *vals in (shocks or [])}
    max_qd_w, max_tau_leg, max_clos_mm, max_vz = 0.0, 0.0, 0.0, 0.0
    upright_ticks_streak = 0
    standup_time_s = None
    last_upright_frac_hist = []
    broken = False

    for tick in range(n_ticks):
        if tick in shock_map:
            dvx, dvy, dvz, dwx, dwy = shock_map[tick]
            d.qvel[0] += dvx; d.qvel[1] += dvy; d.qvel[2] += dvz
            d.qvel[3] += dwx; d.qvel[4] += dwy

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

        ad = int(cfg["act_delay"]); cd = int(cfg["can_delay"])
        if cfg["jitter"]:
            u = rng.random()
            ad = int(np.clip(ad + (2 if u < 0.04 else (1 if u < 0.24 else (-1 if u < 0.38 else 0))), 0, 7))
            u2 = rng.random()
            cd = int(np.clip(cd + (1 if u2 < 0.20 else (-1 if u2 < 0.32 else 0)), 0, 5))

        for sub in range(8):
            raw_g = d.qvel[3:6].copy(); ga = cfg["gyro_lpf_alpha"]
            gyro_filt[:2] = (1.0 - ga) * gyro_filt[:2] + ga * raw_g[:2]; gyro_filt[2] = raw_g[2]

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
                qi_enc = d.qpos[qadr[i]] + q_off[i]; qdi = d.qvel[vadr[i]]
                raw_t = cfg["leg_kp"] * (p_des_hold[i] - qi_enc) - cfg["leg_kd"] * qdi
                hi = min(max(53.333333 * (1.0 - qdi / 16.75516), 0.0), cfg["leg_plateau"]) * cfg["leg_gain"]
                lo = max(min(-53.333333 * (1.0 + qdi / 16.75516), 0.0), -cfg["leg_plateau"]) * cfg["leg_gain"]
                tau_now[i] = np.clip(raw_t * cfg["leg_gain"], lo, hi)
            for wi, i in enumerate((4, 5)):
                qdi = d.qvel[vadr[i]]; v_t = float(np.clip(10.0 * a_now[i], -150.0, 150.0))
                raw_t = cfg["wh_kd"] * (v_t - qdi); wa = cfg["wh_lpf_alpha"]
                wh_tau_filt[wi] = (1.0 - wa) * wh_tau_filt[wi] + wa * raw_t
                eff = cfg["wh_gain"] * (cfg["wh_brk_gain"] if (wh_tau_filt[wi] * qdi < 0.0 and abs(qdi) > 2.0) else 1.0)
                hi = min(max(cfg["wh_stall"] * (1.0 - qdi / cfg["wh_noload"]), 0.0), cfg["wh_plateau"])
                lo = max(min(-cfg["wh_stall"] * (1.0 + qdi / cfg["wh_noload"]), 0.0), -cfg["wh_plateau"])
                tau_now[i] = np.clip(wh_tau_filt[wi] * eff, lo, hi)

            tau_fifo.append(tau_now); tau_fifo.pop(0)
            tau_apply = tau_fifo[-1 - cd]
            for i in range(6): d.ctrl[aids[i]] = tau_apply[i]
            d.xfrc_applied[1, 0] = slope_fx
            mj.mj_step(m, d)
            max_qd_w = max(max_qd_w, abs(float(d.qvel[vadr[4]])), abs(float(d.qvel[vadr[5]])))
            max_tau_leg = max(max_tau_leg, float(np.max(np.abs(tau_apply[:4]))))
            max_vz = max(max_vz, abs(float(d.qvel[2])))

        if not np.isfinite(d.qpos).all():
            broken = True
            break
        r = d.xmat[1].reshape(3, 3)
        pitch_deg = math.degrees(math.asin(float(np.clip(-r[2, 0], -1.0, 1.0))))
        roll_deg = math.degrees(math.atan2(float(r[2, 1]), float(r[2, 2])))
        c_mm = 1000.0 * max(float(np.linalg.norm(d.site_xpos[a] - d.site_xpos[b])) for a, b in s_pairs)
        max_clos_mm = max(max_clos_mm, c_mm)
        up_now = (abs(pitch_deg) < 15.0) and (abs(roll_deg) < 12.0) and (float(d.qpos[2]) > 0.215)
        if up_now:
            upright_ticks_streak += 1
            if standup_time_s is None and upright_ticks_streak >= 25:
                standup_time_s = round((tick - 25) * 0.02, 2)
        else:
            upright_ticks_streak = 0
        if tick >= n_ticks - 50:  # final 1.0s settled verification
            last_upright_frac_hist.append(1.0 if up_now else 0.0)

    end_upright = (not broken) and (len(last_upright_frac_hist) > 0) and (float(np.mean(last_upright_frac_hist)) >= 0.90)
    ov38 = max_qd_w > 38.0
    passed = end_upright and (not ov38) and (max_clos_mm < 25.0)
    return dict(
        passed=passed, end_upright=end_upright, broken=broken, ov38_trip=ov38,
        standup_time_s=standup_time_s,
        max_qd_w=round(max_qd_w, 1),
        max_tau_leg=round(max_tau_leg, 1),
        max_vz=round(max_vz, 2),
        max_clos_mm=round(max_clos_mm, 2),
        end_z=round(float(d.qpos[2]), 3) if not broken else 0.0,
    )


def run_flat_stability_case(policy: nn.Module, m: mj.MjModel, cfg: dict, case_name: str) -> dict:
    """SCUT/Fudan-grade chassis flatness & anti-lurch stability test matching interactive WASD player!"""
    d = init_standing_v2(m, 0.28)
    qadr = [m.jnt_qposadr[mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, n)] for n in ACTIVE_JNTS]
    vadr = [m.jnt_dofadr[mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, n)] for n in ACTIVE_JNTS]
    aids = [mj.mj_name2id(m, mj.mjtObj.mjOBJ_ACTUATOR, n) for n in ACT_NAMES]
    q_off = np.array(cfg["q_zero_off"], dtype=np.float64)
    total_mass = float(m.body_mass.sum())
    slope_fx = total_mass * 9.81 * math.sin(math.radians(cfg["slope_deg"]))
    imu_p_rad = math.radians(cfg["imu_pitch_deg"])
    imu_r_rad = math.radians(cfg["imu_roll_deg"])
    rng = np.random.default_rng(20261265)
    q_enc0 = np.array([d.qpos[qadr[i]] + q_off[i] for i in range(4)], dtype=np.float64)
    a0 = np.zeros(6, dtype=np.float32)
    act_fifo = [a0.copy() for _ in range(10)]
    tau_fifo = [np.zeros(6, dtype=np.float64) for _ in range(8)]
    p_des_hold = q_enc0.copy()
    wh_tau_filt = np.zeros(2, dtype=np.float64)
    gyro_filt = np.zeros(3, dtype=np.float64)
    prev_a = a0.copy()
    last_sensor = None

    if case_name == "flat_cruise_150":
        seq = [(0.0, 0.0)] * 20 + [(1.5, 0.0)] * 180
        win = (70, 200)
    elif case_name == "flat_turn_150_22":
        seq = [(0.0, 0.0)] * 20 + [(1.5, 2.2)] * 180
        win = (70, 200)
    elif case_name == "flat_rev_120":
        seq = [(0.0, 0.0)] * 20 + [(-1.2, 0.0)] * 180
        win = (70, 200)
    else:  # flat_brake_lurch (W 1.8 -> release -> S -1.2)
        seq = [(1.8, 0.0)] * 100 + [(0.0, 0.0)] * 75 + [(-1.2, 0.0)] * 75
        win = (20, 250)

    ps, rs, zs, vxs = [], [], [], []
    max_qdw, max_pitch_all, min_z_all = 0.0, 0.0, 9.9
    non_tire_hits = 0
    fell = False
    gnd_gid = mj.mj_name2id(m, mj.mjtObj.mjOBJ_GEOM, "ground")
    lw_gid = mj.mj_name2id(m, mj.mjtObj.mjOBJ_GEOM, "left_tire")
    rw_gid = mj.mj_name2id(m, mj.mjtObj.mjOBJ_GEOM, "right_tire")
    for tick, (cvx, cwz) in enumerate(seq):
        r = d.xmat[1].reshape(3, 3)
        g_obs = r.T @ np.array([0.0, 0.0, -1.0]) + np.array([imu_p_rad, imu_r_rad, 0.0])
        g_obs /= max(1e-6, float(np.linalg.norm(g_obs)))
        q_enc = np.array([((d.qpos[qadr[i]] + q_off[i] - Q_DEF[i] + math.pi) % (2.0 * math.pi) - math.pi) for i in range(4)])
        qd_enc = np.array([d.qvel[vadr[i]] * 0.1 for i in range(6)])
        s_now = np.concatenate([gyro_filt * 0.5, g_obs, q_enc, np.zeros(2), qd_enc]).astype(np.float32)
        s_used = last_sensor if (last_sensor is not None and cfg["drop_prob"] > 0.0 and tick > 4 and rng.random() < cfg["drop_prob"]) else s_now
        last_sensor = s_used
        obs = np.zeros(35, dtype=np.float32)
        obs[0] = cvx; obs[2] = cwz; obs[3] = 5.0 * 0.28; obs[4:22] = s_used; obs[22:28] = prev_a; obs[28] = 1.0
        with torch.no_grad():
            new_a = policy(torch.from_numpy(obs)[None])[0].numpy().astype(np.float32)
        prev_a = new_a.copy()
        ad = int(cfg["act_delay"]); cd = int(cfg["can_delay"])
        for sub in range(8):
            raw_g = d.qvel[3:6].copy(); ga = cfg["gyro_lpf_alpha"]
            gyro_filt[:2] = (1.0 - ga) * gyro_filt[:2] + ga * raw_g[:2]; gyro_filt[2] = raw_g[2]
            act_fifo.append(new_a); act_fifo.pop(0)
            a_now = act_fifo[-1 - ad]
            if cfg["stagger_legs"]:
                ls = (tick * 8 + sub) % 4
                for fi, ri in [(0, 1), (2, 3)]:
                    fg = Q_DEF[fi] + 0.5 * a_now[fi]; rg = Q_DEF[ri] + 0.5 * a_now[ri]
                    dl = float(np.clip(fg - rg, 0.17265192458887935, 1.7508937980913823))
                    if ls == fi: p_des_hold[fi] = rg + dl
                    if ls == ri: p_des_hold[ri] = rg
            elif sub % 4 == 0:
                for fi, ri in [(0, 1), (2, 3)]:
                    fg = Q_DEF[fi] + 0.5 * a_now[fi]; rg = Q_DEF[ri] + 0.5 * a_now[ri]
                    dl = float(np.clip(fg - rg, 0.17265192458887935, 1.7508937980913823))
                    p_des_hold[fi] = rg + dl; p_des_hold[ri] = rg
            tau_now = np.zeros(6)
            for i in range(4):
                qi = d.qpos[qadr[i]] + q_off[i]; qdi = d.qvel[vadr[i]]
                hi = min(max(53.333333 * (1.0 - qdi / 16.75516), 0.0), cfg["leg_plateau"]) * cfg["leg_gain"]
                lo = max(min(-53.333333 * (1.0 + qdi / 16.75516), 0.0), -cfg["leg_plateau"]) * cfg["leg_gain"]
                tau_now[i] = np.clip((cfg["leg_kp"] * (p_des_hold[i] - qi) - cfg["leg_kd"] * qdi) * cfg["leg_gain"], lo, hi)
            for wi, i in enumerate((4, 5)):
                qdi = d.qvel[vadr[i]]; v_t = float(np.clip(10.0 * a_now[i], -150.0, 150.0))
                wh_tau_filt[wi] = (1.0 - cfg["wh_lpf_alpha"]) * wh_tau_filt[wi] + cfg["wh_lpf_alpha"] * cfg["wh_kd"] * (v_t - qdi)
                eff = cfg["wh_gain"] * (cfg["wh_brk_gain"] if (wh_tau_filt[wi] * qdi < 0.0 and abs(qdi) > 2.0) else 1.0)
                hi = min(max(cfg["wh_stall"] * (1.0 - qdi / cfg["wh_noload"]), 0.0), cfg["wh_plateau"])
                lo = max(min(-cfg["wh_stall"] * (1.0 + qdi / cfg["wh_noload"]), 0.0), -cfg["wh_plateau"])
                tau_now[i] = np.clip(wh_tau_filt[wi] * eff, lo, hi)
            tau_fifo.append(tau_now); tau_fifo.pop(0)
            for i in range(6): d.ctrl[aids[i]] = tau_fifo[-1 - cd][i]
            d.xfrc_applied[1, 0] = slope_fx
            mj.mj_step(m, d)
            max_qdw = max(max_qdw, abs(float(d.qvel[vadr[4]])), abs(float(d.qvel[vadr[5]])))
            for ci in range(d.ncon):
                c = d.contact[ci]
                if (c.geom1 == gnd_gid and c.geom2 not in (lw_gid, rw_gid)) or (c.geom2 == gnd_gid and c.geom1 not in (lw_gid, rw_gid)):
                    non_tire_hits += 1
        if not np.isfinite(d.qpos).all():
            fell = True; break
        r = d.xmat[1].reshape(3, 3)
        p_deg = math.degrees(math.asin(float(np.clip(-r[2, 0], -1.0, 1.0))))
        r_deg = math.degrees(math.atan2(float(r[2, 1]), float(r[2, 2])))
        z = float(d.qpos[2])
        if abs(p_deg) > 45.0 or abs(r_deg) > 35.0 or z < 0.14:
            fell = True
        max_pitch_all = max(max_pitch_all, abs(p_deg))
        min_z_all = min(min_z_all, z)
        if win[0] <= tick < win[1]:
            ps.append(p_deg); rs.append(r_deg); zs.append(z); vxs.append(float(r[:, 0] @ d.qvel[0:3]))

    mp = float(np.mean(ps)) if ps else 99.0
    sp = float(np.std(ps)) if ps else 99.0
    mvx = float(np.mean(vxs)) if vxs else 0.0
    ov = max_qdw > 38.0
    no_bonk = (non_tire_hits == 0)
    if case_name == "flat_cruise_150":
        ok = (not fell) and (not ov) and no_bonk and abs(mp) <= 5.0 and sp <= 1.8 and max_pitch_all <= 13.0 and min_z_all >= 0.255 and mvx >= 1.25
    elif case_name == "flat_turn_150_22":
        ok = (not fell) and (not ov) and no_bonk and abs(mp) <= 6.0 and max_pitch_all <= 15.0 and min_z_all >= 0.250 and mvx >= 1.15
    elif case_name == "flat_rev_120":
        ok = (not fell) and (not ov) and no_bonk and abs(mp) <= 6.0 and sp <= 3.0 and max_pitch_all <= 15.0 and min_z_all >= 0.245 and mvx <= -0.95
    else:
        ok = (not fell) and (not ov) and no_bonk and max_pitch_all <= 16.0 and min_z_all >= 0.245
    return dict(
        passed=ok, fell=fell, ov38_trip=ov, non_tire_hits=non_tire_hits,
        mean_pitch=round(mp, 2), std_pitch=round(sp, 2),
        max_pitch=round(max_pitch_all, 1), min_z=round(min_z_all, 3),
        mean_vx=round(mvx, 2), max_qd_w=round(max_qdw, 1),
    )


def run_user_play_log_replay(policy: nn.Module, m: mj.MjModel, cfg: dict) -> dict:
    """Replay the EXACT 5-stop W-press/release command trace from user's play_20261205_165421.csv!
    Zero non-tire ground hits (guide_wheel/belly) strictly required!"""
    # Exact 550-tick user trace: 5x W(+1.5) -> release(0.0) stops!
    seq = [(0.0, 0.0)] * 550
    for a, b in [(153, 196), (248, 280), (312, 349), (398, 427), (459, 492)]:
        for k in range(a, b):
            seq[k] = (1.50, 0.0)
    d = init_standing_v2(m, 0.28)
    qadr = [m.jnt_qposadr[mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, n)] for n in ACTIVE_JNTS]
    vadr = [m.jnt_dofadr[mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, n)] for n in ACTIVE_JNTS]
    aids = [mj.mj_name2id(m, mj.mjtObj.mjOBJ_ACTUATOR, n) for n in ACT_NAMES]
    gnd_gid = mj.mj_name2id(m, mj.mjtObj.mjOBJ_GEOM, "ground")
    lw_gid = mj.mj_name2id(m, mj.mjtObj.mjOBJ_GEOM, "left_tire")
    rw_gid = mj.mj_name2id(m, mj.mjtObj.mjOBJ_GEOM, "right_tire")
    q_off = np.array(cfg["q_zero_off"], dtype=np.float64)
    slope_fx = float(m.body_mass.sum()) * 9.81 * math.sin(math.radians(cfg["slope_deg"]))
    imu_p_rad, imu_r_rad = math.radians(cfg["imu_pitch_deg"]), math.radians(cfg["imu_roll_deg"])
    q_enc0 = np.array([d.qpos[qadr[i]] + q_off[i] for i in range(4)], dtype=np.float64)
    a0 = np.zeros(6, dtype=np.float32)
    act_fifo = [a0.copy() for _ in range(10)]
    tau_fifo = [np.zeros(6, dtype=np.float64) for _ in range(8)]
    p_des_hold = q_enc0.copy()
    wh_tau_filt = np.zeros(2, dtype=np.float64)
    gyro_filt = np.zeros(3, dtype=np.float64)
    prev_a = a0.copy()
    non_tire_hits, max_qdw, max_pitch_all, min_z_all = 0, 0.0, 0.0, 9.9
    fell = False
    for tick, (cvx, cwz) in enumerate(seq):
        r = d.xmat[1].reshape(3, 3)
        g_obs = r.T @ np.array([0.0, 0.0, -1.0]) + np.array([imu_p_rad, imu_r_rad, 0.0])
        g_obs /= max(1e-6, float(np.linalg.norm(g_obs)))
        q_enc = np.array([((d.qpos[qadr[i]] + q_off[i] - Q_DEF[i] + math.pi) % (2.0 * math.pi) - math.pi) for i in range(4)])
        qd_enc = np.array([d.qvel[vadr[i]] * 0.1 for i in range(6)])
        obs = np.zeros(35, dtype=np.float32)
        obs[0] = cvx; obs[2] = cwz; obs[3] = 5.0 * 0.28
        obs[4:22] = np.concatenate([gyro_filt * 0.5, g_obs, q_enc, np.zeros(2), qd_enc]).astype(np.float32)
        obs[22:28] = prev_a; obs[28] = 1.0
        with torch.no_grad():
            new_a = policy(torch.from_numpy(obs)[None])[0].numpy().astype(np.float32)
        prev_a = new_a.copy()
        ad, cd = int(cfg["act_delay"]), int(cfg["can_delay"])
        for sub in range(8):
            raw_g = d.qvel[3:6].copy(); ga = cfg["gyro_lpf_alpha"]
            gyro_filt[:2] = (1.0 - ga) * gyro_filt[:2] + ga * raw_g[:2]; gyro_filt[2] = raw_g[2]
            act_fifo.append(new_a); act_fifo.pop(0)
            a_now = act_fifo[-1 - ad]
            ls = (tick * 8 + sub) % 4
            for fi, ri in [(0, 1), (2, 3)]:
                fg = Q_DEF[fi] + 0.5 * a_now[fi]; rg = Q_DEF[ri] + 0.5 * a_now[ri]
                dl = float(np.clip(fg - rg, 0.17265192458887935, 1.7508937980913823))
                if cfg["stagger_legs"]:
                    if ls == fi: p_des_hold[fi] = rg + dl
                    if ls == ri: p_des_hold[ri] = rg
                elif sub % 4 == 0:
                    p_des_hold[fi] = rg + dl; p_des_hold[ri] = rg
            tau_now = np.zeros(6)
            for i in range(4):
                qi = d.qpos[qadr[i]] + q_off[i]; qdi = d.qvel[vadr[i]]
                hi = min(max(53.333333 * (1.0 - qdi / 16.75516), 0.0), cfg["leg_plateau"]) * cfg["leg_gain"]
                lo = max(min(-53.333333 * (1.0 + qdi / 16.75516), 0.0), -cfg["leg_plateau"]) * cfg["leg_gain"]
                tau_now[i] = np.clip((cfg["leg_kp"] * (p_des_hold[i] - qi) - cfg["leg_kd"] * qdi) * cfg["leg_gain"], lo, hi)
            for wi, i in enumerate((4, 5)):
                qdi = d.qvel[vadr[i]]; v_t = float(np.clip(10.0 * a_now[i], -150.0, 150.0))
                wh_tau_filt[wi] = (1.0 - cfg["wh_lpf_alpha"]) * wh_tau_filt[wi] + cfg["wh_lpf_alpha"] * cfg["wh_kd"] * (v_t - qdi)
                eff = cfg["wh_gain"] * (cfg["wh_brk_gain"] if (wh_tau_filt[wi] * qdi < 0.0 and abs(qdi) > 2.0) else 1.0)
                hi = min(max(cfg["wh_stall"] * (1.0 - qdi / cfg["wh_noload"]), 0.0), cfg["wh_plateau"])
                lo = max(min(-cfg["wh_stall"] * (1.0 + qdi / cfg["wh_noload"]), 0.0), -cfg["wh_plateau"])
                tau_now[i] = np.clip(wh_tau_filt[wi] * eff, lo, hi)
            tau_fifo.append(tau_now); tau_fifo.pop(0)
            for i in range(6): d.ctrl[aids[i]] = tau_fifo[-1 - cd][i]
            d.xfrc_applied[1, 0] = slope_fx
            mj.mj_step(m, d)
            max_qdw = max(max_qdw, abs(float(d.qvel[vadr[4]])), abs(float(d.qvel[vadr[5]])))
            for ci in range(d.ncon):
                c = d.contact[ci]
                if (c.geom1 == gnd_gid and c.geom2 not in (lw_gid, rw_gid)) or (c.geom2 == gnd_gid and c.geom1 not in (lw_gid, rw_gid)):
                    non_tire_hits += 1
        if not np.isfinite(d.qpos).all():
            fell = True; break
        r = d.xmat[1].reshape(3, 3)
        p_deg = abs(math.degrees(math.asin(float(np.clip(-r[2, 0], -1.0, 1.0)))))
        z = float(d.qpos[2])
        max_pitch_all = max(max_pitch_all, p_deg)
        min_z_all = min(min_z_all, z)
        if p_deg > 45.0 or z < 0.14:
            fell = True
    ov = max_qdw > 38.0
    ok = (not fell) and (not ov) and (non_tire_hits == 0) and (min_z_all >= 0.245) and (max_pitch_all <= 16.0)
    return dict(passed=ok, fell=fell, ov38_trip=ov, non_tire_hits=non_tire_hits,
                min_z=round(min_z_all, 3), max_pitch=round(max_pitch_all, 1), max_qd_w=round(max_qdw, 1))


def main():
    torch.set_num_threads(4)
    e0_ck = torch.load(DONOR_WEIGHTS / "e0.pt", map_location="cpu", weights_only=False)
    e0b_ck = torch.load(DONOR_WEIGHTS / "e0_base.pt", map_location="cpu", weights_only=False)
    cal = json.loads((REAL_META / "E0_CALIBRATION.json").read_text(encoding="utf-8"))
    pol_orig = SymmetricE0().load_e0(e0_ck, e0b_ck).load_calibration(cal).eval()

    cand_dir = ROOT / "checkpoints"
    candidates = {"ORIG_SymmetricE0": (pol_orig, None)}
    for label, fn in [
        ("R2S_DRv2_prev", "drv2_ultra_final_e0_r2s.pt"),
        ("RESCUE_p3_bonk_prev", "rescue_p3_flat_focused_final_e0_rescue.pt"),
        ("RESCUE_p4_focused_u300", "rescue_p4_nobonk_focused_u300_e0_rescue.pt"),
        ("RESCUE_p4_focused_best", "rescue_p4_nobonk_focused_best_e0_rescue.pt"),
        ("RESCUE_p4_focused_final", "rescue_p4_nobonk_focused_final_e0_rescue.pt"),
        ("RESCUE_p4_wide_u300", "rescue_p4_nobonk_wide_u300_e0_rescue.pt"),
        ("RESCUE_p4_wide_best", "rescue_p4_nobonk_wide_best_e0_rescue.pt"),
        ("RESCUE_p4_wide_final", "rescue_p4_nobonk_wide_final_e0_rescue.pt"),
    ]:
        p = cand_dir / fn
        if p.exists():
            candidates[label] = (UnifiedSymmetricE0Export(p).eval(), p)

    models = {pn: build_plant_v2(cfg) for pn, cfg in PLANT_CONFIGS_V2.items()}
    # Pre-settle fallen start states once per real plant for exact fair A/B comparison!
    fallen_starts = {}
    for pn in ("REAL_NX_1204", "REAL_NX_ADVERSARIAL_V2"):
        fallen_starts[pn] = {}
        for name, ql, pd, rd, st in FALLEN_CASES:
            fallen_starts[pn][name] = init_fallen_data(models[pn], ql, pd, rd, st)

    all_results, scores = {}, {}
    for cname, (pol, cpath) in candidates.items():
        print(f"\n==================== EVALUATING {cname} (96 CASES) ====================", flush=True)
        res_drv, res_su, res_resc = {}, {}, {}

        # Part A: 64 Driving / Balance / Spin / Handoff cases
        drv_p, drv_real_p, drv_adv_p, drv_falls, drv_ov = 0, 0, 0, 0, 0
        vx_maes, q028_drifts = [], []
        for pname, cfg in PLANT_CONFIGS_V2.items():
            m = models[pname]
            res_drv[pname] = {}
            pp = 0
            for sc in SCENARIOS_V2:
                r = eval_scenario_v2(pol, m, cfg, sc)
                res_drv[pname][sc] = r
                if r["passed"]: drv_p += 1; pp += 1
                if r["fell"]: drv_falls += 1
                if r["ov38_trip"]: drv_ov += 1
                if pname != "NOMINAL_CAD":
                    if r["passed"]: drv_real_p += 1
                    if pname == "REAL_NX_ADVERSARIAL_V2" and r["passed"]: drv_adv_p += 1
                    if sc == "quiet_028": q028_drifts.append(abs(r["end_x"]))
                    if not r["fell"]: vx_maes.append(r["vx_mae"])
            print(f"  [DRIVE {pname:22s}] {pp:2d}/16 | q028(x={res_drv[pname]['quiet_028']['end_x']:+.2f}m,p={res_drv[pname]['quiet_028']['mean_pitch']:+.1f}) sp200(v={res_drv[pname]['sprint_200_brake']['max_fwd_v']:.2f},qdw={res_drv[pname]['sprint_200_brake']['max_qd_w']:.1f})", flush=True)

        # Part B: 16 Random Fallen Gentle Standup cases (7.5 s = 375 ticks each)
        su_p, su_up_cnt, su_ov = 0, 0, 0
        su_tls, su_qdws, su_times = [], [], []
        for pname in ("REAL_NX_1204", "REAL_NX_ADVERSARIAL_V2"):
            m = models[pname]; cfg = PLANT_CONFIGS_V2[pname]
            res_su[pname] = {}
            pp = 0; ups = 0
            for fname, *_ in FALLEN_CASES:
                r = run_unified_episode(pol, m, cfg, fallen_starts[pname][fname], 0.0, 0.0, 0.28, 375, is_standup=True)
                res_su[pname][fname] = r
                if r["passed"]: su_p += 1; pp += 1
                if r["end_upright"]: su_up_cnt += 1; ups += 1
                if r["ov38_trip"]: su_ov += 1
                su_tls.append(r["max_tau_leg"]); su_qdws.append(r["max_qd_w"])
                if r["standup_time_s"] is not None: su_times.append(r["standup_time_s"])
            det = " ".join(f"{k.replace('fall_','')[:6]}:{'OK' if v['passed'] else ('UP*' if v['end_upright'] else 'NO')}" for k, v in res_su[pname].items())
            print(f"  [STANDUP {pname:20s}] PASS={pp}/8 (upright={ups}/8) | {det}", flush=True)

        # Part C: 16 High-Impact Mid-Motion Self-Rescue cases (6.0 s = 300 ticks each)
        resc_p, resc_up_cnt, resc_ov = 0, 0, 0
        for pname in ("REAL_NX_1204", "REAL_NX_ADVERSARIAL_V2"):
            m = models[pname]; cfg = PLANT_CONFIGS_V2[pname]
            res_resc[pname] = {}
            pp = 0; ups = 0
            d0 = init_standing_v2(m, 0.28)
            for rname, cvx, cwz, shks in RESCUE_CASES:
                r = run_unified_episode(pol, m, cfg, d0, cvx, cwz, 0.28, 300, shocks=shks, is_standup=False)
                res_resc[pname][rname] = r
                if r["passed"]: resc_p += 1; pp += 1
                if r["end_upright"]: resc_up_cnt += 1; ups += 1
                if r["ov38_trip"]: resc_ov += 1
            print(f"  [RESCUE  {pname:20s}] PASS={pp}/8 (upright={ups}/8) | max_qdw={max(v['max_qd_w'] for v in res_resc[pname].values()):.1f} max_tl={max(v['max_tau_leg'] for v in res_resc[pname].values()):.1f}Nm", flush=True)

        # Part D: 8 SCUT/Fudan-Grade Flat-Chassis Stability Gates (ZERO non_tire_hits required!)
        res_flat = {}
        flat_p, flat_ov, flat_bonk_hits = 0, 0, 0
        flat_max_p = 0.0
        for pname in ("REAL_NX_1204", "REAL_NX_ADVERSARIAL_V2"):
            m = models[pname]; cfg = PLANT_CONFIGS_V2[pname]
            res_flat[pname] = {}
            pp = 0
            for fc in ("flat_cruise_150", "flat_turn_150_22", "flat_rev_120", "flat_brake_lurch"):
                r = run_flat_stability_case(pol, m, cfg, fc)
                res_flat[pname][fc] = r
                if r["passed"]: flat_p += 1; pp += 1
                if r["ov38_trip"]: flat_ov += 1
                flat_bonk_hits += r["non_tire_hits"]
                flat_max_p = max(flat_max_p, r["max_pitch"])
            fdet = " ".join(f"{k.replace('flat_','')[:6]}:{'OK' if v['passed'] else 'NO'}({v['mean_pitch']:+.1f}/{v['max_pitch']:.0f}°,h={v['non_tire_hits']})" for k, v in res_flat[pname].items())
            print(f"  [FLAT    {pname:20s}] PASS={pp}/4 | {fdet}", flush=True)

        # Part E: Exact Replay of User's Real Play Log (5x W 1.5 -> release 0.0 stops, ZERO floor hits!)
        user_rep = run_user_play_log_replay(pol, models["REAL_NX_1204"], PLANT_CONFIGS_V2["REAL_NX_1204"])
        user_p = 1 if user_rep["passed"] else 0
        total_bonk_hits = flat_bonk_hits + user_rep["non_tire_hits"]
        print(f"  [USERLOG REAL_NX_1204        ] PASS={user_p}/1 | hits={user_rep['non_tire_hits']} min_z={user_rep['min_z']:.3f}m maxP={user_rep['max_pitch']:.1f}° qdw={user_rep['max_qd_w']:.1f}", flush=True)

        tot_p = drv_p + su_p + resc_p + flat_p + user_p
        avg_vx = float(np.mean(vx_maes)) if vx_maes else 9.9
        avg_dr = float(np.mean(q028_drifts)) if q028_drifts else 9.9
        med_su_tl = float(np.median(su_tls)) if su_tls else 99.0
        max_su_qdw = float(np.max(su_qdws)) if su_qdws else 99.0
        med_su_t = float(np.median(su_times)) if su_times else 9.9
        sp200_real_min_v = min(
            res_drv[pn]["sprint_200_brake"]["max_fwd_v"]
            for pn in ("REAL_NX_1204", "REAL_NX_WORST_STRESS", "REAL_NX_ADVERSARIAL_V2")
        )
        foldback_pen = max(0.0, 1.75 - sp200_real_min_v) * 60.0
        bonk_pen = (80.0 if total_bonk_hits > 0 else 0.0) + min(200.0, total_bonk_hits * 4.0)
        comp = (
            drv_real_p * 3.5 + drv_p * 1.5
            + flat_p * 12.0 + user_p * 30.0 - max(0.0, flat_max_p - 15.0) * 2.5
            + su_p * 6.0 + su_up_cnt * 2.0
            + resc_p * 5.0 + resc_up_cnt * 2.0
            - drv_falls * 15.0 - (drv_ov + su_ov + resc_ov + flat_ov) * 4.5
            - avg_vx * 18.0 - avg_dr * 4.0 - foldback_pen - bonk_pen
        )
        scores[cname] = dict(
            total_105=f"{tot_p}/105",
            drive_64=f"{drv_p}/64",
            drive_real_48=f"{drv_real_p}/48",
            drive_adv_16=f"{drv_adv_p}/16",
            flat_8=f"{flat_p}/8",
            user_log_1=f"{user_p}/1",
            non_tire_hits=total_bonk_hits,
            flat_max_pitch=round(flat_max_p, 1),
            standup_16=f"{su_p}/16",
            standup_upright_16=f"{su_up_cnt}/16",
            rescue_16=f"{resc_p}/16",
            rescue_upright_16=f"{resc_up_cnt}/16",
            su_med_time_s=round(med_su_t, 2),
            su_med_peak_tl_nm=round(med_su_tl, 1),
            su_max_qdw=round(max_su_qdw, 1),
            real_avg_vx_mae=round(avg_vx, 3),
            real_q028_drift_m=round(avg_dr, 3),
            sp200_real_min_v=round(sp200_real_min_v, 2),
            total_ov38=drv_ov + su_ov + resc_ov + flat_ov,
            composite_score=round(comp, 2),
            ckpt_path=str(cpath) if cpath else None,
        )
        all_results[cname] = dict(drive=res_drv, flat=res_flat, user_log=user_rep, standup=res_su, rescue=res_resc)
        print(f"  >>> SUMMARY {cname}: TOTAL={tot_p}/105 (DRV={drv_p}/64 | FLAT={flat_p}/8 USER={user_p}/1 HITS={total_bonk_hits} maxP={flat_max_p:.1f}° | SU={su_p}/16 | RESC={resc_p}/16) vx={avg_vx:.3f} ov38={drv_ov+su_ov+resc_ov+flat_ov} score={comp:.2f}", flush=True)

    # Pick champion among Phase-4 RESCUE_p4_* (or any RESCUE_*) candidates!
    new_cands = {k: v for k, v in scores.items() if k.startswith("RESCUE_p4_")} or {k: v for k, v in scores.items() if k.startswith("RESCUE_")}
    champ_name = max(new_cands, key=lambda k: new_cands[k]["composite_score"])
    champ_pol, champ_path = candidates[champ_name]
    print(f"\n==================== UNIFIED RESCUE+STANDUP CHAMPION: {champ_name} ====================", flush=True)

    e0_out = DELIV_DIR / "e0.pt"
    e0b_out = DELIV_DIR / "e0_base.pt"
    shutil.copy2(champ_path, e0_out)
    shutil.copy2(champ_path, e0b_out)
    champ_sha = hashlib.sha256(e0_out.read_bytes()).hexdigest()

    onnx_out = DELIV_DIR / "e0_real2sim_symmetric.onnx"
    onnx_diff = export_onnx_and_verify(champ_pol, onnx_out)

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

    rep_path = REPORT_DIR / "REAL2SIM_RESCUE_STANDUP_96CASE_REPORT.json"
    rep_path.write_text(json.dumps(dict(
        champion=champ_name,
        champion_sha256=champ_sha,
        onnx_max_diff=onnx_diff,
        dropin_zero_cmd_diff=dropin_diff,
        scores=scores,
        detailed_results=all_results,
    ), indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\nSaved 96-case unified report to {rep_path}", flush=True)


if __name__ == "__main__":
    main()
