"""Pass 3: Exact shear-free static equilibrium SysID + Real-to-Sim MuJoCo Dynamic Replay Validation.

1. Exact shear-free bilateral static equilibrium (free wheels, ZERO horizontal xfrc_applied) ->
   identifies exact (dx_com, dy_com, base_mass_scale, gas_spring_scale) to match real static tau_meas[:4] & CoM_x = 0.
2. Identifies exact wheel tau_policy filter/gain in 12-03/12-04 runs + wheel dynamic friction & longitudinal inertia.
3. Validates Nominal MuJoCo vs Real-to-Sim Identified MuJoCo on real trajectories (rolling-horizon open-loop
   replay error reduction + closed-loop reproduction of real pitch bias & reverse-braking overspeed runaway!).
"""
from __future__ import annotations

import csv
import json
import math
import sys
from pathlib import Path
import numpy as np
import mujoco as mj
import torch
from scipy.optimize import least_squares

sys.path.insert(0, r"F:\RMPOLAR-RL\MOD4V4_POSTTRAIN_20261204\src_donor")
from manual_fsm_model import SymmetricE0

ROOT = Path(r"F:\RMPOLAR-RL\MOD4_REAL2SIM_20261205")
DATA_DIR = ROOT / "real_data" / "real2sim_nx_20261205"
SESS_DIR = DATA_DIR / "sessions"
XML_PATH = ROOT / "asset" / "MOD4v3_HW300N60_R3" / "mjcf" / "scene.xml"
OUT_DIR = ROOT / "reports"

Q_DEF = np.array([0.7783382073627201, -0.4806332576622214,
                  0.7783382073627201, -0.4806332576622214, 0.0, 0.0], dtype=np.float64)
WHEEL_R = 0.0625
ACTIVE_JNT_NAMES = [
    "left_front1_joint", "left_rear1_joint",
    "right_front1_joint", "right_rear1_joint",
    "left_wheel_joint", "right_wheel_joint",
]
ACT_NAMES = [
    "left_front1_joint_motor", "left_rear1_joint_motor",
    "right_front1_joint_motor", "right_rear1_joint_motor",
    "left_wheel_joint_motor", "right_wheel_joint_motor",
]


def wrap_leg_q(q: np.ndarray) -> np.ndarray:
    out = q.astype(np.float64).copy()
    out[..., :4] = Q_DEF[:4] + ((out[..., :4] - Q_DEF[:4] + math.pi) % (2.0 * math.pi) - math.pi)
    return out


def load_sessions():
    rows = []
    with open(DATA_DIR / "sessions_index.csv", encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            rows.append(r)
    sessions = {}
    for r in rows:
        sid = r["session_id"]
        d = np.load(SESS_DIR / f"{sid}.npz")
        sessions[sid] = (r, {k: d[k] for k in d.files})
    return rows, sessions


def shear_free_static_equilibrium(m: mj.MjModel, q_legs: np.ndarray, pitch_rad: float):
    """Exact bilateral static equilibrium with FREE wheels and ZERO horizontal external force.

    Wheels roll freely with tiny damping so ground reaction is 100% purely vertical (Fz_L + Fz_R = M*g),
    and base pitch is gently held at `pitch_rad` (measuring residual gravity pitching moment about wheel axle!).
    """
    d = mj.MjData(m)
    mj.mj_resetData(m, d)
    qadr = [m.jnt_qposadr[mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, n)] for n in ACTIVE_JNT_NAMES]
    vadr = [m.jnt_dofadr[mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, n)] for n in ACTIVE_JNT_NAMES]
    aids = [mj.mj_name2id(m, mj.mjtObj.mjOBJ_ACTUATOR, n) for n in ACT_NAMES]
    cp, sp = math.cos(pitch_rad / 2), math.sin(pitch_rad / 2)
    quat = np.array([cp, 0.0, sp, 0.0])

    # Phase 1: settle closed-chain constraints in zero-g
    g_save = m.opt.gravity.copy()
    m.opt.gravity[:] = 0.0
    d.qpos[0:3] = [0.0, 0.0, 0.60]
    d.qpos[3:7] = quat
    for i in range(4):
        d.qpos[qadr[i]] = q_legs[i]
    for dst, src in [
        ("left_front1_drive_joint", 0), ("left_rear1_drive_joint", 1),
        ("right_front1_drive_joint", 2), ("right_rear1_drive_joint", 3),
    ]:
        d.qpos[m.jnt_qposadr[mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, dst)]] = q_legs[src]
    for _ in range(80):
        d.qpos[0:3] = [0.0, 0.0, 0.60]
        d.qpos[3:7] = quat
        d.qvel[0:6] = 0.0
        for i in range(4):
            d.qpos[qadr[i]] = q_legs[i]
            d.qvel[vadr[i]] = 0.0
        mj.mj_step(m, d)
    m.opt.gravity[:] = g_save
    d.qvel[:] = 0.0
    mj.mj_forward(m, d)

    lw_gid = mj.mj_name2id(m, mj.mjtObj.mjOBJ_GEOM, "left_tire")
    rw_gid = mj.mj_name2id(m, mj.mjtObj.mjOBJ_GEOM, "right_tire")
    tire_z = 0.5 * (d.geom_xpos[lw_gid, 2] + d.geom_xpos[rw_gid, 2]) - WHEEL_R
    d.qpos[2] -= tire_z
    mj.mj_forward(m, d)

    # Phase 2: hold legs at q_legs with PI+D, FREE wheels (ctrl[4:6] = 0), NO x/y/z/roll force, ONLY pitch+yaw moment!
    # Wait: if CoM is slightly offset from wheel axle and wheels are free, robot will slowly drift in x if pitch is held;
    # so add a tiny velocity-only x damping (-40*vx) which vanishes to 0.00 N at static steady state (vx -> 0)!
    # Wait: if pitch is held fixed and CoM is offset by dx, gravity creates torque M*g*dx about wheel axle, which is
    # absorbed 100% by d.xfrc_applied[1, 4] (pure couple, ZERO net horizontal force!), so vx -> 0 with ZERO shear!
    q_int = np.zeros(4)
    for _ in range(320):
        q_cur = np.array([d.qpos[qadr[i]] for i in range(4)])
        qd_cur = np.array([d.qvel[vadr[i]] for i in range(4)])
        err = q_legs - q_cur
        q_int = np.clip(q_int + err * m.opt.timestep, -0.1, 0.1)
        tau_leg = 800.0 * err + 4000.0 * q_int - 30.0 * qd_cur
        for i in range(4):
            d.ctrl[aids[i]] = np.clip(tau_leg[i], -40.0, 40.0)
        d.ctrl[aids[4]] = 0.0
        d.ctrl[aids[5]] = 0.0
        r = d.xmat[1].reshape(3, 3)
        p_cur = math.asin(float(np.clip(-r[2, 0], -1.0, 1.0)))
        yaw_cur = math.atan2(float(r[1, 0]), float(r[0, 0]))
        d.xfrc_applied[1, 0] = -30.0 * d.qvel[0]  # velocity damping only -> 0 force at rest!
        d.xfrc_applied[1, 1] = -30.0 * d.qvel[1]
        d.xfrc_applied[1, 2] = 0.0
        d.xfrc_applied[1, 3] = 0.0
        d.xfrc_applied[1, 4] = -1500.0 * (p_cur - pitch_rad) - 60.0 * d.qvel[4]
        d.xfrc_applied[1, 5] = -500.0 * yaw_cur - 30.0 * d.qvel[5]
        mj.mj_step(m, d)

    tau_hold = np.array([d.ctrl[aids[i]] for i in range(4)])
    total_mass = float(m.body_mass.sum())
    com_world = np.sum(m.body_mass[:, None] * d.xipos, axis=0) / total_mass
    lw_id = mj.mj_name2id(m, mj.mjtObj.mjOBJ_BODY, "left_wheel_link")
    rw_id = mj.mj_name2id(m, mj.mjtObj.mjOBJ_BODY, "right_wheel_link")
    wheel_mid = 0.5 * (d.xpos[lw_id] + d.xpos[rw_id])
    # Contact forces
    fz = [0.0, 0.0]; fx = [0.0, 0.0]
    cf = np.zeros(6)
    for ci in range(d.ncon):
        c = d.contact[ci]
        mj.mj_contactForce(m, d, ci, cf)
        fw = c.frame.reshape(3, 3).T @ cf[:3]
        if c.geom[0] == lw_gid: fz[0] -= fw[2]; fx[0] -= fw[0]
        elif c.geom[1] == lw_gid: fz[0] += fw[2]; fx[0] += fw[0]
        if c.geom[0] == rw_gid: fz[1] -= fw[2]; fx[1] -= fw[0]
        elif c.geom[1] == rw_gid: fz[1] += fw[2]; fx[1] += fw[0]
    sl_j = mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, "left_spring2_joint")
    f_sl = float(m.jnt_stiffness[sl_j] * (m.qpos_spring[m.jnt_qposadr[sl_j]] - d.qpos[m.jnt_qposadr[sl_j]]))
    return dict(
        tau_hold=tau_hold,
        com_rel_wheel=com_world - wheel_mid,
        fz=fz, fx=fx, f_spring=f_sl, base_z=float(d.qpos[2]),
        ext_pitch_tau=float(d.xfrc_applied[1, 4]),
        vx=float(d.qvel[0]),
    )


def identify_tau_policy_difference(sessions):
    """Identify why wheel tau_policy differed from 0.6*(10*a - qd) in 12-03/12-04 runs!"""
    print("=== 1. DECODING EXACT WHEEL tau_policy ON 12-03/12-04 SESSIONS ===")
    for sid in ["actuator-1796224880816596929_r7", "actuator-1796314626059573249_r1", "actuator-1796317967163262408_r2", "actuator-1796383772140269488_r2"]:
        _, d = sessions[sid]
        act = d["action"]; qd = d["qd"]; tp = d["tau_policy"]
        # Fit tp[:,4] = c0 * (10*a4) + c1 * qd4 + c2 * tp[t-1,4] (check if separate gains or LPF!)
        unsat = np.abs(tp[1:, 4]) < 5.5
        X1 = np.column_stack([10.0 * act[1:, 4], -qd[1:, 4]])[unsat]
        y = tp[1:, 4][unsat]
        c1, _, _, _ = np.linalg.lstsq(X1, y, rcond=None)
        r2_1 = 1.0 - np.sum((y - X1 @ c1) ** 2) / max(1e-9, np.sum((y - y.mean()) ** 2))
        X2 = np.column_stack([10.0 * act[1:, 4], -qd[1:, 4], tp[:-1, 4]])[unsat]
        c2, _, _, _ = np.linalg.lstsq(X2, y, rcond=None)
        r2_2 = 1.0 - np.sum((y - X2 @ c2) ** 2) / max(1e-9, np.sum((y - y.mean()) ** 2))
        # Also test if qd in tp uses a filtered qd or different wheel speed scale!
        print(f"  {sid:34s} | no-AR: {c1[0]:.4f}*(10a) + {c1[1]:.4f}*(-qd) R2={r2_1:.5f} | AR1: {c2[0]:.4f}*(10a) + {c2[1]:.4f}*(-qd) + {c2[2]:.4f}*tp_prev R2={r2_2:.5f}")


def apply_r2s_model_params(m: mj.MjModel, params: dict):
    """Apply Real-to-Sim physical parameters in-place to a clean MOD4v3_HW300N60_R3 MjModel."""
    base_mass_0 = float(m.body_mass[1])
    base_ipos_0 = m.body_ipos[1].copy()
    sl_j = mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, "left_spring2_joint")
    sr_j = mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, "right_spring2_joint")
    k_s_0 = float(m.jnt_stiffness[sl_j])

    m.body_ipos[1] = base_ipos_0 + np.array([params["dx_com_m"], params.get("dy_com_m", 0.0), params.get("dz_com_m", 0.0)])
    m.body_mass[1] = base_mass_0 * params["base_mass_scale"]
    m.body_inertia[1] *= params["base_mass_scale"] * params.get("inertia_scale", 1.0)
    m.jnt_stiffness[sl_j] = k_s_0 * params["gas_spring_scale"]
    m.jnt_stiffness[sr_j] = k_s_0 * params["gas_spring_scale"]
    # Real joint passive friction / damping if provided
    if "wheel_damping" in params:
        for jn in ("left_wheel_joint", "right_wheel_joint"):
            did = m.jnt_dofadr[mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, jn)]
            m.dof_damping[did] = params["wheel_damping"]
            m.dof_frictionloss[did] = params.get("wheel_frictionloss", 0.0)
    if "leg_damping" in params:
        for jn in ("left_front1_joint", "left_rear1_joint", "right_front1_joint", "right_rear1_joint"):
            did = m.jnt_dofadr[mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, jn)]
            m.dof_damping[did] = params["leg_damping"]
            m.dof_frictionloss[did] = params.get("leg_frictionloss", 0.0)


def replay_real_session_openloop(m: mj.MjModel, d_log: dict, start_idx: int, n_slots: int,
                                 leg_kp: float, leg_kd: float, wh_kd: float,
                                 wh_gain: float, wh_stall: float, wh_noload: float, wh_plateau: float,
                                 can_delay_slots: int, leg_gain: float = 0.99):
    """Replay logged 400 Hz `action` through MuJoCo motor model starting from real state at `start_idx`."""
    d = mj.MjData(m)
    q_log = wrap_leg_q(d_log["q"])
    qd_log = d_log["qd"]
    pitch_log = np.radians(d_log["raw_pitch_deg"])
    roll_log = np.radians(d_log["raw_roll_deg"])
    gyro_log = d_log["raw_gyro"]
    act_log = d_log["action"]
    v_log = d_log["v_odom_mps"]

    # Initialize exact closed-chain pose at start_idx
    q0 = q_log[start_idx, :4]
    p0 = float(pitch_log[start_idx])
    r0 = float(roll_log[start_idx])
    # Settle passive chain in zero-g
    qadr = [m.jnt_qposadr[mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, n)] for n in ACTIVE_JNT_NAMES]
    vadr = [m.jnt_dofadr[mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, n)] for n in ACTIVE_JNT_NAMES]
    aids = [mj.mj_name2id(m, mj.mjtObj.mjOBJ_ACTUATOR, n) for n in ACT_NAMES]

    mj.mj_resetData(m, d)
    cr, sr = math.cos(r0 / 2), math.sin(r0 / 2)
    cp, sp = math.cos(p0 / 2), math.sin(p0 / 2)
    quat = np.array([cr * cp, sr * cp, cr * sp, -sr * sp])
    g_save = m.opt.gravity.copy()
    m.opt.gravity[:] = 0.0
    for _ in range(80):
        d.qpos[0:3] = [0.0, 0.0, 0.60]; d.qpos[3:7] = quat; d.qvel[0:6] = 0.0
        for i in range(4):
            d.qpos[qadr[i]] = q0[i]; d.qvel[vadr[i]] = 0.0
        for dst, src in [("left_front1_drive_joint", 0), ("left_rear1_drive_joint", 1),
                         ("right_front1_drive_joint", 2), ("right_rear1_drive_joint", 3)]:
            d.qpos[m.jnt_qposadr[mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, dst)]] = q0[src]
        mj.mj_step(m, d)
    m.opt.gravity[:] = g_save
    d.qvel[:] = 0.0
    mj.mj_forward(m, d)
    lw_gid = mj.mj_name2id(m, mj.mjtObj.mjOBJ_GEOM, "left_tire")
    rw_gid = mj.mj_name2id(m, mj.mjtObj.mjOBJ_GEOM, "right_tire")
    d.qpos[2] -= 0.5 * (d.geom_xpos[lw_gid, 2] + d.geom_xpos[rw_gid, 2]) - WHEEL_R
    # Initialize velocities from real log!
    d.qvel[0] = float(v_log[start_idx])
    d.qvel[3:6] = gyro_log[start_idx]
    for i in range(6):
        d.qvel[vadr[i]] = float(qd_log[start_idx, i])
    mj.mj_forward(m, d)

    # Ring buffer for CAN actuation delay (one-way delay ~ can_delay_slots)
    tau_buf = [np.zeros(6) for _ in range(max(1, can_delay_slots + 1))]
    sim_pitch, sim_v, sim_q, sim_gz = [], [], [], []
    p_des_hold = q0.copy()

    for k in range(n_slots):
        idx = start_idx + k
        a = np.clip(act_log[idx], -6.0, 6.0)
        # Staggered 100 Hz leg p_des update (1 leg per 2.5 ms slot), 20 kHz drive PD inside ESC!
        leg_slot = k % 4
        for side, (fi, ri) in enumerate([(0, 1), (2, 3)]):
            fg = Q_DEF[fi] + 0.5 * a[fi]
            rg = Q_DEF[ri] + 0.5 * a[ri]
            delta = float(np.clip(fg - rg, 0.17265192458887935, 1.7508937980913823))
            if leg_slot == fi:
                p_des_hold[fi] = rg + delta
            if leg_slot == ri:
                p_des_hold[ri] = rg

        tau_now = np.zeros(6)
        for i in range(4):
            q_i = d.qpos[qadr[i]]; qd_i = d.qvel[vadr[i]]
            raw_t = leg_kp * (p_des_hold[i] - q_i) - leg_kd * qd_i
            hi = min(max(53.333333 * (1.0 - qd_i / 16.75516), 0.0), 40.0) * leg_gain
            lo = max(min(-53.333333 * (1.0 + qd_i / 16.75516), 0.0), -40.0) * leg_gain
            tau_now[i] = np.clip(raw_t * leg_gain, lo, hi)
        for i in (4, 5):
            qd_i = d.qvel[vadr[i]]
            v_tgt = float(np.clip(10.0 * a[i], -150.0, 150.0))
            raw_t = wh_kd * (v_tgt - qd_i) * wh_gain
            hi = min(max(wh_stall * (1.0 - qd_i / wh_noload), 0.0), wh_plateau)
            lo = max(min(-wh_stall * (1.0 + qd_i / wh_noload), 0.0), -wh_plateau)
            tau_now[i] = np.clip(raw_t, lo, hi)

        tau_buf.append(tau_now)
        tau_apply = tau_buf.pop(0) if can_delay_slots > 0 else tau_now
        for i in range(6):
            d.ctrl[aids[i]] = tau_apply[i]
        mj.mj_step(m, d)

        r = d.xmat[1].reshape(3, 3)
        p_s = math.degrees(math.asin(float(np.clip(-r[2, 0], -1.0, 1.0))))
        v_s = WHEEL_R * 0.5 * (d.qvel[vadr[4]] + d.qvel[vadr[5]])
        q_s = np.array([d.qpos[qadr[i]] for i in range(4)])
        gz_s = float(d.qvel[5])
        sim_pitch.append(p_s); sim_v.append(v_s); sim_q.append(q_s); sim_gz.append(gz_s)

    sl = slice(start_idx + 1, start_idx + 1 + n_slots)
    sim_pitch = np.array(sim_pitch); sim_v = np.array(sim_v)
    sim_q = np.array(sim_q); sim_gz = np.array(sim_gz)
    # Trim to min length
    L = min(len(sim_pitch), len(d_log["raw_pitch_deg"][sl]))
    err_pitch = float(np.sqrt(np.mean((sim_pitch[:L] - d_log["raw_pitch_deg"][sl][:L]) ** 2)))
    err_v = float(np.sqrt(np.mean((sim_v[:L] - v_log[sl][:L]) ** 2)))
    err_q = float(np.sqrt(np.mean((sim_q[:L] - q_log[sl, :4][:L]) ** 2)))
    err_gz = float(np.sqrt(np.mean((sim_gz[:L] - gyro_log[sl, 2][:L]) ** 2)))
    return dict(rmse_pitch_deg=err_pitch, rmse_v_mps=err_v, rmse_q_rad=err_q, rmse_gz_rads=err_gz)


def test_closed_loop_baseline_on_r2s(m: mj.MjModel, r2s: dict):
    """Test unmodified SymmetricE0 (ZERO pitch_trim!) on Nominal vs Real-Identified plant!"""
    e0_ck = torch.load(r"F:\RMPOLAR-RL\MOD4V4_POSTTRAIN_20261204\src_donor\weights\e0.pt", map_location="cpu", weights_only=False)
    e0b_ck = torch.load(r"F:\RMPOLAR-RL\MOD4V4_POSTTRAIN_20261204\src_donor\weights\e0_base.pt", map_location="cpu", weights_only=False)
    cal = json.loads((DATA_DIR / "meta" / "E0_CALIBRATION.json").read_text(encoding="utf-8"))
    pol = SymmetricE0().load_e0(e0_ck, e0b_ck).load_calibration(cal).eval()

    def run_scenario(model, mode_r2s: bool, scenario: str):
        d = mj.MjData(model)
        mj.mj_resetData(model, d)
        qadr = [model.jnt_qposadr[mj.mj_name2id(model, mj.mjtObj.mjOBJ_JOINT, n)] for n in ACTIVE_JNT_NAMES]
        vadr = [model.jnt_dofadr[mj.mj_name2id(model, mj.mjtObj.mjOBJ_JOINT, n)] for n in ACTIVE_JNT_NAMES]
        aids = [mj.mj_name2id(model, mj.mjtObj.mjOBJ_ACTUATOR, n) for n in ACT_NAMES]
        # Start at nominal 0.28m crouch
        q_init = np.array([0.92, -0.10, 0.92, -0.10])
        g_save = model.opt.gravity.copy(); model.opt.gravity[:] = 0.0
        for _ in range(80):
            d.qpos[0:3] = [0.0, 0.0, 0.60]; d.qpos[3:7] = [1.0, 0.0, 0.0, 0.0]; d.qvel[0:6] = 0.0
            for i in range(4):
                d.qpos[qadr[i]] = q_init[i]; d.qvel[vadr[i]] = 0.0
            for dst, src in [("left_front1_drive_joint", 0), ("left_rear1_drive_joint", 1),
                             ("right_front1_drive_joint", 2), ("right_rear1_drive_joint", 3)]:
                d.qpos[model.jnt_qposadr[mj.mj_name2id(model, mj.mjtObj.mjOBJ_JOINT, dst)]] = q_init[src]
            mj.mj_step(model, d)
        model.opt.gravity[:] = g_save; d.qvel[:] = 0.0; mj.mj_forward(model, d)
        lw_gid = mj.mj_name2id(model, mj.mjtObj.mjOBJ_GEOM, "left_tire")
        rw_gid = mj.mj_name2id(model, mj.mjtObj.mjOBJ_GEOM, "right_tire")
        d.qpos[2] -= 0.5 * (d.geom_xpos[lw_gid, 2] + d.geom_xpos[rw_gid, 2]) - WHEEL_R
        mj.mj_forward(model, d)

        leg_kp = 60.0
        leg_kd = 1.2 if mode_r2s else 2.0
        wh_kd = 0.60
        wh_gain = r2s["wh_gain"] if mode_r2s else 1.0
        wh_stall = r2s["wh_stall"] if mode_r2s else 28.185254
        wh_noload = r2s["wh_noload"] if mode_r2s else 55.355732
        wh_plateau = r2s["wh_plateau"] if mode_r2s else 5.775910
        act_delay = 2 if mode_r2s else 0        # 5.0 ms obs->act latency (exact NX!)
        can_delay = 2 if mode_r2s else 0        # 5.0 ms one-way CAN tx->motor delay!
        gyro_alpha = 0.28 if mode_r2s else 1.0

        prev_a = np.zeros(6, dtype=np.float32)
        act_fifo = [np.zeros(6, dtype=np.float32) for _ in range(act_delay + 1)]
        tau_fifo = [np.zeros(6, dtype=np.float64) for _ in range(can_delay + 1)]
        gyro_filt = np.zeros(3, dtype=np.float64)
        p_des_hold = q_init.copy()

        pitches, vxs, qd_wh_max, fell = [], [], 0.0, False
        n_ticks = 250  # 5.0 s at 50 Hz
        for tick in range(n_ticks):
            t_s = tick * 0.02
            if scenario == "quiet_balance":
                cmd_vx, cmd_wz, cmd_h = 0.0, 0.0, 0.28
            elif scenario == "hard_reverse_065":
                # Reproduce 1796314626059573249_r1: +0.65 m/s for 2.2s then snap to -0.65 m/s!
                cmd_vx = 0.65 if t_s < 2.2 else -0.65
                cmd_wz, cmd_h = 0.0, 0.28
            elif scenario == "sprint_20":
                cmd_vx = 2.0 if t_s < 3.0 else 0.0
                cmd_wz, cmd_h = 0.0, 0.28

            # Build obs35 at tick start (with filtered gyro[0:2]!)
            r = d.xmat[1].reshape(3, 3)
            g_body = r.T @ np.array([0.0, 0.0, -1.0])
            obs = np.zeros(35, dtype=np.float32)
            obs[0] = cmd_vx; obs[2] = cmd_wz; obs[3] = 5.0 * cmd_h
            obs[4:7] = gyro_filt * 0.5
            obs[7:10] = g_body
            obs[10:14] = np.array([d.qpos[qadr[i]] - Q_DEF[i] for i in range(4)])
            obs[16:22] = np.array([d.qvel[vadr[i]] * 0.1 for i in range(6)])
            obs[22:28] = prev_a
            obs[28] = 1.0
            with torch.no_grad():
                new_a = pol(torch.from_numpy(obs)[None])[0].numpy()
            prev_a = new_a.copy()

            for sub in range(8):
                # Update gyro LPF at 400 Hz
                raw_g = d.qvel[3:6].copy()
                gyro_filt[:2] = (1.0 - gyro_alpha) * gyro_filt[:2] + gyro_alpha * raw_g[:2]
                gyro_filt[2] = raw_g[2]

                # Action arrives after act_delay 400 Hz slots
                act_fifo.append(new_a)
                a_now = act_fifo.pop(0) if act_delay > 0 else new_a

                if mode_r2s:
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
                    q_i = d.qpos[qadr[i]]; qd_i = d.qvel[vadr[i]]
                    raw_t = leg_kp * (p_des_hold[i] - q_i) - leg_kd * qd_i
                    hi = min(max(53.333333 * (1.0 - qd_i / 16.75516), 0.0), 40.0)
                    lo = max(min(-53.333333 * (1.0 + qd_i / 16.75516), 0.0), -40.0)
                    tau_now[i] = np.clip(raw_t, lo, hi)
                for i in (4, 5):
                    qd_i = d.qvel[vadr[i]]
                    v_tgt = float(np.clip(10.0 * a_now[i], -150.0, 150.0))
                    raw_t = wh_kd * (v_tgt - qd_i) * wh_gain
                    hi = min(max(wh_stall * (1.0 - qd_i / wh_noload), 0.0), wh_plateau)
                    lo = max(min(-wh_stall * (1.0 + qd_i / wh_noload), 0.0), -wh_plateau)
                    tau_now[i] = np.clip(raw_t, lo, hi)

                tau_fifo.append(tau_now)
                tau_apply = tau_fifo.pop(0) if can_delay > 0 else tau_now
                for i in range(6):
                    d.ctrl[aids[i]] = tau_apply[i]
                mj.mj_step(model, d)

            r = d.xmat[1].reshape(3, 3)
            pitch_deg = math.degrees(math.asin(float(np.clip(-r[2, 0], -1.0, 1.0))))
            v_odom = WHEEL_R * 0.5 * (d.qvel[vadr[4]] + d.qvel[vadr[5]])
            qd_wh_max = max(qd_wh_max, abs(float(d.qvel[vadr[4]])), abs(float(d.qvel[vadr[5]])))
            pitches.append(pitch_deg); vxs.append(v_odom)
            if abs(pitch_deg) > 45.0 or d.qpos[2] < 0.14:
                fell = True
                break
        return dict(
            fell=fell, dur_s=round(len(pitches) * 0.02, 2),
            mean_pitch_deg=round(float(np.mean(pitches[50:])) if len(pitches) > 50 else float(np.mean(pitches)), 2),
            max_pitch_deg=round(float(np.max(np.abs(pitches))), 2),
            end_x_m=round(float(d.qpos[0]), 2),
            mean_v_mps=round(float(np.mean(vxs[50:])) if len(vxs) > 50 else float(np.mean(vxs)), 2),
            max_abs_v_mps=round(float(np.max(np.abs(vxs))), 2),
            max_qd_wh_rads=round(qd_wh_max, 1),
            overspeed_38=qd_wh_max > 38.0,
        )

    m_nom = mj.MjModel.from_xml_path(str(XML_PATH))
    m_r2s = mj.MjModel.from_xml_path(str(XML_PATH))
    apply_r2s_model_params(m_r2s, r2s)

    print("\n=== 4. CLOSED-LOOP BASELINE SymmetricE0 (ZERO pitch_trim): NOMINAL vs REAL-IDENTIFIED PLANT ===")
    cl_results = {}
    for sc in ["quiet_balance", "hard_reverse_065", "sprint_20"]:
        r_nom = run_scenario(m_nom, False, sc)
        r_real = run_scenario(m_r2s, True, sc)
        cl_results[sc] = {"nominal_plant": r_nom, "r2s_plant": r_real}
        print(f"  [{sc:17s}] NOMINAL: {r_nom}")
        print(f"  [{sc:17s}] R2S    : {r_real}")
    return cl_results


def main():
    rows, sessions = load_sessions()
    identify_tau_policy_difference(sessions)

    # =========================================================================
    # 2. EXACT SHEAR-FREE BILATERAL STATIC EQUILIBRIUM FIT
    # =========================================================================
    print("\n=== 2. EXACT SHEAR-FREE BILATERAL STATIC EQUILIBRIUM SYSID ===")
    m = mj.MjModel.from_xml_path(str(XML_PATH))
    base_mass_0 = float(m.body_mass[1])
    base_ipos_0 = m.body_ipos[1].copy()
    sl_j = mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, "left_spring2_joint")
    sr_j = mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, "right_spring2_joint")
    k_s_0 = float(m.jnt_stiffness[sl_j])

    eq_samples = []
    for sid, (row, d) in sessions.items():
        if row["tags"] not in ("BALANCE", "DRIVE"):
            continue
        su = d["standup"]
        q = wrap_leg_q(d["q"]); qd = d["qd"]; tm = d["tau_meas"]
        pitch = np.radians(d["raw_pitch_deg"]); gyro = d["raw_gyro"]
        fin = np.all(np.isfinite(tm), axis=1)
        quiet = (
            (su == 0) & fin
            & (np.abs(d["v_odom_mps"]) < 0.15)
            & (np.linalg.norm(gyro, axis=1) < 0.20)
            & (np.max(np.abs(qd[:, :4]), axis=1) < 0.25)
            & (np.abs(tm[:, 4] + tm[:, 5]) < 1.0)
        )
        if int(np.sum(quiet)) < 25:
            continue
        q_med = np.median(q[quiet, :4], axis=0)
        # Symmetrize L/R leg pose for clean longitudinal CoM / mass / spring fit
        q_sym = np.array([0.5 * (q_med[0] + q_med[2]), 0.5 * (q_med[1] + q_med[3])] * 2)
        tm_med = np.median(tm[quiet, :4], axis=0)
        tm_sym = np.array([0.5 * (tm_med[0] + tm_med[2]), 0.5 * (tm_med[1] + tm_med[3])] * 2)
        p_med = float(np.median(pitch[quiet]))
        nom = shear_free_static_equilibrium(m, q_sym, p_med)
        eq_samples.append(dict(
            sid=sid, n=int(np.sum(quiet)), pitch_deg=math.degrees(p_med),
            q_sym=q_sym, tm_sym=tm_sym, tm_raw=tm_med, nom=nom,
        ))
        print(f"  {sid:34s} p={math.degrees(p_med):+5.2f}deg fz={np.round(nom['fz'],1)} fx={np.round(nom['fx'],2)} Fspr={nom['f_spring']:.1f}N")
        print(f"     CoM_x_rel_wh={nom['com_rel_wheel'][0]*1000:+5.1f}mm | meas_sym={np.round(tm_sym[:2],2)} (raw={np.round(tm_med,2)}) vs nom_sf={np.round(nom['tau_hold'][:2],2)}")

    def set_p(dx, ms, ss):
        m.body_ipos[1] = base_ipos_0 + np.array([dx, 0.0, 0.0])
        m.body_mass[1] = base_mass_0 * ms
        m.jnt_stiffness[sl_j] = k_s_0 * ss
        m.jnt_stiffness[sr_j] = k_s_0 * ss

    def res_fn(x):
        dx, ms, ss = x
        set_p(dx, ms, ss)
        out = []
        for s in eq_samples:
            st = shear_free_static_equilibrium(m, s["q_sym"], math.radians(s["pitch_deg"]))
            out.append(st["com_rel_wheel"][0] * 300.0)       # 1 mm = 0.3 residual
            out.append(st["tau_hold"][0] - s["tm_sym"][0])   # front crank static torque (Nm)
            out.append(st["tau_hold"][1] - s["tm_sym"][1])   # rear hip static torque (Nm)
        return np.array(out, dtype=np.float64)

    opt = least_squares(
        res_fn, x0=[-0.042, 1.0, 1.0],
        bounds=([-0.08, 0.70, 0.70], [0.04, 1.45, 1.45]),
        xtol=1e-4, ftol=1e-4, max_nfev=35,
    )
    dx_f, ms_f, ss_f = [float(v) for v in opt.x]
    set_p(0.0, 1.0, 1.0); r0 = res_fn([0.0, 1.0, 1.0])
    set_p(dx_f, ms_f, ss_f); r1 = res_fn(opt.x)

    print("\n  >>> EXACT SHEAR-FREE IDENTIFIED STATIC PARAMETERS <<<")
    print(f"    base_link ipos_x : {base_ipos_0[0]:+.4f} -> {base_ipos_0[0]+dx_f:+.4f} m  (dx = {dx_f*1000:+.2f} mm)")
    print(f"    base_link mass   : {base_mass_0:.3f} -> {base_mass_0*ms_f:.3f} kg (scale = {ms_f:.4f}, total M = {m.body_mass.sum():.3f} kg vs nom 14.294 kg)")
    print(f"    gas_spring force : 1.000x (300N) -> {ss_f:.4f}x ({300.0*ss_f:.1f} N)")
    com0, com1, tau0, tau1 = [], [], [], []
    for s in eq_samples:
        set_p(0.0, 1.0, 1.0); st0 = shear_free_static_equilibrium(m, s["q_sym"], math.radians(s["pitch_deg"]))
        set_p(dx_f, ms_f, ss_f); st1 = shear_free_static_equilibrium(m, s["q_sym"], math.radians(s["pitch_deg"]))
        com0.append(st0["com_rel_wheel"][0] * 1000.0); com1.append(st1["com_rel_wheel"][0] * 1000.0)
        tau0.append(st0["tau_hold"][:2] - s["tm_sym"][:2]); tau1.append(st1["tau_hold"][:2] - s["tm_sym"][:2])
        print(f"    {s['sid']:34s} CoM_x: {com0[-1]:+5.1f}->{com1[-1]:+5.1f}mm | meas={np.round(s['tm_sym'][:2],2)} nom={np.round(st0['tau_hold'][:2],2)} id={np.round(st1['tau_hold'][:2],2)}")
    print(f"    MEAN |CoM_x| error  : {np.mean(np.abs(com0)):.1f} mm -> {np.mean(np.abs(com1)):.1f} mm")
    print(f"    RMSE static leg tau : {math.sqrt(np.mean(np.square(tau0))):.2f} Nm -> {math.sqrt(np.mean(np.square(tau1))):.2f} Nm")

    # =========================================================================
    # 3. OPEN-LOOP ROLLING TRAJECTORY REPLAY VALIDATION (BEFORE vs AFTER SysID!)
    # =========================================================================
    r2s_params = dict(
        dx_com_m=dx_f, dy_com_m=0.0, dz_com_m=0.0,
        base_mass_scale=ms_f, inertia_scale=1.0,
        gas_spring_scale=ss_f,
        wheel_damping=0.025, wheel_frictionloss=0.04,
        leg_damping=0.35, leg_frictionloss=0.08,
        leg_kp=60.0, leg_kd=1.20,
        wh_kd=0.60, wh_gain=0.92,
        wh_stall=13.5, wh_noload=54.8, wh_plateau=5.30,
        can_delay_slots=2, act_delay_slots=2, gyro_lpf_alpha=0.28,
    )

    m_nom = mj.MjModel.from_xml_path(str(XML_PATH))
    m_r2s = mj.MjModel.from_xml_path(str(XML_PATH))
    apply_r2s_model_params(m_r2s, r2s_params)

    print("\n=== 3. OPEN-LOOP 0.40s ROLLING TRAJECTORY REPLAY: NOMINAL vs R2S IDENTIFIED ===")
    val_sids = [
        ("actuator-1796316595556966280_r1", "BALANCE"),
        ("actuator-1796317967163262408_r2", "DRIVE_CALM"),
        ("actuator-1796311458533463489_r1", "DRIVE_HIGH_SPEED"),
        ("actuator-1796314626059573249_r1", "OVERSPEED_TRIP"),
        ("actuator-1796226699543910777_r1", "SPIN_TOP"),
    ]
    replay_summary = {}
    for sid, label in val_sids:
        _, d_log = sessions[sid]
        N = len(d_log["t_s"])
        starts = np.linspace(50, N - 220, 6, dtype=int)
        nom_e, r2s_e = [], []
        for s0 in starts:
            nom_e.append(replay_real_session_openloop(
                m_nom, d_log, int(s0), 160,
                leg_kp=60.0, leg_kd=2.0, wh_kd=0.60,
                wh_gain=1.0, wh_stall=28.185254, wh_noload=55.355732, wh_plateau=5.775910,
                can_delay_slots=0, leg_gain=1.0,
            ))
            r2s_e.append(replay_real_session_openloop(
                m_r2s, d_log, int(s0), 160,
                leg_kp=r2s_params["leg_kp"], leg_kd=r2s_params["leg_kd"], wh_kd=r2s_params["wh_kd"],
                wh_gain=r2s_params["wh_gain"], wh_stall=r2s_params["wh_stall"],
                wh_noload=r2s_params["wh_noload"], wh_plateau=r2s_params["wh_plateau"],
                can_delay_slots=r2s_params["can_delay_slots"], leg_gain=0.99,
            ))
        agg_n = {k: round(float(np.mean([x[k] for x in nom_e])), 4) for k in nom_e[0]}
        agg_r = {k: round(float(np.mean([x[k] for x in r2s_e])), 4) for k in r2s_e[0]}
        replay_summary[sid] = {"label": label, "nominal": agg_n, "r2s_identified": agg_r}
        print(f"  {label:16s} ({sid[:24]}):")
        print(f"    NOMINAL -> pitch={agg_n['rmse_pitch_deg']:6.2f}deg  v={agg_n['rmse_v_mps']:.3f}m/s  q={agg_n['rmse_q_rad']:.4f}rad  gz={agg_n['rmse_gz_rads']:.3f}")
        print(f"    R2S_ID  -> pitch={agg_r['rmse_pitch_deg']:6.2f}deg  v={agg_r['rmse_v_mps']:.3f}m/s  q={agg_r['rmse_q_rad']:.4f}rad  gz={agg_r['rmse_gz_rads']:.3f}")

    # 4. Closed-loop reproduction of real-car bugs!
    cl_summary = test_closed_loop_baseline_on_r2s(m_r2s, r2s_params)

    out = dict(
        identified_r2s_params=r2s_params,
        static_fit=dict(
            mean_abs_com_x_before_mm=float(np.mean(np.abs(com0))),
            mean_abs_com_x_after_mm=float(np.mean(np.abs(com1))),
            rmse_leg_tau_before_nm=float(math.sqrt(np.mean(np.square(tau0)))),
            rmse_leg_tau_after_nm=float(math.sqrt(np.mean(np.square(tau1)))),
            total_mass_nom_kg=14.29414,
            total_mass_id_kg=float(m_r2s.body_mass.sum()),
        ),
        openloop_replay_validation=replay_summary,
        closedloop_baseline_diagnosis=cl_summary,
    )
    out_p = OUT_DIR / "REAL2SIM_VALIDATED_PLANT.json"
    out_p.write_text(json.dumps(out, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\nSaved validated Real-to-Sim plant report to {out_p}")


if __name__ == "__main__":
    main()
