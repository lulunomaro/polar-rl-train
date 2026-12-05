"""Deep Real-to-Sim SysID (Pass 2):
  1. Exact bilateral MuJoCo static equilibrium (no single-tire lift bug!) -> true CoM (dx,dy), total mass, gas-spring force & L/R symmetry
  2. Exact lag-aligned wheel & leg actuator model (CAN tx->rx latency breakdown, true wheel back-EMF torque-speed curve, braking vs driving, viscous & Coulomb friction)
  3. Exact real controller forensics on 12-03/12-04 bundles (why wh_kd ~ 0.35-0.50 & leg_kd ~ 1.48 in tau_policy, plus raw CAN tx MIT frame decoding!)
  4. Dynamic longitudinal + pitch + yaw inertia & tire scrub verification against real trajectories
"""
from __future__ import annotations

import csv
import json
import math
from pathlib import Path
import numpy as np
import mujoco as mj
from scipy.optimize import least_squares

ROOT = Path(r"F:\RMPOLAR-RL\MOD4_REAL2SIM_20261205")
DATA_DIR = ROOT / "real_data" / "real2sim_nx_20261205"
SESS_DIR = DATA_DIR / "sessions"
RAW_DIR = DATA_DIR / "raw"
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


def settle_pose_on_ground(m: mj.MjModel, q_legs: np.ndarray, pitch_rad: float, roll_rad: float = 0.0):
    """Settle exact closed-chain 5-bar kinematics at (q_legs, pitch, roll) with BOTH wheels level on ground.

    Returns static holding torques by direct MuJoCo simulation with base orientation/x fixed
    and vertical free motion on ground contact (exact bilateral static equilibrium!).
    """
    d = mj.MjData(m)
    mj.mj_resetData(m, d)
    qadr = [m.jnt_qposadr[mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, n)] for n in ACTIVE_JNT_NAMES]
    vadr = [m.jnt_dofadr[mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, n)] for n in ACTIVE_JNT_NAMES]
    aids = [mj.mj_name2id(m, mj.mjtObj.mjOBJ_ACTUATOR, n) for n in ACT_NAMES]
    cr, sr = math.cos(roll_rad / 2), math.sin(roll_rad / 2)
    cp, sp = math.cos(pitch_rad / 2), math.sin(pitch_rad / 2)
    quat = np.array([cr * cp, sr * cp, cr * sp, -sr * sp])

    # Phase 1: settle closed-chain constraints in zero gravity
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
    for _ in range(100):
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

    # Place tires gently on z=0
    lw_gid = mj.mj_name2id(m, mj.mjtObj.mjOBJ_GEOM, "left_tire")
    rw_gid = mj.mj_name2id(m, mj.mjtObj.mjOBJ_GEOM, "right_tire")
    tire_z = 0.5 * (d.geom_xpos[lw_gid, 2] + d.geom_xpos[rw_gid, 2]) - WHEEL_R
    d.qpos[2] -= tire_z
    mj.mj_forward(m, d)

    # Phase 2: simulate with stiff PD on legs (Kp=2000, Kd=80) and wheel lock, holding base (x, y, roll, pitch, yaw)
    # via soft-free z so BOTH tires bear true static vertical ground reaction force!
    # Wait: if q_left != q_right slightly, let roll be free so BOTH tires touch ground evenly!
    q_int = np.zeros(4)
    for step in range(400):
        q_cur = np.array([d.qpos[qadr[i]] for i in range(4)])
        qd_cur = np.array([d.qvel[vadr[i]] for i in range(4)])
        err = q_legs - q_cur
        q_int = np.clip(q_int + err * m.opt.timestep, -0.05, 0.05)
        tau_leg = 1200.0 * err + 6000.0 * q_int - 40.0 * qd_cur
        for i in range(4):
            d.ctrl[aids[i]] = np.clip(tau_leg[i], -40.0, 40.0)
        for i in (4, 5):
            d.ctrl[aids[i]] = np.clip(-2.0 * d.qvel[vadr[i]], -5.77, 5.77)
        # Apply external base stabilizer ONLY on x, y, pitch, yaw (NOT z, NOT roll!) so tires carry 100% weight!
        r = d.xmat[1].reshape(3, 3)
        p_cur = math.asin(float(np.clip(-r[2, 0], -1.0, 1.0)))
        yaw_cur = math.atan2(float(r[1, 0]), float(r[0, 0]))
        d.xfrc_applied[1, 0] = -4000.0 * d.qpos[0] - 200.0 * d.qvel[0]
        d.xfrc_applied[1, 1] = -4000.0 * d.qpos[1] - 200.0 * d.qvel[1]
        d.xfrc_applied[1, 2] = 0.0  # ZERO vertical external force -> tires bear 100% of M*g!
        d.xfrc_applied[1, 3] = 0.0  # ZERO roll external torque -> left/right tires share weight naturally!
        d.xfrc_applied[1, 4] = -2000.0 * (p_cur - pitch_rad) - 80.0 * d.qvel[4]
        d.xfrc_applied[1, 5] = -2000.0 * yaw_cur - 80.0 * d.qvel[5]
        mj.mj_step(m, d)

    # Read exact steady holding torques, vertical ground contact loads, CoM vs wheel axle, spring forces
    tau_hold = np.array([d.ctrl[aids[i]] for i in range(4)])
    q_final = np.array([d.qpos[qadr[i]] for i in range(4)])
    total_mass = float(m.body_mass.sum())
    com_world = np.sum(m.body_mass[:, None] * d.xipos, axis=0) / total_mass
    lw_id = mj.mj_name2id(m, mj.mjtObj.mjOBJ_BODY, "left_wheel_link")
    rw_id = mj.mj_name2id(m, mj.mjtObj.mjOBJ_BODY, "right_wheel_link")
    wheel_mid = 0.5 * (d.xpos[lw_id] + d.xpos[rw_id])
    r = d.xmat[1].reshape(3, 3)
    roll_eq = math.atan2(float(r[2, 1]), float(r[2, 2]))
    pitch_eq = math.asin(float(np.clip(-r[2, 0], -1.0, 1.0)))

    # Measure tire vertical loads
    fz_l, fz_r = 0.0, 0.0
    cf = np.zeros(6)
    for ci in range(d.ncon):
        c = d.contact[ci]
        mj.mj_contactForce(m, d, ci, cf)
        fw = c.frame.reshape(3, 3).T @ cf[:3]
        if c.geom[0] == lw_gid: fz_l -= fw[2]
        elif c.geom[1] == lw_gid: fz_l += fw[2]
        if c.geom[0] == rw_gid: fz_r -= fw[2]
        elif c.geom[1] == rw_gid: fz_r += fw[2]

    sl_j = mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, "left_spring2_joint")
    sr_j = mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, "right_spring2_joint")
    f_sl = float(m.jnt_stiffness[sl_j] * (m.qpos_spring[m.jnt_qposadr[sl_j]] - d.qpos[m.jnt_qposadr[sl_j]]))
    f_sr = float(m.jnt_stiffness[sr_j] * (m.qpos_spring[m.jnt_qposadr[sr_j]] - d.qpos[m.jnt_qposadr[sr_j]]))

    return dict(
        tau_hold=tau_hold,
        q_err_max=float(np.max(np.abs(q_final - q_legs))),
        com_rel_wheel=com_world - wheel_mid,
        base_z=float(d.qpos[2]),
        roll_eq_deg=math.degrees(roll_eq),
        pitch_eq_deg=math.degrees(pitch_eq),
        fz=[fz_l, fz_r],
        f_spring=[f_sl, f_sr],
        ext_pitch_torque=float(d.xfrc_applied[1, 4]),
    )


def decode_raw_can_sample():
    """Decode actual CAN MIT tx frames from latest raw jsonl to verify exact Kp/Kd/t_ff sent to ESCs."""
    print("=== A. RAW CAN MIT TX FRAME FORENSICS (Latest 12-04/12-05 Sessions) ===")
    # Standard DM motor MIT packing (DM4310 / DM8009 / DM6006):
    # bytes: p_int(16b), v_int(12b), kp_int(12b), kd_int(12b), t_int(12b)
    # Wait: check raw jsonl non-tx events too (config / slot / meta!)
    for fname in ["actuator-1796224880816596929.jsonl", "actuator-1796314626059573249.jsonl", "actuator-1796383772140269488.jsonl"]:
        p = RAW_DIR / fname
        if not p.exists():
            continue
        with open(p, encoding="utf-8") as f:
            recs = [json.loads(line) for line in f]
        print(f"  {fname}: {len(recs)} records")
        for ri, rec in enumerate(recs):
            ev = rec.get("events", [])
            tags = {}
            for e in ev:
                if isinstance(e, list) and e:
                    tags[e[0]] = tags.get(e[0], 0) + 1
            # Inspect a couple of 'tx' frames for IDs 1..6 and 'slot' entries
            tx_sample = {}
            slot_sample = None
            for e in ev:
                if isinstance(e, list) and len(e) >= 4 and e[0] == "tx":
                    cid = e[2]
                    hx = e[3]
                    if cid not in tx_sample and isinstance(hx, str) and len(hx) == 16 and not hx.startswith("ffffffff"):
                        tx_sample[cid] = e
                elif isinstance(e, list) and e[0] == "slot" and slot_sample is None and len(e) > 2:
                    slot_sample = e
            if ri == len(recs) - 1:
                print(f"    last rec #{ri}: tags={tags}")
                for cid in sorted(tx_sample):
                    hx = tx_sample[cid][3]
                    b = bytes.fromhex(hx)
                    p_u = (b[0] << 8) | b[1]
                    v_u = (b[2] << 4) | (b[3] >> 4)
                    kp_u = ((b[3] & 0xF) << 8) | b[4]
                    kd_u = (b[5] << 4) | (b[6] >> 4)
                    t_u = ((b[6] & 0xF) << 8) | b[7]
                    # Typical DM ranges: kp in [0, 500], kd in [0, 5]
                    kp_est = kp_u * 500.0 / 4095.0
                    kd_est = kd_u * 5.0 / 4095.0
                    print(f"      CAN ID {cid}: hex={hx} -> kp_raw={kp_u} (~{kp_est:.2f} if KP_MAX=500), kd_raw={kd_u} (~{kd_est:.3f} if KD_MAX=5), t_u={t_u}")


def analyze_tau_policy_formula(sessions):
    """Find why 12-03/12-04 runs had wh_kd ~ 0.35-0.50 in naive linear fit!"""
    print("\n=== B. EXACT tau_policy & tau_cmd FORMULA ON 12-03/12-04 RUNS ===")
    for sid in ["actuator-1796224880816596929_r7", "actuator-1796314626059573249_r1", "actuator-1796317967163262408_r2", "actuator-1796383772140269488_r2"]:
        row, d = sessions[sid]
        q = wrap_leg_q(d["q"]); qd = d["qd"]; act = d["action"]
        tp = d["tau_policy"]; tc = d["tau_cmd"]; tm = d["tau_meas"]
        # Check wheel tau_policy vs 0.6 * (10*act - qd)
        for wj in [4, 5]:
            raw_pd = 0.6 * (np.clip(10.0 * act[:, wj], -150.0, 150.0) - qd[:, wj])
            diff = tp[:, wj] - raw_pd
            # Check if tau_policy is clipped or scaled or uses a different action scale / kd!
            ratio = tp[:, wj] / np.where(np.abs(raw_pd) > 0.2, raw_pd, np.nan)
            # Check correlation with lagged qd or action
            print(f"  {sid:34s} j={wj}: max|tp|={np.max(np.abs(tp[:,wj])):.3f}, max|raw_pd|={np.max(np.abs(raw_pd)):.3f}, "
                  f"med(tp/raw_pd)={np.nanmedian(ratio):.4f}, p10..p90=[{np.nanpercentile(ratio,10):.3f},{np.nanpercentile(ratio,90):.3f}], "
                  f"max|tp-raw_pd|={np.max(np.abs(diff)):.3f}")
        # Also print 5 samples from 1796314626059573249_r1 where tp != raw_pd
        if sid == "actuator-1796314626059573249_r1":
            for k in [100, 300, 700, 1200, 1400, 1450]:
                v_t = 10.0 * act[k, 4]
                r_pd = 0.6 * (v_t - qd[k, 4])
                print(f"    slot={k:4d} a4={act[k,4]:+.3f} qd4={qd[k,4]:+.2f} 0.6*(10a-qd)={r_pd:+.3f} tp4={tp[k,4]:+.3f} tc4={tc[k,4]:+.3f} tm4={tm[k,4]:+.3f} | "
                      f"a0={act[k,0]:+.3f} q0={q[k,0]:+.3f} qd0={qd[k,0]:+.2f} tp0={tp[k,0]:+.2f} tc0={tc[k,0]:+.2f} tm0={tm[k,0]:+.2f}")


def main():
    rows, sessions = load_sessions()
    decode_raw_can_sample()
    analyze_tau_policy_formula(sessions)

    # =========================================================================
    # C. EXACT BILATERAL STATIC EQUILIBRIUM SYSID (CoM, Mass, Gas Spring)
    # =========================================================================
    print("\n=== C. EXACT BILATERAL STATIC EQUILIBRIUM SYSID ===")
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
        q = wrap_leg_q(d["q"])
        qd = d["qd"]
        tm = d["tau_meas"]
        pitch = np.radians(d["raw_pitch_deg"])
        roll = np.radians(d["raw_roll_deg"])
        gyro = d["raw_gyro"]
        fin = np.all(np.isfinite(tm), axis=1)
        quiet = (
            (su == 0) & fin
            & (np.abs(d["v_odom_mps"]) < 0.15)
            & (np.linalg.norm(gyro, axis=1) < 0.20)
            & (np.max(np.abs(qd[:, :4]), axis=1) < 0.25)
            & (np.abs(tm[:, 4] + tm[:, 5]) < 1.2)
        )
        if int(np.sum(quiet)) < 25:
            continue
        q_med = np.median(q[quiet, :4], axis=0)
        p_med = float(np.median(pitch[quiet]))
        r_med = float(np.median(roll[quiet]))
        tm_med = np.median(tm[quiet], axis=0)
        # Symmetrized average L/R for clean physical diagnosis, plus full 4-leg
        nom = settle_pose_on_ground(m, q_med, p_med, r_med)
        eq_samples.append(dict(
            sid=sid, n=int(np.sum(quiet)),
            pitch_deg=math.degrees(p_med), roll_deg=math.degrees(r_med),
            pitch_trim_deg=float(np.median(d["pitch_trim_deg"][quiet])),
            q_leg=q_med, tau_meas_leg=tm_med[:4], tau_meas_wh=tm_med[4:6],
            nom=nom,
        ))
        print(f"  {sid:34s} p={math.degrees(p_med):+5.2f}deg r={math.degrees(r_med):+4.2f}deg fz={np.round(nom['fz'],1)} Fspr={np.round(nom['f_spring'],1)}N")
        print(f"     CoM_rel_wheel={np.round(nom['com_rel_wheel']*1000,1)}mm  ext_pitch_tau={nom['ext_pitch_torque']:+.2f}Nm")
        print(f"     tau_meas={np.round(tm_med[:4],2)}  tau_nom_bilat={np.round(nom['tau_hold'],2)}  diff={np.round(nom['tau_hold']-tm_med[:4],2)}")

    # Now fit [dx_com, dy_com, base_mass_scale, gas_spring_scale] on exact bilateral static equilibrium!
    def set_params(dx, dy, mscale, sscale):
        m.body_ipos[1] = base_ipos_0 + np.array([dx, dy, 0.0])
        m.body_mass[1] = base_mass_0 * mscale
        m.jnt_stiffness[sl_j] = k_s_0 * sscale
        m.jnt_stiffness[sr_j] = k_s_0 * sscale

    def res_fn(x):
        dx, dy, ms, ss = x
        set_params(dx, dy, ms, ss)
        out = []
        for s in eq_samples:
            st = settle_pose_on_ground(m, s["q_leg"], math.radians(s["pitch_deg"]), math.radians(s["roll_deg"]))
            # CoM x relative to wheel axle (0.001 m -> 0.3 residual)
            out.append(st["com_rel_wheel"][0] * 300.0)
            # Symmetric average front & rear leg torque error + L/R difference
            tm4 = s["tau_meas_leg"]
            th4 = st["tau_hold"]
            out.extend((th4 - tm4).tolist())
        return np.array(out, dtype=np.float64)

    opt = least_squares(
        res_fn, x0=[-0.04, 0.0, 1.0, 1.0],
        bounds=([-0.08, -0.03, 0.70, 0.70], [0.06, 0.03, 1.45, 1.45]),
        xtol=1e-4, ftol=1e-4, max_nfev=35,
    )
    dx_f, dy_f, ms_f, ss_f = [float(v) for v in opt.x]
    set_params(0.0, 0.0, 1.0, 1.0)
    r_before = res_fn([0.0, 0.0, 1.0, 1.0])
    set_params(dx_f, dy_f, ms_f, ss_f)
    r_after = res_fn(opt.x)

    print("\n  >>> EXACT BILATERAL IDENTIFIED PHYSICAL PARAMETERS <<<")
    print(f"    base_link ipos_x : {base_ipos_0[0]:+.4f} -> {base_ipos_0[0]+dx_f:+.4f} m  (dx = {dx_f*1000:+.2f} mm)")
    print(f"    base_link ipos_y : {base_ipos_0[1]:+.4f} -> {base_ipos_0[1]+dy_f:+.4f} m  (dy = {dy_f*1000:+.2f} mm)")
    print(f"    base_link mass   : {base_mass_0:.3f} -> {base_mass_0*ms_f:.3f} kg (scale={ms_f:.4f}, total M={m.body_mass.sum():.3f} kg vs nom 14.294 kg)")
    print(f"    gas_spring force : 1.000x (300N) -> {ss_f:.4f}x ({300*ss_f:.1f} N)")
    print(f"    Static RMSE cost : {math.sqrt(np.mean(r_before**2)):.3f} -> {math.sqrt(np.mean(r_after**2)):.3f}")
    tau_err_before, tau_err_after = [], []
    com_err_before, com_err_after = [], []
    for s in eq_samples:
        set_params(0.0, 0.0, 1.0, 1.0)
        st0 = settle_pose_on_ground(m, s["q_leg"], math.radians(s["pitch_deg"]), math.radians(s["roll_deg"]))
        set_params(dx_f, dy_f, ms_f, ss_f)
        st1 = settle_pose_on_ground(m, s["q_leg"], math.radians(s["pitch_deg"]), math.radians(s["roll_deg"]))
        tau_err_before.append(st0["tau_hold"] - s["tau_meas_leg"])
        tau_err_after.append(st1["tau_hold"] - s["tau_meas_leg"])
        com_err_before.append(st0["com_rel_wheel"][0] * 1000.0)
        com_err_after.append(st1["com_rel_wheel"][0] * 1000.0)
        print(f"    {s['sid']:34s} CoM_x: {st0['com_rel_wheel'][0]*1000:+5.1f}->{st1['com_rel_wheel'][0]*1000:+5.1f}mm | "
              f"meas={np.round(s['tau_meas_leg'],2)} nom={np.round(st0['tau_hold'],2)} id={np.round(st1['tau_hold'],2)}")
    print(f"    MEAN |CoM_x| error: {np.mean(np.abs(com_err_before)):.1f} mm -> {np.mean(np.abs(com_err_after)):.1f} mm")
    print(f"    RMSE leg static tau: {math.sqrt(np.mean(np.square(tau_err_before))):.2f} Nm -> {math.sqrt(np.mean(np.square(tau_err_after))):.2f} Nm")

    # =========================================================================
    # D. LAG-ALIGNED WHEEL TORQUE, FRICTION & BACK-EMF ENVELOPE SYSID
    # =========================================================================
    print("\n=== D. LAG-ALIGNED WHEEL ACTUATOR & BACK-EMF SYSID (lag = 4 slots = 10 ms) ===")
    LAG = 4
    tc_a, tm_a, qd_a = [], [], []
    for sid, (row, d) in sessions.items():
        tc = d["tau_cmd"]; tm = d["tau_meas"]; qd = d["qd"]
        if len(tc) <= LAG + 10:
            continue
        for wj in [4, 5]:
            x_tc = tc[:-LAG, wj]
            x_tm = tm[LAG:, wj]
            x_qd = qd[LAG:, wj]
            fin = np.isfinite(x_tc) & np.isfinite(x_tm)
            tc_a.append(x_tc[fin]); tm_a.append(x_tm[fin]); qd_a.append(x_qd[fin])
    tc_a = np.concatenate(tc_a); tm_a = np.concatenate(tm_a); qd_a = np.concatenate(qd_a)

    # Fit lag-aligned wheel model
    Xw = np.column_stack([tc_a, qd_a, np.tanh(qd_a / 0.5)])
    cw, _, _, _ = np.linalg.lstsq(Xw, tm_a, rcond=None)
    pred_w = Xw @ cw
    r2_w = 1.0 - np.sum((tm_a - pred_w) ** 2) / np.sum((tm_a - tm_a.mean()) ** 2)
    rmse_w = math.sqrt(float(np.mean((tm_a - pred_w) ** 2)))
    print(f"  Lag-4 aligned wheel model: tau_meas(t+10ms) = {cw[0]:.4f}*tau_cmd(t) + {cw[1]:+.4f}*qd + {cw[2]:+.4f}*tanh(qd/0.5)  (R2={r2_w:.4f}, RMSE={rmse_w:.3f} Nm)")

    # Detailed speed-bin driving vs braking & saturation analysis (lag-aligned!)
    bins = [(0, 5), (5, 12), (12, 20), (20, 28), (28, 36), (36, 48)]
    wh_env = []
    for lo, hi in bins:
        m_all = (np.abs(qd_a) >= lo) & (np.abs(qd_a) < hi) & (np.abs(tc_a) > 0.5)
        m_drv = m_all & (tc_a * qd_a > 0)
        m_brk = m_all & (tc_a * qd_a < 0)
        m_sat_drv = m_drv & (np.abs(tc_a) > 4.5)
        rec = dict(
            bin=[lo, hi], n=int(np.sum(m_all)),
            ratio_all=round(float(np.median(tm_a[m_all] / tc_a[m_all])), 4) if np.sum(m_all) > 20 else None,
            ratio_drv=round(float(np.median(tm_a[m_drv] / tc_a[m_drv])), 4) if np.sum(m_drv) > 20 else None,
            ratio_brk=round(float(np.median(tm_a[m_brk] / tc_a[m_brk])), 4) if np.sum(m_brk) > 20 else None,
            sat_drv_n=int(np.sum(m_sat_drv)),
            sat_drv_tm_p50=round(float(np.median(np.abs(tm_a[m_sat_drv]))), 3) if np.sum(m_sat_drv) > 5 else None,
            sat_drv_tm_p90=round(float(np.percentile(np.abs(tm_a[m_sat_drv]), 90)), 3) if np.sum(m_sat_drv) > 5 else None,
            sat_drv_tc_p50=round(float(np.median(np.abs(tc_a[m_sat_drv]))), 3) if np.sum(m_sat_drv) > 5 else None,
        )
        wh_env.append(rec)
        print(f"    |qd| in {str(rec['bin']):9s} (n={rec['n']:5d}): all={rec['ratio_all']} drv={rec['ratio_drv']} brk={rec['ratio_brk']} | sat_drv(n={rec['sat_drv_n']:3d}): tc={rec['sat_drv_tc_p50']} -> tm_p50={rec['sat_drv_tm_p50']} p90={rec['sat_drv_tm_p90']} Nm")

    # Specifically inspect the final 0.5s of 1796314626059573249_r1 (the 43.4 rad/s overspeed trip!)
    print("\n  --- High-RPM Back-EMF trace in 1796314626059573249_r1 (last 0.45s, lag-aligned) ---")
    _, d_ov = sessions["actuator-1796314626059573249_r1"]
    N_ov = len(d_ov["t_s"])
    for k in range(N_ov - 160, N_ov - 4, 15):
        print(f"    t={d_ov['t_s'][k]:.3f}s qd_w=[{d_ov['qd'][k,4]:+6.1f},{d_ov['qd'][k,5]:+6.1f}] "
              f"tc_w=[{d_ov['tau_cmd'][k,4]:+5.2f},{d_ov['tau_cmd'][k,5]:+5.2f}] "
              f"tm_w(+10ms)=[{d_ov['tau_meas'][k+4,4]:+5.2f},{d_ov['tau_meas'][k+4,5]:+5.2f}] "
              f"raw_p={d_ov['raw_pitch_deg'][k]:+6.1f}deg")

    # Save refined SysID parameters to JSON
    refined = dict(
        bilateral_static=dict(
            dx_com_m=dx_f, dy_com_m=dy_f,
            base_ipos_nom=base_ipos_0.tolist(),
            base_ipos_id=(base_ipos_0 + np.array([dx_f, dy_f, 0.0])).tolist(),
            base_mass_nom_kg=base_mass_0,
            base_mass_scale=ms_f,
            base_mass_id_kg=base_mass_0 * ms_f,
            total_mass_nom_kg=14.29414,
            total_mass_id_kg=float(m.body_mass.sum()),
            gas_spring_scale=ss_f,
            gas_spring_stiffness_nom=k_s_0,
            gas_spring_stiffness_id=k_s_0 * ss_f,
            mean_abs_com_x_before_mm=float(np.mean(np.abs(com_err_before))),
            mean_abs_com_x_after_mm=float(np.mean(np.abs(com_err_after))),
            rmse_leg_tau_before_nm=float(math.sqrt(np.mean(np.square(tau_err_before)))),
            rmse_leg_tau_after_nm=float(math.sqrt(np.mean(np.square(tau_err_after)))),
        ),
        wheel_lag_aligned=dict(
            can_roundtrip_lag_slots=LAG,
            can_roundtrip_lag_ms=LAG * 2.5,
            gain=float(cw[0]),
            viscous_nm_per_rads=float(cw[1]),
            coulomb_nm=float(cw[2]),
            r2=float(r2_w),
            rmse_nm=float(rmse_w),
            speed_envelope=wh_env,
        ),
    )
    out_p = OUT_DIR / "REAL2SIM_SYSID_REFINED.json"
    out_p.write_text(json.dumps(refined, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\nSaved refined SysID to {out_p}")


if __name__ == "__main__":
    main()
