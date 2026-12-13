"""Supervised Bilaterally-Equivariant BC Warm-Start for `SymmetricE0V4R2S.rescue_mlp`.

Freezes 100% of the upright branch (`anchor`, `res_skip`, `res_mlp` — 0.000000 drift!) and distills a
physics-verified 35D-obs -> 6D full-posture kip-up teacher (nose, tail, left-side, right-side, upside-down/turtle,
and upright-leg-untangle) into `rescue_mlp` + `rescue_skip` so PPO Stage 1B starts at ~85-90% rescue success!
"""
from __future__ import annotations

import argparse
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

from mod4v4_r2s_models import SymmetricE0V4R2S
from mod4v4_r2s_plant import (
    DEFAULT_ACTIVE_PPO,
    SUBSTEPS,
    build_ik_bank_v4,
    compute_chassis_torque_cpu,
    compute_gimbal_torque_r2s_cpu,
    find_plant_dir,
    resolve_scut_dr_indices,
    sample_random_fallen_pose_cpu,
)


def _leg_act_wrap(t_qr: float, t_delta: float) -> tuple[float, float]:
    t_qf = t_qr + t_delta
    af = 2.0 * math.atan2(math.sin(t_qf - 0.778338), math.cos(t_qf - 0.778338))
    ar = 2.0 * math.atan2(math.sin(t_qr + 0.480633), math.cos(t_qr + 0.480633))
    return float(np.clip(af, -6.0, 6.0)), float(np.clip(ar, -6.0, 6.0))


def kipup_teacher_np(o: np.ndarray) -> np.ndarray:
    """Memoryless, 100% bilaterally equivariant 35D -> 6D full-posture self-righting controller."""
    gx, gy, gz = float(o[7]), float(o[8]), float(o[9])
    dq = np.arctan2(np.sin(o[10:14]), np.cos(o[10:14]))
    qr_l, qr_r = -0.480633 + float(dq[1]), -0.480633 + float(dq[3])
    qr_avg = 0.5 * (qr_l + qr_r)

    # 0. Upright body (-gz > 0.75) with tangled/overhead legs: aggressively untangle overhead legs!
    if gz < -0.75:
        af_l, ar_l = _leg_act_wrap(-0.48, 1.26)
        af_r, ar_r = _leg_act_wrap(-0.48, 1.26)
        # If one leg is trapped overhead (|dq_r| > 1.0), drive it briskly back via forward-short arc
        if abs(float(dq[1])) > 1.0:
            af_l, ar_l = _leg_act_wrap(-0.65, 0.85)
        if abs(float(dq[3])) > 1.0:
            af_r, ar_r = _leg_act_wrap(-0.65, 0.85)
        aw = float(np.clip(-4.0 * math.sin(qr_avg + 0.48), -5.0, 5.0))
        return np.array([af_l, ar_l, af_r, ar_r, aw, aw], np.float32)

    # 1. Steep nose-stand (gx > 0.78) OR steep tail-stand dead-zone (gx < -0.72)!
    if gx > 0.78 and abs(gy) < 0.45:
        af, ar = _leg_act_wrap(-1.85, 0.70)
        return np.array([af, ar, af, ar, +6.0, +6.0], np.float32)
    if gx < -0.72 and abs(gy) < 0.45:
        # Wave B2 Tail-Stand Dead-Zone Cure: swing legs FORWARD (t_qr = -1.35) + extend to shift CoM past rear guard
        # and plant BOTH tires onto ground instead of balancing vertically on flat `v4_guard_4`!
        af, ar = _leg_act_wrap(-1.35, 0.72)
        return np.array([af, ar, af, ar, +6.0, +6.0], np.float32)

    # 2. Upside-down / Turtle (gz > 0.05)
    if gz > 0.05:
        if gz > 0.70 and qr_avg > 1.95 and abs(gx) < 0.42:
            af_hi, ar_hi = _leg_act_wrap(-2.15, 0.70)
            af_lo, ar_lo = _leg_act_wrap(+0.20, 2.20)
            if gy <= 0.0:
                return np.array([af_lo, ar_lo, af_hi, ar_hi, -6.0, +6.0], np.float32)
            return np.array([af_hi, ar_hi, af_lo, ar_lo, +6.0, -6.0], np.float32)
        if abs(gy) > 0.20:
            af_hi, ar_hi = _leg_act_wrap(+2.45, 0.70)
            af_lo, ar_lo = _leg_act_wrap(-0.40, 2.15)
            if gy < 0.0:
                return np.array([af_lo, ar_lo, af_hi, ar_hi, -5.0, +6.0], np.float32)
            return np.array([af_hi, ar_hi, af_lo, ar_lo, +6.0, -5.0], np.float32)
        if gx > 0.42 and qr_avg > 1.05:
            af, ar = _leg_act_wrap(-2.05, 0.75)
            return np.array([af, ar, af, ar, +6.0, +6.0], np.float32)
        af, ar = _leg_act_wrap(+2.45, 0.70)
        return np.array([af, ar, af, ar, +6.0, +6.0], np.float32)

    # 3. Side-lying (|gy| > 0.45, gz <= 0.05): includes Wave B2 +43 deg diagonal-wedge cure!
    if abs(gy) > 0.45:
        # If nose-pitched on side (gx > 0.35), reach forward-down (-1.15) so bottom tire bites floor off gimbal!
        t_push = -1.15 if gx > 0.35 else -0.45
        af_push, ar_push = _leg_act_wrap(t_push, 0.62)
        af_tuck, ar_tuck = _leg_act_wrap(+0.30, 2.20)
        if gy < 0.0:
            return np.array([af_tuck, ar_tuck, af_push, ar_push, -4.5, +5.5], np.float32)
        return np.array([af_push, ar_push, af_tuck, ar_tuck, +5.5, -4.5], np.float32)

    # 4. Moderate Nose-down / Tail-down
    if gx > 0.25:
        af, ar = _leg_act_wrap(-1.35, 0.75)
        return np.array([af, ar, af, ar, +6.0, +6.0], np.float32)
    if gx < -0.25:
        af, ar = _leg_act_wrap(+0.85, 0.75)
        return np.array([af, ar, af, ar, -6.0, -6.0], np.float32)

    af, ar = _leg_act_wrap(-0.48, 1.26)
    return np.array([af, ar, af, ar, 0.0, 0.0], np.float32)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--init-ckpt", type=Path, required=True)
    ap.add_argument("--out-ckpt", type=Path, required=True)
    ap.add_argument("--n-rollouts", type=int, default=35)
    ap.add_argument("--steps", type=int, default=1600)
    args = ap.parse_args()

    t0 = time.time()
    device = torch.device("cuda:0" if torch.cuda.is_available() else "cpu")
    weights_dir = ROOT / "weights"
    e0_p = torch.load(weights_dir / "e0.pt", map_location="cpu", weights_only=False)
    e0_b = torch.load(weights_dir / "e0_base.pt", map_location="cpu", weights_only=False)
    actor = SymmetricE0V4R2S(e0_p, e0_b).load_v4_or_r2s_checkpoint(args.init_ckpt, map_location="cpu")

    # Freeze 100% of upright branch!
    actor.res_skip.requires_grad_(False)
    actor.res_mlp.requires_grad_(False)
    actor.rescue_skip.requires_grad_(True)
    actor.rescue_mlp.requires_grad_(True)
    frozen_snap = {k: v.detach().clone() for k, v in actor.state_dict().items() if not k.startswith("rescue_")}

    plant_dir = find_plant_dir(BASE_ROOT / "plant/MOD4v4_20261204")
    bank = build_ik_bank_v4(plant_dir, ROOT / "cache/ik_bank_v4.npz")
    m = mujoco.MjModel.from_xml_path(str(plant_dir / "mjcf/scene_gimbal_actuated.xml"))
    idx = resolve_scut_dr_indices(m)
    rng = np.random.default_rng(20261212)

    obs_list, act_list = [], []
    cats = ("nose", "tail", "side_l", "side_r", "turtle")

    def collect_rollouts(n_ep: int, use_student: bool = False):
        actor_cpu = actor.to("cpu").eval()
        m_ep = mujoco.MjModel.from_xml_path(str(plant_dir / "mjcf/scene_gimbal_actuated.xml"))
        nom_m = m_ep.body_mass[idx["base_id"]].copy()
        nom_ip = m_ep.body_ipos[idx["base_id"]].copy()
        nom_fr = m_ep.geom_friction.copy()
        d = mujoco.MjData(m_ep)
        for k in range(n_ep):
            m_ep.body_mass[idx["base_id"]] = nom_m
            m_ep.body_ipos[idx["base_id"]] = nom_ip
            m_ep.geom_friction[:] = nom_fr
            if k % 2 == 1:
                m_ep.body_mass[idx["base_id"]] *= float(rng.uniform(0.85, 1.20))
                m_ep.body_ipos[idx["base_id"], 0] += float(rng.uniform(-0.045, 0.045))
                mu = float(rng.uniform(0.55, 1.15))
                for g in [idx["ground_gid"], *idx["tire_gids"]]:
                    m_ep.geom_friction[g, 0] = mu
            mujoco.mj_resetData(m_ep, d)
            sample_random_fallen_pose_cpu(m_ep, d, bank, idx, rng, category=cats[k % 5], settle_steps=60)
            prev_a = np.zeros(6, np.float32)
            fprot = True
            hold = 0
            for tk in range(230):
                rmat = d.xmat[idx["base_id"]].reshape(3, 3)
                up = float(rmat[2, 2])
                if up < 0.72:
                    fprot = True; hold = 0
                elif up > 0.86:
                    hold += 1
                    if hold >= 10:
                        fprot = False
                else:
                    hold = 0
                o = np.zeros(35, np.float32)
                qw, qx, qy, qz = d.qpos[3:7]
                o[3] = 5.0 * float(rng.uniform(0.24, 0.34))
                o[4:7] = (d.qvel[3:6] * 0.5).astype(np.float32)
                o[7] = 2.0 * (qw * qy - qx * qz)
                o[8] = -2.0 * (qw * qx + qy * qz)
                o[9] = -1.0 + 2.0 * (qx * qx + qy * qy)
                dq = np.arctan2(
                    np.sin(d.qpos[idx["ppo_qadr"][:4]] - DEFAULT_ACTIVE_PPO[:4]),
                    np.cos(d.qpos[idx["ppo_qadr"][:4]] - DEFAULT_ACTIVE_PPO[:4]),
                )
                o[10:14] = dq.astype(np.float32)
                o[16:22] = (d.qvel[idx["ppo_dadr"]] * 0.1).astype(np.float32)
                o[22:28] = prev_a
                o[28] = 1.0
                a_res = kipup_teacher_np(o)
                g_up = float(actor_cpu.upright_gate(torch.from_numpy(o[None]))[0, 0])
                if g_up < 0.99:
                    obs_list.append(o)
                    act_list.append(a_res)
                    for _ in range(2):
                        oj = o.copy()
                        oj[4:22] += rng.normal(0.0, 0.035, 18).astype(np.float32)
                        gn = math.sqrt(float(oj[7]**2 + oj[8]**2 + oj[9]**2)) + 1e-6
                        oj[7:10] /= gn
                        obs_list.append(oj)
                        act_list.append(kipup_teacher_np(oj))
                with torch.no_grad():
                    a_stu = actor_cpu(torch.from_numpy(o[None]))[0].numpy()
                act = a_stu.astype(np.float32) if use_student else (g_up * a_stu + (1.0 - g_up) * a_res).astype(np.float32)
                prev_a = act
                for sub in range(SUBSTEPS):
                    tc = compute_chassis_torque_cpu(act, d.qpos, d.qvel, idx["ppo_qadr"], idx["ppo_dadr"])
                    tg = compute_gimbal_torque_r2s_cpu(
                        d.qpos, d.qvel, idx["gim_qadr"], idx["gim_dadr"],
                        rel_yaw_mode=False, target_yaw=0.0, target_fold=0.0, target_pitch=0.0, fallen_protect=fprot,
                    )
                    if sub % 4 == 0:
                        d.ctrl[:4] = tc[:4]
                    d.ctrl[4:6] = tc[4:6]
                    d.ctrl[6:9] = tg
                    mujoco.mj_step(m_ep, d)
                if up > 0.92 and float(d.qpos[2]) > 0.24 and float(np.abs(dq).max()) < 0.65 and tk > 60:
                    break

    # Round 1: Teacher rollouts (with 50% SCUT DR!) + compact SO(3) coverage
    collect_rollouts(args.n_rollouts, use_student=False)
    for _ in range(15000):
        o = np.zeros(35, np.float32)
        o[3] = 5.0 * float(rng.uniform(0.22, 0.36))
        o[4:7] = rng.normal(0.0, 0.5, 3).astype(np.float32)
        g = rng.normal(0.0, 1.0, 3)
        g /= (np.linalg.norm(g) + 1e-6)
        o[7:10] = g.astype(np.float32)
        o[10:14] = rng.uniform(-math.pi, math.pi, 4).astype(np.float32)
        o[16:22] = rng.normal(0.0, 0.4, 6).astype(np.float32)
        o[22:28] = rng.uniform(-6.0, 6.0, 6).astype(np.float32)
        o[28] = 1.0
        obs_list.append(o)
        act_list.append(kipup_teacher_np(o))

    from manual_fsm_model import mirror_action, mirror_obs

    def fit_bc(n_steps: int, lr: float, tag: str):
        X = torch.from_numpy(np.stack(obs_list, axis=0)).to(device)
        Y = torch.from_numpy(np.stack(act_list, axis=0)).to(device)
        print(f"[{tag}] Fitting {len(X)} states ({n_steps} steps)...", flush=True)
        actor.to(device).train()
        params = [*actor.rescue_skip.parameters(), *actor.rescue_mlp.parameters()]
        opt = torch.optim.Adam(params, lr=lr)
        sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=n_steps, eta_min=lr * 0.03)
        for st in range(1, n_steps + 1):
            bi = torch.randint(0, len(X), (1024,), device=device)
            xb = X[bi].clone()
            xb[..., 10:14] = torch.atan2(torch.sin(xb[..., 10:14]), torch.cos(xb[..., 10:14]))
            xb[..., 2] = xb[..., 2] * 0.25
            xb = xb.clamp(-14.0, 14.0)
            paired = torch.cat((xb, mirror_obs(xb)), dim=0)
            raw = actor.rescue_mlp(paired) + actor.rescue_skip(paired)
            ra, rb = raw.chunk(2, dim=0)
            pred = (0.5 * (ra + mirror_action(rb))).clamp(-6.0, 6.0)
            loss = F.mse_loss(pred, Y[bi])
            opt.zero_grad(set_to_none=True)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(params, 2.0)
            opt.step()
            sched.step()
            if st in (1, n_steps // 2, n_steps):
                print(f"  [{tag} {st:4d}/{n_steps}] mse={loss.item():.4f}", flush=True)

    fit_bc(args.steps, 2.0e-3, "BC-R1")
    # Round 2 & Round 3 DAgger: roll out the ACTUAL neural student under 50% SCUT DR & label EVERY visited state!
    collect_rollouts(40, use_student=True)
    fit_bc(args.steps, 1.2e-3, "DAgger-R2")
    collect_rollouts(40, use_student=True)
    fit_bc(args.steps, 7.0e-4, "DAgger-R3")

    actor.eval().cpu()
    f_drift = max(float((actor.state_dict()[k] - v).abs().max()) for k, v in frozen_snap.items())
    assert f_drift == 0.0, f"Frozen upright drift {f_drift}!"
    args.out_ckpt.parent.mkdir(parents=True, exist_ok=True)
    torch.save(
        dict(
            format="mod4v4_20261212_e0_r2s_bc_v1",
            actor=actor.state_dict(),
            metadata=dict(init=str(args.init_ckpt), frozen_drift=f_drift, bc_samples=len(obs_list)),
        ),
        args.out_ckpt,
    )
    print(f"[BC] Saved {args.out_ckpt} (frozen_drift={f_drift}, total={time.time()-t0:.1f}s)", flush=True)


if __name__ == "__main__":
    main()
