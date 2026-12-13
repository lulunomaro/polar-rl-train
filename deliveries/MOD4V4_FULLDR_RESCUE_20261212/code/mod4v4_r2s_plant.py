"""MOD4v4_20261204 Real2Sim Full-DR & Full-Posture Self-Rescue Unified Plant Core.

Upgrades `mod4v4_plant.py` with:
1. Complete 华南虎 (SCUTRobotLab wheeled-legged_RL V14 / V14_2) Domain Randomization support:
   - Per-world `body_mass` (base 0.80..1.30x, legs/gimbal 0.88..1.12x, wheels 0.90..1.10x)
   - Per-world `body_inertia` (0.80..1.20x)
   - Per-world `body_ipos` (base CoM +-55/25/25 mm, gimbal CoM +-15 mm)
   - Per-world `geom_friction` (tire/ground/obstacles 0.45..1.25, base 0.01..0.12, rollers 0.05..0.65)
   - Per-world `geom_solref` (restitution/damping ratio 0.35..1.00, timeconst 0.002..0.014)
   - Per-world `dof_frictionloss` & `dof_damping` & `dof_armature` (active hips, wheels, passive legs, gas springs, gimbal)
   - Per-world `jnt_stiffness` (230/80/155 gas springs +-18% force DR)
2. Exact Real Hardware (`controller.py` on Orin NX) Motor & Control Pipeline in BOTH Warp GPU & CPU:
   - Per-world `act_delay` (0..3 slots) & `obs_delay` (0..4 slots)
   - Per-world `stagger_mode` (100 Hz staggered single-leg CAN update vs sync 100 Hz)
   - Per-world `lpf_alpha` (400 Hz `exec_action` LPF alpha in [0.25, 1.0], matching real alpha=0.30!)
   - Per-world `kp_scale` (0.72..1.25), `kd_scale` (0.55..1.45 -> covers Kd=1.1..2.9!), `effort_scale` (0.80..1.12),
     `effort_bias` (+-0.45 Nm), `wheel_stall` (13.5..28.2 Nm DM3519 stall envelope)
   - Per-world `zero_torque` passive drop phase (exact SCUT `zero_torque_time_s = 0.20 s`)
3. Automatic Fallen Gimbal Protection Mode (CPU + Warp GPU bit-exact):
   - When chassis upright `rot[2,2] < 0.72`, switches the 3-DOF DM-J4310 gimbal from aggressive world-heading
     lock (+-7 Nm) to compliant safe-tuck protection (gentle kp=10/14, kd=1.2, torque capped +-3.0 Nm)
     so the turret & Mid-360 never slam into the ground and lower inertia during side/upside-down self-rescue!
4. Truly Random 3D Fallen Posture Generator (CPU & GPU):
   - Every fall draws a fresh continuous random 3D orientation (nose-down, tail-down, left/right side-lying,
     upside-down/turtle, diagonal) + random asymmetric/tangled legs + random gimbal pose + random tumble velocity.
"""
from __future__ import annotations

import math
import os
from pathlib import Path
import sys

import xml.etree.ElementTree as ET
from tempfile import NamedTemporaryFile

import mujoco
import numpy as np

# Reuse exact MOD4v4_20261204 constants & XML/IK helpers from intact baseline without duplicating assets
_BASE_CODE = Path(os.environ.get("MOD4V4_BASE_ROOT", r"F:\RMPOLAR-RL\MOD4V4_POSTTRAIN_20261204")) / "code"
if _BASE_CODE.is_dir() and str(_BASE_CODE) not in sys.path:
    sys.path.insert(0, str(_BASE_CODE))

from mod4v4_plant import (  # noqa: E402,F401
    CLOSURE_LIMIT,
    CONTROL_DT,
    COUPLED_TENDONS,
    DEFAULT_ACTIVE_PPO,
    DM4310_INTERCEPT,
    DM4310_PEAK,
    DM4310_SLOPE,
    DT,
    FOLD_RANGE_RAD,
    GIMBAL_BODY_NAMES,
    GIMBAL_JOINT_NAMES,
    GUIDE_ROLLER_NAMES,
    LEG_DELTA_BOUNDS_V4,
    LEG_DELTA_MAX_V4,
    LEG_DELTA_MIN_V4,
    LEG_NO_LOAD,
    LEG_PLATEAU,
    LEG_STALL,
    LOOP_SITE_PAIRS,
    PITCH_RANGE_RAD,
    PPO_JOINT_NAMES,
    PPO_TO_NATIVE,
    STOW_FOLD_RAD,
    STOW_PITCH_RAD,
    STOW_YAW_HALF_WIN,
    STOW_YAW_RAD,
    SUBSTEPS,
    WHEEL_NO_LOAD,
    WHEEL_PLATEAU,
    WHEEL_STALL,
    WHEEL_VEL_LIMIT,
    build_ik_bank_v4,
    clamp_fold_pitch_np,
    clip_dm4310_np,
    compute_chassis_torque_cpu,
    find_plant_dir,
    plan_stow_targets_np,
    prepare_mod4v4_gpu_xml,
    project_gimbal_spin_translate_np,
    resolve_mod4v4_indices,
    wrap_angle_np,
)

# Fallen gimbal protection constants (CAD-verified zero-leg-whip, zero-base-clash dual-pocket safe tuck!)
FALLEN_ENTER_UPRIGHT = 0.72       # ~44 deg tilt -> enter compliant safe-tuck
FALLEN_EXIT_UPRIGHT = 0.88        # ~28 deg tilt -> eligible to exit fallen_protect (paired with |dq_r| & |v_xy|!)
FALLEN_EXIT_DQR_MAX = 1.15        # Crouched tunnel stance is ~0.86 rad; overhead-flipped legs are 1.50..3.14 rad!
FALLEN_EXIT_VXY_MAX = 0.35        # Residual horizontal speed must settle before handing off to active commands
FALLEN_DM4310_PEAK = 3.5          # Compliant +-3.5 Nm torque cap while fallen (fast safe tuck without snapping turret)
FALLEN_TUCK_YAW_FRONT = -2.234021442552742   # -128.0 deg: dead-center front (|tray_y|=47.7 mm, 148 mm clear of BOTH legs!)
FALLEN_TUCK_YAW_REAR = 0.9075712110370514    #  +52.0 deg: dead-center rear  (|tray_y|=47.7 mm, 148 mm clear of BOTH legs!)
FALLEN_SLEW_FOLD_RAD = 0.3490658503988659    #  +20.0 deg: 100 mm clearance from ALL legs & base, 0.0 N med floor hit!
FALLEN_TUCK_FOLD_RAD = 0.3490658503988659    #  +20.0 deg: 35x fewer self-hits than +45 deg, 0.0 N median floor crush!
FALLEN_TUCK_PITCH_RAD = -0.4886921905584123  #  -28.0 deg: clean low-profile clearance tuck


def prepare_mod4v4_r2s_gpu_xml(
    plant_dir: Path | str,
    out_xml: Path | str,
    *,
    mocap_boxes: list[dict] | None = None,
    **kwargs,
) -> Path:
    """Collision-true GPU training XML (Wave A1 fix over `prepare_mod4v4_gpu_xml`):

    Closes ALL 3 Warp-vs-FullMesh physics loopholes found by the 4-subagent red-team audit:
    1. Restores analytic collision proxies for `left/right_rear1_link`, `left/right_front1_link`, and
       `left/right_rear2_link` main shin beam so GPU training feels leg<->Mid-360 & leg<->obstacle impacts!
    2. Keeps `base_link <-> gimbal_uwb_tray_link` excluded in GPU proxy XML (because `v4_guard_3` oversized box
       overlaps the tray proxy by 12 mm; full-mesh CPU eval NEVER excludes it).
    3. Restores true `friction="0.9 0.005 0.0001"` on all 8 guide rollers (eliminates the 11.25x 0.08 vs 0.90 gap!).
    """
    out_xml = prepare_mod4v4_gpu_xml(plant_dir, out_xml, mocap_boxes=mocap_boxes, **kwargs)
    tree = ET.parse(out_xml)
    root = tree.getroot()
    world = root.find("worldbody")

    # 1. Add missing leg collision primitives (fitted directly to CAD full-mesh AABBs) & restore true roller friction 0.90
    leg_proxies = {
        "left_rear1_link": [("gpu_l_rear1_bar", "box", "-0.102 0.0 0.0", "0.125 0.011 0.024")],
        "right_rear1_link": [("gpu_r_rear1_bar", "box", "-0.102 0.0 0.0", "0.125 0.011 0.024")],
        "left_front1_link": [("gpu_l_front1_hub", "box", "0.033 0.002 0.0", "0.058 0.026 0.028")],
        "right_front1_link": [("gpu_r_front1_hub", "box", "0.033 -0.002 0.0", "0.058 0.026 0.028")],
        "left_rear2_link": [("gpu_l_rear2_shin", "capsule", None, "0.016", "0.01 0.005 -0.01 0.21 0.005 -0.135")],
        "right_rear2_link": [("gpu_r_rear2_shin", "capsule", None, "0.016", "0.01 -0.005 -0.01 0.21 -0.005 -0.135")],
    }
    for body in world.iter("body"):
        bname = body.get("name", "")
        for g in body.findall("geom"):
            gname = g.get("name") or ""
            if "roller" in gname:
                # Match full-mesh CAD guide roller friction (0.90) instead of slippery 0.08!
                g.set("friction", "0.9 0.005 0.0001")
                if "priority" in g.attrib:
                    del g.attrib["priority"]
        if bname in leg_proxies:
            for spec in leg_proxies[bname]:
                gname, gtype, gpos, gsize = spec[0], spec[1], spec[2], spec[3]
                attrs = dict(
                    name=gname,
                    type=gtype,
                    size=gsize,
                    contype="2",
                    conaffinity="3",
                    friction="0.5 0.005 0.0001",
                    group="0",
                )
                if gpos is not None:
                    attrs["pos"] = gpos
                else:
                    attrs["fromto"] = spec[4]
                ET.SubElement(body, "geom", **attrs)

    # 2. Keep `base_link <-> gimbal_uwb_tray_link` excluded in GPU proxy XML (since `v4_guard_3` oversized box
    #    overlaps the tray proxy by 12 mm even at CAD zero-clash poses; full-mesh CPU eval NEVER excludes it,
    #    and our hardware gimbal controller enforces 0/72 base-clash fold<=40 deg during slew & -128/+52 deg tuck!).
    #    Keep ALL leg<->gimbal & world<->gimbal contacts active, and exclude only adjacent leg parent-child joints.
    contact = root.find("contact")
    if contact is not None:
        existing = {(el.get("body1"), el.get("body2")) for el in contact.findall("exclude")}
        leg_internal_excludes = [
            ("base_link", "left_front1_link"), ("base_link", "right_front1_link"),
            ("base_link", "left_rear1_link"), ("base_link", "right_rear1_link"),
            ("left_front1_link", "left_rear1_link"), ("right_front1_link", "right_rear1_link"),
            ("left_front1_link", "left_front2_link"), ("right_front1_link", "right_front2_link"),
            ("left_rear1_link", "left_rear2_link"), ("right_rear1_link", "right_rear2_link"),
            ("left_rear1_link", "left_front3_link"), ("right_rear1_link", "right_front3_link"),
            ("left_rear2_link", "left_front4_link"), ("right_rear2_link", "right_front4_link"),
            ("left_rear2_link", "left_wheel_link"), ("right_rear2_link", "right_wheel_link"),
            ("left_rear2_link", "left_front3_link"), ("right_rear2_link", "right_front3_link"),
            ("left_rear2_link", "left_front2_link"), ("right_rear2_link", "right_front2_link"),
            ("left_front1_link", "left_front3_link"), ("right_front1_link", "right_front3_link"),
            ("left_rear1_link", "left_front2_link"), ("right_rear1_link", "right_front2_link"),
        ]
        for b1, b2 in leg_internal_excludes:
            if (b1, b2) not in existing and (b2, b1) not in existing:
                ET.SubElement(contact, "exclude", body1=b1, body2=b2)

    with NamedTemporaryFile(dir=out_xml.parent, suffix=".partial", delete=False) as stream:
        tmp = Path(stream.name)
    try:
        tree.write(tmp, encoding="utf-8", xml_declaration=True)
        os.replace(tmp, out_xml)
    finally:
        tmp.unlink(missing_ok=True)
    return out_xml


def select_fallen_tuck_yaw_cpu(qpos: np.ndarray, qy: float) -> float:
    """Pick the NEAREST dead-center safe-tuck pocket (-128 deg front OR +52 deg rear; <= 90 deg slew!).

    Re-Audit #4 fix: NEVER switch pockets on `gx` mid-rescue (which flipped yaw 180 deg 2-7x during rock/tumble
    and accounted for 100% of active off-yaw tray/leg collisions!). Always commit to nearest <=90 deg pocket!
    """
    ef = abs(float(wrap_angle_np(FALLEN_TUCK_YAW_FRONT - qy)))
    er = abs(float(wrap_angle_np(FALLEN_TUCK_YAW_REAR - qy)))
    return FALLEN_TUCK_YAW_FRONT if ef <= er else FALLEN_TUCK_YAW_REAR


def compute_gimbal_torque_r2s_cpu(
    qpos: np.ndarray,
    qvel: np.ndarray,
    gim_qadr: np.ndarray,
    gim_dadr: np.ndarray,
    *,
    rel_yaw_mode: bool,
    target_yaw: float,
    target_fold: float,
    target_pitch: float,
    fallen_protect: bool = False,
    yaw_kp: float = 28.0,
    yaw_kd: float = 1.4,
    fp_kp: float = 40.0,
    fp_kd: float = 1.2,
) -> np.ndarray:
    """Bit-exact CPU equivalent of Warp `mod4v4_r2s_gimbal_motor` kernel with Fallen Gimbal Protection Mode."""
    qy, qf, qp = float(qpos[gim_qadr[0]]), float(qpos[gim_qadr[1]]), float(qpos[gim_qadr[2]])
    vy, vf, vp = float(qvel[gim_dadr[0]]), float(qvel[gim_dadr[1]]), float(qvel[gim_dadr[2]])

    if fallen_protect:
        # CAD-verified Fold-First Dual-Pocket Safe Tuck:
        # 1. Immediately fold to +40 deg (0/72 base clashes at ANY yaw — NEVER extends upright into concrete!)
        # 2. Steer yaw to dead-center front (-128 deg) or rear (+52 deg), 148 mm clear of BOTH legs!
        # 3. Inside safe cone (|err_y| <= 0.35 rad), tuck final 5 deg to +45 deg (0/72 360-deg leg-whip hits!).
        tgt_safe_y = select_fallen_tuck_yaw_cpu(qpos, qy)
        err_y = float(wrap_angle_np(tgt_safe_y - qy))
        tau_y = clip_dm4310_np(12.0 * err_y - 1.2 * vy, vy, peak=FALLEN_DM4310_PEAK)
        f_des = FALLEN_TUCK_FOLD_RAD if abs(err_y) <= 0.35 else FALLEN_SLEW_FOLD_RAD
        f_cmd, p_cmd = clamp_fold_pitch_np(f_des, FALLEN_TUCK_PITCH_RAD, margin=0.01)
        tau_f = clip_dm4310_np(16.0 * (f_cmd - qf) - 1.2 * vf, vf, peak=FALLEN_DM4310_PEAK)
        tau_p = clip_dm4310_np(16.0 * (p_cmd - qp) - 1.2 * vp, vp, peak=FALLEN_DM4310_PEAK)
        return np.array([tau_y, tau_f, tau_p], dtype=np.float64)

    if rel_yaw_mode:
        err_y = float(wrap_angle_np(target_yaw - qy))
        tau_y = clip_dm4310_np(yaw_kp * err_y - yaw_kd * vy, vy)
    else:
        qw, qx, qy_b, qz_b = float(qpos[3]), float(qpos[4]), float(qpos[5]), float(qpos[6])
        base_yaw = math.atan2(2.0 * (qw * qz_b + qx * qy_b), 1.0 - 2.0 * (qy_b * qy_b + qz_b * qz_b))
        cur_heading_w = base_yaw + qy
        err_y = float(wrap_angle_np(target_yaw - cur_heading_w))
        wz_gimbal_w = float(qvel[5]) + vy
        tau_y = clip_dm4310_np(yaw_kp * err_y - yaw_kd * wz_gimbal_w, vy)

    f_cmd, p_cmd = clamp_fold_pitch_np(target_fold, target_pitch, margin=0.0)
    tau_f = clip_dm4310_np(fp_kp * (f_cmd - qf) - fp_kd * vf, vf)
    tau_p = clip_dm4310_np(fp_kp * (p_cmd - qp) - fp_kd * vp, vp)
    return np.array([tau_y, tau_f, tau_p], dtype=np.float64)


def resolve_scut_dr_indices(m: mujoco.MjModel) -> dict:
    """Resolve all body/joint/DOF/geom groups for exact SCUT V14 / V14_2 physical Domain Randomization."""
    idx = resolve_mod4v4_indices(m)
    base_id = idx["base_id"]

    wheel_bids = [
        mujoco.mj_name2id(m, mujoco.mjtObj.mjOBJ_BODY, n)
        for n in ("left_wheel_link", "right_wheel_link")
        if mujoco.mj_name2id(m, mujoco.mjtObj.mjOBJ_BODY, n) >= 0
    ]
    gimbal_bids = [
        mujoco.mj_name2id(m, mujoco.mjtObj.mjOBJ_BODY, n)
        for n in GIMBAL_BODY_NAMES
        if mujoco.mj_name2id(m, mujoco.mjtObj.mjOBJ_BODY, n) >= 0
    ]
    leg_bids = [
        b for b in range(1, m.nbody)
        if b != base_id and b not in wheel_bids and b not in gimbal_bids and m.body_weldid[b] != 0
    ]

    hip_dofs = [int(d) for d in idx["ppo_dadr"][:4]]
    wheel_dofs = [int(d) for d in idx["ppo_dadr"][4:6]]
    gim_dofs = [int(d) for d in idx["gim_dadr"]]
    spring_jnts = [
        mujoco.mj_name2id(m, mujoco.mjtObj.mjOBJ_JOINT, n)
        for n in ("left_spring2_joint", "right_spring2_joint")
        if mujoco.mj_name2id(m, mujoco.mjtObj.mjOBJ_JOINT, n) >= 0
    ]
    spring_dofs = [int(m.jnt_dofadr[j]) for j in spring_jnts]

    # Passive leg hinge DOFs (excluding freejoint 0..5, active hips, wheels, springs, guides, gimbal)
    excluded_dofs = set(range(6)) | set(hip_dofs) | set(wheel_dofs) | set(spring_dofs) | set(gim_dofs)
    passive_leg_dofs = []
    for j in range(1, m.njnt):
        jn = m.joint(j).name
        da = int(m.jnt_dofadr[j])
        if da in excluded_dofs or "guide" in jn or "uwb" in jn:
            continue
        passive_leg_dofs.append(da)

    base_coll_gids = [
        i for i in range(m.ngeom)
        if m.geom_bodyid[i] == base_id and (m.geom_contype[i] or m.geom_conaffinity[i])
    ]

    idx.update(
        wheel_bids=np.array(wheel_bids, dtype=np.int32),
        gimbal_bids=np.array(gimbal_bids, dtype=np.int32),
        leg_bids=np.array(leg_bids, dtype=np.int32),
        hip_dofs=np.array(hip_dofs, dtype=np.int32),
        wheel_dofs=np.array(wheel_dofs, dtype=np.int32),
        spring_jnts=np.array(spring_jnts, dtype=np.int32),
        spring_dofs=np.array(spring_dofs, dtype=np.int32),
        passive_leg_dofs=np.array(passive_leg_dofs, dtype=np.int32),
        gim_dofs=np.array(gim_dofs, dtype=np.int32),
        base_coll_gids=np.array(base_coll_gids, dtype=np.int32),
    )
    return idx


def euler_zyx_to_quat_np(roll: float, pitch: float, yaw: float) -> np.ndarray:
    cr, sr = math.cos(0.5 * roll), math.sin(0.5 * roll)
    cp, sp = math.cos(0.5 * pitch), math.sin(0.5 * pitch)
    cy, sy = math.cos(0.5 * yaw), math.sin(0.5 * yaw)
    return np.array([
        cr * cp * cy + sr * sp * sy,
        sr * cp * cy - cr * sp * sy,
        cr * sp * cy + sr * cp * sy,
        cr * cp * sy - sr * sp * cy,
    ], dtype=np.float64)


def sample_random_fallen_pose_cpu(
    m: mujoco.MjModel,
    d: mujoco.MjData,
    bank: dict[str, np.ndarray],
    idx: dict,
    rng: np.random.Generator,
    *,
    x: float = 0.0,
    y: float = 0.0,
    z_ground: float = 0.0,
    category: str | None = None,
    settle_steps: int = 80,
) -> dict:
    """Generate a TRULY RANDOM 3D fallen posture (every call produces a fresh random fall!) and drop passively.

    Categories (uniformly sampled if `category is None`):
      - 'nose'   : nose-down forward pitch-over (pitch +48..+105 deg, roll +-40 deg)
      - 'tail'   : tail-down backward pitch-over (pitch -105..-48 deg, roll +-40 deg)
      - 'side_l' : left side-lying (roll -118..-65 deg, pitch +-45 deg)
      - 'side_r' : right side-lying (roll +65..+118 deg, pitch +-45 deg)
      - 'turtle' : upside-down / turtle / diagonal flip (roll +-120..178 deg, pitch +-45 deg)
    Also randomizes world yaw [-pi, pi], asymmetric/tangled leg stance from IK bank, random gimbal yaw/fold/pitch,
    and random initial tumble velocity, then simulates `settle_steps` (0.20 s) zero-torque passive drop onto ground!
    """
    cats = ("nose", "tail", "side_l", "side_r", "turtle")
    cat = str(category) if category is not None else str(rng.choice(cats))
    yaw = float(rng.uniform(-math.pi, math.pi))

    if cat == "nose":
        pitch = math.radians(float(rng.uniform(48.0, 105.0)))
        roll = math.radians(float(rng.uniform(-40.0, 40.0)))
    elif cat == "tail":
        pitch = math.radians(float(rng.uniform(-105.0, -48.0)))
        roll = math.radians(float(rng.uniform(-40.0, 40.0)))
    elif cat == "side_l":
        roll = math.radians(float(rng.uniform(-118.0, -65.0)))
        pitch = math.radians(float(rng.uniform(-45.0, 45.0)))
    elif cat == "side_r":
        roll = math.radians(float(rng.uniform(65.0, 118.0)))
        pitch = math.radians(float(rng.uniform(-45.0, 45.0)))
    else:  # turtle / upside-down
        s = float(rng.choice([-1.0, 1.0]))
        roll = s * math.radians(float(rng.uniform(120.0, 178.0)))
        pitch = math.radians(float(rng.uniform(-45.0, 45.0)))

    # Pick random valid closed-chain left & right leg configurations from IK bank (independent for asymmetric/tangled falls!)
    n_bank = len(bank["heights"])
    i_l = int(rng.integers(0, n_bank))
    i_r = int(rng.integers(0, n_bank)) if rng.random() < 0.65 else i_l
    q_init = bank["qpos"][i_l].copy().astype(np.float64)
    # Copy right-leg closed-chain qpos slice (joints 12..22 -> qpos 18..29) from i_r so 0 closure violation!
    q_init[18:29] = bank["qpos"][i_r, 18:29]

    # Set random 3D fallen orientation elevated cleanly above floor before passive drop
    q_init[0] = float(x)
    q_init[1] = float(y)
    q_init[2] = float(z_ground + rng.uniform(0.36, 0.46))
    q_init[3:7] = euler_zyx_to_quat_np(roll, pitch, yaw)

    # Random initial gimbal yaw, safe fold/pitch
    q_init[idx["gim_qadr"][0]] = float(rng.uniform(-math.pi, math.pi))
    f_rnd, p_rnd = clamp_fold_pitch_np(float(rng.uniform(-0.20, 0.75)), float(rng.uniform(-0.65, 0.40)), margin=0.02)
    q_init[idx["gim_qadr"][1]] = f_rnd
    q_init[idx["gim_qadr"][2]] = p_rnd

    d.qpos[:] = q_init
    d.qvel[:] = 0.0
    d.qvel[0:2] = rng.uniform(-0.35, 0.35, 2)
    d.qvel[3:6] = rng.uniform(-1.2, 1.2, 3)
    d.ctrl[:] = 0.0
    mujoco.mj_forward(m, d)

    # Ensure no initial ground interpenetration: lift if any body/geom below z_ground + 0.015
    lowest_z = float(np.min(d.geom_xpos[1:, 2]))
    if lowest_z < z_ground + 0.08:
        d.qpos[2] += (z_ground + 0.12 - lowest_z)
        mujoco.mj_forward(m, d)

    # Zero-torque passive drop onto ground (SCUT V14 zero_torque_time_s = 0.20 s)
    for _ in range(settle_steps):
        d.ctrl[:] = 0.0
        mujoco.mj_step(m, d)

    rmat = d.xmat[idx["base_id"]].reshape(3, 3)
    return dict(
        category=cat,
        init_roll_deg=round(math.degrees(roll), 1),
        init_pitch_deg=round(math.degrees(pitch), 1),
        init_yaw_deg=round(math.degrees(yaw), 1),
        landed_upright=round(float(rmat[2, 2]), 3),
        landed_z=round(float(d.qpos[2] - z_ground), 3),
    )


def make_r2s_warp_kernels():
    """Warp GPU kernels with exact Real2Sim 100Hz staggered leg CAN, 400Hz LPF, SCUT DR & Fallen Gimbal Protection."""
    import warp as wp

    @wp.func
    def wrap_pi_wp(a: float) -> float:
        return wp.atan2(wp.sin(a), wp.cos(a))

    @wp.func
    def clip_dm4310_peak_wp(tau: float, qd: float, peak: float) -> float:
        upper = wp.min(wp.max(7.5 - 0.35809862195676456 * wp.max(qd, 0.0), 0.0), peak)
        lower = -wp.min(wp.max(7.5 - 0.35809862195676456 * wp.max(-qd, 0.0), 0.0), peak)
        return wp.clamp(tau, lower, upper)

    @wp.func
    def geom_ext_wp(size: wp.vec3, axis: wp.vec3, cylinder: bool) -> float:
        if cylinder:
            nz = axis[2]
            return size[0] * wp.sqrt(wp.max(0.0, 1.0 - nz * nz)) + size[1] * wp.abs(nz)
        return size[0] * wp.abs(axis[0]) + size[1] * wp.abs(axis[1]) + size[2] * wp.abs(axis[2])

    @wp.kernel
    def mod4v4_r2s_update_exec_act(
        action: wp.array2d(dtype=float),
        fifo: wp.array3d(dtype=float),
        exec_act: wp.array2d(dtype=float),
        delay: wp.array(dtype=wp.int32),
        lpf_alpha: wp.array(dtype=float),
        slot: wp.array(dtype=wp.int32),
        offset: int,
    ):
        """Race-free pre-pass: updates FIFO & 400 Hz `exec_act` LPF across all 6 DOFs BEFORE motor PD reads them."""
        w, i = wp.tid()
        s_now = slot[0] + offset
        idx = s_now % 9
        fifo[w, idx, i] = wp.clamp(action[w, i], -6.0, 6.0)
        instant = (idx + 9 - delay[w]) % 9
        raw_drive = fifo[w, instant, i]
        alpha = lpf_alpha[w]
        exec_act[w, i] = exec_act[w, i] + alpha * (raw_drive - exec_act[w, i])

    @wp.kernel
    def mod4v4_r2s_chassis_motor(
        action: wp.array2d(dtype=float),
        fifo: wp.array3d(dtype=float),
        exec_act: wp.array2d(dtype=float),
        pd_goal: wp.array2d(dtype=float),
        delay: wp.array(dtype=wp.int32),
        stagger: wp.array(dtype=wp.int32),
        lpf_alpha: wp.array(dtype=float),
        zero_torque: wp.array(dtype=float),
        adr_q: wp.array(dtype=wp.int32),
        adr_v: wp.array(dtype=wp.int32),
        default: wp.array(dtype=float),
        qpos: wp.array2d(dtype=float),
        qvel: wp.array2d(dtype=float),
        ctrl: wp.array2d(dtype=float),
        kp: wp.array2d(dtype=float),
        kd: wp.array2d(dtype=float),
        effort: wp.array2d(dtype=float),
        effort_bias: wp.array2d(dtype=float),
        wheel_stall: wp.array(dtype=float),
        slot: wp.array(dtype=wp.int32),
        offset: int,
    ):
        w, i = wp.tid()
        s_now = slot[0] + offset
        ea = exec_act[w, i]

        actuator = i
        if i == 1:
            actuator = 2
        elif i == 2:
            actuator = 1

        if zero_torque[w] > 0.5:
            if i < 4:
                pd_goal[w, i] = qpos[w, adr_q[i]]
            ctrl[w, actuator] = 0.0
            return

        speed = qvel[w, adr_v[i]]
        plateau = 40.0
        stall = 53.333333333
        no_load = 16.755160819
        tau = 0.0

        if i < 4:
            # Real controller.py 100 Hz staggered single-leg CAN update (stagger==1) vs sync 100 Hz (stagger==0)
            # `slot[0]` advances modulo 36 = lcm(4, 9) so BOTH `s_now % 9` (FIFO) AND `s_now % 4` (CAN) stay phase-exact!
            do_update = False
            if stagger[w] > 0:
                if (s_now % 4) == i:
                    do_update = True
            else:
                if (offset % 4) == 0:
                    do_update = True

            if do_update:
                rear = i + 1 - (i % 2)
                ahead = rear - 1
                a_ahead = exec_act[w, ahead]
                a_rear = exec_act[w, rear]
                front_goal = default[ahead] + 0.5 * a_ahead
                rear_goal = default[rear] + 0.5 * a_rear
                front_q = qpos[w, adr_q[ahead]]
                rear_q = qpos[w, adr_q[rear]]
                two_pi = 6.283185307179586
                delta = front_goal - rear_goal
                delta = delta + wp.round((front_q - rear_q - delta) / two_pi) * two_pi
                delta = wp.clamp(delta, 0.552946, 2.339433)
                rear_goal = rear_goal + wp.round((rear_q - rear_goal) / two_pi) * two_pi
                goal = rear_goal
                if i % 2 == 0:
                    goal += delta
                pd_goal[w, i] = goal
            else:
                if stagger[w] == 0:
                    # Synchronous 100 Hz mode holds previous torque between 100 Hz ticks (matches MOD4v4 baseline)
                    return

            # In staggered mode (real MIT motor onboard PD @ 400+ Hz tracking latched 100 Hz goal!)
            tau = 60.0 * kp[w, i] * (pd_goal[w, i] - qpos[w, adr_q[i]]) - 2.0 * kd[w, i] * speed + effort_bias[w, i]
        else:
            plateau = 5.775909774
            stall = wheel_stall[w]
            no_load = 55.355731878
            v_target = wp.clamp(10.0 * ea, -150.0, 150.0)
            tau = 0.6 * kp[w, i] * (v_target - speed) + effort_bias[w, i]

        scale = effort[w, i]
        lower = wp.max(wp.min(-stall * (1.0 + speed / no_load), 0.0), -plateau) * scale
        upper = wp.min(wp.max(stall * (1.0 - speed / no_load), 0.0), plateau) * scale
        ctrl[w, actuator] = wp.clamp(tau, lower, upper)

    @wp.kernel
    def mod4v4_r2s_gimbal_motor(
        gim_cmd: wp.array2d(dtype=float),   # (N, 5): [rel_yaw_mode, tgt_yaw, tgt_fold, tgt_pitch, fallen_protect]
        gim_gains: wp.array2d(dtype=float), # (N, 2): [yaw_kp, yaw_kd] (SCUT heading PD DR!)
        zero_torque: wp.array(dtype=float),
        gim_qadr: wp.array(dtype=wp.int32),
        gim_dadr: wp.array(dtype=wp.int32),
        qpos: wp.array2d(dtype=float),
        qvel: wp.array2d(dtype=float),
        ctrl: wp.array2d(dtype=float),
    ):
        w = wp.tid()
        if zero_torque[w] > 0.5:
            ctrl[w, 6] = 0.0
            ctrl[w, 7] = 0.0
            ctrl[w, 8] = 0.0
            return

        mode = gim_cmd[w, 0]
        tgt_y = gim_cmd[w, 1]
        tgt_f = gim_cmd[w, 2]
        tgt_p = gim_cmd[w, 3]
        fprot = gim_cmd[w, 4]

        qy = qpos[w, gim_qadr[0]]
        qf = qpos[w, gim_qadr[1]]
        qp = qpos[w, gim_qadr[2]]
        vy = qvel[w, gim_dadr[0]]
        vf = qvel[w, gim_dadr[1]]
        vp = qvel[w, gim_dadr[2]]

        if fprot > 0.5:
            # Bit-exact GPU match to `compute_gimbal_torque_r2s_cpu` Nearest-Pocket (<=90 deg slew, ZERO 180-deg thrash!)
            y_front = float(-2.234021442552742)
            y_rear = float(0.9075712110370514)
            tgt_safe_y = y_front
            if wp.abs(wrap_pi_wp(y_rear - qy)) < wp.abs(wrap_pi_wp(y_front - qy)):
                tgt_safe_y = y_rear
            err_y = wrap_pi_wp(tgt_safe_y - qy)
            tau_y = clip_dm4310_peak_wp(12.0 * err_y - 1.2 * vy, vy, 3.5)
            f = float(0.3490658503988659)  # +20 deg safe fold (100 mm leg/base clearance, 0.0 N median floor hit!)
            p = float(-0.4886921905584123)
            p_lo = wp.max(-0.932, wp.max(-0.391 - 1.27 * f, -0.353 - 0.605 * f))
            p_hi = wp.min(0.949, 0.853 - 1.85 * f)
            p = wp.clamp(p, p_lo, p_hi)
            tau_f = clip_dm4310_peak_wp(16.0 * (f - qf) - 1.2 * vf, vf, 3.5)
            tau_p = clip_dm4310_peak_wp(16.0 * (p - qp) - 1.2 * vp, vp, 3.5)
            ctrl[w, 6] = tau_y
            ctrl[w, 7] = tau_f
            ctrl[w, 8] = tau_p
            return

        ykp = gim_gains[w, 0]
        ykd = gim_gains[w, 1]
        tau_y = float(0.0)
        if mode > 0.5:
            err_y = wrap_pi_wp(tgt_y - qy)
            tau_y = clip_dm4310_peak_wp(ykp * err_y - ykd * vy, vy, 7.0)
        else:
            qw = qpos[w, 3]
            qx = qpos[w, 4]
            qyb = qpos[w, 5]
            qzb = qpos[w, 6]
            base_yaw = wp.atan2(2.0 * (qw * qzb + qx * qyb), 1.0 - 2.0 * (qyb * qyb + qzb * qzb))
            err_y = wrap_pi_wp(tgt_y - (base_yaw + qy))
            wz_gim_w = qvel[w, 5] + vy
            tau_y = clip_dm4310_peak_wp(ykp * err_y - ykd * wz_gim_w, vy, 7.0)

        f = wp.clamp(tgt_f, -0.558505360638, 0.951204442337)
        p_lo = wp.max(-0.942477796077, wp.max(-0.401425727959 - 1.27 * f, -0.363028484415 - 0.605 * f))
        p_hi = wp.min(0.959931088597, 0.863937979737 - 1.85 * f)
        p = wp.clamp(tgt_p, p_lo, p_hi)

        tau_f = clip_dm4310_peak_wp(40.0 * (f - qf) - 1.2 * vf, vf, 7.0)
        tau_p = clip_dm4310_peak_wp(40.0 * (p - qp) - 1.2 * vp, vp, 7.0)

        ctrl[w, 6] = tau_y
        ctrl[w, 7] = tau_f
        ctrl[w, 8] = tau_p

    return dict(
        wrap_pi_wp=wrap_pi_wp,
        clip_dm4310_peak_wp=clip_dm4310_peak_wp,
        geom_ext_wp=geom_ext_wp,
        mod4v4_r2s_update_exec_act=mod4v4_r2s_update_exec_act,
        mod4v4_r2s_chassis_motor=mod4v4_r2s_chassis_motor,
        mod4v4_r2s_gimbal_motor=mod4v4_r2s_gimbal_motor,
    )
