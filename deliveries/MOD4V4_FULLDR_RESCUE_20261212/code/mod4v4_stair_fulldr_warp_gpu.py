"""Stage 2: 2,048-World Full SCUT DR `mujoco_warp` GPU Stair Environment for `E_stair_v4_r2s`.

Upgrades `StairV4WarpGpu` with:
- Complete 华南虎 (SCUT V14 / V14_2) physical + actuator + sensor DR (`ScutFullDRHelper`)
- Exact 100Hz staggered single-leg CAN + 400Hz LPF + IMU pitch/roll bias + hip zero-offset
- Paired with our newly trained zero-drift `E0_v4_r2s` for pre-stair approach & post-stair handoff
- Strict zero gimbal-leg self-collision penalty across ALL 6 stair courses (single200, oblique, RMUL double400, RMUC double350, curb110, step250)!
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
from terrain_sensor_4d import S_GRID_NP, extract_profile_torch

BOX_HALF_X = 4.0
BOX_HALF_Y = 8.0
BOX_HALF_Z = 0.25

STAIR_MOCAP_BOXES = [
    dict(body_name="stair_obstacle_0", geom_name="stair_geom_0", half_size=(BOX_HALF_X, BOX_HALF_Y, BOX_HALF_Z), init_pos=(18.0, 0.0, -3.0)),
    dict(body_name="stair_obstacle_1", geom_name="stair_geom_1", half_size=(BOX_HALF_X, BOX_HALF_Y, BOX_HALF_Z), init_pos=(18.0, 0.0, -4.0)),
]


def _build_stair_r2s_kernels():
    base_k = make_r2s_warp_kernels()
    geom_ext_wp = base_k["geom_ext_wp"]

    @wp.kernel
    def stair_r2s_contacts(
        nacon: wp.array(dtype=wp.int32),
        ids: wp.array(dtype=wp.vec2i),
        world: wp.array(dtype=wp.int32),
        frames: wp.array(dtype=wp.mat33),
        dim: wp.array(dtype=wp.int32),
        address: wp.array2d(dtype=wp.int32),
        nefc: wp.array(dtype=wp.int32),
        force: wp.array2d(dtype=float),
        classifications: wp.array(dtype=wp.int32),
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
            wp.atomic_add(out, w, 7, 1.0)
            return
        if a > 0 and b > 0:
            if a == 5 or b == 5:
                wp.atomic_add(out, w, 8, f)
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
            if wp.abs(normal[2]) > 0.50:
                wp.atomic_add(out, w, robot, wp.abs(local_force[0] * normal[2]))
            if fixed <= -2 and wp.abs(normal[0]) > 0.55:
                wp.atomic_add(out, w, robot + 2, wp.abs(local_force[0] * normal[0]))
        elif robot == 3:
            wp.atomic_add(out, w, 5, f)
        elif robot == 4:
            wp.atomic_add(out, w, 6, f)
        elif robot == 5:
            wp.atomic_add(out, w, 8, f)

    @wp.kernel
    def stair_r2s_frame(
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
        tick_stats: wp.array2d(dtype=float),
    ):
        w = wp.tid()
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
            lowest = origin[2] - geom_ext_wp(rad, axis_z, True)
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

        pitch = wp.abs(wp.asin(wp.clamp(-r[2, 0], -1.0, 1.0)))
        roll = wp.abs(wp.atan2(r[2, 1], r[2, 2]))
        vx_b = (qvel[w, 0] * fx + qvel[w, 1] * fy) / horiz

        close = float(0.0)
        for j in range(pair_count):
            close = wp.max(close, wp.length(sites[w, left_site[j]] - sites[w, right_site[j]]))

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
        tick_stats[w, 10] = wp.max(tick_stats[w, 10], pitch)
        tick_stats[w, 11] = wp.max(tick_stats[w, 11], roll)
        tick_stats[w, 12] = wp.max(tick_stats[w, 12], close)
        tick_stats[w, 13] = vx_b
        tick_stats[w, 14] = qvel[w, 0]
        tick_stats[w, 15] = wp.max(tick_stats[w, 15], contact[w, 7])
        tick_stats[w, 16] = wp.max(tick_stats[w, 16], contact[w, 8])
        tick_stats[w, 17] = wp.max(tick_stats[w, 17], contact[w, 5])  # Wave C1: wire 7g guide-roller impact force!

    base_k["stair_r2s_contacts"] = stair_r2s_contacts
    base_k["stair_r2s_frame"] = stair_r2s_frame
    return base_k


class StairV4FullDRWarpGpu:
    def __init__(self, count: int, seed: int, e0_model: torch.nn.Module, plant_dir: Path, cache_dir: Path):
        self.device = "cuda:0"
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
            cache_dir / "mod4v4_stair_r2s_gpu.xml",
            ground_size=(26.0, 26.0),
            mocap_boxes=STAIR_MOCAP_BOXES,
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
        self.stair_gids = [int(m_cpu.geom("stair_geom_0").id), int(m_cpu.geom("stair_geom_1").id)]
        self.tire_gids = list(idx["tire_gids"])

        self.n = count
        self.m = mjw.put_model(m_cpu)
        self.m.opt.graph_conditional = False
        if hasattr(self.m.opt, "warn_overflow"):
            self.m.opt.warn_overflow = 0
        self.d = mjw.put_data(m_cpu, d_cpu, nworld=count, nconmax=56, njmax=224)
        d, m = self.d, self.m

        tf = lambda val, dtype=torch.float32: torch.as_tensor(val, device=self.device, dtype=dtype)
        arr_i = lambda x: wp.array(x, dtype=wp.int32, device=self.device)
        self.tf = tf
        self.index = torch.arange(count, device=self.device)
        self.e0 = e0_model.to(self.device).eval()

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
        self.stats_w = wp.zeros((count, 18), device=self.device, dtype=float)
        self.aux_w = wp.zeros((count, 9), device=self.device, dtype=float)
        self.stats = wp.to_torch(self.stats_w)
        self.contacts = wp.to_torch(self.aux_w)
        self.slot_wp = wp.zeros(1, dtype=wp.int32, device=self.device)
        self.slot = wp.to_torch(self.slot_wp)

        self.dr_helper = ScutFullDRHelper(m_cpu, m, d, idx, count, self.device, self.stair_gids)

        self.rng = torch.Generator(device=self.device).manual_seed(seed)
        self.previous = torch.zeros((count, 6), device=self.device)
        self.obs = torch.zeros((count, 35), device=self.device)
        self.hist = torch.zeros((count, 12, 35), device=self.device)

        self.dr_probability = 0.0
        self.dr_scale = 0.0
        self.dr = torch.zeros(count, device=self.device, dtype=torch.bool)
        self.tick = torch.zeros(count, device=self.device, dtype=torch.long)

        self.course = torch.zeros(count, device=self.device, dtype=torch.long)
        self.is_double = torch.zeros(count, device=self.device, dtype=torch.bool)
        self.edge1_x = torch.zeros(count, device=self.device)
        self.edge2_x = torch.zeros(count, device=self.device)
        self.h1_step = torch.zeros(count, device=self.device)
        self.z_top2 = torch.zeros(count, device=self.device)
        self.yaw0 = torch.zeros(count, device=self.device)
        self.speed_goal = torch.zeros(count, device=self.device)
        self.deck_stop_mode = torch.zeros(count, device=self.device, dtype=torch.bool)
        self.deck_slow_mode = torch.zeros(count, device=self.device, dtype=torch.bool)
        self.deck_slow_vx = torch.full((count,), 0.55, device=self.device)
        self.early_release = torch.zeros(count, device=self.device, dtype=torch.bool)
        self.deck_turn_wz = torch.zeros(count, device=self.device)
        self.raw_step_cmd = torch.zeros(count, device=self.device, dtype=torch.bool)
        self.cmd_vx = torch.zeros(count, device=self.device)
        self.cmd_wz = torch.zeros(count, device=self.device)
        self.height = torch.full((count,), 0.28, device=self.device)

        self.gim_heading_w = torch.zeros(count, device=self.device)
        self.gim_heading_rate = torch.zeros(count, device=self.device)
        self.gim_pitch_tgt = torch.zeros(count, device=self.device)

        self.s_ray = tf(S_GRID_NP)
        self.g_step_true = torch.zeros((count, 4), device=self.device)
        self.g_step = torch.zeros((count, 4), device=self.device)
        self.g_delay = torch.zeros((count, 3, 4), device=self.device)
        self.g_pending = torch.ones(count, device=self.device, dtype=torch.bool)
        self.stair_hold_ticks = torch.zeros(count, device=self.device, dtype=torch.long)
        self.stair_active_mask = torch.zeros(count, device=self.device, dtype=torch.bool)

        self.max_x = torch.zeros(count, device=self.device)
        self.max_lift_stage = torch.zeros(count, device=self.device)
        self.min_brake_vx = torch.full((count,), 1.35, device=self.device)
        self.brake_armed = torch.zeros(count, device=self.device, dtype=torch.bool)
        self.crossed1 = torch.zeros(count, device=self.device, dtype=torch.bool)
        self.crossed2 = torch.zeros(count, device=self.device, dtype=torch.bool)
        self.stage1_paid = torch.zeros(count, device=self.device, dtype=torch.bool)
        self.final_paid = torch.zeros(count, device=self.device, dtype=torch.bool)
        self.deck_ticks = torch.zeros(count, device=self.device, dtype=torch.long)
        self.ep_gim_hit = torch.zeros(count, device=self.device, dtype=torch.bool)
        self.nav_stats = torch.zeros(13, device=self.device, dtype=torch.long)
        self._last_nav_stats = [0] * 13

        lookup = np.zeros(m_cpu.ngeom, dtype=np.int32)
        for gid in range(m_cpu.ngeom):
            if m_cpu.body_weldid[m_cpu.geom_bodyid[gid]] != 0:
                lookup[gid] = 4
        lookup[self.ground_gid] = -1
        lookup[self.stair_gids[0]] = -2
        lookup[self.stair_gids[1]] = -3
        for gid in idx["guide_gids"]:
            lookup[gid] = 3
        for gid in idx["gimbal_gids"]:
            lookup[gid] = 5
        lookup[self.tire_gids[0]] = 1
        lookup[self.tire_gids[1]] = 2
        measured_gids = np.concatenate([idx["tire_gids"], idx["guide_gids"]]).astype(np.int32)

        self.kernels = _build_stair_r2s_kernels()
        self.wp_exec_act = self.dr_helper.exec_act_args(self.action_rom, self.fifo, self.slot_wp)
        self.wp_motor = self.dr_helper.motor_args(self.action_rom, self.fifo, self.goal, d, self.slot_wp)
        self.wp_gimbal = self.dr_helper.gimbal_args(self.gim_cmd_wp, d)
        self.wp_contact = [
            d.nacon, d.contact.geom, d.contact.worldid, d.contact.frame, d.contact.dim,
            d.contact.efc_address, d.nefc, d.efc.force, arr_i(lookup), self.aux_w,
        ]
        self.wp_frame = [
            d.qpos, d.qvel, d.geom_xpos, d.geom_xmat, d.xmat,
            wp.array(m_cpu.geom_size, dtype=wp.vec3), arr_i(measured_gids), self.aux_w,
            d.site_xpos, arr_i(idx["pairs"][:, 0]), arr_i(idx["pairs"][:, 1]), len(idx["pairs"]),
            self.base_id, self.stats_w,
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
        self.observe()
        self.update_nav_features()
        self.hist[:] = self.obs[:, None, :]

    def substeps(self):
        k = self.kernels
        for offset in range(8):
            wp.launch(k["mod4v4_r2s_update_exec_act"], (self.n, 6), self.wp_exec_act + [offset])
            wp.launch(k["mod4v4_r2s_chassis_motor"], (self.n, 6), self.wp_motor + [offset])
            wp.launch(k["mod4v4_r2s_gimbal_motor"], self.n, self.wp_gimbal)
            mjw.step(self.m, self.d)
            self.aux_w.zero_()
            wp.launch(k["stair_r2s_contacts"], self.d.naconmax, self.wp_contact)
            wp.launch(k["stair_r2s_frame"], self.n, self.wp_frame)

    def rand(self, *shape):
        return torch.rand(shape, generator=self.rng, device=self.device)

    def set_stage(self, stage: int):
        probs = (0.40, 0.70, 0.90, 0.95)
        scales = (0.65, 0.85, 1.00, 1.00)
        i = min(stage, 3)
        self.dr_probability = probs[i]
        self.dr_scale = scales[i]

    def terrain_z(self, x: torch.Tensor) -> torch.Tensor:
        e1 = self.edge1_x[:, None]
        e2 = self.edge2_x[:, None]
        h1 = self.h1_step[:, None]
        z2 = self.z_top2[:, None]
        dbl = self.is_double[:, None]
        return torch.where(dbl & (x >= e2), z2, torch.where(x >= e1, h1, torch.zeros_like(x)))

    def update_nav_features(self):
        qw, qx, qy, qz = self.p[:, 3:7].unbind(1)
        yaw = torch.atan2(2.0 * (qw * qz + qx * qy), 1.0 - 2.0 * (qy * qy + qz * qz))
        rx = self.p[:, 0:1] + torch.cos(yaw)[:, None] * self.s_ray[None, :]
        rz = self.terrain_z(rx)
        raw = extract_profile_torch(self.s_ray, rz)
        self.g_step_true.copy_(raw)

        dr_s = torch.where(self.dr, 1.0, 0.20)[:, None]
        noise = (self.rand(self.n, 4) * 2.0 - 1.0) * self.tf([0.035, 0.015, 0.035, 0.015]) * dr_s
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

        max_d = torch.where(self.dr, 2, 0)
        rand_d = (self.rand(self.n) * (max_d.float() + 0.99)).long()
        self.g_step = self.g_delay[self.index, 2 - rand_d]

        v_wheel_est = 0.5 * (self.v[:, self.vadr[4]] + self.v[:, self.vadr[5]]) * 0.0625
        d_trig = (1.00 + 0.55 * (v_wheel_est - 1.15).clamp_min(0.0)).clamp_max(2.00)
        step_ahead = (self.g_step[:, 1] > 0.06) & (self.g_step[:, 0] <= d_trig)
        fwd_intent = self.cmd_vx > 0.12
        hold_len = torch.where(v_wheel_est <= 1.50, 18, 22)
        self.stair_hold_ticks = torch.where(step_ahead & fwd_intent, hold_len, (self.stair_hold_ticks - 1).clamp_min(0))
        self.stair_hold_ticks = torch.where((~step_ahead) & (self.cmd_vx < 0.18) & (self.stair_hold_ticks > 4), torch.full_like(self.stair_hold_ticks, 4), self.stair_hold_ticks)
        self.stair_hold_ticks = torch.where(self.cmd_vx < -0.05, 0, self.stair_hold_ticks)
        self.stair_active_mask = self.stair_hold_ticks > 0

    def reset(self, done: torch.Tensor):
        ids = self.index[done]
        n = int(ids.numel())
        if not n:
            return
        with wp.ScopedStream(self.warp_stream):
            mjw.reset_data(self.m, self.d, wp.from_torch(done.contiguous(), dtype=wp.bool))

        u_c = self.rand(n)
        c = torch.where(u_c < 0.24, 0, torch.where(u_c < 0.40, 1, torch.where(u_c < 0.74, 2, torch.where(u_c < 0.88, 3, torch.where(u_c < 0.93, 4, 5)))))
        self.course[ids] = c
        is_dbl = (c == 2) | (c == 3)
        self.is_double[ids] = is_dbl

        u_h = self.rand(n)
        h_val = torch.where(u_h < 0.55, 0.24 + 0.07 * self.rand(n), 0.31 + 0.11 * self.rand(n))
        self.height[ids] = h_val
        pick = (self.ik_bank_h[None, :] - h_val[:, None]).abs().argmin(dim=1)
        self.p[ids] = self.ik_bank_q[pick]

        fast_cohort = self.rand(n) < 0.45
        dist0 = torch.where(fast_cohort, 2.30 + 2.40 * self.rand(n), 0.45 + 1.55 * self.rand(n))
        e1 = torch.zeros(n, device=self.device)
        tread = torch.where(c == 2, 1.12 + 0.36 * self.rand(n), 0.70 + 0.34 * self.rand(n))
        e2 = torch.where(is_dbl, e1 + tread, torch.full_like(e1, 20.0))
        h1 = torch.where(c == 4, 0.11, torch.where(c == 5, 0.245, 0.20))
        z2 = torch.where(c == 2, 0.40, torch.where(c == 3, 0.30 + 0.05 * self.rand(n), h1))

        self.edge1_x[ids] = e1
        self.edge2_x[ids] = e2
        self.h1_step[ids] = h1
        self.z_top2[ids] = z2

        sign_yaw = torch.where(self.rand(n) < 0.5, -1.0, 1.0)
        yaw = torch.where(c == 1, sign_yaw * (math.radians(14.0) + math.radians(13.0) * self.rand(n)), (self.rand(n) - 0.5) * math.radians(20.0))
        self.yaw0[ids] = yaw

        cos_y = torch.cos(yaw).clamp_min(0.75)
        self.p[ids, 0] = -dist0 * cos_y
        self.p[ids, 1] = -dist0 * torch.sin(yaw) + (self.rand(n) - 0.5) * 0.20
        self.p[ids, 2] = self.ik_bank_h[pick] + 0.002
        self.p[ids, 3] = torch.cos(0.5 * yaw)
        self.p[ids, 4:6] = 0.0
        self.p[ids, 6] = torch.sin(0.5 * yaw)

        gim_y0 = torch.where(self.rand(n) < 0.70, (self.rand(n) - 0.5) * 1.40, (self.rand(n) - 0.5) * 2.0 * math.pi)
        self.p[ids, self.gim_qadr[0]] = gim_y0
        self.gim_heading_w[ids] = yaw + gim_y0
        self.gim_heading_rate[ids] = (self.rand(n) * 2.0 - 1.0) * 0.8 * (self.rand(n) < 0.50).float()
        self.gim_pitch_tgt[ids] = -0.26 + 0.70 * self.rand(n)
        self.v[ids] = 0.0

        self.mocap[ids, 0, 0] = e1 + BOX_HALF_X
        self.mocap[ids, 0, 1] = 0.0
        self.mocap[ids, 0, 2] = h1 - BOX_HALF_Z
        self.mocap[ids, 1, 0] = torch.where(is_dbl, e2 + BOX_HALF_X, 20.0)
        self.mocap[ids, 1, 1] = 0.0
        self.mocap[ids, 1, 2] = torch.where(is_dbl, z2 - BOX_HALF_Z, -4.0)

        spd = torch.where(fast_cohort, 1.95 + 1.05 * self.rand(n), 0.55 + 1.40 * self.rand(n))
        self.speed_goal[ids] = spd
        u_dk = self.rand(n)
        self.deck_stop_mode[ids] = u_dk < 0.50
        self.deck_slow_mode[ids] = (u_dk >= 0.50) & (u_dk < 0.75)
        self.deck_slow_vx[ids] = 0.30 + 0.55 * self.rand(n)
        self.early_release[ids] = (u_dk < 0.50) & (self.rand(n) < 0.45)
        self.deck_turn_wz[ids] = (self.rand(n) * 2.0 - 1.0) * 1.4 * (self.rand(n) < 0.30).float()
        self.raw_step_cmd[ids] = self.rand(n) < 0.40
        self.cmd_vx[ids] = 0.0
        self.cmd_wz[ids] = 0.0

        # Full SCUT DR!
        self.dr[ids] = self.rand(n) < self.dr_probability
        self.dr_helper.sample_reset(ids, self.dr[ids], self.dr_scale, self.rand, self.p, self.qadr, self.goal)

        self.previous[ids, :4] = self.dr_helper.exec_act[ids, :4]
        self.previous[ids, 4:] = 0.0
        self.fifo_t[ids, :, :4] = self.dr_helper.exec_act[ids, :4][:, None, :]
        self.fifo_t[ids, :, 4:] = 0.0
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
        self.ep_gim_hit[ids] = False
        self.stair_hold_ticks[ids] = 0
        self.stair_active_mask[ids] = False
        self.g_pending[ids] = True
        self.stats[ids] = 0.0
        self.contacts[ids] = 0.0

    def observe(self):
        out = self.obs
        out.zero_()
        qw, qx, qy, qz = self.p[:, 3:7].unbind(1)
        out[:, 0] = self.cmd_vx
        out[:, 2] = self.cmd_wz
        out[:, 3] = self.height * 5.0
        out[:, 4:7] = self.v[:, 3:6] * 0.5
        out[:, 7] = 2.0 * (qw * qy - qx * qz)
        out[:, 8] = -2.0 * (qw * qx + qy * qz)
        out[:, 9] = -1.0 + 2.0 * (qx.square() + qy.square())
        out[:, 10:14] = self.p[:, self.qadr[:4]] - self.goal[:4]
        out[:, 16:22] = self.v[:, self.vadr] * 0.1
        out[:, 22:28] = self.previous
        out[:, 28] = 1.0
        self.dr_helper.corrupt_obs(out, self.dr, self.dr_scale, self.rand)
        return out

    def actor_input(self) -> torch.Tensor:
        return torch.cat((self.obs, self.hist.flatten(1), self.g_step), dim=1)

    def active_mask(self) -> torch.Tensor:
        return self.stair_active_mask

    def anchor_mask(self) -> torch.Tensor:
        return torch.zeros(self.n, device=self.device, dtype=torch.bool)

    def extra(self) -> torch.Tensor:
        return torch.stack(
            (
                self.p[:, 0].clamp(-5.5, 5.0), self.p[:, 2].clamp(0.0, 1.0),
                self.v[:, 0].clamp(-4.0, 4.0), self.v[:, 2].clamp(-4.0, 4.0),
                self.stats[:, 0].clamp(0.0, 250.0) * 0.01, self.stats[:, 1].clamp(0.0, 250.0) * 0.01,
                self.stats[:, 5].clamp(-0.1, 0.6), self.stats[:, 6].clamp(-0.1, 0.6),
                self.stats[:, 9].clamp(-0.1, 0.8), self.h1_step, self.z_top2, self.is_double.float(),
                (self.edge1_x - self.p[:, 0]).clamp(-2.0, 5.5), (self.edge2_x - self.p[:, 0]).clamp(-2.0, 6.5),
                self.g_step_true[:, 0], self.g_step_true[:, 1], self.g_step_true[:, 2], self.g_step_true[:, 3],
                self.p[:, self.gim_qadr[0]], self.p[:, self.gim_qadr[2]],
            ),
            dim=1,
        )

    def statistics(self) -> dict:
        c = self.nav_stats.tolist()
        w = [c[i] - self._last_nav_stats[i] for i in range(len(c))]
        self._last_nav_stats = list(c)
        return dict(
            columns=["episodes", "falls", "final_deck_success", "stage1_crossed", "step20_eps", "step20_succ", "oblique_eps", "oblique_succ", "double_eps", "double_succ", "fast_eps", "fast_succ", "gimbal_hit_eps"],
            counts=c,
            win_succ_pct=round(100.0 * w[2] / max(w[0], 1), 1),
            win_gim_hit_pct=round(100.0 * w[12] / max(w[0], 1), 1),
            dr_probability=float(self.dr_probability),
        )

    def step(self, stair_action: torch.Tensor):
        with torch.no_grad():
            e0_act = self.e0(self.obs)
        active = self.stair_active_mask
        applied = torch.where(active[:, None], stair_action, e0_act).clamp(-6.0, 6.0)
        action_diff = applied - self.previous
        smooth_cost = 0.008 * action_diff[:, :4].square().mean(1) + 0.0025 * action_diff[:, 4:].square().mean(1)

        self.gim_heading_w = torch.atan2(torch.sin(self.gim_heading_w + self.gim_heading_rate * 0.02), torch.cos(self.gim_heading_w + self.gim_heading_rate * 0.02))
        self.gim_cmd[:, 0] = 0.0
        self.gim_cmd[:, 1] = self.gim_heading_w
        self.gim_cmd[:, 2] = 0.0
        self.gim_cmd[:, 3] = self.gim_pitch_tgt
        self.gim_cmd[:, 4] = 0.0

        self.action.copy_(applied)
        self.stats.zero_()
        with wp.ScopedStream(self.warp_stream):
            wp.capture_launch(self.graph, self.warp_stream)
        self.slot.add_(8).remainder_(36)
        self.tick += 1

        broken = (~torch.isfinite(self.p).all(1) | ~torch.isfinite(self.v).all(1) | ~torch.isfinite(self.rot).all(dim=(1, 2)) | ~torch.isfinite(self.stats).all(1) | (self.stats[:, 15] > 0.0))
        info = torch.where(broken[:, None], 0.0, self.stats)

        fz_l, fz_r = info[:, 0], info[:, 1]
        fx_riser = info[:, 2] + info[:, 3]
        f_belly = info[:, 4]
        foot_l, foot_r = info[:, 5], info[:, 6]
        wx_l, wx_r = info[:, 7], info[:, 8]
        guide_low = info[:, 9]
        pitch, roll, closure = info[:, 10], info[:, 11], info[:, 12]
        vx_b, vx_w, f_gimbal, f_guide = info[:, 13], info[:, 14], info[:, 16], info[:, 17]

        d1, h1 = self.g_step_true[:, 0], self.g_step_true[:, 1]
        has_step = h1 > 0.06
        fwd_on = self.cmd_vx > 0.12

        qw, qx, qy, qz = self.p[:, 3:7].unbind(1)
        yaw = torch.atan2(2.0 * (qw * qz + qx * qy), 1.0 - 2.0 * (qy * qy + qz * qz))
        probe_x = self.p[:, 0] + (d1 - 0.18).clamp(-0.30, 1.85) * torch.cos(yaw)
        z_step_base = self.terrain_z(probe_x[:, None])[:, 0]
        z_step_top = z_step_base + h1
        z_under = self.terrain_z(self.p[:, 0:1])[:, 0]
        rel_base_z = self.p[:, 2] - z_under

        approach = has_step & (d1 > 0.14) & (d1 <= 1.98) & fwd_on
        guide_valid = guide_low < 9.0
        z_guide_des = z_step_top + 0.036
        fwd_motion_scale = (vx_w / 0.70).clamp(0.0, 1.35)
        r_guide = (2.8 * torch.exp(-((guide_low - z_guide_des) / 0.045).square()) + 1.6 * ((guide_low - z_step_top).clamp(-0.12, 0.035) / 0.035)) * fwd_motion_scale * (approach & guide_valid)

        v_funnel = 1.50 + 1.55 * ((d1 - 0.35) / 1.60).clamp(0.0, 1.0)
        overspeed_funnel = 7.5 * (vx_w - v_funnel).clamp_min(0.0).square() * approach
        riser_zone = has_step & (d1 >= -0.08) & (d1 <= 0.35) & fwd_on
        riser_overspeed = 14.0 * (vx_w - 1.65).clamp_min(0.0).square() * riser_zone
        crouch_pen = 18.0 * (0.34 - rel_base_z).clamp_min(0.0).square() * (has_step & (d1 > 0.15) & (d1 <= 1.98) & fwd_on)
        on_tread1_dbl = self.crossed1 & self.is_double & ~self.crossed2
        tread1_squat_pen = 40.0 * (0.255 - rel_base_z).clamp_min(0.0).square() * on_tread1_dbl
        tread1_ext_rew = 3.0 * torch.exp(-((rel_base_z - 0.305) / 0.055).square()) * on_tread1_dbl * (vx_w > 0.35).float()
        stall_mult = torch.where(on_tread1_dbl, 2.8, 1.0)
        v_stall_floor = torch.minimum(self.cmd_vx * 0.72, torch.full_like(self.cmd_vx, 0.80)).clamp_min(0.0)
        stall_pen = stall_mult * (16.0 * (v_stall_floor - vx_w).clamp_min(0.0).square() + 4.5 * (v_stall_floor - 0.15 - vx_w).clamp_min(0.0)) * (active & has_step & fwd_on & (self.tick >= 26))
        r_speed_prep = tread1_ext_rew - stall_pen - crouch_pen - tread1_squat_pen - overspeed_funnel - riser_overspeed

        enter_brake = active & has_step & (~self.brake_armed) & (vx_w > 1.50) & ~on_tread1_dbl
        self.min_brake_vx = torch.where(enter_brake, vx_w.clamp(1.50, 3.20), self.min_brake_vx)
        self.brake_armed |= enter_brake
        can_credit_brake = active & has_step & (d1 > 0.18) & self.brake_armed & ~on_tread1_dbl & (rel_base_z >= 0.33) & (vx_w >= 0.75) & (pitch < math.radians(18.0)) & (roll < math.radians(12.0))
        new_min_vx = torch.where(can_credit_brake, torch.minimum(self.min_brake_vx, vx_w.clamp(1.45, 3.20)), self.min_brake_vx)
        r_brake_pot = 3.5 * (self.min_brake_vx - new_min_vx)
        self.min_brake_vx.copy_(new_min_vx)

        at_riser = has_step & (d1 >= -0.24) & (d1 <= 0.22) & fwd_on
        feet_mean = 0.5 * (foot_l + foot_r)
        wheel_lift_rel = ((feet_mean - z_step_base) / h1.clamp_min(0.10)).clamp(0.0, 1.10)
        climb_active_scale = ((vx_w + 0.5 * self.v[:, 2].clamp_min(0.0)) / 0.45).clamp(0.0, 1.40)
        r_lift_dense = (3.8 * wheel_lift_rel * climb_active_scale + 1.8 * vx_w.clamp(-0.20, 1.00)) * at_riser

        cur_top = torch.where(self.crossed1 & self.is_double, self.z_top2, self.h1_step)
        cur_floor = torch.where(self.crossed1 & self.is_double, self.h1_step, torch.zeros_like(self.h1_step))
        norm_lift = ((feet_mean - cur_floor) / (cur_top - cur_floor).clamp_min(0.10)).clamp(0.0, 1.05)
        new_lift = torch.where(at_riser | (has_step & (d1 <= 0.30)), torch.maximum(self.max_lift_stage, norm_lift), self.max_lift_stage)
        r_lift_pot = torch.where(on_tread1_dbl, 16.0, 8.5) * (new_lift - self.max_lift_stage)
        self.max_lift_stage.copy_(new_lift)
        unload_pen = 0.0020 * (fx_riser - 22.0).clamp_min(0.0) * at_riser

        final_edge = torch.where(self.is_double, self.edge2_x, self.edge1_x)
        goal_x = final_edge + 0.65
        next_max_x = torch.maximum(self.max_x, self.p[:, 0].minimum(goal_x))
        dx_prog = (next_max_x - self.max_x).clamp(0.0, 0.028)
        self.max_x.copy_(next_max_x)
        r_prog = torch.where(on_tread1_dbl, 15.0, 7.5) * dx_prog * fwd_on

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
        bad_pose = broken | (pitch > math.radians(46.0)) | (roll > math.radians(36.0)) | (self.rot[:, 2, 2] < 0.50) | (rel_base_z < 0.085) | (closure >= CLOSURE_LIMIT) | (self.p[:, 1].abs() > 3.60)
        failed = bad_pose | reg1 | reg2

        gim_hit_now = f_gimbal > 0.5
        self.ep_gim_hit |= gim_hit_now
        # Wave C1 anti-cheat penalties: crush Mid-360 self-hits, 16.7 kN guard-ramming, and 2-6 kN 7g roller bashing!
        r_gim_direct = (
            3.50 * gim_hit_now.float()
            + 0.08 * (f_gimbal - 0.5).clamp_min(0.0).clamp_max(100.0)
            + 0.65 * (f_belly > 60.0).float()
            + 0.015 * (f_belly - 40.0).clamp_min(0.0).clamp_max(250.0)
            + 0.35 * (f_guide > 80.0).float()
            + 0.008 * (f_guide - 60.0).clamp_min(0.0).clamp_max(250.0)
        )

        deck_v_err = (vx_b - self.cmd_vx).abs()
        deck_overspeed = (vx_b - self.cmd_vx).clamp_min(0.0) * on_final_deck.float()
        stop_coast = (self.p[:, 0] - (final_edge + 0.45)).clamp_min(0.0) * (self.deck_stop_mode & self.crossed2).float()
        r_deck = 4.5 * on_final_deck.float() * torch.exp(-((rel_base_z - self.height) / 0.048).square()) + 4.0 * on_final_deck.float() * torch.exp(-deck_v_err.square() / 0.09) - 4.5 * deck_v_err.clamp_max(2.5) * on_final_deck.float()
        r_deck_overshoot_direct = 0.35 * deck_overspeed + 0.50 * deck_overspeed.square().clamp_max(4.0) + 0.45 * stop_coast.clamp_max(2.0)
        r_yaw = -0.35 * yaw_err.square() * (~self.crossed2 | (self.deck_turn_wz.abs() < 0.05)).float()
        r_att_pen = 5.5 * ((pitch - math.radians(20.0)).clamp_min(0.0) / 0.12).square() + 4.0 * (roll / 0.15).square() + 0.04 * (self.v[:, 3].square() + self.v[:, 4].square() + 0.4 * self.v[:, 5].square()) + 1.0 * (-vx_b).clamp_min(0.0) + 0.012 * (f_belly - 5.0).clamp_min(0.0).clamp_max(40.0)

        stage1_bonus = torch.where(self.is_double, 13.0, 7.0) * (self.crossed1 & ~self.stage1_paid).float()
        self.stage1_paid |= self.crossed1
        deck_done = (self.deck_ticks >= 36) & (deck_v_err <= 0.35) & ~failed
        clean_mult = torch.where(self.ep_gim_hit, torch.full_like(vx_b, 0.30), torch.ones_like(vx_b))
        final_bonus = clean_mult * torch.where(self.is_double, 42.0, torch.where(self.course == 5, 24.0, 18.0)) * (deck_done & ~self.final_paid).float()
        self.final_paid |= deck_done

        reward = r_prog + r_lift_pot + r_brake_pot + stage1_bonus + final_bonus + 0.02 * (r_guide + r_speed_prep + r_lift_dense + r_deck + r_yaw - unload_pen - r_att_pen - 0.25 * (~on_final_deck).float()) - r_deck_overshoot_direct - r_gim_direct - smooth_cost - 9.0 * failed.float()
        reward = torch.nan_to_num(reward, nan=-9.0, posinf=25.0, neginf=-9.0)

        done = failed | (self.tick >= 480) | (self.deck_ticks >= 56)
        if bool(done.any()):
            succ = done & ~failed & (self.deck_ticks >= 32)
            c0, c1, cd, cfast = self.course == 0, self.course == 1, self.is_double, self.speed_goal >= 2.20
            self.nav_stats += torch.stack((
                done.sum(), (done & failed).sum(), succ.sum(), (done & self.crossed1).sum(),
                (done & c0).sum(), (succ & c0).sum(), (done & c1).sum(), (succ & c1).sum(),
                (done & cd).sum(), (succ & cd).sum(), (done & cfast).sum(), (succ & cfast).sum(),
                (done & self.ep_gim_hit).sum(),
            )).long()

        self.previous.copy_(applied)
        self.reset(done)

        settled = self.tick >= 20
        final_edge_n = torch.where(self.is_double, self.edge2_x, self.edge1_x)
        trig_x = torch.where(self.early_release, final_edge_n - 0.10, final_edge_n + 0.06)
        past_trig = (self.p[:, 0] > trig_x) & (~self.is_double | self.crossed1)
        deck_brake_now = self.deck_stop_mode & (self.crossed2 | (self.early_release & past_trig))
        deck_slow_now = self.deck_slow_mode & (self.crossed2 | past_trig)
        target_v = torch.where(settled & ~deck_brake_now, torch.where(deck_slow_now, self.deck_slow_vx, self.speed_goal), torch.zeros_like(self.speed_goal))
        ramped_v = self.cmd_vx + (target_v - self.cmd_vx) / 7.0
        self.cmd_vx = torch.where(self.raw_step_cmd | deck_brake_now, target_v, ramped_v)

        qw2, qx2, qy2, qz2 = self.p[:, 3:7].unbind(1)
        yaw_now = torch.atan2(2.0 * (qw2 * qz2 + qx2 * qy2), 1.0 - 2.0 * (qy2 * qy2 + qz2 * qz2))
        dyaw = (self.yaw0 - yaw_now + math.pi).remainder(2.0 * math.pi) - math.pi
        self.cmd_wz = torch.where(settled, torch.where(self.crossed2 & (self.deck_turn_wz.abs() > 0.05), self.deck_turn_wz, (1.8 * dyaw).clamp(-1.0, 1.0)), torch.zeros_like(dyaw))

        self.observe()
        self.update_nav_features()
        self.hist = torch.cat((self.hist[:, 1:], self.obs[:, None, :]), dim=1)
        self.hist[done] = self.obs[done, None, :]
        return self.obs, self.hist.flatten(1), reward, done
