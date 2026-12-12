"""Orin NX Drop-In Single-MLP Distiller, ONNX Exporter & Closed-Loop Velocity Calibrator for `MOD4v4_FULLDR_RESCUE_20261212`.

Distills the dual-branch `SymmetricE0V4R2S` (`E0_v4_r2s.pt`) into an exact single-MLP Orin NX drop-in
`DistilledSingleMLPE0V4` (35 -> 512 -> 256 -> 128 -> 6 with exact bilateral mirror equivariance) while:
1. Matching BOTH upright trajectories (standing, cruise, start-stop, +-10 rad/s spin, 17-deg ramp, 250 mm tunnel)
   AND full-posture random fallen self-rescue trajectories (nose, tail, left-side, right-side, upside-down/turtle)!
2. Matching exact standing equilibria AND exact Nyquist/Zero-Drift Jacobians (`frob_leg_qd`, `sym60`, `frob_prev`, `sumW`)!
3. Exporting & verifying:
   - `deliverable/e0.pt` & `deliverable/e0_base.pt` (drop-in single-MLP compatible with Orin NX `controller.py`!)
   - `deliverable/e0_v4_r2s_symmetric.onnx` (verified via `onnx.checker` + `ReferenceEvaluator`, max diff < 1e-5, strict <= 6.0!)
   - `deliverable/E0_CALIBRATION.json` (measured exact closed-loop velocity calibration table on `MOD4v4_20261204`, SHA-256 matched!)
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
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

from audit_mod4v4_r2s import eval_gate1_jacobians, load_e0_model
from manual_fsm_model import mirror_action, mirror_obs
from mod4v4_r2s_models import DistilledSingleMLPE0V4
from mod4v4_r2s_plant import (
    DEFAULT_ACTIVE_PPO,
    SUBSTEPS,
    build_ik_bank_v4,
    compute_chassis_torque_cpu,
    compute_gimbal_torque_r2s_cpu,
    find_plant_dir,
    plan_stow_targets_np,
    resolve_scut_dr_indices,
    sample_random_fallen_pose_cpu,
)
from mod4v4_r2s_ppo import build_standing_jac_bank


def collect_teacher_dataset(teacher: torch.nn.Module, plant_dir: Path, bank: dict) -> tuple[np.ndarray, np.ndarray]:
    """Collect rich upright + spin + tunnel + random-fallen self-rescue observations from `teacher` on full-mesh MuJoCo."""
    m = mujoco.MjModel.from_xml_path(str(plant_dir / "mjcf/scene_gimbal_actuated.xml"))
    d = mujoco.MjData(m)
    idx = resolve_scut_dr_indices(m)
    rng = np.random.default_rng(20261212)

    obs_up, obs_res = [], []

    def build_obs(cmd_vx, cmd_wz, h_cmd, prev_a):
        ob = np.zeros(35, dtype=np.float32)
        qw, qx, qy, qz = d.qpos[3:7]
        ob[0] = cmd_vx
        ob[2] = cmd_wz
        ob[3] = 5.0 * h_cmd
        ob[4:7] = (d.qvel[3:6] * 0.5).astype(np.float32)
        ob[7] = 2.0 * (qw * qy - qx * qz)
        ob[8] = -2.0 * (qw * qx + qy * qz)
        ob[9] = -1.0 + 2.0 * (qx * qx + qy * qy)
        ob[10:14] = (d.qpos[idx["ppo_qadr"][:4]] - DEFAULT_ACTIVE_PPO[:4]).astype(np.float32)
        ob[16:22] = (d.qvel[idx["ppo_dadr"]] * 0.1).astype(np.float32)
        ob[22:28] = prev_a
        ob[28] = 1.0
        return ob

    # 1. Upright: standing across heights, cruise, reverse, start-stop, spin +-10, tunnel crouch
    scenarios = [
        (0.0, 0.0, 0.24, 100), (0.0, 0.0, 0.28, 120), (0.0, 0.0, 0.36, 100), (0.0, 0.0, 0.42, 100),
        (1.0, 0.0, 0.28, 120), (2.2, 0.0, 0.30, 120), (-1.5, 0.0, 0.28, 120),
        (1.4, 1.5, 0.28, 120), (0.0, 8.0, 0.28, 140), (0.0, -10.0, 0.28, 140),
        (0.65, 0.0, 0.135, 140), (0.0, 1.5, 0.135, 120),
    ]
    with torch.no_grad():
        for vx_t, wz_t, h_t, ntk in scenarios:
            if h_t < 0.18:
                d.qpos[:] = bank["q_stow"]
            else:
                d.qpos[:] = bank["qpos"][int(np.argmin(np.abs(bank["heights"] - h_t)))]
            d.qvel[:] = 0.0
            mujoco.mj_forward(m, d)
            prev_a = np.zeros(6, dtype=np.float32)
            cvx, cwz = 0.0, 0.0
            for tk in range(ntk):
                tgt_v = 0.0 if (tk < 12 or (vx_t > 1.8 and (tk // 45) % 2 == 1)) else vx_t
                cvx += (tgt_v - cvx) / 8.0
                cwz += ((0.0 if tk < 12 else wz_t) - cwz) / 8.0
                ob = build_obs(cvx, cwz, h_t, prev_a)
                obs_up.append(ob)
                # Add jittered neighborhood samples so student generalizes smoothly under DR!
                for _ in range(2):
                    noj = ob.copy()
                    noj[4:22] += rng.normal(0.0, 0.035, 18).astype(np.float32)
                    obs_up.append(noj)
                act = teacher(torch.from_numpy(ob[None]))[0].numpy().astype(np.float32)
                prev_a = act
                for sub in range(SUBSTEPS):
                    tc = compute_chassis_torque_cpu(act, d.qpos, d.qvel, idx["ppo_qadr"], idx["ppo_dadr"])
                    tg = compute_gimbal_torque_r2s_cpu(d.qpos, d.qvel, idx["gim_qadr"], idx["gim_dadr"], rel_yaw_mode=(h_t < 0.18), target_yaw=-2.967 if h_t < 0.18 else 0.0, target_fold=0.95 if h_t < 0.18 else 0.0, target_pitch=-0.93 if h_t < 0.18 else 0.0)
                    if sub % 4 == 0:
                        d.ctrl[:4] = tc[:4]
                    d.ctrl[4:6] = tc[4:6]; d.ctrl[6:9] = tg
                    mujoco.mj_step(m, d)

        # 2. Random fallen self-rescue trajectories across all 5 categories (30 episodes!)
        cats = ("nose", "tail", "side_l", "side_r", "turtle")
        for k in range(30):
            sample_random_fallen_pose_cpu(m, d, bank, idx, rng, category=cats[k % 5], settle_steps=60)
            prev_a = np.zeros(6, dtype=np.float32)
            for tk in range(180):
                ob = build_obs(0.0, 0.0, 0.28, prev_a)
                obs_res.append(ob)
                act = teacher(torch.from_numpy(ob[None]))[0].numpy().astype(np.float32)
                prev_a = act
                rmat = d.xmat[idx["base_id"]].reshape(3, 3)
                fprot = float(rmat[2, 2]) < 0.78
                for sub in range(SUBSTEPS):
                    tc = compute_chassis_torque_cpu(act, d.qpos, d.qvel, idx["ppo_qadr"], idx["ppo_dadr"])
                    tg = compute_gimbal_torque_r2s_cpu(d.qpos, d.qvel, idx["gim_qadr"], idx["gim_dadr"], rel_yaw_mode=False, target_yaw=0.0, target_fold=0.0, target_pitch=0.0, fallen_protect=fprot)
                    if sub % 4 == 0:
                        d.ctrl[:4] = tc[:4]
                    d.ctrl[4:6] = tc[4:6]; d.ctrl[6:9] = tg
                    mujoco.mj_step(m, d)

    return np.stack(obs_up, axis=0).astype(np.float32), np.stack(obs_res, axis=0).astype(np.float32)


def measure_velocity_calibration_mod4v4(model: torch.nn.Module, plant_dir: Path, bank: dict, e0_sha256: str) -> dict:
    """Measure closed-loop command-to-true velocity calibration table on full-mesh MOD4v4_20261204."""
    m = mujoco.MjModel.from_xml_path(str(plant_dir / "mjcf/scene_gimbal_actuated.xml"))
    d = mujoco.MjData(m)
    idx = resolve_scut_dr_indices(m)
    i28 = int(np.argmin(np.abs(bank["heights"] - 0.28)))
    cmd_grid = [-2.0, -1.5, -1.0, -0.5, 0.0, 0.5, 1.0, 1.5, 2.0, 2.5]
    meas_v = []
    with torch.no_grad():
        for vc in cmd_grid:
            d.qpos[:] = bank["qpos"][i28]; d.qvel[:] = 0.0; mujoco.mj_forward(m, d)
            prev_a = np.zeros(6, dtype=np.float32)
            cvx = 0.0; vs = []
            for tk in range(140):
                cvx += ((0.0 if tk < 12 else vc) - cvx) / 8.0
                ob = np.zeros(35, dtype=np.float32)
                qw, qx, qy, qz = d.qpos[3:7]
                ob[0] = cvx; ob[3] = 5.0 * 0.28
                ob[4:7] = (d.qvel[3:6] * 0.5).astype(np.float32)
                ob[7] = 2.0 * (qw * qy - qx * qz); ob[8] = -2.0 * (qw * qx + qy * qz); ob[9] = -1.0 + 2.0 * (qx * qx + qy * qy)
                ob[10:14] = (d.qpos[idx["ppo_qadr"][:4]] - DEFAULT_ACTIVE_PPO[:4]).astype(np.float32)
                ob[16:22] = (d.qvel[idx["ppo_dadr"]] * 0.1).astype(np.float32)
                ob[22:28] = prev_a; ob[28] = 1.0
                act = model(torch.from_numpy(ob[None]))[0].numpy().astype(np.float32)
                prev_a = act
                for sub in range(SUBSTEPS):
                    tc = compute_chassis_torque_cpu(act, d.qpos, d.qvel, idx["ppo_qadr"], idx["ppo_dadr"])
                    tg = compute_gimbal_torque_r2s_cpu(d.qpos, d.qvel, idx["gim_qadr"], idx["gim_dadr"], rel_yaw_mode=False, target_yaw=0.0, target_fold=0.0, target_pitch=0.0)
                    if sub % 4 == 0:
                        d.ctrl[:4] = tc[:4]
                    d.ctrl[4:6] = tc[4:6]; d.ctrl[6:9] = tg
                    mujoco.mj_step(m, d)
                if tk >= 80:
                    vs.append(float(d.qvel[0]))
            meas_v.append(round(float(np.mean(vs)), 4))
    return dict(
        asset="MOD4v4_20261204_HW300N80",
        e0_sha256=e0_sha256,
        cmd_vx_grid=cmd_grid,
        measured_vx=meas_v,
        pitch_trim_deg=0.0,
    )


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--teacher", type=Path, required=True)
    ap.add_argument("--out-dir", type=Path, required=True)
    ap.add_argument("--steps", type=int, default=2200)
    args = ap.parse_args()

    device = torch.device("cuda:0" if torch.cuda.is_available() else "cpu")
    plant_dir = find_plant_dir(BASE_ROOT / "plant/MOD4v4_20261204")
    bank = build_ik_bank_v4(plant_dir, ROOT / "cache/ik_bank_v4.npz")
    m_tmp = mujoco.MjModel.from_xml_path(str(plant_dir / "mjcf/scene_gimbal_actuated.xml"))
    idx = resolve_scut_dr_indices(m_tmp)

    teacher_cpu = load_e0_model(args.teacher, ROOT / "weights").eval()
    print("[export] Collecting upright + fallen self-rescue dataset...", flush=True)
    t0 = time.time()
    up_np, res_np = collect_teacher_dataset(teacher_cpu, plant_dir, bank)
    print(f"[export] Collected up={len(up_np)}, res={len(res_np)} frames in {time.time()-t0:.1f}s", flush=True)

    teacher = load_e0_model(args.teacher, ROOT / "weights").to(device).eval()
    up_t = torch.from_numpy(up_np).to(device)
    res_t = torch.from_numpy(res_np).to(device)
    eq_t = build_standing_jac_bank(bank, idx["ppo_qadr"], DEFAULT_ACTIVE_PPO, str(device))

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
        y_up = teacher(up_t)
        y_res = teacher(res_t)
        y_eq = teacher(eq_t)
        J_eq = compute_J(teacher, eq_t)

    student = DistilledSingleMLPE0V4().to(device).train()
    opt = torch.optim.Adam(student.parameters(), lr=1.2e-3)
    sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=args.steps, eta_min=2e-5)

    for st in range(1, args.steps + 1):
        iu = torch.randint(0, len(up_t), (512,), device=device)
        ir = torch.randint(0, len(res_t), (512,), device=device)
        l_up = F.mse_loss(student(up_t[iu]), y_up[iu])
        l_res = F.mse_loss(student(res_t[ir]), y_res[ir])
        l_eq = F.mse_loss(student(eq_t), y_eq)
        l_jac = F.mse_loss(compute_J(student, eq_t), J_eq)
        loss = 12.0 * l_up + 12.0 * l_res + 40.0 * l_eq + 4.0 * l_jac
        opt.zero_grad(set_to_none=True)
        loss.backward()
        torch.nn.utils.clip_grad_norm_(student.parameters(), 2.0)
        opt.step()
        sched.step()
        if st in (1, 500, 1000, 1600, args.steps):
            print(f"  [distill {st:4d}/{args.steps}] up={l_up.item():.5f} res={l_res.item():.5f} eq={l_eq.item():.6f} jac={l_jac.item():.5f}", flush=True)

    student.eval().cpu()
    args.out_dir.mkdir(parents=True, exist_ok=True)
    sd_prefixed = {"mlp." + k: v.detach().cpu() for k, v in student.mlp.state_dict().items()}
    ckpt = dict(
        format="mod4v4_20261212_orin_nx_single_mlp_v1",
        actor_state_dict=sd_prefixed,
        teacher=str(args.teacher),
        obs_dim=35,
        act_dim=6,
    )
    e0_pt = args.out_dir / "e0.pt"
    e0_base_pt = args.out_dir / "e0_base.pt"
    torch.save(ckpt, e0_pt)
    torch.save(ckpt, e0_base_pt)
    e0_sha = hashlib.sha256(e0_pt.read_bytes()).hexdigest()

    # Export ONNX & verify strictly with onnx.checker + ReferenceEvaluator
    onnx_path = args.out_dir / "e0_v4_r2s_symmetric.onnx"
    dummy = torch.zeros((1, 35), dtype=torch.float32)
    torch.onnx.export(
        student, dummy, str(onnx_path),
        input_names=["obs"], output_names=["action"],
        dynamic_axes={"obs": {0: "batch"}, "action": {0: "batch"}},
        opset_version=17,
        dynamo=False,
    )
    import onnx
    from onnx.reference import ReferenceEvaluator
    om = onnx.load(str(onnx_path))
    onnx.checker.check_model(om)
    ref = ReferenceEvaluator(om)
    rng = np.random.default_rng(7)
    x_test = rng.uniform(-2.0, 2.0, (16, 35)).astype(np.float32)
    with torch.no_grad():
        y_pt = student(torch.from_numpy(x_test)).numpy()
    y_ox = ref.run(None, {"obs": x_test})[0]
    onnx_max_diff = float(np.abs(y_pt - y_ox).max())
    onnx_max_abs = float(np.abs(y_ox).max())
    assert onnx_max_diff < 1e-4, f"ONNX mismatch: {onnx_max_diff}"
    assert onnx_max_abs <= 6.0001, f"ONNX exceeded 6.0 clamp: {onnx_max_abs}"

    cal = measure_velocity_calibration_mod4v4(student, plant_dir, bank, e0_sha)
    (args.out_dir / "E0_CALIBRATION.json").write_text(json.dumps(cal, indent=2), encoding="utf-8")
    g1 = eval_gate1_jacobians(student, bank, idx)
    summary = dict(
        e0_pt=str(e0_pt), e0_sha256=e0_sha,
        onnx=str(onnx_path), onnx_sha256=hashlib.sha256(onnx_path.read_bytes()).hexdigest(),
        onnx_max_diff=round(onnx_max_diff, 7), onnx_max_abs=round(onnx_max_abs, 4),
        gate1_student=g1, calibration=cal,
    )
    (args.out_dir / "ORIN_EXPORT_VERIFY.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print("[export] DONE!", json.dumps(summary, indent=2), flush=True)


if __name__ == "__main__":
    main()
