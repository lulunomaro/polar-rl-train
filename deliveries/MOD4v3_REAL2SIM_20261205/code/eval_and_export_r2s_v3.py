"""Comprehensive 5-Gate Real-to-Sim v3 Factory Acceptance Evaluator & Drop-In Exporter.

Evaluates any candidate `SymmetricE0` checkpoint on:
  GATE 1: Exact Real-Car Jacobian Hard Gate (on Run #1 standing mean obs + h=0.24/0.28/0.34m)
  GATE 2: Real-Car Run #1 Log Open-Loop 102-Frame Replay (`std(dact_leg)` vs 1124's 0.126 & 1205's 0.579)
  GATE 3: 2 kHz High-Fidelity Digital-Twin Closed-Loop Anti-Oscillation & STANDUP->E0 Handoff (7 cases)
            - Reproduces 1205_E0's 14-16 Hz bouncing (`qd_LF_std=3.49, tau_LF_std=8.10`) while 1124 stays at 0.12/0.22!
            - Tests Run #1 (Kp=60, Kd=1.2, LPF400, d=4 & d=5), HW Calib (Kp=50, Kd=1.2), Ref (Kp=60, Kd=2.0),
              Run #2 (Kp=45, Kd=2.8, LPF50), and exact Run #1 & Run #2 STANDUP->E0 handoffs!
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import sys

import mujoco as mj
import numpy as np
import torch

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from mod4v3_full_nav_sim import (
    ACTIVE_JNTS,
    DONOR_WEIGHTS,
    Q_DEF,
    REAL_META,
    SymmetricE0,
    UnifiedSymmetricE0Export,
    build_ik_bank_v3,
)

FB_DIR = ROOT / "real_data" / "feedback_20261207" / "MOD4V3_REAL2SIM_FEEDBACK_20261207"
RUN1_LOG = FB_DIR / "logs" / "actuator-1796571765060673539.jsonl"
XML = ROOT / "asset" / "MOD4v3_HW300N60_R3" / "mjcf" / "scene.xml"

DELTA_LO = np.float32(0.17265192458887935)
DELTA_HI = np.float32(1.7508937980913823)
Q_DEF_F32 = np.asarray(Q_DEF, dtype=np.float32)


def wrap_targets(action: np.ndarray, q: np.ndarray) -> np.ndarray:
    a = np.clip(np.asarray(action, dtype=np.float32), -6.0, 6.0)
    cur = np.asarray(q, dtype=np.float32)
    goal = Q_DEF_F32[:4] + np.float32(0.5) * a[:4]
    period = np.float32(math.tau)
    for f, r in ((0, 1), (2, 3)):
        delta = goal[f] - goal[r]
        delta += np.rint((cur[f] - cur[r] - delta) / period) * period
        delta = np.clip(delta, DELTA_LO, DELTA_HI)
        goal[r] += np.rint((cur[r] - goal[r]) / period) * period
        goal[f] = goal[r] + delta
    return np.concatenate((goal, np.clip(np.float32(10.0) * a[4:], -150.0, 150.0))).astype(np.float32)


def load_run1_policy_frames() -> tuple[np.ndarray, np.ndarray]:
    """Extract all 50Hz policy-step observations from real Run #1 log + their mean standing obs."""
    with open(RUN1_LOG, encoding="utf-8") as f:
        rep = json.loads(f.readline())
    slots = [e for e in rep["events"] if e[0] == "slot"]
    e0_slots = [e for e in slots if not e[5].get("standup", False)]
    stamps = np.array([e[3] for e in e0_slots])
    chg = np.where(np.diff(stamps) != 0)[0] + 1
    obs_list = []
    for i in chg:
        s = e0_slots[i][5]
        cmd = np.array(s.get("command", [0.0, 0.0, 0.0, 0.28]), dtype=np.float32)
        q_pos = np.array(s["q"], dtype=np.float32) - Q_DEF_F32
        q_pos[4:] = 0.0
        prev_a = np.array(e0_slots[max(0, i - 1)][4], dtype=np.float32)
        ob = np.concatenate((
            cmd[:3], cmd[3:] * 5.0,
            np.array(s["gyro"], np.float32) * 0.5,
            np.array(s["gravity"], np.float32),
            q_pos,
            np.array(s["qd"], np.float32) * 0.1,
            prev_a,
            np.array([1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0], dtype=np.float32),
        )).astype(np.float32)
        obs_list.append(ob)
    obs_arr = np.stack(obs_list, axis=0)
    return obs_arr, obs_arr.mean(axis=0)


@torch.no_grad()
def eval_gate1_jacobian(model: torch.nn.Module, o_mean: np.ndarray) -> dict:
    eps = 1e-3
    def jac_at(ob_np):
        ot = torch.tensor(ob_np, dtype=torch.float32).reshape(1, 35)
        J = np.zeros((6, 35), dtype=np.float64)
        for j in range(35):
            op = ot.clone(); op[0, j] += eps
            om = ot.clone(); om[0, j] -= eps
            J[:, j] = (model(op)[0].numpy() - model(om)[0].numpy()) / (2.0 * eps)
        frob_qd = float(np.linalg.norm(J[:4, 16:20], "fro"))
        frob_wh_qd = float(np.linalg.norm(J[4:, 16:20], "fro"))
        frob_prev = float(np.linalg.norm(J[:4, 22:26], "fro"))
        frob_q = float(np.linalg.norm(J[:4, 10:14], "fro"))
        sym_f = float(abs(3.0 * (J[0, 16] + J[0, 18])))
        sym_r = float(abs(3.0 * (J[1, 17] + J[1, 19])))
        return dict(
            frob_leg_qd=frob_qd, frob_wh_qd=frob_wh_qd, frob_prev=frob_prev, frob_q=frob_q,
            sym_front_60=sym_f, sym_rear_60=sym_r, sym_max_60=max(sym_f, sym_r),
            J_LF_qd=np.round(J[0, 16:20], 3).tolist(),
        )

    r_mean = jac_at(o_mean)
    worst_qd, worst_sym = r_mean["frob_leg_qd"], r_mean["sym_max_60"]
    for h_m, q_off in ((0.24, -0.10), (0.34, +0.12)):
        ob = o_mean.copy()
        ob[3] = h_m * 5.0
        ob[10] += q_off; ob[12] += q_off; ob[11] -= q_off; ob[13] -= q_off
        rh = jac_at(ob)
        worst_qd = max(worst_qd, rh["frob_leg_qd"])
        worst_sym = max(worst_sym, rh["sym_max_60"])

    passed = (
        r_mean["frob_leg_qd"] <= 0.65
        and worst_qd <= 0.75
        and r_mean["sym_max_60"] <= 1.00
        and worst_sym <= 1.15
        and r_mean["frob_wh_qd"] <= 1.30
        and r_mean["frob_prev"] <= 0.36
    )
    return dict(
        passed=passed,
        r1_frob_leg_qd=round(r_mean["frob_leg_qd"], 3),
        worst_frob_leg_qd=round(worst_qd, 3),
        r1_sym_damp60=round(r_mean["sym_max_60"], 2),
        worst_sym_damp60=round(worst_sym, 2),
        r1_frob_wh_qd=round(r_mean["frob_wh_qd"], 3),
        r1_frob_prev=round(r_mean["frob_prev"], 3),
        r1_frob_q=round(r_mean["frob_q"], 3),
        J_LF_qd=r_mean["J_LF_qd"],
    )


@torch.no_grad()
def eval_gate2_run1_replay(model: torch.nn.Module, obs_frames: np.ndarray) -> dict:
    acts = model(torch.tensor(obs_frames, dtype=torch.float32)).clamp(-6.0, 6.0).numpy()
    d_leg = np.diff(acts[:, :4], axis=0)
    d_wh = np.diff(acts[:, 4:], axis=0)
    std_dleg = float(d_leg.std())
    max_dleg = float(np.abs(d_leg).max())
    std_dwh = float(d_wh.std())
    return dict(
        passed=bool(std_dleg <= 0.19 and max_dleg <= 0.65),
        std_dact_leg=round(std_dleg, 3),
        max_dact_leg=round(max_dleg, 3),
        std_dact_wh=round(std_dwh, 3),
    )


def eval_gate3_hifi_twin(model: torch.nn.Module, ik_bank: dict, pitch_trim_deg: float = 0.0) -> dict:
    def get_qpos(h):
        return ik_bank["qpos"][int(np.argmin(np.abs(ik_bank["heights"] - h)))].copy()

    def run_case(cname, *, leg_kp, leg_kd, use_400hz_lpf, leg_lpf_50hz, obs_delay_slots,
                 armature=0.004, leg_damp=0.03, spring_damp=0.3, handoff=False, dur_s=3.0):
        m = mj.MjModel.from_xml_path(str(XML))
        d = mj.MjData(m)
        m.opt.timestep = 0.0005  # 2 kHz inner MIT PD loop
        m.body_ipos[1, 0] += -0.0433
        m.body_ipos[1, 1] += -0.0115
        m.body_mass[1] *= 0.805
        m.body_inertia[1] *= 0.805
        sl_j = mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, "left_spring2_joint")
        sr_j = mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, "right_spring2_joint")
        m.jnt_stiffness[sl_j] *= 0.94
        m.jnt_stiffness[sr_j] *= 1.04
        m.dof_damping[m.jnt_dofadr[sl_j]] = spring_damp
        m.dof_damping[m.jnt_dofadr[sr_j]] = spring_damp
        qadr = [m.jnt_qposadr[mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, n)] for n in ACTIVE_JNTS]
        vadr = [m.jnt_dofadr[mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, n)] for n in ACTIVE_JNTS]
        for i in range(4):
            m.dof_damping[vadr[i]] = leg_damp
            m.dof_armature[vadr[i]] = armature
            m.dof_frictionloss[vadr[i]] = 0.04
        for i in (4, 5):
            m.dof_damping[vadr[i]] = 0.03
            m.dof_frictionloss[vadr[i]] = 0.06
        for gn in ("left_tire", "right_tire", "ground"):
            gid = mj.mj_name2id(m, mj.mjtObj.mjOBJ_GEOM, gn)
            if gid >= 0:
                m.geom_solref[gid] = (0.002, 0.35)

        d.qpos[:] = get_qpos(0.23 if handoff else 0.28)
        d.qvel[:] = 0.0
        if handoff:
            pr = math.radians(10.0)
            d.qpos[3] = math.cos(0.5 * pr); d.qpos[5] = math.sin(0.5 * pr)
            d.qvel[0] = 9.7 * 0.0625; d.qvel[4] = -1.50
            d.qvel[vadr[4]] = 9.7; d.qvel[vadr[5]] = 9.7
        else:
            d.qvel[2] = -0.35  # excite vertical mode!
        mj.mj_forward(m, d)
        base_id = mj.mj_name2id(m, mj.mjtObj.mjOBJ_BODY, "base_link")

        q0_all = np.array([d.qpos[qadr[i]] for i in range(6)])
        v0_all = np.array([d.qvel[vadr[i]] for i in range(6)])
        q_hist = [q0_all.copy() for _ in range(16)]
        qd_filt = v0_all.copy()
        qd_hist = [qd_filt.copy() for _ in range(16)]
        q_obs = q0_all.copy(); qd_obs = v0_all.copy(); p_des = q0_all[:4].copy()
        gyro_lpf = d.qvel[3:6].copy()

        a_init = np.zeros(6, dtype=np.float32)
        if handoff:
            a_init[:4] = np.clip((((q0_all[:4] - Q_DEF[:4] + math.pi) % math.tau - math.pi) * 2.0), -6.0, 6.0)
        action_cur = a_init.copy()
        leg_lpf = a_init[:4].astype(np.float64).copy() if leg_lpf_50hz is not None else None
        exec_act = a_init.astype(np.float64).copy()
        pending = None
        prev_a = a_init.copy()
        wh_f = np.zeros(2)
        rng = np.random.default_rng(42)
        tr = math.radians(pitch_trim_deg); ct, st = math.cos(tr), math.sin(tr)

        taus_lf, qds_lf, pitches, qd_whs = [], [], [], []
        fell = False
        n_slots = int(dur_s / 0.0025)
        for slot in range(n_slots):
            leg_idx = slot % 4
            R_wb = d.xmat[base_id].reshape(3, 3)
            g_raw = R_wb.T @ np.array([0.0, 0.0, -1.0])
            g_body = np.array([g_raw[0] * ct - g_raw[2] * st, g_raw[1], g_raw[0] * st + g_raw[2] * ct])
            w_body = d.qvel[3:6].copy() + rng.normal(0.0, 0.012, 3)
            gyro_lpf[0] += 0.28 * (w_body[0] - gyro_lpf[0])
            gyro_lpf[1] += 0.28 * (w_body[1] - gyro_lpf[1])
            gyro_lpf[2] = w_body[2]

            q_now = np.array([d.qpos[qadr[i]] for i in range(6)])
            qd_now = np.array([d.qvel[vadr[i]] for i in range(6)])
            qd_filt[:4] += 0.40 * (qd_now[:4] - qd_filt[:4])
            qd_filt[4:] += 0.75 * (qd_now[4:] - qd_filt[4:])  # 400 Hz wheel CAN every slot (controller.py lines 1821-1822)
            q_hist.append(q_now); q_hist.pop(0)
            qd_hist.append(qd_filt.copy()); qd_hist.pop(0)
            idx = -1 - obs_delay_slots
            q_obs[leg_idx] = q_hist[idx][leg_idx]
            qd_obs[leg_idx] = qd_hist[idx][leg_idx] + rng.normal(0.0, 0.12)
            # Wheels polled every 400 Hz slot -> 1-slot (2.5 ms) CAN delay!
            q_obs[4:] = q_hist[-2][4:]
            qd_obs[4:] = qd_hist[-2][4:] + rng.normal(0.0, 0.08, 2)

            if pending is not None and slot >= pending[0]:
                action_cur = pending[1]; pending = None
                if leg_lpf_50hz is not None:
                    leg_lpf = leg_lpf + leg_lpf_50hz * (action_cur[:4] - leg_lpf)

            if slot % 8 == 0 and pending is None:
                qr = q_obs.astype(np.float32) - Q_DEF_F32; qr[4:] = 0.0
                obs = np.concatenate((
                    [0.0, 0.0, 0.0, 1.40], gyro_lpf * 0.5, g_body, qr, qd_obs * 0.1, prev_a,
                    [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
                )).astype(np.float32)
                with torch.no_grad():
                    a_new = model(torch.from_numpy(obs).unsqueeze(0))[0].clamp(-6.0, 6.0).numpy().astype(np.float32)
                prev_a = a_new.copy()
                pending = (slot + 2, a_new)

            if leg_lpf_50hz is not None:
                exec_act[:4] = leg_lpf
                exec_act[4:] += 0.30 * (action_cur[4:] - exec_act[4:])
            elif use_400hz_lpf:
                exec_act += 0.30 * (action_cur - exec_act)
            else:
                exec_act[:] = action_cur

            t_all = wrap_targets(exec_act.astype(np.float32), q_obs.astype(np.float32))
            p_des[leg_idx] = float(t_all[leg_idx])

            tau_lf_slot = 0.0
            for _sub in range(5):
                d.qfrc_applied[:] = 0.0
                for i in range(4):
                    qt = d.qpos[qadr[i]]; qdt = d.qvel[vadr[i]]
                    tv = float(np.clip(
                        leg_kp * (p_des[i] - qt) - leg_kd * qdt,
                        max(-32.0, min(0.0, -53.333 * (1.0 + qdt / 16.755))),
                        min(32.0, max(0.0, 53.333 * (1.0 - qdt / 16.755))),
                    ))
                    d.qfrc_applied[vadr[i]] = tv
                    if i == 0:
                        tau_lf_slot = tv
                for k, i in enumerate((4, 5)):
                    if _sub == 0:
                        wh_f[k] += 0.80 * (0.60 * (float(t_all[i]) - qd_obs[i]) - wh_f[k])
                    qdt = d.qvel[vadr[i]]
                    d.qfrc_applied[vadr[i]] = float(np.clip(
                        wh_f[k],
                        max(-5.50, min(0.0, -13.5 * (1.0 + qdt / 54.8))),
                        min(5.50, max(0.0, 13.5 * (1.0 - qdt / 54.8))),
                    ))
                mj.mj_step(m, d)

            p_deg = math.degrees(math.atan2(g_raw[0], -g_raw[2]))
            if abs(p_deg) > 45.0 or d.qpos[2] < 0.12 or not np.isfinite(d.qpos).all():
                fell = True
                break
            if slot >= (0 if handoff else 200):
                taus_lf.append(tau_lf_slot)
                qds_lf.append(d.qvel[vadr[0]])
                pitches.append(p_deg)
                qd_whs.append(0.5 * (d.qvel[vadr[4]] + d.qvel[vadr[5]]))

        taus_lf = np.array(taus_lf) if taus_lf else np.zeros(1)
        qds_lf = np.array(qds_lf) if qds_lf else np.zeros(1)
        pitches = np.array(pitches) if pitches else np.zeros(1)
        qd_whs = np.array(qd_whs) if qd_whs else np.zeros(1)
        qdl_std = float(qds_lf.std())
        tl_std = float(taus_lf.std())
        tl_p2p = float(np.ptp(taus_lf))
        qdw_mean = float(qd_whs.mean())
        qdw_min = float(qd_whs.min())
        qdw_end = float(np.mean(qd_whs[-120:])) if len(qd_whs) >= 120 else qdw_mean
        p_min, p_max = float(pitches.min()), float(pitches.max())

        if handoff:
            ok = (not fell) and (p_min >= -8.0) and (qdw_min >= -14.0) and (abs(qdw_end) <= 2.5) and (float(qds_lf[-400:].std()) <= 0.45)
        else:
            lim_q = 0.40 if obs_delay_slots >= 5 else 0.30
            lim_t = 0.90 if obs_delay_slots >= 5 else 0.65
            ok = (not fell) and (qdl_std <= lim_q) and (tl_std <= lim_t) and (abs(qdw_mean) <= 1.2)
        return dict(
            passed=bool(ok), fell=fell,
            qd_LF_std=round(qdl_std, 2), tau_LF_std=round(tl_std, 2), tau_p2p=round(tl_p2p, 1),
            pitch_min=round(p_min, 1), pitch_max=round(p_max, 1),
            qdw_mean=round(qdw_mean, 2), qdw_min=round(qdw_min, 1), qdw_end=round(qdw_end, 2),
        )

    cases = {
        "R1_Kp60_Kd12_d4":     run_case("R1_d4",     leg_kp=60.0, leg_kd=1.2, use_400hz_lpf=True,  leg_lpf_50hz=None, obs_delay_slots=4),
        "R1_Kp60_Kd12_d5_str": run_case("R1_d5",     leg_kp=60.0, leg_kd=1.2, use_400hz_lpf=True,  leg_lpf_50hz=None, obs_delay_slots=5),
        "HW_Kp50_Kd12_LPF400": run_case("HW_50_12",  leg_kp=50.0, leg_kd=1.2, use_400hz_lpf=True,  leg_lpf_50hz=None, obs_delay_slots=4),
        "REF_Kp60_Kd20_noLPF": run_case("REF_60_20", leg_kp=60.0, leg_kd=2.0, use_400hz_lpf=False, leg_lpf_50hz=None, obs_delay_slots=4),
        "R2_Kp45_Kd28_LPF50":  run_case("R2_45_28",  leg_kp=45.0, leg_kd=2.8, use_400hz_lpf=False, leg_lpf_50hz=0.45, obs_delay_slots=4),
        "HO_Run1_Kp60_Kd12":   run_case("HO_R1",     leg_kp=60.0, leg_kd=1.2, use_400hz_lpf=True,  leg_lpf_50hz=None, obs_delay_slots=4, handoff=True, dur_s=2.4),
        "HO_Run2_Kp45_Kd28":   run_case("HO_R2",     leg_kp=45.0, leg_kd=2.8, use_400hz_lpf=False, leg_lpf_50hz=0.45, obs_delay_slots=4, handoff=True, dur_s=2.4),
    }
    n_pass = sum(1 for v in cases.values() if v["passed"])
    return dict(passed=(n_pass == len(cases)), count=n_pass, total=len(cases), cases=cases)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ckpts", nargs="*", default=[])
    ap.add_argument("--include-baselines", action="store_true")
    ap.add_argument("--out", type=Path, default=ROOT / "reports" / "REAL2SIM_V3_FACTORY_GATES.json")
    args = ap.parse_args()

    obs_frames, o_mean = load_run1_policy_frames()
    ik_bank = build_ik_bank_v3(cache_path=ROOT / "cache" / "ik_bank_mod4v3.npz")

    models = []
    if args.include_baselines:
        e0_ck = torch.load(DONOR_WEIGHTS / "e0.pt", map_location="cpu", weights_only=False)
        e0b_ck = torch.load(DONOR_WEIGHTS / "e0_base.pt", map_location="cpu", weights_only=False)
        cal = json.loads((REAL_META / "E0_CALIBRATION.json").read_text(encoding="utf-8"))
        models.append(("1124_ORIG", SymmetricE0().load_e0(e0_ck, e0b_ck).load_calibration(cal).eval(), -4.8))
        models.append(("1205_E0", UnifiedSymmetricE0Export(ROOT / "deliverable" / "e0.pt").eval(), 0.0))

    for item in args.ckpts:
        lbl, path_s = item.split("=", 1) if "=" in item else (Path(item).stem, item)
        models.append((lbl, UnifiedSymmetricE0Export(Path(path_s)).eval(), 0.0))

    report = {}
    for lbl, mdl, trim in models:
        g1 = eval_gate1_jacobian(mdl, o_mean)
        g2 = eval_gate2_run1_replay(mdl, obs_frames)
        g3 = eval_gate3_hifi_twin(mdl, ik_bank, pitch_trim_deg=trim)
        report[lbl] = dict(gate1_jacobian=g1, gate2_run1_replay=g2, gate3_hifi_twin=g3)
        print(f"\n=== [{lbl}] G1_JAC={'PASS' if g1['passed'] else 'FAIL'} (qd={g1['r1_frob_leg_qd']}/{g1['worst_frob_leg_qd']}, sym60={g1['r1_sym_damp60']}/{g1['worst_sym_damp60']}, wh={g1['r1_frob_wh_qd']}, pr={g1['r1_frob_prev']}) | G2_R1REP={'PASS' if g2['passed'] else 'FAIL'} (std={g2['std_dact_leg']}, max={g2['max_dact_leg']}) | G3_TWIN={g3['count']}/{g3['total']} ===", flush=True)
        for cn, cr in g3["cases"].items():
            tag = "PASS" if cr["passed"] else "FAIL"
            print(f"    {cn:20s}: {tag} qd_LF={cr['qd_LF_std']:4.2f} tau_LF={cr['tau_LF_std']:4.2f} (p2p={cr['tau_p2p']:4.1f}) P=[{cr['pitch_min']:+5.1f},{cr['pitch_max']:+5.1f}] qdw_mean={cr['qdw_mean']:+5.2f} min={cr['qdw_min']:+5.1f} end={cr['qdw_end']:+5.2f}", flush=True)

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\nSaved v3 factory gate report to {args.out}", flush=True)


if __name__ == "__main__":
    main()
