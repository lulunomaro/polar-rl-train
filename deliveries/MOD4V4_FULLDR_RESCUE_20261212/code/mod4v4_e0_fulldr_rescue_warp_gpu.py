"""Stage 1: 2,048-World `mujoco_warp` CUDA Graph 400 Hz GPU Environment for `E0_v4_r2s` (`SymmetricE0V4R2S`).

Combines ALL THREE pillars on `MOD4v4_20261204` (22.59 kg, 3-DOF folding DM-J4310 gimbal + Mid-360, 230/80/155 gas spring,
限位块_MOD2, 8 lifted guide rollers):
1. COMPLETE 华南虎 (SCUTRobotLab wheeled-legged_RL V14 / V14_2) Domain Randomization + Real Orin NX `controller.py` Pipeline:
   - Per-world `body_mass` (base 0.80..1.30x, legs/gimbal 0.88..1.12x, wheels 0.90..1.10x)
   - Per-world `body_inertia` (0.80..1.20x)
   - Per-world `body_ipos` (base CoM +-55/25/25 mm, gimbal CoM +-15 mm)
   - Per-world `geom_friction` (tires/ground/ramp/bump 0.45..1.25, base 0.01..0.12, rollers 0.05..0.65)
   - Per-world `geom_solref` (restitution/damping ratio 0.35..1.00, timeconst 0.002..0.012)
   - Per-world `dof_frictionloss`, `dof_damping`, `dof_armature` (active hips, wheels, passive legs, gas springs, gimbal)
   - Per-world `jnt_stiffness` (gas spring force +-18%) & spring damping (1.5..14.0 N*s/m)
   - Per-world actuator Kp (0.72..1.25), Kd (0.55..1.45 -> covers Kd=1.1..2.9!), effort (0.80..1.12), bias (+-0.45 Nm),
     wheel stall (13.5..28.2 Nm), act_delay (0..3 slots), obs_delay (0..4 slots), 55% 100Hz staggered single-leg CAN,
     400Hz exec_action LPF alpha in [0.25..0.45] or 1.0, gimbal heading PD DR (kp 18..40, kd 0.6..2.0)
   - Per-episode constant IMU pitch bias (+-3.5 deg), roll bias (+-2.5 deg), hip zero-offset (+-0.04 rad) + full SCUT obs noise!
   - Continuous 6-DOF external wrenches (+-10 N, +-1.0 Nm) + periodic SCUT velocity pushes (+-0.45 m/s) + heavy kicks (+-1.0 m/s)!
2. ZERO-DRIFT STANDING FIX (eliminates "实车启动后一直往后飘"):
   - Dedicated pure `cmd_vx = 0, cmd_wz = 0` standing sub-cohort (40% of Cohort 0) under full CoM +-55 mm & IMU +-3.5 deg DR,
     with SCUT `stand_still_lin_vel`, horizontal drift penalty `|x_disp|`, wheel speed zeroing, AND relaxed static pitch
     (|pitch| <= 8.5 deg unpenalized when cmd_vx == 0) so the policy balances true physical CoM directly above wheels!
3. FULL-POSTURE RANDOM FALLEN SELF-RESCUE (Cohort 4 = 30%):
   - EVERY reset draws a brand-new continuous random 3D fallen orientation (nose-down, tail-down, left/right side-lying,
     upside-down/turtle, diagonal) + random asymmetric legs + random gimbal pose + random tumble velocity + 0.16 s passive drop!
   - Paired with Automatic Fallen Gimbal Protection Mode (compliant safe-tuck +-3.0 Nm while upright < 0.72, smoothly
     restoring world-heading lock once upright > 0.86)!
   - Dense 4-stage anti-thrash standup reward (`r_unflip` -> `r_plant_lift` -> `r_settle_zero` + `standup_success_bonus`)!
"""
from __future__ import annotations

import math
from pathlib import Path

import mujoco
import mujoco_warp as mjw
import numpy as np
import torch
import warp as wp

from mod4v4_r2s_plant import (
    CLOSURE_LIMIT,
    DEFAULT_ACTIVE_PPO,
    FALLEN_ENTER_UPRIGHT,
    FALLEN_EXIT_UPRIGHT,
    STOW_FOLD_RAD,
    STOW_PITCH_RAD,
    STOW_YAW_HALF_WIN,
    STOW_YAW_RAD,
    build_ik_bank_v4,
    make_r2s_warp_kernels,
    prepare_mod4v4_r2s_gpu_xml,
    resolve_scut_dr_indices,
)

E0_MOCAP_BOXES = [
    dict(body_name="e0_tunnel_roof", geom_name="e0_tunnel_roof_geom", half_size=(1.60, 2.50, 0.050), init_pos=(20.0, 0.0, -4.0), friction="0.4 0.005 0.0001"),
    dict(body_name="e0_ramp_slab", geom_name="e0_ramp_slab_geom", half_size=(2.20, 2.50, 0.100), init_pos=(20.0, 0.0, -5.0), friction="0.9 0.005 0.0001"),
    dict(body_name="e0_bump_bar", geom_name="e0_bump_bar_geom", half_size=(0.18, 2.50, 0.028), init_pos=(20.0, 0.0, -6.0), friction="0.9 0.005 0.0001"),
]


def _build_e0_r2s_kernels():
    base_k = make_r2s_warp_kernels()

    @wp.kernel
    def e0_r2s_contacts(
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
                wp.atomic_add(out, w, 6, f)
            return
        if a < 0 and b < 0:
            return

        fixed = a
        robot = b
        if b < 0:
            fixed = b
            robot = a

        if fixed == -2:
            wp.atomic_add(out, w, 5, f)
            return

        if robot == 1 or robot == 2:
            support = wp.abs(local_force[0] * normal[2])
            wp.atomic_add(out, w, robot - 1, support)
        elif robot == 3:
            wp.atomic_add(out, w, 2, f)
        elif robot == 4:
            wp.atomic_add(out, w, 3, f)
        elif robot == 5:
            wp.atomic_add(out, w, 4, f)

    @wp.kernel
    def e0_r2s_frame(
        qpos: wp.array2d(dtype=float),
        qvel: wp.array2d(dtype=float),
        xmat: wp.array2d(dtype=wp.mat33),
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
        vx_b = (qvel[w, 0] * fx + qvel[w, 1] * fy) / horiz
        vy_b = (-qvel[w, 0] * fy + qvel[w, 1] * fx) / horiz
        pitch = wp.abs(wp.asin(wp.clamp(-r[2, 0], -1.0, 1.0)))
        roll = wp.abs(wp.atan2(r[2, 1], r[2, 2]))

        close = float(0.0)
        for j in range(pair_count):
            close = wp.max(close, wp.length(sites[w, left_site[j]] - sites[w, right_site[j]]))

        tick_stats[w, 0] = tick_stats[w, 0] + 0.125 * contact[w, 0]  # mean fz_L
        tick_stats[w, 1] = tick_stats[w, 1] + 0.125 * contact[w, 1]  # mean fz_R
        tick_stats[w, 2] = wp.max(tick_stats[w, 2], contact[w, 2])   # peak guide roller force
        tick_stats[w, 3] = wp.max(tick_stats[w, 3], contact[w, 3])   # peak chassis/belly force
        tick_stats[w, 4] = wp.max(tick_stats[w, 4], contact[w, 4])   # peak gimbal ground force
        tick_stats[w, 5] = wp.max(tick_stats[w, 5], contact[w, 5])   # peak tunnel roof hit
        tick_stats[w, 6] = wp.max(tick_stats[w, 6], contact[w, 6])   # peak gimbal<->leg self hit
        tick_stats[w, 7] = wp.max(tick_stats[w, 7], pitch)
        tick_stats[w, 8] = wp.max(tick_stats[w, 8], roll)
        tick_stats[w, 9] = wp.max(tick_stats[w, 9], close)
        tick_stats[w, 10] = vx_b
        tick_stats[w, 11] = vy_b
        tick_stats[w, 12] = wp.max(tick_stats[w, 12], contact[w, 7])  # nonfinite contact

    base_k["e0_r2s_contacts"] = e0_r2s_contacts
    base_k["e0_r2s_frame"] = e0_r2s_frame
    return base_k


def _euler_zyx_to_quat_torch(roll: torch.Tensor, pitch: torch.Tensor, yaw: torch.Tensor) -> torch.Tensor:
    cr, sr = torch.cos(0.5 * roll), torch.sin(0.5 * roll)
    cp, sp = torch.cos(0.5 * pitch), torch.sin(0.5 * pitch)
    cy, sy = torch.cos(0.5 * yaw), torch.sin(0.5 * yaw)
    return torch.stack((
        cr * cp * cy + sr * sp * sy,
        sr * cp * cy - cr * sp * sy,
        cr * sp * cy + sr * cp * sy,
        cr * cp * sy - sr * sp * cy,
    ), dim=-1)


class E0V4FullDRRescueWarpGpu:
    """2,048-world Full SCUT DR + Real-Car 100Hz/400Hz + Zero-Drift + Full-Posture Random Fallen Self-Rescue GPU Env."""

    def __init__(self, count: int, seed: int, plant_dir: Path, cache_dir: Path, mode: str = "upright"):
        assert mode in ("upright", "rescue", "mixed")
        self.mode = mode
        self.device = "cuda:0"
        self.e0 = None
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
            cache_dir / "mod4v4_e0_r2s_gpu.xml",
            ground_size=(30.0, 30.0),
            mocap_boxes=E0_MOCAP_BOXES,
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
        self.roof_gid = int(m_cpu.geom("e0_tunnel_roof_geom").id)
        self.ramp_gid = int(m_cpu.geom("e0_ramp_slab_geom").id)
        self.bump_gid = int(m_cpu.geom("e0_bump_bar_geom").id)

        self.n = count
        self.stage = 0
        self.m = mjw.put_model(m_cpu)
        self.m.opt.graph_conditional = False
        if hasattr(self.m.opt, "warn_overflow"):
            self.m.opt.warn_overflow = 0
        self.d = mjw.put_data(m_cpu, d_cpu, nworld=count, nconmax=64, njmax=256)
        d, m = self.d, self.m

        tf = lambda val, dtype=torch.float32: torch.as_tensor(val, device=self.device, dtype=dtype)
        arr_i = lambda x: wp.array(x, dtype=wp.int32, device=self.device)
        self.tf = tf
        self.index = torch.arange(count, device=self.device)
        self.rng = torch.Generator(device=self.device).manual_seed(seed)

        self.ik_bank_h = tf(bank["heights"])
        self.ik_bank_q = tf(bank["qpos"])
        self.q_stow = tf(bank["q_stow"])

        self.p = wp.to_torch(d.qpos)
        self.v = wp.to_torch(d.qvel)
        self.rot = wp.to_torch(d.xmat)[:, self.base_id]
        self.mocap_pos = wp.to_torch(d.mocap_pos)
        self.mocap_quat = wp.to_torch(d.mocap_quat)
        self.xfrc = wp.to_torch(d.xfrc_applied)
        self.goal = tf(DEFAULT_ACTIVE_PPO)
        self.qadr = tf(idx["ppo_qadr"], torch.long)
        self.vadr = tf(idx["ppo_dadr"], torch.long)
        self.gim_qadr = tf(idx["gim_qadr"], torch.long)
        self.gim_dadr = tf(idx["gim_dadr"], torch.long)

        # Warp actuator/control buffers
        self.action_rom = wp.zeros((count, 6), device=self.device, dtype=float)
        self.action = wp.to_torch(self.action_rom)
        self.exec_act_wp = wp.zeros((count, 6), device=self.device, dtype=float)
        self.exec_act = wp.to_torch(self.exec_act_wp)
        self.pd_goal_wp = wp.zeros((count, 4), device=self.device, dtype=float)
        self.pd_goal = wp.to_torch(self.pd_goal_wp)
        self.gim_cmd_wp = wp.zeros((count, 5), device=self.device, dtype=float)
        self.gim_cmd = wp.to_torch(self.gim_cmd_wp)
        self.gim_gains_wp = wp.zeros((count, 2), device=self.device, dtype=float)
        self.gim_gains = wp.to_torch(self.gim_gains_wp)
        self.gim_gains[:, 0] = 28.0
        self.gim_gains[:, 1] = 1.4
        self.fifo = wp.zeros((count, 9, 6), device=self.device, dtype=float)
        self.fifo_t = wp.to_torch(self.fifo)
        self.stats_w = wp.zeros((count, 13), device=self.device, dtype=float)
        self.aux_w = wp.zeros((count, 8), device=self.device, dtype=float)
        self.stats = wp.to_torch(self.stats_w)
        self.contacts = wp.to_torch(self.aux_w)
        self.slot_wp = wp.zeros(1, dtype=wp.int32, device=self.device)
        self.slot = wp.to_torch(self.slot_wp)
        self.delay_wp = wp.zeros(count, dtype=wp.int32, device=self.device)
        self.delay = wp.to_torch(self.delay_wp)
        self.stagger_wp = wp.zeros(count, dtype=wp.int32, device=self.device)
        self.stagger = wp.to_torch(self.stagger_wp)
        self.lpf_alpha_wp = wp.ones(count, dtype=float, device=self.device)
        self.lpf_alpha = wp.to_torch(self.lpf_alpha_wp)
        self.zero_torque_wp = wp.zeros(count, dtype=float, device=self.device)
        self.zero_torque = wp.to_torch(self.zero_torque_wp)

        self.action_gain = tf(np.ones((count, 6), dtype=np.float32))
        self.derivative_gain = self.action_gain.clone()
        self.effort_scale = self.action_gain.clone()
        self.effort_bias = torch.zeros((count, 6), device=self.device)
        self.wheel_stall = torch.full((count,), 28.185253756, device=self.device)

        # Full SCUT per-world physical DR tensors on mujoco_warp Model
        self.nom_mass = tf(m_cpu.body_mass.copy())
        self.nom_inertia = tf(m_cpu.body_inertia.copy())
        self.nom_ipos = tf(m_cpu.body_ipos.copy())
        self.nom_friction = tf(m_cpu.geom_friction.copy())
        self.nom_solref = tf(m_cpu.geom_solref.copy())
        self.nom_fricloss = tf(m_cpu.dof_frictionloss.copy())
        self.nom_damping = tf(m_cpu.dof_damping.copy())
        self.nom_armature = tf(m_cpu.dof_armature.copy())
        self.nom_stiffness = tf(m_cpu.jnt_stiffness.copy())

        m.body_mass = wp.array(np.tile(m_cpu.body_mass, (count, 1)), dtype=wp.float32)
        m.body_inertia = wp.array(np.tile(m_cpu.body_inertia, (count, 1, 1)), dtype=wp.vec3)
        m.body_ipos = wp.array(np.tile(m_cpu.body_ipos, (count, 1, 1)), dtype=wp.vec3)
        m.geom_friction = wp.array(np.tile(m_cpu.geom_friction, (count, 1, 1)), dtype=wp.vec3)
        m.geom_solref = wp.array(np.tile(m_cpu.geom_solref, (count, 1, 1)), dtype=wp.vec2)
        m.dof_frictionloss = wp.array(np.tile(m_cpu.dof_frictionloss, (count, 1)), dtype=wp.float32)
        m.dof_damping = wp.array(np.tile(m_cpu.dof_damping, (count, 1)), dtype=wp.float32)
        m.dof_armature = wp.array(np.tile(m_cpu.dof_armature, (count, 1)), dtype=wp.float32)
        m.jnt_stiffness = wp.array(np.tile(m_cpu.jnt_stiffness, (count, 1)), dtype=wp.float32)

        self.mass = wp.to_torch(m.body_mass)
        self.inertia = wp.to_torch(m.body_inertia)
        self.ipos = wp.to_torch(m.body_ipos)
        self.friction = wp.to_torch(m.geom_friction)
        self.solref = wp.to_torch(m.geom_solref)
        self.fricloss = wp.to_torch(m.dof_frictionloss)
        self.damping = wp.to_torch(m.dof_damping)
        self.armature = wp.to_torch(m.dof_armature)
        self.stiffness = wp.to_torch(m.jnt_stiffness)

        # Index masks for vectorized SCUT DR
        self.leg_bids = tf(idx["leg_bids"], torch.long)
        self.wheel_bids = tf(idx["wheel_bids"], torch.long)
        self.gimbal_bids = tf(idx["gimbal_bids"], torch.long)
        self.hip_dofs = tf(idx["hip_dofs"], torch.long)
        self.wheel_dofs = tf(idx["wheel_dofs"], torch.long)
        self.spring_jnts = tf(idx["spring_jnts"], torch.long)
        self.spring_dofs = tf(idx["spring_dofs"], torch.long)
        self.passive_leg_dofs = tf(idx["passive_leg_dofs"], torch.long)
        self.gim_dofs = tf(idx["gim_dofs"], torch.long)
        self.base_coll_gids = tf(idx["base_coll_gids"], torch.long)
        self.guide_gids = tf(idx["guide_gids"], torch.long)
        self.tire_gids = tf(idx["tire_gids"], torch.long)

        # Sensor bias & obs-delay ring buffer (SCUT + real IMU pitch/roll bias + hip zero offset!)
        self.imu_pitch_bias = torch.zeros(count, device=self.device)
        self.imu_roll_bias = torch.zeros(count, device=self.device)
        self.hip_q_bias = torch.zeros((count, 4), device=self.device)
        self.obs_delay_ticks = torch.zeros(count, device=self.device, dtype=torch.long)  # 0..1 control tick delay (plus fractional noise)
        self.obs_ring = torch.zeros((count, 3, 18), device=self.device)  # delayed proprioceptive channels [4:22]
        self.obs_ptr = 0

        # External continuous wrench & push timer
        self.ext_wrench = torch.zeros((count, 6), device=self.device)
        self.next_push_tick = torch.full((count,), 120, device=self.device, dtype=torch.long)

        # Policy observation / state
        self.previous = torch.zeros((count, 6), device=self.device)
        self.obs = torch.zeros((count, 35), device=self.device)
        self.hist = torch.zeros((count, 12, 35), device=self.device)
        self.dr_probability = 0.0
        self.dr_scale = 0.0
        self.dr = torch.zeros(count, device=self.device, dtype=torch.bool)
        self.tick = torch.zeros(count, device=self.device, dtype=torch.long)

        # 5 Cohorts:
        # 0 (24%): 40% pure zero-drift standing + 60% sharp start-stop / forward / reverse / tall / low cruise
        # 1 (16%): +-10 rad/s spin + world-heading lock + gimbal-frame spin-translate + spin-brake
        # 2 (12%): 17-deg ramp + bump + ledge drop-off + heavy kick recovery
        # 3 (18%): 250 mm tunnel approach-fold-crawl-exit-standup
        # 4 (30%): FULL-POSTURE RANDOM FALLEN SELF-RESCUE (every fall is fresh random 3D!)
        self.cohort = torch.zeros(count, device=self.device, dtype=torch.long)
        self.is_pure_stand = torch.zeros(count, device=self.device, dtype=torch.bool)
        self.spawn_xy = torch.zeros((count, 2), device=self.device)
        self.tunnel_sub = torch.zeros(count, device=self.device, dtype=torch.long)
        self.spin_translate = torch.zeros(count, device=self.device, dtype=torch.bool)
        self.cmd_vx = torch.zeros(count, device=self.device)
        self.cmd_wz = torch.zeros(count, device=self.device)
        self.goal_vx = torch.zeros(count, device=self.device)
        self.goal_vy_aim = torch.zeros(count, device=self.device)
        self.goal_wz = torch.zeros(count, device=self.device)
        self.height = torch.full((count,), 0.28, device=self.device)
        self.goal_height = torch.full((count,), 0.28, device=self.device)
        self.phase_switch_tick = torch.full((count,), 140, device=self.device, dtype=torch.long)
        self.stop_start_mode = torch.zeros(count, device=self.device, dtype=torch.bool)

        # Fallen self-rescue tracking
        self.fallen_cat = torch.zeros(count, device=self.device, dtype=torch.long)  # 0=nose,1=tail,2=side,3=turtle
        self.fallen_protect = torch.zeros(count, device=self.device, dtype=torch.bool)
        self.upright_hold_ticks = torch.zeros(count, device=self.device, dtype=torch.long)
        self.prev_upright = torch.ones(count, device=self.device)
        self.max_upright = torch.full((count,), -1.0, device=self.device)
        self.rescue_streak = torch.zeros(count, device=self.device, dtype=torch.long)
        self.ep_rescued = torch.zeros(count, device=self.device, dtype=torch.bool)
        self._last_ep_stats = [0] * 15

        # Gimbal & terrain states
        self.gim_heading_w = torch.zeros(count, device=self.device)
        self.gim_heading_rate = torch.zeros(count, device=self.device)
        self.gim_pitch_tgt = torch.zeros(count, device=self.device)
        self.gim_pitch_freq = torch.zeros(count, device=self.device)
        self.stow_req = torch.zeros(count, device=self.device, dtype=torch.bool)
        self.tunnel_x_start = torch.full((count,), 20.0, device=self.device)
        self.tunnel_x_end = torch.full((count,), 23.2, device=self.device)
        self.ramp_slope = torch.zeros(count, device=self.device)
        self.ramp_x_center = torch.full((count,), 20.0, device=self.device)
        self.ramp_z_center = torch.full((count,), -5.0, device=self.device)
        self.is_ledge = torch.zeros(count, device=self.device, dtype=torch.bool)
        self.ledge_top_z = torch.zeros(count, device=self.device)
        self.ledge_edge_x = torch.full((count,), 20.0, device=self.device)
        self.c3_crawl_vx = torch.full((count,), 0.70, device=self.device)
        self.c3_crawl_wz = torch.zeros(count, device=self.device)

        # Stats:
        # [0:eps, 1:falls, 2:roof_hits, 3:gim_hits, 4:c0_eps, 5:c0_surv, 6:c1_eps, 7:c1_surv,
        #  8:c2_eps, 9:c2_surv, 10:c3_eps, 11:c3_clean, 12:c3_standup, 13:c4_eps, 14:c4_rescued]
        self.ep_stats = torch.zeros(15, device=self.device, dtype=torch.long)
        self.ep_roof_hit = torch.zeros(count, device=self.device, dtype=torch.bool)
        self.ep_gim_hit = torch.zeros(count, device=self.device, dtype=torch.bool)
        self.ep_stood_up = torch.zeros(count, device=self.device, dtype=torch.bool)
        # [vx_err, wz_err, h_err, pitch_deg, stand_drift_v, samples, stand_samples]
        self.sum_metrics = torch.zeros(7, device=self.device)

        # Geom classification
        lookup = np.zeros(m_cpu.ngeom, dtype=np.int32)
        for gid in range(m_cpu.ngeom):
            if m_cpu.body_weldid[m_cpu.geom_bodyid[gid]] != 0:
                lookup[gid] = 4
        lookup[self.ground_gid] = -1
        lookup[self.ramp_gid] = -1
        lookup[self.bump_gid] = -1
        lookup[self.roof_gid] = -2
        for gid in idx["guide_gids"]:
            lookup[gid] = 3
        for gid in idx["gimbal_gids"]:
            lookup[gid] = 5
        lookup[idx["tire_gids"][0]] = 1
        lookup[idx["tire_gids"][1]] = 2

        self.kernels = _build_e0_r2s_kernels()
        self.wp_exec_act = [
            self.action_rom,
            self.fifo,
            self.exec_act_wp,
            self.delay_wp,
            self.lpf_alpha_wp,
            self.slot_wp,
        ]
        self.wp_motor = [
            self.action_rom,
            self.fifo,
            self.exec_act_wp,
            self.pd_goal_wp,
            self.delay_wp,
            self.stagger_wp,
            self.lpf_alpha_wp,
            self.zero_torque_wp,
            arr_i(idx["ppo_qadr"]),
            arr_i(idx["ppo_dadr"]),
            wp.from_torch(self.goal),
            d.qpos,
            d.qvel,
            d.ctrl,
            wp.from_torch(self.action_gain),
            wp.from_torch(self.derivative_gain),
            wp.from_torch(self.effort_scale),
            wp.from_torch(self.effort_bias),
            wp.from_torch(self.wheel_stall),
            self.slot_wp,
        ]
        self.wp_gimbal = [
            self.gim_cmd_wp,
            self.gim_gains_wp,
            self.zero_torque_wp,
            arr_i(idx["gim_qadr"]),
            arr_i(idx["gim_dadr"]),
            d.qpos,
            d.qvel,
            d.ctrl,
        ]
        self.wp_contact = [
            d.nacon,
            d.contact.geom,
            d.contact.worldid,
            d.contact.frame,
            d.contact.dim,
            d.contact.efc_address,
            d.nefc,
            d.efc.force,
            arr_i(lookup),
            self.aux_w,
        ]
        self.wp_frame = [
            d.qpos,
            d.qvel,
            d.xmat,
            self.aux_w,
            d.site_xpos,
            arr_i(idx["pairs"][:, 0]),
            arr_i(idx["pairs"][:, 1]),
            len(idx["pairs"]),
            self.base_id,
            self.stats_w,
        ]

        all_mask = torch.ones(count, device=self.device, dtype=torch.bool)
        self.reset(all_mask)
        with wp.ScopedStream(self.warp_stream):
            self.substeps()
            wp.synchronize_device(self.device)
            with wp.ScopedCapture(device=self.device, stream=self.warp_stream) as cap:
                self.substeps()
            self.graph = cap.graph
        self.reset(all_mask)
        self.update_gimbal_commands()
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
            wp.launch(k["e0_r2s_contacts"], self.d.naconmax, self.wp_contact)
            wp.launch(k["e0_r2s_frame"], self.n, self.wp_frame)

    def rand(self, *shape):
        return torch.rand(shape, generator=self.rng, device=self.device)

    def set_stage(self, stage: int):
        self.stage = int(stage)
        # Progressive SCUT Full-DR schedule
        probs = (0.45, 0.72, 0.90, 0.96)
        scales = (0.65, 0.85, 1.00, 1.00)
        idx = min(self.stage, len(probs) - 1)
        self.dr_probability = probs[idx]
        self.dr_scale = scales[idx]

    def _ground_z_approx(self) -> torch.Tensor:
        on_ramp = (self.cohort == 2) & (self.ramp_slope.abs() > 1e-3)
        dx = (self.p[:, 0] - self.ramp_x_center).clamp(-2.2, 2.2)
        cos_s = torch.cos(self.ramp_slope).clamp_min(0.85)
        z_ramp = (self.ramp_z_center + 0.10 / cos_s + dx * torch.tan(self.ramp_slope)).clamp_min(0.0)
        z_out = torch.where(on_ramp & ((self.p[:, 0] - self.ramp_x_center).abs() <= 2.25), z_ramp, torch.zeros_like(z_ramp))
        on_ledge_top = (self.cohort == 2) & self.is_ledge & (self.p[:, 0] <= self.ledge_edge_x) & (self.p[:, 0] >= self.ledge_edge_x - 4.4)
        return torch.where(on_ledge_top, self.ledge_top_z, z_out)

    def update_gimbal_commands(self):
        """50 Hz gimbal planner: Automatic Fallen Gimbal Protection + Safe-Yaw-First Tunnel Stow + World-Heading Lock."""
        qy = self.p[:, self.gim_qadr[0]]
        qf = self.p[:, self.gim_qadr[1]]
        t_sec = self.tick.float() * 0.02
        upright = self.rot[:, 2, 2]

        # Hysteresis for Automatic Fallen Gimbal Protection Mode (match runtime/audit: require upright AND untangled rear hips!)
        enter_prot = upright < FALLEN_ENTER_UPRIGHT
        dq_r_l = torch.atan2(torch.sin(self.p[:, self.qadr[1]] - self.goal[1]), torch.cos(self.p[:, self.qadr[1]] - self.goal[1])).abs()
        dq_r_r = torch.atan2(torch.sin(self.p[:, self.qadr[3]] - self.goal[3]), torch.cos(self.p[:, self.qadr[3]] - self.goal[3])).abs()
        legs_ok = torch.maximum(dq_r_l, dq_r_r) < 0.55
        self.upright_hold_ticks = torch.where((upright > FALLEN_EXIT_UPRIGHT) & legs_ok, self.upright_hold_ticks + 1, torch.zeros_like(self.upright_hold_ticks))
        exit_prot = self.upright_hold_ticks >= 10
        self.fallen_protect = (self.fallen_protect & ~exit_prot) | enter_prot

        self.gim_heading_w = torch.atan2(
            torch.sin(self.gim_heading_w + self.gim_heading_rate * 0.02),
            torch.cos(self.gim_heading_w + self.gim_heading_rate * 0.02),
        )
        pitch_deploy = (self.gim_pitch_tgt * torch.cos(self.gim_pitch_freq * t_sec)).clamp(-0.34, 0.58)

        yaw_err_stow = torch.atan2(torch.sin(qy - STOW_YAW_RAD), torch.cos(qy - STOW_YAW_RAD)).abs()
        yaw_safe = yaw_err_stow <= STOW_YAW_HALF_WIN
        still_folded = qf > math.radians(15.0)

        rel_mode = self.stow_req | still_folded
        tgt_yaw = torch.where(rel_mode, torch.full_like(qy, STOW_YAW_RAD), self.gim_heading_w)
        tgt_fold = torch.where(self.stow_req & yaw_safe, torch.full_like(qf, STOW_FOLD_RAD), torch.zeros_like(qf))
        tgt_pitch = torch.where(
            self.stow_req & yaw_safe,
            torch.full_like(qf, STOW_PITCH_RAD),
            torch.where(rel_mode, torch.zeros_like(qf), pitch_deploy),
        )

        self.gim_cmd[:, 0] = rel_mode.float()
        self.gim_cmd[:, 1] = tgt_yaw
        self.gim_cmd[:, 2] = tgt_fold
        self.gim_cmd[:, 3] = tgt_pitch
        self.gim_cmd[:, 4] = self.fallen_protect.float()

    def reset(self, done: torch.Tensor):
        ids = self.index[done]
        n = int(ids.numel())
        if not n:
            return
        with wp.ScopedStream(self.warp_stream):
            mjw.reset_data(self.m, self.d, wp.from_torch(done.contiguous(), dtype=wp.bool))

        # Cohort draw controlled by mode:
        # - "upright": Stage 1A (38% C0 [50% zero-drift stand + 50% sharp start-stop/cruise], 20% C1 spin, 16% C2 ramp/kick, 26% C3 tunnel)
        # - "rescue" : Stage 1B (100% Cohort 4 TRULY RANDOM FULL-POSTURE FALLEN SELF-RESCUE!)
        # - "mixed"  : All 5 cohorts together
        u = self.rand(n)
        if self.mode == "upright":
            c = torch.where(u < 0.42, 0, torch.where(u < 0.62, 1, torch.where(u < 0.76, 2, 3)))
        elif self.mode == "rescue":
            c = torch.full((n,), 4, device=self.device, dtype=torch.long)
        else:
            c = torch.where(u < 0.24, 0, torch.where(u < 0.40, 1, torch.where(u < 0.52, 2, torch.where(u < 0.70, 3, 4))))
        self.cohort[ids] = c
        is_c4 = (c == 4)

        ut = self.rand(n)
        tsub = torch.where(ut < 0.42, 0, torch.where(ut < 0.74, 1, 2))
        self.tunnel_sub[ids] = tsub
        spawn_stowed = (c == 3) & ((tsub == 1) | ((tsub == 2) & (self.rand(n) < 0.65)))

        # Initial standing height
        u_ht = self.rand(n)
        h_std_full = torch.where(u_ht < 0.35, 0.36 + 0.065 * self.rand(n), 0.228 + 0.132 * self.rand(n))
        h_c2 = 0.245 + 0.075 * self.rand(n)
        h_c4 = 0.265 + 0.055 * self.rand(n)  # target post-rescue standing height [0.265..0.32 m]
        h_stand = torch.where(c == 2, h_c2, torch.where(is_c4, h_c4, h_std_full))
        h_init = torch.where(spawn_stowed, torch.full_like(h_stand, 0.135), h_stand)

        pick_l = (self.ik_bank_h[None, :] - h_stand[:, None]).abs().argmin(dim=1)
        q_init = self.ik_bank_q[pick_l].clone()
        q_init[spawn_stowed] = self.q_stow

        # Random chassis yaw for C0..C3
        yaw0 = (self.rand(n) - 0.5) * 2.0 * math.pi * (c <= 1).float() + (self.rand(n) - 0.5) * 0.25 * ((c == 2) | (c == 3)).float()
        q_init[:, 0] = 0.0
        q_init[:, 1] = 0.0
        q_init[:, 3] = torch.cos(0.5 * yaw0)
        q_init[:, 4:6] = 0.0
        q_init[:, 6] = torch.sin(0.5 * yaw0)

        gim_y0 = torch.where(self.rand(n) < 0.35, (self.rand(n) - 0.5) * 1.30, (self.rand(n) - 0.5) * 2.0 * math.pi)
        q_init[:, self.gim_qadr[0]] = torch.where(spawn_stowed, torch.full_like(gim_y0, STOW_YAW_RAD), gim_y0)

        v_init = torch.zeros((n, self.v.shape[1]), device=self.device)

        # === COHORT 4: TRULY RANDOM FULL-POSTURE 3D FALLEN SELF-RESCUE (Progressive Tilt Curriculum!) ===
        if bool(is_c4.any()):
            n_bank = self.ik_bank_q.shape[0]
            # Random independent left & right closed-chain leg angles (65% asymmetric/tangled!)
            il = (self.rand(n) * n_bank).long().clamp(0, n_bank - 1)
            ir = torch.where(self.rand(n) < 0.65, (self.rand(n) * n_bank).long().clamp(0, n_bank - 1), il)
            q_fall = self.ik_bank_q[il].clone()
            q_fall[:, 18:29] = self.ik_bank_q[ir, 18:29]

            # Progressive 3D fallen sphere curriculum so PPO masters kip-up -> full 180 deg inverted smoothly:
            # Wave B2: 40% targeted dead-zone focus (tail-stand -75..-105 deg & side-pitch +43 deg) + 60% full SO(3)!
            uf = self.rand(n)
            if self.stage == 0:
                fcat = torch.where(uf < 0.25, 0, torch.where(uf < 0.58, 1, torch.where(uf < 0.85, 2, 3)))
                p_lo_d, p_span_d = 45.0, 55.0
                r_side_lo, r_side_span = 60.0, 52.0
                r_inv_lo, r_inv_span = 110.0, 55.0
            else:
                fcat = torch.where(uf < 0.18, 0, torch.where(uf < 0.48, 1, torch.where(uf < 0.78, 2, 3)))
                p_lo_d, p_span_d = 52.0, 58.0  # covers full tail-stand dead-zone [-110..-52 deg]!
                r_side_lo, r_side_span = 68.0, 50.0
                r_inv_lo, r_inv_span = 120.0, 58.0
            self.fallen_cat[ids] = fcat

            s_lr = torch.where(self.rand(n) < 0.5, -1.0, 1.0)
            roll_f = torch.where(
                fcat <= 1,
                (self.rand(n) * 2.0 - 1.0) * math.radians(34.0),
                torch.where(
                    fcat == 2,
                    s_lr * (math.radians(r_side_lo) + self.rand(n) * math.radians(r_side_span)),
                    s_lr * (math.radians(r_inv_lo) + self.rand(n) * math.radians(r_inv_span)),
                ),
            )
            # Bias 40% of side-lying falls directly into the +32..+50 deg diagonal wedge dead-zone!
            side_wedge = (fcat == 2) & (self.rand(n) < 0.40)
            pitch_side = torch.where(
                side_wedge,
                math.radians(32.0) + self.rand(n) * math.radians(18.0),
                (self.rand(n) * 2.0 - 1.0) * math.radians(45.0),
            )
            pitch_f = torch.where(
                fcat == 0,
                math.radians(p_lo_d) + self.rand(n) * math.radians(p_span_d),
                torch.where(
                    fcat == 1,
                    -(math.radians(p_lo_d) + self.rand(n) * math.radians(p_span_d)),
                    pitch_side,
                ),
            )
            yaw_f = (self.rand(n) * 2.0 - 1.0) * math.pi
            quat_f = _euler_zyx_to_quat_torch(roll_f, pitch_f, yaw_f)

            q_fall[:, 0] = 0.0
            q_fall[:, 1] = 0.0
            q_fall[:, 2] = 0.28 + 0.08 * self.rand(n)  # lands cleanly onto floor during 0.24s passive drop!
            q_fall[:, 3:7] = quat_f
            # Random gimbal yaw, safe fold/pitch
            q_fall[:, self.gim_qadr[0]] = (self.rand(n) * 2.0 - 1.0) * math.pi
            f_g = -0.20 + 0.90 * self.rand(n)
            p_lo = torch.maximum(torch.full_like(f_g, -0.92), torch.maximum(-0.38 - 1.27 * f_g, -0.34 - 0.605 * f_g))
            p_hi = torch.minimum(torch.full_like(f_g, 0.92), 0.84 - 1.85 * f_g)
            p_g = p_lo + (p_hi - p_lo).clamp_min(0.01) * self.rand(n)
            q_fall[:, self.gim_qadr[1]] = f_g
            q_fall[:, self.gim_qadr[2]] = p_g

            q_init = torch.where(is_c4[:, None], q_fall, q_init)
            # Small random initial tumble velocity during passive drop
            v_fall = torch.zeros_like(v_init)
            v_fall[:, 0:2] = (self.rand(n, 2) * 2.0 - 1.0) * 0.30
            v_fall[:, 3:6] = (self.rand(n, 3) * 2.0 - 1.0) * 0.90
            v_init = torch.where(is_c4[:, None], v_fall, v_init)

        self.p[ids] = q_init
        self.v[ids] = v_init

        # Hide all mocap boxes by default
        self.mocap_pos[ids, 0] = self.tf([20.0, 0.0, -4.0])
        self.mocap_pos[ids, 1] = self.tf([20.0, 0.0, -5.0])
        self.mocap_pos[ids, 2] = self.tf([20.0, 0.0, -6.0])
        self.mocap_quat[ids, 0] = self.tf([1.0, 0.0, 0.0, 0.0])
        self.mocap_quat[ids, 1] = self.tf([1.0, 0.0, 0.0, 0.0])
        self.mocap_quat[ids, 2] = self.tf([1.0, 0.0, 0.0, 0.0])
        self.tunnel_x_start[ids] = 20.0
        self.tunnel_x_end[ids] = 23.2
        self.ramp_slope[ids] = 0.0
        self.ramp_x_center[ids] = 20.0
        self.ramp_z_center[ids] = -5.0

        # Cohort 2: 50% 10..17.5 deg Ramp, 25% Bump, 25% Ledge Drop-Off
        is_c2 = c == 2
        u_c2 = self.rand(n)
        is_ramp = is_c2 & (u_c2 < 0.50)
        is_bump = is_c2 & (u_c2 >= 0.50) & (u_c2 < 0.75)
        is_ldg = is_c2 & (u_c2 >= 0.75)
        self.is_ledge[ids] = is_ldg

        slope_deg = 10.0 + 7.5 * self.rand(n)
        slope = torch.where(is_ramp, slope_deg * (math.pi / 180.0), torch.zeros_like(slope_deg))
        rx_c = torch.full((n,), 3.10, device=self.device)
        rz_c = 2.15 * torch.sin(slope) - 0.10 * torch.cos(slope) - 0.01

        ldg_h = 0.18 + 0.09 * self.rand(n)
        ldg_edge = 0.55 + 0.60 * self.rand(n)
        ldg_cx = ldg_edge - 2.20
        ldg_cz = ldg_h - 0.100
        self.ledge_top_z[ids] = torch.where(is_ldg, ldg_h, 0.0)
        self.ledge_edge_x[ids] = torch.where(is_ldg, ldg_edge, 20.0)

        self.ramp_slope[ids] = slope
        self.ramp_x_center[ids] = torch.where(is_ramp, rx_c, torch.where(is_ldg, ldg_cx, 20.0))
        self.ramp_z_center[ids] = torch.where(is_ramp, rz_c, torch.where(is_ldg, ldg_cz, -5.0))
        self.mocap_pos[ids, 1, 0] = torch.where(is_ramp, rx_c, torch.where(is_ldg, ldg_cx, 20.0))
        self.mocap_pos[ids, 1, 2] = torch.where(is_ramp, rz_c, torch.where(is_ldg, ldg_cz, -5.0))
        self.mocap_quat[ids, 1, 0] = torch.where(is_ramp, torch.cos(-0.5 * slope), 1.0)
        self.mocap_quat[ids, 1, 2] = torch.where(is_ramp, torch.sin(-0.5 * slope), 0.0)
        self.p[ids, 2] = torch.where(is_ldg, self.p[ids, 2] + ldg_h, self.p[ids, 2])
        ldg_yaw = (self.rand(n) - 0.5) * math.radians(70.0)
        self.p[ids, 3] = torch.where(is_ldg, torch.cos(0.5 * ldg_yaw), self.p[ids, 3])
        self.p[ids, 6] = torch.where(is_ldg, torch.sin(0.5 * ldg_yaw), self.p[ids, 6])

        bump_x = 1.4 + 1.1 * self.rand(n)
        bump_h = 0.030 + 0.022 * self.rand(n)
        self.mocap_pos[ids, 2, 0] = torch.where(is_bump, bump_x, 20.0)
        self.mocap_pos[ids, 2, 2] = torch.where(is_bump, bump_h - 0.028, -6.0)

        # Cohort 3: 250 mm Rigid Tunnel (exact match to acceptance x in [1.40..3.60] & approach from x=0!)
        has_roof = (c == 3) & (tsub <= 1)
        self.p[ids, 0] = torch.where(spawn_stowed & (tsub == 1), torch.full((n,), 0.60, device=self.device), self.p[ids, 0])
        roof_cx = torch.where(tsub == 0, torch.full((n,), 2.75, device=self.device), torch.full((n,), 0.55, device=self.device))
        self.tunnel_x_start[ids] = torch.where(has_roof, roof_cx - 1.60, 20.0)
        self.tunnel_x_end[ids] = torch.where(has_roof, roof_cx + 1.60, 23.2)
        self.mocap_pos[ids, 0, 0] = torch.where(has_roof, roof_cx, 20.0)
        self.mocap_pos[ids, 0, 2] = torch.where(has_roof, torch.full((n,), 0.300, device=self.device), -4.0)

        # Commands per cohort:
        # C0: 50% PURE ZERO-DRIFT STANDING (cmd_vx=0, cmd_wz=0, rotating gimbal!) + 50% fast cruise / sharp start-stop / rev
        pure_stand = (c == 0) & (self.rand(n) < 0.50)
        self.is_pure_stand[ids] = pure_stand
        self.spawn_xy[ids, 0] = self.p[ids, 0]
        self.spawn_xy[ids, 1] = self.p[ids, 1]

        c0_sign = torch.where(self.rand(n) < 0.72, 1.0, -1.0)
        c0_fast = self.rand(n) < 0.42
        c0_v_fwd = torch.where(c0_fast, 2.00 + 0.90 * self.rand(n), 0.55 + 1.55 * self.rand(n))
        c0_v_mag = torch.where(c0_sign < 0.0, 0.65 + 1.45 * self.rand(n), c0_v_fwd)
        c0_v = torch.where(pure_stand, torch.zeros(n, device=self.device), c0_sign * c0_v_mag)
        c0_w = torch.where(pure_stand, torch.zeros(n, device=self.device), (self.rand(n) * 2.0 - 1.0) * 2.2 * (self.rand(n) < 0.35).float())

        # C1: +-10 rad/s spin + 55% spin-translate
        spin_dir = torch.where(self.rand(n) < 0.5, 1.0, -1.0)
        c1_w = spin_dir * (3.5 + 6.5 * self.rand(n))
        is_st = (c == 1) & (self.rand(n) < 0.55)
        self.spin_translate[ids] = is_st
        c1_vx_aim = torch.where(is_st, (self.rand(n) * 2.0 - 1.0) * 1.45, torch.zeros(n, device=self.device))
        c1_vy_aim = torch.where(is_st, (self.rand(n) * 2.0 - 1.0) * 1.45, torch.zeros(n, device=self.device))

        # C2: ramp/bump/ledge
        c2_v = torch.where(is_ldg, 0.55 + 1.00 * self.rand(n), 0.65 + 0.90 * self.rand(n))
        c2_w = torch.where(is_ldg, (self.rand(n) * 2.0 - 1.0) * 1.2 * (self.rand(n) < 0.50).float(), (self.rand(n) * 2.0 - 1.0) * 0.35)

        # C3: 250 mm tunnel (including exact 0.85 m/s approach + pause-if-not-crouched timing!)
        c3_s2_pivot = self.rand(n) < 0.35
        c3_s2_v = torch.where(c3_s2_pivot, torch.zeros(n, device=self.device), (self.rand(n) * 2.0 - 1.0) * 0.85)
        c3_s2_w = (self.rand(n) * 2.0 - 1.0) * 2.0
        c3_v_approach = 0.70 + 1.10 * self.rand(n)
        c3_v_crawl = 0.50 + 0.40 * self.rand(n)
        c3_v = torch.where(tsub == 0, c3_v_approach, torch.where(tsub == 1, c3_v_crawl, c3_s2_v))
        c3_w = torch.where(tsub == 2, c3_s2_w, (self.rand(n) * 2.0 - 1.0) * 0.80 * (self.rand(n) < 0.50).float())
        self.c3_crawl_vx[ids] = c3_v_crawl
        self.c3_crawl_wz[ids] = c3_w

        # C4: fallen self-rescue commands = stand still at h_c4 (after standing up!)
        self.goal_vx[ids] = torch.where(c == 0, c0_v, torch.where(c == 1, c1_vx_aim, torch.where(c == 2, c2_v, torch.where(c == 3, c3_v, torch.zeros(n, device=self.device)))))
        self.goal_vy_aim[ids] = torch.where(c == 1, c1_vy_aim, torch.zeros(n, device=self.device))
        self.goal_wz[ids] = torch.where(c == 0, c0_w, torch.where(c == 1, c1_w, torch.where(c == 2, c2_w, torch.where(c == 3, c3_w, torch.zeros(n, device=self.device)))))
        self.height[ids] = h_init
        self.goal_height[ids] = h_init
        self.stop_start_mode[ids] = ((c == 0) & ~pure_stand & (self.rand(n) < 0.80)) | ((c == 1) & (self.rand(n) < 0.25))
        self.phase_switch_tick[ids] = (80 + 90 * self.rand(n)).long()

        # Gimbal targets
        self.gim_heading_w[ids] = (self.rand(n) - 0.5) * 2.0 * math.pi
        self.gim_heading_rate[ids] = (self.rand(n) * 2.0 - 1.0) * 1.4 * (self.rand(n) < 0.55).float()
        self.gim_pitch_tgt[ids] = -0.32 + 0.88 * self.rand(n)
        self.gim_pitch_freq[ids] = 0.5 + 2.5 * self.rand(n)
        self.stow_req[ids] = spawn_stowed

        # ======================================================================
        # COMPLETE 华南虎 (SCUT V14 / V14_2) DOMAIN RANDOMIZATION + REAL CAN/LPF!
        # ======================================================================
        self.dr[ids] = self.rand(n) < self.dr_probability
        s = self.dr_scale * self.dr[ids].float()
        s1 = s[:, None]

        # 1. Body masses (base 0.80..1.30x, legs/gimbal 0.88..1.12x, wheels 0.90..1.10x)
        m_new = self.nom_mass[None, :].expand(n, -1).clone()
        m_new[:, self.base_id] *= 1.0 + s * (self.rand(n) * 0.50 - 0.20)   # [0.80, 1.30]
        m_new[:, self.leg_bids] *= 1.0 + s1 * (self.rand(n, self.leg_bids.numel()) * 0.24 - 0.12)
        m_new[:, self.gimbal_bids] *= 1.0 + s1 * (self.rand(n, self.gimbal_bids.numel()) * 0.24 - 0.12)
        m_new[:, self.wheel_bids] *= 1.0 + s1 * (self.rand(n, self.wheel_bids.numel()) * 0.20 - 0.10)
        self.mass[ids] = m_new

        # 2. Body inertia (SCUT 0.80..1.20x)
        inert_mul = 1.0 + s1[:, :, None] * (self.rand(n, self.nom_inertia.shape[0], 3) * 0.40 - 0.20)
        self.inertia[ids] = self.nom_inertia[None, :, :] * inert_mul

        # 3. Body CoM (base +-55/25/25 mm, gimbal +-15 mm)
        ipos_new = self.nom_ipos[None, :, :].expand(n, -1, -1).clone()
        dcom_base = torch.stack((
            (self.rand(n) * 2.0 - 1.0) * 0.055,
            (self.rand(n) * 2.0 - 1.0) * 0.025,
            (self.rand(n) * 2.0 - 1.0) * 0.025,
        ), dim=-1)
        ipos_new[:, self.base_id, :] += s1 * dcom_base
        ipos_new[:, self.gimbal_bids, :] += s1[:, :, None] * ((self.rand(n, self.gimbal_bids.numel(), 3) * 2.0 - 1.0) * 0.015)
        self.ipos[ids] = ipos_new

        # 4. Material contact friction & restitution (solref)
        fr_new = self.nom_friction[None, :, :].expand(n, -1, -1).clone()
        mu_tire = 0.45 + 0.80 * self.rand(n)  # [0.45, 1.25]
        for g in [self.ground_gid, self.ramp_gid, self.bump_gid, *self.idx["tire_gids"]]:
            fr_new[:, g, 0] = self.nom_friction[g, 0] * (1.0 - s) + mu_tire * s
        mu_base = 0.01 + 0.11 * self.rand(n)  # SCUT [0.01, 0.12]
        fr_new[:, self.base_coll_gids, 0] = self.nom_friction[self.base_coll_gids, 0][None, :] * (1.0 - s1) + mu_base[:, None] * s1
        mu_rol = 0.45 + 0.65 * self.rand(n)   # [0.45, 1.10] centered on real full-mesh 0.90 (never slippery 0.05!)
        fr_new[:, self.guide_gids, 0] = self.nom_friction[self.guide_gids, 0][None, :] * (1.0 - s1) + mu_rol[:, None] * s1
        self.friction[ids] = fr_new

        sr_new = self.nom_solref[None, :, :].expand(n, -1, -1).clone()
        tc_t = 0.002 + 0.010 * self.rand(n)
        dr_t = 0.35 + 0.65 * self.rand(n)  # covers bouncy rubber 0.35..damped 1.0
        for g in [self.ground_gid, *self.idx["tire_gids"]]:
            sr_new[:, g, 0] = self.nom_solref[g, 0] * (1.0 - s) + tc_t * s
            sr_new[:, g, 1] = self.nom_solref[g, 1] * (1.0 - s) + dr_t * s
        self.solref[ids] = sr_new

        # 5. Per-joint dry friction, viscous damping, rotor armature & gas spring stiffness/damping!
        fl_new = self.nom_fricloss[None, :].expand(n, -1).clone()
        fl_new[:, self.hip_dofs] = s1 * (0.10 + 0.90 * self.rand(n, 4))          # SCUT [0.10, 1.00] Nm
        fl_new[:, self.wheel_dofs] = s1 * (0.04 + 0.21 * self.rand(n, 2))        # SCUT [0.04, 0.25] Nm
        fl_new[:, self.passive_leg_dofs] = s1 * (0.05 + 0.05 * self.rand(n, self.passive_leg_dofs.numel()))
        fl_new[:, self.gim_dofs] = s1 * (0.002 + 0.008 * self.rand(n, 3))
        self.fricloss[ids] = fl_new

        dp_new = self.nom_damping[None, :].expand(n, -1).clone()
        dp_hip = 0.05 + 0.20 * self.rand(n, 4)
        dp_wh = 0.005 + 0.030 * self.rand(n, 2)
        dp_pas = 0.01 + 0.02 * self.rand(n, self.passive_leg_dofs.numel())
        dp_spr = 1.5 + 12.5 * self.rand(n, 2)  # covers CAD non-damped 3.0 AND real damped 12.0 gas springs!
        dp_new[:, self.hip_dofs] = self.nom_damping[self.hip_dofs][None, :] * (1.0 - s1) + dp_hip * s1
        dp_new[:, self.wheel_dofs] = self.nom_damping[self.wheel_dofs][None, :] * (1.0 - s1) + dp_wh * s1
        dp_new[:, self.passive_leg_dofs] = self.nom_damping[self.passive_leg_dofs][None, :] * (1.0 - s1) + dp_pas * s1
        dp_new[:, self.spring_dofs] = self.nom_damping[self.spring_dofs][None, :] * (1.0 - s1) + dp_spr * s1
        self.damping[ids] = dp_new

        arm_new = self.nom_armature[None, :].expand(n, -1).clone()
        arm_hip = 0.018 + 0.034 * self.rand(n, 4)  # covers CAD 0.025 & real 0.045
        arm_new[:, self.hip_dofs] = self.nom_armature[self.hip_dofs][None, :] * (1.0 - s1) + arm_hip * s1
        self.armature[ids] = arm_new

        st_new = self.nom_stiffness[None, :].expand(n, -1).clone()
        st_new[:, self.spring_jnts] *= 1.0 + s1 * (self.rand(n, 2) * 0.36 - 0.18)  # SCUT +-18% gas spring force!
        self.stiffness[ids] = st_new

        # 6. Actuator Kp/Kd/Effort/Bias/Stall/Delay/Stagger/LPF & Gimbal PD DR!
        kp_leg = 0.72 + 0.53 * self.rand(n, 4)  # [43.2 .. 75.0]
        kp_wh = 0.75 + 0.50 * self.rand(n, 2)   # [0.45 .. 0.75]
        kd_leg = 0.55 + 0.90 * self.rand(n, 4)  # [1.10 .. 2.90] (explicitly covers real Kd=1.2, 2.0, 2.8!)
        kd_wh = torch.ones((n, 2), device=self.device)
        self.action_gain[ids] = 1.0 + s1 * (torch.cat((kp_leg, kp_wh), dim=1) - 1.0)
        self.derivative_gain[ids] = 1.0 + s1 * (torch.cat((kd_leg, kd_wh), dim=1) - 1.0)
        self.effort_scale[ids] = 1.0 + s1 * (self.rand(n, 6) * 0.32 - 0.20)  # [0.80 .. 1.12]
        self.effort_bias[ids] = s1 * ((self.rand(n, 6) * 2.0 - 1.0) * 0.45)
        self.wheel_stall[ids] = 28.185253756 * (1.0 - s) + (18.5 + 9.7 * self.rand(n)) * s

        self.delay[ids] = ((self.rand(n) * 4.0).long() * self.dr[ids]).to(torch.int32)  # 0..3 slots
        self.stagger[ids] = ((self.rand(n) < 0.55) & self.dr[ids]).to(torch.int32)      # 55% real 100Hz staggered CAN!
        use_lpf = (self.rand(n) < 0.55) & self.dr[ids]
        self.lpf_alpha[ids] = torch.where(use_lpf, 0.25 + 0.22 * self.rand(n), torch.ones(n, device=self.device))

        self.gim_gains[ids, 0] = 28.0 * (1.0 - s) + (18.0 + 22.0 * self.rand(n)) * s
        self.gim_gains[ids, 1] = 1.4 * (1.0 - s) + (0.6 + 1.4 * self.rand(n)) * s

        # 7. Per-episode constant IMU pitch/roll bias + hip zero-offset + obs delay!
        self.imu_pitch_bias[ids] = s * (self.rand(n) * 2.0 - 1.0) * math.radians(3.5)  # +-3.5 deg!
        self.imu_roll_bias[ids] = s * (self.rand(n) * 2.0 - 1.0) * math.radians(2.5)   # +-2.5 deg!
        self.hip_q_bias[ids] = s1 * (self.rand(n, 4) * 2.0 - 1.0) * 0.04               # +-0.04 rad!
        self.obs_delay_ticks[ids] = ((self.rand(n) < 0.50) & self.dr[ids]).long()

        # 8. Continuous 6-DOF external wrench on base_link (apply on moving C0/C1/C2 only — keep pure_stand clean zero-drift!)
        apply_wrench = self.dr[ids] & ~is_c4 & ~pure_stand & (self.rand(n) < 0.45)
        wf = (self.rand(n, 3) * 2.0 - 1.0) * 10.0 * apply_wrench[:, None].float() * self.dr_scale
        wt = (self.rand(n, 3) * 2.0 - 1.0) * 1.0 * apply_wrench[:, None].float() * self.dr_scale
        self.ext_wrench[ids, :3] = wf
        self.ext_wrench[ids, 3:] = wt
        self.xfrc[ids, self.base_id, :] = self.ext_wrench[ids]
        self.next_push_tick[ids] = (75 + 110 * self.rand(n)).long()

        # Initialize motor buffers cleanly to initial joint angles (NO startup jump in staggered mode!)
        self.pd_goal[ids] = self.p[ids][:, self.qadr[:4]]
        init_leg_act = (((self.p[ids][:, self.qadr[:4]] - self.goal[:4] + math.pi) % (2.0 * math.pi) - math.pi) * 2.0).clamp(-6.0, 6.0)
        self.exec_act[ids, :4] = init_leg_act
        self.exec_act[ids, 4:] = 0.0
        self.fifo_t[ids, :, :4] = init_leg_act[:, None, :]
        self.fifo_t[ids, :, 4:] = 0.0
        self.previous[ids, :4] = init_leg_act
        self.previous[ids, 4:] = 0.0
        self.zero_torque[ids] = is_c4.float()  # passive 0.16s zero-torque drop for Cohort 4!

        self.cmd_vx[ids] = 0.0
        self.cmd_wz[ids] = 0.0
        self.tick[ids] = 0
        self.stats[ids] = 0.0
        self.contacts[ids] = 0.0
        self.ep_roof_hit[ids] = False
        self.ep_gim_hit[ids] = False
        self.ep_stood_up[ids] = False
        self.fallen_protect[ids] = is_c4
        self.upright_hold_ticks[ids] = 0
        self.prev_upright[ids] = torch.where(is_c4, torch.full((n,), -0.3, device=self.device), torch.ones(n, device=self.device))
        self.max_upright[ids] = torch.where(is_c4, torch.full((n,), -1.0, device=self.device), torch.ones(n, device=self.device))
        self.rescue_streak[ids] = 0
        self.ep_rescued[ids] = False

    def observe(self):
        out = self.obs
        out.zero_()
        qw, qx, qy, qz = self.p[:, 3:7].unbind(1)
        gx = 2.0 * (qw * qy - qx * qz)
        gy = -2.0 * (qw * qx + qy * qz)
        gz = -1.0 + 2.0 * (qx.square() + qy.square())

        # Apply constant per-episode IMU pitch/roll mounting bias (exact rotation of projected gravity!)
        cp, sp = torch.cos(self.imu_pitch_bias), torch.sin(self.imu_pitch_bias)
        cr, sr = torch.cos(self.imu_roll_bias), torch.sin(self.imu_roll_bias)
        gx1 = gx * cp - gz * sp
        gz1 = gx * sp + gz * cp
        gy2 = gy * cr + gz1 * sr
        gz2 = -gy * sr + gz1 * cr

        raw_prop = torch.zeros((self.n, 18), device=self.device)
        raw_prop[:, 0:3] = self.v[:, 3:6] * 0.5
        raw_prop[:, 3] = gx1
        raw_prop[:, 4] = gy2
        raw_prop[:, 5] = gz2
        dq_leg = self.p[:, self.qadr[:4]] - self.goal[:4]
        raw_prop[:, 6:10] = torch.atan2(torch.sin(dq_leg), torch.cos(dq_leg)) + self.hip_q_bias
        raw_prop[:, 12:18] = self.v[:, self.vadr] * 0.1

        # SCUT V14 per-step uniform observation noise!
        if self.dr_probability > 0.0:
            s = self.dr_scale * self.dr[:, None].float()
            u = self.rand(self.n, 18) * 2.0 - 1.0
            raw_prop[:, 0:3] += s * u[:, 0:3] * 0.125   # gyro +-0.25 rad/s (*0.5)
            raw_prop[:, 3:6] += s * u[:, 3:6] * 0.040   # gravity +-0.04
            raw_prop[:, 6:10] += s * u[:, 6:10] * 0.025 # q_leg +-0.025 rad
            raw_prop[:, 12:16] += s * u[:, 12:16] * 0.050 # qd_leg +-0.5 rad/s (*0.1)
            raw_prop[:, 16:18] += s * u[:, 16:18] * 0.100 # qd_wh +-1.0 rad/s (*0.1)

        # Ring buffer for obs delay (0..1 control tick = 0..20 ms)
        cur_p = self.obs_ptr
        prev_p = (cur_p - 1) % 3
        self.obs_ring[:, cur_p, :] = raw_prop
        # Reset newly-reset worlds' ring slot so there is no stale obs from prior episode
        just_reset = self.tick == 0
        if bool(just_reset.any()):
            self.obs_ring[just_reset, prev_p, :] = raw_prop[just_reset]
        prop_use = torch.where((self.obs_delay_ticks > 0)[:, None], self.obs_ring[:, prev_p, :], raw_prop)
        self.obs_ptr = (cur_p + 1) % 3

        out[:, 0] = self.cmd_vx
        out[:, 2] = self.cmd_wz
        out[:, 3] = self.height * 5.0
        out[:, 4:22] = prop_use
        out[:, 22:28] = self.previous
        out[:, 28] = 1.0
        return out

    def actor_input(self) -> torch.Tensor:
        return self.obs

    def active_mask(self) -> torch.Tensor:
        # Exclude passive zero-torque drop ticks in Cohort 4 from PPO actor updates!
        return self.zero_torque < 0.5

    def anchor_mask(self) -> torch.Tensor:
        if self.mode == "rescue":
            return (self.cohort == 4) & (self.zero_torque < 0.5)
        return torch.zeros(self.n, device=self.device, dtype=torch.bool)

    def extra(self) -> torch.Tensor:
        z_gnd = self._ground_z_approx()
        return torch.stack(
            (
                (self.p[:, 2] - z_gnd).clamp(0.0, 0.8),
                self.v[:, 0].clamp(-4.0, 4.0),
                self.v[:, 1].clamp(-4.0, 4.0),
                self.v[:, 2].clamp(-3.0, 3.0),
                self.v[:, 5].clamp(-12.0, 12.0) * 0.1,
                self.stats[:, 10].clamp(-4.0, 4.0),
                self.stats[:, 11].clamp(-4.0, 4.0),
                self.stats[:, 0].clamp(0.0, 300.0) * 0.005,
                self.stats[:, 1].clamp(0.0, 300.0) * 0.005,
                self.stats[:, 2].clamp(0.0, 200.0) * 0.005,
                self.stats[:, 3].clamp(0.0, 200.0) * 0.005,
                self.stats[:, 5].clamp(0.0, 200.0) * 0.005,
                self.p[:, self.gim_qadr[0]],
                self.p[:, self.gim_qadr[1]],
                self.p[:, self.gim_qadr[2]],
                self.stow_req.float(),
                self.rot[:, 2, 2],
                self.ipos[:, self.base_id, 0] - self.nom_ipos[self.base_id, 0],
                self.imu_pitch_bias,
                self.cohort.float() * 0.25,
            ),
            dim=1,
        )

    def step(self, action: torch.Tensor):
        applied = action.clamp(-6.0, 6.0)
        act_diff = applied - self.previous
        self.action.copy_(applied)

        # Turn off passive zero-torque drop in Cohort 4 after 12 ticks (0.24 s -> settled on floor!)
        self.zero_torque.copy_(((self.cohort == 4) & (self.tick < 12)).float())
        self.update_gimbal_commands()

        # Periodic SCUT velocity pushes (+-0.45 m/s on moving C0/C1; heavier +-0.95 m/s kick on C2!)
        do_push = self.dr & (self.cohort <= 2) & ~self.is_pure_stand & (self.tick == self.next_push_tick) & (self.tick >= 40)
        if bool(do_push.any()):
            pids = self.index[do_push]
            pn = int(pids.numel())
            amp = torch.where(self.cohort[pids] == 2, 0.95, 0.45) * self.dr_scale
            dv = (self.rand(pn, 2) * 2.0 - 1.0) * amp[:, None]
            self.v[pids, 0:2] += dv
            self.next_push_tick[pids] = self.tick[pids] + (90 + 110 * self.rand(pn)).long()

        self.stats.zero_()
        with wp.ScopedStream(self.warp_stream):
            wp.capture_launch(self.graph, self.warp_stream)
        self.slot.add_(8).remainder_(36)
        self.tick += 1

        broken = (
            ~torch.isfinite(self.p).all(1)
            | ~torch.isfinite(self.v).all(1)
            | ~torch.isfinite(self.rot).all(dim=(1, 2))
            | ~torch.isfinite(self.stats).all(1)
            | (self.stats[:, 12] > 0.0)
        )
        info = torch.where(broken[:, None], 0.0, self.stats)

        fz_l, fz_r = info[:, 0], info[:, 1]
        f_guide = info[:, 2]
        f_belly = info[:, 3]
        f_gim_gnd = info[:, 4]
        f_roof = info[:, 5]
        f_gim_self = info[:, 6]
        pitch = info[:, 7]
        roll = info[:, 8]
        closure = info[:, 9]
        vx_b = info[:, 10]
        vy_b = info[:, 11]
        wz_b = torch.where(broken, 0.0, self.v[:, 5])
        upright = torch.where(broken, 0.0, self.rot[:, 2, 2])
        z_gnd = self._ground_z_approx()
        rel_z = torch.where(broken, 0.25, self.p[:, 2] - z_gnd)
        qd_leg = torch.where(broken[:, None], 0.0, self.v[:, self.vadr[:4]])
        qd_wh = torch.where(broken[:, None], 0.0, self.v[:, self.vadr[4:6]])

        is_c4 = self.cohort == 4
        is_low_mode = (self.height < 0.205) & ~is_c4
        roof_hit = f_roof > 1.0
        gim_hit = ((f_gim_self > 1.0) | (f_gim_gnd > 1.0)) & ~is_c4
        self.ep_roof_hit |= roof_hit
        self.ep_gim_hit |= gim_hit

        # ======================================================================
        # REWARD A: UPRIGHT / ZERO-DRIFT / CRUISE / SPIN / RAMP / TUNNEL (C0..C3)
        # ======================================================================
        vx_err = (vx_b - self.cmd_vx).abs()
        wz_err = (wz_b - self.cmd_wz).abs()
        is_stand_zero = (self.cohort == 0) & self.is_pure_stand & (self.cmd_vx.abs() < 0.04) & (self.cmd_wz.abs() < 0.08)

        # 100% SYMMETRIC velocity tracking (strong fast-cruise & start-stop tracking!)
        is_braking = ((self.cohort == 0) & ~self.is_pure_stand & (self.cmd_vx.abs() < 0.08) & (vx_b.abs() > 0.25)) | ((self.cohort == 3) & self.stow_req & (vx_b > self.cmd_vx + 0.18))
        vx_boost = torch.where(
            is_braking,
            torch.full_like(vx_err, 2.6),
            torch.where(self.cmd_vx.abs() >= 1.50, torch.full_like(vx_err, 2.6), torch.ones_like(vx_err)),
        )
        r_vx = vx_boost * (
            8.2 * torch.exp(-vx_err.square() / 0.042)
            - 5.6 * vx_err.clamp_max(3.5)
            - 3.6 * vx_err.square().clamp_max(6.0)
        )

        # SCUT `stand_still_lin_vel` + SYMMETRIC ZERO-DRIFT ANCHOR on pure standing under CoM +-55 mm & IMU +-3.5 deg DR!
        disp_xy = torch.hypot(self.p[:, 0] - self.spawn_xy[:, 0], self.p[:, 1] - self.spawn_xy[:, 1]).clamp_max(2.0)
        r_stand_still = is_stand_zero.float() * (
            15.0 * torch.exp(-vx_b.square() / 0.0020)
            + 8.0 * torch.exp(-disp_xy.square() / 0.012)
            - 32.0 * vx_b.square().clamp_max(1.5)
            - 14.0 * vx_b.abs().clamp_max(1.5)
            - 12.0 * disp_xy
            - 0.08 * qd_wh.square().sum(1).clamp_max(80.0)
            - 0.06 * qd_leg.square().sum(1).clamp_max(40.0)
        )

        wz_sigma2 = torch.where(self.cmd_wz.abs() > 2.5, torch.full_like(wz_err, 1.50), torch.full_like(wz_err, 0.16))
        wz_boost = torch.where(is_low_mode, torch.full_like(wz_err, 2.2), torch.ones_like(wz_err))
        r_wz = wz_boost * (3.8 * torch.exp(-wz_err.square() / wz_sigma2) - 0.85 * wz_err.clamp_max(8.0))

        # Height tracking
        h_err = (rel_z - self.height).abs()
        flat_stand = (~is_low_mode) & (self.cohort != 2) & ~is_c4
        is_tall = flat_stand & (self.height >= 0.35)
        sag = (self.height - rel_z).clamp_min(0.0) * flat_stand.float()
        crouch_lag = (rel_z - self.height).clamp_min(0.0) * is_low_mode.float()
        dip_guard = (0.245 - rel_z).clamp_min(0.0) * (flat_stand & (self.height >= 0.27)).float()
        h_sigma2 = torch.where(is_low_mode, torch.full_like(h_err, 0.0008), torch.full_like(h_err, 0.0006))
        h_mult = torch.where(is_tall, torch.full_like(h_err, 2.2), torch.where(is_low_mode, torch.full_like(h_err, 2.0), torch.ones_like(h_err)))
        r_h = (
            h_mult * (7.5 * torch.exp(-h_err.square() / h_sigma2) - 24.0 * h_err.clamp_max(0.25) * (self.cohort != 2).float())
            - 8.0 * h_err.clamp_max(0.25) * (self.cohort == 2).float()
            - 110.0 * sag.square() * torch.where(is_tall, 2.0, 1.0)
            - 160.0 * crouch_lag.square()
            - 30.0 * dip_guard.square()
        )

        under_roof = (self.cohort == 3) & (self.p[:, 0] >= self.tunnel_x_start - 0.15) & (self.p[:, 0] <= self.tunnel_x_end + 0.15)
        r_tunnel_clean = 2.8 * (under_roof & ~roof_hit & (vx_b > 0.25) & (rel_z <= 0.152)).float()

        exited_tunnel = (self.cohort == 3) & (self.tunnel_sub == 1) & (self.p[:, 0] > self.tunnel_x_end + 0.35) & ~self.stow_req
        stood_now = exited_tunnel & (rel_z >= 0.265) & (pitch < math.radians(15.0)) & (roll < math.radians(12.0)) & ~self.ep_stood_up
        self.ep_stood_up |= stood_now
        r_standup_bonus = 8.0 * stood_now.float()

        # Attitude: allow natural forward lean during fast cruise/accel AND static lean on shifted-CoM pure standing!
        in_transient = ((vx_err > 0.28) | (self.cmd_vx.abs() >= 1.70)) & (self.cohort != 3) & ~is_stand_zero
        pitch_tol = torch.where(
            (self.cohort == 2) | in_transient,
            torch.full_like(pitch, math.radians(15.0)),
            torch.where(is_stand_zero, torch.full_like(pitch, math.radians(9.0)), torch.full_like(pitch, math.radians(6.5))),
        )
        r_att = (
            1.2 * torch.exp(-((pitch - math.radians(4.0) * is_stand_zero.float()).clamp_min(0.0).square() / torch.where(in_transient, 0.080, 0.025) + roll.square() / 0.018))
            - 11.0 * (pitch - pitch_tol).clamp_min(0.0).square()
            - 7.5 * (roll - math.radians(5.0)).clamp_min(0.0).square()
            - 0.04 * (self.v[:, 3].square() + self.v[:, 4].square()).clamp_max(40.0)
            - 0.20 * vy_b.square().clamp_max(4.0) * (~self.spin_translate).float()
        )

        both_wheels = (fz_l > 8.0) & (fz_r > 8.0)
        r_support = 0.45 * both_wheels.float()
        leg_asym = (applied[:, 0] - applied[:, 2]).square() + (applied[:, 1] - applied[:, 3]).square()
        # Stronger action-rate smoothness on standing -> hardware-quiet 2Real standing!
        smooth_mult = torch.where(is_stand_zero, torch.full_like(vx_err, 3.0), torch.ones_like(vx_err))
        r_reg = (
            0.045 * smooth_mult * act_diff[:, :4].square().mean(1)
            + 0.015 * smooth_mult * act_diff[:, 4:].square().mean(1)
            + 0.002 * applied[:, :4].square().mean(1)
            + 0.06 * leg_asym * (self.cmd_wz.abs() < 1.5).float() * (~is_low_mode).float()
            + 0.025 * (f_belly - 2.0).clamp_min(0.0).clamp_max(80.0)
            + 0.015 * (f_guide - 5.0).clamp_min(0.0).clamp_max(60.0) * (~is_low_mode).float()
            + 0.70 * f_roof.clamp_max(80.0) + 18.0 * roof_hit.float()
            + 0.50 * (f_gim_self + f_gim_gnd).clamp_max(80.0) + 14.0 * gim_hit.float()
        )

        crouch_surge = (vx_b - self.cmd_vx - 0.15).clamp_min(0.0) * (self.cohort == 3).float() * self.stow_req.float()
        r_direct_hit = (
            2.20 * roof_hit.float()
            + 0.07 * f_roof.clamp_max(80.0)
            + 0.55 * gim_hit.float()
            + 0.025 * (f_gim_self + f_gim_gnd).clamp_max(80.0)
            + 2.80 * crouch_lag * self.stow_req.float()
            + 0.70 * crouch_surge
        )

        rew_upright = (
            0.02 * (r_vx + r_stand_still + r_wz + r_h + r_tunnel_clean + r_att + r_support - r_reg)
            - r_direct_hit
            + r_standup_bonus
        )

        # ======================================================================
        # REWARD B: PROVEN MOD4v3 UNSCALED DENSE FULL-POSTURE SELF-RESCUE REWARD
        # (-4.0/tick upside-down -> +14.0/tick upright; NO early termination on success!)
        # ======================================================================
        after_drop = (self.tick >= 12)
        up_01 = ((upright + 1.0) * 0.5).clamp(0.0, 1.0)
        is_inv = upright < 0.15
        # Strong concave + linear gradient even at 178 deg upside-down (-4.0 -> +3.3)
        r_right = -4.0 + 3.6 * up_01 + 2.2 * torch.sqrt(up_01 + 1.0e-4) + 1.5 * upright.clamp_min(0.0)
        # Encourage active roll/pitch unflip + tire-floor push when inverted/side-lying so it NEVER freezes!
        tire_push = (((fz_l + fz_r) / 60.0).clamp(0.0, 1.5)) * (upright < 0.55).float()
        r_unflip = torch.where(
            is_inv,
            0.55 * self.v[:, 3].abs().clamp_max(3.0) + 0.55 * self.v[:, 4].abs().clamp_max(3.0) + 0.65 * tire_push,
            0.40 * tire_push,
        )
        lift_gate = ((upright - 0.50) / 0.45).clamp(0.0, 1.0)
        h_prog = ((rel_z - 0.12) / (self.height - 0.12).clamp_min(0.06)).clamp(0.0, 1.15)
        r_lift = 2.6 * lift_gate * h_prog + 1.2 * lift_gate * both_wheels.float()
        # Wave B2: strong Mid-360 protection + anti-hard-stop / anti-overhead-trap rescue rewards!
        q_r_now = torch.stack((self.p[:, self.qadr[1]], self.p[:, self.qadr[3]]), dim=1) - self.goal[[1, 3]]
        dqr_max = torch.atan2(torch.sin(q_r_now), torch.cos(q_r_now)).abs().amax(dim=1)
        c_reg_rec = (
            0.018 * act_diff[:, :4].square().sum(1)
            + 0.008 * act_diff[:, 4:].square().sum(1)
            + 0.004 * applied[:, :4].square().mean(1)
            + 0.0008 * qd_wh.square().sum(1).clamp_max(600.0)
            + 0.45 * (f_gim_self - 2.0).clamp_min(0.0).clamp_max(80.0)
            + 4.5 * (f_gim_self > 5.0).float()
            + 0.14 * (f_gim_gnd - 20.0).clamp_min(0.0).clamp_max(150.0)
            + 2.8 * (f_gim_gnd > 80.0).float()
            + 200.0 * (closure - 0.005).clamp_min(0.0).square()
        )
        rew_recovering = r_right + r_unflip + r_lift - c_reg_rec

        # Clean upright steady-state reward (strictly requires untangled legs dqr_max < 0.65!)
        is_stood_now = (upright >= 0.88) & (rel_z >= 0.205) & (dqr_max < 0.65)
        rew_stood_up = (
            8.5
            + 3.2 * torch.exp(-((rel_z - self.height).square()) / 0.0016)
            + 2.5 * torch.exp(-vx_b.square() / 0.06)
            + 1.0 * torch.exp(-wz_b.square() / 0.30)
            + 1.0 * both_wheels.float()
            - 0.04 * act_diff.square().sum(1)
            - 0.50 * (f_gim_self - 2.0).clamp_min(0.0).clamp_max(80.0)
            - 4.5 * (f_gim_self > 5.0).float()
            - 0.002 * qd_wh.square().sum(1).clamp_max(400.0)
        )

        # One-time milestone bonus: requires untangled legs (dqr_max < 0.55) AND zero gimbal self-hit!
        clean_stood = is_c4 & after_drop & (upright > 0.88) & (rel_z > 0.215) & (vx_b.abs() < 0.50) & (dqr_max < 0.55) & (fz_l > 8.0) & (fz_r > 8.0) & (f_gim_self < 5.0)
        self.rescue_streak = torch.where(clean_stood, self.rescue_streak + 1, torch.zeros_like(self.rescue_streak))
        rescued_now = is_c4 & (self.rescue_streak == 25) & ~self.ep_rescued
        self.ep_rescued |= rescued_now
        r_rescue_bonus = 22.0 * rescued_now.float()

        rew_rescue = 0.05 * (torch.where(is_stood_now, rew_stood_up, rew_recovering) + r_rescue_bonus) * after_drop.float()

        # Termination: tighten rescue closure limit to 12 mm (matches full-mesh mechanical safety!)
        min_z_allowed = torch.where(is_low_mode, torch.full_like(rel_z, 0.100), torch.full_like(rel_z, 0.125))
        failed_upright = (
            broken
            | (upright < 0.55)
            | (pitch > math.radians(45.0))
            | (roll > math.radians(38.0))
            | (rel_z < min_z_allowed)
            | (closure >= CLOSURE_LIMIT)
            | (f_gim_gnd > 5.0)
        )
        failed_rescue = broken | (closure >= 0.012)
        failed = torch.where(is_c4, failed_rescue, failed_upright)
        max_ticks = 260 if self.mode == "rescue" else 360
        timeout = self.tick >= max_ticks
        done = failed | timeout

        reward = torch.where(is_c4, rew_rescue, rew_upright) - torch.where(is_c4, 4.0, 8.0) * failed.float()
        reward = torch.nan_to_num(reward, nan=-8.0, posinf=8.0, neginf=-8.0).clamp(-8.0, 8.0)

        # Rolling metrics
        up_ok = (~is_c4) & (~broken)
        st_ok = is_stand_zero & (~broken) & (self.tick >= 40)
        self.sum_metrics += torch.stack(
            (
                (vx_err * up_ok).sum(),
                (wz_err * up_ok).sum(),
                (h_err * up_ok).sum(),
                (pitch * (180.0 / math.pi) * up_ok).sum(),
                (vx_b.abs() * st_ok).sum(),
                up_ok.float().sum(),
                st_ok.float().sum(),
            )
        )

        if bool(done.any()):
            surv = done & ~failed
            self.ep_stats += torch.stack(
                (
                    done.sum(),
                    (done & failed).sum(),
                    (done & self.ep_roof_hit).sum(),
                    (done & self.ep_gim_hit).sum(),
                    (done & (self.cohort == 0)).sum(),
                    (surv & (self.cohort == 0)).sum(),
                    (done & (self.cohort == 1)).sum(),
                    (surv & (self.cohort == 1)).sum(),
                    (done & (self.cohort == 2)).sum(),
                    (surv & (self.cohort == 2)).sum(),
                    (done & (self.cohort == 3)).sum(),
                    (surv & (self.cohort == 3) & ~self.ep_roof_hit).sum(),
                    (done & self.ep_stood_up).sum(),
                    (done & (self.cohort == 4)).sum(),
                    (done & (self.cohort == 4) & self.ep_rescued & (upright > 0.84) & (rel_z > 0.19)).sum(),
                )
            ).long()

        self.previous.copy_(applied)
        self.reset(done)

        # --- Advance 50 Hz command schedule ---
        settled = self.tick >= 16
        c = self.cohort

        # C0: sharp start-stop square wave (pure_stand stays strictly 0.0!)
        ss_phase = ((self.tick - 15).clamp_min(0) // 55) % 2
        c0_tgt_vx = torch.where(self.stop_start_mode & (ss_phase == 1), torch.zeros_like(self.goal_vx), self.goal_vx)

        # C1: spin + spin-translate + spin-brake
        c1_stop = (c == 1) & self.stop_start_mode & (self.tick >= self.phase_switch_tick)
        qy_now = self.p[:, self.gim_qadr[0]]
        vx_proj = torch.cos(qy_now) * self.goal_vx - torch.sin(qy_now) * self.goal_vy_aim
        c1_tgt_vx = torch.where(self.spin_translate & ~c1_stop, vx_proj, torch.zeros_like(vx_proj))

        # C3: 250 mm tunnel (exact pre-entry fold+crouch clearance timing!)
        c3_s0 = (c == 3) & (self.tunnel_sub == 0)
        enter_stow_s0 = c3_s0 & ((self.p[:, 0] >= 0.35) | (self.tick >= 24))
        c3_s1 = (c == 3) & (self.tunnel_sub == 1)
        still_under_s1 = c3_s1 & (self.p[:, 0] <= self.tunnel_x_end + 0.30)
        c3_s2 = (c == 3) & (self.tunnel_sub == 2)
        c3_s2_low = c3_s2 & (self.tick < self.phase_switch_tick + 80)

        self.stow_req = torch.where(c == 3, enter_stow_s0 | still_under_s1 | c3_s2_low, torch.zeros_like(self.stow_req))
        c3_tgt_h = torch.where(self.stow_req, torch.full_like(self.height, 0.135), torch.full_like(self.height, 0.285))
        # Pause gently right before tunnel entrance if head isn't folded & crouched yet (mirrors acceptance & real safety!)
        qf_now = self.p[:, self.gim_qadr[1]]
        ready_enter = (qf_now >= math.radians(48.0)) & (self.p[:, 2] <= 0.158)
        need_wait = c3_s0 & self.stow_req & (self.p[:, 0] >= self.tunnel_x_start - 0.55) & (self.p[:, 0] < self.tunnel_x_start) & ~ready_enter
        c3_tgt_vx = torch.where(need_wait, torch.zeros_like(self.c3_crawl_vx), torch.where(c3_s0 & self.stow_req, self.c3_crawl_vx, self.goal_vx))
        c3_tgt_wz = torch.where(self.stow_req, self.c3_crawl_wz, torch.zeros_like(self.c3_crawl_wz))

        tgt_vx = torch.where(c == 0, c0_tgt_vx, torch.where(c == 1, c1_tgt_vx, torch.where(c == 3, c3_tgt_vx, self.goal_vx)))
        tgt_vx = torch.where(settled & (c != 4), tgt_vx, torch.zeros_like(tgt_vx))
        tgt_wz = torch.where(c == 3, c3_tgt_wz, self.goal_wz)
        tgt_wz = torch.where(settled & ~c1_stop & (c != 4), tgt_wz, torch.zeros_like(tgt_wz))

        ramped_vx = self.cmd_vx + (tgt_vx - self.cmd_vx) / 8.0
        self.cmd_vx = torch.where(self.spin_translate & settled & ~c1_stop, tgt_vx, ramped_vx)
        wz_div = torch.where(c1_stop, torch.full_like(tgt_wz, 4.0), torch.full_like(tgt_wz, 10.0))
        self.cmd_wz = self.cmd_wz + (tgt_wz - self.cmd_wz) / wz_div

        tgt_h = torch.where(c == 3, c3_tgt_h, self.goal_height)
        dh = (tgt_h - self.height).clamp(-0.0045, 0.0045)
        self.height = (self.height + dh).clamp(0.135, 0.42)

        self.observe()
        self.hist = torch.cat((self.hist[:, 1:], self.obs[:, None, :]), dim=1)
        self.hist[done] = self.obs[done, None, :]
        return self.obs, self.hist.flatten(1), reward, done

    def statistics(self) -> dict:
        c = self.ep_stats.tolist()
        w = [c[i] - self._last_ep_stats[i] for i in range(len(c))]
        self._last_ep_stats = list(c)
        sm = self.sum_metrics.tolist()
        n = max(sm[5], 1.0)
        ns = max(sm[6], 1.0)
        c4_rate = round(100.0 * c[14] / max(c[13], 1), 1)
        c4_win_rate = round(100.0 * w[14] / max(w[13], 1), 1)
        out = dict(
            columns=[
                "eps", "falls", "roof_hits", "gim_hits",
                "c0_eps", "c0_surv",
                "c1_eps", "c1_surv",
                "c2_eps", "c2_surv",
                "c3_eps", "c3_clean", "c3_standup",
                "c4_rescue_eps", "c4_rescued",
            ],
            counts=c,
            c4_rescue_pct=c4_rate,
            c4_win_rescue_pct=c4_win_rate,
            mean_vx_err=round(sm[0] / n, 4),
            mean_wz_err=round(sm[1] / n, 4),
            mean_h_err_mm=round(1000.0 * sm[2] / n, 2),
            mean_pitch_deg=round(sm[3] / n, 2),
            stand_drift_abs_vx=round(sm[4] / ns, 4),
            dr_probability=float(self.dr_probability),
            dr_scale=float(self.dr_scale),
        )
        self.sum_metrics.zero_()
        return out
