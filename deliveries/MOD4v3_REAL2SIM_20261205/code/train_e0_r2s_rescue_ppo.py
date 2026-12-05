"""Unified Asymmetric-Critic Symmetric-Actor PPO Trainer for:
  R2S-DR v2 Driving + High-Impact Self-Rescue (`自救`) + Random Fallen Gentle Standup (`随机倒地缓起立`).

Warm-starts directly from our proven R2S-DR v2 champions (`drv2_ultra_final` / `drv2_ultra_best`)
and exports 100% drop-in `MOD4V3_SCUT_FLAT_ROBUST_FULL_PPO_V1` checkpoints (35D obs -> 6D action).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import time
from pathlib import Path

import numpy as np
import torch
from torch import nn

from mod4v3_r2s_rescue_warp_gpu import Mod4v3RescueStandupWarpEnv

SYMMETRIC_VARIANCE = 0.80  # Slightly more differential exploration for asymmetric side-fall righting!
PAIR_VARIANCE = 1.0 + SYMMETRIC_VARIANCE
DIFFERENCE_VARIANCE = 1.0 - SYMMETRIC_VARIANCE


def mirror_obs(x: torch.Tensor) -> torch.Tensor:
    y = x.clone()
    y[..., [1, 2, 4, 6, 8]] = -x[..., [1, 2, 4, 6, 8]]
    for a, b, width in ((10, 12, 2), (14, 15, 1), (16, 18, 2),
                        (20, 21, 1), (22, 24, 2), (26, 27, 1)):
        y[..., a:a + width] = x[..., b:b + width]
        y[..., b:b + width] = x[..., a:a + width]
    return y


def mirror_action(x: torch.Tensor) -> torch.Tensor:
    return x[..., [2, 3, 0, 1, 5, 4]]


def sample_symmetric_action(mean: torch.Tensor, std: torch.Tensor) -> torch.Tensor:
    white = torch.randn_like(mean)
    sym = 0.5 * (white + mirror_action(white))
    noise = math.sqrt(PAIR_VARIANCE) * sym + math.sqrt(DIFFERENCE_VARIANCE) * (white - sym)
    return mean + std * noise


def symmetric_action_log_prob(action: torch.Tensor, mean: torch.Tensor, std: torch.Tensor) -> torch.Tensor:
    residual = (action - mean) / std
    sym = 0.5 * (residual + mirror_action(residual))
    diff = residual - sym
    quad = sym.square() / PAIR_VARIANCE + diff.square() / DIFFERENCE_VARIANCE
    norm = 3.0 * math.log(2.0 * math.pi) + 1.5 * math.log(PAIR_VARIANCE * DIFFERENCE_VARIANCE)
    return -0.5 * quad.sum(dim=-1) - std.log().sum(dim=-1) - norm


def symmetric_entropy(std: torch.Tensor) -> torch.Tensor:
    return (
        std.log().sum(dim=-1)
        + 3.0 * (1.0 + math.log(2.0 * math.pi))
        + 1.5 * math.log(PAIR_VARIANCE * DIFFERENCE_VARIANCE)
    )


class SymmetricE0Actor(nn.Module):
    def __init__(self, init_std=(0.26, 0.26, 0.26, 0.26, 0.30, 0.30)):
        super().__init__()
        self.mlp = nn.Sequential(
            nn.Linear(35, 256), nn.ELU(),
            nn.Linear(256, 128), nn.ELU(),
            nn.Linear(128, 64), nn.ELU(),
            nn.Linear(64, 6),
        )
        s = torch.tensor([init_std[0], init_std[1], init_std[4]], dtype=torch.float32)
        self.log_std_3 = nn.Parameter(s.log())

    def std6(self) -> torch.Tensor:
        s3 = self.log_std_3.clamp(math.log(0.04), math.log(0.75)).exp()
        return s3[[0, 1, 0, 1, 2, 2]]

    def forward(self, obs: torch.Tensor) -> torch.Tensor:
        x = torch.nan_to_num(obs, nan=0.0, posinf=10.0, neginf=-10.0).clamp(-20.0, 20.0)
        x = x.clone()
        x[..., 28:35] = x.new_tensor([1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0])
        paired = torch.cat((x, mirror_obs(x)), dim=0)
        raw = self.mlp(paired)
        a, reflected = raw.chunk(2, dim=0)
        return (0.5 * (a + mirror_action(reflected))).clamp(-6.0, 6.0)

    def load_from_e0_ckpt(self, ckpt_path: str | Path):
        ck = torch.load(ckpt_path, map_location="cpu", weights_only=False)
        sd = ck.get("actor_state_dict", ck)
        mlp_sd = {k.removeprefix("mlp."): v for k, v in sd.items() if k.startswith("mlp.")}
        self.mlp.load_state_dict(mlp_sd, strict=True)
        return ck

    def export_dropin_dict(self, meta: dict) -> dict:
        actor_sd = {f"mlp.{k}": v.detach().cpu() for k, v in self.mlp.state_dict().items()}
        actor_sd["distribution.std_param"] = self.std6().detach().cpu()
        return dict(
            format="MOD4V3_SCUT_FLAT_ROBUST_FULL_PPO_V1",
            action_order=[
                "left_front1_joint", "left_rear1_joint",
                "right_front1_joint", "right_rear1_joint",
                "left_wheel_joint", "right_wheel_joint",
            ],
            actor_state_dict=actor_sd,
            real2sim_rescue_meta=meta,
        )


class PrivilegedCritic(nn.Module):
    def __init__(self, input_dim: int = 78):
        super().__init__()
        self.norm = nn.LayerNorm(input_dim)
        self.net = nn.Sequential(
            nn.Linear(input_dim, 512), nn.ELU(),
            nn.Linear(512, 256), nn.ELU(),
            nn.Linear(256, 128), nn.ELU(),
            nn.Linear(128, 1),
        )

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        xc = torch.nan_to_num(x, nan=0.0, posinf=15.0, neginf=-15.0).clamp(-30.0, 30.0)
        return self.net(self.norm(xc)).squeeze(-1)


def sha256_file(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def train(args):
    device = torch.device(args.device)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    cache_dir = Path(args.cache_dir) if args.cache_dir else (out_dir / "cache")

    print(f"[INIT] Launching Mod4v3RescueStandupWarpEnv profile={args.profile} envs={args.num_envs} device={args.device}", flush=True)
    t0 = time.time()
    env = Mod4v3RescueStandupWarpEnv(
        xml_source=args.xml,
        cache_dir=cache_dir,
        num_envs=args.num_envs,
        device=args.device,
        profile=args.profile,
        seed=args.seed,
        episode_len=args.episode_len,
    )
    print(f"[INIT] Env ready in {time.time() - t0:.1f}s (IK={len(env.ik_h)} [{env.ik_h.min():.3f},{env.ik_h.max():.3f}], FallenBank={env.n_fallen})", flush=True)

    actor = SymmetricE0Actor().to(device)
    actor.load_from_e0_ckpt(args.init_ckpt)
    critic = PrivilegedCritic(env.PRIV_DIM).to(device)
    print(f"[INIT] Warm-started actor from {args.init_ckpt} (sha={sha256_file(Path(args.init_ckpt))[:12]})", flush=True)

    # Optional frozen driving teacher anchor (prevents ANY driving/speed forgetting while perfecting standup/rescue!)
    teacher = None
    if args.teacher_ckpt:
        teacher = SymmetricE0Actor().to(device).eval()
        teacher.load_from_e0_ckpt(args.teacher_ckpt)
        for p in teacher.parameters():
            p.requires_grad_(False)
        print(f"[INIT] Loaded frozen driving anchor teacher {args.teacher_ckpt} (coef={args.anchor_coef})", flush=True)

    lr_actor = args.lr
    lr_critic = args.lr * 3.5
    opt_actor = torch.optim.Adam(actor.parameters(), lr=lr_actor, eps=1e-5)
    opt_critic = torch.optim.Adam(critic.parameters(), lr=lr_critic, eps=1e-5)

    H = args.horizon
    N = args.num_envs
    obs_buf = torch.zeros(H, N, env.OBS_DIM, device=device)
    priv_buf = torch.zeros(H, N, env.PRIV_DIM, device=device)
    act_buf = torch.zeros(H, N, env.ACT_DIM, device=device)
    logp_buf = torch.zeros(H, N, device=device)
    rew_buf = torch.zeros(H, N, device=device)
    val_buf = torch.zeros(H, N, device=device)
    fell_buf = torch.zeros(H, N, dtype=torch.bool, device=device)
    tout_buf = torch.zeros(H, N, dtype=torch.bool, device=device)
    anch_buf = torch.zeros(H, N, dtype=torch.bool, device=device)

    obs = torch.nan_to_num(env.obs.clone(), nan=0.0, posinf=10.0, neginf=-10.0)
    priv = torch.nan_to_num(env.priv_obs.clone(), nan=0.0, posinf=15.0, neginf=-15.0)
    best_score = -1e9
    history = []
    start_time = time.time()
    total_env_steps = 0

    for upd in range(1, args.updates + 1):
        t_u = time.time()
        m_acc = {}
        su_end_vals = []

        with torch.no_grad():
            std = actor.std6()
            for t in range(H):
                obs_buf[t] = obs
                priv_buf[t] = priv
                mean = actor(obs)
                if upd <= args.critic_warmup:
                    act = mean
                else:
                    act = sample_symmetric_action(mean, std)
                act_clamped = act.clamp(-6.0, 6.0)
                logp = symmetric_action_log_prob(act, mean, std)
                val = critic(priv)

                next_obs, next_priv, rew, fell, tout, met = env.step(act_clamped)
                act_buf[t] = act
                logp_buf[t] = logp
                rew_buf[t] = rew
                val_buf[t] = val
                fell_buf[t] = fell
                tout_buf[t] = tout
                anch_buf[t] = getattr(env, "drive_anchor_mask", torch.zeros(N, dtype=torch.bool, device=device))

                for k, v in met.items():
                    if k == "su_end_succ":
                        if v >= 0.0 and math.isfinite(v):
                            su_end_vals.append(v)
                    elif math.isfinite(v):
                        m_acc[k] = m_acc.get(k, 0.0) + v / H
                obs = torch.nan_to_num(next_obs, nan=0.0, posinf=10.0, neginf=-10.0)
                priv = torch.nan_to_num(next_priv, nan=0.0, posinf=15.0, neginf=-15.0)
                total_env_steps += N

            last_val = critic(priv)

            adv = torch.zeros(H, N, device=device)
            gae = torch.zeros(N, device=device)
            for t in reversed(range(H)):
                next_v = last_val if t == H - 1 else val_buf[t + 1]
                boot_v = torch.where(tout_buf[t], val_buf[t], next_v)
                non_term = (~fell_buf[t]).float()
                delta = rew_buf[t] + args.gamma * boot_v * non_term - val_buf[t]
                carry = (~(fell_buf[t] | tout_buf[t])).float()
                gae = delta + args.gamma * args.gae_lambda * carry * gae
                adv[t] = gae
            ret = adv + val_buf

        B = H * N
        b_obs = torch.nan_to_num(obs_buf.reshape(B, env.OBS_DIM), nan=0.0, posinf=10.0, neginf=-10.0)
        b_priv = torch.nan_to_num(priv_buf.reshape(B, env.PRIV_DIM), nan=0.0, posinf=15.0, neginf=-15.0)
        b_act = torch.nan_to_num(act_buf.reshape(B, env.ACT_DIM), nan=0.0, posinf=6.0, neginf=-6.0)
        b_logp = torch.nan_to_num(logp_buf.reshape(B), nan=0.0)
        b_ret = torch.nan_to_num(ret.reshape(B), nan=0.0).clamp(-100.0, 200.0)
        b_val = torch.nan_to_num(val_buf.reshape(B), nan=0.0).clamp(-100.0, 200.0)
        b_anch = anch_buf.reshape(B)
        b_adv = torch.nan_to_num(adv.reshape(B), nan=0.0)
        b_adv = (b_adv - b_adv.mean()) / (b_adv.std() + 1e-8)
        b_tact = None
        if teacher is not None and args.anchor_coef > 0.0:
            with torch.no_grad():
                b_tact = teacher(b_obs)

        mb_size = B // args.minibatches
        ent_coef = args.ent_coef * max(0.25, 1.0 - 0.75 * (upd / args.updates))
        kl_vals, vloss_vals = [], []

        for _ in range(args.epochs):
            perm = torch.randperm(B, device=device)
            for mb in range(args.minibatches):
                idx = perm[mb * mb_size:(mb + 1) * mb_size]
                v_pred = critic(b_priv[idx])
                v_clipped = b_val[idx] + (v_pred - b_val[idx]).clamp(-0.25, 0.25)
                v_loss = 0.5 * torch.maximum((v_pred - b_ret[idx]).square(), (v_clipped - b_ret[idx]).square()).mean()
                opt_critic.zero_grad(set_to_none=True)
                v_loss.backward()
                nn.utils.clip_grad_norm_(critic.parameters(), 1.0)
                opt_critic.step()
                vloss_vals.append(float(v_loss.item()))

                if upd > args.critic_warmup:
                    mean_new = actor(b_obs[idx])
                    std_new = actor.std6()
                    logp_new = symmetric_action_log_prob(b_act[idx], mean_new, std_new)
                    log_ratio = (logp_new - b_logp[idx]).clamp(-10.0, 10.0)
                    ratio = log_ratio.exp()
                    approx_kl = ((ratio - 1.0) - log_ratio).mean()
                    kl_vals.append(float(approx_kl.item()))

                    s1 = ratio * b_adv[idx]
                    s2 = ratio.clamp(1.0 - args.clip_eps, 1.0 + args.clip_eps) * b_adv[idx]
                    p_loss = -torch.minimum(s1, s2).mean()
                    ent = symmetric_entropy(std_new)
                    loss_a = p_loss - ent_coef * ent
                    if b_tact is not None:
                        am = b_anch[idx]
                        if am.any():
                            loss_a = loss_a + args.anchor_coef * (mean_new[am] - b_tact[idx][am]).square().mean()

                    opt_actor.zero_grad(set_to_none=True)
                    loss_a.backward()
                    nn.utils.clip_grad_norm_(actor.parameters(), 0.8)
                    opt_actor.step()

        mean_kl = float(np.mean(kl_vals)) if kl_vals else 0.0
        if upd > args.critic_warmup:
            if mean_kl > args.target_kl * 1.6:
                lr_actor = max(args.lr_min, lr_actor / 1.35)
            elif mean_kl < args.target_kl * 0.5:
                lr_actor = min(args.lr_max, lr_actor * 1.20)
            for pg in opt_actor.param_groups:
                pg["lr"] = lr_actor

        dt_u = time.time() - t_u
        sps = (H * N) / max(1e-6, dt_u)
        su_end = float(np.mean(su_end_vals)) if su_end_vals else m_acc.get("su_done_frac", 0.0)
        m_acc["su_end_succ"] = su_end

        # Unified composite score: balances Zero-Bonk Flat-Chassis Driving + Self-Rescue + Gentle Standup!
        score = (
            m_acc.get("mean_reward", 0.0)
            + 4.0 * m_acc.get("su_upright", 0.0)
            + 3.0 * m_acc.get("resc_upright", 0.0)
            - 22.0 * m_acc.get("fell_frac", 0.0)
            - 40.0 * m_acc.get("drv_bonk_frac", 0.0)
            - 6.0 * m_acc.get("overspeed38_frac", 0.0)
            - 3.5 * m_acc.get("drv_vx_mae", 0.0)
            - 0.45 * m_acc.get("drv_pitch_deg", 0.0)
            - 0.15 * max(0.0, m_acc.get("su_peak_tl", 0.0) - 24.0)
        )
        rec = dict(
            upd=upd, env_steps=total_env_steps, sps=round(sps, 0),
            elapsed_s=round(time.time() - start_time, 1),
            lr=lr_actor, kl=round(mean_kl, 5),
            std=np.round(actor.std6().detach().cpu().numpy(), 3).tolist(),
            v_loss=round(float(np.mean(vloss_vals)), 4),
            score=round(score, 4),
            **{k: round(v, 4) for k, v in m_acc.items()},
        )
        history.append(rec)

        if upd == 1 or upd % args.log_every == 0 or upd == args.updates:
            print(
                f"upd={upd:4d}/{args.updates} {total_env_steps/1e6:5.2f}M sps={sps:6.0f} | "
                f"rew={m_acc.get('mean_reward',0):+5.2f} fell={m_acc.get('fell_frac',0)*100:4.2f}% "
                f"bonk={m_acc.get('drv_bonk_frac',0)*100:4.2f}% "
                f"vx={m_acc.get('drv_vx_mae',0):.3f} d_p={m_acc.get('drv_pitch_deg',0):4.1f}(p95={m_acc.get('drv_pitch_p95',0):4.1f}) "
                f"q_p={m_acc.get('quiet_pitch_deg',0):4.1f} | "
                f"RESC={m_acc.get('resc_upright',0)*100:4.1f}% SU={m_acc.get('su_upright',0)*100:4.1f}% "
                f"tl={m_acc.get('su_peak_tl',0):4.1f}Nm qdw95={m_acc.get('su_peak_qdw',0):4.1f} "
                f"ov38={m_acc.get('overspeed38_frac',0)*100:4.2f}% | kl={mean_kl:.4f}",
                flush=True,
            )

        if upd > args.critic_warmup + 25 and score > best_score:
            best_score = score
            meta = dict(profile=args.profile, upd=upd, env_steps=total_env_steps, score=score, metrics=rec)
            torch.save(actor.export_dropin_dict(meta), out_dir / "best_e0_rescue.pt")

        if upd % args.save_every == 0 or upd == args.updates:
            meta = dict(profile=args.profile, upd=upd, env_steps=total_env_steps, score=score, metrics=rec)
            torch.save(actor.export_dropin_dict(meta), out_dir / f"ckpt_upd{upd:04d}.pt")
            (out_dir / "metrics_history.json").write_text(json.dumps(history, indent=2), encoding="utf-8")

    final_meta = dict(profile=args.profile, upd=args.updates, env_steps=total_env_steps, best_score=best_score, last=history[-1])
    torch.save(actor.export_dropin_dict(final_meta), out_dir / "final_e0_rescue.pt")
    (out_dir / "metrics_history.json").write_text(json.dumps(history, indent=2), encoding="utf-8")
    (out_dir / "SAFE_CLOSED.json").write_text(
        json.dumps(dict(status="ok", profile=args.profile, updates=args.updates, best_score=best_score, elapsed_s=round(time.time() - start_time, 1)), indent=2),
        encoding="utf-8",
    )
    print(f"[DONE] Saved best_e0_rescue.pt (score={best_score:.4f}) & final_e0_rescue.pt to {out_dir}", flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--xml", required=True)
    ap.add_argument("--init-ckpt", required=True)
    ap.add_argument("--teacher-ckpt", default="")
    ap.add_argument("--anchor-coef", type=float, default=0.0)
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--cache-dir", default="")
    ap.add_argument("--profile", default="real_focused", choices=["real_focused", "wide_robust"])
    ap.add_argument("--device", default="cuda:0")
    ap.add_argument("--num-envs", type=int, default=4096)
    ap.add_argument("--horizon", type=int, default=40)
    ap.add_argument("--episode-len", type=int, default=450)
    ap.add_argument("--updates", type=int, default=600)
    ap.add_argument("--critic-warmup", type=int, default=10)
    ap.add_argument("--epochs", type=int, default=4)
    ap.add_argument("--minibatches", type=int, default=8)
    ap.add_argument("--gamma", type=float, default=0.992)
    ap.add_argument("--gae-lambda", type=float, default=0.95)
    ap.add_argument("--clip-eps", type=float, default=0.18)
    ap.add_argument("--target-kl", type=float, default=0.011)
    ap.add_argument("--lr", type=float, default=8e-5)
    ap.add_argument("--lr-min", type=float, default=1.5e-5)
    ap.add_argument("--lr-max", type=float, default=2.2e-4)
    ap.add_argument("--ent-coef", type=float, default=0.0018)
    ap.add_argument("--seed", type=int, default=20261235)
    ap.add_argument("--log-every", type=int, default=25)
    ap.add_argument("--save-every", type=int, default=150)
    args = ap.parse_args()
    train(args)


if __name__ == "__main__":
    main()
