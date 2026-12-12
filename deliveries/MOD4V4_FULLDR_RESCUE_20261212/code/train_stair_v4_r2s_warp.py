"""Stage 2 Entry Script: 2,048-World Full SCUT DR PPO for `E_stair_v4_r2s`."""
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

from mod4v4_r2s_models import AsymmetricValue, SymmetricE0V4R2S, build_stair_v4
from mod4v4_r2s_plant import find_plant_dir
from mod4v4_r2s_ppo import put, run_ppo_r2s
from mod4v4_stair_fulldr_warp_gpu import StairV4FullDRWarpGpu


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("job", type=Path)
    ap.add_argument("--e0-ckpt", type=Path, required=True)
    ap.add_argument("--init-ckpt", type=Path, default=None)
    ap.add_argument("--seconds", type=int, default=0)
    ap.add_argument("--probe", type=Path, default=None)
    ap.add_argument("--envs", type=int, default=2048)
    ap.add_argument("--lr", type=float, default=1.4e-4)
    args = ap.parse_args()

    torch.set_num_threads(1)
    torch.manual_seed(20261212)
    wp.config.kernel_cache_dir = str(BASE_ROOT / "cache/warp")

    weights_dir = ROOT / "weights"
    e0_p = torch.load(weights_dir / "e0.pt", map_location="cpu", weights_only=False)
    e0_b = torch.load(weights_dir / "e0_base.pt", map_location="cpu", weights_only=False)
    e0 = SymmetricE0V4R2S(e0_p, e0_b).load_v4_or_r2s_checkpoint(args.e0_ckpt, map_location="cpu").eval()

    st_init = args.init_ckpt if (args.init_ckpt is not None and args.init_ckpt.is_file()) else (weights_dir / "E_stair_v4.pt")
    actor = build_stair_v4(weights_dir / "stair_donor.pt", init_1124_path=st_init)
    print(f"Initialized StairWarpExpert from {st_init} with E0={args.e0_ckpt}", flush=True)

    plant_dir = find_plant_dir(BASE_ROOT / "plant/MOD4v4_20261204")
    env = None
    closed = False
    err_txt = None
    try:
        env = StairV4FullDRWarpGpu(args.envs, 20261212, e0, plant_dir, ROOT / "cache/stair_v4_r2s_warp")
        critic = AsymmetricValue(459 + env.extra().shape[1])
        run_ppo_r2s(
            env, actor, critic, args.job,
            seconds=args.seconds, kind="stair", probe_dir=args.probe,
            donor_meta=dict(asset="MOD4v4_20261204_SCUT_FULLDR", init=st_init.name, e0=args.e0_ckpt.name),
            lr_actor=args.lr, lr_critic=3.5e-4, rollout_len=24, warmup_iters=8,
            save_interval_s=180.0, anchor_weight=0.005,
            init_std=[0.048, 0.048, 0.048, 0.048, 0.085, 0.085],
            min_std=(0.015, 0.025), max_std=(0.14, 0.24), entropy_coef=2.5e-4,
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
        put(args.job / "SAFE_CLOSED.json", dict(scene_closed=closed, cuda_synchronized=True, epoch=time.time(), worker_finished=True, error=err_txt))


if __name__ == "__main__":
    main()
