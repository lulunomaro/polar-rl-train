"""4,096-World Real-to-Sim R2S-DR v2 Masked PPO Trainer for Non-Gimbal MOD4v3 `StairWarpExpert`.

Warm-starts directly from 11月24日 `E_stair_nav4d_1124.pt` (`StairWarpExpert`, 459D -> 6D) with frozen
blind stair `trunk` and ALL 4D-perception adaptation heads (`cond_mlp`, `hist_conv`, `terrain_delta`,
`hs_conv`, `hs_delta`) trainable, using our champion Real-to-Sim `E0` (`deliverable/e0.pt`) for approach/handoff!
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
import traceback

import torch
import warp as wp

HERE = Path(__file__).resolve().parent
for p in (
    HERE,
    Path("/home/lc01/Zonglin Li/zonglin2/tasks/MOD4V4_POSTTRAIN_20261204/donor_code"),
    Path("/home/lc01/Zonglin Li/zonglin2/tasks/MOD4V4_POSTTRAIN_20261204/src_donor"),
    Path(r"F:\RMPOLAR-RL\MOD4V4_POSTTRAIN_20261204\src_donor"),
):
    if p.is_dir() and str(p) not in sys.path:
        sys.path.insert(0, str(p))
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

from mod4v3_r2s_stair_warp_gpu import Mod4v3R2SStairWarpEnv
from stair_warp_model import StairWarpExpert
from train_e0_r2s_rescue_ppo import SymmetricE0Actor
from unified_policies import AsymmetricValue, sample_symmetric_action, symmetric_action_log_prob


def put(path: Path, obj: dict):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".partial")
    tmp.write_text(json.dumps(obj, indent=2), encoding="utf-8")
    tmp.replace(path)


def build_stair_r2s(stair_donor_path: Path, init_ckpt_path: Path) -> StairWarpExpert:
    donor_payload = torch.load(stair_donor_path, map_location="cpu", weights_only=False)
    ckpt = torch.load(init_ckpt_path, map_location="cpu", weights_only=False)
    sd = ckpt.get("actor", ckpt)
    has_hs = any(k.startswith("hs_delta.") for k in sd)
    actor = StairWarpExpert(donor_payload, enable_hs_residual=has_hs)
    actor.load_state_dict(sd, strict=True)
    actor.trunk.requires_grad_(False)
    actor.cond_mlp.requires_grad_(True)
    actor.hist_conv.requires_grad_(True)
    actor.terrain_delta.requires_grad_(True)
    if actor.enable_hs_residual:
        actor.hs_conv.requires_grad_(True)
        actor.hs_delta.requires_grad_(True)
    return actor


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--xml", type=Path, required=True)
    ap.add_argument("--cache-dir", type=Path, required=True)
    ap.add_argument("--e0-ckpt", type=Path, required=True)
    ap.add_argument("--stair-donor", type=Path, required=True)
    ap.add_argument("--init-stair", type=Path, required=True)
    ap.add_argument("--profile", choices=("real_focused", "wide_robust"), default="real_focused")
    ap.add_argument("--envs", type=int, default=4096)
    ap.add_argument("--seconds", type=int, default=900)
    ap.add_argument("--lr", type=float, default=1.6e-4)
    ap.add_argument("--seed", type=int, default=20261205)
    ap.add_argument("--device", type=str, default="cuda:0")
    args = ap.parse_args()

    torch.set_num_threads(1)
    torch.manual_seed(args.seed)
    device = args.device
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    print(f"[STAIR-R2S] Starting profile={args.profile} envs={args.envs} seconds={args.seconds} lr={args.lr} device={device}", flush=True)

    e0 = SymmetricE0Actor().to(device)
    e0.load_from_e0_ckpt(args.e0_ckpt)
    e0.eval()

    actor = build_stair_r2s(args.stair_donor, args.init_stair).to(device)
    trainable_actor = [p for p in actor.parameters() if p.requires_grad]
    n_train = sum(p.numel() for p in trainable_actor)
    print(f"[STAIR-R2S] Loaded StairWarpExpert from {args.init_stair.name} ({n_train:,} trainable params, hs={actor.enable_hs_residual})", flush=True)

    env = Mod4v3R2SStairWarpEnv(
        args.xml,
        args.cache_dir,
        e0,
        num_envs=args.envs,
        device=device,
        seed=args.seed,
        profile=args.profile,
    )
    critic = AsymmetricValue(459 + env.extra().shape[1]).to(device)

    # Quick 120-step zero-update sanity probe before PPO
    t_p0 = time.time()
    actor.eval()
    for _ in range(120):
        with torch.no_grad():
            x = env.actor_input()
            a = actor(x)
            env.step(a)
    probe_stats = env.statistics()
    print(f"[PROBE-0] 120 steps in {time.time() - t_p0:.1f}s ({120 * args.envs / max(time.time() - t_p0, 1e-3):.0f} ctrl/s) baseline={json.dumps(probe_stats)}", flush=True)

    init_std = [0.095, 0.095, 0.095, 0.095, 0.145, 0.145]
    logstd = torch.nn.Parameter(torch.tensor(init_std, dtype=torch.float32, device=device).log())
    opt_actor = torch.optim.Adam([{"params": trainable_actor, "lr": args.lr}, {"params": [logstd], "lr": args.lr * 0.5}])
    opt_critic = torch.optim.Adam(critic.parameters(), lr=3.5e-4)

    rollout_len = 28
    warmup_iters = 8
    start = time.time()
    hard = start + args.seconds
    next_save = 180.0
    best_score = -1.0
    iteration = 0
    steps = 0
    from collections import deque
    win_hist = deque(maxlen=5)

    def save_ckpt(name: str, stats_snap: dict):
        payload = dict(
            format="mod4v3_r2s_stair_v1",
            profile=args.profile,
            actor=actor.state_dict(),
            logstd=logstd.detach().cpu(),
            metadata=dict(
                iteration=iteration,
                steps=steps,
                elapsed_s=round(time.time() - start, 1),
                profile=args.profile,
                stats=stats_snap,
            ),
        )
        p = out_dir / name
        tmp = p.with_suffix(".partial")
        torch.save(payload, tmp)
        tmp.replace(p)
        return p

    while time.time() < hard - 20.0 and not (out_dir / "REQUEST_STOP").exists():
        elapsed = time.time() - start
        frac = min(1.0, elapsed / max(float(args.seconds), 1.0))
        stage = 0 if frac < 0.18 else (1 if frac < 0.42 else (2 if frac < 0.70 else 3))
        env.set_stage(stage)

        lr_mul = 0.22 + 0.78 * 0.5 * (1.0 + math.cos(math.pi * frac))
        opt_actor.param_groups[0]["lr"] = args.lr * lr_mul
        opt_actor.param_groups[1]["lr"] = args.lr * 0.5 * lr_mul
        opt_critic.param_groups[0]["lr"] = 3.5e-4 * lr_mul

        buf = {k: [] for k in ("x", "priv", "act", "logp", "val", "rew", "done", "active")}
        actor.eval()
        critic.eval()
        std_now = logstd.detach().exp()

        for _ in range(rollout_len):
            with torch.no_grad():
                x = env.actor_input().clone()
                priv = torch.cat((x, env.extra()), dim=1).clone()
                active = env.active_mask().clone()
                mean = actor(x)
                sampled = sample_symmetric_action(mean, std_now)
                exec_act = torch.where(active[:, None], sampled, mean)
                logp = symmetric_action_log_prob(exec_act, mean, std_now)
                val = critic(priv)
                _, _, rew, done = env.step(exec_act)
                for k, v in zip(buf, (x, priv, exec_act, logp, val, rew.clone(), done.clone(), active)):
                    buf[k].append(v)
            steps += 1

        with torch.no_grad():
            x_n = env.actor_input()
            next_val = critic(torch.cat((x_n, env.extra()), dim=1))
        gae = torch.zeros_like(next_val)
        adv_list, ret_list = [], []
        for t in reversed(range(rollout_len)):
            nd = (~buf["done"][t]).float()
            delta = buf["rew"][t] + 0.99 * nd * next_val - buf["val"][t]
            gae = delta + 0.99 * 0.95 * nd * gae
            adv_list.insert(0, gae.clone())
            ret_list.insert(0, gae + buf["val"][t])
            next_val = buf["val"][t]

        flat = {k: torch.cat(v, dim=0) for k, v in buf.items()}
        ret = torch.cat(ret_list, dim=0)
        adv = torch.cat(adv_list, dim=0)
        mask = flat["active"]
        sel_adv = adv[mask]
        if sel_adv.numel() > 16:
            adv = (adv - sel_adv.mean()) / sel_adv.std().clamp_min(1e-5)

        actor.train()
        critic.train()
        vloss_sum = 0.0
        aloss_sum = 0.0
        for _ in range(3):
            perm = torch.randperm(ret.shape[0], device=device)
            for mb_ids in perm.chunk(4):
                v_pred = critic(flat["priv"][mb_ids])
                lv = torch.nn.functional.smooth_l1_loss(v_pred, ret[mb_ids], beta=5.0)
                opt_critic.zero_grad(set_to_none=True)
                lv.backward()
                torch.nn.utils.clip_grad_norm_(critic.parameters(), 1.0)
                opt_critic.step()
                vloss_sum += float(lv.detach())

                if iteration < warmup_iters:
                    continue
                chosen = mb_ids[mask[mb_ids]]
                if chosen.numel() < 32:
                    continue
                std_cur = logstd.exp()
                mean_cur = actor(flat["x"][chosen])
                new_logp = symmetric_action_log_prob(flat["act"][chosen], mean_cur, std_cur)
                ratio = (new_logp - flat["logp"][chosen]).clamp(-10.0, 10.0).exp()
                adv_c = adv[chosen]
                surr1 = -adv_c * ratio
                surr2 = -adv_c * ratio.clamp(0.84, 1.16)
                loss_a = torch.maximum(surr1, surr2).mean() - 2.0e-4 * std_cur.log().mean()

                opt_actor.zero_grad(set_to_none=True)
                loss_a.backward()
                torch.nn.utils.clip_grad_norm_([*trainable_actor, logstd], 0.80)
                opt_actor.step()
                with torch.no_grad():
                    logstd[:4].clamp_(math.log(0.015), math.log(0.14))
                    logstd[4:].clamp_(math.log(0.025), math.log(0.24))
                aloss_sum += float(loss_a.detach())

        iteration += 1
        c_now = env.nav_stats.tolist()
        win_hist.append(c_now)
        c_old = win_hist[0] if len(win_hist) >= 2 else [0] * len(c_now)
        w = [c_now[i] - c_old[i] for i in range(len(c_now))]
        pct = lambda s, e: round(100.0 * s / max(e, 1), 1)
        st = dict(
            win_eps=w[0],
            win_succ_pct=pct(w[2], w[0]),
            win_s20_pct=pct(w[5], w[4]),
            win_obl_pct=pct(w[7], w[6]),
            win_dbl_pct=pct(w[9], w[8]),
            win_dist_pct=pct(w[11], w[10]),
            win_nom_pct=pct(w[13], w[12]),
            dr_stage=stage,
            active_envs=int(env.stair_active_mask.sum()),
        )
        elapsed = time.time() - start
        if iteration <= 3 or iteration % 5 == 0:
            print(
                f"[IT {iteration:03d} | {elapsed:5.0f}s | stg={stage} | ep={w[0]:4d}] "
                f"succ={st['win_succ_pct']:5.1f}% (s20={st['win_s20_pct']:4.1f}% obl={st['win_obl_pct']:4.1f}% "
                f"dbl={st['win_dbl_pct']:4.1f}% dist={st['win_dist_pct']:4.1f}% nom={st['win_nom_pct']:4.1f}%) "
                f"rew={float(flat['rew'].mean()):+.3f} vL={vloss_sum/12:.3f} std={[round(x,3) for x in logstd.detach().exp().tolist()[:2]+logstd.detach().exp().tolist()[4:5]]}",
                flush=True,
            )
            put(out_dir / "LATEST.json", dict(iteration=iteration, elapsed_s=round(elapsed, 1), stats=st))

        # Track best checkpoint once in DR stage >= 2 with robust episode count & zero nominal regression
        if stage >= 2 and w[0] >= 400:
            score = (
                0.30 * st["win_succ_pct"]
                + 0.30 * st["win_dbl_pct"]
                + 0.18 * st["win_s20_pct"]
                + 0.12 * st["win_dist_pct"]
                + 0.10 * st["win_nom_pct"]
            )
            if score > best_score:
                best_score = score
                save_ckpt("model_best.pt", st)
                print(f"  >>> NEW BEST score={score:.1f} saved to model_best.pt", flush=True)

        if elapsed >= next_save:
            save_ckpt(f"model_{int(round(next_save // 60)):03d}m.pt", st)
            next_save += 180.0

    final_st = st
    save_ckpt("model_final.pt", final_st)
    print(f"[DONE] profile={args.profile} iters={iteration} best_score={best_score:.1f} final={json.dumps(final_st)}", flush=True)


if __name__ == "__main__":
    main()
