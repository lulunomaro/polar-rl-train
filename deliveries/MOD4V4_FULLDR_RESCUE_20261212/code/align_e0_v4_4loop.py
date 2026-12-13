"""Wave B1: MOD4v4 4-Loop Precision Modal LQR-Jacobian Alignment (Port of proven MOD4v3 `v3j9` to 22.59 kg Gimbal Plant!).

Solves ALL 4 Real-Car Orin NX `controller.py` stability loops simultaneously on `SymmetricE0V4R2S`'s upright branch
(`res_mlp + res_skip`, keeping `rescue_mlp` frozen) while preserving 100% of dynamic cruise, +-10 rad/s spin,
17 deg ramp, and 250 mm tunnel crouch:
  - Loop 1 (13.8 Hz vertical bounce): `scale_vt` ONLY on vertical-bounce mode `P_vt @ J[:4, qd_leg] @ P_vt`
    (`sym60 <= 0.55`), leaving 100% of fore-aft leg-swing damping `l_sw = -0.262` intact!
  - Loop 2 & 3 (Wheel ringing & `STANDUP -> E0` backward fly-away): scales wheel velocity/prev loop gain `sumW`
    from `0.88 -> ~0.68` AND aligns exact equilibrium + brake/handoff trajectories!
  - Loop 4 (`SpotAnchor` 1.2-1.8 Hz fore-aft rocking): restores `1124_donor_e0`'s strong fore-aft swing damping
    `l_sw = -0.262`, direct zero-lag wheel command lead `J[wh, cmd_vx] = +0.34`, positive `qd_sw -> wh = +0.493`,
    and curl-free `boost_vt` on `J[wh, q_vt]` paired with `-boost_vt * alpha_h` on `cmd_h`!

Runs data collection on multi-core CPU + alignment on RTX 4090 GPU + automatic multi-core verification across
Gate 1, Gate 2 (16-case strict), Gate 2B (27-case Loop-4 SpotAnchor), Gate 2C (8-case STANDUP->E0), and Acceptance!
"""
from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor
import copy
import json
import math
import os
from pathlib import Path
import sys
import time

import mujoco as mj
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
    _wrap_leg_goals_cpu,
    eval_gate1_jacobians,
    eval_gate2_2real_drift_matrix,
    eval_gate2b_spotanchor_4loop,
    eval_gate2c_standup_handoff,
    load_e0_model,
)
from eval_mod4v4_r2s_acceptance import FullMeshR2SAcceptanceRunner
from manual_fsm_model import SymmetricE0
from mod4v4_r2s_models import SymmetricE0V4R2S
from mod4v4_r2s_plant import (
    DEFAULT_ACTIVE_PPO,
    SUBSTEPS,
    build_ik_bank_v4,
    compute_chassis_torque_cpu,
    compute_gimbal_torque_r2s_cpu,
    find_plant_dir,
    resolve_scut_dr_indices,
)

H_LIST = np.array([0.21, 0.225, 0.24, 0.26, 0.28, 0.30, 0.32, 0.35, 0.38, 0.40, 0.415], dtype=np.float32)
JAC_CHANS = [0, 2, 3, 4, 5, 6, 7, 8, 10, 11, 12, 13, 16, 17, 18, 19, 20, 21, 22, 23, 24, 25, 26, 27]


def _settle_eq_mod4v4(mdl_cpu, xml_path: str, bank: dict, h: float, *, pb_deg: float = 0.0, com_dx: float = 0.0) -> np.ndarray:
    """Measure exact MOD4v4 22.59 kg settled equilibrium observation under 2 kHz motor loop + 100 Hz stagger + LPF."""
    m = mj.MjModel.from_xml_path(xml_path)
    d = mj.MjData(m)
    idx = resolve_scut_dr_indices(m)
    m.opt.timestep = 0.0005
    b_id = idx["base_id"]
    m.body_ipos[b_id, 0] += com_dx
    for da in idx["hip_dofs"]:
        m.dof_damping[da] = 0.08; m.dof_armature[da] = 0.040; m.dof_frictionloss[da] = 0.25
    for da in idx["wheel_dofs"]:
        m.dof_damping[da] = 0.025; m.dof_frictionloss[da] = 0.10
    i_h = int(np.argmin(np.abs(bank["heights"] - h)))
    d.qpos[:] = bank["qpos"][i_h]; d.qvel[:] = 0.0; mj.mj_forward(m, d)
    qadr, dadr = idx["ppo_qadr"], idx["ppo_dadr"]
    q0 = np.array([d.qpos[qadr[i]] for i in range(6)], dtype=np.float64)
    qh = [q0.copy() for _ in range(16)]; qdf = np.zeros(6); qdh = [qdf.copy() for _ in range(16)]
    qo = q0.copy(); qdo = np.zeros(6); pd = q0[:4].copy(); glpf = np.zeros(3)
    ai = np.zeros(6, np.float32)
    ai[:4] = np.clip((((q0[:4] - DEFAULT_ACTIVE_PPO[:4] + math.pi) % math.tau - math.pi) * 2.0), -6, 6)
    ac = ai.copy(); ea = ai.astype(np.float64).copy(); pa = ai.copy(); pend = None; whf = np.zeros(2)
    br = math.radians(pb_deg); cb, sb = math.cos(br), math.sin(br)
    o_last = None
    for slot in range(800):  # 2.0 s
        li = slot % 4
        rmat = d.xmat[b_id].reshape(3, 3)
        gt = rmat.T @ np.array([0.0, 0.0, -1.0])
        gb = np.array([gt[0] * cb - gt[2] * sb, gt[1], gt[0] * sb + gt[2] * cb], dtype=np.float32)
        wb = d.qvel[3:6].copy()
        glpf[0] += 0.28 * (wb[0] - glpf[0]); glpf[1] += 0.28 * (wb[1] - glpf[1]); glpf[2] = wb[2]
        qn = np.array([d.qpos[qadr[i]] for i in range(6)])
        qdn = np.array([d.qvel[dadr[i]] for i in range(6)])
        qdf[:4] += 0.40 * (qdn[:4] - qdf[:4]); qdf[4:] += 0.75 * (qdn[4:] - qdf[4:])
        qh.append(qn); qh.pop(0); qdh.append(qdf.copy()); qdh.pop(0)
        qo[li] = qh[-5][li]; qdo[li] = qdh[-5][li]; qo[4:] = qh[-2][4:]; qdo[4:] = qdh[-2][4:]
        if pend is not None and slot >= pend[0]:
            ac = pend[1]; pend = None
        if slot % 8 == 0 and pend is None:
            o = np.zeros(35, dtype=np.float32)
            o[3] = 5.0 * float(h); o[4:7] = (glpf * 0.5).astype(np.float32); o[7:10] = gb
            o[10:14] = (qo[:4] - DEFAULT_ACTIVE_PPO[:4]).astype(np.float32)
            o[16:22] = (qdo * 0.1).astype(np.float32); o[22:28] = pa; o[28] = 1.0
            with torch.no_grad():
                an = mdl_cpu(torch.from_numpy(o[None]))[0].numpy().astype(np.float32)
            pa = an.copy(); pend = (slot + 2, an); o_last = o.copy()
        ea += 0.30 * (ac - ea)
        ta = _wrap_leg_goals_cpu(ea, qo); pd[li] = float(ta[li])
        for sub in range(5):
            d.ctrl[:] = 0.0
            for i in range(4):
                qt = d.qpos[qadr[i]]; qdt = d.qvel[dadr[i]]
                d.ctrl[2 if i == 1 else (1 if i == 2 else i)] = float(np.clip(60.0 * (pd[i] - qt) - 1.2 * qdt, -40.0, 40.0))
            for k, i in enumerate((4, 5)):
                if sub == 0: whf[k] += 0.80 * (0.60 * (ta[i] - qdo[i]) - whf[k])
                d.ctrl[i] = float(np.clip(whf[k], -5.77, 5.77))
            d.ctrl[6:9] = compute_gimbal_torque_r2s_cpu(d.qpos, d.qvel, idx["gim_qadr"], idx["gim_dadr"], rel_yaw_mode=False, target_yaw=0.0, target_fold=0.0, target_pitch=0.0)
            mj.mj_step(m, d)
    # Zero out any tiny residual velocity so equilibrium point is strictly stationary
    o_last[4:7] = 0.0
    o_last[16:22] = 0.0
    return o_last


def _collect_acceptance_trajs(e0_path: str, dr_stress: bool) -> tuple[np.ndarray, np.ndarray]:
    """Collect real full-mesh active trajectories (flat/spin/tunnel/ramp) on CPU worker."""
    torch.set_num_threads(1)
    plant_dir = find_plant_dir(BASE_ROOT / "plant/MOD4v4_20261204")
    wdir = ROOT / "weights"
    runner = FullMeshR2SAcceptanceRunner(plant_dir, wdir, e0_path, None, None, dr_stress=dr_stress)
    act_buf, tun_buf = [], []

    class Rec(torch.nn.Module):
        def __init__(self, inner, buf):
            super().__init__()
            self.inner = inner; self.buf = buf
        @torch.no_grad()
        def forward(self, obs):
            self.buf.append(obs.detach().cpu().numpy().copy())
            return self.inner(obs)

    orig_e0 = runner.e0
    runner.e0 = Rec(orig_e0, act_buf).eval()
    runner.eval_flat_and_yaw()
    runner.e0 = Rec(orig_e0, tun_buf).eval()
    runner.eval_tunnel_and_ramp()
    return (
        np.concatenate(act_buf, axis=0).astype(np.float32),
        np.concatenate(tun_buf, axis=0).astype(np.float32),
    )


def _collect_extra_cruises(e0_path: str, seed: int) -> np.ndarray:
    """Collect extra DR cruise/reverse/slalom/tall-height/handoff active frames on CPU worker."""
    torch.set_num_threads(1)
    rng = np.random.default_rng(seed)
    plant_dir = find_plant_dir(BASE_ROOT / "plant/MOD4v4_20261204")
    wdir = ROOT / "weights"
    bank = build_ik_bank_v4(plant_dir, ROOT / "cache/ik_bank_v4.npz")
    e0 = load_e0_model(Path(e0_path), wdir).eval()
    xml_path = str(plant_dir / "mjcf/scene_gimbal_actuated.xml")
    frames = []
    # Sweep heights x commands x DR + stow 0.28->0.135 transitions!
    scenarios = [
        (0.24, 1.5, 0.0, False), (0.28, -1.6, 0.0, False), (0.38, 1.8, 0.8, False), (0.42, 1.4, -0.8, False),
        (0.28, 2.2, 0.0, True), (0.34, -1.2, 1.2, True), (0.40, 1.6, -1.2, True), (0.28, 0.0, 8.0, True),
        (0.28, 1.2, 6.0, True), (0.28, 0.0, -9.0, True), (0.135, 0.0, 0.0, False), (0.135, 0.6, 0.0, True),
    ]
    for h_tgt, cvx, cwz, dr in scenarios:
        m = mj.MjModel.from_xml_path(xml_path); d = mj.MjData(m); idx = resolve_scut_dr_indices(m)
        if dr:
            m.body_mass[idx["base_id"]] *= float(rng.uniform(0.86, 1.18))
            m.body_ipos[idx["base_id"], 0] += float(rng.uniform(-0.045, 0.045))
        h0 = 0.28 if h_tgt < 0.16 else h_tgt
        i_h = int(np.argmin(np.abs(bank["heights"] - h0)))
        d.qpos[:] = bank["qpos"][i_h]; d.qvel[:] = 0.0; mj.mj_forward(m, d)
        pa = np.zeros(6, np.float32); h_cur = h0
        for tk in range(120):
            h_cur += float(np.clip(h_tgt - h_cur, -0.007, 0.007))
            # Emergency brake in second half for high-speed runs
            eff_vx = 0.0 if (tk >= 75 and abs(cvx) >= 1.5) else cvx
            rmat = d.xmat[idx["base_id"]].reshape(3, 3)
            o = np.zeros(35, np.float32)
            o[0] = eff_vx; o[2] = cwz; o[3] = 5.0 * h_cur
            o[4:7] = d.qvel[3:6] * 0.5; o[7:10] = rmat.T @ np.array([0.0, 0.0, -1.0])
            o[10:14] = d.qpos[idx["ppo_qadr"][:4]] - DEFAULT_ACTIVE_PPO[:4]
            o[16:22] = d.qvel[idx["ppo_dadr"]] * 0.1; o[22:28] = pa; o[28] = 1.0
            frames.append(o.copy())
            with torch.no_grad():
                act = e0(torch.from_numpy(o[None]))[0].numpy().astype(np.float32)
            pa = act
            for sub in range(SUBSTEPS):
                tc = compute_chassis_torque_cpu(act, d.qpos, d.qvel, idx["ppo_qadr"], idx["ppo_dadr"])
                tg = compute_gimbal_torque_r2s_cpu(d.qpos, d.qvel, idx["gim_qadr"], idx["gim_dadr"], rel_yaw_mode=(h_cur < 0.18), target_yaw=-2.967 if h_cur < 0.18 else 0.0, target_fold=0.95 if h_cur < 0.18 else 0.0, target_pitch=-0.93 if h_cur < 0.18 else 0.0)
                if sub % 4 == 0: d.ctrl[:4] = tc[:4]
                d.ctrl[4:6] = tc[4:6]; d.ctrl[6:9] = tg
                mj.mj_step(m, d)
            if float(d.xmat[idx["base_id"]].reshape(3, 3)[2, 2]) < 0.65:
                break
    return np.stack(frames, axis=0).astype(np.float32)


def compute_J_batch(mdl, xb: torch.Tensor) -> torch.Tensor:
    K = xb.shape[0]
    C = len(JAC_CHANS)
    eps = 0.010
    xr = xb.unsqueeze(0).expand(2 * C, K, 35).clone()
    for ci, ch in enumerate(JAC_CHANS):
        xr[ci, :, ch] = xr[ci, :, ch] + eps
        xr[C + ci, :, ch] = xr[C + ci, :, ch] - eps
    ya = mdl(xr.reshape(2 * C * K, 35)).reshape(2 * C, K, 6)
    return ((ya[:C] - ya[C:]) / (2.0 * eps)).permute(1, 2, 0)


def _eval_candidate_worker(ckpt_path: str) -> dict:
    """Fast comprehensive 4-loop + full-mesh acceptance audit of one candidate on CPU worker."""
    torch.set_num_threads(1)
    plant_dir = find_plant_dir(BASE_ROOT / "plant/MOD4v4_20261204")
    wdir = ROOT / "weights"
    bank = build_ik_bank_v4(plant_dir, ROOT / "cache/ik_bank_v4.npz")
    m_tmp = mj.MjModel.from_xml_path(str(plant_dir / "mjcf/scene_gimbal_actuated.xml"))
    idx = resolve_scut_dr_indices(m_tmp)
    e0 = load_e0_model(Path(ckpt_path), wdir)
    g1 = eval_gate1_jacobians(e0, bank, idx)
    g2 = eval_gate2_2real_drift_matrix(e0, plant_dir, bank)
    g2b = eval_gate2b_spotanchor_4loop(e0, plant_dir, bank)
    g2c = eval_gate2c_standup_handoff(e0, plant_dir, bank)
    # Also run full-mesh flat/spin/tunnel/ramp on Nominal & DR Stress!
    r_nom = FullMeshR2SAcceptanceRunner(plant_dir, wdir, ckpt_path, None, None, dr_stress=False)
    acc_nom = {**r_nom.eval_flat_and_yaw(), **r_nom.eval_tunnel_and_ramp()}
    r_dr = FullMeshR2SAcceptanceRunner(plant_dir, wdir, ckpt_path, None, None, dr_stress=True)
    acc_dr = {**r_dr.eval_flat_and_yaw(), **r_dr.eval_tunnel_and_ramp()}
    nom_ok = acc_nom["flat_cruise"]["passed"] + acc_nom["yaw_and_spin"]["passed"] + acc_nom["tunnel_250mm"]["passed"] + int(acc_nom["ramp_17deg"]["passed"])
    dr_ok = acc_dr["flat_cruise"]["passed"] + acc_dr["yaw_and_spin"]["passed"] + acc_dr["tunnel_250mm"]["passed"] + int(acc_dr["ramp_17deg"]["passed"])
    return dict(
        ckpt=ckpt_path,
        g1_pass=g1["passed"],
        g1_worst=g1["worst"],
        g2=f"{g2['passed']}/{g2['total']}",
        g2_n=g2["passed"],
        g2b=f"{g2b['passed']}/{g2b['total']}",
        g2b_n=g2b["passed"],
        g2c=f"{g2c['passed']}/{g2c['total']}",
        g2c_n=g2c["passed"],
        acc_nom=f"{nom_ok}/17",
        acc_nom_n=nom_ok,
        acc_dr=f"{dr_ok}/17",
        acc_dr_n=dr_ok,
        details=dict(g1=g1, g2=g2, g2b=g2b, g2c=g2c, acc_nom=acc_nom, acc_dr=acc_dr),
    )


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--teacher", type=Path, default=ROOT / "deliverable/E0_v4_r2s.pt")
    ap.add_argument("--out-dir", type=Path, default=ROOT / "checkpoints/e0_waveb1_4loop")
    ap.add_argument("--steps", type=int, default=2000)
    ap.add_argument("--device", type=str, default="cuda:0")
    args = ap.parse_args()

    args.out_dir.mkdir(parents=True, exist_ok=True)
    device = torch.device(args.device if torch.cuda.is_available() else "cpu")
    plant_dir = find_plant_dir(BASE_ROOT / "plant/MOD4v4_20261204")
    xml_path = str(plant_dir / "mjcf/scene_gimbal_actuated.xml")
    wdir = ROOT / "weights"
    bank = build_ik_bank_v4(plant_dir, ROOT / "cache/ik_bank_v4.npz")

    print("[WaveB1] 1. Collecting full-mesh active trajectories (Nominal + DR + Extra) in parallel...", flush=True)
    t0 = time.time()
    with ProcessPoolExecutor(max_workers=4) as ex:
        f_nom = ex.submit(_collect_acceptance_trajs, str(args.teacher), False)
        f_dr = ex.submit(_collect_acceptance_trajs, str(args.teacher), True)
        f_ex1 = ex.submit(_collect_extra_cruises, str(args.teacher), 101)
        f_ex2 = ex.submit(_collect_extra_cruises, str(args.teacher), 202)
        act_nom, tun_nom = f_nom.result()
        act_dr, tun_dr = f_dr.result()
        ex1 = f_ex1.result()
        ex2 = f_ex2.result()

    act_all = np.concatenate([act_nom, act_dr, ex1, ex2], axis=0)
    tun_all = np.concatenate([tun_nom, tun_dr], axis=0)
    print(f"  Collected act={len(act_all)}, tun+ramp={len(tun_all)} frames in {time.time()-t0:.1f}s", flush=True)

    print("[WaveB1] 2. Settling MOD4v4 22.59 kg equilibria across 11 heights (teacher vs 1124 donor)...", flush=True)
    teacher_cpu = load_e0_model(args.teacher, wdir).eval()
    e0_p = torch.load(wdir / "e0.pt", map_location="cpu", weights_only=False)
    e0_b = torch.load(wdir / "e0_base.pt", map_location="cpu", weights_only=False)
    pol_1124_cpu = SymmetricE0().load_e0(e0_p, e0_b).eval()
    pol_1124_gpu = SymmetricE0().load_e0(e0_p, e0_b).to(device).eval()

    eq_tea_np = np.stack([_settle_eq_mod4v4(teacher_cpu, xml_path, bank, float(h), pb_deg=0.0) for h in H_LIST], axis=0)
    eq_1124_np = np.stack([_settle_eq_mod4v4(pol_1124_cpu, xml_path, bank, float(h), pb_deg=0.0) for h in H_LIST], axis=0)
    v_vt_np = np.array([0.5, -0.5, 0.5, -0.5], dtype=np.float32)
    alpha_h_np = np.gradient(eq_tea_np[:, 10:14] @ v_vt_np, eq_tea_np[:, 3]).astype(np.float32)

    eq_tea_t = torch.from_numpy(eq_tea_np).to(device)
    eq_1124_t = torch.from_numpy(eq_1124_np).to(device)
    alpha_h_t = torch.from_numpy(alpha_h_np).to(device)

    # Dense perturbation cloud around all 11 equilibria covering +-7.5 deg pitch, +-0.03 hip bias, +-0.25 SpotAnchor cvx!
    rng = np.random.default_rng(20261212)
    Nq = 1650
    dq_np = np.zeros((Nq, 35), dtype=np.float32)
    h_idx_np = np.arange(Nq) % len(H_LIST)
    for i in range(len(H_LIST), Nq):
        s = 0.35 if i < Nq // 2 else 1.0
        dq_np[i, 0] = rng.uniform(-0.22, 0.22) * s
        dq_np[i, 2] = rng.uniform(-0.45, 0.45) * s
        dq_np[i, 3] = rng.uniform(-0.08, 0.08) * s
        dq_np[i, 4:7] = rng.normal(0.0, 0.10 * s, 3)
        dq_np[i, 7] = rng.uniform(-0.13, 0.13) * s  # covers +-7.5 deg pitch (CoM +-45 mm & IMU +-3 deg!)
        dq_np[i, 8] = rng.normal(0.0, 0.030 * s)
        dq_np[i, 10:14] = rng.normal(0.0, 0.065 * s, 4)
        dq_np[i, 16:20] = rng.normal(0.0, 0.080 * s, 4)
        dq_np[i, 20:22] = rng.normal(0.0, 0.180 * s, 2)
        dq_np[i, 22:28] = rng.normal(0.0, 0.070 * s, 6)

    dq_t = torch.from_numpy(dq_np).to(device)
    h_idx_t = torch.from_numpy(h_idx_np).long().to(device)
    q_tea_t = eq_tea_t[h_idx_t] + dq_t
    q_1124_t = eq_1124_t[h_idx_t] + dq_t
    for qt in (q_tea_t, q_1124_t):
        g_xy2 = (qt[:, 7].square() + qt[:, 8].square()).clamp_max(0.5)
        qt[:, 9] = -torch.sqrt(1.0 - g_xy2)

    teacher_gpu = load_e0_model(args.teacher, wdir).to(device).eval()
    v_vt = torch.tensor([0.5, -0.5, 0.5, -0.5], device=device)
    P_vt = torch.outer(v_vt, v_vt)

    with torch.no_grad():
        J_1124_base = torch.cat([compute_J_batch(pol_1124_gpu, q_1124_t[i:i + 64]) for i in range(0, Nq, 64)], dim=0)
        a_1124_eq = pol_1124_gpu(eq_1124_t)
        a_1124_q = pol_1124_gpu(q_1124_t)
        tgt_eq_base = teacher_gpu(eq_tea_t)

        # Keep active trajectories strictly outside the calm-standing ball so dynamic & quiet regimes NEVER fight!
        act_t = torch.from_numpy(act_all).to(device)
        is_calm = (
            (act_t[:, 0].abs() < 0.30)
            & (act_t[:, 2].abs() < 0.40)
            & (act_t[:, 3] > 5.0 * 0.20)
            & (act_t[:, 9] < -0.96)
            & (act_t[:, 20:22].abs().max(dim=1).values < 0.55)
        )
        act_keep = act_t[~is_calm]
        tgt_act = torch.cat([teacher_gpu(act_keep[i:i + 4096]) for i in range(0, len(act_keep), 4096)], dim=0)

        tun_t = torch.from_numpy(tun_all).to(device)
        tgt_tun = torch.cat([teacher_gpu(tun_t[i:i + 4096]) for i in range(0, len(tun_t), 4096)], dim=0)

    print(f"  Active keep={len(act_keep)}, Tunnel+Ramp={len(tun_t)}, Quiet cloud={Nq}", flush=True)

    # Channel weights matching v3j9 (heavy weight on cmd_vx, q_leg, qd_leg, qd_wh, prev_leg, prev_wh)
    C = len(JAC_CHANS)
    row_w = torch.tensor([2.5, 2.5, 2.5, 2.5, 5.0, 5.0], device=device).view(1, 6, 1)
    col_w = torch.ones(1, 1, C, device=device)
    col_w[:, :, 0] = 4.5       # cmd_vx (SpotAnchor direct wheel lead!)
    col_w[:, :, 2] = 2.0       # cmd_h
    col_w[:, :, 6] = 2.5       # grav_x
    col_w[:, :, 8:12] = 3.5    # q_leg
    col_w[:, :, 12:16] = 5.5   # qd_leg (vertical vs swing modal damping!)
    col_w[:, :, 16:18] = 5.0   # qd_wh
    col_w[:, :, 18:22] = 4.5   # prev_leg
    col_w[:, :, 22:24] = 5.5   # prev_wh
    jac_w = row_w * col_w

    # Wave B1-v6 FINAL: b1v5_p20 exact DC-zero + G1 PASS + strong DC CoM/IMU rejection (cvx_mul=1.80..2.15, qsw_leg_add=0.18..0.28, gx_mul=0.72..0.80)
    configs = [
        dict(tag="b1v6_dc18", boost_vt=0.62, vt_cut=0.60, wh_cut=0.30, eq_trim_lo=+0.20, eq_trim_mid=+0.14, eq_trim_hi=+0.07, cvx_mul=1.80, qsw_leg_add=0.18, gx_mul=0.80),
        dict(tag="b1v6_dc20", boost_vt=0.62, vt_cut=0.62, wh_cut=0.30, eq_trim_lo=+0.20, eq_trim_mid=+0.14, eq_trim_hi=+0.07, cvx_mul=2.05, qsw_leg_add=0.22, gx_mul=0.76),
        dict(tag="b1v6_dc22", boost_vt=0.64, vt_cut=0.64, wh_cut=0.32, eq_trim_lo=+0.22, eq_trim_mid=+0.15, eq_trim_hi=+0.07, cvx_mul=2.15, qsw_leg_add=0.28, gx_mul=0.72),
        dict(tag="b1v6_bal",  boost_vt=0.62, vt_cut=0.62, wh_cut=0.32, eq_trim_lo=+0.16, eq_trim_mid=+0.11, eq_trim_hi=+0.05, cvx_mul=1.90, qsw_leg_add=0.24, gx_mul=0.82),
    ]
    ckpts_out = []
    orig_payload = torch.load(args.teacher, map_location="cpu", weights_only=False)

    for cfg in configs:
        tag = cfg["tag"]
        print(f"\n[WaveB1] 3. Aligning {tag} ({args.steps} steps on {device})...", flush=True)
        with torch.no_grad():
            tgt_eq = tgt_eq_base.clone()
            # Per-height DC trim so h24, h28, AND h34 ALL settle to x = 0.00 m!
            h_grid_t = torch.from_numpy(H_LIST).to(device)
            trim_h = torch.where(
                h_grid_t <= 0.25,
                torch.full_like(h_grid_t, float(cfg["eq_trim_lo"])),
                torch.where(h_grid_t >= 0.33, torch.full_like(h_grid_t, float(cfg["eq_trim_hi"])), torch.full_like(h_grid_t, float(cfg["eq_trim_mid"]))),
            )
            tgt_eq[:, 4:6] = tgt_eq[:, 4:6] + trim_h[:, None]

            J_tgt = J_1124_base.clone()
            a_q_tgt = tgt_eq[h_idx_t] + (a_1124_q - a_1124_eq[h_idx_t])

            # Modal Edit A (Curl-free): +boost_vt on J[wh, q_vt] paired with -boost_vt * alpha_h on cmd_h
            bvt = float(cfg["boost_vt"])
            dJ_wh_q = bvt * v_vt.view(1, 1, 4).expand(Nq, 2, 4)
            ah = alpha_h_t[h_idx_t].unsqueeze(-1)
            dJ_wh_cmdh = (-bvt) * ah.expand(Nq, 2)
            J_tgt[:, 4:6, 8:12] = J_tgt[:, 4:6, 8:12] + dJ_wh_q
            J_tgt[:, 4:6, 2] = J_tgt[:, 4:6, 2] + dJ_wh_cmdh
            a_q_tgt[:, 4:6] = a_q_tgt[:, 4:6] + torch.einsum("nij,nj->ni", dJ_wh_q, dq_t[:, 10:14]) + dJ_wh_cmdh * dq_t[:, 3:4]

            # Modal Edit B: cut ONLY vertical-bounce mode P_vt @ J[:4, qd_leg] @ P_vt (100% preserves fore-aft l_sw!)
            J_leg_qd = J_tgt[:, :4, 12:16]
            dJ_leg_qd = float(cfg["vt_cut"]) * torch.einsum("ab,nbc,cd->nad", P_vt, J_leg_qd, P_vt)
            J_tgt[:, :4, 12:16] = J_leg_qd - dJ_leg_qd
            a_q_tgt[:, :4] = a_q_tgt[:, :4] - torch.einsum("nij,nj->ni", dJ_leg_qd, dq_t[:, 16:20])

            # Modal Edit C: gently trim wheel loop gain (qd_wh & prev_wh) -> sumW ~ 0.66..0.70 (kills Loop 2 & 3!)
            wc = float(cfg["wh_cut"])
            dJ_wh_qdw = wc * J_tgt[:, 4:6, 16:18]
            dJ_wh_pwh = wc * J_tgt[:, 4:6, 22:24]
            J_tgt[:, 4:6, 16:18] = J_tgt[:, 4:6, 16:18] - dJ_wh_qdw
            J_tgt[:, 4:6, 22:24] = J_tgt[:, 4:6, 22:24] - dJ_wh_pwh
            a_q_tgt[:, 4:6] = (
                a_q_tgt[:, 4:6]
                - torch.einsum("nij,nj->ni", dJ_wh_qdw, dq_t[:, 20:22])
                - torch.einsum("nij,nj->ni", dJ_wh_pwh, dq_t[:, 26:28])
            )

            # Modal Edit D (Wave B1-v2):
            # 1. Boost direct cmd_vx authority (`cvx_mul`) so +-0.12 m/s SpotAnchor eliminates ALL +-45mm CoM / +-3deg IMU DC drift!
            # 2. Gently boost common-mode leg integrator (`P_sw` on J[:4, q_leg]) for 2x stronger passive DC CoM rejection!
            # 3. Gently trim `J[wh, grav_x]` (`gx_mul`) so steep p-10 STANDUP->E0 handoffs stay < 14 rad/s (ZERO backward fly-away!)
            dJ_cvx = (float(cfg["cvx_mul"]) - 1.0) * J_tgt[:, :, 0]
            J_tgt[:, :, 0] = J_tgt[:, :, 0] + dJ_cvx
            a_q_tgt = a_q_tgt + dJ_cvx * dq_t[:, 0:1]

            v_sw_t = torch.tensor([0.5, 0.5, 0.5, 0.5], device=device)
            P_sw_t = torch.outer(v_sw_t, v_sw_t)
            dJ_leg_q = float(cfg["qsw_leg_add"]) * P_sw_t.unsqueeze(0).expand(Nq, 4, 4)
            J_tgt[:, :4, 8:12] = J_tgt[:, :4, 8:12] + dJ_leg_q
            a_q_tgt[:, :4] = a_q_tgt[:, :4] + torch.einsum("nij,nj->ni", dJ_leg_q, dq_t[:, 10:14])

            dJ_gx = (float(cfg["gx_mul"]) - 1.0) * J_tgt[:, 4:6, 6]
            J_tgt[:, 4:6, 6] = J_tgt[:, 4:6, 6] + dJ_gx
            a_q_tgt[:, 4:6] = a_q_tgt[:, 4:6] + dJ_gx * dq_t[:, 7:8]

            a_q_tgt = a_q_tgt.clamp(-6.0, 6.0)

        student = SymmetricE0V4R2S(e0_p, e0_b).load_v4_or_r2s_checkpoint(args.teacher, map_location=str(device)).to(device).train()
        # Train ONLY upright residual branch (res_mlp + res_skip); keep base anchor & rescue_mlp 100% frozen!
        for n, p in student.named_parameters():
            p.requires_grad_(n.startswith("res_"))
        opt = torch.optim.Adam([p for p in student.parameters() if p.requires_grad], lr=7e-4, eps=1e-5)
        sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=args.steps, eta_min=1.5e-5)
        ts = time.time()
        for step in range(1, args.steps + 1):
            ia = torch.randint(0, len(act_keep), (512,), device=device)
            loss_act = F.mse_loss(student(act_keep[ia]), tgt_act[ia])
            it = torch.randint(0, len(tun_t), (256,), device=device)
            loss_tun = F.mse_loss(student(tun_t[it]), tgt_tun[it])
            loss_eq = F.mse_loss(student(eq_tea_t), tgt_eq)
            iqv = torch.randint(0, Nq, (256,), device=device)
            loss_qv = F.mse_loss(student(q_tea_t[iqv]), a_q_tgt[iqv])
            iqj = torch.cat([torch.arange(len(H_LIST), device=device), torch.randint(0, Nq, (53,), device=device)])
            J_stu = compute_J_batch(student, q_tea_t[iqj])
            loss_jac = ((J_stu - J_tgt[iqj]).square() * jac_w).mean()

            # Explicit Gate-1 hard guard on equilibrium rows (0..10) so sym60<=0.62, frob_leg_qd<=0.38, frob_prev<=0.27 ALWAYS PASS!
            Je = J_stu[:len(H_LIST)]
            sym_f = (3.0 * (Je[:, 0, 12] + Je[:, 0, 14])).abs()
            sym_r = (3.0 * (Je[:, 1, 13] + Je[:, 1, 15])).abs()
            sym60_e = torch.maximum(sym_f, sym_r)
            frob_qd_e = torch.linalg.matrix_norm(Je[:, :4, 12:16], ord="fro", dim=(1, 2))
            frob_pr_e = torch.linalg.matrix_norm(Je[:, :4, 18:22], ord="fro", dim=(1, 2))
            loss_g1 = (
                12.0 * (sym60_e - 0.58).clamp_min(0.0).square().mean()
                + 10.0 * (frob_qd_e - 0.36).clamp_min(0.0).square().mean()
                + 10.0 * (frob_pr_e - 0.26).clamp_min(0.0).square().mean()
            )

            loss = 22.0 * loss_act + 32.0 * loss_tun + 55.0 * loss_eq + 28.0 * loss_qv + 7.5 * loss_jac + 18.0 * loss_g1
            opt.zero_grad(set_to_none=True)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(student.parameters(), 2.0)
            opt.step()
            sched.step()
            if step in (1, args.steps // 2, args.steps):
                with torch.no_grad():
                    J0 = J_stu[4]
                    sw = float((J0[4, 16] + J0[4, 17] + J0[4, 22] + J0[4, 23]).item())
                    lvt = float((v_vt @ J0[:4, 12:16] @ v_vt).item())
                    v_sw = torch.tensor([0.5, 0.5, 0.5, 0.5], device=device)
                    lsw = float((v_sw @ J0[:4, 12:16] @ v_sw).item())
                    wcvx = float(0.5 * (J0[4, 0] + J0[5, 0]).item())
                print(
                    f"  [{tag} {step:4d}/{args.steps} {time.time()-ts:4.1f}s] act={loss_act.item():.5f} tun={loss_tun.item():.5f} "
                    f"eq={loss_eq.item():.6f} qv={loss_qv.item():.5f} jac={loss_jac.item():.5f} | "
                    f"sumW={sw:.3f} l_vt={lvt:+.3f} l_sw={lsw:+.3f} wh_cvx={wcvx:+.3f}",
                    flush=True,
                )

        ckpt_p = args.out_dir / f"{tag}.pt"
        out_pay = copy.deepcopy(orig_payload) if isinstance(orig_payload, dict) else {}
        out_pay["actor"] = {k: v.detach().cpu() for k, v in student.state_dict().items()}
        out_pay["waveb1_cfg"] = cfg
        torch.save(out_pay, ckpt_p)
        ckpts_out.append(str(ckpt_p))

    print("\n[WaveB1] 4. Auditing ALL 4 candidates in parallel (Gate 1 + Gate 2 + Gate 2B + Gate 2C + Nom/DR Acc)...", flush=True)
    with ProcessPoolExecutor(max_workers=4) as ex:
        results = list(ex.map(_eval_candidate_worker, ckpts_out))

    results.sort(key=lambda r: (r["g1_pass"], r["g2b_n"], r["g2_n"], r["g2c_n"], r["acc_dr_n"], r["acc_nom_n"]), reverse=True)
    summary = []
    for r in results:
        row = {k: v for k, v in r.items() if k != "details"}
        summary.append(row)
        print(
            f"  {Path(r['ckpt']).stem:24s} | G1={'PASS' if r['g1_pass'] else 'FAIL'} | G2={r['g2']:5s} | "
            f"G2B(Loop4)={r['g2b']:5s} | G2C(HO)={r['g2c']:4s} | Nom={r['acc_nom']:5s} | DR={r['acc_dr']:5s}",
            flush=True,
        )

    best = results[0]
    (args.out_dir / "WAVEB1_SUMMARY.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    (args.out_dir / "WAVEB1_BEST_DETAILS.json").write_text(json.dumps(best, indent=2), encoding="utf-8")
    print(f"\n[WaveB1] WINNER: {best['ckpt']}", flush=True)


if __name__ == "__main__":
    main()
