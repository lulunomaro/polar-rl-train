"""MOD4v4_20261212 Full-DR + Random-Fallen Self-Rescue Native External MuJoCo + Livox Mid-360 + War Thunder Playground.

Upgrades `play_mod4v4_lidar_nav_wasd.py` with:
1. New Full-SCUT-DR & Zero-Drift policy suite (`E0_v4_r2s.pt`, `E_stair_v4_r2s.pt`, `E_jump_v4_r2s.pt`).
2. Automatic Fallen Gimbal Protection Mode (compliant safe-tuck +-3.0 Nm while upright < 0.72, smoothly
   unfolding back to War Thunder world-heading gyro lock once recovered upright > 0.86!).
3. Prominent **`随机全姿态倒地自救 (G)`** button & hotkey:
   - EVERY SINGLE PRESS draws a brand-new random 3D fallen posture (nose-down, tail-down, left/right side-lying,
     upside-down/turtle, diagonal) + random asymmetric legs + random gimbal yaw/fold/pitch + 0.20 s passive drop,
     and lets `E0_v4_r2s` autonomously right itself!
4. Prominent **`猛撞扰动 (K)`** button & hotkey for live impact push-recovery testing.
5. **`实车失配 DR+错相`** live plant mode toggle (`标称 CAD` vs `-45 mm CoM / +2.5° IMU / Kp=60 Kd=1.2 / 100Hz 错相 / LPF 0.30 / SpotAnchor`)!
"""
from __future__ import annotations

import argparse
import json
import math
import os
from pathlib import Path
import sys
import time
import tkinter as tk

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

import play_mod4v4_lidar_nav_wasd as base_play
from audit_mod4v4_r2s import _wrap_leg_goals_cpu, load_e0_model
from mod4v4_mid360_sim import Mod4v4NavSimulation
from mod4v4_r2s_models import JumpWarpPerceptionActorV4, build_stair_v4
from mod4v4_r2s_plant import (
    DEFAULT_ACTIVE_PPO,
    FALLEN_ENTER_UPRIGHT,
    FALLEN_EXIT_UPRIGHT,
    SUBSTEPS,
    compute_chassis_torque_cpu,
    compute_gimbal_torque_r2s_cpu,
    resolve_scut_dr_indices,
    sample_random_fallen_pose_cpu,
)
from mod4v4_runtime import Mod4v4UnifiedPolicy
from nav_common import put

# Extend Win32 key map with 'g' (random fallen self-rescue) and 'k' (kick impulse)
base_play.VK["g"] = ord("G")
base_play.VK["k"] = ord("K")
base_play.EDGE_KEYS = set(base_play.EDGE_KEYS) | {"g", "k"}


class Mod4v4R2SUnifiedPolicy(Mod4v4UnifiedPolicy):
    """Unified MOD4v4_20261212 policy supporting `SymmetricE0V4R2S` / distilled single-MLP + auto fallen override."""

    def __init__(self, weights_dir: Path, *, e0_ckpt: Path, stair_ckpt: Path, jump_ckpt: Path, device: str = "cpu"):
        torch.set_num_threads(1)
        self.device = device
        weights_dir = Path(weights_dir)
        donor_dir = ROOT / "weights" if (ROOT / "weights/stair_donor.pt").is_file() else weights_dir
        self.e0 = load_e0_model(Path(e0_ckpt), donor_dir).to(device).eval()
        self.stair = build_stair_v4(donor_dir / "stair_donor.pt", init_1124_path=Path(stair_ckpt)).to(device).eval()
        self.jump = JumpWarpPerceptionActorV4(donor_dir / "jump_r10_donor.pt", init_1124_path=Path(jump_ckpt)).to(device).eval()
        self.assist = True
        self.reset_history()

    @torch.inference_mode()
    def act(self, obs, g_step=None, ceiling=float("inf"), physical=None, key_held=False, g_jump=None):
        # When fallen / recovering (-grav_z < 0.80), always hand 100% authority to E0_v4_r2s self-rescue!
        if float(-obs[9]) < 0.80:
            self.stair_hold_ticks = 0
            self.jump_active = False
            self.jump_fired = False
            x = torch.as_tensor(np.asarray(obs, dtype=np.float32), device=self.device).reshape(1, 35)
            act = self.e0(x).clamp(-6.0, 6.0)[0].cpu().numpy().copy()
            self.route = {"e0": 1.0, "e1": 0.0, "e2": 0.0}
            return act, self.route.copy()
        return super().act(obs, g_step=g_step, ceiling=ceiling, physical=physical, key_held=key_held, g_jump=g_jump)


class Mod4v4R2SNavSimulation(Mod4v4NavSimulation):
    """Adds Automatic Fallen Gimbal Protection, Truly Random Fallen Self-Rescue (`G`), Kick (`K`), and Real-Car DR Toggle."""

    def __init__(self, policy: Mod4v4R2SUnifiedPolicy, **kwargs):
        super().__init__(policy, plant_dir=BASE_ROOT / "plant/MOD4v4_20261204", **kwargs)
        self.fallen_protect: bool = False
        self.upright_hold_ticks: int = 0
        self.real_car_dr: bool = False
        self.dr_slot: int = 0
        self.dr_ea = np.zeros(6, dtype=np.float64)
        self.dr_pd_goal = np.zeros(4, dtype=np.float64)
        self.dr_whf = np.zeros(2, dtype=np.float64)
        self.dr_anc_pos: float = 0.0
        self.dr_anc_int: float = 0.0
        self.dr_anc_cvx: float = 0.0
        self._nom_base_ipos = None
        self._nom_base_mass = None
        self._nom_spring_stiff = None
        self._fall_rng = np.random.default_rng()
        self.last_fall_info: dict | None = None
        self.fall_count: int = 0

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
        self.dr_anc_int = 0.0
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
        """Drop the robot at its current (x, y) in a FRESH TRULY RANDOM 3D fallen posture for autonomous self-rescue!"""
        x, y, _ = self.pose()
        gz = self.ground_z(x, y)
        # Fresh entropy every single fall (NEVER repeats a preset!)
        info = sample_random_fallen_pose_cpu(
            self.m, self.d, self.ik_bank, self.idx, self._fall_rng,
            x=x, y=y, z_ground=gz, category=None, settle_steps=80,
        )
        self.policy.reset_history()
        self.follower = None
        self.nav_goal = None
        self.cmd_vx = 0.0
        self.cmd_wz = 0.0
        self.cmd_h = float(np.clip(self.target_h, 0.26, 0.32))
        self.prev_a[:] = 0.0
        self.fallen_protect = True
        self.upright_hold_ticks = 0
        self._reset_dr_buffers()
        self.fall_count += 1
        self.last_fall_info = info
        return info

    def trigger_kick(self) -> tuple[float, float]:
        """Inject a strong random horizontal & angular impact kick to test live push/fall recovery."""
        ang = float(self._fall_rng.uniform(-math.pi, math.pi))
        mag = float(self._fall_rng.uniform(0.95, 1.45))
        dvx, dvy = mag * math.cos(ang), mag * math.sin(ang)
        self.d.qvel[0] += dvx
        self.d.qvel[1] += dvy
        self.d.qvel[3] += float(self._fall_rng.uniform(-2.2, 2.2))
        self.d.qvel[4] += float(self._fall_rng.uniform(-2.2, 2.2))
        return round(dvx, 2), round(dvy, 2)

    def _build_obs(self, cmd_vx: float, cmd_wz: float, cmd_h: float) -> np.ndarray:
        eff_vx = cmd_vx
        if self.real_car_dr and abs(cmd_vx) < 0.03 and abs(cmd_wz) < 0.10 and not self.fallen_protect:
            eff_vx = self.dr_anc_cvx
        obs = super()._build_obs(eff_vx, cmd_wz, cmd_h)
        if self.real_car_dr:
            # Real +2.5 deg IMU pitch bias!
            br = math.radians(2.5)
            cb, sb = math.cos(br), math.sin(br)
            gx, gz = float(obs[7]), float(obs[9])
            obs[7] = gx * cb - gz * sb
            obs[9] = gx * sb + gz * cb
        return obs

    def step(self, pressed: set[str], command=None, aim_override=None) -> None:
        if self.paused or self.m is None or self.d is None:
            return
        # Update Automatic Fallen Gimbal Protection hysteresis
        rmat = self.d.xmat[self.idx["base_id"]].reshape(3, 3)
        upright = float(rmat[2, 2])
        if upright < FALLEN_ENTER_UPRIGHT:
            self.fallen_protect = True
            self.upright_hold_ticks = 0
        elif upright > FALLEN_EXIT_UPRIGHT:
            self.upright_hold_ticks += 1
            if self.upright_hold_ticks >= 10:
                self.fallen_protect = False

        # When in Real-Car DR mode, update PI SpotAnchor at 50 Hz when stationary (matches Orin NX controller.py!)
        if self.real_car_dr:
            if abs(self.cmd_vx) < 0.03 and abs(self.cmd_wz) < 0.10 and not self.fallen_protect:
                qdo_w = np.array([self.d.qvel[self.idx["ppo_dadr"][4]], self.d.qvel[self.idx["ppo_dadr"][5]]])
                v_od = 0.5 * float(qdo_w[0] + qdo_w[1]) * 0.0625
                self.dr_anc_pos = float(np.clip(self.dr_anc_pos + v_od * 0.02, -0.50, 0.50))
                self.dr_anc_int = float(np.clip(self.dr_anc_int - 0.85 * self.dr_anc_pos * 0.02, -0.30, 0.30))
                self.dr_anc_cvx = float(np.clip(-1.10 * self.dr_anc_pos + self.dr_anc_int - 0.45 * v_od, -0.35, 0.35))
            else:
                self.dr_anc_pos = 0.0
                self.dr_anc_int = 0.0
                self.dr_anc_cvx = 0.0

        # Execute parent 50 Hz command + perception + policy logic, then override physics substeps cleanly for Fallen Gimbal Protection & Real-Car DR!
        # Temporarily capture gimbal torque with fallen_protect & optional real-car staggered CAN + LPF!
        orig_torque_fn = self.gimbal.torque_400hz
        fprot_now = self.fallen_protect

        def _torque_r2s(qpos, qvel, gq, gd):
            rel_y, tgt_y, tgt_f, tgt_p = self.gimbal.last_cmd
            return compute_gimbal_torque_r2s_cpu(
                qpos, qvel, gq, gd,
                rel_yaw_mode=rel_y, target_yaw=tgt_y, target_fold=tgt_f, target_pitch=tgt_p,
                fallen_protect=fprot_now,
            )

        self.gimbal.torque_400hz = _torque_r2s
        try:
            if not self.real_car_dr:
                super().step(pressed, command=command, aim_override=aim_override)
            else:
                # Run with exact real-car 100Hz staggered leg + 400Hz LPF (alpha=0.30) + Kp=60, Kd=1.2!
                self._step_real_dr(pressed, command=command, aim_override=aim_override)
        finally:
            self.gimbal.torque_400hz = orig_torque_fn

    def _step_real_dr(self, pressed: set[str], command=None, aim_override=None):
        # Reuse parent's full perception/command/policy pipeline by running parent step logic up to substeps
        # Simplest zero-duplication way: temporarily monkey-patch compute_chassis_torque_cpu in mod4v4_mid360_sim!
        import mod4v4_mid360_sim as sim_mod
        orig_fn = sim_mod.compute_chassis_torque_cpu

        def _dr_chassis_fn(act_ppo, qpos, qvel, ppo_qadr, ppo_dadr, **kw):
            self.dr_ea += 0.30 * (np.clip(act_ppo, -6.0, 6.0) - self.dr_ea)
            qo = np.array([qpos[ppo_qadr[i]] for i in range(6)], dtype=np.float64)
            ta = _wrap_leg_goals_cpu(self.dr_ea, qo)
            li = self.dr_slot % 4
            self.dr_pd_goal[li] = ta[li]
            self.dr_slot += 1
            out = np.zeros(6, dtype=np.float64)
            for i in range(4):
                act_idx = 2 if i == 1 else (1 if i == 2 else i)
                out[act_idx] = float(np.clip(60.0 * (self.dr_pd_goal[i] - qpos[ppo_qadr[i]]) - 1.2 * qvel[ppo_dadr[i]], -40.0, 40.0))
            for k, i in enumerate((4, 5)):
                self.dr_whf[k] += 0.80 * (0.60 * (ta[i] - qvel[ppo_dadr[i]]) - self.dr_whf[k])
                out[i] = float(np.clip(self.dr_whf[k], -5.77, 5.77))
            return out

        sim_mod.compute_chassis_torque_cpu = _dr_chassis_fn
        try:
            super().step(pressed, command=command, aim_override=aim_override)
        finally:
            sim_mod.compute_chassis_torque_cpu = orig_fn


def build_r2s_policy(weights_dir: Path) -> Mod4v4R2SUnifiedPolicy:
    wdir = Path(weights_dir)
    e0_p = wdir / "E0_v4_r2s.pt"
    if not e0_p.is_file():
        e0_p = wdir / "e0.pt"
    st_p = wdir / "E_stair_v4_r2s.pt"
    if not st_p.is_file():
        st_p = ROOT / "weights/E_stair_v4.pt"
    jp_p = wdir / "E_jump_v4_r2s.pt"
    if not jp_p.is_file():
        jp_p = ROOT / "weights/E_jump_v4.pt"
    return Mod4v4R2SUnifiedPolicy(wdir, e0_ckpt=e0_p, stair_ckpt=st_p, jump_ckpt=jp_p, device="cpu")


class Mod4v4R2SPlayground(base_play.Mod4v4Playground):
    """Upgraded MOD4v4 Full-DR + Random-Fallen Self-Rescue Playground."""

    def __init__(self, course="suite_rmul2027", ui_smoke=False, sensor_mode="mid360_fusion", use_pcd_prior=False, weights_dir=None):
        self._r2s_weights_dir = Path(weights_dir) if weights_dir else (ROOT / "deliverable")
        # Override base_play.build_default_policy & Mod4v4NavSimulation cleanly before calling super().__init__
        base_play.build_default_policy = build_r2s_policy
        base_play.Mod4v4NavSimulation = Mod4v4R2SNavSimulation
        super().__init__(course=course, ui_smoke=ui_smoke, sensor_mode=sensor_mode, use_pcd_prior=use_pcd_prior, weights_dir=self._r2s_weights_dir)
        self.root.title("MOD4v4_R2S · 全量华南虎DR + 随机全姿态倒地自救 + 战雷云台控制台")

    def make_hud(self):
        super().make_hud()
        # Add dedicated Self-Rescue / Kick / Real-Car DR control row right inside the dark HUD!
        rrow = tk.Frame(self.root, bg="#111922")
        rrow.pack(fill="x", padx=16, pady=4, before=self.pose_label)
        self.widgets.append(rrow)

        tk.Button(
            rrow,
            text="随机全姿态倒地自救 G",
            command=self.do_random_fall,
            bg="#b84a2b",
            fg="#ffffff",
            activebackground="#d95f3b",
            relief="flat",
            font=("Microsoft YaHei UI", 9, "bold"),
            padx=6,
            pady=5,
        ).pack(side="left", expand=True, fill="x", padx=2)

        tk.Button(
            rrow,
            text="猛撞扰动 K",
            command=self.do_kick,
            bg="#7a5628",
            fg="#fff2dc",
            activebackground="#9b6f36",
            relief="flat",
            font=("Microsoft YaHei UI", 9, "bold"),
            padx=6,
            pady=5,
        ).pack(side="left", expand=True, fill="x", padx=2)

        self.real_dr_var = tk.BooleanVar(value=False)
        tk.Checkbutton(
            rrow,
            text="实车失配DR+错相",
            variable=self.real_dr_var,
            command=self.toggle_real_dr,
            bg="#1a2936",
            fg="#f5b95b",
            selectcolor="#3a2c1a",
            activebackground="#1a2936",
            activeforeground="#ffd27d",
            font=("Microsoft YaHei UI", 9, "bold"),
            padx=6,
            pady=4,
        ).pack(side="left", padx=2)

    def do_random_fall(self):
        info = self.sim.trigger_random_fall()
        cat_zh = {"nose": "前扑倒地", "tail": "后仰倒地", "side_l": "左侧翻", "side_r": "右侧翻", "turtle": "四脚朝天/仰翻"}.get(info["category"], info["category"])
        self.status = (
            f"随机倒地 #{self.sim.fall_count} [{cat_zh}] · Roll {info['init_roll_deg']:+.0f}° Pitch {info['init_pitch_deg']:+.0f}° "
            f"(upright={info['landed_upright']:+.2f}) → 云台柔顺保护 + 全姿态自主自救中!"
        )
        self.log_event("random_fall_trigger", info)

    def do_kick(self):
        dvx, dvy = self.sim.trigger_kick()
        self.status = f"猛撞扰动已施加 Δv=({dvx:+.2f}, {dvy:+.2f}) m/s · 自动抗扰恢复中!"
        self.log_event("kick_impulse", dict(dvx=dvx, dvy=dvy))

    def toggle_real_dr(self):
        en = bool(self.real_dr_var.get())
        self.sim.set_real_car_dr(en)
        self.status = (
            "已切换 [实车失配模式]: CoM -45mm · IMU +2.5° · Kp60/Kd1.2 · 100Hz错相 · LPF 0.30 · SpotAnchor ON (验证零后飘无自激!)"
            if en else
            "已切换 [标称 CAD 模式]: MOD4v4_20261204 标称动力学"
        )

    def tick(self):
        if not self.closed:
            keys = self.poll_keys()
            if "g" in keys and "g" not in self.last_keyset:
                self.do_random_fall()
            if "k" in keys and "k" not in self.last_keyset:
                self.do_kick()
        super().tick()


def run_r2s_smoke(weights_dir: Path):
    policy = build_r2s_policy(weights_dir)
    sim = Mod4v4R2SNavSimulation(policy, sensor_mode="mid360_fusion", use_pcd_prior=False)
    sim.load_scene("suite_rmul2027")

    # 1. Standard cruise + spin + stow check
    for tk in range(90):
        ks = {"w"} if tk < 30 else ({"x", "w"} if tk == 30 else ({"w"} if tk < 60 else ({"f"} if tk == 60 else {"w"})))
        sim.step(ks)
    m_nav = sim.measure()

    # 2. Real-Car DR standing zero-drift check
    sim.reset_at_spawn(0)
    sim.set_real_car_dr(True)
    x0 = float(sim.d.qpos[0])
    for _ in range(150):  # 3.0 s standing under -45 mm CoM + +2.5 deg IMU + Kd=1.2 stagger + SpotAnchor!
        sim.step(set())
    drift_x = float(sim.d.qpos[0]) - x0
    sim.set_real_car_dr(False)

    # 3. 5 Consecutive TRULY RANDOM Full-Posture Fallen Self-Rescues!
    fall_results = []
    for k in range(5):
        sim.reset_at_spawn(0)
        info = sim.trigger_random_fall()
        rescued = False
        streak = 0
        for tk in range(320):
            sim.step(set())
            rmat = sim.d.xmat[sim.idx["base_id"]].reshape(3, 3)
            up = float(rmat[2, 2])
            h_rel = float(sim.d.qpos[2]) - sim.ground_z(float(sim.d.qpos[0]), float(sim.d.qpos[1]))
            if up > 0.85 and h_rel > 0.20:
                streak += 1
                if streak >= 20:
                    rescued = True
                    break
            else:
                streak = 0
        fall_results.append(dict(trial=k + 1, **info, rescued=rescued, end_upright=round(float(sim.d.xmat[sim.idx["base_id"]].reshape(3, 3)[2, 2]), 3)))

    res = dict(
        passed=bool(np.isfinite(sim.d.qpos).all() and abs(drift_x) < 0.25 and sum(r["rescued"] for r in fall_results) >= 4),
        nav_closure_mm=round(float(m_nav["closure_mm"]), 3),
        real_dr_3s_drift_x=round(drift_x, 3),
        random_falls_rescued=f"{sum(r['rescued'] for r in fall_results)}/5",
        falls=fall_results,
    )
    put(ROOT / "reports/SMOKE_MOD4V4_R2S_PLAYER.json", res)
    print(json.dumps(res, indent=2, ensure_ascii=False), flush=True)
    if not res["passed"]:
        raise SystemExit(1)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--course", default="suite_rmul2027")
    p.add_argument("--smoke", action="store_true")
    p.add_argument("--ui-smoke", action="store_true")
    p.add_argument("--close-stale", action="store_true")
    p.add_argument("--sensor-mode", choices=("mid360_fusion", "mid360_online", "prior_only"), default="mid360_fusion")
    p.add_argument("--weights-dir", type=Path, default=ROOT / "deliverable")
    args = p.parse_args()
    if args.close_stale:
        base_play.close_stale()
    if args.smoke:
        run_r2s_smoke(args.weights_dir)
    else:
        app = Mod4v4R2SPlayground(
            course=args.course,
            ui_smoke=args.ui_smoke,
            sensor_mode=args.sensor_mode,
            weights_dir=args.weights_dir,
        )
        app.root.mainloop()


if __name__ == "__main__":
    main()
