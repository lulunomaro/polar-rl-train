"""Entry Script: 2,048-World Full SCUT DR + Zero-Drift + Full-Posture Random Fallen Self-Rescue PPO for `E0_v4_r2s`."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import sys
import time
import traceback

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
BASE_ROOT = Path(os.environ.get("MOD4V4_BASE_ROOT", r"F:\RMPOLAR-RL\MOD4V4_POSTTRAIN_20261204"))
for p in (HERE, BASE_ROOT / "code", BASE_ROOT / "src_donor", BASE_ROOT / "donor_code"):
    if p.is_dir() and str(p) not in sys.path:
        sys.path.insert(0, str(p))
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

import torch
import warp as wp

from mod4v4_e0_fulldr_rescue_warp_gpu import E0V4FullDRRescueWarpGpu
from mod4v4_r2s_models import AsymmetricValue, SymmetricE0V4R2S
from mod4v4_r2s_plant import DEFAULT_ACTIVE_PPO, build_ik_bank_v4, find_plant_dir
from mod4v4_r2s_ppo import build_standing_jac_bank, put, run_ppo_r2s


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("job", type=Path)
    ap.add_argument("--mode", type=str, default="upright", choices=("upright", "rescue", "mixed"))
    ap.add_argument("--seconds", type=int, default=0)
    ap.add_argument("--probe", type=Path, default=None)
    ap.add_argument("--envs", type=int, default=2048)
    ap.add_argument("--lr", type=float, default=3.5e-4)
    ap.add_argument("--jac-weight", type=float, default=0.12)
    ap.add_argument("--init-ckpt", type=Path, default=None)
    ap.add_argument("--anchor-weight", type=float, default=None)
    ap.add_argument("--rescue-std", type=float, default=0.22)
    args = ap.parse_args()

    torch.set_num_threads(1)
    torch.manual_seed(20261212)
    wp.config.kernel_cache_dir = str(BASE_ROOT / "cache/warp")

    weights_dir = ROOT / "weights"
    e0_payload = torch.load(weights_dir / "e0.pt", map_location="cpu", weights_only=False)
    e0_base_payload = torch.load(weights_dir / "e0_base.pt", map_location="cpu", weights_only=False)
    actor = SymmetricE0V4R2S(e0_payload, e0_base_payload)

    init_path = args.init_ckpt if (args.init_ckpt is not None and args.init_ckpt.is_file()) else (weights_dir / "E0_v4.pt")
    actor.load_v4_or_r2s_checkpoint(init_path, map_location="cpu")

    # Clean decoupled branch freezing:
    # - upright: train upright branch ONLY (res_skip + res_mlp) with Nyquist + Zero-Drift Jacobian barrier!
    # - rescue : freeze upright branch (0.000000 drift on standing/spin/tunnel!) & train rescue_skip + rescue_mlp!
    if args.mode == "upright":
        actor.rescue_skip.requires_grad_(False)
        actor.rescue_mlp.requires_grad_(False)
        actor.res_skip.requires_grad_(True)
        actor.res_mlp.requires_grad_(True)
    elif args.mode == "rescue":
        actor.res_skip.requires_grad_(False)
        actor.res_mlp.requires_grad_(False)
        actor.rescue_skip.requires_grad_(True)
        actor.rescue_mlp.requires_grad_(True)
    print(f"Initialized SymmetricE0V4R2S ({args.mode}) from {init_path}", flush=True)

    plant_dir = find_plant_dir(BASE_ROOT / "plant/MOD4v4_20261204")
    ik_bank = build_ik_bank_v4(plant_dir, ROOT / "cache/ik_bank_v4.npz")

    env = None
    closed = False
    err_txt = None
    try:
        env = E0V4FullDRRescueWarpGpu(args.envs, 20261212, plant_dir, ROOT / "cache/e0_v4_r2s_warp", mode=args.mode)
        jac_bank = build_standing_jac_bank(ik_bank, env.idx["ppo_qadr"], DEFAULT_ACTIVE_PPO, env.device) if args.mode != "rescue" else None
        critic = AsymmetricValue(35 + env.extra().shape[1])
        run_ppo_r2s(
            env,
            actor,
            critic,
            args.job,
            seconds=args.seconds,
            kind="e0",
            probe_dir=args.probe,
            donor_meta=dict(
                asset="MOD4v4_20261204_HW300N80_FULLDR_SCUT_RESCUE",
                mode=args.mode,
                engine=f"mujoco_warp_{args.envs}",
                init=str(init_path.name),
            ),
            lr_actor=args.lr,
            lr_critic=6.0e-4 if args.mode != "rescue" else 8.0e-4,
            rollout_len=24 if args.mode != "rescue" else 48,
            warmup_iters=6 if args.mode != "rescue" else 12,
            save_interval_s=150.0,
            anchor_weight=(args.anchor_weight if args.anchor_weight is not None else (0.0 if args.mode != "rescue" else 0.06)),
            jac_obs_bank=jac_bank,
            jac_weight=args.jac_weight if args.mode != "rescue" else 0.0,
            init_std=[0.075, 0.075, 0.075, 0.075, 0.14, 0.14] if args.mode != "rescue" else [args.rescue_std] * 4 + [args.rescue_std * 1.55] * 2,
            min_std=(0.018, 0.030) if args.mode != "rescue" else (0.04, 0.07),
            max_std=(0.250, 0.450) if args.mode != "rescue" else (0.55, 0.85),
            entropy_coef=4.0e-4 if args.mode != "rescue" else 4.0e-4,
            symmetric_explore=(args.mode == "rescue"),
            gamma=0.99 if args.mode != "rescue" else 0.992,
        )
        closed = True
    except BaseException:
        err_txt = traceback.format_exc()
        args.job.mkdir(parents=True, exist_ok=True)
        (args.job / "ERROR.txt").write_text(err_txt, encoding="utf-8")
        raise
    finally:
        torch.cuda.synchronize()
        del env
        torch.cuda.empty_cache()
        args.job.mkdir(parents=True, exist_ok=True)
        put(
            args.job / "SAFE_CLOSED.json",
            dict(scene_closed=closed, cuda_synchronized=True, epoch=time.time(), worker_finished=True, error=err_txt),
        )


if __name__ == "__main__":
    main()
