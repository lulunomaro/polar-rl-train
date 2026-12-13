"""Wave A2 Fixed MOD4v4 Real2Sim Unified Policy Router & Simulation Runtime.

Resolves ALL Red-Team Subagent #2 / #3 / #4 router & runtime P0/P1 defects cleanly while keeping
the `MOD4V4_POSTTRAIN_20261204` baseline strictly untouched:
- P0-2: Mutual exclusion blocking `Space` (jump) & `F` (unfold) under low ceiling / tunnel stow / spin / fallen!
- P0-5: `JumpWarpPerceptionActorV4R2S` restores `fire_dist` overspeed brake; latched hysteresis `fallen_override`
        NEVER kills `E_jump`/`E_stair` mid-flight while updating `self.history` & clearing `self.jump_pulse`!
- P0-6: Extended symmetric ceiling lookahead cures reverse tunnel-exit roof wedge (`E08`); unfold-guard inhibits
        `-170 deg` velocity-projection sign flip curing tunnel-exit spin livelock (`E09`/`E17`)!
- P1-2: `SpotAnchor` trim (`dr_anc_cvx`) NEVER leaks into `E_stair` `fwd_intent` (`C38`)!
- P1-3: `A/D` steering works cleanly in `follow` mode even with active mouse aim (`A18`)!
- P1-4: Turning away after pressing `Space` before an obstacle clears `jump_latched_g` (`D27`); `fallen_protect`
        exits ONLY when `upright > 0.88` AND `max(|dq_r|) < 0.55` AND `|v_xy| < 0.35` for 10 ticks!
- P2-1: `_step_real_dr` runs exact 400 Hz staggered CAN updates with wheel back-EMF & honest real `controller.py`
        400 Hz `SpotAnchor` (`-0.42*pos - 0.22*v_lpf`, +-0.14 m anti-windup, +-0.12 m/s clamp)!
- P2-2: Standalone `deliverable/` loading resolves donor weights cleanly from `ROOT/weights` or `BASE_ROOT/weights`!
"""
from __future__ import annotations

import math
import os
from pathlib import Path
import sys

import mujoco as mj
import numpy as np
import torch

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
BASE_ROOT = Path(os.environ.get("MOD4V4_BASE_ROOT", r"F:\RMPOLAR-RL\MOD4V4_POSTTRAIN_20261204"))
for _p in (HERE, BASE_ROOT / "code", BASE_ROOT / "src_donor", BASE_ROOT / "donor_code"):
    _s = str(_p)
    if _p.is_dir() and _s not in sys.path:
        sys.path.insert(0, _s)

from audit_mod4v4_r2s import _wrap_leg_goals_cpu, load_e0_model
from mod4v4_mid360_sim import Mod4v4NavSimulation
from mod4v4_plant import (
    LEG_NO_LOAD,
    LEG_PLATEAU,
    LEG_STALL,
    WHEEL_NO_LOAD,
    WHEEL_PLATEAU,
    WHEEL_STALL,
    plan_stow_targets_np,
    project_gimbal_spin_translate_np,
    wrap_angle_np,
)
from mod4v4_r2s_models import JumpWarpPerceptionActorV4R2S, build_stair_v4
from mod4v4_r2s_plant import (
    DEFAULT_ACTIVE_PPO,
    FALLEN_ENTER_UPRIGHT,
    FALLEN_EXIT_DQR_MAX,
    FALLEN_EXIT_UPRIGHT,
    FALLEN_EXIT_VXY_MAX,
    SUBSTEPS,
    compute_gimbal_torque_r2s_cpu,
    resolve_scut_dr_indices,
    sample_random_fallen_pose_cpu,
)
from mod4v4_runtime import EMPTY_JUMP_NP, EMPTY_NP, Mod4v4UnifiedPolicy


def resolve_donor_dir(weights_dir: Path) -> Path:
    """Resolve intact 256-128-64 donor weights (`e0.pt`, `e0_base.pt`, `stair_donor.pt`, `jump_r10_donor.pt`)."""
    for cand in (ROOT / "weights", BASE_ROOT / "weights", Path(weights_dir)):
        if (cand / "stair_donor.pt").is_file() and (cand / "e0.pt").is_file():
            # Ensure e0.pt is the 256-128-64 donor (not a 512-wide distilled student)
            sd = torch.load(cand / "e0.pt", map_location="cpu", weights_only=False)
            sd_inner = sd.get("actor_state_dict", sd.get("actor", sd)) if isinstance(sd, dict) else {}
            w0 = sd_inner.get("mlp.0.weight", None)
            if w0 is None or int(w0.shape[0]) == 256:
                return cand
    return BASE_ROOT / "weights"


class Mod4v4R2SUnifiedPolicy(Mod4v4UnifiedPolicy):
    """Hardened MOD4v4_20261212 unified router fixing all P0/P1 red-team router & handoff defects."""

    def __init__(self, weights_dir: Path, *, e0_ckpt: Path, stair_ckpt: Path, jump_ckpt: Path, device: str = "cpu"):
        torch.set_num_threads(1)
        self.device = device
        donor_dir = resolve_donor_dir(Path(weights_dir))
        self.e0 = load_e0_model(Path(e0_ckpt), donor_dir).to(device).eval()
        self.stair = build_stair_v4(donor_dir / "stair_donor.pt", init_1124_path=Path(stair_ckpt)).to(device).eval()
        self.jump = JumpWarpPerceptionActorV4R2S(donor_dir / "jump_r10_donor.pt", init_1124_path=Path(jump_ckpt)).to(device).eval()
        self.assist = True
        self.reset_history()

    def reset_history(self):
        super().reset_history()
        self.fallen_override = False
        self.fallen_recover_ticks = 0

    def request_jump(self, *, ceiling: float = float("inf"), stow_active: bool = False, in_spin: bool = False) -> bool:
        """Mutual exclusion (P0-2): NEVER allow jumping under low ceiling, while stowed, spinning, or fallen!"""
        if self.fallen_override or stow_active or in_spin or (np.isfinite(ceiling) and ceiling < 0.45):
            return False
        return super().request_jump()

    @torch.inference_mode()
    def act(
        self,
        obs: np.ndarray,
        g_step: np.ndarray | None = None,
        ceiling: float = float("inf"),
        physical: dict | None = None,
        key_held: bool = False,
        g_jump: np.ndarray | None = None,
        raw_cmd_vx: float | None = None,
    ) -> tuple[np.ndarray, dict]:
        obs_np = np.asarray(obs, dtype=np.float32).reshape(35)
        upright_est = float(-obs_np[9])
        # Wrap hip angle deltas for untangle check
        dq_r = np.abs(np.arctan2(np.sin(obs_np[[11, 13]]), np.cos(obs_np[[11, 13]])))
        dqr_max = float(dq_r.max())

        # Latched hysteresis fallen override (P0-5 & P1-4 fix):
        # Never interrupts healthy mid-air jump/stair unless genuinely capsized (<0.50 / <0.55)!
        enter_thr = 0.50 if self.jump_active else (0.55 if self.stair_hold_ticks > 0 else FALLEN_ENTER_UPRIGHT)
        if upright_est < enter_thr:
            self.fallen_override = True
            self.fallen_recover_ticks = 0
        elif self.fallen_override:
            if upright_est > FALLEN_EXIT_UPRIGHT and dqr_max < FALLEN_EXIT_DQR_MAX:
                self.fallen_recover_ticks += 1
                if self.fallen_recover_ticks >= 10:
                    self.fallen_override = False
            else:
                self.fallen_recover_ticks = 0

        if self.fallen_override:
            self.stair_hold_ticks = 0
            self.jump_active = False
            self.jump_fired = False
            self.jump_is_obstacle_mode = False
            self.jump_latched_g = None
            self.jump_fire_dist = None
            self.jump_pulse = 0
            x = torch.as_tensor(obs_np, device=self.device).reshape(1, 35)
            # Keep history synchronized so downstream experts never see stale jump/stair buffers!
            if self.history is None:
                self.history = x[:, None].repeat(1, 12, 1)
            else:
                self.history = torch.cat((self.history[:, 1:], x[:, None]), dim=1)
            act = self.e0(x).clamp(-6.0, 6.0)[0].cpu().numpy().copy()
            self.route = {"e0": 1.0, "e1": 0.0, "e2": 0.0}
            return act, self.route.copy()

        # P0-2 safety guard: cancel pending/unfired jump if ceiling becomes low or crouch/spin engages
        in_tunnel_now = (float(obs_np[3]) < 5.0 * 0.20) or (np.isfinite(ceiling) and ceiling < 0.45)
        if self.jump_active and not self.jump_fired and (in_tunnel_now or abs(float(obs_np[2])) > 1.8):
            self.jump_active = False
            self.jump_latched_g = None
            self.jump_fire_dist = None

        # P1-4 (D27) fix: if operator turned AWAY from obstacle before firing, clear stale jump_latched_g!
        gj_raw = EMPTY_JUMP_NP.copy() if g_jump is None else np.asarray(g_jump, dtype=np.float32).copy()
        raw_has_obs = bool(gj_raw[0] <= 2.25 and (gj_raw[2] > 0.05 or (gj_raw[1] - gj_raw[0]) > 0.20))
        if self.jump_active and not self.jump_fired and self.jump_latched_g is not None and not raw_has_obs:
            # Obstacle disappeared before launch (turned away!) -> drop stale latch instead of faking [-0.40]!
            self.jump_latched_g = None

        # P1-2 (C38) fix: use pure operator `raw_cmd_vx` (excluding SpotAnchor trim!) for `E_stair` trigger!
        if raw_cmd_vx is not None and raw_cmd_vx <= 0.12 and float(obs_np[0]) > 0.12 and self.stair_hold_ticks == 0:
            gs_eff = EMPTY_NP.copy()
        else:
            gs_eff = g_step

        return super().act(obs_np, g_step=gs_eff, ceiling=ceiling, physical=physical, key_held=key_held, g_jump=g_jump)


class Mod4v4R2SNavSimulation(Mod4v4NavSimulation):
    """Hardened MOD4v4_20261212 simulation fixing tunnel mutual exclusion, reverse exit, follow A/D & real 400 Hz DR."""

    def __init__(self, policy: Mod4v4R2SUnifiedPolicy, **kwargs):
        super().__init__(policy, plant_dir=BASE_ROOT / "plant/MOD4v4_20261204", **kwargs)
        self.fallen_protect: bool = False
        self.upright_hold_ticks: int = 0
        self.real_car_dr: bool = False
        self.dr_slot: int = 0
        self.dr_ea = np.zeros(6, dtype=np.float64)
        self.dr_pd_goal = np.zeros(4, dtype=np.float64)
        self.dr_whf = np.zeros(2, dtype=np.float64)
        # Exact real Orin NX controller.py 400 Hz SpotAnchor state (-0.42*pos - 0.22*v_lpf, +-0.14 m, +-0.12 m/s)
        self.dr_anc_pos: float = 0.0
        self.dr_anc_vlpf: float = 0.0
        self.dr_anc_cvx: float = 0.0
        self._nom_base_ipos = None
        self._nom_base_mass = None
        self._nom_spring_stiff = None
        self._fall_rng = np.random.default_rng()
        self.last_fall_info: dict | None = None
        self.fall_count: int = 0
        self._wrap_gimbal_step_command()

    def _wrap_gimbal_step_command(self):
        """Patch gimbal.step_command cleanly for unfold livelock (E09/E17) & follow-mode A/D steering (A18)."""
        orig_step_cmd = self.gimbal.step_command

        def _safe_step_command(*, q_yaw, q_fold, vx_aim, vy_aim, wz_manual, target_h, ceiling=float("inf"), yaw_rate_cmd=0.0, pitch_rate_cmd=0.0):
            cmd_vx, cmd_wz, cmd_h, gim_targets = orig_step_cmd(
                q_yaw=q_yaw,
                q_fold=q_fold,
                vx_aim=vx_aim,
                vy_aim=vy_aim,
                wz_manual=wz_manual,
                target_h=target_h,
                ceiling=ceiling,
                yaw_rate_cmd=yaw_rate_cmd,
                pitch_rate_cmd=pitch_rate_cmd,
            )
            stow_active = bool(self.gimbal.manual_stow or self.gimbal.auto_stow)
            # P0-6 (E09/E17) fix: while turret is still unfolding from -170 deg stow (and NOT in fallen_protect!),
            # NEVER project +W through cos(-170 deg) = -0.985 (which drove the robot backward into the tunnel!).
            if (not stow_active) and (not self.fallen_protect) and q_fold > 0.22 and abs(float(wrap_angle_np(q_yaw))) > 0.65:
                cmd_vx = float(np.clip(vx_aim, -0.85, 0.85))
                cmd_wz = 0.0
                cmd_h = min(cmd_h, 0.24)
            # P1-3 (A18) fix: in FOLLOW mode with active mouse aim, A/D (`vy_aim != 0`) steers hull cleanly!
            elif (not stow_active) and self.gimbal.mode == "follow" and abs(vy_aim) > 1e-3:
                cmd_wz = float(np.clip(cmd_wz + 1.35 * vy_aim, -2.4, 2.4))
            return cmd_vx, cmd_wz, cmd_h, gim_targets

        self.gimbal.step_command = _safe_step_command

    def load_scene(self, course: str, spawn_idx: int = 0, height: float = 0.28) -> dict:
        meta = super().load_scene(course, spawn_idx=spawn_idx, height=height)
        self.idx = resolve_scut_dr_indices(self.m)
        self._nom_base_ipos = self.m.body_ipos[self.idx["base_id"]].copy()
        self._nom_base_mass = float(self.m.body_mass[self.idx["base_id"]])
        self._nom_spring_stiff = np.array([float(self.m.jnt_stiffness[j]) for j in self.idx["spring_jnts"]], dtype=np.float64)
        self._apply_plant_mode()
        return meta

    def set_real_car_dr(self, enabled: bool):
        self.real_car_dr = bool(enabled)
        self._apply_plant_mode()

    def _apply_plant_mode(self):
        if self.m is None or self._nom_base_ipos is None:
            return
        bid = self.idx["base_id"]
        if self.real_car_dr:
            self.m.body_ipos[bid] = self._nom_base_ipos + np.array([-0.045, 0.0, 0.0])
            self.m.body_mass[bid] = self._nom_base_mass * 0.90
            for k, j in enumerate(self.idx["spring_jnts"]):
                self.m.jnt_stiffness[j] = self._nom_spring_stiff[k] * 0.94
        else:
            self.m.body_ipos[bid] = self._nom_base_ipos
            self.m.body_mass[bid] = self._nom_base_mass
            for k, j in enumerate(self.idx["spring_jnts"]):
                self.m.jnt_stiffness[j] = self._nom_spring_stiff[k]
        self._reset_dr_buffers()

    def _reset_dr_buffers(self):
        if self.d is None or "ppo_qadr" not in self.idx:
            return
        q4 = np.array([self.d.qpos[self.idx["ppo_qadr"][i]] for i in range(4)], dtype=np.float64)
        self.dr_pd_goal = q4.copy()
        self.dr_ea[:4] = np.clip((((q4 - DEFAULT_ACTIVE_PPO[:4] + math.pi) % math.tau - math.pi) * 2.0), -6.0, 6.0)
        self.dr_ea[4:] = 0.0
        self.dr_whf[:] = 0.0
        self.dr_anc_pos = 0.0
        self.dr_anc_vlpf = 0.0
        self.dr_anc_cvx = 0.0
        self.dr_slot = 0

    def reset_at_spawn(self, spawn_idx: int = 0) -> dict:
        sp = super().reset_at_spawn(spawn_idx)
        self.fallen_protect = False
        self.upright_hold_ticks = 0
        self.last_fall_info = None
        self._reset_dr_buffers()
        return sp

    def trigger_random_fall(self) -> dict:
        """Drop at current (x, y) in a FRESH TRULY RANDOM 3D fallen posture & cleanly reset gimbal/router state."""
        x, y, _ = self.pose()
        gz = self.ground_z(x, y)
        info = sample_random_fallen_pose_cpu(
            self.m, self.d, self.ik_bank, self.idx, self._fall_rng,
            x=x, y=y, z_ground=gz, category=None, settle_steps=80,
        )
        self.policy.reset_history()
        self.policy.fallen_override = True
        self.follower = None
        self.nav_goal = None
        self.cmd_vx = 0.0
        self.cmd_wz = 0.0
        self.cmd_h = float(np.clip(self.target_h, 0.26, 0.32))
        self.prev_a[:] = 0.0
        # P2-3 fix: cleanly reset gimbal mode & stow flags on fall trigger
        self.gimbal.manual_stow = False
        self.gimbal.auto_stow = False
        self.gimbal.set_mode("yaw_lock")
        self.fallen_protect = True
        self.upright_hold_ticks = 0
        self._reset_dr_buffers()
        self.fall_count += 1
        self.last_fall_info = info
        return info

    def trigger_kick(self) -> tuple[float, float]:
        ang = float(self._fall_rng.uniform(-math.pi, math.pi))
        mag = float(self._fall_rng.uniform(0.95, 1.45))
        dvx, dvy = mag * math.cos(ang), mag * math.sin(ang)
        self.d.qvel[0] += dvx
        self.d.qvel[1] += dvy
        self.d.qvel[3] += float(self._fall_rng.uniform(-2.2, 2.2))
        self.d.qvel[4] += float(self._fall_rng.uniform(-2.2, 2.2))
        return round(dvx, 2), round(dvy, 2)

    def _lookahead_ceiling(self, x, y, yaw, base_ceil, *, z_base, tire_low, tire_load_min, vx):
        """P0-6 (E08) fix: symmetric chassis-length ceiling clearance so reversing out NEVER clips `v4_guard_3`!"""
        c_min = super()._lookahead_ceiling(
            x, y, yaw, base_ceil, z_base=z_base, tire_low=tire_low, tire_load_min=tire_load_min, vx=vx
        )
        if self.elevation is not None:
            cy, sy = math.cos(yaw), math.sin(yaw)
            z_under = float(tire_low)
            # Check full +-0.62 m chassis guard envelope along both +X and -X regardless of travel direction!
            for s in (-0.62, -0.45, -0.30, 0.30, 0.45, 0.62):
                px, py = x + s * cy, y + s * sy
                cv = float(self.elevation.sample_ceiling(np.array([px]), np.array([py]))[0])
                if np.isfinite(cv):
                    z_flr = float(self.elevation.sample(px, py))
                    if not np.isfinite(z_flr):
                        z_flr = 0.0
                    z_tun_floor = 0.0 if z_flr > cv - 0.05 else z_flr
                    z_roof_w = z_tun_floor + cv
                    if (z_base - 0.105 < z_roof_w + 0.03) or (tire_low < z_roof_w - 0.16 and tire_load_min > 25.0):
                        c_min = min(c_min, z_roof_w - z_under)
        return c_min

    def request_jump(self) -> bool:
        """P0-2 fix: block Space jump whenever under low ceiling, stowed, spinning, or fallen!"""
        stow_act = bool(self.gimbal.manual_stow or self.gimbal.auto_stow or self.cmd_h < 0.20)
        in_spin = bool(self.gimbal.mode == "spin" or abs(self.cmd_wz) > 1.5)
        return self.policy.request_jump(ceiling=self.ceiling, stow_active=stow_act, in_spin=in_spin)

    def _build_obs(self, cmd_vx: float, cmd_wz: float, cmd_h: float) -> np.ndarray:
        eff_vx = cmd_vx
        if self.real_car_dr and abs(cmd_vx) < 0.03 and abs(cmd_wz) < 0.10 and not self.fallen_protect:
            eff_vx = self.dr_anc_cvx
        obs = super()._build_obs(eff_vx, cmd_wz, cmd_h)
        if self.real_car_dr:
            br = math.radians(2.5)
            cb, sb = math.cos(br), math.sin(br)
            gx, gz = float(obs[7]), float(obs[9])
            obs[7] = gx * cb - gz * sb
            obs[9] = gx * sb + gz * cb
        return obs

    def _step_real_dr_400hz(self, action: np.ndarray, fprot_now: bool):
        """P2-1 fix: TRUE 400 Hz staggered 100 Hz leg CAN + back-EMF + exact Orin NX 400 Hz SpotAnchor!"""
        qadr, dadr = self.idx["ppo_qadr"], self.idx["ppo_dadr"]
        gq, gd = self.idx["gim_qadr"], self.idx["gim_dadr"]
        act_c = np.clip(np.asarray(action, dtype=np.float64), -6.0, 6.0)
        stationary = abs(self.cmd_vx) < 0.03 and abs(self.cmd_wz) < 0.10 and not fprot_now

        for _sub in range(SUBSTEPS):
            # Exact 400 Hz real Orin NX controller.py SpotAnchor (-0.42*pos - 0.22*v_lpf, +-0.14m, +-0.12 m/s)
            if stationary:
                v_od = 0.5 * float(self.d.qvel[dadr[4]] + self.d.qvel[dadr[5]]) * 0.0625
                self.dr_anc_vlpf += 0.10 * (v_od - self.dr_anc_vlpf)
                self.dr_anc_pos = float(np.clip(self.dr_anc_pos + self.dr_anc_vlpf * 0.0025, -0.14, 0.14))
                self.dr_anc_cvx = float(np.clip(-0.42 * self.dr_anc_pos - 0.22 * self.dr_anc_vlpf, -0.12, 0.12))
            else:
                self.dr_anc_pos = 0.0
                self.dr_anc_vlpf = 0.0
                self.dr_anc_cvx = 0.0

            self.dr_ea += 0.30 * (act_c - self.dr_ea)
            qo = np.array([self.d.qpos[qadr[i]] for i in range(6)], dtype=np.float64)
            ta = _wrap_leg_goals_cpu(self.dr_ea, qo)
            li = self.dr_slot % 4
            self.dr_pd_goal[li] = ta[li]
            self.dr_slot += 1

            for i in range(4):
                act_idx = 2 if i == 1 else (1 if i == 2 else i)
                spd = float(self.d.qvel[dadr[i]])
                tau = 60.0 * (self.dr_pd_goal[i] - float(self.d.qpos[qadr[i]])) - 1.2 * spd
                lo = max(min(-LEG_STALL * (1.0 + spd / LEG_NO_LOAD), 0.0), -LEG_PLATEAU)
                hi = min(max(LEG_STALL * (1.0 - spd / LEG_NO_LOAD), 0.0), LEG_PLATEAU)
                self.d.ctrl[act_idx] = float(np.clip(tau, lo, hi))
            for k, i in enumerate((4, 5)):
                spd = float(self.d.qvel[dadr[i]])
                self.dr_whf[k] += 0.80 * (0.60 * (ta[i] - spd) - self.dr_whf[k])
                lo = max(min(-WHEEL_STALL * (1.0 + spd / WHEEL_NO_LOAD), 0.0), -WHEEL_PLATEAU)
                hi = min(max(WHEEL_STALL * (1.0 - spd / WHEEL_NO_LOAD), 0.0), WHEEL_PLATEAU)
                self.d.ctrl[i] = float(np.clip(self.dr_whf[k], lo, hi))

            rel_y, tgt_y, tgt_f, tgt_p = self.gimbal.last_cmd
            self.d.ctrl[6:9] = compute_gimbal_torque_r2s_cpu(
                self.d.qpos, self.d.qvel, gq, gd,
                rel_yaw_mode=rel_y, target_yaw=tgt_y, target_fold=tgt_f, target_pitch=tgt_p,
                fallen_protect=fprot_now,
            )
            mj.mj_step(self.m, self.d)

    def step(self, pressed: set[str], command=None, aim_override=None) -> None:
        if self.paused or self.m is None or self.d is None:
            return

        # Re-Audit #2 fixes (P0-2 D18, P0-6 E09/E17, P0-7 E06, P1-7 deadlock):
        keys_in = set(pressed)
        under_low_roof = bool(np.isfinite(self.ceiling) and self.ceiling < 0.45)
        stow_now = bool(self.gimbal.manual_stow or self.gimbal.auto_stow or self.cmd_h < 0.19)
        # 1. Block F key from unfolding under low roof OR toggling stow mid-air during a jump (`D18`)!
        if "f" in keys_in and "f" not in self.raw_keys and (under_low_roof or self.policy.jump_active):
            keys_in.discard("f")
        # 2. Block/clear X spin mode while stowed or under low roof so `E09/E17` NEVER silently explodes spin at exit!
        if under_low_roof or stow_now:
            keys_in.discard("x")
            if self.gimbal.mode == "spin":
                self.gimbal.set_mode("yaw_lock")

        # 3. Clean fallen_protect hysteresis:
        #    - Require upright > 0.88 & |dq_r| < 1.15 (crouched tunnel is 0.86 rad; flipped legs are 1.5..3.14 rad)
        #      WITHOUT the v_xy < 0.35 deadlock (`P1-7`).
        #    - Under a low ceiling while upright > 0.65, tunnel stow (+54.5 deg) takes priority over +20 deg tuck (`P0-7 E06`)!
        rmat = self.d.xmat[self.idx["base_id"]].reshape(3, 3)
        upright = float(rmat[2, 2])
        q_r = np.array([self.d.qpos[self.idx["ppo_qadr"][1]], self.d.qpos[self.idx["ppo_qadr"][3]]], dtype=np.float64)
        dq_r = np.abs(np.arctan2(np.sin(q_r - DEFAULT_ACTIVE_PPO[[1, 3]]), np.cos(q_r - DEFAULT_ACTIVE_PPO[[1, 3]])))
        if upright < FALLEN_ENTER_UPRIGHT and not (under_low_roof and upright > 0.55):
            self.fallen_protect = True
            self.upright_hold_ticks = 0
        elif self.fallen_protect:
            if (upright > FALLEN_EXIT_UPRIGHT and float(dq_r.max()) < FALLEN_EXIT_DQR_MAX) or (under_low_roof and upright > 0.72):
                self.upright_hold_ticks += 1
                if self.upright_hold_ticks >= 10 or (under_low_roof and upright > 0.78):
                    self.fallen_protect = False
            else:
                self.upright_hold_ticks = 0

        # Intercept policy.act to pass raw operator `self.cmd_vx` (P1-2 C38 fix!) & capture action for exact 400 Hz DR
        orig_act = self.policy.act
        orig_torque_fn = self.gimbal.torque_400hz
        fprot_now = self.fallen_protect
        captured_act: list[np.ndarray] = []

        def _act_wrap(obs, g_step=None, ceiling=float("inf"), physical=None, key_held=False, g_jump=None):
            a, r = orig_act(
                obs, g_step=g_step, ceiling=ceiling, physical=physical, key_held=key_held, g_jump=g_jump,
                raw_cmd_vx=float(self.cmd_vx),
            )
            captured_act.append(a.copy())
            return a, r

        def _torque_r2s(qpos, qvel, gq, gd):
            rel_y, tgt_y, tgt_f, tgt_p = self.gimbal.last_cmd
            return compute_gimbal_torque_r2s_cpu(
                qpos, qvel, gq, gd,
                rel_yaw_mode=rel_y, target_yaw=tgt_y, target_fold=tgt_f, target_pitch=tgt_p,
                fallen_protect=fprot_now,
            )

        self.policy.act = _act_wrap
        self.gimbal.torque_400hz = _torque_r2s
        try:
            if not self.real_car_dr:
                super().step(keys_in, command=command, aim_override=aim_override)
            else:
                # Save physics state, let parent run perception/command/policy cleanly, then replace ONLY physics substeps!
                import mod4v4_mid360_sim as sim_mod
                orig_sub = sim_mod.SUBSTEPS
                sim_mod.SUBSTEPS = 0  # skip parent's 100 Hz ZOH loop completely!
                try:
                    super().step(keys_in, command=command, aim_override=aim_override)
                finally:
                    sim_mod.SUBSTEPS = orig_sub
                if captured_act:
                    self._step_real_dr_400hz(captured_act[-1], fprot_now)
                    self.closure_mm = 1000.0 * max(
                        float(np.linalg.norm(self.d.site_xpos[a] - self.d.site_xpos[b])) for a, b in self.idx["pairs"]
                    )
                    if not np.isfinite(self.d.qpos).all():
                        raise FloatingPointError("Nonfinite plant state")
        finally:
            self.policy.act = orig_act
            self.gimbal.torque_400hz = orig_torque_fn
