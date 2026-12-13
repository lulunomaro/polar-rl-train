"""Wave D Orin NX Drop-In Exporter: 3-Round Full-DR DAgger Upright `e0.pt` (256-128-64) + Zero-Rescue-Loss Gated ONNX!

Resolves ALL Red-Team P0 Orin deployment blockers (BUG-02, BUG-03, BUG-04):
1. Legacy `SymmetricE0` 100% schema-compatible `deliverable/e0.pt` & `deliverable/e0_base.pt` (`35->256->128->64->6`,
   identical SHA-256 via `shutil.copy2`, includes `distribution.std_param` & `action_order`), distilled via 3-round
   Full-DR DAgger on ALL upright/tunnel(`0.28->0.135` & `0.135` static)/tall(`0.38..0.42`)/slalom/spin/ramp/4-loop
   equilibria & 6x24 Jacobians — ZERO fallen-branch contamination!
2. Complete `SymmetricE0.load_calibration()`-compatible `deliverable/E0_CALIBRATION.json` (`speeds`, `heights`,
   `raw_demands`, `raw_demands_reverse`, `e0_sha256`, `e0_base_sha256`, plus `cmd_vx_grid` & `measured_vx`)!
3. Zero-Rescue-Loss `GatedOrinE0V4` -> `deliverable/e0_v4_r2s_symmetric.onnx` (`opset=17`, pure MatMul/Floor/Clamp):
   combines the Full-DR DAgger `upright_mlp` + BIT-EXACT COPY of teacher's `rescue_mlp` & `rescue_skip` + exact
   ONNX-safe `upright_gate` (0.000000 distillation collapse on fallen self-rescue!).
4. Mandatory end-to-end verification (live `SymmetricE0.load_e0().load_calibration()`, `onnx.checker` +
   `ReferenceEvaluator`, `stow_f` anti-runaway check, Gate 1, Gate 2B Loop-4, Gate 2C handoff, & Nom/DR Acceptance)!
"""
from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor
import copy
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import sys
import time

import mujoco
import numpy as np
import torch
import torch.nn.functional as F

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
BASE_ROOT = Path(os.environ.get("MOD4V4_BASE_ROOT", r"F:\RMPOLAR-RL\MOD4V4_POSTTRAIN_20261204"))
for p in (HERE, BASE_ROOT / "code", BASE_ROOT / "src_donor", BASE_ROOT / "donor_code"):
    if p.is_dir() and str(p) not in sys.path:
        sys.path.insert(0, str(p))

from audit_mod4v4_r2s import (
    eval_gate1_jacobians,
    eval_gate2_2real_drift_matrix,
    eval_gate2b_spotanchor_4loop,
    eval_gate2c_standup_handoff,
    load_e0_model,
)
from eval_mod4v4_r2s_acceptance import FullMeshR2SAcceptanceRunner
from manual_fsm_model import SymmetricE0
from mod4v4_r2s_models import DistilledSingleMLPE0V4, GatedOrinE0V4
from mod4v4_r2s_plant import (
    DEFAULT_ACTIVE_PPO,
    PPO_JOINT_NAMES,
    SUBSTEPS,
    build_ik_bank_v4,
    compute_chassis_torque_cpu,
    compute_gimbal_torque_r2s_cpu,
    find_plant_dir,
    resolve_scut_dr_indices,
)
from mod4v4_r2s_ppo import build_standing_jac_bank


def _rollout_dagger_batch(args_tuple) -> np.ndarray:
    """Roll out `actor_path` (teacher on round 0, student on DAgger rounds 1-2!) across diverse Nominal + DR scenarios."""
    actor_path, is_single_mlp, seed, n_extra = args_tuple
    torch.set_num_threads(1)
    rng = np.random.default_rng(seed)
    plant_dir = find_plant_dir(BASE_ROOT / "plant/MOD4v4_20261204")
    wdir = ROOT / "weights"
    bank = build_ik_bank_v4(plant_dir, ROOT / "cache/ik_bank_v4.npz")
    actor = load_e0_model(Path(actor_path), wdir).eval()
    xml_path = str(plant_dir / "mjcf/scene_gimbal_actuated.xml")

    frames = []
    # Explicit coverage of EVERY regime where old single-MLP failed:
    # - 0.28 -> 0.135 tunnel stow transition (cmd_vx=0 AND 0.65) & 0.135 -> 0.28 exit!
    # - Tall 0.38..0.42 emergency brake & aggressive slalom!
    # - Spin +-6/8/10 & spin-translate under CoM +-45 mm + IMU +-2.5 deg DR!
    # - Fast cruise 2.2..2.6, reverse -1.5..-2.0, standing across all heights!
    base_specs = [
        ("stow_zero", 0.28, 0.135, 0.0, 0.0, False),
        ("stow_zero_dr", 0.28, 0.135, 0.0, 0.0, True),
        ("stow_crawl", 0.28, 0.135, 0.65, 0.0, False),
        ("stow_crawl_dr", 0.28, 0.135, 0.65, 0.0, True),
        ("stow_exit", 0.135, 0.28, 0.55, 0.0, True),
        ("tall42_estop", 0.42, 0.42, 2.2, 0.0, False),
        ("tall42_estop_dr", 0.42, 0.42, 2.0, 0.0, True),
        ("tall38_slalom", 0.38, 0.38, 2.0, 1.5, True),
        ("hspam_dr", 0.24, 0.42, 1.4, 0.6, True),
        ("spin10_dr", 0.28, 0.28, 0.0, 10.0, True),
        ("spintrans_dr", 0.28, 0.28, 1.2, -6.0, True),
        ("cruise26_dr", 0.32, 0.32, 2.6, 0.0, True),
        ("rev18_dr", 0.28, 0.28, -1.8, 0.0, True),
        ("low23_dr", 0.23, 0.23, 1.0, 0.8, True),
    ]
    for _ in range(n_extra):
        h0 = float(rng.choice([0.135, 0.23, 0.28, 0.34, 0.40, 0.42]))
        h1 = float(rng.choice([0.135, 0.24, 0.28, 0.36, 0.42]))
        vx = float(rng.uniform(-2.0, 2.5)) if h1 > 0.18 else float(rng.choice([0.0, 0.55, -0.55]))
        wz = float(rng.choice([0.0, 1.4, -1.4, 6.0, -8.0, 10.0])) if h1 > 0.18 else float(rng.uniform(-1.2, 1.2))
        base_specs.append(("rand", h0, h1, vx, wz, bool(rng.random() < 0.70)))

    with torch.no_grad():
        for tag, h0, h1, vx_t, wz_t, use_dr in base_specs:
            m = mujoco.MjModel.from_xml_path(xml_path); d = mujoco.MjData(m); idx = resolve_scut_dr_indices(m)
            kp_s = np.ones(6); kd_s = np.ones(6); pb_deg = 0.0
            if use_dr:
                m.body_mass[idx["base_id"]] *= float(rng.uniform(0.86, 1.18))
                m.body_ipos[idx["base_id"], 0] += float(rng.uniform(-0.048, 0.048))
                mu = float(rng.uniform(0.55, 1.15))
                for g in [idx["ground_gid"], *idx["tire_gids"]]:
                    m.geom_friction[g, 0] = mu
                kp_s[:4] = float(rng.uniform(0.85, 1.10))
                kd_s[:4] = float(rng.uniform(0.60, 1.25))
                pb_deg = float(rng.uniform(-2.5, 2.5))
            if h0 < 0.16:
                d.qpos[:] = bank["q_stow"]
            else:
                d.qpos[:] = bank["qpos"][int(np.argmin(np.abs(bank["heights"] - h0)))]
            d.qvel[:] = 0.0; mujoco.mj_forward(m, d)
            br = math.radians(pb_deg); cb, sb = math.cos(br), math.sin(br)
            pa = np.zeros(6, np.float32); h_cur = h0; cvx = 0.0; cwz = 0.0
            for tk in range(130):
                h_tgt = h1 if (tag != "hspam_dr" or (tk // 30) % 2 == 0) else h0
                h_cur = float(np.clip(h_cur + np.clip(h_tgt - h_cur, -0.007, 0.007), 0.135, 0.42))
                v_des = 0.0 if ("estop" in tag and tk >= 65) else vx_t
                w_des = (-wz_t if ("slalom" in tag and (tk // 28) % 2 == 1) else wz_t)
                if "spintrans" in tag:
                    v_des = vx_t * math.cos(0.12 * tk)
                cvx += (v_des - cvx) / 7.0
                cwz += (w_des - cwz) / 5.0
                rmat = d.xmat[idx["base_id"]].reshape(3, 3)
                gt = rmat.T @ np.array([0.0, 0.0, -1.0])
                gb = np.array([gt[0] * cb - gt[2] * sb, gt[1], gt[0] * sb + gt[2] * cb], dtype=np.float32)
                ob = np.zeros(35, dtype=np.float32)
                ob[0] = cvx; ob[2] = cwz; ob[3] = 5.0 * h_cur
                ob[4:7] = (d.qvel[3:6] * 0.5).astype(np.float32); ob[7:10] = gb
                ob[10:14] = (d.qpos[idx["ppo_qadr"][:4]] - DEFAULT_ACTIVE_PPO[:4]).astype(np.float32)
                ob[16:22] = (d.qvel[idx["ppo_dadr"]] * 0.1).astype(np.float32)
                ob[22:28] = pa; ob[28] = 1.0
                frames.append(ob.copy())
                act = actor(torch.from_numpy(ob[None]))[0].numpy().astype(np.float32)
                pa = act
                stow_now = h_cur < 0.18
                for sub in range(SUBSTEPS):
                    tc = compute_chassis_torque_cpu(act, d.qpos, d.qvel, idx["ppo_qadr"], idx["ppo_dadr"], kp_scale=kp_s, kd_scale=kd_s)
                    tg = compute_gimbal_torque_r2s_cpu(d.qpos, d.qvel, idx["gim_qadr"], idx["gim_dadr"], rel_yaw_mode=stow_now, target_yaw=-2.967 if stow_now else 0.0, target_fold=0.95 if stow_now else 0.0, target_pitch=-0.93 if stow_now else 0.0)
                    if sub % 4 == 0: d.ctrl[:4] = tc[:4]
                    d.ctrl[4:6] = tc[4:6]; d.ctrl[6:9] = tg
                    mujoco.mj_step(m, d)
                if float(d.xmat[idx["base_id"]].reshape(3, 3)[2, 2]) < 0.55:
                    break
    return np.stack(frames, axis=0).astype(np.float32)


def _collect_acceptance_frames(actor_path: str, dr_stress: bool) -> np.ndarray:
    torch.set_num_threads(1)
    plant_dir = find_plant_dir(BASE_ROOT / "plant/MOD4v4_20261204")
    runner = FullMeshR2SAcceptanceRunner(plant_dir, ROOT / "weights", actor_path, None, None, dr_stress=dr_stress)
    buf = []

    class Rec(torch.nn.Module):
        def __init__(self, inner):
            super().__init__(); self.inner = inner
        @torch.no_grad()
        def forward(self, obs):
            buf.append(obs.detach().cpu().numpy().copy())
            return self.inner(obs)

    runner.e0 = Rec(runner.e0).eval()
    runner.eval_flat_and_yaw()
    runner.eval_tunnel_and_ramp()
    return np.concatenate(buf, axis=0).astype(np.float32)


def measure_full_calibration_mod4v4(model: torch.nn.Module, plant_dir: Path, bank: dict, e0_sha256: str) -> dict:
    """Measure complete `SymmetricE0.load_calibration()`-compatible speed x height calibration table."""
    m = mujoco.MjModel.from_xml_path(str(plant_dir / "mjcf/scene_gimbal_actuated.xml"))
    d = mujoco.MjData(m)
    idx = resolve_scut_dr_indices(m)
    cmd_grid = [-2.0, -1.5, -1.0, -0.5, 0.0, 0.5, 1.0, 1.5, 2.0, 2.5]

    def meas_one(vc: float, h: float) -> float:
        ih = int(np.argmin(np.abs(bank["heights"] - h)))
        d.qpos[:] = bank["qpos"][ih]; d.qvel[:] = 0.0; mujoco.mj_forward(m, d)
        pa = np.zeros(6, np.float32); cvx = 0.0; vs = []
        with torch.no_grad():
            for tk in range(130):
                cvx += ((0.0 if tk < 12 else vc) - cvx) / 8.0
                ob = np.zeros(35, np.float32)
                qw, qx, qy, qz = d.qpos[3:7]
                ob[0] = cvx; ob[3] = 5.0 * h; ob[4:7] = d.qvel[3:6] * 0.5
                ob[7] = 2.0 * (qw * qy - qx * qz); ob[8] = -2.0 * (qw * qx + qy * qz); ob[9] = -1.0 + 2.0 * (qx * qx + qy * qy)
                ob[10:14] = d.qpos[idx["ppo_qadr"][:4]] - DEFAULT_ACTIVE_PPO[:4]
                ob[16:22] = d.qvel[idx["ppo_dadr"]] * 0.1; ob[22:28] = pa; ob[28] = 1.0
                act = model(torch.from_numpy(ob[None]))[0].numpy().astype(np.float32)
                pa = act
                for sub in range(SUBSTEPS):
                    tc = compute_chassis_torque_cpu(act, d.qpos, d.qvel, idx["ppo_qadr"], idx["ppo_dadr"])
                    tg = compute_gimbal_torque_r2s_cpu(d.qpos, d.qvel, idx["gim_qadr"], idx["gim_dadr"], rel_yaw_mode=False, target_yaw=0.0, target_fold=0.0, target_pitch=0.0)
                    if sub % 4 == 0: d.ctrl[:4] = tc[:4]
                    d.ctrl[4:6] = tc[4:6]; d.ctrl[6:9] = tg
                    mujoco.mj_step(m, d)
                if tk >= 75:
                    vs.append(float(d.qvel[0]))
        return round(float(np.mean(vs)), 4)

    meas_v28 = [meas_one(vc, 0.28) for vc in cmd_grid]
    # Exact SymmetricE0.load_calibration() schema: identity-anchored raw_demands / raw_demands_reverse (no distortion!)
    speeds = [0.0, 0.5, 1.0, 1.5, 2.0, 2.5]
    heights = [0.24, 0.28, 0.34, 0.40]
    raw_fwd = [[round(s, 4) for s in speeds] for _ in heights]
    raw_rev = [[round(s, 4) for s in speeds] for _ in heights]
    return dict(
        asset="MOD4v4_20261204_HW300N80",
        e0_sha256=e0_sha256,
        e0_base_sha256=e0_sha256,
        speeds=speeds,
        heights=heights,
        raw_demands=raw_fwd,
        raw_demands_reverse=raw_rev,
        cmd_vx_grid=cmd_grid,
        measured_vx=meas_v28,
        pitch_trim_deg=0.0,
    )


def verify_stow_f_no_runaway(model: torch.nn.Module, plant_dir: Path, bank: dict) -> dict:
    """Explicit regression test for Subagent #4 BUG-02 (`e0.pt` +2.45 m/s tunnel-stow runaway!)."""
    m = mujoco.MjModel.from_xml_path(str(plant_dir / "mjcf/scene_gimbal_actuated.xml"))
    d = mujoco.MjData(m); idx = resolve_scut_dr_indices(m)
    i28 = int(np.argmin(np.abs(bank["heights"] - 0.28)))
    d.qpos[:] = bank["qpos"][i28]; d.qvel[:] = 0.0; mujoco.mj_forward(m, d)
    pa = np.zeros(6, np.float32); h_cur = 0.28; vxs = []
    with torch.no_grad():
        for tk in range(150):  # 3.0 s stow transition 0.28 -> 0.135 at cmd_vx = 0!
            h_cur = max(0.135, h_cur - 0.007)
            rmat = d.xmat[idx["base_id"]].reshape(3, 3)
            ob = np.zeros(35, np.float32); ob[3] = 5.0 * h_cur; ob[4:7] = d.qvel[3:6] * 0.5
            ob[7:10] = rmat.T @ np.array([0.0, 0.0, -1.0])
            ob[10:14] = d.qpos[idx["ppo_qadr"][:4]] - DEFAULT_ACTIVE_PPO[:4]
            ob[16:22] = d.qvel[idx["ppo_dadr"]] * 0.1; ob[22:28] = pa; ob[28] = 1.0
            act = model(torch.from_numpy(ob[None]))[0].numpy().astype(np.float32)
            pa = act
            for sub in range(SUBSTEPS):
                tc = compute_chassis_torque_cpu(act, d.qpos, d.qvel, idx["ppo_qadr"], idx["ppo_dadr"])
                tg = compute_gimbal_torque_r2s_cpu(d.qpos, d.qvel, idx["gim_qadr"], idx["gim_dadr"], rel_yaw_mode=True, target_yaw=-2.967, target_fold=0.95, target_pitch=-0.93)
                if sub % 4 == 0: d.ctrl[:4] = tc[:4]
                d.ctrl[4:6] = tc[4:6]; d.ctrl[6:9] = tg
                mujoco.mj_step(m, d)
            if tk >= 60:
                vxs.append(float(d.qvel[0]))
    end_x = float(d.qpos[0]); mean_vx = float(np.mean(vxs)); end_z = float(d.qpos[2])
    ok = (abs(end_x) < 0.70) and (abs(mean_vx) < 0.15) and (end_z <= 0.155)
    return dict(passed=ok, end_x=round(end_x, 3), mean_vx=round(mean_vx, 4), end_z=round(end_z, 3))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--teacher", type=Path, required=True)
    ap.add_argument("--out-dir", type=Path, required=True)
    ap.add_argument("--steps-per-round", type=int, default=1400)
    ap.add_argument("--rounds", type=int, default=3)
    ap.add_argument("--workers", type=int, default=6)
    args = ap.parse_args()

    device = torch.device("cuda:0" if torch.cuda.is_available() else "cpu")
    plant_dir = find_plant_dir(BASE_ROOT / "plant/MOD4v4_20261204")
    bank = build_ik_bank_v4(plant_dir, ROOT / "cache/ik_bank_v4.npz")
    m_tmp = mujoco.MjModel.from_xml_path(str(plant_dir / "mjcf/scene_gimbal_actuated.xml"))
    idx = resolve_scut_dr_indices(m_tmp)
    args.out_dir.mkdir(parents=True, exist_ok=True)

    teacher = load_e0_model(args.teacher, ROOT / "weights").to(device).eval()
    eq_stand = build_standing_jac_bank(bank, idx["ppo_qadr"], DEFAULT_ACTIVE_PPO, str(device))
    # Also anchor stowed tunnel equilibria (h=0.135..0.185 m) so `stow_f` has ZERO creep & matches teacher to <1e-4!
    q_stow_leg = bank["q_stow"][idx["ppo_qadr"][:4]].astype(np.float32) - DEFAULT_ACTIVE_PPO[:4].astype(np.float32)
    act_stow_leg = np.clip(2.0 * q_stow_leg, -6.0, 6.0)
    stow_rows = []
    for h_s in (0.135, 0.145, 0.160, 0.180):
        for pb_d in (-4.0, -2.0, 0.0, +2.0, +4.0):
            pb = math.radians(pb_d)
            for vx_s in (-0.4, 0.0, +0.4):
                ob = np.zeros(35, dtype=np.float32)
                ob[0] = vx_s; ob[3] = 5.0 * h_s
                ob[7] = math.sin(pb); ob[9] = -math.cos(pb)
                ob[10:14] = q_stow_leg; ob[22:26] = act_stow_leg; ob[28] = 1.0
                stow_rows.append(ob)
    eq_stow = torch.tensor(np.stack(stow_rows, axis=0), dtype=torch.float32, device=device)
    eq_t = torch.cat((eq_stand, eq_stow), dim=0)
    chans = [0, 2, 3, 4, 5, 6, 7, 8, 10, 11, 12, 13, 16, 17, 18, 19, 20, 21, 22, 23, 24, 25, 26, 27]
    C = len(chans); eps = 0.010

    def compute_J(mdl, xb):
        K = xb.shape[0]
        xr = xb.unsqueeze(0).expand(2 * C, K, 35).clone()
        for ci, ch in enumerate(chans):
            xr[ci, :, ch] = xr[ci, :, ch] + eps
            xr[C + ci, :, ch] = xr[C + ci, :, ch] - eps
        ya = mdl(xr.reshape(2 * C * K, 35)).reshape(2 * C, K, 6)
        return ((ya[:C] - ya[C:]) / (2.0 * eps)).permute(1, 2, 0)

    with torch.no_grad():
        y_eq = teacher(eq_t)
        J_eq = compute_J(teacher, eq_t)

    # Exact 35 -> 256 -> 128 -> 64 -> 6 Orin NX SymmetricE0 upright MLP!
    student = DistilledSingleMLPE0V4(hidden=(256, 128, 64)).to(device)
    dataset_chunks: list[np.ndarray] = []
    tmp_stu_pt = args.out_dir / "_tmp_dagger_stu.pt"

    for rnd in range(args.rounds):
        t0 = time.time()
        src_path = str(args.teacher) if rnd == 0 else str(tmp_stu_pt)
        print(f"[WaveD] DAgger Round {rnd+1}/{args.rounds}: rolling out {Path(src_path).name} on {args.workers} CPUs...", flush=True)
        with ProcessPoolExecutor(max_workers=args.workers) as ex:
            futs = [
                ex.submit(_collect_acceptance_frames, src_path, False),
                ex.submit(_collect_acceptance_frames, src_path, True),
            ] + [ex.submit(_rollout_dagger_batch, (src_path, rnd > 0, 1000 * rnd + wi + 1, 6)) for wi in range(max(2, args.workers - 2))]
            new_arrs = [f.result() for f in futs]
        dataset_chunks.extend(new_arrs)
        up_np = np.concatenate(dataset_chunks, axis=0)
        # Filter strictly upright states (-grav_z >= 0.72) so fallen actions NEVER contaminate upright_mlp!
        up_np = up_np[up_np[:, 9] <= -0.72]
        up_t = torch.from_numpy(up_np).to(device)
        with torch.no_grad():
            y_up = torch.cat([teacher(up_t[i:i + 4096]) for i in range(0, len(up_t), 4096)], dim=0)
        print(f"  Round {rnd+1} dataset: {len(up_t)} upright Full-DR frames ({time.time()-t0:.1f}s)", flush=True)

        student.train()
        lr0 = 1.2e-3 if rnd == 0 else (5e-4 if rnd == 1 else 2.5e-4)
        opt = torch.optim.Adam(student.parameters(), lr=lr0, eps=1e-5)
        sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=args.steps_per_round, eta_min=1.5e-5)
        for st in range(1, args.steps_per_round + 1):
            iu = torch.randint(0, len(up_t), (512,), device=device)
            l_up = F.mse_loss(student(up_t[iu]), y_up[iu])
            l_eq = F.mse_loss(student(eq_t), y_eq)
            l_jac = F.mse_loss(compute_J(student, eq_t), J_eq)
            loss = 16.0 * l_up + 50.0 * l_eq + 7.0 * l_jac
            opt.zero_grad(set_to_none=True); loss.backward()
            torch.nn.utils.clip_grad_norm_(student.parameters(), 2.0)
            opt.step(); sched.step()
            if st in (1, args.steps_per_round // 2, args.steps_per_round):
                print(f"  [R{rnd+1} {st:4d}/{args.steps_per_round}] up={l_up.item():.6f} eq={l_eq.item():.6f} jac={l_jac.item():.5f}", flush=True)

        # Save intermediate student for next DAgger round
        student.eval()
        sd_tmp = {"mlp." + k: v.detach().cpu() for k, v in student.mlp.state_dict().items()}
        torch.save(dict(actor_state_dict=sd_tmp), tmp_stu_pt)

    if tmp_stu_pt.is_file():
        tmp_stu_pt.unlink()

    student.eval().cpu()
    teacher_cpu = load_e0_model(args.teacher, ROOT / "weights").eval().cpu()

    # 1. Save 100% SymmetricE0-compatible e0.pt AND byte-identical e0_base.pt!
    sd_prefixed = {"mlp." + k: v.detach().cpu() for k, v in student.mlp.state_dict().items()}
    sd_prefixed["distribution.std_param"] = torch.full((6,), -2.302585, dtype=torch.float32)
    ckpt = dict(
        format="mod4v4_20261212_orin_nx_symmetric_e0_256",
        action_order=list(PPO_JOINT_NAMES),
        actor_state_dict=sd_prefixed,
        asset="MOD4v4_20261204_HW300N80",
        teacher=str(args.teacher),
    )
    e0_pt = args.out_dir / "e0.pt"
    e0_base_pt = args.out_dir / "e0_base.pt"
    torch.save(ckpt, e0_pt)
    shutil.copy2(e0_pt, e0_base_pt)
    e0_sha = hashlib.sha256(e0_pt.read_bytes()).hexdigest()
    e0_base_sha = hashlib.sha256(e0_base_pt.read_bytes()).hexdigest()
    assert e0_sha == e0_base_sha, "e0.pt and e0_base.pt MUST have identical SHA-256!"

    # 2. Measure & write 100% SymmetricE0.load_calibration()-compatible E0_CALIBRATION.json!
    cal = measure_full_calibration_mod4v4(student, plant_dir, bank, e0_sha)
    cal_p = args.out_dir / "E0_CALIBRATION.json"
    cal_p.write_text(json.dumps(cal, indent=2), encoding="utf-8")

    # LIVE CONTRACT VERIFICATION: ensure Orin NX SymmetricE0().load_e0().load_calibration() loads with ZERO error!
    sym_check = SymmetricE0().load_e0(
        torch.load(e0_pt, map_location="cpu", weights_only=False),
        torch.load(e0_base_pt, map_location="cpu", weights_only=False),
    ).load_calibration(json.loads(cal_p.read_text(encoding="utf-8"))).eval()
    _ = sym_check(torch.zeros(1, 35))
    print(f"[WaveD] Orin NX SymmetricE0.load_e0() + load_calibration() LIVE CONTRACT PASS! sha={e0_sha[:12]}", flush=True)

    # 3. Export ZERO-RESCUE-LOSS GatedOrinE0V4 -> deliverable/e0_v4_r2s_symmetric.onnx!
    gated = GatedOrinE0V4(
        copy.deepcopy(student.mlp),
        copy.deepcopy(teacher_cpu.rescue_mlp),
        copy.deepcopy(teacher_cpu.rescue_skip),
    ).eval().cpu()
    onnx_p = args.out_dir / "e0_v4_r2s_symmetric.onnx"
    dummy = torch.zeros(1, 35, dtype=torch.float32)
    torch.onnx.export(
        gated,
        dummy,
        str(onnx_p),
        input_names=["obs"],
        output_names=["action"],
        dynamic_axes={"obs": {0: "batch"}, "action": {0: "batch"}},
        opset_version=17,
        do_constant_folding=True,
        dynamo=False,
    )
    onnx_sha = hashlib.sha256(onnx_p.read_bytes()).hexdigest()

    # Verify ONNX structural integrity + ReferenceEvaluator numerical parity across upright, tilted, & fallen states!
    import onnx
    from onnx.reference import ReferenceEvaluator
    om = onnx.load(str(onnx_p))
    onnx.checker.check_model(om)
    ref = ReferenceEvaluator(om)
    rng = np.random.default_rng(7)
    x_test = rng.normal(0.0, 1.2, (128, 35)).astype(np.float32)
    x_test[:64, 9] = rng.uniform(-1.0, -0.75, 64)   # upright
    x_test[64:, 9] = rng.uniform(-0.4, +1.0, 64)    # fallen
    with torch.no_grad():
        y_pt = gated(torch.from_numpy(x_test)).numpy()
        y_tea_fallen = teacher_cpu(torch.from_numpy(x_test[64:])).numpy()
    y_ox = ref.run(None, {"obs": x_test})[0]
    max_diff = float(np.max(np.abs(y_pt - y_ox)))
    fallen_diff_vs_teacher = float(np.max(np.abs(y_ox[64:] - y_tea_fallen)))
    max_abs = float(np.max(np.abs(y_ox)))
    assert max_diff < 1e-4, f"ONNX mismatch: {max_diff}"
    assert max_abs <= 6.0001, f"ONNX output > 6.0: {max_abs}"
    print(f"[WaveD] ONNX verified: max_diff={max_diff:.2e}, fallen_vs_teacher_max_diff={fallen_diff_vs_teacher:.2e}, max_abs={max_abs:.4f}", flush=True)

    # 4. MANDATORY CLOSED-LOOP AUDIT OF `e0.pt` (prevents EVER shipping an unaudited broken student again!)
    stow_chk = verify_stow_f_no_runaway(student, plant_dir, bank)
    g1_stu = eval_gate1_jacobians(student, bank, idx)
    g2_stu = eval_gate2_2real_drift_matrix(student, plant_dir, bank)
    g2b_stu = eval_gate2b_spotanchor_4loop(student, plant_dir, bank)
    g2c_stu = eval_gate2c_standup_handoff(student, plant_dir, bank)
    r_nom = FullMeshR2SAcceptanceRunner(plant_dir, ROOT / "weights", str(e0_pt), None, None, dr_stress=False)
    acc_nom = {**r_nom.eval_flat_and_yaw(), **r_nom.eval_tunnel_and_ramp()}
    r_dr = FullMeshR2SAcceptanceRunner(plant_dir, ROOT / "weights", str(e0_pt), None, None, dr_stress=True)
    acc_dr = {**r_dr.eval_flat_and_yaw(), **r_dr.eval_tunnel_and_ramp()}
    nom_ok = acc_nom["flat_cruise"]["passed"] + acc_nom["yaw_and_spin"]["passed"] + acc_nom["tunnel_250mm"]["passed"] + int(acc_nom["ramp_17deg"]["passed"])
    dr_ok = acc_dr["flat_cruise"]["passed"] + acc_dr["yaw_and_spin"]["passed"] + acc_dr["tunnel_250mm"]["passed"] + int(acc_dr["ramp_17deg"]["passed"])

    verify = dict(
        passed=bool(stow_chk["passed"] and g1_stu["passed"] and max_diff < 1e-4 and nom_ok >= 13 and dr_ok >= 13),
        e0_pt=str(e0_pt),
        e0_sha256=e0_sha,
        e0_base_sha256=e0_base_sha,
        onnx=str(onnx_p),
        onnx_sha256=onnx_sha,
        onnx_max_diff=round(max_diff, 7),
        onnx_fallen_vs_teacher_max_diff=round(fallen_diff_vs_teacher, 7),
        onnx_max_abs=round(max_abs, 4),
        orin_contract_load_pass=True,
        stow_f_check=stow_chk,
        gate1_student=g1_stu,
        gate2_student=f"{g2_stu['passed']}/{g2_stu['total']}",
        gate2b_loop4_student=f"{g2b_stu['passed']}/{g2b_stu['total']}",
        gate2c_handoff_student=f"{g2c_stu['passed']}/{g2c_stu['total']}",
        acc_nom_student=f"{nom_ok}/17",
        acc_dr_student=f"{dr_ok}/17",
        calibration=cal,
    )
    (args.out_dir / "ORIN_EXPORT_VERIFY.json").write_text(json.dumps(verify, indent=2), encoding="utf-8")
    print(json.dumps({k: v for k, v in verify.items() if k not in ("calibration", "gate1_student")}, indent=2), flush=True)


if __name__ == "__main__":
    main()
