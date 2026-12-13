"""Reusable 华南虎 (SCUT V14 / V14_2) Full Domain Randomization + Real `controller.py` Helper for Warp GPU Envs.

Used identically by `StairV4FullDRWarpGpu` and `JumpV4FullDRWarpGpu` so all three MOD4v4 experts
(`E0_v4_r2s`, `E_stair_v4_r2s`, `E_jump_v4_r2s`) share the EXACT same SCUT full physical/actuator/sensor DR!
"""
from __future__ import annotations

import math
import numpy as np
import torch
import warp as wp


class ScutFullDRHelper:
    """Manages all 9 SCUT per-world `mujoco_warp` DR tensors + real CAN/LPF motor & IMU/hip bias buffers."""

    def __init__(self, m_cpu, m_wp, d_wp, idx: dict, count: int, device: str, obstacle_gids: list[int]):
        self.device = device
        self.n = count
        self.idx = idx
        self.base_id = idx["base_id"]
        self.ground_gid = idx["ground_gid"]
        self.obstacle_gids = list(obstacle_gids)

        tf = lambda v, dt=torch.float32: torch.as_tensor(v, device=device, dtype=dt)
        arr_i = lambda x: wp.array(x, dtype=wp.int32, device=device)

        self.nom_mass = tf(m_cpu.body_mass.copy())
        self.nom_inertia = tf(m_cpu.body_inertia.copy())
        self.nom_ipos = tf(m_cpu.body_ipos.copy())
        self.nom_friction = tf(m_cpu.geom_friction.copy())
        self.nom_solref = tf(m_cpu.geom_solref.copy())
        self.nom_fricloss = tf(m_cpu.dof_frictionloss.copy())
        self.nom_damping = tf(m_cpu.dof_damping.copy())
        self.nom_armature = tf(m_cpu.dof_armature.copy())
        self.nom_stiffness = tf(m_cpu.jnt_stiffness.copy())

        m_wp.body_mass = wp.array(np.tile(m_cpu.body_mass, (count, 1)), dtype=wp.float32)
        m_wp.body_inertia = wp.array(np.tile(m_cpu.body_inertia, (count, 1, 1)), dtype=wp.vec3)
        m_wp.body_ipos = wp.array(np.tile(m_cpu.body_ipos, (count, 1, 1)), dtype=wp.vec3)
        m_wp.geom_friction = wp.array(np.tile(m_cpu.geom_friction, (count, 1, 1)), dtype=wp.vec3)
        m_wp.geom_solref = wp.array(np.tile(m_cpu.geom_solref, (count, 1, 1)), dtype=wp.vec2)
        m_wp.dof_frictionloss = wp.array(np.tile(m_cpu.dof_frictionloss, (count, 1)), dtype=wp.float32)
        m_wp.dof_damping = wp.array(np.tile(m_cpu.dof_damping, (count, 1)), dtype=wp.float32)
        m_wp.dof_armature = wp.array(np.tile(m_cpu.dof_armature, (count, 1)), dtype=wp.float32)
        m_wp.jnt_stiffness = wp.array(np.tile(m_cpu.jnt_stiffness, (count, 1)), dtype=wp.float32)

        self.mass = wp.to_torch(m_wp.body_mass)
        self.inertia = wp.to_torch(m_wp.body_inertia)
        self.ipos = wp.to_torch(m_wp.body_ipos)
        self.friction = wp.to_torch(m_wp.geom_friction)
        self.solref = wp.to_torch(m_wp.geom_solref)
        self.fricloss = wp.to_torch(m_wp.dof_frictionloss)
        self.damping = wp.to_torch(m_wp.dof_damping)
        self.armature = wp.to_torch(m_wp.dof_armature)
        self.stiffness = wp.to_torch(m_wp.jnt_stiffness)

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

        # Real motor/CAN/LPF/gimbal buffers
        self.exec_act_wp = wp.zeros((count, 6), device=device, dtype=float)
        self.exec_act = wp.to_torch(self.exec_act_wp)
        self.pd_goal_wp = wp.zeros((count, 4), device=device, dtype=float)
        self.pd_goal = wp.to_torch(self.pd_goal_wp)
        self.delay_wp = wp.zeros(count, dtype=wp.int32, device=device)
        self.delay = wp.to_torch(self.delay_wp)
        self.stagger_wp = wp.zeros(count, dtype=wp.int32, device=device)
        self.stagger = wp.to_torch(self.stagger_wp)
        self.lpf_alpha_wp = wp.ones(count, dtype=float, device=device)
        self.lpf_alpha = wp.to_torch(self.lpf_alpha_wp)
        self.zero_torque_wp = wp.zeros(count, dtype=float, device=device)
        self.zero_torque = wp.to_torch(self.zero_torque_wp)
        self.gim_gains_wp = wp.zeros((count, 2), device=device, dtype=float)
        self.gim_gains = wp.to_torch(self.gim_gains_wp)
        self.gim_gains[:, 0] = 28.0
        self.gim_gains[:, 1] = 1.4

        self.action_gain = torch.ones((count, 6), device=device)
        self.derivative_gain = torch.ones((count, 6), device=device)
        self.effort_scale = torch.ones((count, 6), device=device)
        self.effort_bias = torch.zeros((count, 6), device=device)
        self.wheel_stall = torch.full((count,), 28.185253756, device=device)

        # Sensor bias buffers
        self.imu_pitch_bias = torch.zeros(count, device=device)
        self.imu_roll_bias = torch.zeros(count, device=device)
        self.hip_q_bias = torch.zeros((count, 4), device=device)

        self.arr_ppo_q = arr_i(idx["ppo_qadr"])
        self.arr_ppo_v = arr_i(idx["ppo_dadr"])
        self.arr_gim_q = arr_i(idx["gim_qadr"])
        self.arr_gim_v = arr_i(idx["gim_dadr"])

    def exec_act_args(self, action_rom, fifo, slot_wp) -> list:
        return [
            action_rom,
            fifo,
            self.exec_act_wp,
            self.delay_wp,
            self.lpf_alpha_wp,
            slot_wp,
        ]

    def motor_args(self, action_rom, fifo, goal_t, d_wp, slot_wp) -> list:
        return [
            action_rom,
            fifo,
            self.exec_act_wp,
            self.pd_goal_wp,
            self.delay_wp,
            self.stagger_wp,
            self.lpf_alpha_wp,
            self.zero_torque_wp,
            self.arr_ppo_q,
            self.arr_ppo_v,
            wp.from_torch(goal_t),
            d_wp.qpos,
            d_wp.qvel,
            d_wp.ctrl,
            wp.from_torch(self.action_gain),
            wp.from_torch(self.derivative_gain),
            wp.from_torch(self.effort_scale),
            wp.from_torch(self.effort_bias),
            wp.from_torch(self.wheel_stall),
            slot_wp,
        ]

    def gimbal_args(self, gim_cmd_wp, d_wp) -> list:
        return [
            gim_cmd_wp,
            self.gim_gains_wp,
            self.zero_torque_wp,
            self.arr_gim_q,
            self.arr_gim_v,
            d_wp.qpos,
            d_wp.qvel,
            d_wp.ctrl,
        ]

    def sample_reset(self, ids: torch.Tensor, dr_mask: torch.Tensor, dr_scale: float, rand_fn, qpos_all: torch.Tensor, qadr_t: torch.Tensor, goal_t: torch.Tensor, *, com_x_max: float = 0.048, mass_hi: float = 0.22):
        n = int(ids.numel())
        s = dr_scale * dr_mask.float()
        s1 = s[:, None]

        # 1. Masses
        m_new = self.nom_mass[None, :].expand(n, -1).clone()
        m_new[:, self.base_id] *= 1.0 + s * (rand_fn(n) * (0.18 + mass_hi) - 0.18)
        m_new[:, self.leg_bids] *= 1.0 + s1 * (rand_fn(n, self.leg_bids.numel()) * 0.22 - 0.11)
        m_new[:, self.gimbal_bids] *= 1.0 + s1 * (rand_fn(n, self.gimbal_bids.numel()) * 0.22 - 0.11)
        m_new[:, self.wheel_bids] *= 1.0 + s1 * (rand_fn(n, self.wheel_bids.numel()) * 0.18 - 0.09)
        self.mass[ids] = m_new

        # 2. Inertia
        self.inertia[ids] = self.nom_inertia[None, :, :] * (1.0 + s1[:, :, None] * (rand_fn(n, self.nom_inertia.shape[0], 3) * 0.36 - 0.18))

        # 3. CoM
        ipos_new = self.nom_ipos[None, :, :].expand(n, -1, -1).clone()
        dcom = torch.stack((
            (rand_fn(n) * 2.0 - 1.0) * com_x_max,
            (rand_fn(n) * 2.0 - 1.0) * 0.022,
            (rand_fn(n) * 2.0 - 1.0) * 0.022,
        ), dim=-1)
        ipos_new[:, self.base_id, :] += s1 * dcom
        ipos_new[:, self.gimbal_bids, :] += s1[:, :, None] * ((rand_fn(n, self.gimbal_bids.numel(), 3) * 2.0 - 1.0) * 0.012)
        self.ipos[ids] = ipos_new

        # 4. Friction & restitution
        fr_new = self.nom_friction[None, :, :].expand(n, -1, -1).clone()
        mu = 0.50 + 0.72 * rand_fn(n)
        for g in [self.ground_gid, *self.obstacle_gids, *self.idx["tire_gids"]]:
            fr_new[:, g, 0] = self.nom_friction[g, 0] * (1.0 - s) + mu * s
        mu_b = 0.01 + 0.11 * rand_fn(n)
        fr_new[:, self.base_coll_gids, 0] = self.nom_friction[self.base_coll_gids, 0][None, :] * (1.0 - s1) + mu_b[:, None] * s1
        # Randomize guide rollers around real full-mesh friction (0.45..1.10, nom=0.90) — never slippery 0.08!
        if self.guide_gids.numel() > 0:
            mu_g = 0.45 + 0.65 * rand_fn(n)
            fr_new[:, self.guide_gids, 0] = self.nom_friction[self.guide_gids, 0][None, :] * (1.0 - s1) + mu_g[:, None] * s1
        self.friction[ids] = fr_new

        sr_new = self.nom_solref[None, :, :].expand(n, -1, -1).clone()
        tc = 0.002 + 0.010 * rand_fn(n)
        dr_r = 0.40 + 0.60 * rand_fn(n)
        for g in [self.ground_gid, *self.idx["tire_gids"]]:
            sr_new[:, g, 0] = self.nom_solref[g, 0] * (1.0 - s) + tc * s
            sr_new[:, g, 1] = self.nom_solref[g, 1] * (1.0 - s) + dr_r * s
        self.solref[ids] = sr_new

        # 5. Joint dry/viscous friction, armature, gas spring stiffness & damping
        fl_new = self.nom_fricloss[None, :].expand(n, -1).clone()
        fl_new[:, self.hip_dofs] = s1 * (0.08 + 0.72 * rand_fn(n, 4))
        fl_new[:, self.wheel_dofs] = s1 * (0.04 + 0.18 * rand_fn(n, 2))
        fl_new[:, self.passive_leg_dofs] = s1 * (0.04 + 0.06 * rand_fn(n, self.passive_leg_dofs.numel()))
        fl_new[:, self.gim_dofs] = s1 * (0.002 + 0.008 * rand_fn(n, 3))
        self.fricloss[ids] = fl_new

        dp_new = self.nom_damping[None, :].expand(n, -1).clone()
        dp_new[:, self.hip_dofs] = self.nom_damping[self.hip_dofs][None, :] * (1.0 - s1) + (0.06 + 0.18 * rand_fn(n, 4)) * s1
        dp_new[:, self.wheel_dofs] = self.nom_damping[self.wheel_dofs][None, :] * (1.0 - s1) + (0.005 + 0.025 * rand_fn(n, 2)) * s1
        dp_new[:, self.spring_dofs] = self.nom_damping[self.spring_dofs][None, :] * (1.0 - s1) + (1.8 + 10.5 * rand_fn(n, 2)) * s1
        self.damping[ids] = dp_new

        arm_new = self.nom_armature[None, :].expand(n, -1).clone()
        arm_new[:, self.hip_dofs] = self.nom_armature[self.hip_dofs][None, :] * (1.0 - s1) + (0.018 + 0.030 * rand_fn(n, 4)) * s1
        self.armature[ids] = arm_new

        st_new = self.nom_stiffness[None, :].expand(n, -1).clone()
        st_new[:, self.spring_jnts] *= 1.0 + s1 * (rand_fn(n, 2) * 0.30 - 0.15)
        self.stiffness[ids] = st_new

        # 6. Actuators + 100Hz staggered + 400Hz LPF + gimbal PD DR
        kp_leg = 0.78 + 0.44 * rand_fn(n, 4)
        kp_wh = 0.78 + 0.44 * rand_fn(n, 2)
        kd_leg = 0.58 + 0.82 * rand_fn(n, 4)  # covers Kd=1.16..2.80!
        kd_wh = torch.ones((n, 2), device=self.device)
        self.action_gain[ids] = 1.0 + s1 * (torch.cat((kp_leg, kp_wh), dim=1) - 1.0)
        self.derivative_gain[ids] = 1.0 + s1 * (torch.cat((kd_leg, kd_wh), dim=1) - 1.0)
        self.effort_scale[ids] = 1.0 + s1 * (rand_fn(n, 6) * 0.28 - 0.16)
        self.effort_bias[ids] = s1 * ((rand_fn(n, 6) * 2.0 - 1.0) * 0.35)
        self.wheel_stall[ids] = 28.185253756 * (1.0 - s) + (15.0 + 13.2 * rand_fn(n)) * s
        self.delay[ids] = ((rand_fn(n) * 4.0).long() * dr_mask).to(torch.int32)
        self.stagger[ids] = ((rand_fn(n) < 0.45) & dr_mask).to(torch.int32)
        use_lpf = (rand_fn(n) < 0.45) & dr_mask
        self.lpf_alpha[ids] = torch.where(use_lpf, 0.28 + 0.25 * rand_fn(n), torch.ones(n, device=self.device))
        self.gim_gains[ids, 0] = 28.0 * (1.0 - s) + (18.0 + 22.0 * rand_fn(n)) * s
        self.gim_gains[ids, 1] = 1.4 * (1.0 - s) + (0.6 + 1.4 * rand_fn(n)) * s

        # 7. Constant IMU & hip zero-offset biases
        self.imu_pitch_bias[ids] = s * (rand_fn(n) * 2.0 - 1.0) * math.radians(2.8)
        self.imu_roll_bias[ids] = s * (rand_fn(n) * 2.0 - 1.0) * math.radians(2.0)
        self.hip_q_bias[ids] = s1 * (rand_fn(n, 4) * 2.0 - 1.0) * 0.03

        # Clean initial motor state
        self.pd_goal[ids] = qpos_all[ids][:, qadr_t[:4]]
        init_leg_act = (((qpos_all[ids][:, qadr_t[:4]] - goal_t[:4] + math.pi) % (2.0 * math.pi) - math.pi) * 2.0).clamp(-6.0, 6.0)
        self.exec_act[ids, :4] = init_leg_act
        self.exec_act[ids, 4:] = 0.0

    def corrupt_obs(self, obs: torch.Tensor, dr_mask: torch.Tensor, dr_scale: float, rand_fn):
        """Apply constant IMU pitch/roll bias, hip zero-offset, and SCUT uniform obs noise in-place on obs[:, 4:22]."""
        gx, gy, gz = obs[:, 7].clone(), obs[:, 8].clone(), obs[:, 9].clone()
        cp, sp = torch.cos(self.imu_pitch_bias), torch.sin(self.imu_pitch_bias)
        cr, sr = torch.cos(self.imu_roll_bias), torch.sin(self.imu_roll_bias)
        gx1 = gx * cp - gz * sp
        gz1 = gx * sp + gz * cp
        obs[:, 7] = gx1
        obs[:, 8] = gy * cr + gz1 * sr
        obs[:, 9] = -gy * sr + gz1 * cr
        obs[:, 10:14] += self.hip_q_bias
        if dr_scale > 0.0:
            s = dr_scale * dr_mask[:, None].float()
            u = rand_fn(self.n, 18) * 2.0 - 1.0
            obs[:, 4:7] += s * u[:, 0:3] * 0.10
            obs[:, 7:10] += s * u[:, 3:6] * 0.032
            obs[:, 10:14] += s * u[:, 6:10] * 0.020
            obs[:, 16:20] += s * u[:, 12:16] * 0.040
            obs[:, 20:22] += s * u[:, 16:18] * 0.080
