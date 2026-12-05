"""Comprehensive Real-to-Sim System Identification for non-gimbal MOD4v3-HW300N60-SCUT-V14.

Analyzes all 29 400 Hz Orin NX real-robot sessions against the exact nominal
MOD4v3_HW300N60_R3 MuJoCo physics model to identify every physical gap:
  1. Static equilibrium: CoM offset (dx, dy, dz), effective mass, gas-spring force/preload, L/R bias
  2. Leg actuator model: exact Kp/Kd, torque gain, friction/damping, saturation, latency
  3. Wheel actuator & tire model: exact Kd, torque gain, Coulomb/viscous drag, back-EMF drop-off, delay
  4. Spin-top & yaw dynamics: effective track width, yaw inertia, tire scrub torque
  5. Sensor & loop timing model: gyro LPF alpha, noise floors, exact obs->action->torque latency
  6. Failure-mode forensics: high-speed overspeed runaway (1796314626059573249_r1) & pitch trim root cause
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
XML_PATH = ROOT / "asset" / "MOD4v3_HW300N60_R3" / "mjcf" / "scene.xml"
OUT_DIR = ROOT / "reports"
OUT_DIR.mkdir(parents=True, exist_ok=True)

Q_DEF = np.array([0.7783382073627201, -0.4806332576622214,
                  0.7783382073627201, -0.4806332576622214, 0.0, 0.0], dtype=np.float64)
WHEEL_R = 0.0625
ACTIVE_JNT_NAMES = [
    "left_front1_joint", "left_rear1_joint",
    "right_front1_joint", "right_rear1_joint",
    "left_wheel_joint", "right_wheel_joint",
]


def wrap_leg_q(q: np.ndarray) -> np.ndarray:
    """Wrap leg angles [0:4] into nearest 2*pi neighborhood of nominal Q_DEF."""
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


def make_clean_model() -> mj.MjModel:
    return mj.MjModel.from_xml_path(str(XML_PATH))


def solve_closed_chain_pose(m: mj.MjModel, q_legs: np.ndarray, pitch_rad: float = 0.0, roll_rad: float = 0.0):
    """Set robot to exact (lf, lr, rf, rr) + (pitch, roll) and settle closed-chain passive joints."""
    d = mj.MjData(m)
    mj.mj_resetData(m, d)
    qadr = [m.jnt_qposadr[mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, n)] for n in ACTIVE_JNT_NAMES]
    vadr = [m.jnt_dofadr[mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, n)] for n in ACTIVE_JNT_NAMES]
    # Euler XYZ -> quat (roll about x, pitch about y)
    cr, sr = math.cos(roll_rad / 2), math.sin(roll_rad / 2)
    cp, sp = math.cos(pitch_rad / 2), math.sin(pitch_rad / 2)
    d.qpos[0:3] = [0.0, 0.0, 0.35]
    d.qpos[3:7] = [cr * cp, sr * cp, cr * sp, -sr * sp]
    for i in range(4):
        d.qpos[qadr[i]] = q_legs[i]
    # Drive mimic joints
    for dst, src in [
        ("left_front1_drive_joint", 0), ("left_rear1_drive_joint", 1),
        ("right_front1_drive_joint", 2), ("right_rear1_drive_joint", 3),
    ]:
        d.qpos[m.jnt_qposadr[mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, dst)]] = q_legs[src]

    # Relax closed-chain passive joints by freezing base + active leg joints via high-gain PD in free air (g=0)
    g_save = m.opt.gravity.copy()
    m.opt.gravity[:] = 0.0
    # Use small steps with active joints pinned to settle 5-bar + spring2 constraints
    for _ in range(120):
        d.qpos[0:3] = [0.0, 0.0, 0.60]
        d.qpos[3:7] = [cr * cp, sr * cp, cr * sp, -sr * sp]
        d.qvel[0:6] = 0.0
        for i in range(4):
            d.qpos[qadr[i]] = q_legs[i]
            d.qvel[vadr[i]] = 0.0
        mj.mj_step(m, d)
    m.opt.gravity[:] = g_save
    d.qvel[:] = 0.0
    mj.mj_forward(m, d)
    # Place tires exactly on z=0
    lw_gid = mj.mj_name2id(m, mj.mjtObj.mjOBJ_GEOM, "left_tire")
    rw_gid = mj.mj_name2id(m, mj.mjtObj.mjOBJ_GEOM, "right_tire")
    tire_z_min = min(d.geom_xpos[lw_gid, 2], d.geom_xpos[rw_gid, 2]) - WHEEL_R
    d.qpos[2] -= tire_z_min
    mj.mj_forward(m, d)
    return d


def static_leg_torques_and_com(m: mj.MjModel, q_legs: np.ndarray, pitch_rad: float, roll_rad: float = 0.0):
    """Compute static leg holding torques (at equilibrium with tires on ground) and CoM relative to wheel axle.

    Uses virtual-work / constrained static equilibrium by actually simulating 1.0s with very stiff
    PD at q_legs and measuring steady holding torque + CoM x offset from wheel contact midpoint.
    """
    d = solve_closed_chain_pose(m, q_legs, pitch_rad, roll_rad)
    # Measure exact 3D CoM and wheel axle center in world frame
    total_mass = float(m.body_mass.sum())
    com_world = np.sum(m.body_mass[:, None] * d.xipos, axis=0) / total_mass
    lw_id = mj.mj_name2id(m, mj.mjtObj.mjOBJ_BODY, "left_wheel_link")
    rw_id = mj.mj_name2id(m, mj.mjtObj.mjOBJ_BODY, "right_wheel_link")
    wheel_mid = 0.5 * (d.xpos[lw_id] + d.xpos[rw_id])
    com_rel_wheel = com_world - wheel_mid
    # Project wheel_mid & com into base frame for reference
    r_base = d.xmat[1].reshape(3, 3)
    com_in_base = r_base.T @ (com_world - d.xpos[1])
    wheel_in_base = r_base.T @ (wheel_mid - d.xpos[1])

    # Compute exact static leg torque via virtual work / static force balance:
    # Hold base pitch/x fixed with vertical force Fz = total_mass*g split equally on wheels?
    # Even better: use MuJoCo constrained inverse dynamics with ground contact!
    # Put robot on ground, hold active legs with stiff PD + tiny wheel PD, settle 200 steps (0.5s) keeping base_pitch fixed?
    # Wait: if we compute generalized static forces with base held at exact (pitch, roll) and wheels resting on ground:
    # Let's compute exact Jacobian of wheel contact points w.r.t. active leg joints (numerical finite difference!)
    # Because total static torque on active joint i (supporting robot weight M*g + gas spring potential):
    #   tau_static_i = d(U_grav + U_spring) / dq_i  with base pitch/roll held fixed and wheel z = 0!
    # Let's verify this virtual work formula directly against MuJoCo dynamics!
    eps = 1e-4
    qadr = [m.jnt_qposadr[mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, n)] for n in ACTIVE_JNT_NAMES]
    s_l_qadr = m.jnt_qposadr[mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, "left_spring2_joint")]
    s_r_qadr = m.jnt_qposadr[mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, "right_spring2_joint")]
    k_s_l = m.jnt_stiffness[mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, "left_spring2_joint")]
    k_s_r = m.jnt_stiffness[mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, "right_spring2_joint")]
    sref_l = m.qpos_spring[s_l_qadr]
    sref_r = m.qpos_spring[s_r_qadr]

    def potential_energy(ql):
        dd = solve_closed_chain_pose(m, ql, pitch_rad, roll_rad)
        # Gravitational potential: sum m_b * g * z_b (since tires sit at z=0, raising leg raises chassis!)
        u_g = float(np.sum(m.body_mass * 9.81 * dd.xipos[:, 2]))
        # Spring elastic potential: 0.5 * k * (q - springref)^2
        u_s = 0.5 * k_s_l * (dd.qpos[s_l_qadr] - sref_l) ** 2 + 0.5 * k_s_r * (dd.qpos[s_r_qadr] - sref_r) ** 2
        return u_g + u_s, u_g, u_s, dd

    u0, ug0, us0, d0 = potential_energy(q_legs)
    tau_vw = np.zeros(4)
    tau_g = np.zeros(4)
    tau_s = np.zeros(4)
    for i in range(4):
        qp = q_legs.copy(); qp[i] += eps
        qm = q_legs.copy(); qm[i] -= eps
        up, ugp, usp, _ = potential_energy(qp)
        um, ugm, usm, _ = potential_energy(qm)
        tau_vw[i] = (up - um) / (2.0 * eps)
        tau_g[i] = (ugp - ugm) / (2.0 * eps)
        tau_s[i] = (usp - usm) / (2.0 * eps)

    return dict(
        com_world=com_world,
        wheel_mid=wheel_mid,
        com_rel_wheel=com_rel_wheel,
        com_in_base=com_in_base,
        wheel_in_base=wheel_in_base,
        base_z=float(d0.qpos[2]),
        spring_q=[float(d0.qpos[s_l_qadr]), float(d0.qpos[s_r_qadr])],
        spring_force=[float(k_s_l * (sref_l - d0.qpos[s_l_qadr])), float(k_s_r * (sref_r - d0.qpos[s_r_qadr]))],
        tau_static=tau_vw,
        tau_grav=tau_g,
        tau_spring=tau_s,
    )


def analyze_all():
    rows, sessions = load_sessions()
    m = make_clean_model()
    report = {"sessions_summary": {}, "static_equilibrium": {}, "actuators": {}, "spin_top": {}, "sensors_timing": {}, "failure_forensics": {}}

    # =========================================================================
    # 1. VERIFY REAL PD GAINS & EXACT TORQUE LAW across ALL non-standup sessions
    # =========================================================================
    print("=== 1. VERIFYING EXACT REAL-CAR MOTOR PD LAW (tau_policy vs action, q, qd) ===")
    pd_fits = {}
    for sid, (row, d) in sessions.items():
        su = d["standup"]
        mask = (su == 0)
        if np.sum(mask) < 200:
            continue
        q = wrap_leg_q(d["q"][mask])
        qd = d["qd"][mask]
        act = d["action"][mask]
        tp = d["tau_policy"][mask]
        tc = d["tau_cmd"][mask]
        tm = d["tau_meas"][mask]
        # Compute continuous leg target exact as stair_warp_gpu.py
        # q_goal_i = Q_DEF[i] + 0.5 * act[i] (with delta clamp [0.17265, 1.75089])
        p_des = np.zeros_like(q[:, :4])
        for side, (fi, ri) in enumerate([(0, 1), (2, 3)]):
            fg = Q_DEF[fi] + 0.5 * act[:, fi]
            rg = Q_DEF[ri] + 0.5 * act[:, ri]
            delta = np.clip(fg - rg, 0.17265192458887935, 1.7508937980913823)
            p_des[:, ri] = rg
            p_des[:, fi] = rg + delta
        # Linear regression of tau_policy[:, i] on [(p_des - q), -qd]
        kps, kds, r2s = [], [], []
        for i in range(4):
            X = np.column_stack([p_des[:, i] - q[:, i], -qd[:, i]])
            y = tp[:, i]
            coef, _, _, _ = np.linalg.lstsq(X, y, rcond=None)
            pred = X @ coef
            r2 = 1.0 - np.sum((y - pred) ** 2) / max(1e-9, np.sum((y - y.mean()) ** 2))
            kps.append(float(coef[0])); kds.append(float(coef[1])); r2s.append(float(r2))
        # Wheel: tau_policy[:, 4:6] vs (10*act[:, 4:6] - qd[:, 4:6])
        wkds = []
        for i in [4, 5]:
            err_v = np.clip(10.0 * act[:, i], -150.0, 150.0) - qd[:, i]
            wkd = float(np.dot(err_v, tp[:, i]) / max(1e-9, np.dot(err_v, err_v)))
            wkds.append(wkd)
        pd_fits[sid] = dict(kp=np.round(kps, 3).tolist(), kd=np.round(kds, 3).tolist(),
                            r2=np.round(r2s, 5).tolist(), wh_kd=np.round(wkds, 4).tolist(),
                            bundle=row["bundle_est"], tags=row["tags"])
        print(f"  {sid:34s} [{row['tags']:14s}] leg_kp={np.mean(kps):5.2f} leg_kd={np.mean(kds):4.2f} (r2={np.min(r2s):.5f}) wh_kd={np.mean(wkds):.4f}")
    report["actuators"]["pd_law_by_session"] = pd_fits

    # =========================================================================
    # 2. STATIC EQUILIBRIUM: CoM OFFSET, MASS & GAS-SPRING SYSID
    # =========================================================================
    print("\n=== 2. STATIC EQUILIBRIUM SYSID (Real quiet balance & low-accel samples vs Nominal MuJoCo) ===")
    # Gather steady samples across quiet BALANCE & calm DRIVE sessions:
    # Criteria: standup==0, |v_odom|<0.15, |gyro|<0.15, |qd_leg|<0.2, |tau_meas_wh|<0.8
    eq_samples = []
    for sid, (row, d) in sessions.items():
        if row["tags"] not in ("BALANCE", "DRIVE"):
            continue
        su = d["standup"]
        q = wrap_leg_q(d["q"])
        qd = d["qd"]
        tm = d["tau_meas"]
        tc = d["tau_cmd"]
        pitch = np.radians(d["raw_pitch_deg"])
        roll = np.radians(d["raw_roll_deg"])
        gyro = d["raw_gyro"]
        # Mask quiet frames where all 6 tau_meas are finite
        fin = np.all(np.isfinite(tm), axis=1)
        quiet = (
            (su == 0) & fin
            & (np.abs(d["v_odom_mps"]) < 0.15)
            & (np.linalg.norm(gyro, axis=1) < 0.20)
            & (np.max(np.abs(qd[:, :4]), axis=1) < 0.25)
            & (np.abs(tm[:, 4] + tm[:, 5]) < 1.2)
        )
        cnt = int(np.sum(quiet))
        if cnt < 20:
            continue
        q_med = np.median(q[quiet, :4], axis=0)
        p_med = float(np.median(pitch[quiet]))
        r_med = float(np.median(roll[quiet]))
        tm_med = np.median(tm[quiet], axis=0)
        tc_med = np.median(tc[quiet], axis=0)
        pt_med = float(np.median(d["pitch_trim_deg"][quiet]))
        cmd_h = float(np.median(d["command"][quiet, 3]))
        nom = static_leg_torques_and_com(m, q_med, p_med, r_med)
        eq_samples.append(dict(
            sid=sid, n=cnt, cmd_h=cmd_h,
            pitch_deg=math.degrees(p_med), roll_deg=math.degrees(r_med),
            pitch_trim_deg=pt_med,
            q_leg=q_med.tolist(),
            tau_meas_leg=tm_med[:4].tolist(),
            tau_cmd_leg=tc_med[:4].tolist(),
            tau_meas_wh=tm_med[4:6].tolist(),
            nom_tau_static=nom["tau_static"].tolist(),
            nom_tau_grav=nom["tau_grav"].tolist(),
            nom_tau_spring=nom["tau_spring"].tolist(),
            nom_com_rel_wheel_mm=(nom["com_rel_wheel"] * 1000.0).tolist(),
            nom_base_z=nom["base_z"],
            nom_spring_F=nom["spring_force"],
        ))
        print(f"  {sid:34s} n={cnt:4d} h={cmd_h:.2f} pitch={math.degrees(p_med):+5.2f}deg roll={math.degrees(r_med):+5.2f}deg trim={pt_med:+5.2f}deg")
        print(f"     q_leg   ={np.round(q_med,3)}  base_z_nom={nom['base_z']:.3f}m  nom_CoM_x_rel_wheel={nom['com_rel_wheel'][0]*1000:+.1f}mm")
        print(f"     tau_meas={np.round(tm_med[:4],2)} (wh={np.round(tm_med[4:6],2)})")
        print(f"     tau_nom ={np.round(nom['tau_static'],2)} [grav={np.round(nom['tau_grav'],2)} + spr={np.round(nom['tau_spring'],2)}]")

    # Fit base_link (dx_com, dy_com, mass_scale, gas_spring_scale) to match ALL eq_samples!
    # Wait: note that at static equilibrium:
    # 1) Longitudinal CoM balance: total CoM x_world == wheel_mid x_world (when wheel torque ~ 0)!
    #    More precisely: sum_tau_wh / r * z_com? Actually static balance on flat floor requires:
    #    tau_w_total = M * g * (x_com - x_wheel) / ... wait: wheel torque around axle = M*g*dx_com? NO!
    #    Wheel exerts ground force F_x = -tau_w / r -> produces moment F_x * z_c = -tau_w/r * z_c around CoM,
    #    and static equilibrium on level ground with zero acceleration requires F_x = 0 => x_com == x_wheel AND tau_w == 0!
    #    (Any small non-zero tau_w_meas in quiet balance is simply wheel friction / tiny acceleration!)
    # 2) Static leg holding torques:
    #    tau_leg = tau_grav(m_base, dx_com, dz_com) + spring_scale * tau_spring_nom
    # Let's optimize [dx_base_com, dy_base_com, base_mass_scale, gas_spring_scale] directly inside MuJoCo!
    base_mass_0 = float(m.body_mass[1])
    base_ipos_0 = m.body_ipos[1].copy()
    sref_l_0 = float(m.qpos_spring[m.jnt_qposadr[mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, "left_spring2_joint")]])
    sref_r_0 = float(m.qpos_spring[m.jnt_qposadr[mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, "right_spring2_joint")]])
    sl_j = mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, "left_spring2_joint")
    sr_j = mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, "right_spring2_joint")
    sl_q = m.jnt_qposadr[sl_j]
    sr_q = m.jnt_qposadr[sr_j]
    k_s_0 = float(m.jnt_stiffness[sl_j])

    def set_plant_params(mm, dx, dy, mass_scale, spring_scale):
        mm.body_ipos[1] = base_ipos_0 + np.array([dx, dy, 0.0])
        mm.body_mass[1] = base_mass_0 * mass_scale
        # Scale gas spring force by scaling stiffness while keeping springref (scales F = k*(sref - q) uniformly!)
        mm.jnt_stiffness[sl_j] = k_s_0 * spring_scale
        mm.jnt_stiffness[sr_j] = k_s_0 * spring_scale

    if eq_samples:
        def residuals(params):
            dx, dy, mass_scale, spring_scale = params
            set_plant_params(m, dx, dy, mass_scale, spring_scale)
            res = []
            for s in eq_samples:
                st = static_leg_torques_and_com(m, np.array(s["q_leg"]), math.radians(s["pitch_deg"]), math.radians(s["roll_deg"]))
                # 1) CoM x must sit over wheel axle (weight 200 per meter -> 1 mm = 0.2 residual, comparable to 0.2 Nm)
                res.append(st["com_rel_wheel"][0] * 250.0)
                # 2) CoM y balance (weight 100 per meter)
                res.append(st["com_rel_wheel"][1] * 100.0)
                # 3) All 4 leg static holding torques (N·m)
                tau_err = st["tau_static"] - np.array(s["tau_meas_leg"])
                res.extend(tau_err.tolist())
            return np.array(res, dtype=np.float64)

        opt = least_squares(
            residuals,
            x0=[0.0, 0.0, 1.0, 1.0],
            bounds=([-0.08, -0.04, 0.70, 0.50], [0.08, 0.04, 1.50, 1.50]),
            xtol=1e-5, ftol=1e-5, max_nfev=60,
        )
        dx_fit, dy_fit, mscale_fit, sscale_fit = [float(v) for v in opt.x]
        # Compute before vs after errors
        set_plant_params(m, 0.0, 0.0, 1.0, 1.0)
        res_before = residuals([0.0, 0.0, 1.0, 1.0])
        set_plant_params(m, dx_fit, dy_fit, mscale_fit, sscale_fit)
        res_after = residuals(opt.x)

        print("\n  >>> IDENTIFIED STATIC PLANT PARAMETERS <<<")
        print(f"    base_link ipos_x: {base_ipos_0[0]:+.4f} m -> {base_ipos_0[0]+dx_fit:+.4f} m  (dx = {dx_fit*1000:+.2f} mm)")
        print(f"    base_link ipos_y: {base_ipos_0[1]:+.4f} m -> {base_ipos_0[1]+dy_fit:+.4f} m  (dy = {dy_fit*1000:+.2f} mm)")
        print(f"    base_link mass  : {base_mass_0:.3f} kg -> {base_mass_0*mscale_fit:.3f} kg (scale = {mscale_fit:.4f}, total M = {m.body_mass.sum():.3f} kg vs nom 14.294 kg)")
        print(f"    gas spring force: 1.000x (300N nom) -> {sscale_fit:.4f}x ({300.0*sscale_fit:.1f} N)")
        print(f"    Static fit cost : {0.5*np.sum(res_before**2):.2f} -> {0.5*np.sum(res_after**2):.2f}")
        for s in eq_samples:
            st = static_leg_torques_and_com(m, np.array(s["q_leg"]), math.radians(s["pitch_deg"]), math.radians(s["roll_deg"]))
            print(f"    [AFTER] {s['sid']:34s} CoM_x={st['com_rel_wheel'][0]*1000:+5.1f}mm | tau_meas={np.round(s['tau_meas_leg'],2)} vs tau_id={np.round(st['tau_static'],2)} (err={np.round(st['tau_static']-np.array(s['tau_meas_leg']),2)})")

        report["static_equilibrium"] = dict(
            samples=eq_samples,
            fitted=dict(
                dx_com_m=dx_fit, dy_com_m=dy_fit,
                base_ipos_nom=base_ipos_0.tolist(),
                base_ipos_id=(base_ipos_0 + np.array([dx_fit, dy_fit, 0.0])).tolist(),
                base_mass_nom_kg=base_mass_0,
                base_mass_scale=mscale_fit,
                base_mass_id_kg=base_mass_0 * mscale_fit,
                total_mass_nom_kg=14.29414,
                total_mass_id_kg=float(m.body_mass.sum()),
                gas_spring_scale=sscale_fit,
                gas_spring_stiffness_id=k_s_0 * sscale_fit,
                cost_before=float(0.5 * np.sum(res_before ** 2)),
                cost_after=float(0.5 * np.sum(res_after ** 2)),
            ),
        )
        # Restore nominal
        set_plant_params(m, 0.0, 0.0, 1.0, 1.0)

    # =========================================================================
    # 3. ACTUATOR TRACKING, FRICTION, BACK-EMF & CAN DELAY (ALL 29 SESSIONS)
    # =========================================================================
    print("\n=== 3. ACTUATOR TRACKING, FRICTION, BACK-EMF & DELAY SYSID ===")
    all_tc_wh, all_tm_wh, all_qd_wh = [], [], []
    all_tc_lg, all_tm_lg, all_qd_lg = [], [], []
    wh_lags, lg_lags = [], []
    for sid, (row, d) in sessions.items():
        su = d["standup"]
        tc = d["tau_cmd"]
        tm = d["tau_meas"]
        qd = d["qd"]
        # Cross-correlation delay between tau_cmd and tau_meas on wheels
        for wj in [4, 5]:
            fin = np.isfinite(tm[:, wj]) & np.isfinite(tc[:, wj])
            if np.sum(fin) < 200:
                continue
            a = tc[:, wj].copy(); b = tm[:, wj].copy()
            a[~fin] = 0.0; b[~fin] = 0.0
            if np.std(a) > 0.3 and np.std(b) > 0.3:
                best_lag, best_r = 0, -1.0
                for lag in range(0, 10):
                    x1 = a[:len(a)-lag] if lag > 0 else a
                    x2 = b[lag:]
                    m2 = fin[:len(a)-lag] & fin[lag:] if lag > 0 else fin
                    if np.sum(m2) < 100: continue
                    r = np.corrcoef(x1[m2], x2[m2])[0, 1]
                    if r > best_r:
                        best_r, best_lag = r, lag
                wh_lags.append((sid, wj, best_lag, best_r))
        # Collect wheel data (non-standup + standup)
        for wj in [4, 5]:
            fin = np.isfinite(tm[:, wj]) & np.isfinite(tc[:, wj])
            all_tc_wh.append(tc[fin, wj]); all_tm_wh.append(tm[fin, wj]); all_qd_wh.append(qd[fin, wj])
        # Collect non-standup leg data (where 100Hz staggered polling matches steady tau_cmd)
        if np.sum(su == 0) > 200:
            for lj in range(4):
                fin = (su == 0) & np.isfinite(tm[:, lj]) & np.isfinite(tc[:, lj])
                all_tc_lg.append(tc[fin, lj]); all_tm_lg.append(tm[fin, lj]); all_qd_lg.append(qd[fin, lj])

    tc_wh = np.concatenate(all_tc_wh); tm_wh = np.concatenate(all_tm_wh); qd_wh = np.concatenate(all_qd_wh)
    tc_lg = np.concatenate(all_tc_lg); tm_lg = np.concatenate(all_tm_lg); qd_lg = np.concatenate(all_qd_lg)

    # Fit wheel tau_meas = gain * tau_cmd + b * qd + c * tanh(qd/0.5)
    Xw = np.column_stack([tc_wh, qd_wh, np.tanh(qd_wh / 0.5)])
    cw, _, _, _ = np.linalg.lstsq(Xw, tm_wh, rcond=None)
    # Also fit lagged (lag=2 slots = 5ms) wheel tracking across high-activity sessions!
    # Check wheel torque gain vs speed bins (detect back-EMF drop-off!)
    speed_bins = [(0, 5), (5, 15), (15, 25), (25, 35), (35, 50)]
    wh_speed_profile = []
    for lo, hi in speed_bins:
        msk = (np.abs(qd_wh) >= lo) & (np.abs(qd_wh) < hi) & (np.abs(tc_wh) > 0.5)
        if np.sum(msk) > 30:
            ratio = float(np.median(tm_wh[msk] / tc_wh[msk]))
            max_tc = float(np.max(np.abs(tc_wh[msk])))
            max_tm = float(np.max(np.abs(tm_wh[msk])))
            # Specifically check driving torque (same sign as velocity) vs braking torque
            drv = msk & (tc_wh * qd_wh > 0) & (np.abs(tc_wh) > 2.0)
            brk = msk & (tc_wh * qd_wh < 0) & (np.abs(tc_wh) > 2.0)
            wh_speed_profile.append(dict(
                speed_rad_s=[lo, hi], n=int(np.sum(msk)),
                ratio_med=round(ratio, 4),
                max_tau_cmd=round(max_tc, 3), max_tau_meas=round(max_tm, 3),
                drv_ratio=round(float(np.median(tm_wh[drv] / tc_wh[drv])), 4) if np.sum(drv) > 10 else None,
                brk_ratio=round(float(np.median(tm_wh[brk] / tc_wh[brk])), 4) if np.sum(brk) > 10 else None,
                max_drv_tm=round(float(np.max(np.abs(tm_wh[drv]))), 3) if np.sum(drv) > 10 else None,
            ))

    # Fit leg tau_meas = gain * tau_cmd + b * qd + c * tanh(qd/0.2)
    Xl = np.column_stack([tc_lg, qd_lg, np.tanh(qd_lg / 0.2)])
    cl, _, _, _ = np.linalg.lstsq(Xl, tm_lg, rcond=None)
    # Also check peak leg torque during STANDUP
    standup_leg_peaks = []
    for sid, (row, d) in sessions.items():
        if float(row["standup_pct"]) > 50:
            tm = d["tau_meas"][:, :4]; tc = d["tau_cmd"][:, :4]
            standup_leg_peaks.append((sid, float(np.nanmax(np.abs(tc))), float(np.nanmax(np.abs(tm)))))

    lag_vals = [x[2] for x in wh_lags]
    print(f"  Wheel tau_meas = {cw[0]:.4f}*tau_cmd + {cw[1]:+.4f}*qd + {cw[2]:+.4f}*tanh(qd/0.5)")
    print(f"  Wheel CAN/ESC cross-corr lag (400Hz slots): median={np.median(lag_vals):.1f} ({np.median(lag_vals)*2.5:.1f}ms), mean={np.mean(lag_vals):.2f} ({np.mean(lag_vals)*2.5:.1f}ms), counts={dict(zip(*np.unique(lag_vals, return_counts=True)))}")
    print("  Wheel torque-speed envelope:")
    for b in wh_speed_profile:
        print(f"    |qd| in {b['speed_rad_s']} rad/s (n={b['n']:5d}): med_ratio={b['ratio_med']:.3f}, drv_ratio={b['drv_ratio']}, brk_ratio={b['brk_ratio']}, max_cmd={b['max_tau_cmd']:.2f}, max_meas={b['max_tau_meas']:.2f}, max_drv_meas={b['max_drv_tm']}")
    print(f"  Leg   tau_meas = {cl[0]:.4f}*tau_cmd + {cl[1]:+.4f}*qd + {cl[2]:+.4f}*tanh(qd/0.2)")
    print("  Standup peak leg torques (cmd vs meas):", [(s, round(a, 1), round(b, 1)) for s, a, b in standup_leg_peaks[:6]])

    report["actuators"]["wheel_model"] = dict(
        gain=float(cw[0]), viscous_coef=float(cw[1]), coulomb_coef=float(cw[2]),
        can_lag_slots_median=float(np.median(lag_vals)),
        can_lag_ms_median=float(np.median(lag_vals) * 2.5),
        speed_profile=wh_speed_profile,
    )
    report["actuators"]["leg_model"] = dict(
        gain=float(cl[0]), viscous_coef=float(cl[1]), coulomb_coef=float(cl[2]),
        standup_peaks=[dict(sid=s, max_cmd=a, max_meas=b) for s, a, b in standup_leg_peaks],
    )

    # =========================================================================
    # 4. SPIN-TOP & TIRE LATERAL / YAW DYNAMICS
    # =========================================================================
    print("\n=== 4. SPIN-TOP EFFECTIVE TRACK WIDTH & YAW SCRUB SYSID ===")
    spin_results = []
    for sid in ["actuator-1796224880816596929_r6", "actuator-1796226699543910777_r1", "actuator-1796226699543910777_r3"]:
        row, d = sessions[sid]
        qd = d["qd"]
        gz = d["raw_gyro"][:, 2]
        tm = d["tau_meas"]
        # Differential wheel speed: (v_R - v_L) = r * (qd_rw - qd_lw) = W_eff * gyro_z
        # Check sign convention first!
        dv = WHEEL_R * (qd[:, 5] - qd[:, 4])
        msk = np.abs(gz) > 1.0
        sign_check = float(np.sign(np.median(dv[msk] / gz[msk])))
        w_eff = float(np.median(np.abs(dv[msk]) / np.abs(gz[msk])))
        # Yaw torque applied by wheels: tau_yaw = (W_eff / (2*r)) * (tau_R - tau_L) * sign_check
        dt_s = np.median(np.diff(d["t_s"]))
        gz_dot = np.gradient(gz, dt_s)
        fin = np.isfinite(tm[:, 4]) & np.isfinite(tm[:, 5])
        tau_yaw = sign_check * (w_eff / (2.0 * WHEEL_R)) * (tm[:, 5] - tm[:, 4])
        # Fit tau_yaw = I_zz_eff * gz_dot + b_yaw * gz + c_yaw * sign(gz)
        Xy = np.column_stack([gz_dot[fin], gz[fin], np.tanh(gz[fin] / 0.2)])
        cy, _, _, _ = np.linalg.lstsq(Xy, tau_yaw[fin], rcond=None)
        spin_results.append(dict(
            sid=sid, max_gz=float(np.max(np.abs(gz))),
            sign_dv_over_gz=sign_check,
            w_eff_m=round(w_eff, 4), nom_track_m=0.4376, track_ratio=round(w_eff / 0.4376, 4),
            I_zz_eff=round(float(cy[0]), 4), b_yaw_scrub=round(float(cy[1]), 4), c_yaw_coulomb=round(float(cy[2]), 4),
            mean_pitch_deg=float(np.mean(d["raw_pitch_deg"])),
            max_roll_deg=float(np.max(np.abs(d["raw_roll_deg"]))),
        ))
        print(f"  {sid:34s} max_wz={np.max(np.abs(gz)):.2f} rad/s | W_eff={w_eff:.4f} m ({w_eff/0.4376:.3f}x nom 0.4376m) | I_zz={cy[0]:.3f} b_yaw={cy[1]:.3f} c_yaw={cy[2]:.3f} N·m")
    report["spin_top"] = spin_results

    # =========================================================================
    # 5. SENSOR FILTERING (gyro LPF alpha), NOISE FLOORS & LOOP TIMING
    # =========================================================================
    print("\n=== 5. SENSOR LPF, NOISE & LOOP TIMING SYSID ===")
    lpf_alphas = []
    act_ages_all = []
    gyro_noise_stds = []
    pitch_noise_stds = []
    for sid, (row, d) in sessions.items():
        g = d["gyro"]; rg = d["raw_gyro"]
        # Check if gyro != raw_gyro (filtered!)
        diff = np.linalg.norm(g[:, :2] - rg[:, :2], axis=1)
        if np.median(diff) > 1e-4:
            # Fit g[t] = (1-a)*g[t-1] + a*rg[t] => g[t]-g[t-1] = a*(rg[t]-g[t-1])
            num = np.sum((g[1:, :2] - g[:-1, :2]) * (rg[1:, :2] - g[:-1, :2]))
            den = np.sum((rg[1:, :2] - g[:-1, :2]) ** 2)
            a_hat = float(num / max(1e-9, den))
            lpf_alphas.append((sid, round(a_hat, 4)))
        if row["tags"] == "BALANCE":
            # High-frequency noise estimate via second difference / sqrt(6)
            ddg = np.diff(rg, n=2, axis=0) / math.sqrt(6.0)
            gyro_noise_stds.append(np.std(ddg, axis=0))
            ddp = np.diff(np.radians(d["raw_pitch_deg"]), n=2) / math.sqrt(6.0)
            pitch_noise_stds.append(float(np.std(ddp)))
        if float(row["standup_pct"]) == 0.0:
            act_ages_all.append(d["act_age_ms"])
    ages = np.concatenate(act_ages_all)
    print(f"  Identified gyro[0:2] LPF alphas (recent NX runs): {lpf_alphas}")
    print(f"  Real act_age_ms across all E0 sessions: p10={np.percentile(ages,10):.2f} p50={np.percentile(ages,50):.2f} p90={np.percentile(ages,90):.2f} p99={np.percentile(ages,99):.2f} max={np.max(ages):.2f} ms")
    if gyro_noise_stds:
        print(f"  High-freq raw_gyro noise std (rad/s): {np.round(np.mean(gyro_noise_stds, axis=0), 4)}, pitch noise std: {np.mean(pitch_noise_stds):.5f} rad")
    report["sensors_timing"] = dict(
        gyro_lpf_alphas=lpf_alphas,
        act_age_ms_percentiles=dict(
            p10=float(np.percentile(ages, 10)), p50=float(np.percentile(ages, 50)),
            p90=float(np.percentile(ages, 90)), p99=float(np.percentile(ages, 99)),
            max=float(np.max(ages)),
        ),
        raw_gyro_hf_noise_rad_s=np.mean(gyro_noise_stds, axis=0).tolist() if gyro_noise_stds else None,
        raw_pitch_hf_noise_rad=float(np.mean(pitch_noise_stds)) if pitch_noise_stds else None,
    )

    # =========================================================================
    # 6. HIGH-SPEED RUNAWAY & OVERSPEED FORENSICS (1796314626059573249_r1 & 1796311458533463489_r1)
    # =========================================================================
    print("\n=== 6. HIGH-SPEED SPRINT & OVERSPEED TRIP FORENSICS ===")
    for sid in ["actuator-1796314626059573249_r1", "actuator-1796311458533463489_r1"]:
        row, d = sessions[sid]
        t = d["t_s"]; cmd = d["command"]; v = d["v_odom_mps"]
        p = d["raw_pitch_deg"]; obs_p = np.degrees(np.arcsin(np.clip(-d["obs_gravity"][:, 0], -1, 1)))
        pt = d["pitch_trim_deg"]; tc = d["tau_cmd"]; tm = d["tau_meas"]; act = d["action"]; q = wrap_leg_q(d["q"])
        print(f"  --- {sid} ({row['reason']}) ---")
        # Print 12 evenly spaced timeline snapshots over the last 3.5s
        idxs = np.linspace(0, len(t) - 1, 13, dtype=int)
        snaps = []
        for idx in idxs:
            s_dict = dict(
                t=round(float(t[idx]), 2), cmd_vx=round(float(cmd[idx, 0]), 2),
                v_odom=round(float(v[idx]), 2), raw_pitch=round(float(p[idx]), 1),
                obs_pitch=round(float(obs_p[idx]), 1), trim=round(float(pt[idx]), 1),
                act_w=round(float(0.5 * (act[idx, 4] + act[idx, 5])), 2),
                tc_w=round(float(0.5 * (tc[idx, 4] + tc[idx, 5])), 2),
                tm_w=round(float(np.nanmean(tm[idx, 4:6])), 2),
                q_lf=round(float(q[idx, 0]), 2), q_lr=round(float(q[idx, 1]), 2),
            )
            snaps.append(s_dict)
            print(f"    t={s_dict['t']:4.2f}s cmd_vx={s_dict['cmd_vx']:+5.2f} v={s_dict['v_odom']:+5.2f}m/s raw_p={s_dict['raw_pitch']:+5.1f}deg obs_p={s_dict['obs_pitch']:+5.1f}deg trim={s_dict['trim']:+4.1f} a_w={s_dict['act_w']:+5.2f} tc_w={s_dict['tc_w']:+5.2f} tm_w={s_dict['tm_w']:+5.2f}")
        report["failure_forensics"][sid] = snaps

    out_path = OUT_DIR / "REAL2SIM_SYSID_REPORT.json"
    out_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\nSaved full SysID report to {out_path}")


if __name__ == "__main__":
    analyze_all()
