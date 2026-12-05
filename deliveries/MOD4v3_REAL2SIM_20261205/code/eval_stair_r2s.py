"""Rigorous Full-Mesh CPU MuJoCo Multi-Arena Stair Acceptance Evaluator (30 Cases = 3 Plants x 10 Scenarios).

Evaluates any `StairWarpExpert` checkpoint paired with our Real-to-Sim Champion `E0` (`deliverable/e0.pt`)
across ALL 3 hardware plants (`REAL_NX_1204`, `REAL_NX_ADVERSARIAL_V2`, `NOMINAL_CAD`) and 10 full-mesh
official arena stair tests (single 200mm low/tall/fast, +-25 deg oblique, 110mm curb, 400mm continuous
double stairs west & east, and live RMUL2027 3v3 A* highland assault!).
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import sys

import numpy as np
import torch

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from mod4v3_full_nav_sim import Mod4v3FullNavSimulation, Mod4v3UnifiedPolicy

STAIR_CASES = [
    ("step20_calm",     "step_20",             0, 0.90, 0.28, 280, 0.18, "drive"),
    ("step20_fast",     "step_20",             0, 1.60, 0.28, 260, 0.18, "drive"),
    ("step20_tall",     "step_20",             0, 1.15, 0.36, 280, 0.18, "drive"),
    ("step20_low",      "step_20",             0, 1.15, 0.24, 280, 0.18, "drive"),
    ("oblique_pos25",   "oblique_20",          0, 1.15, 0.28, 300, 0.18, "drive"),
    ("oblique_neg25",   "oblique_20_negative", 0, 1.15, 0.28, 300, 0.18, "drive"),
    ("curb_11",         "curb_11",             0, 1.20, 0.28, 260, 0.09, "drive"),
    ("double400_west",  "rm27_west_400",       0, 1.25, 0.28, 420, 0.36, "drive"),
    ("double400_east",  "rm27_east_400",       0, 1.25, 0.28, 420, 0.36, "drive"),
    ("rmul_assault",    "suite_rmul2027",      0, 1.15, 0.28, 420, 0.18, "nav"),
]


def eval_stair_ckpt(ckpt_path: Path | None, label: str, plants=("REAL_NX_1204", "REAL_NX_ADVERSARIAL_V2", "NOMINAL_CAD")) -> dict:
    pol = Mod4v3UnifiedPolicy()
    if ckpt_path is not None:
        ck = torch.load(ckpt_path, map_location="cpu", weights_only=False)
        sd = ck.get("actor", ck)
        pol.stair.load_state_dict(sd, strict=True)
        pol.stair.eval()

    report = dict(label=label, ckpt=str(ckpt_path) if ckpt_path else "OLD_1124", plants={})
    total_pass = 0
    total_cases = 0

    for pk in plants:
        sim = Mod4v3FullNavSimulation(pol, plant_key=pk, sensor_mode="mid360_fusion", enable_log=False)
        p_rows = {}
        p_pass = 0
        for cname, course, sp, v_cmd, h_cmd, n_ticks, target_gz, mode in STAIR_CASES:
            sim.load_scene(course, spawn_idx=sp, height=h_cmd)
            sim.max_vx = v_cmd
            if mode == "nav":
                sim.navigate_to(-2.5, 0.8, v_cmd)
            max_p = 0.0
            max_r = 0.0
            max_qdw = 0.0
            max_gz = 0.0
            estair_ticks = 0
            top_ticks = 0
            brake_ticks = 0
            fell = False
            for t in range(n_ticks):
                if mode == "nav":
                    sim.step(set())
                else:
                    # Drive forward onto top deck; once cleanly on top (0.5s), release W & verify stable braking on top deck!
                    if brake_ticks > 0:
                        keys = set()
                        brake_ticks += 1
                    else:
                        keys = {"w"} if t < (n_ticks - 50) else set()
                    sim.step(keys)
                lm = sim.last_metrics
                x, y, _ = sim.pose()
                gz = sim.ground_z(x, y)
                max_gz = max(max_gz, gz)
                max_p = max(max_p, abs(lm["pitch_deg"]))
                max_r = max(max_r, abs(lm["roll_deg"]))
                max_qdw = max(max_qdw, lm["qdw"])
                if sim.route["e1"] > 0.5:
                    estair_ticks += 1
                if abs(lm["pitch_deg"]) > 62.0 or abs(lm["roll_deg"]) > 52.0 or lm["body_height"] < 0.08:
                    fell = True
                    break
                if mode != "nav":
                    if gz >= target_gz and lm["up_now"]:
                        top_ticks += 1
                        if top_ticks >= 25 and brake_ticks == 0:
                            brake_ticks = 1
                    else:
                        if brake_ticks == 0:
                            top_ticks = 0
                    if brake_ticks >= 55:
                        break
            xf, yf, _ = sim.pose()
            gz_f = sim.ground_z(xf, yf)
            up_f = bool(sim.last_metrics["up_now"])
            passed = (not fell) and up_f and (gz_f >= target_gz)
            if passed:
                p_pass += 1
                total_pass += 1
            total_cases += 1
            p_rows[cname] = dict(
                passed=passed, fell=fell, up=up_f,
                gz_final=round(gz_f, 3), gz_max=round(max_gz, 3), target_gz=target_gz,
                max_pitch=round(max_p, 1), max_roll=round(max_r, 1), max_qdw=round(max_qdw, 1),
                estair_ticks=estair_ticks,
            )
            tag = "PASS" if passed else ("FELL" if fell else "FAIL")
            print(f"  [{label:14s} | {pk:22s}] {cname:15s}: {tag} gz={gz_f:.2f}/{target_gz:.2f} maxP={max_p:4.1f} maxR={max_r:4.1f} qdw={max_qdw:4.1f} e1={estair_ticks:3d}", flush=True)
        report["plants"][pk] = dict(passed=p_pass, total=len(STAIR_CASES), cases=p_rows)
        print(f"==> {label} on {pk}: {p_pass}/{len(STAIR_CASES)} PASSED\n", flush=True)

    report["total_passed"] = total_pass
    report["total_cases"] = total_cases
    return report


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ckpts", nargs="*", default=[])
    ap.add_argument("--include-old", action="store_true")
    ap.add_argument("--out", type=Path, default=ROOT / "reports" / "REAL2SIM_STAIR_30CASE_REPORT.json")
    args = ap.parse_args()

    all_rep = {}
    if args.include_old:
        all_rep["OLD_1124"] = eval_stair_ckpt(None, "OLD_1124")
    for item in args.ckpts:
        if "=" in item:
            lbl, path_s = item.split("=", 1)
        else:
            p = Path(item)
            lbl, path_s = p.stem, item
        all_rep[lbl] = eval_stair_ckpt(Path(path_s), lbl)

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(all_rep, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"Saved report to {args.out}", flush=True)


if __name__ == "__main__":
    main()
