"""4,096-World Real-to-Sim Calibrated `mujoco_warp` GPU Environment — R2S-DR v2 (Adversarial Hardening)
for Non-Gimbal MOD4v3-HW300N60-SCUT-V14.

Upgrades R2S-DR v1 with ALL 6 targeted Real-to-Sim hardware hardening mechanisms directly derived
from the 29 Orin NX real-robot logs (`real2sim_nx_20261205`):
  DR-1: L/R Hardware Asymmetry
        - Independent L/R gas-spring stiffness/force spread (+-10%)
        - Per-joint leg encoder zero-offset DR (+-0.030 rad, affects BOTH obs and drive-side PD target!)
        - Independent L/R tire friction asymmetry (+-15%)
  DR-2: Asymmetric Wheel Braking Efficiency
        - Distinct `wh_brk_gain in [0.55, 0.96]` when `tau_cmd * qd < 0` (matches real 0.47-0.70 braking lag/loss!)
  DR-3: Dynamic Step-by-Step Bus Jitter & Stochastic Packet Drop
        - Per-50Hz step jitter on `act_delay` (+-1..2 slots up to 35ms age) and `can_delay` (+-1 slot)
        - 2.5% per-tick stochastic IMU/encoder frame hold (models `Lost fresh six-axis / IMU feedback`)
  DR-4: Coupled Battery Voltage Sag & Motor Thermal Derating
        - 25-30% low-voltage/hot-ESC cohort (`v_scale in [0.80, 0.92]` simultaneously dropping
          `wh_noload`, `wh_stall`, `wh_plateau`, and `leg_plateau` -> models `ESC1=0x9` sag!)
  DR-5: `STANDUP -> E0` Rough Handoff Initial-State Cohort
        - 18% rough handoff spawns: `pitch0 in +-16 deg`, `roll0 in +-8 deg`, `wy0 in +-1.6 rad/s`,
          `vx0 in +-1.0 m/s` (matching real standup transition logs!)
  DR-6: Floor Micro-Slope Gravity Disturbance & Wider IMU Mounting Bias
        - Per-world continuous slope force `M*g*sin(slope)` (`+-2.5 deg`) via `xfrc_applied`
        - Wider IMU mounting bias (`pitch +-1.8 deg`, `roll +-1.5 deg`)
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


@wp.kernel
def r2s_motor_v2_kernel(
    action: wp.array2d(dtype=float),
    act_fifo: wp.array3d(dtype=float),       # (N, 12, 6)
    tau_fifo: wp.array3d(dtype=float),       # (N, 8, 6)
    p_des_hold: wp.array2d(dtype=float),     # (N, 4)
    wh_tau_filt: wp.array2d(dtype=float),    # (N, 2)
    act_delay: wp.array(dtype=wp.int32),     # (N,) 0..7 (dynamic per-step jittered!)
    can_delay: wp.array(dtype=wp.int32),     # (N,) 0..5 (dynamic per-step jittered!)
    leg_phase: wp.array(dtype=wp.int32),     # (N,) 0..3
    adr_q: wp.array(dtype=wp.int32),         # (6,)
    adr_v: wp.array(dtype=wp.int32),         # (6,)
    act_ids: wp.array(dtype=wp.int32),       # (6,)
    default_q: wp.array(dtype=float),        # (6,)
    q_zero_off: wp.array2d(dtype=float),     # (N, 4) DR-1 physical encoder zero offset (rad)!
    qpos: wp.array2d(dtype=float),
    qvel: wp.array2d(dtype=float),
    ctrl: wp.array2d(dtype=float),
    leg_kp: wp.array2d(dtype=float),         # (N, 4)
    leg_kd: wp.array2d(dtype=float),         # (N, 4)
    leg_gain: wp.array2d(dtype=float),       # (N, 4)
    leg_plateau: wp.array(dtype=float),      # (N,) (DR-4 battery sag coupled!)
    wh_kd: wp.array2d(dtype=float),          # (N, 2)
    wh_lpf_alpha: wp.array(dtype=float),     # (N,)
    wh_gain: wp.array2d(dtype=float),        # (N, 2) driving efficiency
    wh_brk_gain: wp.array2d(dtype=float),    # (N, 2) DR-2 braking efficiency when tau*qd < 0!
    wh_stall: wp.array(dtype=float),         # (N,) (DR-4 sag coupled!)
    wh_noload: wp.array(dtype=float),        # (N,) (DR-4 sag coupled!)
    wh_plateau: wp.array(dtype=float),       # (N,) (DR-4 sag coupled!)
    stagger_legs: wp.array(dtype=wp.int32),  # (N,)
    slot_act: wp.array(dtype=wp.int32),      # (1,) mod 12
    slot_tau: wp.array(dtype=wp.int32),      # (1,) mod 8
    tick_ctr: wp.array(dtype=wp.int32),      # (1,)
    offset: int,
    tau_out: wp.array2d(dtype=float),        # (N, 6)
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
            # Encoder reads physical q + zero_offset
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

        # 20 kHz drive-side PD uses encoder reading (q_phys + q_zero_off)!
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

        # DR-2: Asymmetric driving vs braking wheel efficiency!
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
def r2s_frame_v2_kernel(
    qpos: wp.array2d(dtype=float),
    qvel: wp.array2d(dtype=float),
    site_xpos: wp.array2d(dtype=wp.vec3),
    site_a: wp.array(dtype=wp.int32),
    site_b: wp.array(dtype=wp.int32),
    n_pairs: int,
    adr_v: wp.array(dtype=wp.int32),
    gyro_lpf_alpha: wp.array(dtype=float),
    gyro_filt: wp.array2d(dtype=float),
    stats: wp.array2d(dtype=float),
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

    w_abs = wp.max(wp.abs(qvel[w, adr_v[4]]), wp.abs(qvel[w, adr_v[5]]))
    if w_abs > stats[w, 1]:
        stats[w, 1] = w_abs

    tl2 = float(0.0)
    qdd2 = float(0.0)
    for j in range(4):
        t = tau_out[w, j]
        tl2 = tl2 + t * t
        v_now = qvel[w, adr_v[j]]
        dv = (v_now - prev_qd_leg[w, j]) * 400.0
        qdd2 = qdd2 + dv * dv
        prev_qd_leg[w, j] = v_now
    tw2 = tau_out[w, 4] * tau_out[w, 4] + tau_out[w, 5] * tau_out[w, 5]
    stats[w, 2] = stats[w, 2] + tl2 * 0.125
    stats[w, 3] = stats[w, 3] + tw2 * 0.125
    stats[w, 4] = stats[w, 4] + qdd2 * 0.125


class Mod4v3Real2SimWarpEnv:
    """4,096-world Real-to-Sim R2S-DR v2 GPU environment for non-gimbal MOD4v3 E0."""

    OBS_DIM = 35
    ACT_DIM = 6
    PRIV_DIM = 76  # obs(35) + privileged_extra(41)

    def __init__(
        self,
        xml_source: str | Path,
        cache_dir: str | Path,
        num_envs: int = 4096,
        device: str = "cuda:0",
        profile: str = "real_focused",
        seed: int = 20261205,
        episode_len: int = 400,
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

        self.qadr_np = np.array([self.m_cpu.jnt_qposadr[mujoco.mj_name2id(self.m_cpu, mujoco.mjtObj.mjOBJ_JOINT, n)] for n in ACTIVE_JNTS], dtype=np.int32)
        self.vadr_np = np.array([self.m_cpu.jnt_dofadr[mujoco.mj_name2id(self.m_cpu, mujoco.mjtObj.mjOBJ_JOINT, n)] for n in ACTIVE_JNTS], dtype=np.int32)
        self.act_ids_np = np.array([mujoco.mj_name2id(self.m_cpu, mujoco.mjtObj.mjOBJ_ACTUATOR, n) for n in ACT_NAMES], dtype=np.int32)
        self.site_a_np = np.array([mujoco.mj_name2id(self.m_cpu, mujoco.mjtObj.mjOBJ_SITE, a) for a, _ in CLOSURE_SITE_PAIRS], dtype=np.int32)
        self.site_b_np = np.array([mujoco.mj_name2id(self.m_cpu, mujoco.mjtObj.mjOBJ_SITE, b) for _, b in CLOSURE_SITE_PAIRS], dtype=np.int32)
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
            self.d = mjw.put_data(m_init, d_init, nworld=self.n, nconmax=28, njmax=140)

            self.p = wp.to_torch(self.d.qpos)
            self.v = wp.to_torch(self.d.qvel)
            self.xfrc = wp.to_torch(self.d.xfrc_applied)  # (N, nbody, 6) for DR-6 continuous slope force!

            self.action = torch.zeros(self.n, 6, device=self.device)
            self.previous = torch.zeros(self.n, 6, device=self.device)
            self.act_fifo = torch.zeros(self.n, 12, 6, device=self.device)
            self.tau_fifo = torch.zeros(self.n, 8, 6, device=self.device)
            self.p_des_hold = torch.zeros(self.n, 4, device=self.device)
            self.wh_tau_filt = torch.zeros(self.n, 2, device=self.device)
            self.tau_out = torch.zeros(self.n, 6, device=self.device)
            self.gyro_filt = torch.zeros(self.n, 3, device=self.device)
            self.prev_qd_leg = torch.zeros(self.n, 4, device=self.device)
            self.stats = torch.zeros(self.n, 6, device=self.device)

            # Per-episode & per-step DR v2 tensors
            self.act_delay_base = torch.full((self.n,), 2, dtype=torch.int32, device=self.device)
            self.can_delay_base = torch.full((self.n,), 2, dtype=torch.int32, device=self.device)
            self.act_delay = torch.full((self.n,), 2, dtype=torch.int32, device=self.device)
            self.can_delay = torch.full((self.n,), 2, dtype=torch.int32, device=self.device)
            self.leg_phase = torch.zeros(self.n, dtype=torch.int32, device=self.device)
            self.stagger_legs = torch.ones(self.n, dtype=torch.int32, device=self.device)

            self.q_zero_off = torch.zeros(self.n, 4, device=self.device)         # DR-1
            self.leg_kp = torch.full((self.n, 4), 60.0, device=self.device)
            self.leg_kd = torch.full((self.n, 4), 1.2, device=self.device)
            self.leg_gain = torch.ones(self.n, 4, device=self.device)
            self.leg_plateau = torch.full((self.n,), 36.0, device=self.device)
            self.wh_kd = torch.full((self.n, 2), 0.50, device=self.device)
            self.wh_lpf_alpha = torch.full((self.n,), 0.50, device=self.device)
            self.wh_gain = torch.full((self.n, 2), 0.92, device=self.device)
            self.wh_brk_gain = torch.full((self.n, 2), 0.80, device=self.device) # DR-2
            self.wh_stall = torch.full((self.n,), 13.5, device=self.device)
            self.wh_noload = torch.full((self.n,), 54.8, device=self.device)
            self.wh_plateau = torch.full((self.n,), 5.30, device=self.device)
            self.v_sag = torch.ones(self.n, device=self.device)                  # DR-4
            self.gyro_lpf_alpha = torch.full((self.n,), 0.28, device=self.device)
            self.imu_pitch_bias = torch.zeros(self.n, device=self.device)        # DR-6
            self.imu_roll_bias = torch.zeros(self.n, device=self.device)         # DR-6
            self.slope_x_rad = torch.zeros(self.n, device=self.device)           # DR-6
            self.slope_y_rad = torch.zeros(self.n, device=self.device)           # DR-6
            self.obs_drop_flag = torch.zeros(self.n, device=self.device)         # DR-3
            self.last_sensor_slice = torch.zeros(self.n, 18, device=self.device) # obs[4:22] hold buffer

            self.slot_act = torch.zeros(1, dtype=torch.int32, device=self.device)
            self.slot_tau = torch.zeros(1, dtype=torch.int32, device=self.device)
            self.tick_ctr = torch.zeros(1, dtype=torch.int32, device=self.device)

            self.cohort = torch.zeros(self.n, dtype=torch.long, device=self.device)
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
                wp.array(self.site_a_np, dtype=wp.int32),
                wp.array(self.site_b_np, dtype=wp.int32),
                len(CLOSURE_SITE_PAIRS),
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
        """Per-world mechanical DR with DR-1 independent L/R gas-spring & tire-friction asymmetry."""
        N = self.n
        rng = self.np_rng
        if self.profile == "real_focused":
            is_core = rng.random(N) < 0.85
            dx = np.where(is_core, rng.uniform(-0.056, -0.022, N), rng.uniform(-0.022, +0.008, N))
            ms = np.where(is_core, rng.uniform(0.67, 0.92, N), rng.uniform(0.92, 1.08, N))
            ss_mid = rng.uniform(0.93, 1.15, N)
            ss_diff = rng.uniform(-0.10, +0.10, N)  # DR-1: up to +-10% L/R gas-spring mismatch!
            mu_mid = rng.uniform(0.55, 1.05, N)
            mu_diff = rng.uniform(-0.12, +0.12, N)  # DR-1: L/R tire friction asymmetry!
        else:  # wide_robust (ultra-wide adversarial DR v2!)
            is_core = rng.random(N) < 0.65
            dx = np.where(is_core, rng.uniform(-0.058, -0.020, N), rng.uniform(-0.020, +0.015, N))
            ms = np.where(is_core, rng.uniform(0.65, 0.92, N), rng.uniform(0.92, 1.14, N))
            ss_mid = rng.uniform(0.88, 1.22, N)
            ss_diff = rng.uniform(-0.12, +0.12, N)
            mu_mid = rng.uniform(0.48, 1.10, N)
            mu_diff = rng.uniform(-0.15, +0.15, N)

        ss_l = np.clip(ss_mid * (1.0 + ss_diff), 0.78, 1.35)
        ss_r = np.clip(ss_mid * (1.0 - ss_diff), 0.78, 1.35)
        mu_l = np.clip(mu_mid * (1.0 + mu_diff), 0.38, 1.20)
        mu_r = np.clip(mu_mid * (1.0 - mu_diff), 0.38, 1.20)

        dy = rng.uniform(-0.012, 0.012, N)  # Wider lateral CoM asymmetry (matches real +1.4deg roll!)
        dz = rng.uniform(-0.018, 0.018, N)
        iner_s = rng.uniform(0.82, 1.28, N)
        wh_damp = rng.uniform(0.015, 0.050, N)
        wh_fric = rng.uniform(0.010, 0.095, N)
        leg_damp = rng.uniform(0.18, 0.70, N)
        leg_fric = rng.uniform(0.02, 0.18, N)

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

        # DR-1: Independent L/R gas spring stiffness!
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

        # DR-1: Independent L/R tire friction!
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
            wp.launch(r2s_frame_v2_kernel, self.n, self.wp_frame_args)

    def _rand(self, *shape) -> torch.Tensor:
        return torch.rand(shape, generator=self.rng, device=self.device)

    def _sample_commands(self, ids: torch.Tensor, initial: bool = False):
        n = int(ids.numel())
        if n == 0:
            return
        c = self.cohort[ids]
        vx = torch.zeros(n, device=self.device)
        wz = torch.zeros(n, device=self.device)
        h_tgt = self.cmd_h[ids].clone()

        # Cohort 1 (25%): Low/Mid Drive + Sudden Hard Reversals (+-0.45..1.30 m/s)
        m1 = c == 1
        if initial:
            vx1 = (self._rand(n) * 2.0 - 1.0) * 1.25
        else:
            u_rev = self._rand(n)
            rev_mag = 0.45 + 0.85 * self._rand(n)
            cur_sign = torch.where(self.cmd_vx[ids] >= 0.0, -1.0, 1.0)
            vx1 = torch.where(
                u_rev < 0.60,
                cur_sign * rev_mag,
                torch.where(u_rev < 0.85, torch.zeros_like(rev_mag), (self._rand(n) * 2.0 - 1.0) * 1.25),
            )
        wz1 = torch.where(self._rand(n) < 0.55, torch.zeros(n, device=self.device), (self._rand(n) * 2.0 - 1.0) * 1.6)
        vx = torch.where(m1, vx1, vx)
        wz = torch.where(m1, wz1, wz)

        # Cohort 2 (20%): High-Speed Sprint (75% forward +1.0..+2.4 m/s!) & Emergency Brake / Reversal
        m2 = c == 2
        if initial:
            sgn2 = torch.where(self._rand(n) < 0.78, 1.0, -1.0)
            vx2 = sgn2 * torch.where(sgn2 > 0, 1.00 + 1.40 * self._rand(n), 0.90 + 1.15 * self._rand(n))
        else:
            u2 = self._rand(n)
            cur_s = torch.where(self.cmd_vx[ids] >= 0.0, -1.0, 1.0)
            sgn_new = torch.where(self._rand(n) < 0.78, 1.0, -1.0)
            vx_new = sgn_new * torch.where(sgn_new > 0, 1.00 + 1.40 * self._rand(n), 0.90 + 1.15 * self._rand(n))
            vx2 = torch.where(
                u2 < 0.35,
                torch.zeros(n, device=self.device),
                torch.where(u2 < 0.65, cur_s * (0.65 + 0.75 * self._rand(n)), vx_new),
            )
        wz2 = torch.where(self._rand(n) < 0.65, torch.zeros(n, device=self.device), (self._rand(n) * 2.0 - 1.0) * 1.0)
        vx = torch.where(m2, vx2, vx)
        wz = torch.where(m2, wz2, wz)

        # Cohort 3 (20%): Spin-Top & Spin-Translate (+-1.8..7.0 rad/s)
        m3 = c == 3
        sgn3 = torch.where(self._rand(n) < 0.5, 1.0, -1.0)
        u3 = self._rand(n)
        wz3 = sgn3 * torch.where(u3 < 0.50, 1.8 + 1.5 * self._rand(n), 3.3 + 3.7 * self._rand(n))
        vx3 = torch.where(self._rand(n) < 0.45, torch.zeros(n, device=self.device), (self._rand(n) * 2.0 - 1.0) * 0.90)
        vx = torch.where(m3, vx3, vx)
        wz = torch.where(m3, wz3, wz)

        # Cohort 4 (15%): Dynamic Height Cycling (0.20..0.42 m)
        m4 = c == 4
        vx4 = torch.where(self._rand(n) < 0.35, torch.zeros(n, device=self.device), (self._rand(n) * 2.0 - 1.0) * 1.45)
        wz4 = torch.where(self._rand(n) < 0.50, torch.zeros(n, device=self.device), (self._rand(n) * 2.0 - 1.0) * 2.20)
        h4 = 0.20 + 0.22 * self._rand(n)
        vx = torch.where(m4, vx4, vx)
        wz = torch.where(m4, wz4, wz)
        h_tgt = torch.where(m4, h4, h_tgt)

        self.cmd_vx[ids] = vx
        self.cmd_wz[ids] = wz
        self.cmd_h_target[ids] = h_tgt
        self.next_cmd_step[ids] = self.step_count[ids] + (70 + (self._rand(n) * 90.0).long())

    def reset(self, done: torch.Tensor):
        ids = self.index[done]
        n = int(ids.numel())
        if n == 0:
            return

        with wp.ScopedStream(self.warp_stream):
            mjw.reset_data(self.m, self.d, wp.from_torch(done.contiguous(), dtype=wp.bool))

        u_c = self._rand(n)
        coh = torch.where(
            u_c < 0.20, 0,
            torch.where(u_c < 0.45, 1,
                        torch.where(u_c < 0.65, 2,
                                    torch.where(u_c < 0.85, 3, 4))),
        )
        self.cohort[ids] = coh

        u_h = self._rand(n)
        h_init = torch.where(
            u_h < 0.45,
            0.25 + 0.06 * self._rand(n),
            0.20 + 0.22 * self._rand(n),
        )
        if n >= 32:
            h_init[:8] = 0.28
        self.cmd_h[ids] = h_init
        self.cmd_h_target[ids] = h_init

        pick = (self.ik_h[None, :] - h_init[:, None]).abs().argmin(dim=1)
        q_init = self.ik_q[pick].clone()

        # DR-5: 18% Rough STANDUP -> E0 Handoff initial states (+-16 deg pitch, +-8 deg roll, +-1.6 rad/s wy, +-1.0 m/s vx)!
        rough = self._rand(n) < 0.18
        pitch0 = torch.where(
            rough,
            (self._rand(n) * 2.0 - 1.0) * math.radians(16.0),
            (self._rand(n) * 2.0 - 1.0) * math.radians(5.0),
        )
        roll0 = torch.where(
            rough,
            (self._rand(n) * 2.0 - 1.0) * math.radians(8.0),
            (self._rand(n) * 2.0 - 1.0) * math.radians(3.0),
        )
        yaw0 = (self._rand(n) - 0.5) * 2.0 * math.pi
        cy, sy = torch.cos(yaw0 * 0.5), torch.sin(yaw0 * 0.5)
        cp, sp = torch.cos(pitch0 * 0.5), torch.sin(pitch0 * 0.5)
        cr, sr = torch.cos(roll0 * 0.5), torch.sin(roll0 * 0.5)
        q_init[:, 3] = cr * cp * cy + sr * sp * sy
        q_init[:, 4] = sr * cp * cy - cr * sp * sy
        q_init[:, 5] = cr * sp * cy + sr * cp * sy
        q_init[:, 6] = cr * cp * sy - sr * sp * cy
        self.p[ids] = q_init

        self.v[ids] = 0.0
        if rough.any():
            r_ids = ids[rough]
            nr = int(r_ids.numel())
            vx0 = (self._rand(nr) * 2.0 - 1.0) * 1.00
            vy0 = (self._rand(nr) * 2.0 - 1.0) * 0.25
            y_r = yaw0[rough]
            self.v[r_ids, 0] = vx0 * torch.cos(y_r) - vy0 * torch.sin(y_r)
            self.v[r_ids, 1] = vx0 * torch.sin(y_r) + vy0 * torch.cos(y_r)
            self.v[r_ids, 3] = (self._rand(nr) * 2.0 - 1.0) * 0.80
            self.v[r_ids, 4] = (self._rand(nr) * 2.0 - 1.0) * 1.60
            self.v[r_ids, 5] = (self._rand(nr) * 2.0 - 1.0) * 1.20
            self.v[r_ids, self.vadr[4]] = vx0 / WHEEL_R
            self.v[r_ids, self.vadr[5]] = vx0 / WHEEL_R

        # DR-4: Coupled Battery Voltage Sag & Motor Thermal Derating!
        sag_prob = 0.28 if self.profile == "real_focused" else 0.35
        is_sag = self._rand(n) < sag_prob
        v_sag = torch.where(is_sag, 0.80 + 0.13 * self._rand(n), torch.ones(n, device=self.device))
        self.v_sag[ids] = v_sag

        # DR-1: Per-joint encoder zero offset (+-0.028 rad focused, +-0.035 rad wide)
        qoff_lim = 0.028 if self.profile == "real_focused" else 0.035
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
            # DR-2: Asymmetric braking efficiency (0.58..0.96, real logs saw 0.47..0.70 at 5-28 rad/s!)
            self.wh_brk_gain[ids] = 0.58 + 0.38 * self._rand(n, 2)
            self.wh_stall[ids] = (11.5 + 6.5 * self._rand(n)) * (v_sag ** 1.4)
            self.wh_noload[ids] = (51.5 + 4.5 * self._rand(n)) * v_sag
            self.wh_plateau[ids] = (4.90 + 0.88 * self._rand(n)) * (0.85 + 0.15 * v_sag)
            self.act_delay_base[ids] = (1 + (self._rand(n) * 3.0).int()).clamp(1, 3)
            self.can_delay_base[ids] = (1 + (self._rand(n) * 3.0).int()).clamp(1, 3)
            u_gl = self._rand(n)
            self.gyro_lpf_alpha[ids] = torch.where(u_gl < 0.85, 0.22 + 0.14 * self._rand(n), torch.ones(n, device=self.device))
            self.stagger_legs[ids] = (self._rand(n) < 0.85).int()
            # DR-6: Wider IMU bias (+-1.6 deg pitch, +-1.3 deg roll) + continuous floor slope (+-2.2 deg)
            self.imu_pitch_bias[ids] = (self._rand(n) * 2.0 - 1.0) * math.radians(1.6)
            self.imu_roll_bias[ids] = (self._rand(n) * 2.0 - 1.0) * math.radians(1.3)
            self.slope_x_rad[ids] = (self._rand(n) * 2.0 - 1.0) * math.radians(2.2)
            self.slope_y_rad[ids] = (self._rand(n) * 2.0 - 1.0) * math.radians(1.8)
        else:  # wide_robust (ultra-wide adversarial DR v2!)
            self.leg_kp[ids] = 44.0 + 22.0 * self._rand(n, 4)
            self.leg_kd[ids] = 0.88 + 1.22 * self._rand(n, 4)
            self.leg_gain[ids] = 0.86 + 0.20 * self._rand(n, 4)
            self.leg_plateau[ids] = (28.0 + 12.0 * self._rand(n)) * v_sag
            self.wh_kd[ids] = 0.34 + 0.32 * self._rand(n, 2)
            u_wl = self._rand(n)
            self.wh_lpf_alpha[ids] = torch.where(u_wl < 0.58, 0.35 + 0.25 * self._rand(n), torch.ones(n, device=self.device))
            self.wh_gain[ids] = 0.80 + 0.22 * self._rand(n, 2)
            self.wh_brk_gain[ids] = 0.52 + 0.48 * self._rand(n, 2)
            u_st = self._rand(n)
            self.wh_stall[ids] = torch.where(u_st < 0.72, 11.2 + 7.8 * self._rand(n), 19.0 + 9.5 * self._rand(n)) * (v_sag ** 1.4)
            self.wh_noload[ids] = (50.5 + 5.5 * self._rand(n)) * v_sag
            self.wh_plateau[ids] = (4.85 + 0.95 * self._rand(n)) * (0.85 + 0.15 * v_sag)
            self.act_delay_base[ids] = (self._rand(n) * 5.0).int().clamp(0, 4)
            self.can_delay_base[ids] = (self._rand(n) * 4.0).int().clamp(0, 3)
            u_gl = self._rand(n)
            self.gyro_lpf_alpha[ids] = torch.where(u_gl < 0.78, 0.20 + 0.18 * self._rand(n), torch.ones(n, device=self.device))
            self.stagger_legs[ids] = (self._rand(n) < 0.78).int()
            self.imu_pitch_bias[ids] = (self._rand(n) * 2.0 - 1.0) * math.radians(2.0)
            self.imu_roll_bias[ids] = (self._rand(n) * 2.0 - 1.0) * math.radians(1.6)
            self.slope_x_rad[ids] = (self._rand(n) * 2.0 - 1.0) * math.radians(2.8)
            self.slope_y_rad[ids] = (self._rand(n) * 2.0 - 1.0) * math.radians(2.2)

        self.act_delay[ids] = self.act_delay_base[ids]
        self.can_delay[ids] = self.can_delay_base[ids]
        self.leg_phase[ids] = (self._rand(n) * 4.0).int().clamp(0, 3)

        # Apply DR-6 continuous slope gravity pull onto base_link xfrc_applied[ids, 1, 0:2]!
        self.xfrc[ids] = 0.0
        mg = self.mech_total_mass[ids] * 9.81
        self.xfrc[ids, 1, 0] = mg * torch.sin(self.slope_x_rad[ids])
        self.xfrc[ids, 1, 1] = mg * torch.sin(self.slope_y_rad[ids])

        self.previous[ids] = 0.0
        self.action[ids] = 0.0
        self.act_fifo[ids] = 0.0
        self.tau_fifo[ids] = 0.0
        self.wh_tau_filt[ids] = 0.0
        self.tau_out[ids] = 0.0
        self.gyro_filt[ids] = self.v[ids, 3:6]
        self.prev_qd_leg[ids] = 0.0
        self.p_des_hold[ids] = q_init[:, self.qadr[:4]] + self.q_zero_off[ids]
        self.stats[ids] = 0.0
        self.step_count[ids] = 0
        self.obs_drop_flag[ids] = 0.0
        self.next_push_step[ids] = 60 + (self._rand(n) * 140.0).long()

        self._sample_commands(ids, initial=True)

    def _compute_obs(self, allow_drop: bool = True):
        q = self.p[:, 3:7]
        qw, qx, qy, qz = q.unbind(1)
        gx_true = -2.0 * (qx * qz - qw * qy)
        gy_true = -2.0 * (qy * qz + qw * qx)
        gz_true = -1.0 + 2.0 * (qx.square() + qy.square())

        # DR-6: IMU mounting bias + calibrated sensor noise
        gx = gx_true + self.imu_pitch_bias + (self._rand(self.n) * 2.0 - 1.0) * 0.012
        gy = gy_true + self.imu_roll_bias + (self._rand(self.n) * 2.0 - 1.0) * 0.012
        gz = gz_true + (self._rand(self.n) * 2.0 - 1.0) * 0.008
        gnorm = torch.sqrt(gx.square() + gy.square() + gz.square()).clamp_min(1e-6)
        gx, gy, gz = gx / gnorm, gy / gnorm, gz / gnorm

        gyro_obs = self.gyro_filt + (self._rand(self.n, 3) * 2.0 - 1.0) * 0.032

        # DR-1: Encoder sees physical q + q_zero_off!
        q_leg = (self.p[:, self.qadr[:4]] + self.q_zero_off) - self.q_def[:4]
        q_leg = (q_leg + math.pi).remainder(2.0 * math.pi) - math.pi
        q_leg_obs = q_leg + (self._rand(self.n, 4) * 2.0 - 1.0) * 0.008
        qd_all = self.v[:, self.vadr]
        qd_obs = qd_all + (self._rand(self.n, 6) * 2.0 - 1.0) * 0.14

        sensor_fresh = torch.cat((gyro_obs * 0.5, torch.stack((gx, gy, gz), dim=1),
                                  q_leg_obs, torch.zeros(self.n, 2, device=self.device),
                                  qd_obs * 0.1), dim=1)  # (N, 18) -> obs[4:22]

        # DR-3: 2.5% per-tick stochastic IMU/encoder packet hold (models transient frame drop!)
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

        # Exact body-frame velocity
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

        # 41D privileged state for Asymmetric Critic (knows EVERY DR v2 hidden parameter!)
        priv_extra = torch.stack(
            (
                self.vx_body.clamp(-5.0, 5.0),
                self.vy_body.clamp(-5.0, 5.0),
                self.vz_body.clamp(-5.0, 5.0),
                self.p[:, 2].clamp(0.0, 0.8),
                gx_true,
                gy_true,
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
                (self.tau_out[:, 0] * 0.05).clamp(-2.5, 2.5),
                (self.tau_out[:, 1] * 0.05).clamp(-2.5, 2.5),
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

        # DR-3: Dynamic per-50Hz step bus delay jitter (+-1 slot common, 3% +2..3 slot tail spike!)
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

        # Periodic random disturbance pushes
        push_due = self.step_count == self.next_push_step
        if push_due.any():
            pids = self.index[push_due]
            np_ = int(pids.numel())
            self.v[pids, 0] += (self._rand(np_) * 2.0 - 1.0) * 0.42
            self.v[pids, 1] += (self._rand(np_) * 2.0 - 1.0) * 0.25
            self.v[pids, 4] += (self._rand(np_) * 2.0 - 1.0) * 0.72
            self.next_push_step[pids] = self.step_count[pids] + 100 + (self._rand(np_) * 140.0).long()

        # Maintain DR-6 slope force on base_link (in case any reset cleared it)
        self.action.copy_(applied)
        self.stats.zero_()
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

        vx_err = self.vx_body - self.cmd_vx
        wz_err = self.v[:, 5] - self.cmd_wz
        h_err = self.p[:, 2] - self.cmd_h
        pitch_rad = torch.asin((-self.gx_true).clamp(-1.0, 1.0))
        roll_rad = torch.atan2(self.gy_true, -self.gz_true)

        # 1. Strong 1:1 multi-scale velocity tracking (pushes forward sprint crisply to 1.7-2.1 m/s!)
        r_vx = (
            3.6 * torch.exp(-(vx_err / 0.20).square())
            + 2.0 * torch.exp(-(vx_err / 0.65).square())
            + 1.4 * torch.exp(-(vx_err / 1.70).square())
            - 1.85 * vx_err.square().clamp_max(12.0)
        )
        is_quiet = (self.cmd_vx.abs() < 0.03) & (self.cmd_wz.abs() < 0.05)
        r_spot = torch.where(
            is_quiet,
            1.6 * torch.exp(-(self.vx_body / 0.05).square()) * torch.exp(-(self.v[:, 5] / 0.12).square())
            - 2.0 * self.vx_body.square().clamp_max(2.0),
            torch.zeros_like(r_vx),
        )
        r_wz = (
            1.8 * torch.exp(-(wz_err / 0.30).square())
            + 0.6 * torch.exp(-(wz_err / 1.30).square())
            - 0.14 * wz_err.square().clamp_max(16.0)
        )
        r_h = 1.4 * torch.exp(-(h_err / 0.025).square()) - 2.5 * h_err.square().clamp_max(0.1)

        # 2. Upright posture when quiet + functional lean while driving, hard wall > 13.5 deg
        c_roll = 5.5 * self.gy_true.square() + 0.15 * self.v[:, 3].square().clamp_max(25.0)
        c_pitch = (
            0.55 * self.gx_true.square()
            + 0.15 * self.v[:, 4].square().clamp_max(25.0)
            + 14.0 * (pitch_rad.abs() - 0.24).clamp_min(0.0).square()
        )
        c_quiet_pitch = torch.where(is_quiet, 7.5 * pitch_rad.square(), torch.zeros_like(pitch_rad))

        # 3. Anti-wheel-overspeed guard (hard wall right below real 38 rad/s hardware safety trip!)
        qd_expected = self.cmd_vx.abs() / WHEEL_R + self.cmd_wz.abs() * HALF_TRACK / WHEEL_R
        qd_budget = (qd_expected + 6.5).clamp(24.0, 37.0)
        qd_budget = torch.where(self.cmd_vx.abs() > 2.20, (qd_expected + 5.0).clamp_max(44.0), qd_budget)
        c_overspeed = (
            0.04 * (peak_qd_w - qd_budget).clamp_min(0.0).square()
            + 0.65 * torch.where(
                self.cmd_vx.abs() <= 2.20,
                (peak_qd_w - 37.0).clamp_min(0.0).square(),
                (peak_qd_w - 43.0).clamp_min(0.0).square(),
            )
        )

        # 4. Symmetry, smoothness & light actuator regularization
        q_leg = self.p[:, self.qadr[:4]]
        sym_err = (q_leg[:, 0] - q_leg[:, 2]).square() + (q_leg[:, 1] - q_leg[:, 3]).square()
        c_sym = torch.where(self.cmd_wz.abs() < 1.2, 0.35 * sym_err, 0.06 * sym_err)
        c_smooth = 0.035 * act_diff[:, :4].square().sum(1) + 0.012 * act_diff[:, 4:].square().sum(1)
        c_torque = 1.0e-4 * mean_tl2 + 0.0015 * mean_tw2 + 4.0e-7 * mean_qdd2.clamp_max(1e6)

        fell = (
            broken
            | (pitch_rad.abs() > math.radians(44.0))
            | (roll_rad.abs() > math.radians(36.0))
            | (self.p[:, 2] < 0.13)
            | (closure_m > 0.024)
            | (peak_qd_w > 54.0)
        )
        timeout = (self.step_count >= self.episode_len) & ~fell
        done = fell | timeout

        reward = (
            0.60
            + r_vx + r_spot + r_wz + r_h
            - c_roll - c_pitch - c_quiet_pitch - c_overspeed - c_sym - c_smooth - c_torque
            - torch.where(fell, torch.full_like(r_vx, 25.0), torch.zeros_like(r_vx))
        )
        reward = torch.nan_to_num(reward, nan=-25.0, posinf=12.0, neginf=-30.0).clamp(-30.0, 14.0)

        switch_due = (~done) & (self.step_count >= self.next_cmd_step)
        if switch_due.any():
            self._sample_commands(self.index[switch_due], initial=False)

        metrics = dict(
            fell_frac=float(fell.float().mean().item()),
            timeout_frac=float(timeout.float().mean().item()),
            vx_mae=float(vx_err.abs().mean().item()),
            wz_mae=float(wz_err.abs().mean().item()),
            h_mae=float(h_err.abs().mean().item()),
            pitch_mae_deg=float(torch.rad2deg(pitch_rad.abs()).mean().item()),
            quiet_vx_mae=float(self.vx_body[is_quiet].abs().mean().item()) if is_quiet.any() else 0.0,
            quiet_pitch_deg=float(torch.rad2deg(pitch_rad[is_quiet].abs()).mean().item()) if is_quiet.any() else 0.0,
            overspeed38_frac=float((peak_qd_w > 38.0).float().mean().item()),
            peak_qd_w_p99=float(torch.quantile(peak_qd_w, 0.99).item()),
            mean_reward=float(reward.mean().item()),
        )

        if done.any():
            self.reset(done)
            self._compute_obs(allow_drop=False)

        return self.obs.clone(), self.priv_obs.clone(), reward, fell, timeout, metrics
