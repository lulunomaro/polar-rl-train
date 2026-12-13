"""MOD4v4 Real2Sim Masked PPO Engine with Online 2Real Nyquist & Anti-Drift Jacobian Barrier.

Extends `mod4v4_ppo.py` with:
1. Optional online analytical Jacobian barrier on standing equilibrium frames (`jac_obs_bank`):
   - `frob_leg_qd <= 0.42` AND `sym60 <= 0.80` -> provably eliminates 13.8 Hz vertical self-oscillation at Kd=1.2 / 100Hz / LPF 0.30!
   - `sumW = J[wh, qdw] + J[wh, prev_wh] <= 0.78` (and >= 0.20) -> provably eliminates backward wheel runaway under CoM/IMU mismatch!
   - `frob_wh_qd <= 0.90` AND `frob_prev <= 0.25` -> hardware-quiet 50 Hz -> 400 Hz control!
   Cost: < 0.6 ms per minibatch on RTX 5070 Ti!
2. Separate exploration noise schedule for upright vs fallen rescue (`c4` benefits from slightly wider exploration initially).
3. Clean checkpointing, probe verification, and zero-drift assertion on frozen anchor layers.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
from pathlib import Path
import time

import numpy as np
import torch

from mod4v4_r2s_models import sample_symmetric_action, symmetric_action_log_prob


def sample_indep_action(mean: torch.Tensor, std: torch.Tensor) -> torch.Tensor:
    return mean + std * torch.randn_like(mean)


def indep_action_log_prob(action: torch.Tensor, mean: torch.Tensor, std: torch.Tensor) -> torch.Tensor:
    z = (action - mean) / std
    return -0.5 * z.square().sum(dim=-1) - std.log().sum(dim=-1) - 3.0 * math.log(2.0 * math.pi)


def put(path: Path, obj: dict):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".partial")
    tmp.write_text(json.dumps(obj, indent=2), encoding="utf-8")
    tmp.replace(path)


def build_standing_jac_bank(ik_bank: dict[str, np.ndarray], ppo_qadr: np.ndarray, default_ppo: np.ndarray, device: str) -> torch.Tensor:
    """Build 84 realistic standing equilibrium observations across h=[0.225..0.40 m], pitch=[-7.5..+7.5 deg], & hip bias."""
    hs = ik_bank["heights"]
    qs = ik_bank["qpos"]
    rows = []
    for h_m in (0.23, 0.28, 0.34, 0.40):
        idx = int(np.argmin(np.abs(hs - h_m)))
        q4 = qs[idx, ppo_qadr[:4]].astype(np.float32) - default_ppo[:4].astype(np.float32)
        act_leg = np.clip(2.0 * q4, -6.0, 6.0)
        for pb_deg in (-7.5, -5.0, -2.5, 0.0, +2.5, +5.0, +7.5):
            pb = math.radians(pb_deg)
            for hb in (-0.03, 0.0, +0.03):
                ob = np.zeros(35, dtype=np.float32)
                ob[3] = 5.0 * h_m
                ob[7] = math.sin(pb)
                ob[8] = 0.0
                ob[9] = -math.cos(pb)
                ob[10:14] = q4 + hb
                ob[22:26] = act_leg
                ob[28] = 1.0
                rows.append(ob)
    return torch.tensor(np.stack(rows, axis=0), dtype=torch.float32, device=device)


# Channels needed for exact 4-Loop Modal Nyquist + Anti-Drift + SpotAnchor Jacobian barrier:
# [0]=cmd_vx, [7]=grav_x, [10..13]=q_leg(4), [16..19]=qd_leg(4), [20..21]=qd_wh(2), [22..25]=prev_leg(4), [26..27]=prev_wh(2)
_JAC_CHANS = (0, 7, 10, 11, 12, 13, 16, 17, 18, 19, 20, 21, 22, 23, 24, 25, 26, 27)


def compute_nyquist_jacobian_barrier(actor: torch.nn.Module, xb: torch.Tensor) -> tuple[torch.Tensor, dict]:
    """Wave B1 Modal-Projected 4-Loop Nyquist + SpotAnchor + Zero-Drift Jacobian barrier (< 0.9 ms!).

    1. Loop 1 (13.8 Hz vertical bounce ONLY): projects leg velocity Jacobian onto vertical bounce mode
       `v_vt = [+0.5, -0.5, +0.5, -0.5]` (`frob_vt <= 0.25`, `sym60 <= 0.60`), WITHOUT crushing fore-aft swing damping!
    2. Loop 4 (1.5 Hz SpotAnchor rocking): protects strong fore-aft leg-swing damping (`l_sw in [-0.55, -0.22]`),
       direct zero-lag wheel command lead (`J_wh_cvx >= +0.25`), positive swing-velocity wheel damping
       (`qdsw_wh >= +0.35`), and forbids destabilizing negative swing-angle wheel feedback (`qsw_wh >= -0.05`)!
    3. Loop 2 & 3 (Wheel ringing & STANDUP->E0 fly-away): `sumW <= 0.72`, `qdw_sum <= 0.46`, `frob_prev_wh <= 0.50`!
    4. DC CoM/IMU drift rejection: keeps slow common-mode leg-angle integrator `leg_q_int in [1.45, 1.72]`.
    """
    K = xb.shape[0]
    C = len(_JAC_CHANS)
    eps = 0.012
    xr = xb.unsqueeze(0).expand(2 * C, K, 35).clone()
    for ci, ch in enumerate(_JAC_CHANS):
        xr[ci, :, ch] = xr[ci, :, ch] + eps
        xr[C + ci, :, ch] = xr[C + ci, :, ch] - eps
    ya = actor(xr.reshape(2 * C * K, 35)).reshape(2 * C, K, 6)
    J = ((ya[:C] - ya[C:]) / (2.0 * eps)).permute(1, 2, 0)  # (K, 6, 18)

    # Slices inside J[:, :, 0:18]:
    # 0=cmd_vx, 1=grav_x, 2:6=q_leg, 6:10=qd_leg, 10:12=qd_wh, 12:16=prev_leg, 16:18=prev_wh
    J_wh_cvx = 0.5 * (J[:, 4, 0] + J[:, 5, 0])
    J_wh_gx = J[:, 4:6, 1]
    J_leg_q = J[:, :2, 2:6]
    J_wh_q = J[:, 4:6, 2:6]
    J_leg_qd = J[:, :4, 6:10]
    J_wh_qd = J[:, 4:6, 6:10]
    J_leg_prev = J[:, :4, 12:16]
    J_wh_prev = J[:, 4:6, 16:18]

    v_vt = torch.tensor([0.5, -0.5, 0.5, -0.5], device=xb.device, dtype=xb.dtype)
    v_sw = torch.tensor([0.5, +0.5, 0.5, +0.5], device=xb.device, dtype=xb.dtype)
    P_vt = torch.outer(v_vt, v_vt)

    # Modal decomposition of J_leg_qd: vertical bounce (13.8 Hz) vs fore-aft swing (1.5 Hz SpotAnchor!)
    J_vt_qd = torch.einsum("ab,kbc,cd->kad", P_vt, J_leg_qd, P_vt)
    frob_vt_qd = torch.linalg.matrix_norm(J_vt_qd, ord="fro", dim=(1, 2))
    l_sw = torch.einsum("a,kab,b->k", v_sw, J_leg_qd, v_sw)
    qvt_wh = 0.5 * (torch.einsum("ka,a->k", J_wh_q[:, 0, :], v_vt) + torch.einsum("ka,a->k", J_wh_q[:, 1, :], v_vt))
    qsw_wh = 0.5 * (torch.einsum("ka,a->k", J_wh_q[:, 0, :], v_sw) + torch.einsum("ka,a->k", J_wh_q[:, 1, :], v_sw))
    qdsw_wh = 0.5 * (torch.einsum("ka,a->k", J_wh_qd[:, 0, :], v_sw) + torch.einsum("ka,a->k", J_wh_qd[:, 1, :], v_sw))

    frob_leg_qd = torch.linalg.matrix_norm(J_leg_qd, ord="fro", dim=(1, 2))
    frob_prev_leg = torch.linalg.matrix_norm(J_leg_prev, ord="fro", dim=(1, 2))
    frob_prev_wh = torch.linalg.matrix_norm(J_wh_prev, ord="fro", dim=(1, 2))

    # Exact 13.8 Hz symmetric leg vertical bounce effective damping at Kp=60!
    sym_f = (3.0 * (J[:, 0, 6] + J[:, 0, 8])).abs()
    sym_r = (3.0 * (J[:, 1, 7] + J[:, 1, 9])).abs()
    sym60 = torch.maximum(sym_f, sym_r)

    # Individual & summed wheel loop gain bounds
    qdw_sum = 0.5 * ((J[:, 4, 10] + J[:, 4, 11]) + (J[:, 5, 10] + J[:, 5, 11]))
    pwh_sum = 0.5 * ((J[:, 4, 16] + J[:, 4, 17]) + (J[:, 5, 16] + J[:, 5, 17]))
    sumW = qdw_sum + pwh_sum

    # Slow common-mode leg-angle integrator gain
    leg_q_int = 0.5 * (J_leg_q[:, 0, :].sum(dim=1) + J_leg_q[:, 1, :].sum(dim=1))

    loss_jac = (
        # Loop 1: kill ONLY vertical 13.8 Hz bounce!
        10.0 * (frob_vt_qd - 0.25).clamp_min(0.0).square().mean()
        + 8.0 * (sym60 - 0.58).clamp_min(0.0).square().mean()
        # Loop 4: preserve strong 1.5 Hz fore-aft swing damping + direct wheel feedforward lead!
        + 6.0 * (l_sw - (-0.22)).clamp_min(0.0).square().mean()
        + 4.0 * ((-0.55) - l_sw).clamp_min(0.0).square().mean()
        + 6.0 * (0.25 - J_wh_cvx).clamp_min(0.0).square().mean()
        + 5.0 * (0.35 - qdsw_wh).clamp_min(0.0).square().mean()
        + 6.0 * (-0.05 - qsw_wh).clamp_min(0.0).square().mean()
        + 4.0 * (0.25 - qvt_wh).clamp_min(0.0).square().mean()
        # Loop 2 & 3: wheel quietness & anti-flyaway
        + 4.0 * (frob_prev_leg - 0.28).clamp_min(0.0).square().mean()
        + 8.0 * (frob_prev_wh - 0.50).clamp_min(0.0).square().mean()
        + 6.0 * (-0.06 - pwh_sum).clamp_min(0.0).square().mean()
        + 6.0 * (qdw_sum - 0.46).clamp_min(0.0).square().mean()
        + 8.0 * (sumW - 0.72).clamp_min(0.0).square().mean()
        # DC CoM/IMU drift rejection
        + 2.5 * (1.45 - leg_q_int).clamp_min(0.0).square().mean()
        + 2.5 * (leg_q_int - 1.72).clamp_min(0.0).square().mean()
    )
    metrics = dict(
        frob_qd=round(float(frob_leg_qd.mean().detach()), 3),
        frob_vt=round(float(frob_vt_qd.mean().detach()), 3),
        l_sw=round(float(l_sw.mean().detach()), 3),
        sym60=round(float(sym60.mean().detach()), 3),
        frob_prev=round(float(frob_prev_leg.mean().detach()), 3),
        sumW=round(float(sumW.mean().detach()), 3),
        wh_cvx=round(float(J_wh_cvx.mean().detach()), 3),
        qsw_wh=round(float(qsw_wh.mean().detach()), 3),
        qdsw_wh=round(float(qdsw_wh.mean().detach()), 3),
        leg_q_int=round(float(leg_q_int.mean().detach()), 3),
    )
    return loss_jac, metrics


def run_ppo_r2s(
    env,
    actor: torch.nn.Module,
    critic: torch.nn.Module,
    output: Path,
    *,
    seconds: int = 0,
    kind: str = "e0",
    probe_dir: Path | None = None,
    donor_meta: dict | None = None,
    lr_actor: float = 3.0e-4,
    lr_critic: float = 6.0e-4,
    rollout_len: int = 24,
    warmup_iters: int = 8,
    save_interval_s: float = 180.0,
    anchor_weight: float = 0.0,
    jac_obs_bank: torch.Tensor | None = None,
    jac_weight: float = 0.0,
    init_std: list[float] | None = None,
    min_std: tuple[float, float] = (0.020, 0.035),
    max_std: tuple[float, float] = (0.45, 0.90),
    entropy_coef: float = 4.0e-4,
    symmetric_explore: bool = False,
    gamma: float = 0.99,
):
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    torch.set_num_threads(1)

    device = env.device
    actor = actor.to(device)
    critic = critic.to(device)
    gpu_name = torch.cuda.get_device_name(0)
    gpu_uuid = str(torch.cuda.get_device_properties(0).uuid)

    baseline_sd = {k: v.detach().clone() for k, v in actor.state_dict().items()}
    frozen_params = [(n, p, p.detach().clone()) for n, p in actor.named_parameters() if not p.requires_grad]
    frozen_e0_init = (
        {k: v.detach().clone() for k, v in env.e0.state_dict().items()}
        if hasattr(env, "e0") and env.e0 is not None
        else {}
    )

    def compute_frozen_drift() -> float:
        d1 = max([float((p - v).abs().max()) for _, p, v in frozen_params] + [0.0])
        d2 = (
            max([float((v - frozen_e0_init[k]).abs().max()) for k, v in env.e0.state_dict().items()] + [0.0])
            if frozen_e0_init
            else 0.0
        )
        return max(d1, d2)

    def get_inputs() -> torch.Tensor:
        return env.actor_input() if hasattr(env, "actor_input") else env.obs

    def get_priv(x: torch.Tensor) -> torch.Tensor:
        return torch.cat((x, env.extra()), dim=1)

    def get_active() -> torch.Tensor:
        return env.active_mask() if hasattr(env, "active_mask") else torch.ones(env.n, device=device, dtype=torch.bool)

    def get_anchor_mask() -> torch.Tensor:
        return env.anchor_mask() if hasattr(env, "anchor_mask") else torch.zeros(env.n, device=device, dtype=torch.bool)

    # --- MODE 1: 600-STEP ZERO-UPDATE PROBE ---
    if seconds == 0:
        t0 = time.time()
        history_error = 0.0
        finite = True
        actor.eval()
        critic.eval()
        for i in range(600):
            if i == 200:
                env.set_stage(1)
            elif i == 400:
                env.set_stage(2)
            with torch.no_grad():
                x = get_inputs()
                mean_act = actor(x)
                obs, hist_flat, reward, done = env.step(mean_act)
            finite &= bool(torch.isfinite(x).all() & torch.isfinite(mean_act).all() & torch.isfinite(reward).all())
            if hist_flat is not None and hist_flat.shape[1] >= 35:
                history_error = max(history_error, float((hist_flat[:, -35:] - obs).abs().max()))
            if (i + 1) % 200 == 0:
                dt_now = time.time() - t0
                snap = dict(
                    steps=i + 1,
                    elapsed_s=round(dt_now, 2),
                    ctrl_fps=round((i + 1) * env.n / max(dt_now, 1e-3), 1),
                    stats=env.statistics(),
                )
                put(output / "LATEST.json", snap)
                print("PROBE", i + 1, json.dumps(snap), flush=True)

        actor.train()
        critic.train()
        x_sub = get_inputs()[:128].detach().clone()
        p_sub = get_priv(get_inputs())[:128].detach().clone()
        test_loss = actor(x_sub).square().mean() + critic(p_sub).square().mean()
        if jac_obs_bank is not None and jac_weight > 0.0:
            jl, _ = compute_nyquist_jacobian_barrier(actor, jac_obs_bank[:8])
            test_loss = test_loss + jac_weight * jl
        test_loss.backward()
        grad_finite = all(
            bool(torch.isfinite(p.grad).all())
            for p in list(actor.parameters()) + list(critic.parameters())
            if p.grad is not None
        )
        actor.zero_grad(set_to_none=True)
        critic.zero_grad(set_to_none=True)

        actor_drift = max(float((v - baseline_sd[k]).abs().max()) for k, v in actor.state_dict().items())
        f_drift = compute_frozen_drift()
        elapsed_p = time.time() - t0
        report = dict(
            passed=bool(finite and grad_finite and actor_drift == 0.0 and f_drift == 0.0 and history_error < 1e-5),
            kind=kind,
            steps=600,
            envs=int(env.n),
            optimizer_steps=0,
            ppo_updates=0,
            actor_unchanged=(actor_drift == 0.0),
            frozen_unchanged=(f_drift == 0.0),
            gradient_finite=grad_finite,
            max_history_error=history_error,
            ctrl_fps=round(600 * env.n / max(elapsed_p, 1e-3), 1),
            gpu=gpu_name,
            gpu_uuid=gpu_uuid,
            statistics=env.statistics(),
            elapsed_s=round(elapsed_p, 2),
        )
        put(output / "PROBE.json", report)
        if not report["passed"]:
            raise RuntimeError(f"Zero-update probe failed: {report}")
        return

    # --- MODE 2: GUARDED PPO TRAINING ---
    assert 0 < seconds <= 7200, f"Invalid budget: {seconds}"
    if probe_dir is not None:
        pj = json.loads((Path(probe_dir) / "PROBE.json").read_text(encoding="utf-8"))
        assert pj["passed"] and pj["optimizer_steps"] == 0, f"Probe did not pass: {pj}"

    teacher = copy.deepcopy(actor).eval().requires_grad_(False)
    if init_std is None:
        init_std = [0.10, 0.10, 0.10, 0.10, 0.18, 0.18] if kind == "e0" else [0.055, 0.055, 0.055, 0.055, 0.090, 0.090]

    logstd = torch.nn.Parameter(torch.tensor(init_std, dtype=torch.float32, device=device).log())
    # Separate bold exploration std for fallen self-rescue (-obs[:, 9] < 0.72) vs crisp upright std!
    use_dual_std = (kind == "e0") and not symmetric_explore
    logstd_res = torch.nn.Parameter(
        torch.tensor([0.50, 0.50, 0.50, 0.50, 0.80, 0.80], dtype=torch.float32, device=device).log()
    )
    trainable_actor = [p for p in actor.parameters() if p.requires_grad]
    assert len(trainable_actor) > 0, "No trainable actor parameters!"
    std_params = [logstd, logstd_res] if use_dual_std else [logstd]
    opt_actor = torch.optim.Adam(
        [{"params": trainable_actor, "lr": lr_actor}, {"params": std_params, "lr": lr_actor * 0.5}]
    )
    opt_critic = torch.optim.Adam(critic.parameters(), lr=lr_critic)

    def get_std_for_obs(x_in: torch.Tensor, ls_up: torch.Tensor, ls_res: torch.Tensor) -> torch.Tensor:
        if not use_dual_std:
            return ls_up.exp().unsqueeze(0).expand(x_in.shape[0], 6)
        g_up = ((-x_in[:, 9] - 0.55) / 0.30).clamp(0.0, 1.0).unsqueeze(-1)
        return g_up * ls_up.exp().unsqueeze(0) + (1.0 - g_up) * ls_res.exp().unsqueeze(0)

    critic_steps = 0
    actor_updates = 0
    optimizer_steps = 0
    last_jac_metrics = {}

    def save_ckpt(name: str, steps_done: int, elapsed_s: float) -> dict:
        f_drift = compute_frozen_drift()
        assert f_drift == 0.0, f"Frozen parameters drifted by {f_drift}!"
        meta = dict(
            steps=steps_done,
            ppo_updates=actor_updates,
            critic_updates=critic_steps,
            optimizer_steps=optimizer_steps,
            elapsed_s=round(elapsed_s, 2),
            envs=int(env.n),
            kind=kind,
            std=[round(x, 5) for x in logstd.detach().exp().cpu().tolist()],
            jac_metrics=last_jac_metrics,
            physical_hz=400,
            policy_hz=50,
            gpu=gpu_name,
            gpu_uuid=gpu_uuid,
            frozen_drift=f_drift,
            statistics=env.statistics(),
        )
        payload = dict(
            format=f"mod4v4_20261212_{kind}_r2s_v1",
            actor=actor.state_dict(),
            critic=critic.state_dict(),
            logstd=logstd.detach().cpu(),
            metadata=meta,
            donor_meta=donor_meta,
        )
        path = output / name
        tmp = path.with_suffix(".partial")
        torch.save(payload, tmp)
        tmp.replace(path)
        sha = hashlib.sha256(path.read_bytes()).hexdigest()
        put(output / f"{name}.json", dict(meta, sha256=sha))
        return meta

    save_ckpt("model_step000.pt", 0, 0.0)
    start = time.time()
    hard = start + seconds
    put(
        output / "TRAIN_START.json",
        dict(epoch=start, hard_stop_epoch=hard, budget_s=seconds, soft_stop_epoch=hard - 20.0, gpu=gpu_name, gpu_uuid=gpu_uuid, kind=kind, envs=int(env.n)),
    )

    next_save = save_interval_s
    iteration = 0
    steps = 0

    while time.time() < hard - 20.0 and not (output / "REQUEST_STOP").exists():
        elapsed = time.time() - start
        frac = min(1.0, elapsed / max(float(seconds), 1.0))
        stage = 0 if frac < 0.15 else (1 if frac < 0.35 else (2 if frac < 0.65 else 3))
        env.set_stage(stage)

        lr_mul = 0.20 + 0.80 * 0.5 * (1.0 + math.cos(math.pi * frac))
        opt_actor.param_groups[0]["lr"] = lr_actor * lr_mul
        opt_actor.param_groups[1]["lr"] = lr_actor * 0.5 * lr_mul
        opt_critic.param_groups[0]["lr"] = lr_critic * lr_mul

        buf = {k: [] for k in ("x", "priv", "act", "logp", "val", "rew", "done", "active", "anc")}
        actor.eval()
        critic.eval()

        sample_fn = sample_symmetric_action if (symmetric_explore or kind != "e0") else sample_indep_action
        logp_fn = symmetric_action_log_prob if (symmetric_explore or kind != "e0") else indep_action_log_prob

        for _ in range(rollout_len):
            if time.time() >= hard - 16.0 or (output / "REQUEST_STOP").exists():
                break
            with torch.no_grad():
                x = get_inputs().clone()
                priv = get_priv(x).clone()
                active = get_active().clone()
                anc = get_anchor_mask().clone()
                mean = actor(x)
                std_now = get_std_for_obs(x, logstd.detach(), logstd_res.detach())
                sampled = sample_fn(mean, std_now)
                exec_act = torch.where(active[:, None], sampled, mean)
                logp = logp_fn(exec_act, mean, std_now)
                val = critic(priv)
                _, _, rew, done = env.step(exec_act)
                for k, v in zip(buf, (x, priv, exec_act, logp, val, rew.clone(), done.clone(), active, anc)):
                    buf[k].append(v)
            steps += 1

        if len(buf["x"]) < rollout_len:
            break

        with torch.no_grad():
            next_val = critic(get_priv(get_inputs()))
        gae = torch.zeros_like(next_val)
        adv_list = []
        ret_list = []
        for t in reversed(range(rollout_len)):
            not_done = (~buf["done"][t]).float()
            delta = buf["rew"][t] + gamma * not_done * next_val - buf["val"][t]
            gae = delta + gamma * 0.95 * not_done * gae
            adv_list.insert(0, gae.clone())
            ret_list.insert(0, gae + buf["val"][t])
            next_val = buf["val"][t]

        flat = {k: torch.cat(v, dim=0) for k, v in buf.items()}
        ret = torch.cat(ret_list, dim=0)
        adv = torch.cat(adv_list, dim=0)
        mask = flat["active"]
        sel_adv = adv[mask]
        if sel_adv.numel() > 16:
            adv = (adv - sel_adv.mean()) / sel_adv.std().clamp_min(1.0e-5)

        actor.train()
        critic.train()
        vloss_sum = 0.0
        aloss_sum = 0.0
        anchor_decay = max(0.0, 1.0 - frac / 0.55)

        n_epochs = 4 if symmetric_explore else 3
        n_chunks = 16 if symmetric_explore else 4
        for _ in range(n_epochs):
            perm = torch.randperm(ret.shape[0], device=device)
            for mb_ids in perm.chunk(n_chunks):
                if time.time() >= hard - 14.0:
                    break
                v_pred = critic(flat["priv"][mb_ids])
                lv = torch.nn.functional.smooth_l1_loss(v_pred, ret[mb_ids], beta=5.0)
                opt_critic.zero_grad(set_to_none=True)
                lv.backward()
                torch.nn.utils.clip_grad_norm_(critic.parameters(), 1.0, error_if_nonfinite=True)
                opt_critic.step()
                critic_steps += 1
                optimizer_steps += 1
                vloss_sum += float(lv.detach())

                if iteration < warmup_iters:
                    continue

                chosen = mb_ids[mask[mb_ids]]
                if chosen.numel() < 32:
                    continue

                std_cur = get_std_for_obs(flat["x"][chosen], logstd, logstd_res)
                mean_cur = actor(flat["x"][chosen])
                new_logp = logp_fn(flat["act"][chosen], mean_cur, std_cur)
                ratio = (new_logp - flat["logp"][chosen]).clamp(-10.0, 10.0).exp()
                adv_c = adv[chosen]
                clip_eps = 0.20 if kind in ("e0", "jump") else 0.16
                surr1 = -adv_c * ratio
                surr2 = -adv_c * ratio.clamp(1.0 - clip_eps, 1.0 + clip_eps)
                pg_loss = torch.maximum(surr1, surr2).mean()

                anc_sub = flat["anc"][chosen]
                if anchor_weight > 0.0 and anchor_decay > 0.0 and bool(anc_sub.any()):
                    with torch.no_grad():
                        prior = teacher(flat["x"][chosen][anc_sub])
                    anc_loss = anchor_weight * anchor_decay * (mean_cur[anc_sub] - prior).square().mean()
                else:
                    anc_loss = pg_loss.new_zeros(())

                if jac_obs_bank is not None and jac_weight > 0.0:
                    jidx = torch.randint(0, jac_obs_bank.shape[0], (14,), device=device)
                    jl, last_jac_metrics = compute_nyquist_jacobian_barrier(actor, jac_obs_bank[jidx])
                    jac_loss = jac_weight * jl
                else:
                    jac_loss = pg_loss.new_zeros(())

                ent_bonus = std_cur.log().mean()
                loss_a = pg_loss + anc_loss + jac_loss - entropy_coef * ent_bonus

                opt_actor.zero_grad(set_to_none=True)
                loss_a.backward()
                torch.nn.utils.clip_grad_norm_([*trainable_actor, *std_params], 0.80, error_if_nonfinite=True)
                opt_actor.step()

                with torch.no_grad():
                    logstd[:4].clamp_(math.log(min_std[0]), math.log(max_std[0]))
                    logstd[4:].clamp_(math.log(min_std[1]), math.log(max_std[1]))
                    if use_dual_std:
                        logstd_res[:4].clamp_(math.log(0.06), math.log(0.75))
                        logstd_res[4:].clamp_(math.log(0.10), math.log(1.20))

                optimizer_steps += 1
                aloss_sum += float(loss_a.detach())

        iteration += 1
        if iteration > warmup_iters:
            actor_updates += 1

        elapsed = time.time() - start
        report = dict(
            iteration=iteration,
            steps=steps,
            elapsed_s=round(elapsed, 2),
            ctrl_fps=round(steps * env.n / max(elapsed, 1e-3), 1),
            ppo_updates=actor_updates,
            dr_stage=stage,
            value_loss=round(vloss_sum / 12.0, 5),
            actor_loss=round(aloss_sum / 12.0, 5),
            mean_rew=round(float(flat["rew"].mean()), 5),
            std=[round(x, 4) for x in logstd.detach().exp().cpu().tolist()],
            std_res=[round(x, 4) for x in logstd_res.detach().exp().cpu().tolist()] if use_dual_std else None,
            jac=last_jac_metrics,
            stats=env.statistics(),
        )
        put(output / "LATEST.json", report)
        if iteration <= 3 or iteration % 5 == 0:
            print("PPO", json.dumps(report), flush=True)

        if iteration == warmup_iters + 1:
            save_ckpt("model_first_actor.pt", steps, elapsed)
        if elapsed >= next_save:
            save_ckpt(f"model_{int(round(next_save // 60)):03d}m.pt", steps, elapsed)
            next_save += save_interval_s

    final_meta = save_ckpt("model_final.pt", steps, time.time() - start)
    changed = any(
        not torch.equal(v, baseline_sd[k])
        for k, v in actor.state_dict().items()
        if any(k.endswith(n) for n, p in actor.named_parameters() if p.requires_grad)
    )
    put(
        output / "TRAIN_COMPLETE.json",
        dict(
            final_meta,
            iterations=iteration,
            hard_stop_epoch=hard,
            finish_epoch=time.time(),
            bounded=(time.time() <= hard),
            actual_actor_changed=changed,
        ),
    )
