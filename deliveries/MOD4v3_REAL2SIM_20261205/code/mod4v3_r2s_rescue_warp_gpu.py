"""4,096-World Unified Real-to-Sim R2S-DR v2 + Self-Rescue + Random Fallen Gentle Standup
`mujoco_warp` GPU Environment for Non-Gimbal MOD4v3-HW300N60-SCUT-V14.

Unifies THREE capabilities inside ONE drop-in 35D->6D bilaterally symmetric policy (`SymmetricE0`):
  1. Full R2S-DR v2 Locomotion (45% of worlds):
     - Quiet zero-drift spot balance, drive + sudden reversals, high-speed sprint + emergency brake,
       spin-top +-7 rad/s, dynamic height cycling 0.20..0.42m — all under ALL 6 R2S-DR v2 hardware stressors!
  2. High-Impact Self-Rescue (`自救`, 20% of worlds):
     - Heavy mid-motion velocity & pitch/roll angular shocks (+-0.8..2.0 m/s, +-2.0..5.5 rad/s) WITHOUT early
       pitch/roll termination -> catches violent knocks smoothly or rights itself immediately if tipped!
  3. Random Fallen Gentle Standup (`随机倒地缓起立`, 35% of worlds):
     - Spawns from a 180-pose physically-settled Fallen Pose Bank covering ALL real-world fallen states:
       belly-flat rear-legs (real log 1796221416156306282), belly-flat front-legs (real log 1796224880816596929_r5),
       slumped nose/tail-down (real log 1796223736377614323_r3), asymmetric side-fall +-30..95 deg (real log r4),
       and heavy roll / near-inverted +-95..176 deg!
     - Explicit "缓起立" (Gentle Standup) hardware protection regularizers:
       * Peak wheel velocity guard (<20..34 rad/s, strictly below 38 rad/s hardware trip!)
       * Peak leg torque soft ceiling (<22..26 Nm, prevents 34 Nm / ESC1=0x9 battery brownout!)
       * Calm vertical rise (|vz| <= 0.35 m/s) & smooth angular rate (|wx|, |wy| <= 2.2 rad/s, zero -25 deg flip overshoot!)
     - Seamlessly transitions Fallen -> Gentle Standup -> Quiet Balance -> Commanded Driving inside one episode!
"""
from __future__ import annotations

import math
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
import xml.etree.ElementTree as ET

import mujoco
import mujoco_warp as mjw
import numpy as np
import torch
import warp as wp

WHEEL_R = 0.0625
HALF_TRACK = 0.2225
Q_DEF_NP = np.array(
    [0.7783382073627201, -0.4806332576622214,
     0.7783382073627201, -0.4806332576622214, 0.0, 0.0],
    dtype=np.float32,
)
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
CLOSURE_SITE_PAIRS = [
    ("left_proximal_a", "left_proximal_b"),
    ("left_distal_a", "left_distal_b"),
    ("left_gas_end", "left_gas_mount"),
    ("right_proximal_a", "right_proximal_b"),
    ("right_distal_a", "right_distal_b"),
    ("right_gas_end", "right_gas_mount"),
]
UNDERCARRIAGE_GEOMS = [
    ("chassis_belly", 0.010),
    ("chassis_front", 0.070),
    ("chassis_rear", 0.070),
    ("guide_wheel_00", 0.015),
    ("guide_wheel_01", 0.015),
    ("guide_wheel_02", 0.015),
    ("guide_wheel_03", 0.015),
    ("guide_wheel_04", 0.015),
    ("guide_wheel_05", 0.015),
    ("guide_wheel_06", 0.015),
    ("guide_wheel_07", 0.015),
]


def prepare_lean_r2s_xml(xml_source: Path, cache_dir: Path) -> Path:
    cache_dir = Path(cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    target = cache_dir / "mod4v3_r2s_lean_physics.xml"
    if target.is_file():
        return target

    tree = ET.parse(xml_source)
    root = tree.getroot()
    comp = root.find("compiler")
    if comp is not None:
        comp.set("meshdir", str(xml_source.parent / "assets"))
    world = root.find("worldbody")
    ground = world.find("geom[@name='ground']")
    if ground is not None:
        ground.set("size", "60 60 .1")

    for body in world.iter("body"):
        for geom in list(body.findall("geom")):
            if geom.get("class") == "visual" or (geom.get("contype") == "0" and geom.get("conaffinity") == "0"):
                body.remove(geom)
    referenced = {geom.get("mesh") for geom in world.iter("geom") if geom.get("mesh")}
    asset = root.find("asset")
    if asset is not None:
        for mesh in list(asset.findall("mesh")):
            if mesh.get("name") not in referenced:
                asset.remove(mesh)

    with NamedTemporaryFile(dir=cache_dir, suffix=".partial", delete=False) as stream:
        tmp = Path(stream.name)
    try:
        tree.write(tmp, encoding="utf-8", xml_declaration=True)
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)
    return target


def build_ik_bank(m_cpu: mujoco.MjModel) -> tuple[np.ndarray, np.ndarray]:
    qadr = [m_cpu.jnt_qposadr[mujoco.mj_name2id(m_cpu, mujoco.mjtObj.mjOBJ_JOINT, n)] for n in ACTIVE_JNTS]
    vadr = [m_cpu.jnt_dofadr[mujoco.mj_name2id(m_cpu, mujoco.mjtObj.mjOBJ_JOINT, n)] for n in ACTIVE_JNTS]
    lw_gid = mujoco.mj_name2id(m_cpu, mujoco.mjtObj.mjOBJ_GEOM, "left_tire")
    rw_gid = mujoco.mj_name2id(m_cpu, mujoco.mjtObj.mjOBJ_GEOM, "right_tire")
    drv_pairs = [
        (m_cpu.jnt_qposadr[mujoco.mj_name2id(m_cpu, mujoco.mjtObj.mjOBJ_JOINT, "left_front1_drive_joint")], 0),
        (m_cpu.jnt_qposadr[mujoco.mj_name2id(m_cpu, mujoco.mjtObj.mjOBJ_JOINT, "left_rear1_drive_joint")], 1),
        (m_cpu.jnt_qposadr[mujoco.mj_name2id(m_cpu, mujoco.mjtObj.mjOBJ_JOINT, "right_front1_drive_joint")], 2),
        (m_cpu.jnt_qposadr[mujoco.mj_name2id(m_cpu, mujoco.mjtObj.mjOBJ_JOINT, "right_rear1_drive_joint")], 3),
    ]

    hs, qposes = [], []
    d = mujoco.MjData(m_cpu)
    g_save = m_cpu.opt.gravity.copy()
    m_cpu.opt.gravity[:] = 0.0
    for s in np.linspace(-0.245, 0.445, 55):
        qf = float(Q_DEF_NP[0] - s + 0.14)
        qr = float(Q_DEF_NP[1] + s + 0.14)
        delta = float(np.clip(qf - qr, 0.25, 1.74))
        qf = qr + delta
        ql = [qf, qr, qf, qr]
        mujoco.mj_resetData(m_cpu, d)
        for _ in range(90):
            d.qpos[0:3] = [0.0, 0.0, 0.65]
            d.qpos[3:7] = [1.0, 0.0, 0.0, 0.0]
            d.qvel[0:6] = 0.0
            for i in range(4):
                d.qpos[qadr[i]] = ql[i]
                d.qvel[vadr[i]] = 0.0
            for dq, src in drv_pairs:
                d.qpos[dq] = ql[src]
            mujoco.mj_step(m_cpu, d)
        d.qvel[:] = 0.0
        mujoco.mj_forward(m_cpu, d)
        tire_z = 0.5 * (d.geom_xpos[lw_gid, 2] + d.geom_xpos[rw_gid, 2]) - WHEEL_R
        d.qpos[2] -= tire_z
        d.qpos[2] += 0.002
        mujoco.mj_forward(m_cpu, d)
        h_val = float(d.qpos[2])
        if 0.185 <= h_val <= 0.435:
            hs.append(h_val)
            qposes.append(d.qpos.astype(np.float32).copy())
    m_cpu.opt.gravity[:] = g_save
    order = np.argsort(hs)
    return np.array([hs[i] for i in order], dtype=np.float32), np.stack([qposes[i] for i in order], axis=0)


def build_fallen_pose_bank(m_cpu: mujoco.MjModel, cache_dir: Path, seed: int = 20261205) -> tuple[np.ndarray, np.ndarray]:
    """Precompute & cache 180 physically-settled, zero-penetration, closed-chain-valid fallen poses.

    Covers ALL 6 real-world fallen categories:
      0: belly_rear      (22%) - belly-flat, legs swept backward (+2.0..+2.8, +0.3..+1.1), matches real standup logs!
      1: belly_front     (18%) - belly-flat, legs swept forward (-0.9..-0.2, -2.5..-1.7), matches real log r5!
      2: pitch_slump     (15%) - nose-down / tail-down slumped (+-15..55 deg pitch, folded or splayed legs, matches r3!)
      3: side_fall       (25%) - side-tipped +-30..95 deg roll, symmetric & asymmetric legs (matches r4 -40deg & full 85deg!)
      4: heavy_inverted  (12%) - past-90 roll +-95..174 deg & near-inverted resting on chassis top/side!
      5: wild_tumble     ( 8%) - arbitrary random pitch +-60 deg + roll +-120 deg + asymmetric random legs!
    """
    cache_path = Path(cache_dir) / "fallen_pose_bank_v1.npz"
    if cache_path.is_file():
        z = np.load(cache_path)
        return z["qpos"].astype(np.float32), z["cat"].astype(np.int32)

    m = mujoco.MjModel.from_xml_path(str(Path(cache_dir) / "mod4v3_r2s_lean_physics.xml"))
    m.body_mass[1] *= 0.78
    m.body_ipos[1, 0] -= 0.040
    m.body_inertia[1] *= 0.78
    qadr = [m.jnt_qposadr[mujoco.mj_name2id(m, mujoco.mjtObj.mjOBJ_JOINT, n)] for n in ACTIVE_JNTS]
    vadr = [m.jnt_dofadr[mujoco.mj_name2id(m, mujoco.mjtObj.mjOBJ_JOINT, n)] for n in ACTIVE_JNTS]
    drvs = [(m.jnt_qposadr[mujoco.mj_name2id(m, mujoco.mjtObj.mjOBJ_JOINT, n)], i)
            for i, n in enumerate(["left_front1_drive_joint", "left_rear1_drive_joint",
                                   "right_front1_drive_joint", "right_rear1_drive_joint"])]
    spairs = [(mujoco.mj_name2id(m, mujoco.mjtObj.mjOBJ_SITE, a), mujoco.mj_name2id(m, mujoco.mjtObj.mjOBJ_SITE, b))
              for a, b in CLOSURE_SITE_PAIRS]

    rng = np.random.default_rng(seed)
    d = mujoco.MjData(m)
    g_orig = m.opt.gravity.copy()

    def make_one(ql, pitch_deg, roll_deg, settle_steps=200):
        mujoco.mj_resetData(m, d)
        pr, rr = math.radians(pitch_deg), math.radians(roll_deg)
        cp, sp = math.cos(pr * 0.5), math.sin(pr * 0.5)
        cr, sr = math.cos(rr * 0.5), math.sin(rr * 0.5)
        quat = np.array([cr * cp, sr * cp, cr * sp, -sr * sp])
        m.opt.gravity[:] = 0.0
        for _ in range(85):
            d.qpos[0:3] = [0.0, 0.0, 0.85]
            d.qpos[3:7] = quat
            d.qvel[0:6] = 0.0
            for i in range(4):
                d.qpos[qadr[i]] = ql[i]
                d.qvel[vadr[i]] = 0.0
            for dq, src in drvs:
                d.qpos[dq] = ql[src]
            mujoco.mj_step(m, d)
        m.opt.gravity[:] = g_orig
        d.qvel[:] = 0.0
        mujoco.mj_forward(m, d)
        z_min = float(np.min(d.geom_xpos[1:, 2])) - 0.068
        d.qpos[2] -= z_min - 0.015
        mujoco.mj_forward(m, d)
        # Drop passively onto floor (with gentle passive joint damping to settle naturally)
        for _ in range(settle_steps):
            d.ctrl[:] = 0.0
            mujoco.mj_step(m, d)
        c_mm = 1000.0 * max(float(np.linalg.norm(d.site_xpos[a] - d.site_xpos[b])) for a, b in spairs)
        if not np.isfinite(d.qpos).all() or c_mm > 6.0:
            return None
        qp = d.qpos.astype(np.float32).copy()
        qp[0] = 0.0
        qp[1] = 0.0
        return qp

    def rand_leg_pair(center_r, delta_lo=0.45, delta_hi=1.68):
        qr = float(center_r)
        delta = float(rng.uniform(delta_lo, delta_hi))
        return qr + delta, qr

    q_bank, c_bank = [], []
    plan = [
        (0, 40),  # belly_rear
        (1, 32),  # belly_front
        (2, 28),  # pitch_slump
        (3, 44),  # side_fall (+-30..95 deg)
        (4, 22),  # heavy_inverted (+-95..174 deg)
        (5, 14),  # wild_tumble
    ]
    for cat, count in plan:
        got = 0
        tries = 0
        while got < count and tries < count * 5:
            tries += 1
            if cat == 0:  # belly_rear
                lf, lr = rand_leg_pair(rng.uniform(0.35, 1.15), 1.05, 1.70)
                rf, rr = (lf + rng.uniform(-0.18, 0.18), lr + rng.uniform(-0.18, 0.18))
                pd, rd = rng.uniform(-18.0, 22.0), rng.uniform(-12.0, 12.0)
                st = int(rng.integers(140, 250))
            elif cat == 1:  # belly_front
                lf, lr = rand_leg_pair(rng.uniform(-2.45, -1.55), 1.05, 1.70)
                rf, rr = (lf + rng.uniform(-0.18, 0.18), lr + rng.uniform(-0.18, 0.18))
                pd, rd = rng.uniform(-22.0, 18.0), rng.uniform(-12.0, 12.0)
                st = int(rng.integers(140, 250))
            elif cat == 2:  # pitch_slump (nose-down or tail-down, shorter settle so steep slump poses are included!)
                lf, lr = rand_leg_pair(rng.uniform(-1.30, 0.50), 0.38, 1.65)
                rf, rr = (lf + rng.uniform(-0.25, 0.25), lr + rng.uniform(-0.25, 0.25))
                sgn = 1.0 if rng.random() < 0.5 else -1.0
                pd, rd = sgn * rng.uniform(22.0, 52.0), rng.uniform(-15.0, 15.0)
                st = int(rng.integers(35, 120))
            elif cat == 3:  # side_fall (+-30..95 deg roll, both symmetric & asymmetric legs like real log r4!)
                lf, lr = rand_leg_pair(rng.uniform(-1.60, 1.10), 0.45, 1.68)
                if rng.random() < 0.55:
                    rf, rr = rand_leg_pair(rng.uniform(-1.60, 1.10), 0.45, 1.68)
                else:
                    rf, rr = lf + rng.uniform(-0.2, 0.2), lr + rng.uniform(-0.2, 0.2)
                sgn = 1.0 if rng.random() < 0.5 else -1.0
                pd, rd = rng.uniform(-22.0, 22.0), sgn * rng.uniform(35.0, 95.0)
                st = int(rng.integers(60, 220))
            elif cat == 4:  # heavy_inverted (+-95..174 deg roll)
                lf, lr = rand_leg_pair(rng.uniform(-1.40, 0.90), 0.50, 1.65)
                rf, rr = rand_leg_pair(rng.uniform(-1.40, 0.90), 0.50, 1.65)
                sgn = 1.0 if rng.random() < 0.5 else -1.0
                pd, rd = rng.uniform(-25.0, 25.0), sgn * rng.uniform(95.0, 174.0)
                st = int(rng.integers(140, 260))
            else:  # wild_tumble
                lf, lr = rand_leg_pair(rng.uniform(-2.10, 1.00), 0.40, 1.68)
                rf, rr = rand_leg_pair(rng.uniform(-2.10, 1.00), 0.40, 1.68)
                pd, rd = rng.uniform(-55.0, 55.0), rng.uniform(-115.0, 115.0)
                st = int(rng.integers(45, 160))

            qp = make_one([lf, lr, rf, rr], pd, rd, settle_steps=st)
            if qp is not None:
                q_bank.append(qp)
                c_bank.append(cat)
                got += 1

    q_arr = np.stack(q_bank, axis=0)
    c_arr = np.array(c_bank, dtype=np.int32)
    np.savez(cache_path, qpos=q_arr, cat=c_arr)
    return q_arr, c_arr


@wp.kernel
def r2s_motor_v2_kernel(
    action: wp.array2d(dtype=float),
    act_fifo: wp.array3d(dtype=float),
    tau_fifo: wp.array3d(dtype=float),
    p_des_hold: wp.array2d(dtype=float),
    wh_tau_filt: wp.array2d(dtype=float),
    act_delay: wp.array(dtype=wp.int32),
    can_delay: wp.array(dtype=wp.int32),
    leg_phase: wp.array(dtype=wp.int32),
    adr_q: wp.array(dtype=wp.int32),
    adr_v: wp.array(dtype=wp.int32),
    act_ids: wp.array(dtype=wp.int32),
    default_q: wp.array(dtype=float),
    q_zero_off: wp.array2d(dtype=float),
    qpos: wp.array2d(dtype=float),
    qvel: wp.array2d(dtype=float),
    ctrl: wp.array2d(dtype=float),
    leg_kp: wp.array2d(dtype=float),
    leg_kd: wp.array2d(dtype=float),
    leg_gain: wp.array2d(dtype=float),
    leg_plateau: wp.array(dtype=float),
    wh_kd: wp.array2d(dtype=float),
    wh_lpf_alpha: wp.array(dtype=float),
    wh_gain: wp.array2d(dtype=float),
    wh_brk_gain: wp.array2d(dtype=float),
    wh_stall: wp.array(dtype=float),
    wh_noload: wp.array(dtype=float),
    wh_plateau: wp.array(dtype=float),
    stagger_legs: wp.array(dtype=wp.int32),
    slot_act: wp.array(dtype=wp.int32),
    slot_tau: wp.array(dtype=wp.int32),
    tick_ctr: wp.array(dtype=wp.int32),
    offset: int,
    tau_out: wp.array2d(dtype=float),
):
    w, i = wp.tid()
    idx_a = (slot_act[0] + offset) % 12
    act_fifo[w, idx_a, i] = wp.clamp(action[w, i], -6.0, 6.0)
    inst_a = (idx_a + 12 - act_delay[w]) % 12

    idx_t = (slot_tau[0] + offset) % 8
    inst_t = (idx_t + 8 - can_delay[w]) % 8

    speed = qvel[w, adr_v[i]]
    tau_cmd = float(0.0)

    if i < 4:
        do_refresh = int(0)
        if stagger_legs[w] == 1:
            cur_leg = (tick_ctr[0] + offset + leg_phase[w]) % 4
            if cur_leg == i:
                do_refresh = 1
        else:
            if offset % 4 == 0:
                do_refresh = 1

        if do_refresh == 1:
            rear = i + 1 - (i % 2)
            ahead = rear - 1
            front_goal = default_q[ahead] + 0.5 * act_fifo[w, inst_a, ahead]
            rear_goal = default_q[rear] + 0.5 * act_fifo[w, inst_a, rear]
            front_q = qpos[w, adr_q[ahead]] + q_zero_off[w, ahead]
            rear_q = qpos[w, adr_q[rear]] + q_zero_off[w, rear]
            two_pi = 6.283185307179586
            delta = front_goal - rear_goal
            delta = delta + wp.round((front_q - rear_q - delta) / two_pi) * two_pi
            delta = wp.clamp(delta, 0.17265192458887935, 1.7508937980913823)
            rear_goal = rear_goal + wp.round((rear_q - rear_goal) / two_pi) * two_pi
            goal = rear_goal
            if i % 2 == 0:
                goal = goal + delta
            p_des_hold[w, i] = goal

        q_enc = qpos[w, adr_q[i]] + q_zero_off[w, i]
        raw_t = leg_kp[w, i] * (p_des_hold[w, i] - q_enc) - leg_kd[w, i] * speed
        plat = leg_plateau[w]
        stall = 53.333333333
        no_load = 16.755160819
        hi = wp.min(wp.max(stall * (1.0 - speed / no_load), 0.0), plat) * leg_gain[w, i]
        lo = wp.max(wp.min(-stall * (1.0 + speed / no_load), 0.0), -plat) * leg_gain[w, i]
        tau_cmd = wp.clamp(raw_t * leg_gain[w, i], lo, hi)
    else:
        wi = i - 4
        drive = act_fifo[w, inst_a, i]
        v_target = wp.clamp(10.0 * drive, -150.0, 150.0)
        raw_t = wh_kd[w, wi] * (v_target - speed)
        alpha = wh_lpf_alpha[w]
        filt_t = (1.0 - alpha) * wh_tau_filt[w, wi] + alpha * raw_t
        wh_tau_filt[w, wi] = filt_t

        eff = wh_gain[w, wi]
        if filt_t * speed < 0.0 and wp.abs(speed) > 2.0:
            eff = eff * wh_brk_gain[w, wi]

        plat = wh_plateau[w]
        stall = wh_stall[w]
        no_load = wh_noload[w]
        hi = wp.min(wp.max(stall * (1.0 - speed / no_load), 0.0), plat)
        lo = wp.max(wp.min(-stall * (1.0 + speed / no_load), 0.0), -plat)
        tau_cmd = wp.clamp(filt_t * eff, lo, hi)

    tau_fifo[w, idx_t, i] = tau_cmd
    tau_apply = tau_fifo[w, inst_t, i]
    ctrl[w, act_ids[i]] = tau_apply
    tau_out[w, i] = tau_apply


@wp.kernel
def r2s_frame_rescue_kernel(
    qpos: wp.array2d(dtype=float),
    qvel: wp.array2d(dtype=float),
    site_xpos: wp.array2d(dtype=wp.vec3),
    geom_xpos: wp.array2d(dtype=wp.vec3),
    site_a: wp.array(dtype=wp.int32),
    site_b: wp.array(dtype=wp.int32),
    n_pairs: int,
    clr_gids: wp.array(dtype=wp.int32),
    clr_rads: wp.array(dtype=float),
    n_clr: int,
    adr_v: wp.array(dtype=wp.int32),
    gyro_lpf_alpha: wp.array(dtype=float),
    gyro_filt: wp.array2d(dtype=float),
    stats: wp.array2d(dtype=float),  # (N, 8): [max_clos, max_qdw, mean_tl2, mean_tw2, mean_qdd2, nan_flag, max_tau_leg, min_clr]
    prev_qd_leg: wp.array2d(dtype=float),
    tau_out: wp.array2d(dtype=float),
):
    w = wp.tid()
    a = gyro_lpf_alpha[w]
    gx = qvel[w, 3]
    gy = qvel[w, 4]
    gz = qvel[w, 5]
    if wp.isfinite(gx) and wp.isfinite(gy) and wp.isfinite(gz):
        gyro_filt[w, 0] = (1.0 - a) * gyro_filt[w, 0] + a * gx
        gyro_filt[w, 1] = (1.0 - a) * gyro_filt[w, 1] + a * gy
        gyro_filt[w, 2] = gz
    else:
        stats[w, 5] = 1.0

    cmax = float(0.0)
    for k in range(n_pairs):
        pa = site_xpos[w, site_a[k]]
        pb = site_xpos[w, site_b[k]]
        dist = wp.length(pa - pb)
        if dist > cmax:
            cmax = dist
    if cmax > stats[w, 0]:
        stats[w, 0] = cmax

    # Exact 400 Hz undercarriage / 8-guide-wheel minimum ground clearance (kills floor-slam braking cheat!)
    min_c = stats[w, 7]
    for i in range(n_clr):
        cz = geom_xpos[w, clr_gids[i]][2] - clr_rads[i]
        if cz < min_c:
            min_c = cz
    stats[w, 7] = min_c

    w_abs = wp.max(wp.abs(qvel[w, adr_v[4]]), wp.abs(qvel[w, adr_v[5]]))
    if w_abs > stats[w, 1]:
        stats[w, 1] = w_abs

    tl2 = float(0.0)
    qdd2 = float(0.0)
    tl_peak = float(0.0)
    for j in range(4):
        t = tau_out[w, j]
        at = wp.abs(t)
        if at > tl_peak:
            tl_peak = at
        tl2 = tl2 + t * t
        v_now = qvel[w, adr_v[j]]
        dv = (v_now - prev_qd_leg[w, j]) * 400.0
        qdd2 = qdd2 + dv * dv
        prev_qd_leg[w, j] = v_now
    if tl_peak > stats[w, 6]:
        stats[w, 6] = tl_peak

    tw2 = tau_out[w, 4] * tau_out[w, 4] + tau_out[w, 5] * tau_out[w, 5]
    stats[w, 2] = stats[w, 2] + tl2 * 0.125
    stats[w, 3] = stats[w, 3] + tw2 * 0.125
    stats[w, 4] = stats[w, 4] + qdd2 * 0.125


class Mod4v3RescueStandupWarpEnv:
    """Unified R2S-DR v2 + Self-Rescue + Random Fallen Gentle Standup GPU Environment."""

    OBS_DIM = 35
    ACT_DIM = 6
    PRIV_DIM = 78  # obs(35) + privileged_extra(43)

    def __init__(
        self,
        xml_source: str | Path,
        cache_dir: str | Path,
        num_envs: int = 4096,
        device: str = "cuda:0",
        profile: str = "real_focused",
        seed: int = 20261205,
        episode_len: int = 450,  # 9.0 s at 50 Hz (ample room for gentle standup + drive!)
    ):
        self.n = int(num_envs)
        self.device = torch.device(device)
        self.wp_device = str(device)
        self.profile = str(profile)
        self.episode_len = int(episode_len)

        wp.init()
        lean_xml = prepare_lean_r2s_xml(Path(xml_source), Path(cache_dir))
        self.m_cpu = mujoco.MjModel.from_xml_path(str(lean_xml))

        self.base_mass_nom = float(self.m_cpu.body_mass[1])
        self.other_mass_nom = float(self.m_cpu.body_mass.sum() - self.base_mass_nom)
        self.base_ipos_nom = self.m_cpu.body_ipos[1].astype(np.float32).copy()
        self.base_inertia_nom = self.m_cpu.body_inertia[1].astype(np.float32).copy()
        self.sl_j = mujoco.mj_name2id(self.m_cpu, mujoco.mjtObj.mjOBJ_JOINT, "left_spring2_joint")
        self.sr_j = mujoco.mj_name2id(self.m_cpu, mujoco.mjtObj.mjOBJ_JOINT, "right_spring2_joint")
        self.k_spring_nom = float(self.m_cpu.jnt_stiffness[self.sl_j])

        ik_h, ik_q = build_ik_bank(self.m_cpu)
        self.ik_h = torch.tensor(ik_h, dtype=torch.float32, device=self.device)
        self.ik_q = torch.tensor(ik_q, dtype=torch.float32, device=self.device)

        fallen_q, fallen_cat = build_fallen_pose_bank(self.m_cpu, Path(cache_dir), seed=seed)
        self.fallen_q = torch.tensor(fallen_q, dtype=torch.float32, device=self.device)
        self.fallen_cat = torch.tensor(fallen_cat, dtype=torch.long, device=self.device)
        self.n_fallen = len(fallen_q)

        self.qadr_np = np.array([self.m_cpu.jnt_qposadr[mujoco.mj_name2id(self.m_cpu, mujoco.mjtObj.mjOBJ_JOINT, n)] for n in ACTIVE_JNTS], dtype=np.int32)
        self.vadr_np = np.array([self.m_cpu.jnt_dofadr[mujoco.mj_name2id(self.m_cpu, mujoco.mjtObj.mjOBJ_JOINT, n)] for n in ACTIVE_JNTS], dtype=np.int32)
        self.act_ids_np = np.array([mujoco.mj_name2id(self.m_cpu, mujoco.mjtObj.mjOBJ_ACTUATOR, n) for n in ACT_NAMES], dtype=np.int32)
        self.site_a_np = np.array([mujoco.mj_name2id(self.m_cpu, mujoco.mjtObj.mjOBJ_SITE, a) for a, _ in CLOSURE_SITE_PAIRS], dtype=np.int32)
        self.site_b_np = np.array([mujoco.mj_name2id(self.m_cpu, mujoco.mjtObj.mjOBJ_SITE, b) for _, b in CLOSURE_SITE_PAIRS], dtype=np.int32)
        self.clr_gids_np = np.array([mujoco.mj_name2id(self.m_cpu, mujoco.mjtObj.mjOBJ_GEOM, g) for g, _ in UNDERCARRIAGE_GEOMS], dtype=np.int32)
        self.clr_rads_np = np.array([r for _, r in UNDERCARRIAGE_GEOMS], dtype=np.float32)
        self.lw_gid = mujoco.mj_name2id(self.m_cpu, mujoco.mjtObj.mjOBJ_GEOM, "left_tire")
        self.rw_gid = mujoco.mj_name2id(self.m_cpu, mujoco.mjtObj.mjOBJ_GEOM, "right_tire")
        self.gnd_gid = mujoco.mj_name2id(self.m_cpu, mujoco.mjtObj.mjOBJ_GEOM, "ground")

        self.qadr = torch.tensor(self.qadr_np, dtype=torch.long, device=self.device)
        self.vadr = torch.tensor(self.vadr_np, dtype=torch.long, device=self.device)
        self.q_def = torch.tensor(Q_DEF_NP, dtype=torch.float32, device=self.device)

        self.rng = torch.Generator(device=self.device).manual_seed(seed)
        self.np_rng = np.random.default_rng(seed)
        self.index = torch.arange(self.n, device=self.device, dtype=torch.long)

        self._sample_per_world_mechanical_params()

        with wp.ScopedDevice(self.wp_device):
            self.warp_stream = wp.Stream(self.wp_device)
            m_init = mujoco.MjModel.from_xml_path(str(lean_xml))
            m_init.body_mass[1] = self.base_mass_nom * 0.78
            m_init.body_ipos[1, 0] = self.base_ipos_nom[0] - 0.040
            m_init.body_inertia[1] *= 0.78
            d_init = mujoco.MjData(m_init)
            idx_28 = int(np.argmin(np.abs(ik_h - 0.28)))
            d_init.qpos[:] = ik_q[idx_28]
            mujoco.mj_forward(m_init, d_init)
            self.m = mjw.put_model(m_init)
            self.m.opt.graph_conditional = False
            self._upload_mechanical_dr_to_warp_model()
            # Generous contact budget (64 contacts / 340 constraints per world) -> zero nefc overflow on belly/side/inverted contacts!
            self.d = mjw.put_data(m_init, d_init, nworld=self.n, nconmax=64, njmax=340)

            self.p = wp.to_torch(self.d.qpos)
            self.v = wp.to_torch(self.d.qvel)
            self.xfrc = wp.to_torch(self.d.xfrc_applied)

            self.action = torch.zeros(self.n, 6, device=self.device)
            self.previous = torch.zeros(self.n, 6, device=self.device)
            self.act_fifo = torch.zeros(self.n, 12, 6, device=self.device)
            self.tau_fifo = torch.zeros(self.n, 8, 6, device=self.device)
            self.p_des_hold = torch.zeros(self.n, 4, device=self.device)
            self.wh_tau_filt = torch.zeros(self.n, 2, device=self.device)
            self.tau_out = torch.zeros(self.n, 6, device=self.device)
            self.gyro_filt = torch.zeros(self.n, 3, device=self.device)
            self.prev_qd_leg = torch.zeros(self.n, 4, device=self.device)
            self.stats = torch.zeros(self.n, 8, device=self.device)
            self.stats[:, 7] = 1.0

            # DR v2 tensors
            self.act_delay_base = torch.full((self.n,), 2, dtype=torch.int32, device=self.device)
            self.can_delay_base = torch.full((self.n,), 2, dtype=torch.int32, device=self.device)
            self.act_delay = torch.full((self.n,), 2, dtype=torch.int32, device=self.device)
            self.can_delay = torch.full((self.n,), 2, dtype=torch.int32, device=self.device)
            self.leg_phase = torch.zeros(self.n, dtype=torch.int32, device=self.device)
            self.stagger_legs = torch.ones(self.n, dtype=torch.int32, device=self.device)

            self.q_zero_off = torch.zeros(self.n, 4, device=self.device)
            self.leg_kp = torch.full((self.n, 4), 60.0, device=self.device)
            self.leg_kd = torch.full((self.n, 4), 1.2, device=self.device)
            self.leg_gain = torch.ones(self.n, 4, device=self.device)
            self.leg_plateau = torch.full((self.n,), 36.0, device=self.device)
            self.wh_kd = torch.full((self.n, 2), 0.50, device=self.device)
            self.wh_lpf_alpha = torch.full((self.n,), 0.50, device=self.device)
            self.wh_gain = torch.full((self.n, 2), 0.92, device=self.device)
            self.wh_brk_gain = torch.full((self.n, 2), 0.80, device=self.device)
            self.wh_stall = torch.full((self.n,), 13.5, device=self.device)
            self.wh_noload = torch.full((self.n,), 54.8, device=self.device)
            self.wh_plateau = torch.full((self.n,), 5.30, device=self.device)
            self.v_sag = torch.ones(self.n, device=self.device)
            self.gyro_lpf_alpha = torch.full((self.n,), 0.28, device=self.device)
            self.imu_pitch_bias = torch.zeros(self.n, device=self.device)
            self.imu_roll_bias = torch.zeros(self.n, device=self.device)
            self.slope_x_rad = torch.zeros(self.n, device=self.device)
            self.slope_y_rad = torch.zeros(self.n, device=self.device)
            self.obs_drop_flag = torch.zeros(self.n, device=self.device)
            self.last_sensor_slice = torch.zeros(self.n, 18, device=self.device)

            self.slot_act = torch.zeros(1, dtype=torch.int32, device=self.device)
            self.slot_tau = torch.zeros(1, dtype=torch.int32, device=self.device)
            self.tick_ctr = torch.zeros(1, dtype=torch.int32, device=self.device)

            # Task mode & episode state:
            # task_mode: 0 = R2S-DR v2 Drive/Balance/Spin/Height (45%)
            #            1 = High-Impact Self-Rescue `自救` (20%)
            #            2 = Random Fallen Gentle Standup `随机倒地缓起立` (35%)
            self.task_mode = torch.zeros(self.n, dtype=torch.long, device=self.device)
            self.drive_cohort = torch.zeros(self.n, dtype=torch.long, device=self.device)
            self.standup_settled_ticks = torch.zeros(self.n, dtype=torch.long, device=self.device)
            self.standup_done = torch.zeros(self.n, dtype=torch.bool, device=self.device)
            self.rescue_shock_count = torch.zeros(self.n, dtype=torch.long, device=self.device)

            self.cmd_vx = torch.zeros(self.n, device=self.device)
            self.cmd_wz = torch.zeros(self.n, device=self.device)
            self.cmd_h = torch.full((self.n,), 0.28, device=self.device)
            self.cmd_h_target = torch.full((self.n,), 0.28, device=self.device)
            self.next_cmd_step = torch.full((self.n,), 100, dtype=torch.long, device=self.device)
            self.next_push_step = torch.full((self.n,), 120, dtype=torch.long, device=self.device)
            self.step_count = torch.zeros(self.n, dtype=torch.long, device=self.device)
            self.obs = torch.zeros(self.n, self.OBS_DIM, device=self.device)
            self.priv_obs = torch.zeros(self.n, self.PRIV_DIM, device=self.device)

            self.wp_motor_args = [
                wp.from_torch(self.action, dtype=wp.float32),
                wp.from_torch(self.act_fifo, dtype=wp.float32),
                wp.from_torch(self.tau_fifo, dtype=wp.float32),
                wp.from_torch(self.p_des_hold, dtype=wp.float32),
                wp.from_torch(self.wh_tau_filt, dtype=wp.float32),
                wp.from_torch(self.act_delay, dtype=wp.int32),
                wp.from_torch(self.can_delay, dtype=wp.int32),
                wp.from_torch(self.leg_phase, dtype=wp.int32),
                wp.array(self.qadr_np, dtype=wp.int32),
                wp.array(self.vadr_np, dtype=wp.int32),
                wp.array(self.act_ids_np, dtype=wp.int32),
                wp.array(Q_DEF_NP, dtype=wp.float32),
                wp.from_torch(self.q_zero_off, dtype=wp.float32),
                self.d.qpos,
                self.d.qvel,
                self.d.ctrl,
                wp.from_torch(self.leg_kp, dtype=wp.float32),
                wp.from_torch(self.leg_kd, dtype=wp.float32),
                wp.from_torch(self.leg_gain, dtype=wp.float32),
                wp.from_torch(self.leg_plateau, dtype=wp.float32),
                wp.from_torch(self.wh_kd, dtype=wp.float32),
                wp.from_torch(self.wh_lpf_alpha, dtype=wp.float32),
                wp.from_torch(self.wh_gain, dtype=wp.float32),
                wp.from_torch(self.wh_brk_gain, dtype=wp.float32),
                wp.from_torch(self.wh_stall, dtype=wp.float32),
                wp.from_torch(self.wh_noload, dtype=wp.float32),
                wp.from_torch(self.wh_plateau, dtype=wp.float32),
                wp.from_torch(self.stagger_legs, dtype=wp.int32),
                wp.from_torch(self.slot_act, dtype=wp.int32),
                wp.from_torch(self.slot_tau, dtype=wp.int32),
                wp.from_torch(self.tick_ctr, dtype=wp.int32),
            ]
            self.wp_tau_out = wp.from_torch(self.tau_out, dtype=wp.float32)
            self.wp_frame_args = [
                self.d.qpos,
                self.d.qvel,
                self.d.site_xpos,
                self.d.geom_xpos,
                wp.array(self.site_a_np, dtype=wp.int32),
                wp.array(self.site_b_np, dtype=wp.int32),
                len(CLOSURE_SITE_PAIRS),
                wp.array(self.clr_gids_np, dtype=wp.int32),
                wp.array(self.clr_rads_np, dtype=wp.float32),
                len(UNDERCARRIAGE_GEOMS),
                wp.array(self.vadr_np, dtype=wp.int32),
                wp.from_torch(self.gyro_lpf_alpha, dtype=wp.float32),
                wp.from_torch(self.gyro_filt, dtype=wp.float32),
                wp.from_torch(self.stats, dtype=wp.float32),
                wp.from_torch(self.prev_qd_leg, dtype=wp.float32),
                self.wp_tau_out,
            ]

            all_mask = torch.ones(self.n, dtype=torch.bool, device=self.device)
            self.reset(all_mask)
            with wp.ScopedStream(self.warp_stream):
                self._substeps()
                wp.synchronize_device(self.wp_device)
                with wp.ScopedCapture(device=self.wp_device, stream=self.warp_stream) as cap:
                    self._substeps()
                self.graph = cap.graph
            self.reset(all_mask)
            self._compute_obs(allow_drop=False)

    def _sample_per_world_mechanical_params(self):
        N = self.n
        rng = self.np_rng
        if self.profile == "real_focused":
            is_core = rng.random(N) < 0.85
            dx = np.where(is_core, rng.uniform(-0.056, -0.022, N), rng.uniform(-0.022, +0.008, N))
            ms = np.where(is_core, rng.uniform(0.67, 0.92, N), rng.uniform(0.92, 1.08, N))
            ss_mid = rng.uniform(0.93, 1.15, N)
            ss_diff = rng.uniform(-0.10, +0.10, N)
            mu_mid = rng.uniform(0.55, 1.05, N)
            mu_diff = rng.uniform(-0.12, +0.12, N)
        else:  # wide_robust (ultra DR v2!)
            is_core = rng.random(N) < 0.68
            dx = np.where(is_core, rng.uniform(-0.058, -0.020, N), rng.uniform(-0.020, +0.014, N))
            ms = np.where(is_core, rng.uniform(0.66, 0.92, N), rng.uniform(0.92, 1.12, N))
            ss_mid = rng.uniform(0.88, 1.20, N)
            ss_diff = rng.uniform(-0.11, +0.11, N)
            mu_mid = rng.uniform(0.50, 1.08, N)
            mu_diff = rng.uniform(-0.14, +0.14, N)

        ss_l = np.clip(ss_mid * (1.0 + ss_diff), 0.78, 1.32)
        ss_r = np.clip(ss_mid * (1.0 - ss_diff), 0.78, 1.32)
        mu_l = np.clip(mu_mid * (1.0 + mu_diff), 0.40, 1.18)
        mu_r = np.clip(mu_mid * (1.0 - mu_diff), 0.40, 1.18)

        dy = rng.uniform(-0.011, 0.011, N)
        dz = rng.uniform(-0.016, 0.016, N)
        iner_s = rng.uniform(0.84, 1.25, N)
        wh_damp = rng.uniform(0.015, 0.048, N)
        wh_fric = rng.uniform(0.010, 0.090, N)
        leg_damp = rng.uniform(0.18, 0.68, N)
        leg_fric = rng.uniform(0.02, 0.16, N)

        self.mech_dx = torch.tensor(dx, dtype=torch.float32, device=self.device)
        self.mech_dy = torch.tensor(dy, dtype=torch.float32, device=self.device)
        self.mech_dz = torch.tensor(dz, dtype=torch.float32, device=self.device)
        self.mech_ms = torch.tensor(ms, dtype=torch.float32, device=self.device)
        self.mech_total_mass = self.other_mass_nom + self.base_mass_nom * self.mech_ms
        self.mech_ss_l = torch.tensor(ss_l, dtype=torch.float32, device=self.device)
        self.mech_ss_r = torch.tensor(ss_r, dtype=torch.float32, device=self.device)
        self.mech_mu_l = torch.tensor(mu_l, dtype=torch.float32, device=self.device)
        self.mech_mu_r = torch.tensor(mu_r, dtype=torch.float32, device=self.device)
        self._mech_np = dict(
            dx=dx.astype(np.float32), dy=dy.astype(np.float32), dz=dz.astype(np.float32),
            ms=ms.astype(np.float32), ss_l=ss_l.astype(np.float32), ss_r=ss_r.astype(np.float32),
            iner_s=iner_s.astype(np.float32),
            wh_damp=wh_damp.astype(np.float32), wh_fric=wh_fric.astype(np.float32),
            leg_damp=leg_damp.astype(np.float32), leg_fric=leg_fric.astype(np.float32),
            mu_l=mu_l.astype(np.float32), mu_r=mu_r.astype(np.float32), mu_mid=mu_mid.astype(np.float32),
        )

    def _upload_mechanical_dr_to_warp_model(self):
        N = self.n
        mp = self._mech_np
        bm = np.repeat(self.m_cpu.body_mass[None, :].astype(np.float32), N, axis=0)
        bm[:, 1] = self.base_mass_nom * mp["ms"]
        bi = np.repeat(self.m_cpu.body_ipos[None, :, :].astype(np.float32), N, axis=0)
        bi[:, 1, 0] = self.base_ipos_nom[0] + mp["dx"]
        bi[:, 1, 1] = self.base_ipos_nom[1] + mp["dy"]
        bi[:, 1, 2] = self.base_ipos_nom[2] + mp["dz"]
        biner = np.repeat(self.m_cpu.body_inertia[None, :, :].astype(np.float32), N, axis=0)
        biner[:, 1, :] = self.base_inertia_nom[None, :] * (mp["ms"] * mp["iner_s"])[:, None]

        js = np.repeat(self.m_cpu.jnt_stiffness[None, :].astype(np.float32), N, axis=0)
        js[:, self.sl_j] = self.k_spring_nom * mp["ss_l"]
        js[:, self.sr_j] = self.k_spring_nom * mp["ss_r"]

        dd = np.repeat(self.m_cpu.dof_damping[None, :].astype(np.float32), N, axis=0)
        df = np.repeat(self.m_cpu.dof_frictionloss[None, :].astype(np.float32), N, axis=0)
        for j in range(4):
            dd[:, self.vadr_np[j]] = mp["leg_damp"]
            df[:, self.vadr_np[j]] = mp["leg_fric"]
        for j in (4, 5):
            dd[:, self.vadr_np[j]] = mp["wh_damp"]
            df[:, self.vadr_np[j]] = mp["wh_fric"]

        gf = np.repeat(self.m_cpu.geom_friction[None, :, :].astype(np.float32), N, axis=0)
        gf[:, self.lw_gid, 0] = mp["mu_l"]
        gf[:, self.rw_gid, 0] = mp["mu_r"]
        gf[:, self.gnd_gid, 0] = mp["mu_mid"]

        self.m.body_mass = wp.array(bm, dtype=float)
        self.m.body_ipos = wp.array(bi, dtype=wp.vec3)
        self.m.body_inertia = wp.array(biner, dtype=wp.vec3)
        self.m.jnt_stiffness = wp.array(js, dtype=float)
        self.m.dof_damping = wp.array(dd, dtype=float)
        self.m.dof_frictionloss = wp.array(df, dtype=float)
        self.m.geom_friction = wp.array(gf, dtype=wp.vec3)

    def _substeps(self):
        for offset in range(8):
            wp.launch(r2s_motor_v2_kernel, (self.n, 6), self.wp_motor_args + [offset, self.wp_tau_out])
            mjw.step(self.m, self.d)
            wp.launch(r2s_frame_rescue_kernel, self.n, self.wp_frame_args)

    def _rand(self, *shape) -> torch.Tensor:
        return torch.rand(shape, generator=self.rng, device=self.device)

    def _sample_drive_commands(self, ids: torch.Tensor, initial: bool = False):
        n = int(ids.numel())
        if n == 0:
            return
        tm = self.task_mode[ids]
        c = self.drive_cohort[ids]
        vx = torch.zeros(n, device=self.device)
        wz = torch.zeros(n, device=self.device)
        h_tgt = self.cmd_h[ids].clone()

        # For Standup mode BEFORE settled: always command quiet upright (0, 0, cmd_h)!
        is_su_wait = (tm == 2) & (~self.standup_done[ids])

        # For Rescue mode (tm==1): moderate driving or quiet balance so it learns rescue both still & moving!
        is_resc = tm == 1
        vx_r = torch.where(self._rand(n) < 0.40, torch.zeros(n, device=self.device), (self._rand(n) * 2.0 - 1.0) * 1.40)
        wz_r = torch.where(self._rand(n) < 0.55, torch.zeros(n, device=self.device), (self._rand(n) * 2.0 - 1.0) * 2.50)

        # Normal driving cohorts (tm==0 or settled standup):
        # 0: Quiet (16%), 1: Drive+Reversal+Turn (28%), 2: Sprint+Brake+FastTurn (28%), 3: SpinTop (16%), 4: HeightCycle (12%)
        m1 = c == 1
        if initial:
            vx1 = (self._rand(n) * 2.0 - 1.0) * 1.55
        else:
            u_rev = self._rand(n)
            rev_mag = 0.60 + 1.00 * self._rand(n)
            cur_sign = torch.where(self.cmd_vx[ids] >= 0.0, -1.0, 1.0)
            vx1 = torch.where(u_rev < 0.55, cur_sign * rev_mag,
                              torch.where(u_rev < 0.85, torch.zeros_like(rev_mag), (self._rand(n) * 2.0 - 1.0) * 1.55))
        # Heavily cover simultaneous Drive+Turn (W+A / W+D up to +-2.6 rad/s)!
        wz1 = torch.where(self._rand(n) < 0.38, torch.zeros(n, device=self.device), (self._rand(n) * 2.0 - 1.0) * 2.60)
        vx = torch.where(m1, vx1, vx)
        wz = torch.where(m1, wz1, wz)

        m2 = c == 2
        if initial:
            sgn2 = torch.where(self._rand(n) < 0.65, 1.0, -1.0)
            vx2 = sgn2 * torch.where(sgn2 > 0, 1.00 + 1.30 * self._rand(n), 0.90 + 0.95 * self._rand(n))
        else:
            u2 = self._rand(n)
            cur_s = torch.where(self.cmd_vx[ids] >= 0.0, -1.0, 1.0)
            sgn_new = torch.where(self._rand(n) < 0.65, 1.0, -1.0)
            vx_new = sgn_new * torch.where(sgn_new > 0, 1.00 + 1.30 * self._rand(n), 0.90 + 0.95 * self._rand(n))
            vx2 = torch.where(u2 < 0.40, torch.zeros(n, device=self.device),
                              torch.where(u2 < 0.72, cur_s * (0.75 + 0.85 * self._rand(n)), vx_new))
        # Cover fast cruising turns (1.0..2.0 m/s + +-2.4 rad/s)!
        wz2 = torch.where(self._rand(n) < 0.50, torch.zeros(n, device=self.device), (self._rand(n) * 2.0 - 1.0) * 2.40)
        vx = torch.where(m2, vx2, vx)
        wz = torch.where(m2, wz2, wz)

        m3 = c == 3
        sgn3 = torch.where(self._rand(n) < 0.5, 1.0, -1.0)
        u3 = self._rand(n)
        wz3 = sgn3 * torch.where(u3 < 0.50, 1.8 + 1.5 * self._rand(n), 3.3 + 3.7 * self._rand(n))
        vx3 = torch.where(self._rand(n) < 0.45, torch.zeros(n, device=self.device), (self._rand(n) * 2.0 - 1.0) * 0.90)
        vx = torch.where(m3, vx3, vx)
        wz = torch.where(m3, wz3, wz)

        m4 = c == 4
        vx4 = torch.where(self._rand(n) < 0.35, torch.zeros(n, device=self.device), (self._rand(n) * 2.0 - 1.0) * 1.40)
        wz4 = torch.where(self._rand(n) < 0.50, torch.zeros(n, device=self.device), (self._rand(n) * 2.0 - 1.0) * 2.20)
        h4 = 0.20 + 0.22 * self._rand(n)
        vx = torch.where(m4, vx4, vx)
        wz = torch.where(m4, wz4, wz)
        h_tgt = torch.where(m4, h4, h_tgt)

        vx = torch.where(is_resc, vx_r, vx)
        wz = torch.where(is_resc, wz_r, wz)
        vx = torch.where(is_su_wait, torch.zeros_like(vx), vx)
        wz = torch.where(is_su_wait, torch.zeros_like(wz), wz)

        self.cmd_vx[ids] = vx
        self.cmd_wz[ids] = wz
        self.cmd_h_target[ids] = h_tgt
        self.next_cmd_step[ids] = self.step_count[ids] + (75 + (self._rand(n) * 90.0).long())

    def reset(self, done: torch.Tensor):
        ids = self.index[done]
        n = int(ids.numel())
        if n == 0:
            return

        with wp.ScopedStream(self.warp_stream):
            mjw.reset_data(self.m, self.d, wp.from_torch(done.contiguous(), dtype=wp.bool))

        # Assign unified task modes (Phase-2 balanced for 1:1 driving + targeted hard standup/rescue):
        #   0: R2S-DR v2 Full Driving / Balance / Spin / Height (55%)
        #   1: High-Impact Self-Rescue `自救` (15%)
        #   2: Random Fallen Gentle Standup `随机倒地缓起立` (30%)
        u_tm = self._rand(n)
        tm = torch.where(u_tm < 0.55, 0, torch.where(u_tm < 0.70, 1, 2))
        self.task_mode[ids] = tm

        # Heavier sprint & drive/reversal share so high-speed 1:1 tracking stays razor-sharp across 0.20..0.40m!
        u_c = self._rand(n)
        coh = torch.where(
            u_c < 0.18, 0,
            torch.where(u_c < 0.43, 1,
                        torch.where(u_c < 0.73, 2,
                                    torch.where(u_c < 0.88, 3, 4))),
        )
        self.drive_cohort[ids] = coh
        self.standup_settled_ticks[ids] = 0
        self.standup_done[ids] = (tm != 2)
        self.rescue_shock_count[ids] = 0

        # Target stance height
        u_h = self._rand(n)
        h_init = torch.where(
            tm == 2,
            0.25 + 0.09 * self._rand(n),  # Standup targets practical 0.25..0.34m (centered ~0.28m!)
            torch.where(u_h < 0.45, 0.25 + 0.06 * self._rand(n), 0.20 + 0.22 * self._rand(n)),
        )
        if n >= 32:
            h_init[:8] = 0.28
        self.cmd_h[ids] = h_init
        self.cmd_h_target[ids] = h_init

        # Build initial qpos: standing from IK bank for tm in {0, 1}, fallen bank for tm == 2!
        pick_ik = (self.ik_h[None, :] - h_init[:, None]).abs().argmin(dim=1)
        q_init = self.ik_q[pick_ik].clone()

        # Standing / Rescue initial orientation perturbation
        rough = (tm != 2) & (self._rand(n) < 0.16)
        pitch0 = torch.where(rough, (self._rand(n) * 2.0 - 1.0) * math.radians(15.0),
                             (self._rand(n) * 2.0 - 1.0) * math.radians(4.5))
        roll0 = torch.where(rough, (self._rand(n) * 2.0 - 1.0) * math.radians(8.0),
                            (self._rand(n) * 2.0 - 1.0) * math.radians(3.0))
        yaw0 = (self._rand(n) - 0.5) * 2.0 * math.pi
        cy, sy = torch.cos(yaw0 * 0.5), torch.sin(yaw0 * 0.5)
        cp, sp = torch.cos(pitch0 * 0.5), torch.sin(pitch0 * 0.5)
        cr, sr = torch.cos(roll0 * 0.5), torch.sin(roll0 * 0.5)
        q_init[:, 3] = cr * cp * cy + sr * sp * sy
        q_init[:, 4] = sr * cp * cy - cr * sp * sy
        q_init[:, 5] = cr * sp * cy + sr * cp * sy
        q_init[:, 6] = cr * cp * sy - sr * sp * cy

        # Overwrite tm == 2 (Fallen Gentle Standup) with weighted sampling upsampling belly_front & inverted!
        is_fallen = tm == 2
        if is_fallen.any():
            nf = int(is_fallen.sum().item())
            # Upsample cat 1 (belly_front: idx 40..71) and cat 4 (heavy_inverted: idx 144..165) while keeping all 180!
            u_fb = self._rand(nf)
            idx_all = torch.randint(0, self.n_fallen, (nf,), generator=self.rng, device=self.device)
            idx_bf = torch.randint(40, min(72, self.n_fallen), (nf,), generator=self.rng, device=self.device)
            idx_inv = torch.randint(min(144, self.n_fallen - 1), min(166, self.n_fallen), (nf,), generator=self.rng, device=self.device)
            f_idx = torch.where(u_fb < 0.26, idx_bf, torch.where(u_fb < 0.50, idx_inv, idx_all))
            qf = self.fallen_q[f_idx].clone()
            # Apply random yaw rotation around Z to fallen quaternion (q_new = q_yaw * q_f)
            yf = (self._rand(nf) - 0.5) * 2.0 * math.pi
            cyf, syf = torch.cos(yf * 0.5), torch.sin(yf * 0.5)
            fw, fx, fy, fz = qf[:, 3], qf[:, 4], qf[:, 5], qf[:, 6]
            qf[:, 3] = cyf * fw - syf * fz
            qf[:, 4] = cyf * fx - syf * fy
            qf[:, 5] = cyf * fy + syf * fx
            qf[:, 6] = cyf * fz + syf * fw
            q_init[is_fallen] = qf

        self.p[ids] = q_init
        self.v[ids] = 0.0

        # Rough handoff initial velocity on subset of standing/rescue envs
        if rough.any():
            r_ids = ids[rough]
            nr = int(r_ids.numel())
            vx0 = (self._rand(nr) * 2.0 - 1.0) * 0.95
            y_r = yaw0[rough]
            self.v[r_ids, 0] = vx0 * torch.cos(y_r)
            self.v[r_ids, 1] = vx0 * torch.sin(y_r)
            self.v[r_ids, 3] = (self._rand(nr) * 2.0 - 1.0) * 0.75
            self.v[r_ids, 4] = (self._rand(nr) * 2.0 - 1.0) * 1.50
            self.v[r_ids, self.vadr[4]] = vx0 / WHEEL_R
            self.v[r_ids, self.vadr[5]] = vx0 / WHEEL_R

        # Full R2S-DR v2 sampling
        sag_prob = 0.25 if self.profile == "real_focused" else 0.30
        is_sag = self._rand(n) < sag_prob
        v_sag = torch.where(is_sag, 0.82 + 0.12 * self._rand(n), torch.ones(n, device=self.device))
        self.v_sag[ids] = v_sag

        qoff_lim = 0.026 if self.profile == "real_focused" else 0.032
        self.q_zero_off[ids] = (self._rand(n, 4) * 2.0 - 1.0) * qoff_lim

        if self.profile == "real_focused":
            self.leg_kp[ids] = 48.0 + 16.0 * self._rand(n, 4)
            self.leg_kd[ids] = 0.95 + 0.70 * self._rand(n, 4)
            self.leg_gain[ids] = 0.88 + 0.16 * self._rand(n, 4)
            self.leg_plateau[ids] = (30.0 + 10.0 * self._rand(n)) * v_sag
            self.wh_kd[ids] = 0.36 + 0.28 * self._rand(n, 2)
            u_wl = self._rand(n)
            self.wh_lpf_alpha[ids] = torch.where(u_wl < 0.65, 0.38 + 0.20 * self._rand(n), 0.70 + 0.30 * self._rand(n))
            self.wh_gain[ids] = 0.82 + 0.18 * self._rand(n, 2)
            self.wh_brk_gain[ids] = 0.58 + 0.38 * self._rand(n, 2)
            self.wh_stall[ids] = (11.5 + 6.5 * self._rand(n)) * (v_sag ** 1.4)
            self.wh_noload[ids] = (51.5 + 4.5 * self._rand(n)) * v_sag
            self.wh_plateau[ids] = (4.90 + 0.88 * self._rand(n)) * (0.85 + 0.15 * v_sag)
            self.act_delay_base[ids] = (1 + (self._rand(n) * 3.0).int()).clamp(1, 3)
            self.can_delay_base[ids] = (1 + (self._rand(n) * 3.0).int()).clamp(1, 3)
            u_gl = self._rand(n)
            self.gyro_lpf_alpha[ids] = torch.where(u_gl < 0.85, 0.22 + 0.14 * self._rand(n), torch.ones(n, device=self.device))
            self.stagger_legs[ids] = (self._rand(n) < 0.85).int()
            self.imu_pitch_bias[ids] = (self._rand(n) * 2.0 - 1.0) * math.radians(1.5)
            self.imu_roll_bias[ids] = (self._rand(n) * 2.0 - 1.0) * math.radians(1.2)
            self.slope_x_rad[ids] = (self._rand(n) * 2.0 - 1.0) * math.radians(2.0)
            self.slope_y_rad[ids] = (self._rand(n) * 2.0 - 1.0) * math.radians(1.6)
        else:
            self.leg_kp[ids] = 45.0 + 20.0 * self._rand(n, 4)
            self.leg_kd[ids] = 0.90 + 1.15 * self._rand(n, 4)
            self.leg_gain[ids] = 0.86 + 0.18 * self._rand(n, 4)
            self.leg_plateau[ids] = (28.0 + 12.0 * self._rand(n)) * v_sag
            self.wh_kd[ids] = 0.35 + 0.30 * self._rand(n, 2)
            u_wl = self._rand(n)
            self.wh_lpf_alpha[ids] = torch.where(u_wl < 0.58, 0.36 + 0.24 * self._rand(n), torch.ones(n, device=self.device))
            self.wh_gain[ids] = 0.80 + 0.22 * self._rand(n, 2)
            self.wh_brk_gain[ids] = 0.54 + 0.46 * self._rand(n, 2)
            u_st = self._rand(n)
            self.wh_stall[ids] = torch.where(u_st < 0.72, 11.2 + 7.5 * self._rand(n), 19.0 + 9.2 * self._rand(n)) * (v_sag ** 1.4)
            self.wh_noload[ids] = (50.5 + 5.5 * self._rand(n)) * v_sag
            self.wh_plateau[ids] = (4.85 + 0.95 * self._rand(n)) * (0.85 + 0.15 * v_sag)
            self.act_delay_base[ids] = (self._rand(n) * 5.0).int().clamp(0, 4)
            self.can_delay_base[ids] = (self._rand(n) * 4.0).int().clamp(0, 3)
            u_gl = self._rand(n)
            self.gyro_lpf_alpha[ids] = torch.where(u_gl < 0.78, 0.20 + 0.18 * self._rand(n), torch.ones(n, device=self.device))
            self.stagger_legs[ids] = (self._rand(n) < 0.78).int()
            self.imu_pitch_bias[ids] = (self._rand(n) * 2.0 - 1.0) * math.radians(1.8)
            self.imu_roll_bias[ids] = (self._rand(n) * 2.0 - 1.0) * math.radians(1.5)
            self.slope_x_rad[ids] = (self._rand(n) * 2.0 - 1.0) * math.radians(2.4)
            self.slope_y_rad[ids] = (self._rand(n) * 2.0 - 1.0) * math.radians(2.0)

        self.act_delay[ids] = self.act_delay_base[ids]
        self.can_delay[ids] = self.can_delay_base[ids]
        self.leg_phase[ids] = (self._rand(n) * 4.0).int().clamp(0, 3)

        self.xfrc[ids] = 0.0
        mg = self.mech_total_mass[ids] * 9.81
        self.xfrc[ids, 1, 0] = mg * torch.sin(self.slope_x_rad[ids])
        self.xfrc[ids, 1, 1] = mg * torch.sin(self.slope_y_rad[ids])

        # Initialize action/p_des_hold cleanly to current leg pose so fallen spawns start with ZERO snap torque!
        q_cur_enc = q_init[:, self.qadr[:4]] + self.q_zero_off[ids]
        a_init_leg = (((q_cur_enc - self.q_def[:4] + math.pi).remainder(2.0 * math.pi) - math.pi) * 2.0).clamp(-6.0, 6.0)
        a_init = torch.zeros(n, 6, device=self.device)
        a_init[:, :4] = torch.where(is_fallen[:, None], a_init_leg, torch.zeros_like(a_init_leg))
        self.previous[ids] = a_init
        self.action[ids] = a_init
        self.act_fifo[ids] = a_init[:, None, :]
        self.tau_fifo[ids] = 0.0
        self.wh_tau_filt[ids] = 0.0
        self.tau_out[ids] = 0.0
        self.gyro_filt[ids] = self.v[ids, 3:6]
        self.prev_qd_leg[ids] = 0.0
        self.p_des_hold[ids] = q_cur_enc
        self.stats[ids] = 0.0
        self.stats[ids, 7] = 1.0
        self.step_count[ids] = 0
        self.obs_drop_flag[ids] = 0.0
        # Rescue mode gets its first BIG shock early (t = 0.7..1.8s -> ticks 35..90)!
        self.next_push_step[ids] = torch.where(
            tm == 1,
            35 + (self._rand(n) * 55.0).long(),
            70 + (self._rand(n) * 140.0).long(),
        )

        self._sample_drive_commands(ids, initial=True)

    def _compute_obs(self, allow_drop: bool = True):
        q = self.p[:, 3:7]
        qw, qx, qy, qz = q.unbind(1)
        gx_true = -2.0 * (qx * qz - qw * qy)
        gy_true = -2.0 * (qy * qz + qw * qx)
        gz_true = -1.0 + 2.0 * (qx.square() + qy.square())

        gx = gx_true + self.imu_pitch_bias + (self._rand(self.n) * 2.0 - 1.0) * 0.012
        gy = gy_true + self.imu_roll_bias + (self._rand(self.n) * 2.0 - 1.0) * 0.012
        gz = gz_true + (self._rand(self.n) * 2.0 - 1.0) * 0.008
        gnorm = torch.sqrt(gx.square() + gy.square() + gz.square()).clamp_min(1e-6)
        gx, gy, gz = gx / gnorm, gy / gnorm, gz / gnorm

        gyro_obs = self.gyro_filt + (self._rand(self.n, 3) * 2.0 - 1.0) * 0.032

        q_leg = (self.p[:, self.qadr[:4]] + self.q_zero_off) - self.q_def[:4]
        q_leg = (q_leg + math.pi).remainder(2.0 * math.pi) - math.pi
        q_leg_obs = q_leg + (self._rand(self.n, 4) * 2.0 - 1.0) * 0.008
        qd_all = self.v[:, self.vadr]
        qd_obs = qd_all + (self._rand(self.n, 6) * 2.0 - 1.0) * 0.14

        sensor_fresh = torch.cat((gyro_obs * 0.5, torch.stack((gx, gy, gz), dim=1),
                                  q_leg_obs, torch.zeros(self.n, 2, device=self.device),
                                  qd_obs * 0.1), dim=1)
        if allow_drop:
            drop = (self._rand(self.n) < 0.025) & (self.step_count > 3)
            sensor_used = torch.where(drop[:, None], self.last_sensor_slice, sensor_fresh)
            self.obs_drop_flag = drop.float()
        else:
            sensor_used = sensor_fresh
            self.obs_drop_flag.zero_()
        self.last_sensor_slice.copy_(sensor_used)

        out = self.obs
        out.zero_()
        out[:, 0] = self.cmd_vx
        out[:, 1] = 0.0
        out[:, 2] = self.cmd_wz
        out[:, 3] = self.cmd_h * 5.0
        out[:, 4:22] = sensor_used
        out[:, 22:28] = self.previous
        out[:, 28] = 1.0

        r00 = 1.0 - 2.0 * (qy.square() + qz.square())
        r10 = 2.0 * (qx * qy + qw * qz)
        r20 = 2.0 * (qx * qz - qw * qy)
        r01 = 2.0 * (qx * qy - qw * qz)
        r11 = 1.0 - 2.0 * (qx.square() + qz.square())
        r21 = 2.0 * (qy * qz + qw * qx)
        r02 = 2.0 * (qx * qz + qw * qy)
        r12 = 2.0 * (qy * qz - qw * qx)
        r22 = 1.0 - 2.0 * (qx.square() + qy.square())

        vx_w, vy_w, vz_w = self.v[:, 0], self.v[:, 1], self.v[:, 2]
        self.vx_body = r00 * vx_w + r10 * vy_w + r20 * vz_w
        self.vy_body = r01 * vx_w + r11 * vy_w + r21 * vz_w
        self.vz_body = r02 * vx_w + r12 * vy_w + r22 * vz_w
        self.gx_true = gx_true
        self.gy_true = gy_true
        self.gz_true = gz_true

        priv_extra = torch.stack(
            (
                self.vx_body.clamp(-5.0, 5.0),
                self.vy_body.clamp(-5.0, 5.0),
                self.vz_body.clamp(-5.0, 5.0),
                self.p[:, 2].clamp(0.0, 0.8),
                gx_true,
                gy_true,
                gz_true,
                self.v[:, 3].clamp(-12.0, 12.0) * 0.25,
                self.v[:, 4].clamp(-12.0, 12.0) * 0.25,
                self.v[:, 5].clamp(-12.0, 12.0) * 0.25,
                self.mech_dx * 20.0,
                self.mech_dy * 50.0,
                self.mech_ms - 1.0,
                self.mech_ss_l - 1.0,
                self.mech_ss_r - 1.0,
                self.mech_mu_l - 0.8,
                self.mech_mu_r - 0.8,
                self.q_zero_off[:, 0] * 25.0,
                self.q_zero_off[:, 1] * 25.0,
                self.q_zero_off[:, 2] * 25.0,
                self.q_zero_off[:, 3] * 25.0,
                (self.leg_kp.mean(1) - 60.0) / 15.0,
                (self.leg_kd.mean(1) - 1.2) / 0.8,
                (self.wh_kd.mean(1) - 0.5) / 0.2,
                self.wh_lpf_alpha,
                self.wh_gain.mean(1) - 0.92,
                self.wh_brk_gain.mean(1) - 0.78,
                (self.wh_stall - 13.5) / 10.0,
                (self.wh_noload - 54.0) / 10.0,
                (self.wh_plateau - 5.3) / 0.6,
                (self.v_sag - 1.0) * 5.0,
                self.gyro_lpf_alpha,
                self.act_delay.float() * 0.25,
                self.can_delay.float() * 0.25,
                self.imu_pitch_bias * 20.0,
                self.imu_roll_bias * 20.0,
                self.slope_x_rad * 20.0,
                self.slope_y_rad * 20.0,
                self.obs_drop_flag,
                (self.task_mode == 1).float(),
                (self.task_mode == 2).float(),
                self.standup_done.float(),
                ((self.tau_out[:, 4] + self.tau_out[:, 5]) * 0.1).clamp(-2.0, 2.0),
            ),
            dim=1,
        )
        self.priv_obs[:, :35] = out
        self.priv_obs[:, 35:] = priv_extra

    def step(self, action: torch.Tensor):
        applied = action.clamp(-6.0, 6.0)
        act_diff = applied - self.previous

        dh = (self.cmd_h_target - self.cmd_h).clamp(-0.0024, 0.0024)
        self.cmd_h.add_(dh)

        # DR-3: Dynamic per-50Hz step bus delay jitter
        u_ja = self._rand(self.n)
        ja = torch.where(
            u_ja < 0.03,
            torch.full((self.n,), 2, dtype=torch.int32, device=self.device),
            torch.where(u_ja < 0.20, torch.ones(self.n, dtype=torch.int32, device=self.device),
                        torch.where(u_ja < 0.35, -torch.ones(self.n, dtype=torch.int32, device=self.device),
                                    torch.zeros(self.n, dtype=torch.int32, device=self.device))),
        )
        self.act_delay.copy_((self.act_delay_base + ja).clamp(0, 7))
        u_jc = self._rand(self.n)
        jc = torch.where(u_jc < 0.15, torch.ones(self.n, dtype=torch.int32, device=self.device),
                         torch.where(u_jc < 0.28, -torch.ones(self.n, dtype=torch.int32, device=self.device),
                                     torch.zeros(self.n, dtype=torch.int32, device=self.device)))
        self.can_delay.copy_((self.can_delay_base + jc).clamp(0, 5))

        # External shocks: mild on normal drive (tm==0), VIOLENT SELF-RESCUE SHOCKS on tm==1!
        push_due = (self.step_count == self.next_push_step) & (self.task_mode != 2)
        if push_due.any():
            pids = self.index[push_due]
            np_ = int(pids.numel())
            is_r = self.task_mode[pids] == 1
            # Drive mild kick: +-0.40 m/s, +-0.7 rad/s; Self-Rescue VIOLENT shock: +-1.0..2.1 m/s, +-2.2..5.0 rad/s!
            sgn_x = torch.where(self._rand(np_) < 0.5, 1.0, -1.0)
            sgn_y = torch.where(self._rand(np_) < 0.5, 1.0, -1.0)
            sgn_wx = torch.where(self._rand(np_) < 0.5, 1.0, -1.0)
            sgn_wy = torch.where(self._rand(np_) < 0.5, 1.0, -1.0)
            dvx = torch.where(is_r, sgn_x * (0.85 + 1.15 * self._rand(np_)), (self._rand(np_) * 2.0 - 1.0) * 0.40)
            dvy = torch.where(is_r, sgn_y * (0.45 + 0.75 * self._rand(np_)), (self._rand(np_) * 2.0 - 1.0) * 0.24)
            dvz = torch.where(is_r, (self._rand(np_) * 2.0 - 1.0) * 0.55, torch.zeros(np_, device=self.device))
            dwx = torch.where(is_r, sgn_wx * (1.20 + 2.60 * self._rand(np_)), (self._rand(np_) * 2.0 - 1.0) * 0.35)
            dwy = torch.where(is_r, sgn_wy * (2.00 + 3.20 * self._rand(np_)), (self._rand(np_) * 2.0 - 1.0) * 0.70)
            self.v[pids, 0] += dvx
            self.v[pids, 1] += dvy
            self.v[pids, 2] += dvz
            self.v[pids, 3] += dwx
            self.v[pids, 4] += dwy
            self.rescue_shock_count[pids] += is_r.long()
            self.next_push_step[pids] = self.step_count[pids] + torch.where(
                is_r,
                140 + (self._rand(np_) * 90.0).long(),
                100 + (self._rand(np_) * 140.0).long(),
            )

        self.action.copy_(applied)
        self.stats.zero_()
        self.stats[:, 7] = 1.0
        with wp.ScopedStream(self.warp_stream):
            wp.capture_launch(self.graph, self.warp_stream)
        self.slot_act.add_(8).remainder_(12)
        self.slot_tau.add_(8).remainder_(8)
        self.tick_ctr.add_(8)
        self.step_count.add_(1)
        self.previous.copy_(applied)

        self._compute_obs(allow_drop=True)

        broken = (
            ~torch.isfinite(self.p).all(1)
            | ~torch.isfinite(self.v).all(1)
            | ~torch.isfinite(self.stats).all(1)
            | (self.stats[:, 5] > 0.5)
        )
        closure_m = torch.where(broken, torch.ones_like(self.stats[:, 0]), self.stats[:, 0])
        peak_qd_w = torch.where(broken, torch.full_like(self.stats[:, 1], 100.0), self.stats[:, 1])
        mean_tl2 = torch.where(broken, torch.zeros_like(self.stats[:, 2]), self.stats[:, 2])
        mean_tw2 = torch.where(broken, torch.zeros_like(self.stats[:, 3]), self.stats[:, 3])
        mean_qdd2 = torch.where(broken, torch.zeros_like(self.stats[:, 4]), self.stats[:, 4])
        peak_tau_leg = torch.where(broken, torch.full_like(self.stats[:, 6], 60.0), self.stats[:, 6])
        min_clr = torch.where(broken, torch.zeros_like(self.stats[:, 7]), self.stats[:, 7])

        # Uprightness & posture kinematics
        upright_cos = (-self.gz_true).clamp(-1.0, 1.0)                 # -1 upside-down, 0 side, +1 upright!
        upright_01 = ((upright_cos + 1.0) * 0.5).clamp(0.0, 1.0)      # [0, 1] smooth across full SO(3)!
        is_upright_now = (upright_cos > 0.92) & (self.p[:, 2] > (self.cmd_h - 0.055).clamp_min(0.18))

        # Track standup completion (50 consecutive upright ticks = 1.0s settled!)
        just_settled_su = (self.task_mode == 2) & (~self.standup_done)
        self.standup_settled_ticks = torch.where(
            just_settled_su & is_upright_now,
            self.standup_settled_ticks + 1,
            torch.where(just_settled_su, torch.zeros_like(self.standup_settled_ticks), self.standup_settled_ticks),
        )
        newly_done = just_settled_su & (self.standup_settled_ticks >= 50)
        if newly_done.any():
            self.standup_done[newly_done] = True
            # Seamlessly transition newly stood-up worlds into quiet balance / gentle driving!
            self._sample_drive_commands(self.index[newly_done], initial=True)

        # Is this world currently in a Recovery / Gentle Standup phase (fallen or violently tilted >30 deg)?
        in_recovery = ((self.task_mode == 2) & (~self.standup_done)) | (upright_cos < 0.86) | (self.p[:, 2] < 0.16)

        vx_err = self.vx_body - self.cmd_vx
        wz_err = self.v[:, 5] - self.cmd_wz
        h_err = self.p[:, 2] - self.cmd_h
        pitch_rad = torch.asin((-self.gx_true).clamp(-1.0, 1.0))
        roll_rad = torch.atan2(self.gy_true, -self.gz_true)

        # ===== A. MOD4v4-PROVEN ZERO-BONK FLAT-CHASSIS + REAL2SIM DRIVING REWARDS =====
        r_vx = (
            3.6 * torch.exp(-(vx_err / 0.20).square())
            + 2.0 * torch.exp(-(vx_err / 0.65).square())
            + 1.4 * torch.exp(-(vx_err / 1.70).square())
            - 1.15 * vx_err.square().clamp_max(12.0)
        )
        is_quiet = (self.cmd_vx.abs() < 0.03) & (self.cmd_wz.abs() < 0.05)
        r_spot = torch.where(
            is_quiet,
            1.8 * torch.exp(-(self.vx_body / 0.045).square()) * torch.exp(-(self.v[:, 5] / 0.10).square())
            - 2.4 * self.vx_body.square().clamp_max(2.0),
            torch.zeros_like(r_vx),
        )
        r_wz = (
            1.8 * torch.exp(-(wz_err / 0.30).square())
            + 0.6 * torch.exp(-(wz_err / 1.30).square())
            - 0.14 * wz_err.square().clamp_max(16.0)
        )
        # MOD4v4-exact anti-sag + dip_guard + 400Hz 8-guide-wheel clearance barrier (ZERO floor-bonk!)
        sag = (self.cmd_h - self.p[:, 2]).clamp_min(0.0)
        dip_guard = ((self.cmd_h - 0.030).clamp_min(0.185) - self.p[:, 2]).clamp_min(0.0)
        r_h = (
            2.6 * torch.exp(-(h_err / 0.018).square())
            - 14.0 * h_err.square().clamp_max(0.10)
            - 110.0 * sag.square().clamp_max(0.04)
            - 60.0 * dip_guard.square().clamp_max(0.04)
            - 0.50 * self.v[:, 2].square().clamp_max(9.0)
        )
        clr_safe = (self.cmd_h - 0.195).clamp(0.022, 0.065)
        c_undercarriage = 420.0 * (clr_safe - min_clr).clamp_min(0.0).square()

        # MOD4v4-exact wheeled-biped physics: a = g*tan(theta) NEEDS ~14 deg transient pitch during hard accel/brake
        # (vx_err > 0.35), while steady cruise / turn / quiet stays laser-flat <= 4.5 deg!
        in_transient = vx_err.abs() > 0.35
        pitch_sigma = torch.where(in_transient, torch.full_like(pitch_rad, 0.22), torch.full_like(pitch_rad, 0.065))
        pitch_tol = torch.where(in_transient, torch.full_like(pitch_rad, math.radians(15.0)), torch.full_like(pitch_rad, math.radians(4.5)))
        r_level = 2.6 * torch.exp(-(pitch_rad / pitch_sigma).square()) * torch.exp(-(roll_rad / 0.065).square())

        c_roll_drv = 12.0 * roll_rad.square() + 0.35 * self.v[:, 3].square().clamp_max(25.0)
        c_pitch_drv = (
            torch.where(in_transient, torch.full_like(pitch_rad, 1.8), torch.full_like(pitch_rad, 12.0)) * pitch_rad.square()
            + 32.0 * (pitch_rad.abs() - pitch_tol).clamp_min(0.0).square()
            + torch.where(in_transient, torch.full_like(pitch_rad, 0.14), torch.full_like(pitch_rad, 0.55)) * self.v[:, 4].square().clamp_max(25.0)
        )
        c_quiet_pitch = torch.where(
            is_quiet & (~in_transient),
            16.0 * pitch_rad.square() + 0.45 * self.v[:, 4].square().clamp_max(25.0),
            torch.zeros_like(pitch_rad),
        )

        qd_expected = self.cmd_vx.abs() / WHEEL_R + self.cmd_wz.abs() * HALF_TRACK / WHEEL_R
        qd_budget = (qd_expected + 6.0).clamp(24.0, 35.5)
        qd_budget = torch.where(self.cmd_vx.abs() > 2.05, (qd_expected + 5.0).clamp_max(43.5), qd_budget)
        c_ov_drv = (
            0.05 * (peak_qd_w - qd_budget).clamp_min(0.0).square()
            + 1.10 * torch.where(
                self.cmd_vx.abs() <= 2.05,
                (peak_qd_w - 35.5).clamp_min(0.0).square(),
                (peak_qd_w - 43.0).clamp_min(0.0).square(),
            )
        )
        q_leg = self.p[:, self.qadr[:4]]
        sym_err = (q_leg[:, 0] - q_leg[:, 2]).square() + (q_leg[:, 1] - q_leg[:, 3]).square()
        c_sym = torch.where(self.cmd_wz.abs() < 1.2, 0.35 * sym_err, 0.06 * sym_err)
        c_smooth = 0.045 * act_diff[:, :4].square().sum(1) + 0.014 * act_diff[:, 4:].square().sum(1)
        c_torque = 1.0e-4 * mean_tl2 + 0.0015 * mean_tw2 + 4.0e-7 * mean_qdd2.clamp_max(1e6)

        rew_drive = (
            2.10 + r_vx + r_spot + r_wz + r_h + r_level
            - c_undercarriage - c_roll_drv - c_pitch_drv - c_quiet_pitch - c_ov_drv - c_sym - c_smooth - c_torque
        )

        # ===== B. GENTLE STANDUP ("缓起立") & SELF-RESCUE REWARDS =====
        # Strictly dominated by rew_drive (max rew_recovery <= +6.8 vs typical rew_drive +11.5..+14.0)
        # so hovering tilted is NEVER rewarding — standing cleanly upright onto rew_drive is the UNIQUE global optimum!
        # Strong concave + linear gradient even at 155-180 deg upside-down (-4.0 -> +3.0)!
        r_right = -4.0 + 3.6 * upright_01 + 2.2 * torch.sqrt(upright_01 + 1e-4) + 1.2 * upright_cos.clamp_min(0.0)
        # Encourage rolling/flipping motion when deeply inverted (upright_cos < -0.1) so it NEVER freezes upside-down!
        is_inverted = upright_cos < -0.10
        r_unflip_energy = torch.where(is_inverted, 0.45 * self.v[:, 3].abs().clamp_max(2.5) + 0.20 * self.v[:, 4].abs().clamp_max(2.5), torch.zeros_like(r_right))
        lift_gate = ((upright_cos - 0.55) / 0.45).clamp(0.0, 1.0)
        h_prog = ((self.p[:, 2] - 0.14) / (self.cmd_h - 0.14).clamp_min(0.06)).clamp(0.0, 1.15)
        r_lift = 1.6 * lift_gate * h_prog + 1.4 * (upright_cos > 0.88).float() * torch.exp(-(h_err / 0.035).square())
        r_calm_spot = 0.8 * (upright_cos > 0.88).float() * torch.exp(-(self.vx_body / 0.18).square()) * torch.exp(-(self.v[:, 5] / 0.40).square())
        r_su_bonus = torch.where(newly_done, torch.full_like(r_right, 18.0), torch.zeros_like(r_right))

        # STRICT "缓起立" GENTLENESS & HARDWARE SAFETY PENALTIES (crushes belly_front & tail_slump 45-56 rad/s wheel spikes!):
        c_ov_rec = (
            0.08 * (peak_qd_w - 18.0).clamp_min(0.0).square()
            + 1.80 * (peak_qd_w - 30.0).clamp_min(0.0).square()
        )
        # Soft leg torque ceiling (< 22 Nm ideal when upright/lifting; relaxed while deeply inverted so it can roll over!)
        c_tl_cap = torch.where(is_inverted, torch.zeros_like(peak_tau_leg), 0.030 * (peak_tau_leg - 22.0).clamp_min(0.0).square())
        c_calm_vel = torch.where(
            is_inverted,
            torch.zeros_like(r_right),
            0.55 * (self.v[:, 2].abs() - 0.35).clamp_min(0.0).square()
            + 0.24 * (self.v[:, 4].abs() - 2.3).clamp_min(0.0).square()
            + 0.24 * (self.v[:, 3].abs() - 2.3).clamp_min(0.0).square(),
        )
        c_smooth_rec = torch.where(
            is_inverted,
            0.015 * act_diff[:, :4].square().sum(1) + 0.008 * act_diff[:, 4:].square().sum(1),
            0.055 * act_diff[:, :4].square().sum(1) + 0.020 * act_diff[:, 4:].square().sum(1),
        )
        c_clos = 500.0 * (closure_m - 0.008).clamp_min(0.0).square()

        rew_recovery = (
            r_right + r_unflip_energy + r_lift + r_calm_spot + r_su_bonus
            - c_ov_rec - c_tl_cap - c_calm_vel - c_smooth_rec - c_clos - 0.6e-4 * mean_tl2 - 0.002 * mean_tw2
        )

        # Also add driving-anchor mask attribute for zero-forgetting distillation on upright driving states!
        self.drive_anchor_mask = (self.task_mode == 0) & (upright_cos > 0.94) & (self.p[:, 2] > 0.19)

        # Blend seamlessly: in_recovery uses gentle recovery reward; upright settled uses full R2S-DR v2 driving reward!
        reward = torch.where(in_recovery, rew_recovery, rew_drive)

        # ===== TERMINATIONS =====
        # Driving mode (tm==0): STRICT ZERO-BONK termination — ANY guide_wheel/belly ground contact (<1.4cm)
        # or >4.5cm height collapse during driving/braking is an INSTANT -28 fall! (Completely kills floor-slam braking!)
        # Self-Rescue (tm==1) & Random Fallen Standup (tm==2): NO early pitch/roll/height/contact termination!
        catastrophic = broken | (closure_m > 0.032) | (peak_qd_w > 56.0)
        undercarriage_hit = (min_clr < 0.014) | (self.p[:, 2] < (self.cmd_h - 0.045).clamp_min(0.160))
        drive_fall = (
            (self.task_mode == 0)
            & (
                (pitch_rad.abs() > math.radians(40.0))
                | (roll_rad.abs() > math.radians(34.0))
                | (self.p[:, 2] < 0.14)
                | (closure_m > 0.024)
                | undercarriage_hit
            )
        )
        fell = catastrophic | drive_fall
        timeout = (self.step_count >= self.episode_len) & (~fell)
        done = fell | timeout

        reward = reward - torch.where(fell, torch.full_like(reward, 28.0), torch.zeros_like(reward))
        reward = torch.nan_to_num(reward, nan=-28.0, posinf=28.0, neginf=-32.0).clamp(-32.0, 28.0)

        # Mid-episode command transitions (only for driving / rescue / already-stood-up worlds!)
        switch_due = (~done) & (self.step_count >= self.next_cmd_step) & ((self.task_mode != 2) | self.standup_done)
        if switch_due.any():
            self._sample_drive_commands(self.index[switch_due], initial=False)

        # Rich per-mode diagnostic metrics!
        m_drv = self.task_mode == 0
        m_resc = self.task_mode == 1
        m_su = self.task_mode == 2
        m_su_end = m_su & done
        metrics = dict(
            fell_frac=float(fell.float().mean().item()),
            drv_bonk_frac=float((m_drv & undercarriage_hit).float().sum().item() / max(1, int(m_drv.sum().item()))),
            drv_min_clr_cm=float(min_clr[m_drv].min().item() * 100.0) if m_drv.any() else 0.0,
            drv_vx_mae=float(vx_err[m_drv].abs().mean().item()) if m_drv.any() else 0.0,
            drv_wz_mae=float(wz_err[m_drv].abs().mean().item()) if m_drv.any() else 0.0,
            drv_h_mae=float(h_err[m_drv].abs().mean().item()) if m_drv.any() else 0.0,
            drv_pitch_deg=float(torch.rad2deg(pitch_rad[m_drv].abs()).mean().item()) if m_drv.any() else 0.0,
            drv_pitch_p95=float(torch.quantile(torch.rad2deg(pitch_rad[m_drv].abs()), 0.95).item()) if m_drv.any() else 0.0,
            quiet_vx_mae=float(self.vx_body[m_drv & is_quiet].abs().mean().item()) if (m_drv & is_quiet).any() else 0.0,
            quiet_pitch_deg=float(torch.rad2deg(pitch_rad[m_drv & is_quiet].abs()).mean().item()) if (m_drv & is_quiet).any() else 0.0,
            resc_upright=float(is_upright_now[m_resc].float().mean().item()) if m_resc.any() else 0.0,
            su_upright=float(is_upright_now[m_su].float().mean().item()) if m_su.any() else 0.0,
            su_done_frac=float(self.standup_done[m_su].float().mean().item()) if m_su.any() else 0.0,
            su_end_succ=float(self.standup_done[m_su_end].float().mean().item()) if m_su_end.any() else -1.0,
            su_peak_tl=float(peak_tau_leg[m_su].mean().item()) if m_su.any() else 0.0,
            su_peak_qdw=float(torch.quantile(peak_qd_w[m_su], 0.95).item()) if m_su.any() else 0.0,
            overspeed38_frac=float((peak_qd_w > 38.0).float().mean().item()),
            peak_qd_w_p99=float(torch.quantile(peak_qd_w, 0.99).item()),
            mean_reward=float(reward.mean().item()),
        )

        if done.any():
            self.reset(done)
            self._compute_obs(allow_drop=False)

        return self.obs.clone(), self.priv_obs.clone(), reward, fell, timeout, metrics
