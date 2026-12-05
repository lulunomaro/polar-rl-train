"""4,096-World Real-to-Sim R2S-DR v2 `mujoco_warp` GPU Stair Environment for Non-Gimbal MOD4v3-HW300N60-SCUT-V14.

Eliminates the Real-to-Sim stair-climbing gap exposed on `REAL_NX_1204` (-43.3 mm tail-heavy CoM,
11.5 kg lighter chassis, 2+2 CAN bus delay, staggered 100 Hz leg PD, wheel LPF alpha=0.45,
13.5 Nm wheel stall back-EMF, gyro LPF=0.30, IMU bias & packet drops):
  - Uses bit-exact `r2s_motor_v2_kernel` from `mod4v3_r2s_rescue_warp_gpu.py` (0 Sim2Sim gap!)
  - Uses our champion Real-to-Sim `E0` (`deliverable/e0.pt`) for all non-stair approach/handoff steps
  - Trains across ALL 6 stair courses + RMUL close/disturbed re-approach scenarios:
      0 (25%): 200 mm single stair (`step_20` + RMUL main highland, v=0.50..2.60 m/s, h=0.24..0.42 m)
      1 (18%): +-14..27 deg oblique 200 mm stair
      2 (32%): RMUL 400 mm continuous double stair (200+200 mm, tread 1.05..1.45 m)
      3 (10%): RMUC 350 mm double stair (200+150 mm, tread 0.72..1.05 m)
      4 ( 5%): 110 mm curb
      5 (10%): Close / disturbed / stall-recovery RMUL entry (dist 0.22..0.75 m, vx -0.25..+0.85, pitch -10..+8 deg)
  - Includes 75% REAL_NX_1204 R2S-DR v2 + 15% ADVERSARIAL_V2 stress + 10% NOMINAL_CAD zero-regression anchor!
  - Explicit signed-pitch Anti-Backflip guard & wheel-spin ceiling guard (prevents -87 deg backflips on riser!).
"""
from __future__ import annotations

import math
import os
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile
import xml.etree.ElementTree as ET

import mujoco
import mujoco_warp as mjw
import numpy as np
import torch
import warp as wp

HERE = Path(__file__).resolve().parent
for p in (
    HERE,
    Path("/home/lc01/Zonglin Li/zonglin2/tasks/MOD4V4_POSTTRAIN_20261204/donor_code"),
    Path("/home/lc01/Zonglin Li/zonglin2/tasks/MOD4V4_POSTTRAIN_20261204/src_donor"),
    Path(r"F:\RMPOLAR-RL\MOD4V4_POSTTRAIN_20261204\src_donor"),
):
    if p.is_dir() and str(p) not in sys.path:
        sys.path.insert(0, str(p))

from mod4v3_r2s_rescue_warp_gpu import (
    ACT_NAMES,
    ACTIVE_JNTS,
    CLOSURE_SITE_PAIRS,
    Q_DEF_NP,
    WHEEL_R,
    build_ik_bank,
    r2s_motor_v2_kernel,
)
from terrain_sensor_4d import S_GRID_NP, extract_profile_torch

BOX_HALF_X = 4.0
BOX_HALF_Y = 8.0
BOX_HALF_Z = 0.25
CLOSURE_LIMIT = 0.012
GUIDE_NAMES = tuple(f"guide_wheel_{i:02d}" for i in range(8))


def prepare_stair_r2s_xml(xml_source: Path, cache_dir: Path) -> Path:
    cache_dir = Path(cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    target = cache_dir / "mod4v3_r2s_stair_lean.xml"
    if target.is_file():
        return target

    tree = ET.parse(xml_source)
    root = tree.getroot()
    comp = root.find("compiler")
    if comp is not None:
        comp.set("meshdir", str(xml_source.parent / "assets"))
    world = root.find("worldbody")
    assert world is not None

    ground = world.find("geom[@name='ground']")
    if ground is not None:
        ground.set("size", "26 26 .1")
        ground.set("contype", "1")
        ground.set("conaffinity", "2")
        ground.set("solref", "0.0012 1")
        ground.set("friction", "0.9 0.005 0.0001")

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

    # Add 2 per-world mocap stair boxes (contype=1 conaffinity=2: zero ground<->stair or stair<->stair contact,
    # while colliding 100% with BOTH tires/chassis (ct=2,ca=3) AND guide_wheel_00..07 (ct=1,ca=1 since stair.ct&guide.ca=1)!)
    for idx, z0 in ((0, -3.0), (1, -4.0)):
        b = ET.SubElement(world, "body", name=f"stair_obstacle_{idx}", mocap="true", pos=f"18.0 0.0 {z0:.1f}")
        ET.SubElement(
            b, "geom", name=f"stair_geom_{idx}", type="box",
            size=f"{BOX_HALF_X:.2f} {BOX_HALF_Y:.2f} {BOX_HALF_Z:.2f}",
            contype="1", conaffinity="2", solref="0.0012 1", friction="0.9 0.005 0.0001",
            rgba="0.22 0.56 0.80 1",
        )

    with NamedTemporaryFile(dir=cache_dir, suffix=".partial", delete=False) as stream:
        tmp = Path(stream.name)
    try:
        tree.write(tmp, encoding="utf-8", xml_declaration=True)
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)
    return target


@wp.func
def geom_ext_cyl_wp(size: wp.vec3, axis: wp.vec3) -> float:
    nz = axis[2]
    return size[0] * wp.sqrt(wp.max(0.0, 1.0 - nz * nz)) + size[1] * wp.abs(nz)


@wp.kernel
def r2s_stair_contacts_kernel(
    nacon: wp.array(dtype=wp.int32),
    ids: wp.array(dtype=wp.vec2i),
    world: wp.array(dtype=wp.int32),
    frames: wp.array(dtype=wp.mat33),
    dim: wp.array(dtype=wp.int32),
    address: wp.array2d(dtype=wp.int32),
    nefc: wp.array(dtype=wp.int32),
    force: wp.array2d(dtype=float),
    classifications: wp.array(dtype=wp.int32),
    out: wp.array2d(dtype=float),  # (N, 8): [total, fzL, fzR, fxL, fxR, guide, belly, nan]
):
    i = wp.tid()
    if i >= nacon[0]:
        return
    ab = ids[i]
    a = int(classifications[ab[0]])
    b = int(classifications[ab[1]])
    if (a < 0 and b < 0) or (a > 0 and b > 0) or address[i, 0] < 0:
        return
    w = world[i]
    limit = wp.min(nefc[w], force.shape[1])
    n_idx = address[i, 0]
    if n_idx >= limit:
        return
    frame = wp.mat33(frames[i])
    normal = wp.vec3(frame[0, 0], frame[0, 1], frame[0, 2])
    lf = wp.vec3(force[w, n_idx], 0.0, 0.0)
    for axis in range(1, wp.min(dim[i], 3)):
        idx = address[i, axis]
        if idx >= 0 and idx < limit:
            lf[axis] = force[w, idx]
    f = wp.length(lf)
    if not wp.isfinite(f):
        wp.atomic_add(out, w, 7, 1.0)
        return
    fixed = a
    robot = b
    if b < 0:
        fixed = b
        robot = a
    wp.atomic_add(out, w, 0, f)
    if robot == 1 or robot == 2:
        if wp.abs(normal[2]) > 0.50:
            wp.atomic_add(out, w, robot, wp.abs(lf[0] * normal[2]))
        if fixed <= -2 and wp.abs(normal[0]) > 0.55:
            wp.atomic_add(out, w, robot + 2, wp.abs(lf[0] * normal[0]))
    elif robot == 3:
        wp.atomic_add(out, w, 5, f)
    elif robot >= 4:
        wp.atomic_add(out, w, 6, f)


@wp.kernel
def r2s_stair_frame_kernel(
    qpos: wp.array2d(dtype=float),
    qvel: wp.array2d(dtype=float),
    points: wp.array2d(dtype=wp.vec3),
    frames: wp.array2d(dtype=wp.mat33),
    xmat: wp.array2d(dtype=wp.mat33),
    size: wp.array(dtype=wp.vec3),
    geometry: wp.array(dtype=wp.int32),  # [ltire, rtire, guide0..7] = 10 cylinders
    contact: wp.array2d(dtype=float),
    sites: wp.array2d(dtype=wp.vec3),
    left_site: wp.array(dtype=wp.int32),
    right_site: wp.array(dtype=wp.int32),
    pair_count: int,
    base_id: int,
    adr_v: wp.array(dtype=wp.int32),
    gyro_lpf_alpha: wp.array(dtype=float),
    gyro_filt: wp.array2d(dtype=float),
    tau_out: wp.array2d(dtype=float),
    # tick_stats (N, 20):
    # 0:fzL, 1:fzR, 2:fxL, 3:fxR, 4:belly, 5:footL, 6:footR, 7:wxL, 8:wxR, 9:front_guide_low,
    # 10:max_pitch_abs, 11:max_roll_abs, 12:max_clos, 13:vx_b, 14:vx_w, 15:nan,
    # 16:min_pitch_signed (most nose-up!), 17:max_qdw, 18:max_tau_leg, 19:max_pitch_signed
    tick_stats: wp.array2d(dtype=float),
):
    w = wp.tid()
    a_g = gyro_lpf_alpha[w]
    gx = qvel[w, 3]
    gy = qvel[w, 4]
    gz = qvel[w, 5]
    if wp.isfinite(gx) and wp.isfinite(gy) and wp.isfinite(gz):
        gyro_filt[w, 0] = (1.0 - a_g) * gyro_filt[w, 0] + a_g * gx
        gyro_filt[w, 1] = (1.0 - a_g) * gyro_filt[w, 1] + a_g * gy
        gyro_filt[w, 2] = gz
    else:
        tick_stats[w, 15] = 1.0
        return

    r = xmat[w, base_id]
    fx = r[0, 0]
    fy = r[1, 0]
    horiz = wp.max(wp.sqrt(fx * fx + fy * fy), 0.01)
    ux = fx / horiz
    uy = fy / horiz
    bx = qpos[w, 0]
    by = qpos[w, 1]

    foot_l = float(99.0)
    foot_r = float(99.0)
    wx_l = float(0.0)
    wx_r = float(0.0)
    front_guide_low = float(99.0)

    for j in range(10):
        g = geometry[j]
        origin = wp.vec3(points[w, g])
        rot = wp.mat33(frames[w, g])
        rad = wp.vec3(size[g])
        axis_z = wp.vec3(rot[2, 0], rot[2, 1], rot[2, 2])
        lowest = origin[2] - geom_ext_cyl_wp(rad, axis_z)
        if j == 0:
            foot_l = lowest
            wx_l = origin[0]
        elif j == 1:
            foot_r = lowest
            wx_r = origin[0]
        else:
            rel_x = (origin[0] - bx) * ux + (origin[1] - by) * uy
            if rel_x > 0.02:
                front_guide_low = wp.min(front_guide_low, lowest)

    pitch_s = wp.asin(wp.clamp(-r[2, 0], -1.0, 1.0))
    pitch_a = wp.abs(pitch_s)
    roll_a = wp.abs(wp.atan2(r[2, 1], r[2, 2]))
    vx_b = (qvel[w, 0] * fx + qvel[w, 1] * fy) / horiz

    close = float(0.0)
    for j in range(pair_count):
        close = wp.max(close, wp.length(sites[w, left_site[j]] - sites[w, right_site[j]]))

    qdw_now = wp.max(wp.abs(qvel[w, adr_v[4]]), wp.abs(qvel[w, adr_v[5]]))
    tl_peak = float(0.0)
    for j in range(4):
        tl_peak = wp.max(tl_peak, wp.abs(tau_out[w, j]))

    tick_stats[w, 0] = tick_stats[w, 0] + 0.125 * contact[w, 1]
    tick_stats[w, 1] = tick_stats[w, 1] + 0.125 * contact[w, 2]
    tick_stats[w, 2] = wp.max(tick_stats[w, 2], contact[w, 3])
    tick_stats[w, 3] = wp.max(tick_stats[w, 3], contact[w, 4])
    tick_stats[w, 4] = wp.max(tick_stats[w, 4], contact[w, 6])
    tick_stats[w, 5] = foot_l
    tick_stats[w, 6] = foot_r
    tick_stats[w, 7] = wx_l
    tick_stats[w, 8] = wx_r
    tick_stats[w, 9] = front_guide_low
    tick_stats[w, 10] = wp.max(tick_stats[w, 10], pitch_a)
    tick_stats[w, 11] = wp.max(tick_stats[w, 11], roll_a)
    tick_stats[w, 12] = wp.max(tick_stats[w, 12], close)
    tick_stats[w, 13] = vx_b
    tick_stats[w, 14] = qvel[w, 0]
    tick_stats[w, 15] = wp.max(tick_stats[w, 15], contact[w, 7])
    tick_stats[w, 16] = wp.min(tick_stats[w, 16], pitch_s)
    tick_stats[w, 17] = wp.max(tick_stats[w, 17], qdw_now)
    tick_stats[w, 18] = wp.max(tick_stats[w, 18], tl_peak)
    tick_stats[w, 19] = wp.max(tick_stats[w, 19], pitch_s)


class Mod4v3R2SStairWarpEnv:
    """4,096-World Real-to-Sim R2S-DR v2 Stair Environment for Non-Gimbal MOD4v3."""

    def __init__(
        self,
        xml_source: str | Path,
        cache_dir: str | Path,
        e0_model: torch.nn.Module,
        *,
        num_envs: int = 4096,
        device: str = "cuda:0",
        seed: int = 20261205,
        profile: str = "real_focused",
    ):
        self.n = int(num_envs)
        self.device = device
        self.wp_device = device
        self.profile = profile
        self.e0 = e0_model.to(self.device).eval()
        for p in self.e0.parameters():
            p.requires_grad_(False)

        lean_xml = prepare_stair_r2s_xml(Path(xml_source), Path(cache_dir))
        self.m_cpu = mujoco.MjModel.from_xml_path(str(lean_xml))
        self.base_id = mujoco.mj_name2id(self.m_cpu, mujoco.mjtObj.mjOBJ_BODY, "base_link")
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
        self.stair_gids = [
            mujoco.mj_name2id(self.m_cpu, mujoco.mjtObj.mjOBJ_GEOM, "stair_geom_0"),
            mujoco.mj_name2id(self.m_cpu, mujoco.mjtObj.mjOBJ_GEOM, "stair_geom_1"),
        ]
        self.guide_gids = [mujoco.mj_name2id(self.m_cpu, mujoco.mjtObj.mjOBJ_GEOM, g) for g in GUIDE_NAMES]
        measured_gids = np.array([self.lw_gid, self.rw_gid, *self.guide_gids], dtype=np.int32)
        assert len(measured_gids) == 10

        lookup = np.zeros(self.m_cpu.ngeom, dtype=np.int32)
        for gid in range(self.m_cpu.ngeom):
            if self.m_cpu.body_weldid[self.m_cpu.geom_bodyid[gid]] != 0:
                lookup[gid] = 4
        lookup[self.gnd_gid] = -1
        lookup[self.stair_gids[0]] = -2
        lookup[self.stair_gids[1]] = -3
        for gid in self.guide_gids:
            lookup[gid] = 3
        lookup[self.lw_gid] = 1
        lookup[self.rw_gid] = 2

        self.qadr = torch.tensor(self.qadr_np, dtype=torch.long, device=self.device)
        self.vadr = torch.tensor(self.vadr_np, dtype=torch.long, device=self.device)
        self.q_def = torch.tensor(Q_DEF_NP, dtype=torch.float32, device=self.device)
        self.rng = torch.Generator(device=self.device).manual_seed(seed)
        self.np_rng = np.random.default_rng(seed)
        self.index = torch.arange(self.n, device=self.device, dtype=torch.long)

        # Sample mechanical R2S-DR v2 params (75% REAL_NX_1204, 15% ADVERSARIAL, 10% NOMINAL_CAD anchor!)
        self._sample_mechanical_params()

        with wp.ScopedDevice(self.wp_device):
            self.warp_stream = wp.Stream(self.wp_device)
            m_init = mujoco.MjModel.from_xml_path(str(lean_xml))
            d_init = mujoco.MjData(m_init)
            idx_28 = int(np.argmin(np.abs(ik_h - 0.28)))
            d_init.qpos[:] = ik_q[idx_28]
            mujoco.mj_forward(m_init, d_init)
            self.m = mjw.put_model(m_init)
            self.m.opt.graph_conditional = False
            self._upload_mechanical_dr_to_warp_model()
            self.d = mjw.put_data(m_init, d_init, nworld=self.n, nconmax=64, njmax=256)

            self.p = wp.to_torch(self.d.qpos)
            self.v = wp.to_torch(self.d.qvel)
            self.rot = wp.to_torch(self.d.xmat)[:, self.base_id]
            self.mocap = wp.to_torch(self.d.mocap_pos)
            self.xfrc = wp.to_torch(self.d.xfrc_applied)

            # Motor / filter buffers (exact match to r2s_motor_v2_kernel)
            self.action = torch.zeros(self.n, 6, device=self.device)
            self.previous = torch.zeros(self.n, 6, device=self.device)
            self.act_fifo = torch.zeros(self.n, 12, 6, device=self.device)
            self.tau_fifo = torch.zeros(self.n, 8, 6, device=self.device)
            self.p_des_hold = torch.zeros(self.n, 4, device=self.device)
            self.wh_tau_filt = torch.zeros(self.n, 2, device=self.device)
            self.tau_out = torch.zeros(self.n, 6, device=self.device)
            self.gyro_filt = torch.zeros(self.n, 3, device=self.device)
            self.stats_w = wp.zeros((self.n, 20), device=self.wp_device, dtype=float)
            self.aux_w = wp.zeros((self.n, 8), device=self.wp_device, dtype=float)
            self.stats = wp.to_torch(self.stats_w)
            self.contacts = wp.to_torch(self.aux_w)

            self.act_delay_base = torch.full((self.n,), 2, dtype=torch.int32, device=self.device)
            self.can_delay_base = torch.full((self.n,), 2, dtype=torch.int32, device=self.device)
            self.act_delay = torch.full((self.n,), 2, dtype=torch.int32, device=self.device)
            self.can_delay = torch.full((self.n,), 2, dtype=torch.int32, device=self.device)
            self.leg_phase = torch.zeros(self.n, dtype=torch.int32, device=self.device)
            self.stagger_legs = torch.ones(self.n, dtype=torch.int32, device=self.device)

            self.q_zero_off = torch.zeros(self.n, 4, device=self.device)
            self.leg_kp = torch.full((self.n, 4), 56.0, device=self.device)
            self.leg_kd = torch.full((self.n, 4), 1.25, device=self.device)
            self.leg_gain = torch.ones(self.n, 4, device=self.device)
            self.leg_plateau = torch.full((self.n,), 36.0, device=self.device)
            self.wh_kd = torch.full((self.n, 2), 0.48, device=self.device)
            self.wh_lpf_alpha = torch.full((self.n,), 0.45, device=self.device)
            self.wh_gain = torch.full((self.n, 2), 0.94, device=self.device)
            self.wh_brk_gain = torch.full((self.n, 2), 0.85, device=self.device)
            self.wh_stall = torch.full((self.n,), 13.5, device=self.device)
            self.wh_noload = torch.full((self.n,), 54.8, device=self.device)
            self.wh_plateau = torch.full((self.n,), 5.30, device=self.device)
            self.gyro_lpf_alpha = torch.full((self.n,), 0.30, device=self.device)
            self.imu_pitch_bias = torch.zeros(self.n, device=self.device)
            self.imu_roll_bias = torch.zeros(self.n, device=self.device)
            self.drop_prob = torch.zeros(self.n, device=self.device)
            self.last_sensor_slice = torch.zeros(self.n, 18, device=self.device)

            self.slot_act = torch.zeros(1, dtype=torch.int32, device=self.device)
            self.slot_tau = torch.zeros(1, dtype=torch.int32, device=self.device)
            self.tick_ctr = torch.zeros(1, dtype=torch.int32, device=self.device)

            # Observation & navigation state
            self.obs = torch.zeros((self.n, 35), device=self.device)
            self.hist = torch.zeros((self.n, 12, 35), device=self.device)
            self.dr_stage = 0
            self.tick = torch.zeros(self.n, device=self.device, dtype=torch.long)

            self.course = torch.zeros(self.n, device=self.device, dtype=torch.long)
            self.is_double = torch.zeros(self.n, device=self.device, dtype=torch.bool)
            self.edge1_x = torch.zeros(self.n, device=self.device)
            self.edge2_x = torch.zeros(self.n, device=self.device)
            self.h1_step = torch.zeros(self.n, device=self.device)
            self.z_top2 = torch.zeros(self.n, device=self.device)
            self.yaw0 = torch.zeros(self.n, device=self.device)
            self.speed_goal = torch.zeros(self.n, device=self.device)
            self.deck_stop_mode = torch.zeros(self.n, device=self.device, dtype=torch.bool)
            self.deck_slow_mode = torch.zeros(self.n, device=self.device, dtype=torch.bool)
            self.deck_slow_vx = torch.full((self.n,), 0.55, device=self.device)
            self.early_release = torch.zeros(self.n, device=self.device, dtype=torch.bool)
            self.deck_turn_wz = torch.zeros(self.n, device=self.device)
            self.raw_step_cmd = torch.zeros(self.n, device=self.device, dtype=torch.bool)
            self.cmd_vx = torch.zeros(self.n, device=self.device)
            self.cmd_wz = torch.zeros(self.n, device=self.device)
            self.height = torch.full((self.n,), 0.28, device=self.device)

            self.s_ray = torch.as_tensor(S_GRID_NP, dtype=torch.float32, device=self.device)
            self.g_step_true = torch.zeros((self.n, 4), device=self.device)
            self.g_step = torch.zeros((self.n, 4), device=self.device)
            self.g_delay = torch.zeros((self.n, 3, 4), device=self.device)
            self.g_pending = torch.ones(self.n, device=self.device, dtype=torch.bool)
            self.stair_hold_ticks = torch.zeros(self.n, device=self.device, dtype=torch.long)
            self.stair_active_mask = torch.zeros(self.n, device=self.device, dtype=torch.bool)

            # Progress trackers
            self.max_x = torch.zeros(self.n, device=self.device)
            self.max_lift_stage = torch.zeros(self.n, device=self.device)
            self.min_brake_vx = torch.full((self.n,), 1.35, device=self.device)
            self.brake_armed = torch.zeros(self.n, device=self.device, dtype=torch.bool)
            self.crossed1 = torch.zeros(self.n, device=self.device, dtype=torch.bool)
            self.crossed2 = torch.zeros(self.n, device=self.device, dtype=torch.bool)
            self.stage1_paid = torch.zeros(self.n, device=self.device, dtype=torch.bool)
            self.final_paid = torch.zeros(self.n, device=self.device, dtype=torch.bool)
            self.deck_ticks = torch.zeros(self.n, device=self.device, dtype=torch.long)
            # Stats: [eps, fails, succ, c1, s20_e, s20_s, obl_e, obl_s, dbl_e, dbl_s, dist_e, dist_s, nom_e, nom_s]
            self.nav_stats = torch.zeros(14, device=self.device, dtype=torch.long)
            self._last_nav_stats = [0] * 14

            self.wp_tau_out = wp.from_torch(self.tau_out)
            self.wp_motor_args = [
                wp.from_torch(self.action),
                wp.from_torch(self.act_fifo),
                wp.from_torch(self.tau_fifo),
                wp.from_torch(self.p_des_hold),
                wp.from_torch(self.wh_tau_filt),
                wp.from_torch(self.act_delay),
                wp.from_torch(self.can_delay),
                wp.from_torch(self.leg_phase),
                wp.array(self.qadr_np, dtype=wp.int32),
                wp.array(self.vadr_np, dtype=wp.int32),
                wp.array(self.act_ids_np, dtype=wp.int32),
                wp.from_torch(self.q_def),
                wp.from_torch(self.q_zero_off),
                self.d.qpos,
                self.d.qvel,
                self.d.ctrl,
                wp.from_torch(self.leg_kp),
                wp.from_torch(self.leg_kd),
                wp.from_torch(self.leg_gain),
                wp.from_torch(self.leg_plateau),
                wp.from_torch(self.wh_kd),
                wp.from_torch(self.wh_lpf_alpha),
                wp.from_torch(self.wh_gain),
                wp.from_torch(self.wh_brk_gain),
                wp.from_torch(self.wh_stall),
                wp.from_torch(self.wh_noload),
                wp.from_torch(self.wh_plateau),
                wp.from_torch(self.stagger_legs),
                wp.from_torch(self.slot_act),
                wp.from_torch(self.slot_tau),
                wp.from_torch(self.tick_ctr),
            ]
            self.wp_contact_args = [
                self.d.nacon,
                self.d.contact.geom,
                self.d.contact.worldid,
                self.d.contact.frame,
                self.d.contact.dim,
                self.d.contact.efc_address,
                self.d.nefc,
                self.d.efc.force,
                wp.array(lookup, dtype=wp.int32),
                self.aux_w,
            ]
            self.wp_frame_args = [
                self.d.qpos,
                self.d.qvel,
                self.d.geom_xpos,
                self.d.geom_xmat,
                self.d.xmat,
                wp.array(self.m_cpu.geom_size, dtype=wp.vec3),
                wp.array(measured_gids, dtype=wp.int32),
                self.aux_w,
                self.d.site_xpos,
                wp.array(self.site_a_np, dtype=wp.int32),
                wp.array(self.site_b_np, dtype=wp.int32),
                len(CLOSURE_SITE_PAIRS),
                self.base_id,
                wp.array(self.vadr_np, dtype=wp.int32),
                wp.from_torch(self.gyro_lpf_alpha),
                wp.from_torch(self.gyro_filt),
                self.wp_tau_out,
                self.stats_w,
            ]

            all_mask = torch.ones(self.n, device=self.device, dtype=torch.bool)
            self.reset(all_mask)
            with wp.ScopedStream(self.warp_stream):
                self._substeps()
                wp.synchronize_device(self.wp_device)
                with wp.ScopedCapture(device=self.wp_device, stream=self.warp_stream) as cap:
                    self._substeps()
                self.graph = cap.graph
            self.reset(all_mask)
            self.observe()
            self.update_nav_features()
            self.hist[:] = self.obs[:, None, :]

    def _sample_mechanical_params(self):
        N = self.n
        rng = self.np_rng
        u_type = rng.random(N)
        # 10% exact NOMINAL_CAD anchor, 75% REAL_NX_1204 centered DR, 15% ADVERSARIAL_V2 stress
        is_nom = u_type < 0.10
        is_adv = u_type >= 0.85

        if self.profile == "real_focused":
            dx = np.where(is_nom, 0.0, np.where(is_adv, rng.uniform(-0.058, -0.025, N), rng.uniform(-0.052, -0.032, N)))
            ms = np.where(is_nom, 1.00, np.where(is_adv, rng.uniform(0.68, 0.90, N), rng.uniform(0.72, 0.86, N)))
            mu_mid = np.where(is_nom, 0.90, np.where(is_adv, rng.uniform(0.55, 0.88, N), rng.uniform(0.72, 1.02, N)))
        else:  # wide_robust
            dx = np.where(is_nom, 0.0, np.where(is_adv, rng.uniform(-0.062, +0.005, N), rng.uniform(-0.056, -0.018, N)))
            ms = np.where(is_nom, 1.00, np.where(is_adv, rng.uniform(0.66, 1.06, N), rng.uniform(0.70, 0.94, N)))
            mu_mid = np.where(is_nom, 0.90, np.where(is_adv, rng.uniform(0.52, 0.95, N), rng.uniform(0.66, 1.05, N)))

        ss_mid = np.where(is_nom, 1.0, rng.uniform(0.92, 1.12, N))
        ss_diff = np.where(is_nom, 0.0, rng.uniform(-0.07, +0.07, N))
        ss_l = np.clip(ss_mid * (1.0 + ss_diff), 0.82, 1.24)
        ss_r = np.clip(ss_mid * (1.0 - ss_diff), 0.82, 1.24)

        mu_diff = np.where(is_nom, 0.0, rng.uniform(-0.08, +0.08, N))
        mu_l = np.clip(mu_mid * (1.0 + mu_diff), 0.48, 1.15)
        mu_r = np.clip(mu_mid * (1.0 - mu_diff), 0.48, 1.15)

        dy = np.where(is_nom, 0.0, rng.uniform(-0.009, 0.009, N))
        dz = np.where(is_nom, 0.0, rng.uniform(-0.012, 0.012, N))
        iner_s = np.where(is_nom, 1.0, rng.uniform(0.88, 1.16, N))
        wh_damp = np.where(is_nom, 0.015, rng.uniform(0.018, 0.042, N))
        wh_fric = np.where(is_nom, 0.0, rng.uniform(0.012, 0.070, N))
        leg_damp = np.where(is_nom, 0.20, rng.uniform(0.22, 0.56, N))
        leg_fric = np.where(is_nom, 0.0, rng.uniform(0.02, 0.12, N))

        self.is_nominal_world = torch.tensor(is_nom, dtype=torch.bool, device=self.device)
        self.is_adv_world = torch.tensor(is_adv, dtype=torch.bool, device=self.device)
        self.mech_dx = torch.tensor(dx, dtype=torch.float32, device=self.device)
        self.mech_ms = torch.tensor(ms, dtype=torch.float32, device=self.device)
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
        for sg in self.stair_gids:
            gf[:, sg, 0] = mp["mu_mid"]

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
            self.aux_w.zero_()
            wp.launch(r2s_stair_contacts_kernel, self.d.naconmax, self.wp_contact_args)
            wp.launch(r2s_stair_frame_kernel, self.n, self.wp_frame_args)

    def _rand(self, *shape) -> torch.Tensor:
        return torch.rand(shape, generator=self.rng, device=self.device)

    def _sample_electrical_dr(self, ids: torch.Tensor):
        n = int(ids.numel())
        if not n:
            return
        nom = self.is_nominal_world[ids]
        adv = self.is_adv_world[ids]
        # Scale DR smoothly with curriculum stage (stage 0 already has REAL_NX_1204 nominal hardware!)
        s_dr = (0.35, 0.65, 0.85, 1.00)[min(self.dr_stage, 3)]

        # Delays
        ad = torch.where(nom, 0, torch.where(adv, 2 + (self._rand(n) < 0.45 * s_dr).long(), 1 + (self._rand(n) < 0.75).long() + (self._rand(n) < 0.20 * s_dr).long()))
        cd = torch.where(nom, 0, torch.where(adv, 2 + (self._rand(n) < 0.45 * s_dr).long(), 1 + (self._rand(n) < 0.75).long() + (self._rand(n) < 0.20 * s_dr).long()))
        self.act_delay_base[ids] = ad.to(torch.int32)
        self.can_delay_base[ids] = cd.to(torch.int32)
        self.act_delay[ids] = ad.to(torch.int32)
        self.can_delay[ids] = cd.to(torch.int32)
        self.leg_phase[ids] = (self._rand(n) * 4.0).long().to(torch.int32)
        self.stagger_legs[ids] = (~nom & (self._rand(n) < 0.88)).to(torch.int32)

        # Leg PD & gain
        lkp = 56.0 + (self._rand(n, 4) * 2.0 - 1.0) * 6.0 * s_dr
        lkd = 1.25 + (self._rand(n, 4) * 2.0 - 1.0) * 0.30 * s_dr
        lg = 0.98 + (self._rand(n, 4) * 2.0 - 1.0) * 0.08 * s_dr
        lplat = 36.0 + (self._rand(n) * 2.0 - 1.0) * 4.0 * s_dr
        self.leg_kp[ids] = torch.where(nom[:, None], 60.0, lkp)
        self.leg_kd[ids] = torch.where(nom[:, None], 2.00, lkd)
        self.leg_gain[ids] = torch.where(nom[:, None], 1.00, lg)
        self.leg_plateau[ids] = torch.where(nom, 40.0, lplat)

        # Wheel dynamics (REAL_NX_1204 exact: wh_kd=0.48, wh_lpf=0.45, wh_stall=13.5, wh_plateau=5.30!)
        wkd = 0.48 + (self._rand(n, 2) * 2.0 - 1.0) * 0.08 * s_dr
        wlpf = 0.45 + (self._rand(n) * 2.0 - 1.0) * 0.14 * s_dr
        wg = 0.94 + (self._rand(n, 2) * 2.0 - 1.0) * 0.08 * s_dr
        wbrk = torch.where(adv[:, None], 0.60 + 0.25 * self._rand(n, 2), 0.78 + 0.22 * self._rand(n, 2))
        wstall = torch.where(adv, 10.0 + 3.5 * self._rand(n), 12.0 + 4.5 * self._rand(n))
        wnoload = torch.where(adv, 46.5 + 8.0 * self._rand(n), 51.0 + 6.0 * self._rand(n))
        wplat = torch.where(adv, 4.65 + 0.65 * self._rand(n), 5.05 + 0.60 * self._rand(n))

        self.wh_kd[ids] = torch.where(nom[:, None], 0.60, wkd)
        self.wh_lpf_alpha[ids] = torch.where(nom, 1.00, wlpf.clamp(0.28, 0.85))
        self.wh_gain[ids] = torch.where(nom[:, None], 1.00, wg)
        self.wh_brk_gain[ids] = torch.where(nom[:, None], 1.00, wbrk)
        self.wh_stall[ids] = torch.where(nom, 28.185254, wstall)
        self.wh_noload[ids] = torch.where(nom, 55.355732, wnoload)
        self.wh_plateau[ids] = torch.where(nom, 5.775910, wplat)

        # Sensor LPF, zero offset, IMU bias, packet drop
        self.gyro_lpf_alpha[ids] = torch.where(nom, 1.00, (0.30 + (self._rand(n) * 2.0 - 1.0) * 0.08 * s_dr).clamp(0.20, 0.60))
        self.q_zero_off[ids] = torch.where(nom[:, None], 0.0, (self._rand(n, 4) * 2.0 - 1.0) * 0.024 * s_dr)
        self.imu_pitch_bias[ids] = torch.where(nom, 0.0, (self._rand(n) * 2.0 - 1.0) * math.radians(1.5) * s_dr)
        self.imu_roll_bias[ids] = torch.where(nom, 0.0, (self._rand(n) * 2.0 - 1.0) * math.radians(1.2) * s_dr)
        self.drop_prob[ids] = torch.where(nom, 0.0, torch.where(adv, 0.03 * s_dr, 0.01 * s_dr))

    def terrain_z(self, x: torch.Tensor) -> torch.Tensor:
        e1 = self.edge1_x[:, None]
        e2 = self.edge2_x[:, None]
        h1 = self.h1_step[:, None]
        z2 = self.z_top2[:, None]
        dbl = self.is_double[:, None]
        return torch.where(dbl & (x >= e2), z2, torch.where(x >= e1, h1, torch.zeros_like(x)))

    def update_nav_features(self):
        q = self.p[:, 3:7]
        qw, qx, qy, qz = q.unbind(1)
        yaw = torch.atan2(2.0 * (qw * qz + qx * qy), 1.0 - 2.0 * (qy * qy + qz * qz))
        rx = self.p[:, 0:1] + torch.cos(yaw)[:, None] * self.s_ray[None, :]
        rz = self.terrain_z(rx)
        raw = extract_profile_torch(self.s_ray, rz)
        self.g_step_true.copy_(raw)

        s_dr = (0.35, 0.65, 0.85, 1.00)[min(self.dr_stage, 3)]
        noise = (self._rand(self.n, 4) * 2.0 - 1.0) * torch.tensor([0.035, 0.015, 0.035, 0.015], device=self.device) * s_dr
        noisy = raw + noise
        has1 = raw[:, 1] > 0.05
        has2 = raw[:, 3] > 0.05
        noisy[:, 0] = torch.where(has1, noisy[:, 0].clamp(-0.35, 2.30), 2.30)
        noisy[:, 1] = torch.where(has1, noisy[:, 1].clamp(0.06, 0.28), 0.0)
        noisy[:, 2] = torch.where(has2, noisy[:, 2].clamp(0.00, 1.60), 1.60)
        noisy[:, 3] = torch.where(has2, noisy[:, 3].clamp(0.06, 0.28), 0.0)

        self.g_delay[:, :-1] = self.g_delay[:, 1:].clone()
        self.g_delay[:, -1] = noisy
        self.g_delay[self.g_pending] = noisy[self.g_pending, None, :]
        self.g_pending.zero_()

        rand_d = (self._rand(self.n) * (2.0 * s_dr + 0.99)).long().clamp(0, 2)
        self.g_step = self.g_delay[self.index, 2 - rand_d]

        v_wheel_est = 0.5 * (self.v[:, self.vadr[4]] + self.v[:, self.vadr[5]]) * WHEEL_R
        d_trig = (1.00 + 0.55 * (v_wheel_est - 1.15).clamp_min(0.0)).clamp_max(2.00)
        step_ahead = (self.g_step[:, 1] > 0.06) & (self.g_step[:, 0] <= d_trig)
        fwd_intent = self.cmd_vx > 0.12
        hold_len = torch.where(v_wheel_est <= 1.50, 24, 30)
        self.stair_hold_ticks = torch.where(
            step_ahead & fwd_intent,
            hold_len,
            (self.stair_hold_ticks - 1).clamp_min(0),
        )
        self.stair_hold_ticks = torch.where(
            (~step_ahead) & (self.cmd_vx < 0.18) & (self.stair_hold_ticks > 4),
            torch.full_like(self.stair_hold_ticks, 4),
            self.stair_hold_ticks,
        )
        self.stair_hold_ticks = torch.where(self.cmd_vx < -0.05, 0, self.stair_hold_ticks)
        self.stair_active_mask = self.stair_hold_ticks > 0

    def reset(self, done: torch.Tensor):
        ids = self.index[done]
        n = int(ids.numel())
        if not n:
            return
        with wp.ScopedStream(self.warp_stream):
            mjw.reset_data(self.m, self.d, wp.from_torch(done.contiguous(), dtype=wp.bool))

        self._sample_electrical_dr(ids)

        u_c = self._rand(n)
        # 0: 25% 200mm single, 1: 18% oblique 200mm, 2: 32% RMUL double400, 3: 10% RMUC double350, 4: 5% curb110, 5: 10% RMUL close/disturbed!
        c = torch.where(
            u_c < 0.25, 0,
            torch.where(
                u_c < 0.43, 1,
                torch.where(
                    u_c < 0.75, 2,
                    torch.where(u_c < 0.85, 3, torch.where(u_c < 0.90, 4, 5)),
                ),
            ),
        )
        self.course[ids] = c
        is_dbl = (c == 2) | (c == 3)
        self.is_double[ids] = is_dbl
        is_disturbed = (c == 5)

        u_h = self._rand(n)
        h_val = torch.where(u_h < 0.60, 0.24 + 0.07 * self._rand(n), 0.31 + 0.10 * self._rand(n))
        self.height[ids] = h_val

        pick = (self.ik_h[None, :] - h_val[:, None]).abs().argmin(dim=1)
        self.p[ids] = self.ik_q[pick]

        fast_cohort = (~is_disturbed) & (self._rand(n) < 0.30)
        dist0 = torch.where(
            is_disturbed,
            0.26 + 0.55 * self._rand(n),
            torch.where(fast_cohort, 2.00 + 2.00 * self._rand(n), 0.50 + 1.45 * self._rand(n)),
        )
        e1 = torch.zeros(n, device=self.device)
        tread = torch.where(c == 2, 1.05 + 0.40 * self._rand(n), 0.72 + 0.34 * self._rand(n))
        e2 = torch.where(is_dbl, e1 + tread, torch.full_like(e1, 20.0))
        h1 = torch.where(c == 4, 0.11, 0.20)
        z2 = torch.where(c == 2, 0.40, torch.where(c == 3, 0.30 + 0.05 * self._rand(n), h1))

        self.edge1_x[ids] = e1
        self.edge2_x[ids] = e2
        self.h1_step[ids] = h1
        self.z_top2[ids] = z2

        sign_yaw = torch.where(self._rand(n) < 0.5, -1.0, 1.0)
        yaw = torch.where(
            c == 1,
            sign_yaw * math.radians(14.0) + sign_yaw * math.radians(13.0) * self._rand(n),
            (self._rand(n) - 0.5) * 2.0 * math.radians(12.0),
        )
        self.yaw0[ids] = yaw

        cos_y = torch.cos(yaw).clamp_min(0.75)
        self.p[ids, 0] = -dist0 * cos_y
        self.p[ids, 1] = -dist0 * torch.sin(yaw) + (self._rand(n) - 0.5) * 0.20
        self.p[ids, 2] = self.ik_h[pick] + 0.002

        # Disturbed pitch/vx entry for course 5 (trains recovery from stop/reverse/bump right before riser!)
        pitch0 = torch.where(is_disturbed, (self._rand(n) * 2.0 - 1.0) * math.radians(9.0), torch.zeros(n, device=self.device))
        cy, sy = torch.cos(0.5 * yaw), torch.sin(0.5 * yaw)
        cp, sp = torch.cos(0.5 * pitch0), torch.sin(0.5 * pitch0)
        self.p[ids, 3] = cy * cp
        self.p[ids, 4] = -sy * sp
        self.p[ids, 5] = cy * sp
        self.p[ids, 6] = sy * cp

        self.v[ids] = 0.0
        vx0 = torch.where(is_disturbed, -0.25 + 1.05 * self._rand(n), torch.zeros(n, device=self.device))
        self.v[ids, 0] = vx0 * torch.cos(yaw)
        self.v[ids, 1] = vx0 * torch.sin(yaw)
        self.v[ids, self.vadr[4]] = vx0 / WHEEL_R
        self.v[ids, self.vadr[5]] = vx0 / WHEEL_R

        self.mocap[ids, 0, 0] = e1 + BOX_HALF_X
        self.mocap[ids, 0, 1] = 0.0
        self.mocap[ids, 0, 2] = h1 - BOX_HALF_Z
        self.mocap[ids, 1, 0] = torch.where(is_dbl, e2 + BOX_HALF_X, 20.0)
        self.mocap[ids, 1, 1] = 0.0
        self.mocap[ids, 1, 2] = torch.where(is_dbl, z2 - BOX_HALF_Z, -4.0)

        spd = torch.where(fast_cohort, 1.75 + 0.85 * self._rand(n), 0.55 + 1.15 * self._rand(n))
        self.speed_goal[ids] = spd
        u_dk = self._rand(n)
        self.deck_stop_mode[ids] = u_dk < 0.45
        self.deck_slow_mode[ids] = (u_dk >= 0.45) & (u_dk < 0.72)
        self.deck_slow_vx[ids] = 0.30 + 0.55 * self._rand(n)
        self.early_release[ids] = (u_dk < 0.45) & (self._rand(n) < 0.40)
        self.deck_turn_wz[ids] = (self._rand(n) * 2.0 - 1.0) * 1.4 * (self._rand(n) < 0.25).float()
        self.raw_step_cmd[ids] = self._rand(n) < 0.40
        self.cmd_vx[ids] = torch.where(is_disturbed, spd * 0.5, torch.zeros_like(spd))
        self.cmd_wz[ids] = 0.0

        # Reset motor/filter buffers cleanly to current encoder pose
        q_enc0 = self.p[ids][:, self.qadr[:4]] + self.q_zero_off[ids]
        self.p_des_hold[ids] = q_enc0
        self.previous[ids] = 0.0
        self.act_fifo[ids] = 0.0
        self.tau_fifo[ids] = 0.0
        self.wh_tau_filt[ids] = 0.0
        self.gyro_filt[ids] = 0.0
        self.xfrc[ids] = 0.0

        self.tick[ids] = 0
        self.max_x[ids] = self.p[ids, 0].clamp_min(-2.10)
        self.max_lift_stage[ids] = 0.0
        self.min_brake_vx[ids] = 1.35
        self.brake_armed[ids] = False
        self.crossed1[ids] = False
        self.crossed2[ids] = False
        self.stage1_paid[ids] = False
        self.final_paid[ids] = False
        self.deck_ticks[ids] = 0
        self.stair_hold_ticks[ids] = 0
        self.stair_active_mask[ids] = False
        self.g_pending[ids] = True
        self.stats[ids] = 0.0
        self.stats[ids, 16] = 1.5
        self.stats[ids, 19] = -1.5
        self.contacts[ids] = 0.0

    def observe(self) -> torch.Tensor:
        out = self.obs
        out.zero_()
        qw, qx, qy, qz = self.p[:, 3:7].unbind(1)
        gx_t = 2.0 * (qw * qy - qx * qz)
        gy_t = -2.0 * (qw * qx + qy * qz)
        gz_t = -1.0 + 2.0 * (qx.square() + qy.square())

        # Apply exact IMU pitch/roll bias (matches mod4v3_full_nav_sim._build_obs!)
        cp, sp = torch.cos(self.imu_pitch_bias), torch.sin(self.imu_pitch_bias)
        cr, sr = torch.cos(self.imu_roll_bias), torch.sin(self.imu_roll_bias)
        gy1 = cr * gy_t - sr * gz_t
        gz1 = sr * gy_t + cr * gz_t
        gx_o = cp * gx_t + sp * gz1
        gy_o = gy1
        gz_o = -sp * gx_t + cp * gz1

        q_enc = self.p[:, self.qadr[:4]] + self.q_zero_off - self.q_def[:4]
        qd_enc = self.v[:, self.vadr] * 0.1
        sensor_now = torch.cat(
            (self.gyro_filt * 0.5, torch.stack((gx_o, gy_o, gz_o), dim=-1), q_enc, torch.zeros(self.n, 2, device=self.device), qd_enc),
            dim=1,
        )
        drop = (self.tick > 1) & (self._rand(self.n) < self.drop_prob)
        sensor_used = torch.where(drop[:, None], self.last_sensor_slice, sensor_now)
        self.last_sensor_slice.copy_(sensor_used)

        out[:, 0] = self.cmd_vx
        out[:, 2] = self.cmd_wz
        out[:, 3] = self.height * 5.0
        out[:, 4:22] = sensor_used
        out[:, 22:28] = self.previous
        out[:, 28] = 1.0
        return out

    def actor_input(self) -> torch.Tensor:
        return torch.cat((self.obs, self.hist.flatten(1), self.g_step), dim=1)

    def active_mask(self) -> torch.Tensor:
        return self.stair_active_mask

    def extra(self) -> torch.Tensor:
        return torch.stack(
            (
                self.p[:, 0].clamp(-5.5, 5.0),
                self.p[:, 2].clamp(0.0, 1.0),
                self.v[:, 0].clamp(-4.0, 4.0),
                self.v[:, 2].clamp(-4.0, 4.0),
                self.stats[:, 0].clamp(0.0, 250.0) * 0.01,
                self.stats[:, 1].clamp(0.0, 250.0) * 0.01,
                self.stats[:, 5].clamp(-0.1, 0.6),
                self.stats[:, 6].clamp(-0.1, 0.6),
                self.stats[:, 9].clamp(-0.1, 0.8),
                self.h1_step,
                self.z_top2,
                self.is_double.float(),
                (self.edge1_x - self.p[:, 0]).clamp(-2.0, 5.5),
                (self.edge2_x - self.p[:, 0]).clamp(-2.0, 6.5),
                self.g_step_true[:, 0],
                self.g_step_true[:, 1],
                self.g_step_true[:, 2],
                self.g_step_true[:, 3],
                self.mech_dx * 20.0,
                self.mech_ms,
                self.wh_stall * 0.05,
                self.act_delay_base.float() * 0.25,
            ),
            dim=1,
        )

    def set_stage(self, stage: int):
        self.dr_stage = int(stage)

    def statistics(self) -> dict:
        c = self.nav_stats.tolist()
        w = [c[i] - self._last_nav_stats[i] for i in range(len(c))]
        self._last_nav_stats = list(c)
        pct = lambda s, e: round(100.0 * s / max(e, 1), 1)
        return dict(
            win_eps=w[0],
            win_succ_pct=pct(w[2], w[0]),
            win_s20_pct=pct(w[5], w[4]),
            win_obl_pct=pct(w[7], w[6]),
            win_dbl_pct=pct(w[9], w[8]),
            win_dist_pct=pct(w[11], w[10]),
            win_nom_pct=pct(w[13], w[12]),
            dr_stage=self.dr_stage,
            active_envs=int(self.stair_active_mask.sum()),
        )

    def step(self, stair_action: torch.Tensor):
        with torch.no_grad():
            e0_act = self.e0(self.obs)
        active = self.stair_active_mask
        applied = torch.where(active[:, None], stair_action, e0_act).clamp(-6.0, 6.0)
        action_diff = applied - self.previous
        smooth_cost = 0.008 * action_diff[:, :4].square().mean(1) + 0.0025 * action_diff[:, 4:].square().mean(1)

        # Dynamic per-tick CAN jitter on non-nominal worlds
        u_j = self._rand(self.n)
        dj_a = torch.where(u_j < 0.04, 2, torch.where(u_j < 0.22, 1, torch.where(u_j < 0.34, -1, 0)))
        u_j2 = self._rand(self.n)
        dj_c = torch.where(u_j2 < 0.18, 1, torch.where(u_j2 < 0.30, -1, 0))
        jitter_on = (~self.is_nominal_world) & (self.dr_stage >= 1)
        self.act_delay.copy_(torch.where(jitter_on, (self.act_delay_base + dj_a).clamp(0, 6), self.act_delay_base).to(torch.int32))
        self.can_delay.copy_(torch.where(jitter_on, (self.can_delay_base + dj_c).clamp(0, 5), self.can_delay_base).to(torch.int32))

        self.action.copy_(applied)
        self.stats.zero_()
        self.stats[:, 16] = 1.5
        self.stats[:, 19] = -1.5
        with wp.ScopedStream(self.warp_stream):
            wp.capture_launch(self.graph, self.warp_stream)
        self.slot_act.add_(8).remainder_(12)
        self.slot_tau.add_(8).remainder_(8)
        self.tick_ctr.add_(8)
        self.tick += 1

        broken = (
            ~torch.isfinite(self.p).all(1)
            | ~torch.isfinite(self.v).all(1)
            | ~torch.isfinite(self.rot).all(dim=(1, 2))
            | ~torch.isfinite(self.stats).all(1)
            | (self.stats[:, 15] > 0.0)
        )
        info = torch.where(broken[:, None], 0.0, self.stats)

        fz_l, fz_r = info[:, 0], info[:, 1]
        fx_riser = info[:, 2] + info[:, 3]
        f_belly = info[:, 4]
        foot_l, foot_r = info[:, 5], info[:, 6]
        wx_l, wx_r = info[:, 7], info[:, 8]
        guide_low = info[:, 9]
        pitch = info[:, 10]
        roll = info[:, 11]
        closure = info[:, 12]
        vx_b = info[:, 13]
        vx_w = info[:, 14]
        min_pitch_signed = info[:, 16]  # negative = nose UP / backward flip!
        max_qdw = info[:, 17]
        max_tl = info[:, 18]

        d1 = self.g_step_true[:, 0]
        h1 = self.g_step_true[:, 1]
        has_step = h1 > 0.06
        fwd_on = self.cmd_vx > 0.12

        qw, qx, qy, qz = self.p[:, 3:7].unbind(1)
        yaw = torch.atan2(2.0 * (qw * qz + qx * qy), 1.0 - 2.0 * (qy * qy + qz * qz))
        probe_x = self.p[:, 0] + (d1 - 0.18).clamp(-0.30, 1.85) * torch.cos(yaw)
        z_step_base = self.terrain_z(probe_x[:, None])[:, 0]
        z_step_top = z_step_base + h1
        z_under = self.terrain_z(self.p[:, 0:1])[:, 0]
        rel_base_z = self.p[:, 2] - z_under

        # 1. Guide-wheel elevation & speed funnel
        approach = has_step & (d1 > 0.14) & (d1 <= 1.98) & fwd_on
        guide_valid = guide_low < 9.0
        z_guide_des = z_step_top + 0.036
        fwd_motion_scale = (vx_w / 0.70).clamp(0.0, 1.35)
        r_guide = (
            (
                2.8 * torch.exp(-((guide_low - z_guide_des) / 0.045).square())
                + 1.6 * ((guide_low - z_step_top).clamp(-0.12, 0.035) / 0.035)
            )
            * fwd_motion_scale
            * (approach & guide_valid)
        )

        v_funnel = 1.45 + 1.45 * ((d1 - 0.35) / 1.60).clamp(0.0, 1.0)
        overspeed_funnel = 7.5 * (vx_w - v_funnel).clamp_min(0.0).square() * approach
        riser_zone = has_step & (d1 >= -0.08) & (d1 <= 0.35) & fwd_on
        riser_overspeed = 14.0 * (vx_w - 1.55).clamp_min(0.0).square() * riser_zone
        crouch_pen = 18.0 * (0.33 - rel_base_z).clamp_min(0.0).square() * (has_step & (d1 > 0.15) & (d1 <= 1.98) & fwd_on)
        on_tread1_dbl = self.crossed1 & self.is_double & ~self.crossed2
        tread1_squat_pen = 42.0 * (0.255 - rel_base_z).clamp_min(0.0).square() * on_tread1_dbl
        tread1_ext_rew = 3.2 * torch.exp(-((rel_base_z - 0.31) / 0.055).square()) * on_tread1_dbl * (vx_w > 0.30).float()
        stall_mult = torch.where(on_tread1_dbl, 2.8, 1.0)
        v_stall_floor = torch.minimum(self.cmd_vx * 0.70, torch.full_like(self.cmd_vx, 0.78)).clamp_min(0.0)
        stall_pen = (
            stall_mult * (16.0 * (v_stall_floor - vx_w).clamp_min(0.0).square() + 4.5 * (v_stall_floor - 0.15 - vx_w).clamp_min(0.0))
        ) * (active & has_step & fwd_on & (self.tick >= 24))
        r_speed_prep = tread1_ext_rew - stall_pen - crouch_pen - tread1_squat_pen - overspeed_funnel - riser_overspeed

        enter_brake = active & has_step & (~self.brake_armed) & (vx_w > 1.45) & ~on_tread1_dbl
        self.min_brake_vx = torch.where(enter_brake, vx_w.clamp(1.45, 3.00), self.min_brake_vx)
        self.brake_armed |= enter_brake
        can_credit_brake = (
            active & has_step & (d1 > 0.18) & self.brake_armed & ~on_tread1_dbl
            & (rel_base_z >= 0.32) & (vx_w >= 0.70) & (pitch < math.radians(18.0)) & (roll < math.radians(12.0))
        )
        target_cur_vx = vx_w.clamp(1.40, 3.00)
        new_min_vx = torch.where(can_credit_brake, torch.minimum(self.min_brake_vx, target_cur_vx), self.min_brake_vx)
        r_brake_pot = 3.5 * (self.min_brake_vx - new_min_vx)
        self.min_brake_vx.copy_(new_min_vx)

        # 2. Active riser wheel lift
        at_riser = has_step & (d1 >= -0.24) & (d1 <= 0.22) & fwd_on
        feet_mean = 0.5 * (foot_l + foot_r)
        wheel_lift_rel = ((feet_mean - z_step_base) / h1.clamp_min(0.10)).clamp(0.0, 1.10)
        climb_active_scale = ((vx_w + 0.5 * self.v[:, 2].clamp_min(0.0)) / 0.45).clamp(0.0, 1.40)
        r_lift_dense = (3.8 * wheel_lift_rel * climb_active_scale + 1.8 * vx_w.clamp(-0.20, 1.00)) * at_riser

        cur_top = torch.where(self.crossed1 & self.is_double, self.z_top2, self.h1_step)
        cur_floor = torch.where(self.crossed1 & self.is_double, self.h1_step, torch.zeros_like(self.h1_step))
        norm_lift = ((feet_mean - cur_floor) / (cur_top - cur_floor).clamp_min(0.10)).clamp(0.0, 1.05)
        new_lift = torch.where(
            at_riser | (has_step & (d1 <= 0.30)),
            torch.maximum(self.max_lift_stage, norm_lift),
            self.max_lift_stage,
        )
        r_lift_pot = torch.where(on_tread1_dbl, 16.0, 8.5) * (new_lift - self.max_lift_stage)
        self.max_lift_stage.copy_(new_lift)
        unload_pen = 0.0020 * (fx_riser - 22.0).clamp_min(0.0) * at_riser

        # 3. Bounded forward X progress
        final_edge = torch.where(self.is_double, self.edge2_x, self.edge1_x)
        goal_x = final_edge + 0.65
        capped_x = self.p[:, 0].minimum(goal_x)
        next_max_x = torch.maximum(self.max_x, capped_x)
        dx_prog = (next_max_x - self.max_x).clamp(0.0, 0.028)
        self.max_x.copy_(next_max_x)
        r_prog = torch.where(on_tread1_dbl, 15.0, 7.5) * dx_prog * fwd_on

        # 4. Stage crossing & anti-regression
        loaded_both = (fz_l > 5.0) & (fz_r > 5.0)
        past_1 = (wx_l > self.edge1_x + 0.05) & (wx_r > self.edge1_x + 0.05)
        on_z1 = ((foot_l - self.h1_step).abs() < 0.042) & ((foot_r - self.h1_step).abs() < 0.042)
        newly_c1 = past_1 & on_z1 & loaded_both & ~self.crossed1
        self.crossed1 |= newly_c1
        self.max_lift_stage = torch.where(newly_c1 & self.is_double, 0.0, self.max_lift_stage)

        final_z = torch.where(self.is_double, self.z_top2, self.h1_step)
        past_final = (wx_l > final_edge + 0.08) & (wx_r > final_edge + 0.08)
        on_z_final = ((foot_l - final_z).abs() < 0.042) & ((foot_r - final_z).abs() < 0.042)
        upright_deck = (pitch < math.radians(18.0)) & (roll < math.radians(12.0))
        on_final_deck = past_final & on_z_final & loaded_both & upright_deck & (~self.is_double | self.crossed1)
        self.crossed2 |= on_final_deck
        self.deck_ticks = torch.where(on_final_deck, self.deck_ticks + 1, torch.zeros_like(self.deck_ticks))

        foot_min = torch.minimum(foot_l, foot_r)
        reg1 = self.crossed1 & ~self.crossed2 & (foot_min < self.h1_step - 0.085)
        reg2 = self.crossed2 & (foot_min < final_z - 0.085)

        yaw_err = (yaw - self.yaw0 + math.pi).remainder(2.0 * math.pi) - math.pi
        bad_pose = (
            broken
            | (pitch > math.radians(44.0))
            | (roll > math.radians(36.0))
            | (self.rot[:, 2, 2] < 0.55)
            | (rel_base_z < 0.085)
            | (closure >= CLOSURE_LIMIT)
            | (self.p[:, 1].abs() > 3.60)
        )
        failed = bad_pose | reg1 | reg2

        # 5. Anti-backflip & real hardware wheel/torque protection (directly kills -87 deg backflip on tail-heavy REAL_NX!)
        nose_up_excess = (-min_pitch_signed - math.radians(20.0)).clamp_min(0.0)
        backflip_pen = 18.0 * (nose_up_excess / 0.14).square()
        qdw_pen = 0.030 * (max_qdw - 36.0).clamp_min(0.0).square()
        tl_pen = 0.015 * (max_tl - 32.0).clamp_min(0.0).square()

        # 6. Top-deck anti-overshoot & smooth stopping
        deck_v_err = (vx_b - self.cmd_vx).abs()
        deck_overspeed = (vx_b - self.cmd_vx).clamp_min(0.0) * on_final_deck.float()
        stop_coast = (self.p[:, 0] - (final_edge + 0.45)).clamp_min(0.0) * (self.deck_stop_mode & self.crossed2).float()
        r_deck = (
            4.5 * on_final_deck.float() * torch.exp(-((rel_base_z - self.height) / 0.048).square())
            + 4.0 * on_final_deck.float() * torch.exp(-deck_v_err.square() / 0.09)
            - 4.5 * deck_v_err.clamp_max(2.5) * on_final_deck.float()
        )
        r_deck_overshoot = 0.35 * deck_overspeed + 0.50 * deck_overspeed.square().clamp_max(4.0) + 0.45 * stop_coast.clamp_max(2.0)
        r_yaw = -0.35 * yaw_err.square() * (~self.crossed2 | (self.deck_turn_wz.abs() < 0.05)).float()
        r_att_pen = (
            6.5 * ((pitch - math.radians(18.0)).clamp_min(0.0) / 0.12).square()
            + backflip_pen
            + 4.0 * (roll / 0.15).square()
            + 0.04 * (self.v[:, 3].square() + self.v[:, 4].square() + 0.4 * self.v[:, 5].square())
            + 1.5 * (-vx_b).clamp_min(0.0)
            + 0.012 * (f_belly - 5.0).clamp_min(0.0).clamp_max(40.0)
            + qdw_pen
            + tl_pen
        )

        dt_tick = 0.02
        stage1_w = torch.where(self.is_double, 14.0, 7.0)
        stage1_bonus = stage1_w * (self.crossed1 & ~self.stage1_paid).float()
        self.stage1_paid |= self.crossed1
        vel_settled = deck_v_err <= 0.38
        deck_done = (self.deck_ticks >= 32) & vel_settled & ~failed
        final_w = torch.where(self.is_double, 42.0, torch.where(self.course == 5, 22.0, 18.0))
        final_bonus = final_w * (deck_done & ~self.final_paid).float()
        self.final_paid |= deck_done
        time_cost = 0.25 * (~on_final_deck).float()

        reward = (
            r_prog
            + r_lift_pot
            + r_brake_pot
            + stage1_bonus
            + final_bonus
            + dt_tick * (r_guide + r_speed_prep + r_lift_dense + r_deck + r_yaw - unload_pen - r_att_pen - time_cost)
            - r_deck_overshoot
            - smooth_cost
            - 10.0 * failed.float()
        )
        reward = torch.nan_to_num(reward, nan=-10.0, posinf=25.0, neginf=-10.0)

        timeout = (self.tick >= 440) | (self.deck_ticks >= 50)
        done = failed | timeout

        if bool(done.any()):
            succ = done & ~failed & (self.deck_ticks >= 28)
            c0 = self.course == 0
            c1 = self.course == 1
            cd = self.is_double
            cdist = self.course == 5
            cnom = self.is_nominal_world
            self.nav_stats += torch.stack(
                (
                    done.sum(), (done & failed).sum(), succ.sum(), (done & self.crossed1).sum(),
                    (done & c0).sum(), (succ & c0).sum(),
                    (done & c1).sum(), (succ & c1).sum(),
                    (done & cd).sum(), (succ & cd).sum(),
                    (done & cdist).sum(), (succ & cdist).sum(),
                    (done & cnom).sum(), (succ & cnom).sum(),
                )
            ).long()

        self.previous.copy_(applied)
        self.reset(done)

        settled = self.tick >= 16
        final_edge_n = torch.where(self.is_double, self.edge2_x, self.edge1_x)
        trig_x = torch.where(self.early_release, final_edge_n - 0.10, final_edge_n + 0.06)
        past_trig = (self.p[:, 0] > trig_x) & (~self.is_double | self.crossed1)
        deck_brake_now = self.deck_stop_mode & (self.crossed2 | (self.early_release & past_trig))
        deck_slow_now = self.deck_slow_mode & (self.crossed2 | past_trig)
        target_v = torch.where(
            settled & ~deck_brake_now,
            torch.where(deck_slow_now, self.deck_slow_vx, self.speed_goal),
            torch.zeros_like(self.speed_goal),
        )
        ramped_v = self.cmd_vx + (target_v - self.cmd_vx) / 7.0
        self.cmd_vx = torch.where(self.raw_step_cmd | deck_brake_now, target_v, ramped_v)

        qw2, qx2, qy2, qz2 = self.p[:, 3:7].unbind(1)
        yaw_now = torch.atan2(2.0 * (qw2 * qz2 + qx2 * qy2), 1.0 - 2.0 * (qy2 * qy2 + qz2 * qz2))
        dyaw = (self.yaw0 - yaw_now + math.pi).remainder(2.0 * math.pi) - math.pi
        deck_wz = torch.where(self.crossed2 & (self.deck_turn_wz.abs() > 0.05), self.deck_turn_wz, (1.8 * dyaw).clamp(-1.0, 1.0))
        self.cmd_wz = torch.where(settled, deck_wz, torch.zeros_like(dyaw))

        self.observe()
        self.update_nav_features()
        self.hist = torch.cat((self.hist[:, 1:], self.obs[:, None, :]), dim=1)
        self.hist[done] = self.obs[done, None, :]
        return self.obs, self.hist.flatten(1), reward, done
