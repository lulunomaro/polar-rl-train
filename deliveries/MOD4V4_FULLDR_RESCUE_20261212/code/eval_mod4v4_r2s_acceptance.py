"""Full-Mesh 400 Hz CPU MuJoCo Acceptance Suite for `MOD4v4_FULLDR_RESCUE_20261212` (Nominal CAD + Real-Car DR Stress!).

Tests ALL 6 MOD4v4 gimbal capability domains on the UNMODIFIED FULL-MESH `MOD4v4_20261204/mjcf/scene_gimbal_actuated.xml`:
  1. flat_cruise (8/8 including start_stop_2.0_h28)
  2. yaw_and_spin (6/6 including +-10 rad/s spin, spin-translate, gimbal follow)
  3. tunnel_250mm (2/2 with ZERO roof hits)
  4. ramp_17deg (1/1)
  5. stairs (11/11 with ZERO self-hits)
  6. jumps (10/10 including flat_v1.8_h38_keep & plat380 3/3)
Supports `--dr-stress` flag to run the ENTIRE acceptance suite under Real-Car Hardware Mismatch
(`CoM -45 mm`, `mass 0.90x`, `IMU pitch +2.0 deg`, `Kp=55`, `Kd=1.4`, `mu=0.65`, `spring -10%`)!
"""
from __future__ import annotations

import argparse
import json
import math
import os
from pathlib import Path
import sys
import tempfile

import mujoco
import numpy as np
import torch

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
BASE_ROOT = Path(os.environ.get("MOD4V4_BASE_ROOT", r"F:\RMPOLAR-RL\MOD4V4_POSTTRAIN_20261204"))
for p in (HERE, BASE_ROOT / "code", BASE_ROOT / "src_donor", BASE_ROOT / "donor_code"):
    if p.is_dir() and str(p) not in sys.path:
        sys.path.insert(0, str(p))

from audit_mod4v4_r2s import load_e0_model
from eval_mod4v4_acceptance import FullMeshEvalRunner, make_full_mesh_scene_xml
from mod4v4_r2s_models import JumpWarpPerceptionActorV4R2S, build_stair_v4
from mod4v4_r2s_plant import (
    DEFAULT_ACTIVE_PPO,
    SUBSTEPS,
    build_ik_bank_v4,
    compute_chassis_torque_cpu,
    compute_gimbal_torque_r2s_cpu,
    find_plant_dir,
    resolve_scut_dr_indices,
)
from terrain_sensor_4d import S_GRID_NP


class FullMeshR2SAcceptanceRunner(FullMeshEvalRunner):
    """Extends `FullMeshEvalRunner` to load `SymmetricE0V4R2S` / distilled single-MLP AND support Real-Car DR Stress!"""

    def __init__(self, plant_dir: Path, weights_dir: Path, e0_ckpt: str, stair_ckpt: str | None, jump_ckpt: str | None, dr_stress: bool = False):
        torch.set_num_threads(1)
        self.plant_dir = Path(plant_dir)
        self.weights_dir = Path(weights_dir)
        self.dr_stress = bool(dr_stress)
        self.bank = build_ik_bank_v4(self.plant_dir, ROOT / "cache/ik_bank_v4.npz")

        self.e0 = load_e0_model(Path(e0_ckpt), self.weights_dir).eval()
        st_init = Path(stair_ckpt) if (stair_ckpt and Path(stair_ckpt).is_file()) else (self.weights_dir / "E_stair_v4.pt")
        self.stair = build_stair_v4(self.weights_dir / "stair_donor.pt", init_1124_path=st_init).eval()
        jp_init = Path(jump_ckpt) if (jump_ckpt and Path(jump_ckpt).is_file()) else (self.weights_dir / "E_jump_v4.pt")
        self.jump = JumpWarpPerceptionActorV4R2S(self.weights_dir / "jump_r10_donor.pt", init_1124_path=jp_init).eval()
        self.s_torch = torch.from_numpy(S_GRID_NP)

        self._kp_s = np.array([55.0 / 60.0] * 4 + [1.0, 1.0]) if dr_stress else np.ones(6)
        self._kd_s = np.array([1.4 / 2.0] * 4 + [1.0, 1.0]) if dr_stress else np.ones(6)
        self._imu_pb = math.radians(2.0) if dr_stress else 0.0
        self._dr_applied_models: set[int] = set()

    def _apply_dr_to_model(self, m: mujoco.MjModel):
        if not self.dr_stress or id(m) in self._dr_applied_models:
            return
        self._dr_applied_models.add(id(m))
        idx = resolve_scut_dr_indices(m)
        m.body_mass[idx["base_id"]] *= 0.90
        m.body_ipos[idx["base_id"], 0] -= 0.045
        for j in idx["spring_jnts"]:
            m.jnt_stiffness[j] *= 0.90
        for g in [idx["ground_gid"], *idx["tire_gids"]]:
            m.geom_friction[g, 0] = 0.65

    def _init_standing(self, m, d, idx, h: float, x=0.0, y=0.0, yaw=0.0, gim_yaw=0.0):
        self._apply_dr_to_model(m)
        super()._init_standing(m, d, idx, h, x=x, y=y, yaw=yaw, gim_yaw=gim_yaw)

    def _build_obs(self, d, idx, cmd_vx, cmd_wz, h_cmd, prev_a, jump_bit=0.0) -> np.ndarray:
        obs = super()._build_obs(d, idx, cmd_vx, cmd_wz, h_cmd, prev_a, jump_bit)
        if abs(self._imu_pb) > 1e-6:
            cb, sb = math.cos(self._imu_pb), math.sin(self._imu_pb)
            gx, gz = float(obs[7]), float(obs[9])
            obs[7] = gx * cb - gz * sb
            obs[9] = gx * sb + gz * cb
        return obs

    def _step_physics(self, m, d, idx, act_ppo, gim_rel_mode, gim_tgt_yaw, gim_tgt_fold, gim_tgt_pitch,
                      roof_gid=-1, obstacle_gids=()):
        if not self.dr_stress:
            return super()._step_physics(m, d, idx, act_ppo, gim_rel_mode, gim_tgt_yaw, gim_tgt_fold, gim_tgt_pitch, roof_gid, obstacle_gids)
        # Same exact diagnostics with DR Kp/Kd scaling!
        from mod4v4_r2s_plant import GIMBAL_BODY_NAMES
        gim_bids = {mujoco.mj_name2id(m, mujoco.mjtObj.mjOBJ_BODY, n) for n in GIMBAL_BODY_NAMES}
        tire_set = set(int(g) for g in idx["tire_gids"])
        obs_set = set(int(g) for g in obstacle_gids)
        gnd_gid = idx["ground_gid"]
        max_pitch = max_roll = max_closure = face_force = min_all_z_air = 0.0
        roof_hits = self_hits = gim_gnd_hits = 0
        any_air = False
        wheel_fz = np.zeros(2); top_fz = np.zeros(2); cf = np.zeros(6)
        for sub in range(SUBSTEPS):
            tau_c = compute_chassis_torque_cpu(act_ppo, d.qpos, d.qvel, idx["ppo_qadr"], idx["ppo_dadr"], kp_scale=self._kp_s, kd_scale=self._kd_s)
            tau_g = compute_gimbal_torque_r2s_cpu(d.qpos, d.qvel, idx["gim_qadr"], idx["gim_dadr"], rel_yaw_mode=gim_rel_mode, target_yaw=gim_tgt_yaw, target_fold=gim_tgt_fold, target_pitch=gim_tgt_pitch)
            if sub % 4 == 0:
                d.ctrl[:4] = tau_c[:4]
            d.ctrl[4:6] = tau_c[4:6]
            d.ctrl[6:9] = tau_g
            mujoco.mj_step(m, d)
            rmat = d.xmat[idx["base_id"]].reshape(3, 3)
            max_pitch = max(max_pitch, abs(math.asin(float(np.clip(-rmat[2, 0], -1.0, 1.0)))))
            max_roll = max(max_roll, abs(math.atan2(float(rmat[2, 1]), float(rmat[2, 2]))))
            pairs = idx["pairs"]
            max_closure = max(max_closure, float(np.linalg.norm(d.site_xpos[pairs[:, 0]] - d.site_xpos[pairs[:, 1]], axis=1).max()))
            tot_f = 0.0
            for ci in range(d.ncon):
                c = d.contact[ci]
                g1, g2 = int(c.geom1), int(c.geom2)
                b1, b2 = int(m.geom_bodyid[g1]), int(m.geom_bodyid[g2])
                w1, w2 = int(m.body_weldid[b1]), int(m.body_weldid[b2])
                mujoco.mj_contactForce(m, d, ci, cf)
                fnorm = float(np.linalg.norm(cf[:3]))
                if fnorm < 0.2:
                    continue
                if w1 != 0 and w2 != 0:
                    self_hits += 1; continue
                if w1 == 0 and w2 == 0:
                    continue
                fixed_g, rob_g, rob_b = (g1, g2, b2) if w1 == 0 else (g2, g1, b1)
                tot_f += fnorm
                normal = np.asarray(c.frame)[:3]
                if fixed_g == roof_gid: roof_hits += 1
                if rob_b in gim_bids and fixed_g == gnd_gid: gim_gnd_hits += 1
                if rob_g in tire_set:
                    ti = 0 if rob_g == int(idx["tire_gids"][0]) else 1
                    sup = abs(float(cf[0] * normal[2]))
                    wheel_fz[ti] = max(wheel_fz[ti], sup)
                    if fixed_g in obs_set and abs(normal[2]) > 0.65:
                        top_fz[ti] = max(top_fz[ti], sup)
                if fixed_g in obs_set and abs(normal[0]) > 0.45:
                    face_force = max(face_force, fnorm)
            low_z = 99.0
            for g in np.concatenate([idx["tire_gids"], idx["guide_gids"]]):
                gpos = d.geom_xpos[int(g)]; grot = d.geom_xmat[int(g)].reshape(3, 3); sz = m.geom_size[int(g)]
                nz = abs(float(grot[2, 2]))
                low_z = min(low_z, float(gpos[2] - (sz[0] * math.sqrt(max(0.0, 1.0 - nz * nz)) + sz[1] * nz)))
            if tot_f < 1.0 and low_z > 0.006:
                any_air = True; min_all_z_air = max(min_all_z_air, low_z)
        rmat = d.xmat[idx["base_id"]].reshape(3, 3)
        horiz = max(0.01, math.hypot(float(rmat[0, 0]), float(rmat[1, 0])))
        return dict(
            pitch_deg=math.degrees(max_pitch), roll_deg=math.degrees(max_roll), closure_mm=max_closure * 1000.0,
            roof_hits=roof_hits, self_hits=self_hits, gim_gnd_hits=gim_gnd_hits, face_force=face_force,
            airborne=any_air, air_clear_cm=min_all_z_air * 100.0, wheel_fz=wheel_fz, top_fz=top_fz,
            vx_b=float(d.qvel[0] * rmat[0, 0] + d.qvel[1] * rmat[1, 0]) / horiz,
            wz_b=float(d.qvel[5]), base_yaw=math.atan2(float(rmat[1, 0]), float(rmat[0, 0])), upright=float(rmat[2, 2]),
        )


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--e0", type=str, required=True)
    ap.add_argument("--stair", type=str, default=None)
    ap.add_argument("--jump", type=str, default=None)
    ap.add_argument("--suites", type=str, default="all")
    ap.add_argument("--dr-stress", action="store_true")
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args()

    plant_dir = find_plant_dir(BASE_ROOT / "plant/MOD4v4_20261204")
    runner = FullMeshR2SAcceptanceRunner(plant_dir, ROOT / "weights", args.e0, args.stair, args.jump, dr_stress=args.dr_stress)
    want = {"flat", "tunnel", "stair", "jump"} if args.suites == "all" else set(args.suites.split(","))
    report = dict(
        asset="MOD4v4_20261204_FULL_MESH_400HZ",
        mode="REAL_CAR_DR_STRESS" if args.dr_stress else "NOMINAL_CAD",
        checkpoints=dict(e0=args.e0, stair=args.stair, jump=args.jump),
    )
    if "flat" in want:
        report.update(runner.eval_flat_and_yaw())
    if "tunnel" in want:
        report.update(runner.eval_tunnel_and_ramp())
    if "stair" in want:
        st_rep = runner.eval_stairs()
        # Strict anti-cheat enforcement (Wave A2): self_hits > 0 MUST fail!
        for c in st_rep["cases"]:
            c["raw_passed"] = bool(c["passed"])
            c["passed"] = bool(c["passed"] and c.get("self_hits", 0) == 0)
        st_rep["raw_passed"] = sum(c["raw_passed"] for c in st_rep["cases"])
        st_rep["passed"] = sum(c["passed"] for c in st_rep["cases"])
        report["stairs"] = st_rep
    if "jump" in want:
        jp_rep = runner.eval_jumps()
        # Strict anti-cheat enforcement (Wave A2): self_hits > 0 MUST fail!
        for c in jp_rep["cases"]:
            c["raw_passed"] = bool(c["passed"])
            c["passed"] = bool(c["passed"] and c.get("self_hits", 0) == 0)
        jp_rep["raw_passed"] = sum(c["raw_passed"] for c in jp_rep["cases"])
        jp_rep["passed"] = sum(c["passed"] for c in jp_rep["cases"])
        report["jumps"] = jp_rep

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    summary = {}
    for k in ("flat_cruise", "yaw_and_spin", "tunnel_250mm", "stairs", "jumps"):
        if k in report:
            summary[k] = f"{report[k]['passed']}/{report[k]['total']}"
    if "ramp_17deg" in report:
        summary["ramp_17deg"] = "PASS" if report["ramp_17deg"]["passed"] else "FAIL"
    print(f"=== FULL-MESH ACCEPTANCE ({report['mode']}) ===", flush=True)
    print(json.dumps(summary, indent=2), flush=True)


if __name__ == "__main__":
    main()
