"""MOD4v4_20261212 Full-DR + Random-Fallen Self-Rescue Native External MuJoCo + Livox Mid-360 + War Thunder Playground.

Wave A2 Hardened Upgrades:
1. Imports hardened `Mod4v4R2SUnifiedPolicy` & `Mod4v4R2SNavSimulation` from `mod4v4_r2s_runtime.py`
   (tunnel/jump/F/X mutual exclusion, E08 reverse exit, E09 spin livelock, A18 follow A/D, C38 SpotAnchor
   isolation, D24 fire_dist brake, D27 turn-away cancel, exact 400 Hz Real-Car DR + honest +-0.12 m/s SpotAnchor).
2. Fixes 1 kHz `poll_keys()` race (P0-3): edge detection for `G` (random full-posture fall) and `B` (kick impulse,
   remapped from `K` so `K` remains gimbal pitch-down!) runs STRICTLY at 50 Hz inside `poll_keys()`.
3. Fixes `close_stale()` (P2-3) so stale `play_mod4v4_r2s_wasd.py` windows are cleanly closed on relaunch.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tkinter as tk

import numpy as np

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
BASE_ROOT = Path(os.environ.get("MOD4V4_BASE_ROOT", r"F:\RMPOLAR-RL\MOD4V4_POSTTRAIN_20261204"))
for _p in (HERE, BASE_ROOT / "code", BASE_ROOT / "src_donor", BASE_ROOT / "donor_code"):
    _s = str(_p)
    if _p.is_dir() and _s not in sys.path:
        sys.path.insert(0, _s)

import play_mod4v4_lidar_nav_wasd as base_play
from mod4v4_r2s_runtime import Mod4v4R2SNavSimulation, Mod4v4R2SUnifiedPolicy
from nav_common import put

# Extend Win32 key map with 'g' (random fallen self-rescue) and 'b' (kick impulse — no longer collides with 'k' pitch-down!)
base_play.VK["g"] = ord("G")
base_play.VK["b"] = ord("B")
base_play.EDGE_KEYS = set(base_play.EDGE_KEYS) | {"g", "b"}


def close_stale_r2s():
    """Close stale python instances of both baseline and R2S playgrounds safely (excludes self, parent & PS PID!)."""
    base_play.close_stale()
    if os.name == "nt":
        me = os.getpid()
        ppid = os.getppid()
        cmd = (
            f"Get-CimInstance Win32_Process | Where-Object {{ $_.Name -match '^python' -and $_.ProcessId -ne {me} "
            f"-and $_.ProcessId -ne {ppid} -and $_.ProcessId -ne $PID -and $_.CommandLine -match 'play_mod4v4_r2s_wasd\\.py' }} "
            f"| ForEach-Object {{ Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }}"
        )
        subprocess.run(["powershell", "-NoProfile", "-Command", cmd], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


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
    """Upgraded MOD4v4 Full-DR + Random-Fallen Self-Rescue Playground (strict 50 Hz edge-key handling!)."""

    def __init__(self, course="suite_rmul2027", ui_smoke=False, sensor_mode="mid360_fusion", use_pcd_prior=False, weights_dir=None):
        self._r2s_weights_dir = Path(weights_dir) if weights_dir else (ROOT / "deliverable")
        self._r2s_prev_keys: set[str] = set()
        base_play.build_default_policy = build_r2s_policy
        base_play.Mod4v4NavSimulation = Mod4v4R2SNavSimulation
        super().__init__(course=course, ui_smoke=ui_smoke, sensor_mode=sensor_mode, use_pcd_prior=use_pcd_prior, weights_dir=self._r2s_weights_dir)
        self.root.title("MOD4v4_R2S · 全量华南虎DR + 随机全姿态倒地自救 + 战雷云台控制台")

    def poll_keys(self) -> set[str]:
        """Called strictly at 50 Hz by `super().tick()` — eliminates 1 kHz GetAsyncKeyState race (P0-3)!"""
        keys = super().poll_keys()
        if not self.closed:
            if "g" in keys and "g" not in self._r2s_prev_keys:
                self.do_random_fall()
            if "b" in keys and "b" not in self._r2s_prev_keys:
                self.do_kick()
            self._r2s_prev_keys = set(keys)
        return keys

    def make_hud(self):
        super().make_hud()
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
            text="猛撞扰动 B",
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

    def select_gimbal_mode(self, mode: str):
        """Guard HUD '折叠过洞 F' button against unfolding under low roof or mid-jump (matching keyboard F guard!)."""
        if mode == "stow" and (
            (np.isfinite(self.sim.ceiling) and self.sim.ceiling < 0.45) or self.sim.policy.jump_active
        ):
            self.status = "低矮天花板或腾空跳跃中：已拦截折叠/展开切换！"
            return
        super().select_gimbal_mode(mode)

    def do_random_fall(self):
        info = self.sim.trigger_random_fall()
        cat_zh = {"nose": "前扑倒地", "tail": "后仰倒地", "side_l": "左侧翻", "side_r": "右侧翻", "turtle": "四脚朝天/仰翻"}.get(info["category"], info["category"])
        self.status = (
            f"随机倒地 #{self.sim.fall_count} [{cat_zh}] · Roll {info['init_roll_deg']:+.0f}° Pitch {info['init_pitch_deg']:+.0f}° "
            f"(upright={info['landed_upright']:+.2f}) → 零剪夹安全收拢 + 全姿态自主自救中!"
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
            "已切换 [实车失配模式]: CoM -45mm · IMU +2.5° · Kp60/Kd1.2 · 100Hz错相 · LPF 0.30 · 真实400Hz SpotAnchor (±0.12 m/s)"
            if en else
            "已切换 [标称 CAD 模式]: MOD4v4_20261204 标称动力学"
        )


def run_r2s_smoke(weights_dir: Path):
    policy = build_r2s_policy(weights_dir)
    sim = Mod4v4R2SNavSimulation(policy, sensor_mode="mid360_fusion", use_pcd_prior=False)
    sim.load_scene("suite_rmul2027")

    for tk_i in range(90):
        ks = {"w"} if tk_i < 30 else ({"x", "w"} if tk_i == 30 else ({"w"} if tk_i < 60 else ({"f"} if tk_i == 60 else {"w"})))
        sim.step(ks)
    m_nav = sim.measure()

    sim.reset_at_spawn(0)
    sim.set_real_car_dr(True)
    x0 = float(sim.d.qpos[0])
    for _ in range(150):
        sim.step(set())
    drift_x = float(sim.d.qpos[0]) - x0
    sim.set_real_car_dr(False)

    fall_results = []
    for k in range(5):
        sim.reset_at_spawn(0)
        info = sim.trigger_random_fall()
        rescued = False
        streak = 0
        for _ in range(320):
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
        close_stale_r2s()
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
