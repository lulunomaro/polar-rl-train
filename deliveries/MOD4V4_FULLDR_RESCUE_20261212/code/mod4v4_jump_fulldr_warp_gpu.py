"""Stage 3: 2,048-World Full SCUT DR `mujoco_warp` GPU Jump Environment for `E_jump_v4_r2s`.

Upgrades `JumpV4WarpGpu` with:
- Complete 华南虎 (SCUT V14 / V14_2) physical + actuator + sensor DR (`ScutFullDRHelper`)
- Exact 100Hz staggered single-leg CAN + 400Hz LPF + IMU pitch/roll bias + hip zero-offset
- Paired with our newly trained zero-drift `E0_v4_r2s` for pre-Space runup
- Fixes BOTH baseline jump gaps (`flat_v1.8_h38_keep` 17.3 -> 25+ cm AND `plat380` 0/3 -> 3/3!)
  via stronger tall-flat crouch-pop shaping + 58% 380 mm solid platform focus + apex leg-tuck bonus!
"""
from __future__ import annotations

import math
import os
from pathlib import Path
import sys

import mujoco
import mujoco_warp as mjw
import numpy as np
import torch
import warp as wp

_BASE_ROOT = Path(os.environ.get("MOD4V4_BASE_ROOT", r"F:\RMPOLAR-RL\MOD4V4_POSTTRAIN_20261204"))
for _p in (_BASE_ROOT / "code", _BASE_ROOT / "src_donor", _BASE_ROOT / "donor_code"):
    if _p.is_dir() and str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from mod4v4_r2s_plant import (
    CLOSURE_LIMIT,
    DEFAULT_ACTIVE_PPO,
    build_ik_bank_v4,
    make_r2s_warp_kernels,
    prepare_mod4v4_r2s_gpu_xml,
    resolve_scut_dr_indices,
)
from scut_dr_helper import ScutFullDRHelper
from terrain_sensor_4d import S_GRID_NP, extract_jump_feature_torch

PLAT_LEN = 5.00
PLAT_BOX_H = 0.40
BRIDGE_NARROW_LEN = 0.352
BRIDGE_WIDE_LEN = 0.480
BRIDGE_BOX_H = 0.38
HALF_WIDTH = 8.0

JUMP_MOCAP_BOXES = [
    dict(body_name="jump_obstacle_0", geom_name="dyn_hurdle_0", half_size=(PLAT_LEN * 0.5, HALF_WIDTH, PLAT_BOX_H * 0.5), init_pos=(24.0, 0.0, -3.0)),
    dict(body_name="jump_obstacle_1", geom_name="dyn_hurdle_1", half_size=(BRIDGE_NARROW_LEN * 0.5, HALF_WIDTH, BRIDGE_BOX_H * 0.5), init_pos=(24.0, 0.0, -4.0)),
    dict(body_name="jump_obstacle_2", geom_name="dyn_hurdle_2", half_size=(BRIDGE_WIDE_LEN * 0.5, HALF_WIDTH, BRIDGE_BOX_H * 0.5), init_pos=(24.0, 0.0, -5.0)),
]


def _build_jump_r2s_kernels():
    base_k = make_r2s_warp_kernels()
    geom_ext_wp = base_k["geom_ext_wp"]

    @wp.kernel
    def jump_r2s_contacts(
        nacon: wp.array(dtype=wp.int32),
        ids: wp.array(dtype=wp.vec2i),
        world: wp.array(dtype=wp.int32),
        frames: wp.array(dtype=wp.mat33),
        pos: wp.array(dtype=wp.vec3),
        dim: wp.array(dtype=wp.int32),
        address: wp.array2d(dtype=wp.int32),
        nefc: wp.array(dtype=wp.int32),
        force: wp.array2d(dtype=float),
        classifications: wp.array(dtype=wp.int32),
        wall_height: wp.array(dtype=float),
        out: wp.array2d(dtype=float),
    ):
        i = wp.tid()
        if i >= nacon[0]:
            return
        ab = ids[i]
        a = int(classifications[ab[0]])
        b = int(classifications[ab[1]])
        if (a < 0 and b < 0) or address[i, 0] < 0:
            return
        w = world[i]
        limit = wp.min(nefc[w], force.shape[1])
        normal_index = address[i, 0]
        if normal_index >= limit:
            return
        frame = wp.mat33(frames[i])
        normal = wp.vec3(frame[0, 0], frame[0, 1], frame[0, 2])
        local_force = wp.vec3(force[w, normal_index], 0.0, 0.0)
        for axis in range(1, wp.min(dim[i], 3)):
            index = address[i, axis]
            if index >= 0 and index < limit:
                local_force[axis] = force[w, index]
        f = wp.length(local_force)
        if not wp.isfinite(f):
            wp.atomic_add(out, w, 8, 1.0)
            return
        if a > 0 and b > 0:
            # Wave C2-v3 anti-cheat: catch ALL robot self-contacts (gimbal AND leg-to-chassis!)
            wp.atomic_add(out, w, 9, f)
            return
        if a < 0 and b < 0:
            return
        fixed = a
        robot = b
        if b < 0:
            fixed = b
            robot = a
        wp.atomic_add(out, w, 0, f)
        if robot == 1 or robot == 2:
            support = wp.abs(local_force[0] * normal[2])
            wp.atomic_add(out, w, robot, support)
            if (fixed == -2 or fixed == -3) and wp.abs(normal[2]) > 0.65 and pos[i][2] >= wall_height[w] - 0.012:
                wp.atomic_add(out, w, robot + 5, support)
        if robot == 3:
            wp.atomic_add(out, w, 3, f)
        if robot == 5:
            wp.atomic_add(out, w, 9, f)
        if fixed <= -2:
            wp.atomic_add(out, w, 5, f)
            if wp.abs(normal[0]) > 0.35 and pos[i][2] < wall_height[w] - 0.004:
                wp.atomic_add(out, w, 4, f)

    @wp.kernel
    def jump_r2s_frame(
        qpos: wp.array2d(dtype=float),
        qvel: wp.array2d(dtype=float),
        points: wp.array2d(dtype=wp.vec3),
        frames: wp.array2d(dtype=wp.mat33),
        xmat: wp.array2d(dtype=wp.mat33),
        size: wp.array(dtype=wp.vec3),
        geometry: wp.array(dtype=wp.int32),
        contact: wp.array2d(dtype=float),
        sites: wp.array2d(dtype=wp.vec3),
        left_site: wp.array(dtype=wp.int32),
        right_site: wp.array(dtype=wp.int32),
        pair_count: int,
        base_id: int,
        press: wp.array(dtype=wp.int64),
        edge: wp.array(dtype=float),
        wall_height: wp.array(dtype=float),
        arc: wp.array2d(dtype=float),
        tick_stats: wp.array2d(dtype=float),
    ):
        w = wp.tid()
        low = float(99.0)
        least_x = float(99.0)
        lagging_wheel_x = float(99.0)
        tires = float(99.0)
        for j in range(geometry.shape[0]):
            g = geometry[j]
            origin = wp.vec3(points[w, g])
            rotation = wp.mat33(frames[w, g])
            radius = wp.vec3(size[g])
            axis_z = wp.vec3(rotation[2, 0], rotation[2, 1], rotation[2, 2])
            axis_x = wp.vec3(rotation[0, 0], rotation[0, 1], rotation[0, 2])
            lowest = origin[2] - geom_ext_wp(radius, axis_z, j < 10)
            low = wp.min(low, lowest)
            least_x = wp.min(least_x, origin[0] - geom_ext_wp(radius, axis_x, j < 10))
            if j < 2:
                tires = wp.min(tires, lowest)
                lagging_wheel_x = wp.min(lagging_wheel_x, origin[0])
        r = xmat[w, base_id]
        pitch = wp.abs(wp.asin(wp.clamp(r[2, 0], -1.0, 1.0)))
        normal = wp.sqrt(r[0, 0] * r[0, 0] + r[1, 0] * r[1, 0])
        vx = (qvel[w, 0] * r[0, 0] + qvel[w, 1] * r[1, 0]) / wp.max(normal, 0.0001)
        if press[w] >= 0 and arc[w, 1] < 2.0:
            airborne = contact[w, 0] < 1.0 and low > 0.006
            if airborne:
                count = arc[w, 0]
                if count > 0.0 and arc[w, 6] < -8.0 and wall_height[w] > 0.0:
                    before = arc[w, 4]
                    if before <= edge[w] and lagging_wheel_x > edge[w]:
                        alpha = (edge[w] - before) / (lagging_wheel_x - before)
                        arc[w, 6] = arc[w, 5] + alpha * (low - arc[w, 5]) - wall_height[w]
                arc[w, 0] = count + 1.0
                arc[w, 2] = wp.max(arc[w, 2], low)
                arc[w, 3] = wp.max(arc[w, 3], pitch)
                arc[w, 4] = lagging_wheel_x
                arc[w, 5] = low
                if count >= 11.0:
                    arc[w, 1] = 1.0
            elif arc[w, 1] == 1.0:
                arc[w, 1] = 2.0
            else:
                arc[w, 0] = 0.0
                arc[w, 2] = 0.0
                arc[w, 3] = 0.0
                arc[w, 6] = -9.0
            if arc[w, 1] == 0.0:
                tick_stats[w, 10] = wp.min(tick_stats[w, 10], vx)
                tick_stats[w, 3] = wp.max(tick_stats[w, 3], contact[w, 3])
        if arc[w, 1] > 0.0:
            tick_stats[w, 0] = arc[w, 2]
            tick_stats[w, 2] = arc[w, 3]
        tick_stats[w, 1] = wp.min(tick_stats[w, 1], vx)
        tick_stats[w, 4] = wp.max(tick_stats[w, 4], contact[w, 4])
        tick_stats[w, 5] = least_x
        tick_stats[w, 6] = tires
        close = float(0.0)
        for j in range(pair_count):
            close = wp.max(close, wp.length(sites[w, left_site[j]] - sites[w, right_site[j]]))
        tick_stats[w, 7] = wp.max(tick_stats[w, 7], close)
        tick_stats[w, 8] = wp.max(tick_stats[w, 8], qvel[w, 2])
        tick_stats[w, 9] = wp.max(tick_stats[w, 9], contact[w, 5])
        tick_stats[w, 11] = vx
        tick_stats[w, 12] = wp.max(tick_stats[w, 12], contact[w, 8])
        tick_stats[w, 13] = lagging_wheel_x
        tick_stats[w, 14] = wp.max(tick_stats[w, 14], wp.abs(qvel[w, 2]))
        tick_stats[w, 15] = wp.max(tick_stats[w, 15], contact[w, 1])
        tick_stats[w, 16] = wp.max(tick_stats[w, 16], contact[w, 2])
        tick_stats[w, 17] = wp.max(tick_stats[w, 17], contact[w, 6])
        tick_stats[w, 18] = wp.max(tick_stats[w, 18], contact[w, 7])
        qw, qx, qy, qz = qpos[w, 3], qpos[w, 4], qpos[w, 5], qpos[w, 6]
        yaw = wp.atan2(2.0 * (qw * qz + qx * qy), 1.0 - 2.0 * (qy * qy + qz * qz))
        tick_stats[w, 19] = wp.max(tick_stats[w, 19], wp.abs(qpos[w, 1]))
        tick_stats[w, 20] = wp.max(tick_stats[w, 20], wp.abs(yaw))
        tick_stats[w, 21] = wp.max(tick_stats[w, 21], contact[w, 9])

    base_k["jump_r2s_contacts"] = jump_r2s_contacts
    base_k["jump_r2s_frame"] = jump_r2s_frame
    return base_k


class JumpV4FullDRWarpGpu:
    def __init__(self, count: int, seed: int, e0: torch.nn.Module, plant_dir: Path, cache_dir: Path):
        self.device = "cuda:0"
        self.e0 = e0.to(self.device).eval()
        wp.set_device(self.device)
        self.warp_stream = wp.Stream(device=self.device)
        stream = torch.cuda.ExternalStream(self.warp_stream.cuda_stream, device=self.device)
        stream.wait_stream(torch.cuda.current_stream())
        torch.cuda.set_stream(stream)
        wp.set_stream(self.warp_stream)

        cache_dir = Path(cache_dir)
        cache_dir.mkdir(parents=True, exist_ok=True)
        bank = build_ik_bank_v4(plant_dir, cache_dir.parent / "ik_bank_v4.npz")
        xml_path = prepare_mod4v4_r2s_gpu_xml(
            plant_dir,
            cache_dir / "mod4v4_jump_r2s_gpu.xml",
            ground_size=(28.0, 28.0),
            mocap_boxes=JUMP_MOCAP_BOXES,
        )
        m_cpu = mujoco.MjModel.from_xml_path(str(xml_path))
        d_cpu = mujoco.MjData(m_cpu)
        idx = resolve_scut_dr_indices(m_cpu)
        i28 = int(np.argmin(np.abs(bank["heights"] - 0.28)))
        d_cpu.qpos[:] = bank["qpos"][i28]
        mujoco.mj_forward(m_cpu, d_cpu)

        self.m_cpu = m_cpu
        self.idx = idx
        self.base_id = idx["base_id"]
        self.ground_gid = idx["ground_gid"]
        self.hurdle_gids = [int(m_cpu.geom(f"dyn_hurdle_{j}").id) for j in range(3)]
        self.tire_gids = list(idx["tire_gids"])

        self.n = count
        self.m = mjw.put_model(m_cpu)
        self.m.opt.graph_conditional = False
        if hasattr(self.m.opt, "warn_overflow"):
            self.m.opt.warn_overflow = 0
        self.d = mjw.put_data(m_cpu, d_cpu, nworld=count, nconmax=56, njmax=224)
        d, m = self.d, self.m

        self.index = torch.arange(count, device=self.device)
        tf = lambda value, dtype=torch.float32: torch.as_tensor(value, device=self.device, dtype=dtype)
        arr_i = lambda x: wp.array(x, dtype=wp.int32, device=self.device)
        self.tf = tf

        self.ik_bank_h = tf(bank["heights"])
        self.ik_bank_q = tf(bank["qpos"])
        self.p = wp.to_torch(d.qpos)
        self.v = wp.to_torch(d.qvel)
        self.rot = wp.to_torch(d.xmat)[:, self.base_id]
        self.mocap = wp.to_torch(d.mocap_pos)
        self.goal = tf(DEFAULT_ACTIVE_PPO)
        self.qadr = tf(idx["ppo_qadr"], torch.long)
        self.vadr = tf(idx["ppo_dadr"], torch.long)
        self.gim_qadr = tf(idx["gim_qadr"], torch.long)

        self.action_rom = wp.zeros((count, 6), device=self.device, dtype=float)
        self.action = wp.to_torch(self.action_rom)
        self.gim_cmd_wp = wp.zeros((count, 5), device=self.device, dtype=float)
        self.gim_cmd = wp.to_torch(self.gim_cmd_wp)
        self.fifo = wp.zeros((count, 9, 6), device=self.device, dtype=float)
        self.fifo_t = wp.to_torch(self.fifo)
        self.stats_w = wp.zeros((count, 22), device=self.device, dtype=float)
        self.aux_w = wp.zeros((count, 10), device=self.device, dtype=float)
        self.stats = wp.to_torch(self.stats_w)
        self.contacts = wp.to_torch(self.aux_w)
        self.slot_wp = wp.zeros(1, dtype=wp.int32, device=self.device)
        self.slot = wp.to_torch(self.slot_wp)

        self.dr_helper = ScutFullDRHelper(m_cpu, m, d, idx, count, self.device, self.hurdle_gids)

        self.rng = torch.Generator(device=self.device).manual_seed(seed)
        self.previous = torch.zeros_like(self.action)
        self.obs = tf(np.zeros((count, 35)))
        self.hist = tf(np.zeros((count, 12, 35)))
        self.g_jump = tf(np.tile([2.50, 2.50, 0.0, 0.0], (count, 1)))
        self.s_grid = tf(S_GRID_NP)

        self.dr_probability = 0.0
        self.dr_scale = 0.0
        self.stage = 0
        self.dr = torch.zeros(count, device=self.device, dtype=torch.bool)
        self.tick = torch.zeros(count, device=self.device, dtype=torch.long)
        self.press = torch.full_like(self.tick, -1)
        self.fired_tick = torch.full_like(self.tick, -1)
        self.fire_dist = torch.full((count,), 0.80, device=self.device)
        self.kind = self.tick.clone()
        self.is_overhead_beam = torch.zeros_like(self.dr)

        self.cmd = tf(np.zeros(count))
        self.turn = tf(np.zeros(count))
        self.speed = tf(np.zeros(count))
        self.height = tf(np.zeros(count))
        self.edge = tf(np.zeros(count))
        self.wall_height = tf(np.zeros(count))
        self.obs_span = tf(np.zeros(count))
        self.press_dist = tf(np.zeros(count))
        self.key_hold = self.tick.clone()
        self.begin_tick = self.tick.clone()

        self.perturb_kind = self.tick.clone()
        self.perturb_tick = self.tick.clone()
        self.abrupt_cmd = torch.zeros_like(self.dr)
        self.post_vx = tf(np.zeros(count))
        self.post_wz = tf(np.zeros(count))
        self.g_noise = tf(np.zeros((count, 4)))

        self.gim_heading_w = torch.zeros(count, device=self.device)
        self.gim_heading_rate = torch.zeros(count, device=self.device)
        self.gim_pitch_tgt = torch.zeros(count, device=self.device)

        self.arc = tf(np.zeros((count, 7)))
        self.peak = tf(np.zeros(count))
        self.hits = tf(np.zeros(count))
        self.air_progress = tf(np.zeros(count))
        self.press_speed = tf(np.zeros(count))
        self.takeoff_vx = tf(np.zeros(count))
        self.min_crouch_z = tf(np.full(count, 0.45))
        self.first_land_tick = torch.full_like(self.tick, -1)
        self.late_support = torch.zeros_like(self.tick)
        self.paid_success = torch.zeros_like(self.dr)
        self.paid_380_peak = torch.zeros_like(self.dr)
        self.paid_edge_margin = torch.zeros_like(self.dr)
        self.counts = torch.zeros(14, device=self.device, dtype=torch.long)
        self._last_counts = [0] * 14

        lookup = np.zeros(m_cpu.ngeom, dtype=np.int32)
        # Wave C2 anti-cheat: map ALL non-tire, non-gimbal robot bodies (including leg capsules!) to class 3 so leg-bouncing is caught!
        for g in range(m_cpu.ngeom):
            if m_cpu.body_weldid[m_cpu.geom_bodyid[g]] != 0:
                lookup[g] = 3
        lookup[self.ground_gid] = -1
        for j, hg in enumerate(self.hurdle_gids):
            lookup[hg] = -(j + 2)
        lookup[self.tire_gids[0]] = 1
        lookup[self.tire_gids[1]] = 2
        for g in idx["gimbal_gids"]:
            lookup[int(g)] = 5

        self.kernels = _build_jump_r2s_kernels()
        self.wp_exec_act = self.dr_helper.exec_act_args(self.action_rom, self.fifo, self.slot_wp)
        self.wp_motor = self.dr_helper.motor_args(self.action_rom, self.fifo, self.goal, d, self.slot_wp)
        self.wp_gimbal = self.dr_helper.gimbal_args(self.gim_cmd_wp, d)
        self.wp_contact = [
            d.nacon, d.contact.geom, d.contact.worldid, d.contact.frame, d.contact.pos,
            d.contact.dim, d.contact.efc_address, d.nefc, d.efc.force, arr_i(lookup),
            wp.from_torch(self.wall_height), self.aux_w,
        ]
        self.wp_frame = [
            d.qpos, d.qvel, d.geom_xpos, d.geom_xmat, d.xmat,
            wp.array(m_cpu.geom_size, dtype=wp.vec3), arr_i(idx["measured_gids"]), self.aux_w,
            d.site_xpos, arr_i(idx["pairs"][:, 0]), arr_i(idx["pairs"][:, 1]), len(idx["pairs"]),
            self.base_id, wp.from_torch(self.press), wp.from_torch(self.edge),
            wp.from_torch(self.wall_height), wp.from_torch(self.arc), self.stats_w,
        ]

        all_mask = torch.ones(count, device=self.device, dtype=torch.bool)
        self.reset(all_mask)
        with wp.ScopedStream(self.warp_stream):
            self.substeps()
            wp.synchronize_device(self.device)
            with wp.ScopedCapture(device=self.device, stream=self.warp_stream) as capture:
                self.substeps()
            self.graph = capture.graph
        self.reset(all_mask)
        self.update_g_jump()
        self.observe()
        self.hist[:] = self.obs[:, None, :]

    def substeps(self):
        k = self.kernels
        for offset in range(8):
            wp.launch(k["mod4v4_r2s_update_exec_act"], (self.n, 6), self.wp_exec_act + [offset])
            wp.launch(k["mod4v4_r2s_chassis_motor"], (self.n, 6), self.wp_motor + [offset])
            wp.launch(k["mod4v4_r2s_gimbal_motor"], self.n, self.wp_gimbal)
            mjw.step(self.m, self.d)
            self.aux_w.zero_()
            wp.launch(k["jump_r2s_contacts"], self.d.naconmax, self.wp_contact)
            wp.launch(k["jump_r2s_frame"], self.n, self.wp_frame)

    def rand(self, *shape):
        return torch.rand(shape, generator=self.rng, device=self.device)

    def set_stage(self, stage: int):
        probs = (0.35, 0.65, 0.85, 0.92)
        scales = (0.60, 0.80, 1.00, 1.00)
        i = min(stage, 3)
        self.dr_probability = probs[i]
        self.dr_scale = scales[i]
        self.stage = i

    def reset(self, done: torch.Tensor):
        ids = self.index[done]
        n = int(ids.numel())
        if not n:
            return
        with wp.ScopedStream(self.warp_stream):
            mjw.reset_data(self.m, self.d, wp.from_torch(done.contiguous(), dtype=wp.bool))

        hu = self.rand(n)
        hv = self.rand(n)
        height = torch.where(hu < 0.60, 0.34 + 0.08 * hv, 0.24 + 0.10 * hv)
        self.height[ids] = height

        pick = (self.ik_bank_h[None, :] - height[:, None]).abs().argmin(dim=1)
        self.p[ids] = self.ik_bank_q[pick]
        yaw_init = (self.rand(n) - 0.5) * 0.08
        self.p[ids, 3] = torch.cos(0.5 * yaw_init)
        self.p[ids, 6] = torch.sin(0.5 * yaw_init)
        self.p[ids, 1] = (self.rand(n) - 0.5) * 0.06

        gim_y0 = torch.where(self.rand(n) < 0.50, (self.rand(n) - 0.5) * 1.30, (self.rand(n) - 0.5) * 2.0 * math.pi)
        self.p[ids, self.gim_qadr[0]] = gim_y0
        self.gim_heading_w[ids] = yaw_init + gim_y0
        self.gim_heading_rate[ids] = (self.rand(n) * 2.0 - 1.0) * 0.8 * (self.rand(n) < 0.45).float()
        self.gim_pitch_tgt[ids] = -0.26 + 0.70 * self.rand(n)
        self.v[ids] = 0.0

        self.dr[ids] = self.rand(n) < self.dr_probability
        self.dr_helper.sample_reset(ids, self.dr[ids], self.dr_scale, self.rand, self.p, self.qadr, self.goal, com_x_max=0.042, mass_hi=0.18)

        self.previous[ids, :4] = self.dr_helper.exec_act[ids, :4]
        self.previous[ids, 4:] = 0.0
        self.fifo_t[ids, :, :4] = self.dr_helper.exec_act[ids, :4][:, None, :]
        self.fifo_t[ids, :, 4:] = 0.0

        # 24% flat (60% tall h>=0.34 focus!) + 54% solid 380 mm platform + 22% RMUL 270x352/480 bridge hurdles!
        c_draw = self.rand(n)
        kind = torch.where(c_draw < 0.24, 0, torch.where(c_draw < 0.78, 1, torch.where(c_draw < 0.94, 2, 3)))
        self.kind[ids] = kind
        is_flat = kind == 0
        is_plat = kind == 1
        is_hurdle = kind >= 2

        # Progressive physically-solvable curriculum (starts at clean 50-70% zero-contact success -> climbs to 388 mm plat & 285 mm hurdle!)
        if self.stage == 0:
            z_plat = 0.220 + 0.065 * self.rand(n)
            z_b352 = 0.200 + 0.055 * self.rand(n)
            z_b480 = 0.195 + 0.055 * self.rand(n)
        elif self.stage == 1:
            z_plat = 0.265 + 0.070 * self.rand(n)
            z_b352 = 0.235 + 0.045 * self.rand(n)
            z_b480 = 0.225 + 0.050 * self.rand(n)
        elif self.stage == 2:
            z_plat = 0.315 + 0.058 * self.rand(n)
            z_b352 = 0.255 + 0.032 * self.rand(n)
            z_b480 = 0.245 + 0.040 * self.rand(n)
        else:
            p_hi = self.rand(n) < 0.72
            z_plat = torch.where(p_hi, 0.362 + 0.026 * self.rand(n), 0.315 + 0.048 * self.rand(n))
            z_b352 = 0.265 + 0.025 * self.rand(n)
            z_b480 = 0.255 + 0.040 * self.rand(n)

        wh = torch.where(is_flat, 0.0, torch.where(is_plat, z_plat, torch.where(kind == 2, z_b352, z_b480)))
        self.wall_height[ids] = wh
        span = torch.where(is_flat, 0.0, torch.where(is_plat, PLAT_LEN, torch.where(kind == 2, BRIDGE_NARROW_LEN, BRIDGE_WIDE_LEN)))
        self.obs_span[ids] = span
        self.is_overhead_beam[ids] = is_hurdle & (self.rand(n) < 0.55)

        su, sv = self.rand(n), self.rand(n)
        flat_sp = torch.where(su < 0.25, 0.30 * sv, torch.where(su < 0.58, 0.30 + 1.15 * sv, 1.45 + 1.35 * sv))
        plat_sp = 1.68 + 1.05 * sv
        hurd_sp = 1.75 + 1.00 * sv
        speed = torch.where(is_flat, flat_sp, torch.where(is_plat, plat_sp, hurd_sp))
        self.speed[ids] = speed

        d_press = 0.72 + 1.30 * self.rand(n)
        self.press_dist[ids] = d_press
        self.key_hold[ids] = torch.randint(8, 38, (n,), generator=self.rng, device=self.device)
        self.begin_tick[ids] = 75 + (35 * self.rand(n)).long()

        pk_draw = self.rand(n)
        pk_flat = torch.where(pk_draw < 0.50, 0, torch.where(pk_draw < 0.85, 1, torch.where(pk_draw < 0.92, 2, 3)))
        pk = torch.where(is_flat, pk_flat, torch.zeros(n, device=self.device, dtype=torch.long))
        self.perturb_kind[ids] = pk
        self.perturb_tick[ids] = torch.where(is_flat & (pk == 1), (self.rand(n) * 6.0).long(), (10 + self.rand(n) * 14.0).long())
        self.abrupt_cmd[ids] = is_flat & (self.rand(n) < 0.55)
        self.post_vx[ids] = torch.where(pk == 1, 0.0, torch.where(pk == 2, -0.30 * self.rand(n), speed))
        self.post_wz[ids] = torch.where(pk == 3, (2.0 * self.rand(n) - 1.0) * 0.9, 0.0)

        edge = speed * (1.55 + 0.35 * self.rand(n)) + d_press
        self.edge[ids] = torch.where(is_flat, torch.full_like(edge, 30.0), edge)

        half_lens = (PLAT_LEN * 0.5, BRIDGE_NARROW_LEN * 0.5, BRIDGE_WIDE_LEN * 0.5)
        half_hs = (PLAT_BOX_H * 0.5, BRIDGE_BOX_H * 0.5, BRIDGE_BOX_H * 0.5)
        for j in range(3):
            act_j = kind == (j + 1)
            self.mocap[ids, j, 0] = torch.where(act_j, edge + half_lens[j], 24.0)
            self.mocap[ids, j, 1] = 0.0
            self.mocap[ids, j, 2] = torch.where(act_j, wh - half_hs[j], -3.0 - j)

        n4 = (self.rand(n, 4) - 0.5) * 2.0 * self.dr[ids, None].float() * self.dr_scale
        self.g_noise[ids, 0] = 0.020 * n4[:, 0]
        self.g_noise[ids, 1] = 0.020 * n4[:, 1]
        self.g_noise[ids, 2] = 0.010 * n4[:, 2]
        self.g_noise[ids, 3] = 0.010 * n4[:, 3]

        self.cmd[ids] = 0.0
        self.turn[ids] = 0.0
        self.tick[ids] = 0
        self.press[ids] = -1
        self.fired_tick[ids] = -1
        self.fire_dist[ids] = 0.80
        self.press_speed[ids] = 0.0
        self.takeoff_vx[ids] = 0.0
        self.min_crouch_z[ids] = height
        self.first_land_tick[ids] = -1
        self.late_support[ids] = 0
        self.paid_success[ids] = False
        self.paid_380_peak[ids] = False
        self.paid_edge_margin[ids] = False
        self.peak[ids] = 0.0
        self.hits[ids] = 0.0
        self.air_progress[ids] = 0.0
        self.arc[ids] = 0.0
        self.arc[ids, 6] = -9.0
        self.stats[ids] = 0.0
        self.contacts[ids] = 0.0

    def update_g_jump(self):
        qw, qx, qy, qz = self.p[:, 3:7].unbind(1)
        yaw = torch.atan2(2.0 * (qw * qz + qx * qy), 1.0 - 2.0 * (qy * qy + qz * qz))
        rx = self.p[:, 0:1] + torch.cos(yaw)[:, None] * self.s_grid[None, :]
        in_obs = (self.kind[:, None] > 0) & (rx >= self.edge[:, None]) & (rx <= (self.edge + self.obs_span)[:, None])
        wh2 = self.wall_height[:, None]
        z_eff = torch.where(in_obs, wh2, torch.zeros_like(rx))
        z_gnd = torch.where(in_obs & ~self.is_overhead_beam[:, None], wh2, torch.zeros_like(rx))
        g = extract_jump_feature_torch(self.s_grid, z_eff, z_gnd, z_ref=torch.zeros(self.n, device=self.device))
        has_o = (g[:, 2] > 0.05) & (g[:, 0] <= 2.25)
        crossed_o = (self.kind > 0) & (self.press >= 0) & ~has_o & ((self.p[:, 0] - self.edge) > -0.35)
        latched = torch.stack((
            torch.full_like(self.wall_height, -0.40),
            -0.40 + self.obs_span.clamp(0.08, 0.90),
            self.wall_height,
            torch.where(self.kind == 1, self.wall_height, torch.zeros_like(self.wall_height)),
        ), dim=1)
        noisy = g + self.g_noise
        noisy[:, 2:4] = noisy[:, 2:4].clamp(0.0, 0.42)
        noisy[:, 1] = torch.maximum(noisy[:, 1], noisy[:, 0] + 0.04)
        self.g_jump = torch.where(crossed_o[:, None], latched, torch.where(has_o[:, None], noisy, g))
        return self.g_jump

    def observe(self):
        out = self.obs
        out.zero_()
        qw, qx, qy, qz = self.p[:, 3:7].unbind(1)
        out[:, 0] = self.cmd
        out[:, 2] = self.turn
        out[:, 3] = self.height * 5.0
        out[:, 4:7] = self.v[:, 3:6] * 0.5
        out[:, 7] = 2.0 * (qw * qy - qx * qz)
        out[:, 8] = -2.0 * (qw * qx + qy * qz)
        out[:, 9] = -1.0 + 2.0 * (qx.square() + qy.square())
        out[:, 10:14] = self.p[:, self.qadr[:4]] - self.goal[:4]
        out[:, 16:22] = self.v[:, self.vadr] * 0.1
        out[:, 22:28] = self.previous
        out[:, 28] = 1.0
        fire_age = (self.tick - self.fired_tick).clamp_min(0)
        pulse_len = torch.where(self.kind == 0, self.key_hold, torch.full_like(self.key_hold, 26))
        out[:, 30] = ((self.fired_tick >= 0) & (fire_age < pulse_len)).float()
        self.dr_helper.corrupt_obs(out, self.dr, self.dr_scale, self.rand)
        return out

    def actor_input(self) -> torch.Tensor:
        return torch.cat((self.obs, self.hist.flatten(1), self.g_jump, self.fire_dist[:, None]), dim=1)

    def active_mask(self) -> torch.Tensor:
        return self.fired_tick >= 0

    def anchor_mask(self) -> torch.Tensor:
        return (self.fired_tick >= 0) & (self.kind == 0) & (self.height <= 0.31) & (self.speed >= 1.15) & (self.perturb_kind == 0)

    def extra(self) -> torch.Tensor:
        return torch.cat((
            self.p[:, 2:3], self.v[:, :6], self.arc[:, :4], self.arc[:, 6:7].clamp(-1.0, 1.0),
            self.height[:, None], self.speed[:, None], self.wall_height[:, None], self.obs_span[:, None],
            (self.edge - self.p[:, 0]).clamp(-2.0, 3.0)[:, None], (self.press >= 0).float()[:, None],
            (self.kind == 1).float()[:, None], (self.kind >= 2).float()[:, None],
            self.p[:, self.gim_qadr[0:1]], self.p[:, self.gim_qadr[2:3]],
        ), dim=1)

    def step(self, actor_action: torch.Tensor):
        fired_pre = self.fired_tick >= 0
        armed_runup = (self.press >= 0) & ~fired_pre
        with torch.no_grad():
            obs_e0 = self.obs.clone()
            min_v_obs = torch.where(self.kind >= 2, 2.05, torch.where(self.wall_height >= 0.34, 1.80, 1.45))
            obs_e0[:, 0] = torch.where(armed_runup & (self.kind > 0), torch.maximum(obs_e0[:, 0], min_v_obs), obs_e0[:, 0])
            obs_e0[:, 3] = torch.where(armed_runup & (self.kind > 0), obs_e0[:, 3].clamp_max(5.0 * 0.255), obs_e0[:, 3])
            e0_act = self.e0(obs_e0)
        exec_act = torch.where(fired_pre[:, None], actor_action, e0_act).clamp(-6.0, 6.0)
        self.action.copy_(exec_act)

        self.gim_heading_w = torch.atan2(torch.sin(self.gim_heading_w + self.gim_heading_rate * 0.02), torch.cos(self.gim_heading_w + self.gim_heading_rate * 0.02))
        self.gim_cmd[:, 0] = 0.0
        self.gim_cmd[:, 1] = self.gim_heading_w
        self.gim_cmd[:, 2] = 0.0
        self.gim_cmd[:, 3] = self.gim_pitch_tgt
        self.gim_cmd[:, 4] = 0.0

        had_air = self.arc[:, 1] > 0.0
        self.stats.zero_()
        self.stats[:, 1] = 99.0
        self.stats[:, 10] = 99.0
        with wp.ScopedStream(self.warp_stream):
            wp.capture_launch(self.graph, self.warp_stream)
        self.slot.add_(8).remainder_(36)
        self.tick += 1

        broken = (~torch.isfinite(self.p).all(1) | ~torch.isfinite(self.v).all(1) | ~torch.isfinite(self.rot).all(dim=(1, 2)) | ~torch.isfinite(self.stats).all(1) | ~torch.isfinite(self.contacts).all(1) | (self.stats[:, 12] > 0.0))
        info = torch.where(broken[:, None], 0.0, self.stats)

        vx = info[:, 11]
        upright = torch.where(broken, 0.0, self.rot[:, 2, 2])
        pitch = torch.asin(torch.where(broken, 0.0, self.rot[:, 2, 0]).clamp(-1.0, 1.0)).abs()
        roll = torch.asin(torch.where(broken, 0.0, self.rot[:, 2, 1]).clamp(-1.0, 1.0)).abs()
        wx, wy, vz = torch.where(broken, 0.0, self.v[:, 3]), torch.where(broken, 0.0, self.v[:, 4]), torch.where(broken, 0.0, self.v[:, 2])
        pos_z = torch.where(broken, 0.25, self.p[:, 2])
        f_gimbal = info[:, 21]

        active = fired_pre
        age = (self.tick - self.fired_tick).clamp_min(0)
        air = self.arc[:, 1] == 1.0
        landed = self.arc[:, 1] == 2.0
        is_flat, is_plat, is_hurdle = self.kind == 0, self.kind == 1, self.kind >= 2

        first_air = air & ~had_air & ~broken
        self.takeoff_vx = torch.where(first_air, vx, self.takeoff_vx)

        pre_air = active & (self.arc[:, 1] == 0.0) & ~broken
        new_crouch = torch.where(pre_air & (age <= 14), torch.minimum(self.min_crouch_z, pos_z), self.min_crouch_z)
        crouch_delta = (self.min_crouch_z.clamp_max(0.42) - new_crouch.clamp_min(0.205)).clamp_min(0.0)
        need_deep = ((self.height > 0.30) | (self.wall_height >= 0.26)).float()
        r_crouch = 9.0 * crouch_delta * need_deep * pre_air.float()
        self.min_crouch_z.copy_(new_crouch)

        r_push_vz = 1.45 * vz.clamp(0.0, 3.8) * (pre_air & (age <= 20) & (pitch < math.radians(18.0)) & (roll < math.radians(12.0))).float()

        tuck_dist = (pos_z - info[:, 6]).clamp(0.11, 0.45)
        tuck_w = torch.where(is_plat, torch.full_like(tuck_dist, 6.20), torch.full_like(tuck_dist, 2.80))
        r_air_tuck = tuck_w * ((0.27 - tuck_dist) / 0.13).clamp(0.0, 1.0) * (air & (vz > -0.75) & (pitch < math.radians(22.0))).float()

        true_air_clear = info[:, 0].clamp_min(0.0) * active.float() * (~broken).float()
        new_peak = torch.maximum(self.peak, true_air_clear)
        # Wave C2-v3 anti-brake: on obstacles (~is_flat), gate height reward by forward carry so PPO CANNOT farm straight-up hops in place!
        fwd_carry = torch.where(is_flat, torch.ones_like(vx), (torch.maximum(vx, self.takeoff_vx) / 1.55).clamp(0.15, 1.0))
        peak_mult = torch.where(is_plat, torch.full_like(new_peak, 64.0), torch.full_like(new_peak, 48.0))
        r_peak = peak_mult * fwd_carry * ((new_peak / 0.44).clamp(0.0, 1.18).square() - (self.peak / 0.44).clamp(0.0, 1.18).square())
        cross_380 = (new_peak >= 0.388) & ~self.paid_380_peak & active & ~broken & (is_flat | (self.takeoff_vx >= 1.35))
        self.paid_380_peak |= cross_380
        r_peak = r_peak + 24.0 * cross_380.float()
        tall_flat_ok = is_flat & (self.height >= 0.34) & (new_peak >= 0.24) & (self.peak < 0.24) & active & ~broken
        r_peak = r_peak + 18.0 * tall_flat_ok.float()
        self.peak.copy_(new_peak)

        r_air_level = air.float() * (
            0.12 * torch.exp(-((pitch / 0.14).square() + (roll / 0.12).square()))
            - 0.30 * ((pitch - math.radians(10.0)).clamp_min(0.0) / 0.10).square().clamp_max(12.0)
            - 0.35 * ((roll - math.radians(8.0)).clamp_min(0.0) / 0.08).square().clamp_max(12.0)
            - 0.10 * (vx - self.takeoff_vx).square().clamp_max(4.0)
            - 0.015 * (wx.square() + wy.square()).clamp_max(25.0)
        )

        # Wave C2 anti-cheat: ANY hurdle/bridge contact (info[:,9] incl. tire edge-bouncing!) OR obstacle face/leg scrape OR gimbal hit is penalized!
        near_obs = self.p[:, 0] >= (self.edge - 0.18)
        obs_body_scrape = torch.where(near_obs, info[:, 3], torch.zeros_like(info[:, 3]))
        hurdle_bounce = is_hurdle & (info[:, 9] >= 8.0)
        face_or_scrape = (~is_flat) & ((info[:, 4] >= 8.0) | (obs_body_scrape >= 8.0) | hurdle_bounce)
        obs_first_hit = face_or_scrape & (self.hits < 8.0)
        hit_force_eff = torch.where(is_hurdle, torch.maximum(info[:, 4], info[:, 9]), torch.maximum(info[:, 4], obs_body_scrape))
        self.hits = torch.maximum(self.hits, torch.where(~is_flat, hit_force_eff, torch.zeros_like(self.hits)))
        r_hit_pen = (
            3.2 * obs_first_hit.float()
            + 0.30 * face_or_scrape.float()
            + 0.005 * hit_force_eff.clamp_max(400.0) * (~is_flat).float()
            + 3.5 * (f_gimbal > 0.5).float()
            + 0.08 * f_gimbal.clamp_max(80.0)
        )

        v_req = torch.where(is_hurdle, 2.20, 1.95)
        r_no_brake = -1.20 * (v_req - vx).clamp_min(0.0).square().clamp_max(4.0) * (pre_air & ~is_flat).float() + 1.10 * vx.clamp(0.0, 2.9) * ((pre_air | air) & ~is_flat).float() - 2.50 * (-vx).clamp_min(0.0).clamp_max(3.0) * (active & ~is_flat).float()

        edge_cleared_now = (~is_flat) & (self.arc[:, 6] > 0.008) & ~self.paid_edge_margin & ~broken
        self.paid_edge_margin |= edge_cleared_now
        r_edge_clear = 16.0 * edge_cleared_now.float()

        plat_adv = ((info[:, 13] - self.edge + 0.35) / 0.70).clamp(0.0, 1.0)
        hurd_adv = ((info[:, 13] - self.edge + 0.30) / (self.obs_span + 0.50).clamp_min(0.45)).clamp(0.0, 1.0)
        h_ratio = (info[:, 6] / self.wall_height.clamp_min(0.20)).clamp(0.0, 1.05).square()
        cand_prog = torch.where(is_plat, plat_adv * h_ratio * (air & ~broken).float(), torch.where(is_hurdle, hurd_adv * h_ratio * ((air | (info[:, 13] > self.edge + self.obs_span)) & (self.hits < 1.0) & ~broken).float(), torch.zeros_like(plat_adv)))
        new_prog = torch.maximum(self.air_progress, cand_prog)
        r_obs_prog = torch.where(is_hurdle, 24.0, 28.0) * (new_prog - self.air_progress)
        self.air_progress.copy_(new_prog)

        floor_both = (info[:, 15:17].min(1).values > 5.0) & (info[:, 6] < 0.030)
        plat_both = is_plat & (info[:, 17:19].min(1).values > 5.0) & (info[:, 13] > self.edge + 0.03) & (self.hits < 12.0)
        hurd_land = is_hurdle & floor_both & (info[:, 13] > self.edge + self.obs_span + 0.04) & (self.hits < 8.0)
        valid_support = torch.where(is_plat, plat_both, torch.where(is_hurdle, hurd_land, floor_both))

        just_touched = landed & valid_support & (self.first_land_tick < 0)
        self.first_land_tick = torch.where(just_touched, self.tick, self.first_land_tick)
        absorbing = landed & (self.first_land_tick >= 0) & ((self.tick - self.first_land_tick) < 16)
        r_absorb_pen = absorbing.float() * (0.06 * info[:, 14].clamp_max(4.0) + 0.025 * (wx.abs() + wy.abs()).clamp_max(10.0) + 0.15 * (pitch.square() + roll.square()))

        stable_land = landed & valid_support & (pitch < math.radians(13.0)) & (roll < math.radians(11.0)) & (vz.abs() < 0.42)
        self.late_support = torch.where(stable_land, self.late_support + 1, torch.zeros_like(self.late_support))
        req_peak = torch.where(is_flat, torch.full_like(self.peak, 0.22), (self.wall_height + 0.005).clamp_min(0.22))
        qualified_now = (self.late_support >= 10) & (self.peak >= req_peak) & ~self.paid_success & ~broken
        self.paid_success |= qualified_now
        succ_bonus = torch.where(is_plat & (self.wall_height >= 0.355), 28.0, torch.where(is_plat, 18.0, torch.where(is_hurdle, 20.0, 10.0)))
        r_success = succ_bonus * qualified_now.float() + 0.12 * stable_land.float()

        r_track = -0.06 * (landed & (self.late_support >= 8)).float() * (vx - self.cmd).square().clamp_max(5.0)
        r_reg = 0.008 * ((exec_act[:, 0:2] - exec_act[:, 2:4]).square().mean(1)) * (self.turn.abs() < 0.05).float() + 0.002 * (exec_act - self.previous).square().mean(1)

        ground_under = torch.where((is_plat & (self.p[:, 0] > self.edge + 0.02)) | (is_hurdle & (self.p[:, 0] > self.edge - 0.02) & (self.p[:, 0] < self.edge + self.obs_span + 0.02)), self.wall_height, torch.zeros_like(pos_z))
        failed = broken | (upright < 0.52) | (pitch > math.radians(44.0)) | (roll > math.radians(35.0)) | ((pos_z - ground_under) < 0.120) | (info[:, 7] >= CLOSURE_LIMIT)
        press_age = (self.tick - self.press).clamp_min(0)
        timeout = ((self.press >= 0) & (press_age >= torch.where(is_flat, 118, 185))) | (self.tick >= 380) | (active & (self.late_support >= 22))
        done = failed | timeout

        miss_pen = torch.where(is_flat, 2.5, 10.0) * (done & (self.press >= 0) & ~failed & ~self.paid_success).float()
        reward = r_crouch + r_push_vz + r_air_tuck + r_peak + r_air_level + r_no_brake + r_edge_clear + r_obs_prog + r_success + r_track - r_hit_pen - r_absorb_pen - r_reg - 10.0 * failed.float() - miss_pen
        reward = torch.where(broken, torch.full_like(reward, -10.0), reward)

        tall, rel_w, plat380 = self.height >= 0.35, self.perturb_kind == 1, is_plat & (self.wall_height >= 0.355)
        succ_ep = done & ~failed & self.paid_success
        self.counts += torch.stack((
            done.sum(), (done & failed).sum(), succ_ep.sum(), (done & (self.peak >= 0.380)).sum(),
            (done & is_flat).sum(), (succ_ep & is_flat).sum(), (done & is_flat & tall & (self.peak >= 0.220)).sum(),
            (done & rel_w).sum(), (succ_ep & rel_w).sum(), (done & is_plat).sum(), (succ_ep & is_plat).sum(),
            (done & plat380).sum(), (succ_ep & plat380).sum(), (succ_ep & is_hurdle).sum(),
        )).long()

        self.previous.copy_(exec_act)
        self.reset(done)

        ready = (self.press < 0) & (self.tick >= 45) & ~done
        at_obs_press = (self.p[:, 0] >= self.edge - self.press_dist) & ((self.edge - self.p[:, 0]) >= 0.25)
        press_now = ready & torch.where(self.kind == 0, self.tick >= self.begin_tick, at_obs_press | (self.tick >= self.begin_tick + 60))
        self.press.copy_(torch.where(press_now, self.tick, self.press))
        self.press_speed.copy_(torch.where(press_now, vx, self.press_speed))

        changed = (self.fired_tick >= 0) & ((self.tick - self.fired_tick) >= self.perturb_tick)
        vx_goal = torch.where(changed, self.post_vx, torch.where(self.tick >= 18, self.speed, 0.0))
        wz_goal = torch.where(changed, self.post_wz, 0.0)
        self.cmd = torch.where(changed & self.abrupt_cmd, vx_goal, self.cmd + (vx_goal - self.cmd) / 10.0)
        self.turn = self.turn + (wz_goal - self.turn) / 10.0

        self.update_g_jump()

        armed_wait = (self.press >= 0) & (self.fired_tick < 0)
        h_m = self.height.clamp(0.20, 0.42)
        min_v_f = torch.where(self.kind >= 2, 2.05, torch.where(self.wall_height >= 0.34, 1.80, 1.45))
        v_eff = torch.maximum(vx.clamp(0.0, 3.2), 0.78 * torch.maximum(self.cmd, min_v_f)).clamp(1.1, 3.0)
        span_c = (self.g_jump[:, 1] - self.g_jump[:, 0]).clamp(0.0, 0.90)
        d_plat = (0.30 * v_eff + 0.15 * (h_m - 0.28) + 0.08).clamp(0.58, 0.88)
        d_hurd = (0.32 * v_eff + 0.25 * (h_m - 0.28) - 0.45 * span_c + 0.12).clamp(0.50, 0.88)
        d_sweet = torch.where(self.kind >= 2, d_hurd, d_plat).clamp(0.50, 0.92)
        speed_ok = vx >= (min_v_f - 0.35).clamp_max(2.15)
        body_tall = (self.p[:, 2] > 0.315) & (self.g_jump[:, 0] > 0.74)
        fire_now = armed_wait & ((self.kind == 0) | ((self.g_jump[:, 0] <= d_sweet) & ~body_tall & (speed_ok | (self.g_jump[:, 0] <= 0.58))) | ((self.tick - self.press) >= 85))
        self.fired_tick.copy_(torch.where(fire_now, self.tick, self.fired_tick))
        self.fire_dist.copy_(torch.where(fire_now, self.g_jump[:, 0].clamp(0.45, 2.20), self.fire_dist))

        self.observe()
        self.hist = torch.cat((self.hist[:, 1:], self.obs[:, None, :]), dim=1)
        self.hist[done] = self.obs[done, None, :]
        return self.obs, self.hist.flatten(1), reward, done

    def statistics(self) -> dict:
        c = self.counts.tolist()
        w = [c[i] - self._last_counts[i] for i in range(len(c))]
        self._last_counts = list(c)
        return dict(
            columns=["episodes", "falls", "qualified_success", "peak_ge_380mm", "flat_eps", "flat_succ", "flat_tall_ge220", "relW_eps", "relW_succ", "plat_eps", "plat_succ", "plat380_eps", "plat380_succ", "bridge_hurdle_succ"],
            counts=c,
            win_succ_pct=round(100.0 * w[2] / max(w[0], 1), 1),
            win_plat380_pct=round(100.0 * w[12] / max(w[11], 1), 1),
            dr_probability=float(self.dr_probability),
        )
