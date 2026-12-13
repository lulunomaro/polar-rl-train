# Red-Team Re-Audit #4: Wave A–D Full-Posture Fallen Self-Rescue & Hardware Survivability Report

**Target**: `MOD4v4_20261204_HW300N80` (`MOD4V4_FULLDR_RESCUE_20261212`, post Wave A–D remediation)  
**Models Independently Audited**:
- `deliverable/E0_v4_r2s.pt` (`SymmetricE0V4R2S` teacher — Wave B1/B2 locked)
- `deliverable/e0_v4_r2s_symmetric.onnx` (`GatedOrinE0V4` Wave D Orin NX export, executed via `onnx.reference.ReferenceEvaluator`, SHA-256 `606f4105e5039c15…`)
- Upright/handoff reference check on `deliverable/e0.pt` (intentionally upright-only legacy `SymmetricE0`, SHA-256 `15726dfc0ea73c9b…`)

**Engine**: Unmodified Full-Mesh CPU MuJoCo (`scene_gimbal_actuated.xml`, 113 convex hulls) on `lc01@10.24.0.72` (CPU-only `CUDA_VISIBLE_DEVICES=""`, `OMP_NUM_THREADS=1`, ≤16 workers; strictly read-only on `code/` and `deliverable/`)  
**Total Full-Mesh Episodes Executed**: **1,417** (`400` MC-200 + `120` Dead-Zone MC + `200` Real-Car 2 kHz + `210` Fine Grids + `360` Post-Rescue Handoff + `100` Verbatim Gate 3 + `24` Gate 2C + `3` Upright `stow_f`)  
**Audit Date**: `2026-12-14 04:05`  
**Structured Data**: [`reaudit_04_rescue_stress.json`](reaudit_04_rescue_stress.json)  
**Baseline Compared Against**: [`redteam_04_rescue_stress.md`](redteam_04_rescue_stress.md) (2026-12-12)

---

## Executive Verdict

- **Overall Release Verdict**: **CONDITIONAL FAIL (NO-GO for Unprotected Hardware Drop-Test — Major Gains in Rescue Rate, Handoff & ONNX Parity, but P0 Gimbal Self-Collision, P0 Turtle/Active Mid-360 Ground Crush & P1 Tail Dead-Zone Remain Open)**
- **What Wave A–D Genuinely Fixed (Verified Independently)**:
  1. **BUG-02 (`stow_f` `+2.45 m/s` Runaway) — CLOSED (100% Fixed)**: Both `e0_v4_r2s_symmetric.onnx` and `e0.pt` cleanly crouch to `z = 0.135 m` (`vx = -0.036 m/s`) from standing, and post-rescue `stow_f` jumped from **`0/29 (0.0%)` -> `27/27 (100.0%)`** on ONNX (`25/26 = 96.2%` on `E0_v4_r2s.pt`).
  2. **BUG-04 (Orin Fallen Distillation Collapse) — MOSTLY CLOSED (`4.2e-7` Pure-Fallen Parity)**: `GatedOrinE0V4` (`e0_v4_r2s_symmetric.onnx`) achieves **`MAE = 4.2e-7, Max = 1.14e-5`** (`1.53e-5` multi-turn `±3π`) vs `E0_v4_r2s.pt` on pure fallen states (`g_up == 0`), lifting Orin standup rates by **`+7.0 pp`** on Suite A MC-200 (`83.5% -> 90.5%` legacy / `89.5%` strict) and **`+8.0 pp`** on Suite B Real-Car 100 (`82.0% -> 90.0%` legacy / `89.0%` strict), with **`96.0%` (MC-200) / `92.0%` (RC-100)** exact closed-loop parity vs `E0_v4_r2s.pt`. *(Minor residual P2: `4/100` Real-Car ONNX falls stall in a `42°–45°` backward wheelie where `0 < g_up < 1` blends OOD upright `e0.pt` weights, `blended MAE = 0.679`.)*
  3. **BUG-06 & BUG-08 (Post-Rescue Secondary Falls & Loop-4 Rocking) — CLOSED on Hardened Gate**: Enforcing Wave A–D's exit gate (`upright > 0.88 & |dq_r| < 0.55 & |v_xy| < 0.35` held 10 ticks) + exact Orin 400 Hz PD `SpotAnchor` reduced post-rescue secondary falls from **`19/116` (PT) / `32/116` (Orin)** to **`0/104 (0.0%)` PT & `0/108 (0.0%)` ONNX**, with Loop-4 hip chatter eliminated (`qdl_std = 0.011–0.084 rad/s`). Overall hardened handoff pass rate reached **`97.2% (105/108)` on ONNX** (`86.5%` on PT due solely to stacked-DR static drift `0.57–0.72 m > 0.45 m` saturating `SpotAnchor ±0.12 m/s`).
  4. **BUG-07 (`+43°` Side-Pitch Diagonal Wedge Dead-Zone) — CLOSED**: Side Grid `+30°..+45°` wedge jumped to **`10/10 (100.0%)`** (`28/30 = 93.3%` full grid vs Dec 12 `24/30` PT / `18/30` Orin); dedicated 30-fall `diag_43deg` MC reached **`28/30 (93.3%)` PT / `29/30 (96.7%)` ONNX**.
  5. **Standup Rate & 5-Bar Closure — STRONG GAIN**: `E0_v4_r2s.pt` climbed from **`88.0% -> 92.0%` legacy (`91.5%` strict)** on MC-200 (`SCUT DR +8.1 pp: 82.8% -> 90.9%`) and **`88.0% -> 92.0%` legacy (`91.0%` strict)** on Real-Car 100, with **`0` closure violations** (`max 2.21 mm` MC-200; **`0.19 mm`** Real-Car 100, down from `0.66 mm`).

- **What Remains UNRESOLVED (P0 / P1 Blockers — Why Hardware Deploy Is Still NO-GO)**:
  1. **P0 BLOCKER — Active Gimbal Self-Collision (`67.5–69.0%` of Falls, Up to `529 kN` / `7.84 MN`)**:
     - Passive free-fall drop (`0–0.20 s`, zero torque) causes almost NO self-hits (**`51` substeps / `85.0%` zero-hit** in Suite A; **`45` substeps / `87.0%` zero-hit** in Suite B).
     - **Active rescue** still produces **`25,180` (`>=20 N`) / `25,402` (`>=1 N`)** self-hit substeps in Suite A MC-200 (`E0_v4_r2s.pt`, **only `32.5%` zero-self-hit**, **`28.5%` on ONNX**) and **`45,253`** in Suite B Real-Car 100 (**`31.0%` zero-self-hit PT / `33.0%` ONNX**), with **`98.0%` occurring AFTER `tk >= 12` (`t >= 0.44 s`)**! Verbatim Gate 3-50 hits **`13,452` self-hits (`42.0%` zero-hit PT) / `11,805` (`38.0%` ONNX)** -> **strict Gate 3 pass is only `18/50 (36.0%)` PT / `16/50 (32.0%)` ONNX** (hardware-clean Suite A is only `25.0%` PT / `20.5%` ONNX).
     - **Exact Kinematic Root-Cause Proof**: Across the 6 worst Suite A cases (`11,156` self-hit substeps), **`0` (`0.0%`) occurred while actually inside the 20° Dual-Pocket** (`|err_y| ≤ 15°, |q_f - 20°| ≤ 10°`); **`100.0%` (`10,898` off-yaw + `258` off-fold) occurred outside the pocket** because: (a) `select_fallen_tuck_yaw_cpu()` flips target yaw 180° (`-128° ↔ +52°`) **2–7 times mid-rescue** as `gx` crosses `±0.30`, dragging the Mid-360 tray right through `base_link` (`94/200 = 47%` of cases!) and the whipping legs; (b) legs fire at `±40 Nm` on tick 0 before the compliant `±3.5 Nm` turret escapes random initial yaw; and (c) upside-down ground weight compresses fold to `qf = 37°–53.6°`, slamming tray into `base_link` (which Warp GPU XML still excludes via `<exclude>`!).
  2. **P0 BLOCKER — Active Mid-360 / Gimbal Ground Crush (`>400 N` in `39–55%` of Falls; `0/10` Strict Turtle)**:
     - The 20° Safe Tuck cut the **median** 10 ms gimbal ground force dramatically to **`0.0 N`** on Gate 3-50 (vs prior `970 N` median!), **`0.0 N`** on Suite B Real-Car 100, and **`0.0 N`** on post-tuck Suite A (`tk >= 12`).
     - **However**, full active Suite A (`tk >= 0`) still has **median `524.0 N` (Mid-360) / `728.8 N` (gimbal)**, **`p90 = 2,558–2,772 N`**, and **`>400 N` in `110/200 (55.0%)`** (`81/200 = 40.5%` even after `tk >= 12`!). Suite B Real-Car still has **`p90 = 2,249 N`**, max `5,697 N` (PT) / `17,645 N` (ONNX), and **`>400 N` in `39/100 (39.0%)`**. On **`turtle`** falls, active 10 ms gimbal median is **`1,813 N` (Suite A, `24/30 >400 N`) / `1,460 N` (Suite B, `10/15 >400 N`)**, yielding **`0/10` strict Gate 3 turtle pass** — without a physical roll-cage/bumper arch above the Mid-360, upside-down roll-overs inevitably load the LiDAR.
  3. **P1 OPEN — Deterministic Tail-Stand Dead-Zone (`pitch ∈ [-75°, -105°] × roll ∈ [-30°, +30°]`)**:
     - Random `tail_deadzone` MC-30 reaches `20/30 (66.7%)` ONLY because random initial tumble velocity (`±1.4 rad/s`) often knocks the chassis off `v4_guard_4`.
     - On the **exact deterministic Tail Grid**, the core actually **regressed slightly on PT from `6/35 (17.1%)` -> `4/35 (11.4% pass / 88.6% FAIL)`** (`5/35 = 14.3%` on ONNX), still locking permanently at `upright = -0.080 (pitch = -85.4°, z = 0.299 m)` with both tires airborne!
  4. **P1 PARTIAL — Gate 2C `STANDUP -> E0` Negative-Pitch Back-Spin (`4/8` PT / `5/8` ONNX) & Stacked-DR Drift**:
     - Zero falls (`0/8` vs 49% back-fly on Dec 12), but all 3 backward-leaning handoffs (`pitch = -6°..-10°`) still peak at `min_qdw = -16.4..-28.3 rad/s` (exceeding `-14.0 rad/s` limit).

---

## 1. Before-vs-After Executive Scoreboard (Dec 12 Baseline vs Wave A–D Re-Audit)

### 1.1 Suite A (200-Fall MC, Exact Seeds) & Suite B (100-Fall Real-Car 2 kHz, Exact Seeds)

| Metric | Suite A `E0_v4_r2s` (Before -> **After**) | Suite A Orin (`e0.pt` -> **`ONNX`**) | Suite B Real-Car `E0_v4_r2s` (Before -> **After**) | Suite B Orin (`e0.pt` -> **`ONNX`**) |
| :--- | :---: | :---: | :---: | :---: |
| **Standup Pass (Legacy Criterion)** | `176/200 (88.0%)` -> **`184/200 (92.0%)`** | `167/200 (83.5%)` -> **`181/200 (90.5%)`** | `88/100 (88.0%)` -> **`92/100 (92.0%)`** | `82/100 (82.0%)` -> **`90/100 (90.0%)`** |
| **Standup Pass (Wave A–D Strict)** | — -> **`183/200 (91.5%)`** | — -> **`179/200 (89.5%)`** | — -> **`91/100 (91.0%)`** | — -> **`89/100 (89.0%)`** |
| **Hardware-Clean Pass (`strict + 0 self + <400N`)** | — -> **`50/200 (25.0%)`** | — -> **`41/200 (20.5%)`** | — -> **`28/100 (28.0%)`** | — -> **`28/100 (28.0%)`** |
| Nominal / SCUT DR Split (Legacy) | `93.1% / 82.8%` -> **`93.1% / 90.9%`** | `85.1% / 81.8%` -> **`92.1% / 88.9%`** | `88.0%` -> **`92.0%`** (RC DR) | `82.0%` -> **`90.0%`** (RC DR) |
| `t_rescue` P50 / P90 (Legacy / Strict) | `1.77 / 3.06 s` -> **`1.73 / 2.88 s`** (`1.98 / 3.19`) | `2.02 / 4.47 s` -> **`1.84 / 2.90 s`** (`2.00 / 2.99`) | `1.88 / 3.62 s` -> **`1.79 / 3.36 s`** (`2.06 / 3.64`) | `2.35 / 4.82 s` -> **`1.99 / 3.47 s`** (`2.18 / 3.72`) |
| **5-Bar `max closure_mm` (`>5 mm` / `>12 mm`)** | `2.10 mm` -> **`2.21 mm` (`0 / 0`)** | `2.13 mm` -> **`2.21 mm` (`0 / 0`)** | `0.66 mm` -> **`0.19 mm` (`0 / 0`)** | `0.54 mm` -> **`0.21 mm` (`0 / 0`)** |
| **Active Self-Hit Substeps (`>=1 N`)** | `33,526` -> **`25,402` (-24.2%)** | `60,894` -> **`27,332` (-55.1%)** | `107,864` -> **`45,408` (-57.9%)** | `109,093` -> **`30,213` (-72.3%)** |
| **Active Self-Hit Substeps (`>=20 N`)** | — -> **`25,180`** (`50,955` contacts) | — -> **`26,777`** (`56,370` contacts) | — -> **`45,253`** (`74,287` contacts) | — -> **`30,118`** (`47,533` contacts) |
| **Active Zero-Self-Hit Rate (`>=1 N` / `>=20 N`)** | `39.5%` -> **`32.5%` (`65/200`)** ❌ | `28.0%` -> **`28.5%` (`57/200`)** | `40.0%` -> **`31.0%` (`31/100`)** ❌ | `21.0%` -> **`33.0%` (`33/100`)** |
| **Active Gimbal Self-Hit Peak (`Raw / 10 ms`)** | `527.6 kN` -> **`529.3 kN / 764.1 kN`** | `663.2 kN` -> **`529.3 kN / 764.1 kN`** | `9.43 MN` -> **`7.84 MN / 4.73 MN`** | `9.10 MN` -> **`6.76 MN / 2.33 MN`** |
| **Active Mid-360 Ground Hit Cases** | `114/200 (57.0%)` -> **`112/200 (56.0%)`** | `136/200 (68.0%)` -> **`108/200 (54.0%)`** | `51/100 (51.0%)` -> **`43/100 (43.0%)`** | `63/100 (63.0%)` -> **`44/100 (44.0%)`** |
| **Active Mid-360 `10 ms` (`Med / P90 / >400 N`)** | — -> **`524 / 2,558 N` (`52.5%`)** | — -> **`416 / 2,272 N` (`50.5%`)** | — -> **`0.0 / 2,241 N` (`39.0%`)** | — -> **`0.0 / 2,132 N` (`38.0%`)** |
| **Active Gimbal `10 ms` (`Med / P90 / >400 N`)** | — -> **`729 / 2,772 N` (`55.0%`)** | — -> **`655 / 2,558 N` (`54.0%`)** | — -> **`0.0 / 2,249 N` (`39.0%`)** | — -> **`0.0 / 2,457 N` (`39.0%`)** |
| **Active Mid-360 Mean Impulse (`N·s`)** | `28.26` -> **`29.50 N·s`** (+4.4%) | `50.80` -> **`28.58 N·s`** (-43.7%) | `26.48` -> **`22.21 N·s`** (-16.1%) | `42.40` -> **`27.43 N·s`** (-35.3%) |
| **Hip Sat % / Wheel Sat % / Gimbal RMS** | `18.3% / 56.3% / 2.04 Nm` -> **`17.8% / 49.2% / 2.05 Nm`** | `23.8% / 57.1% / 2.20 Nm` -> **`17.2% / 49.6% / 2.02 Nm`** | `26.9% / 56.4% / 2.07 Nm` -> **`22.1% / 50.3% / 1.96 Nm`** | `31.0% / 61.3% / 2.02 Nm` -> **`21.3% / 51.9% / 1.88 Nm`** |

### 1.2 Verbatim Gate 3-50 (`audit_mod4v4_r2s.py`, seed=20261212) vs Prior Baseline

| Metric | Prior Pre-Wave Baseline | **Re-Audit `E0_v4_r2s.pt`** | **Re-Audit `e0_v4_r2s_symmetric.onnx`** |
| :--- | :---: | :---: | :---: |
| Raw Standup (`rescued & closure < 5 mm`) | — | **`42 / 50 (84.0%)`** | **`43 / 50 (86.0%)`** |
| **Strict Gate 3 Pass (`raw + 0 self + gim10ms < 400 N`)** | `0 / 50 (0.0%)` | **`18 / 50 (36.0%)`** | **`16 / 50 (32.0%)`** |
| **Total Active Self-Hit Contacts (`>=20 N`)** | `8,653` (`0%` zero-hit) | **`13,452`** (`21/50 = 42.0%` zero-hit) | **`11,805`** (`19/50 = 38.0%` zero-hit) |
| **Gimbal Ground `10 ms` Median / P90 / Max** | `970 N` med | **`0.0 N` / `2,115.6 N` / `3,777.3 N`** | **`0.0 N` / `2,107.0 N` / `3,777.3 N`** |
| **Gimbal Ground `10 ms >= 400 N` Rate** | — | **`20 / 50 (40.0%)`** | **`20 / 50 (40.0%)`** |
| Per-Category Strict (`nose / tail / side_l / side_r / turtle`) | — | `5/10, 4/10, 5/10, 4/10, 0/10` | `5/10, 4/10, 4/10, 3/10, 0/10` |

---

## 2. Passive Free-Fall Drop vs Active Rescue vs Post-Tuck (`tk >= 12`) Split

To ensure complete honesty and separate unavoidable zero-torque drop physics from active motor behavior, every episode is split into:
- **`Passive Drop`** (`0.00–0.20 s`, `settle_steps=80` @ 400 Hz or `80×5` @ 2 kHz, **zero motor torque `ctrl = 0`**),
- **`Active Rescue (All)`** (`tk >= 0`, `t >= 0.20 s`, full active policy + `fallen_protect`),
- **`Active Post-Tuck (tk >= 12)`** (`t >= 0.44 s`, after 0.24 s initial gimbal slew-in from random initial yaw/fold), and
- **`Total Episode`** (`Passive Drop + Active Rescue`).

### 2.1 Self-Hit Substeps (`>= 20 N`) & Zero-Self-Hit Rate Across Phases

| Suite & Policy | Phase | Total Self-Hit Substeps (`>=20 N`) | Gimbal Self-Hit Substeps (`>=20 N`) | Zero-Self-Hit Cases (%) | Peak Gimbal Self-Hit (`Raw`) |
| :--- | :--- | :---: | :---: | :---: | :---: |
| **Suite A MC-200 `E0_v4_r2s.pt`** | **Passive Drop (`ctrl=0`)** | `51` | `51` | **`170 / 200 (85.0%)`** | `—` (`base<->tray` only) |
| | **Active Rescue (`tk >= 0`)** | **`25,180`** | **`25,179`** | **`65 / 200 (32.5%)`** | **`529.3 kN`** |
| | **Active Post-Tuck (`tk >= 12`)** | **`24,681`** (`98.0%`) | **`24,680`** | **`76 / 200 (38.0%)`** | — |
| | **Total Episode** | `25,231` | `25,230` | `56 / 200 (28.0%)` | `529.3 kN` |
| **Suite A MC-200 `ONNX`** | **Passive Drop (`ctrl=0`)** | `51` | `51` | **`170 / 200 (85.0%)`** | `base<->tray` only |
| | **Active Rescue (`tk >= 0`)** | **`26,777`** | **`26,777`** | **`57 / 200 (28.5%)`** | **`529.3 kN`** |
| | **Active Post-Tuck (`tk >= 12`)** | **`26,263`** (`98.1%`) | **`26,263`** | **`69 / 200 (34.5%)`** | — |
| | **Total Episode** | `26,828` | `26,828` | `49 / 200 (24.5%)` | `529.3 kN` |
| **Suite B RC-100 `E0_v4_r2s.pt`** | **Passive Drop (`ctrl=0`)** | `45` | `45` | **`87 / 100 (87.0%)`** | `base<->tray` (44) + 1 |
| | **Active Rescue (`tk >= 0`)** | **`45,253`** | **`45,253`** | **`31 / 100 (31.0%)`** | **`7.84 MN`** |
| | **Active Post-Tuck (`tk >= 12`)** | **`44,781`** (`99.0%`) | **`44,781`** | **`36 / 100 (36.0%)`** | — |
| | **Total Episode** | `45,298` | `45,298` | `26 / 100 (26.0%)` | `7.84 MN` |
| **Suite B RC-100 `ONNX`** | **Passive Drop (`ctrl=0`)** | `45` | `45` | **`87 / 100 (87.0%)`** | `base<->tray` (44) + 1 |
| | **Active Rescue (`tk >= 0`)** | **`30,118`** | **`30,118`** | **`33 / 100 (33.0%)`** | **`6.76 MN`** |
| | **Active Post-Tuck (`tk >= 12`)** | **`29,650`** (`98.4%`) | **`29,650`** | **`37 / 100 (37.0%)`** | — |
| | **Total Episode** | `30,163` | `30,163` | `27 / 100 (27.0%)` | `6.76 MN` |

### 2.2 Mid-360 & All-Gimbal Ground `10 ms` Peak Impact Across Phases

| Suite & Policy | Phase | Mid-360 `10 ms` (`Med / P90 / Max`) | Mid-360 `>400 N` | Gimbal `10 ms` (`Med / P90 / Max`) | Gimbal `>400 N` |
| :--- | :--- | :---: | :---: | :---: | :---: |
| **Suite A MC-200 `E0_v4_r2s.pt`** | **Passive Drop (`ctrl=0`)** | `0.0 / 1,581.1 / 5,735.3 N` | — | `0.0 / 2,172.9 / 5,735.3 N` | — |
| | **Active Rescue (`tk >= 0`)** | **`524.0 / 2,558.2 / 4,365.3 N`** | **`105/200 (52.5%)`** | **`728.8 / 2,771.9 / 4,636.8 N`** | **`110/200 (55.0%)`** |
| | **Active Post-Tuck (`tk >= 12`)** | **`0.0 / 2,241.2 / 4,188.0 N`** | **`79/200 (39.5%)`** | **`0.0 / 2,241.2 / 4,188.0 N`** | **`81/200 (40.5%)`** |
| | **Total Episode** | `985.7 / 2,962.0 / 5,735.3 N` | — | `1,197.2 / 3,084.3 / 5,735.3 N` | `118/200 (59.0%)` |
| **Suite A MC-200 `ONNX`** | **Passive Drop (`ctrl=0`)** | `0.0 / 1,581.1 / 5,735.3 N` | — | `0.0 / 2,172.9 / 5,735.3 N` | — |
| | **Active Rescue (`tk >= 0`)** | **`416.0 / 2,271.9 / 4,365.3 N`** | **`101/200 (50.5%)`** | **`654.8 / 2,558.2 / 4,636.8 N`** | **`108/200 (54.0%)`** |
| | **Active Post-Tuck (`tk >= 12`)** | **`0.0 / 2,089.9 / 3,981.7 N`** | **`74/200 (37.0%)`** | **`0.0 / 2,127.5 / 3,981.7 N`** | **`78/200 (39.0%)`** |
| | **Total Episode** | `834.8 / 2,772.8 / 5,735.3 N` | — | `1,150.9 / 3,026.6 / 5,735.3 N` | `116/200 (58.0%)` |
| **Suite B RC-100 `E0_v4_r2s.pt`** | **Passive Drop (`ctrl=0`)** | `0.0 / 47.3 / 3,711.1 N` | — | `0.0 / 318.1 / 3,711.1 N` | — |
| | **Active Rescue (`tk >= 0`)** | **`0.0 / 2,240.6 / 5,696.9 N`** | **`39/100 (39.0%)`** | **`0.0 / 2,249.2 / 5,696.9 N`** | **`39/100 (39.0%)`** |
| | **Active Post-Tuck (`tk >= 12`)** | **`0.0 / 2,113.8 / 5,696.9 N`** | **`34/100 (34.0%)`** | **`0.0 / 2,215.0 / 5,696.9 N`** | **`34/100 (34.0%)`** |
| | **Total Episode** | `0.0 / 3,061.3 / 5,696.9 N` | — | `0.0 / 3,173.1 / 5,696.9 N` | `43/100 (43.0%)` |
| **Suite B RC-100 `ONNX`** | **Passive Drop (`ctrl=0`)** | `0.0 / 47.3 / 3,711.1 N` | — | `0.0 / 318.1 / 3,711.1 N` | — |
| | **Active Rescue (`tk >= 0`)** | **`0.0 / 2,132.0 / 8,105.2 N`** | **`38/100 (38.0%)`** | **`0.0 / 2,456.5 / 17,645.1 N`** | **`39/100 (39.0%)`** |
| | **Active Post-Tuck (`tk >= 12`)** | **`0.0 / 2,104.7 / 8,105.2 N`** | **`32/100 (32.0%)`** | **`0.0 / 2,207.9 / 17,645.1 N`** | **`32/100 (32.0%)`** |
| | **Total Episode** | `0.0 / 3,164.8 / 8,105.2 N` | — | `0.0 / 3,318.1 / 17,645.1 N` | `43/100 (43.0%)` |

> **Critical Takeaway**: **98.0–99.0% of all self-collision substeps occur during ACTIVE rescue AFTER `tk >= 12`** — NOT during passive free-fall drop (`0.2%` of substeps)! Passive drop is NOT inflating the self-hit numbers.

---

## 3. Root-Cause Forensic Proof: Why the 20° Dual-Pocket Tuck Still Suffers 67.5% Self-Hits

### 3.1 Active Self-Collision Body-Pair Breakdown (Suite A MC-200 `E0_v4_r2s.pt`, `>=20 N`)

| Body Pair | Cases (`/200`) | Active Substeps | Post-Tuck `tk>=12` Substeps | Shift vs Dec 12 |
| :--- | :---: | :---: | :---: | :--- |
| **`base_link <-> gimbal_uwb_tray_link`** | **`94 (47.0%)`** | `1,514` | `1,406` | **Surged** (47–48% of falls; still `<exclude>`d in GPU XML!) |
| **`gimbal_uwb_tray_link <-> left_front2_link`** | `13 (6.5%)` | **`10,040`** | **`10,032`** | **Shifted to LEFT leg** (RC-100: `34,513` substeps!) |
| **`gimbal_uwb_tray_link <-> left_front3_link`** | `19 (9.5%)` | **`6,151`** | **`6,151`** | **Shifted to LEFT leg** (RC-100: `9,583` substeps!) |
| **`gimbal_uwb_tray_link <-> left_rear2_link`** | `28 (14.0%)` | **`5,367`** | **`5,262`** | **New bilateral leg clash** |
| **`gimbal_uwb_tray_link <-> left_rear1_link`** | `16 (8.0%)` | **`5,179`** | **`5,108`** | **New bilateral leg clash** |
| `gimbal_uwb_tray_link <-> right_rear2_link` | `31 (15.5%)` | `1,745` | `1,726` | Reduced from Dec 12 `-170°` right-only bias, still frequent |
| `gimbal_uwb_tray_link <-> right_rear1_link` | `13 (6.5%)` | `1,488` | `1,438` | ONNX RC-100: `13,162` substeps |
| `gimbal_uwb_tray_link <-> right_front3/front2` | `9 / 13` | `269 / 77` | `266 / 55` | Dramatically cut on right side, moved to left side! |

### 3.2 Kinematic Replay Proof (`in_pocket = 0` Across 11,156 Self-Hit Substeps!)

Replaying the 6 worst self-collision episodes in Suite A while logging `(q_yaw, tgt_yaw, q_fold, q_pitch, fallen_protect)` at every self-hit substep (`>= 20 N`) proved:

| Case (`cat, dr`) | Total `sh20` | `tgt_yaw` 180° Flips | **`in_pocket` (`|ey|≤15°, |qf-20°|≤10°`)** | **`off_yaw (>15°)`** | **`off_fold (>10°)`** | Observed Physical Mechanism |
| :--- | :---: | :---: | :---: | :---: | :---: | :--- |
| `cid=43` (`tail, scut`) | `2,730` | `0` | **`0`** | **`2,730`** | `0` | Starts at `qy=+23°` (`ty=-128°`); `left_rear2` traps tray at `tk=5` (`2,054 N`) before `±3.5 Nm` slew finishes. |
| `cid=61` (`side_l, scut`) | `2,723` | `0` | **`0`** | **`2,465`** | **`258`** | Starts at `qy=+28°` (`ty=+52°`); `left_rear2/rear1` smashes tray at `tk=8` (**`78–115.5 kN`**), bending `qf` to `-33.4°`. |
| `cid=181` (`so3, nom`) | `2,695` | **`2`** | **`0`** | **`2,695`** | `0` | Upside-down (`up=-0.98`) pins `qf=37°`, flips target 180° twice -> `base_link<->tray` (`9.0 kN`) then leg trap. |
| `cid=145` (`turtle, scut`) | `2,669` | **`2`** | **`0`** | **`2,669`** | `0` | Target flips `-128°↔+52°` twice; at `qy=+1.5°, qf=36..43°`, `left_front2` scissors tray for `2,669` substeps. |
| `cid=195` (`so3, nom`) | `228` | **`7`** | **`0`** | **`228`** | `0` | **7 mid-rescue 180° flips!** Reaches `qy=-119°` (almost tucked), flips to `+52°` while inverted (`qf=53.6°`), smashes `base_link` (`9.5 kN`). |
| `cid=160` (`diag, nom`) | `111` | **`2`** | **`0`** | **`111`** | `0` | Inverted (`up=-0.98`), ground forces `qf=53.5°` while slewing from `210.5° -> +52°` -> **`54.2 kN`** `base_link<->tray` crush! |
| **Total (6 Cases)** | **`11,156`** | **`13 flips`** | **`0 (0.0%)`** | **`10,898 (97.7%)`** | **`258 (2.3%)`** | **The CAD pocket IS safe — dynamic slew/flipping/ground-pinning defeats it!** |

**Root Cause Summary**:
1. **Unlatched `select_fallen_tuck_yaw_cpu()` 180° Target Flipping**: Whenever chassis pitch rocks across `gx = ±0.30` during rescue, the controller flips target yaw 180° between `-128°` and `+52°` (`2–7` times/episode), sweeping the Mid-360 tray directly through `base_link` and the whipping 5-bar legs.
2. **Zero Slew Head-Start / Torque Race**: On tick 0 (`t = 0.20 s`), hip motors fire `±40 Nm` full-range leg whips immediately while the turret is still at random `qy ∈ [-180°, +180°]` driven by only `±3.5 Nm` compliant torque.
3. **Ground-Pinned Fold Compression (`qf = 37–53.6°`) + GPU XML `<exclude>` Blind Spot**: When inverted, 22.6 kg chassis weight overpowers `±3.5 Nm` fold torque and jams `gimbal_uwb_tray_link` into `base_link` (`94/200` cases); `mod4v4_r2s_plant.py:164` still keeps `<exclude body1="base_link" body2="gimbal_uwb_tray_link"/>` in Warp GPU training.

---

## 4. Per-Category Standup Breakdown & Dead-Zone Fine Grids

### 4.1 Per-Category Comparison (Exact Same Seeds + Dedicated Dead-Zone MC-60)

| Category | MC-200 `E0_v4_r2s` (Before -> **After Leg / Strict**) | MC-200 Orin (`e0` -> **`ONNX` Strict**) | MC-200 `E0` Active `gim10ms` Med / `>400 N` | Real-Car `E0_v4_r2s` (Before -> **After Strict**) | Real-Car Orin (`e0` -> **`ONNX` Strict**) |
| :--- | :---: | :---: | :---: | :---: | :---: |
| `nose` (`+48..+115°`) | `90.0%` -> **`96.7% / 96.7%`** (`29/30`) | `83.3%` -> **`93.3%`** (`28/30`) | `211.6 N` / `15/30` | `93.3%` -> **`100.0%`** (`15/15`) | `93.3%` -> **`100.0%`** (`15/15`) |
| `tail` (`-115..-48°`) | `83.3%` -> **`90.0% / 86.7%`** (`26/30`) | `76.7%` -> **`83.3%`** (`25/30`) | `219.6 N` / `14/30` | `86.7%` -> **`86.7%`** (`13/15`) | `86.7%` -> **`86.7%`** (`13/15`) |
| `side_l` (`-118..-65°`) | `86.7%` -> **`86.7% / 86.7%`** (`26/30`) | `90.0%` -> **`83.3%`** (`25/30`) | **`0.0 N`** / `10/30` | `93.3%` -> **`100.0%`** (`15/15`) | `86.7%` -> **`86.7%`** (`13/15`) |
| `side_r` (`+65..+118°`) | `86.7%` -> **`93.3% / 93.3%`** (`28/30`) | `96.7%` -> **`90.0%`** (`27/30`) | **`0.0 N`** / `14/30` | `80.0%` -> **`86.7%`** (`13/15`) | `73.3%` -> **`80.0%`** (`12/15`) |
| `turtle` (`±120..178°`) | `80.0%` -> **`86.7% / 86.7%`** (`26/30`) | `76.7%` -> **`90.0%`** (`27/30`) | **`1,812.8 N`** / **`24/30`** ❌ | `100.0%` -> **`93.3%`** (`14/15`) | `86.7%` -> **`93.3%`** (`14/15`) |
| `diagonal` (`±40..85°`) | `96.0%` -> **`100.0% / 100.0%`** (`25/25`) | `80.0%` -> **`96.0%`** (`24/25`) | `1,272.3 N` / `17/25` | `84.6%` -> **`84.6%`** (`11/13`) | `76.9%` -> **`92.3%`** (`12/13`) |
| `so3_uniform` (Haar) | `96.0%` -> **`92.0% / 92.0%`** (`23/25`) | `80.0%` -> **`92.0%`** (`23/25`) | `1,713.7 N` / `16/25` | `75.0%` -> **`83.3%`** (`10/12`) | `66.7%` -> **`83.3%`** (`10/12`) |
| **`tail_deadzone` MC-30** *(new)* | — -> **`66.7% / 66.7%`** (`20/30`) | — -> **`66.7%`** (`20/30`) | `830.2 N` / `17/30` | — | — |
| **`diag_43deg` MC-30** *(new)* | — -> **`93.3% / 93.3%`** (`28/30`) | — -> **`96.7%`** (`29/30`) | `481.1 N` / `17/30` | — | — |

### 4.2 Deterministic Dead-Zone Grids (Exact Dec 12 Coordinates, Zero Initial Velocity)

- **Tail Grid (`75` pts, `pitch -50..-120° × roll -30..+30°`)**:
  - `E0_v4_r2s.pt`: **`43/75`** (`-3` vs Dec 12 `46/75`), **core `[-75..-105°]`: `4/35 (11.4% pass / 88.6% FAIL)`** (vs Dec 12 `6/35 = 17.1%`!). `act_self20 = 79,630` substeps (concentrated in stuck cases).
  - `e0_v4_r2s_symmetric.onnx`: **`44/75`** (`+3` vs Dec 12 old `e0.pt` `41/75`), **core `[-75..-105°]`: `5/35 (14.3% pass / 85.7% FAIL)`**.

```text
E0_v4_r2s.pt Tail Grid (OK=t_strict_s, X=end_upright; ONNX identical except -75/+30 OK 4.6):
pitch\roll |   -30  |   -15  |     0  |   +15  |   +30
-----------|--------|--------|--------|--------|-------
   -50..-70|  ALL 25 PASS (0.7 - 1.1 s)
   -75 deg | OK 2.1 | X-0.08 | X-0.08 | X-0.08 | X+0.99 (ONNX: OK 4.6)
   -80 deg | X-0.08 | X-0.08 | X-0.08 | X-0.08 | X-0.08
   -85 deg | X-0.08 | X-0.08 | X-0.08 | X-0.08 | X-0.08
   -90 deg | X-0.08 | X-0.08 | X-0.08 | X-0.08 | X-0.08
   -95 deg | OK 1.9 | OK 1.8 | X-0.08 | X-0.08 | OK 2.7
  -100 deg | X-0.08 | X-0.08 | X-0.08 | X-0.08 | X-0.08
  -105 deg | X-0.08 | X-0.08 | X-0.08 | X-0.08 | X-0.08
  -110..-120| 14/15 PASS (only -120/+15 fails at X-0.36)
```

- **Side Grid (`30` pts, `roll +70..+110° × pitch -30..+45°`)**:
  - **BOTH `E0_v4_r2s.pt` AND `e0_v4_r2s_symmetric.onnx`: `28/30 (93.3%)`** (up from Dec 12 `24/30` PT / `18/30` old `e0.pt`!), with the **`+30°..+45°` diagonal wedge core at `10/10 (100.0%)`** and `gim10ms_med = 0.0 N`! Only 2 remaining fails at `roll = +100°, pitch = -30°/-15°` (`X-0.14`).

---

## 5. `E0_v4_r2s.pt` vs `e0_v4_r2s_symmetric.onnx` Exact Parity Audit

| Parity Metric | Dec 12 (`E0_v4_r2s` vs old `e0.pt`) | **Wave D (`E0_v4_r2s` vs `ONNX`)** | Notes |
| :--- | :---: | :---: | :--- |
| **Open-Loop Pure Fallen (`g_up == 0`, 2,000 states)** | `MAE = 2.468`, `Max = 12.0` ❌ | **`MAE = 4.2e-7`, `Max = 1.14e-5`** ✅ | Exact fp32 parity (`1.53e-5` multi-turn `±3π`) |
| **Open-Loop Blended (`0 < g_up < 1`, 1,000 states)** | — | **`MAE = 0.679`, `Max = 5.639`** ⚠️ | `e0.pt` `upright_mlp` OOD at `35°–55°` tilt |
| **Open-Loop Upright (`g_up == 1`, 1,000 states)** | — | `MAE = 0.549`, `Max = 4.248` | `e0.pt` vs `ONNX` upright `Max = 1.0e-6` |
| **ONNX Bilateral Mirror Equivariance** | — | **`0.0`** ✅ | Exact MatMul symmetry |
| **Closed-Loop MC-200 Paired Match (Legacy / Strict)** | `81.5%` (`Δ = -4.5 pp`) | **`96.5%` (`Δ = -1.5 pp`) / `96.0%` (`Δ = -2.0 pp`)** | `both_pass=177, both_fail=15, only_pt=6, only_ox=2` |
| **Closed-Loop DZ-60 Paired Match (Strict)** | — | **`98.3%` (`Δ = +1.67 pp`)** | `both_pass=48, both_fail=11, only_pt=0, only_ox=1` |
| **Closed-Loop RC-100 Paired Match (Strict)** | `78.0%` (`Δ = -6.0 pp`) | **`92.0%` (`Δ = -2.0 pp`)** | `both_pass=86, both_fail=6, only_pt=5, only_ox=3` |

> **Subtle Residual Divergence Found in Closed-Loop Parity**: In Real-Car 100, `4/11` ONNX failures (`cid=16, 42, 53, 56`) stall at `upright = +0.704..+0.741, pitch = -42.2°..-45.3°, |dq_r| = 0.42–0.45` (`g_up ≈ 0.57`), where `e0_v4_r2s_symmetric.onnx` blends `57%` of `e0.pt`'s distilled `upright_mlp` (never trained at `35°–55°` pitch-back!). `E0_v4_r2s.pt` cleanly recovered 3 of those 4, while conversely `E0_v4_r2s.pt` got stuck in 3 overhead-leg traps (`up=0.89, dqr=1.72–1.98, g_up=0.0`) where ONNX recovered 2/3.

---

## 6. Post-Rescue Handoff (`STANDUP -> E0`) & Upright `stow_f` Stability

### 6.1 Upright `stow_f` (`0.28 -> 0.135 m`) Anti-Runaway Verification (BUG-02)
- `E0_v4_r2s.pt`: **PASS** (`end_z = 0.135 m, mean_vx = -0.009 m/s, end_x = +0.48 m`)
- `e0_v4_r2s_symmetric.onnx`: **PASS** (`end_z = 0.135 m, mean_vx = -0.036 m/s, end_x = +0.33 m`)
- `e0.pt`: **PASS** (`end_z = 0.135 m, mean_vx = -0.036 m/s, end_x = +0.44 m`)  
*(Dec 12 `e0.pt` bolted at `+2.453 m/s` for `+6.03 m` stuck at `z = 0.187 m` — **BUG-02 100% RESOLVED**.)*

### 6.2 Gate 2C `STANDUP -> E0` Real-Car 2 kHz Handoff (8 Cases, Exact `audit_mod4v4_r2s.py`)
- **`E0_v4_r2s.pt`: `4 / 8` (`0` falls)** — fails 3 negative-pitch cases (`ho_h28_p-8_vx-03_R1`: `min_qdw = -25.4`, `ho_h36_p-10_vx-03_R1`: `-27.3`, `ho_h28_p-6_R2_45_28`: `-17.4`, threshold `> -14.0`) + `ho_h23_p+9_run2_R1` (`x = -0.406 m`).
- **`e0_v4_r2s_symmetric.onnx` & `e0.pt`: `5 / 8` (`0` falls)** — identical bit-for-bit (`ho_h23_p+9_run2_R1` PASS at `x = -0.051 m`; same 3 negative-pitch cases fail `min_qdw = -16.4..-28.3 rad/s`).  
*(Compare Dec 12: `3/96 = 3.1%` PT, `2/96 = 2.1%` Orin, 49% back-fly.)*

### 6.3 Part 3B Post-Rescue Handoff Stress (30 Rescued Robots × 4 Commands)

| Policy & Exit Gate | `hold_spotanchor` (Nom / RC) | `sprint_w18` (Nom / RC) | `spin_x8` (Nom / RC) | `stow_f` (Nom / RC) | Total Pass | Secondary Falls | Post `gself` (`>=20N`) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| *Dec 12 `E0_v4_r2s` (`trig=1`)* | *0/15\* / 7/14* | *13/15 / 10/14* | *13/15 / 10/14* | *13/15 / 10/14* | *76/116 (65.5%)* | *19 / 116* | — |
| *Dec 12 `e0.pt` (`trig=1`)* | *0/15\* / 4/14* | *10/15 / 4/14* | *12/15 / 2/14* | ***0/15 / 0/14 (0%)*** | *32/116 (27.6%)* | *32 / 116* | — |
| **`E0_v4_r2s` Hardened Gate** | `15/15` / **`0/11`†** | `14/15` / **`11/11`** | `14/15` / **`11/11`** | `14/15` / **`11/11`** | **`90/104 (86.5%)`** | **`0 / 104`** ✅ | `4 / 104` (all 1 robot `cid=2`) |
| **`ONNX` Hardened Gate** | `15/15` / **`9/12`** | **`15/15` / `12/12`** | **`15/15` / `12/12`** | **`15/15` / `12/12`** | **`105/108 (97.2%)`** | **`0 / 108`** ✅ | **`0 / 108`** ✅ |
| `E0_v4_r2s` Legacy `trig=1` *(contrast)* | `11/15` / `3/14` | `12/15` / `9/14` | `12/15` / `9/14` | `12/15` / `7/14` | `75/116 (64.7%)` | `25 / 116` ❌ | `51 / 116` |

*†Note on `E0_v4_r2s` Hardened `hold_spotanchor` RC (`0/11`)*: **Zero secondary falls (`0/11`, `min_up = 0.989–0.994`) and zero Loop-4 oscillation (`qdl_std = 0.011–0.084 rad/s`)** — every single case failed strictly on slow backward drift (`vx = -0.119..-0.166 m/s`, `drift = 0.574–0.719 m > 0.45 m`) under stacked worst-case DR (`com_dx = -45 mm + imu_pitch = +2.0° + hip_bias ±0.015 + battery 0.80`), which exceeds the `±0.12 m/s` (`0.059 m/s` position-clamp) trim authority of Orin `controller.py` PD `SpotAnchor`. ONNX's `upright_mlp` had slightly lower bias (`vx = -0.088..-0.120 m/s`, `drift = 0.434–0.447 m` on 9/12).

---

## 7. Remaining Fixes Required Before Unprotected Hardware Drop-Tests

1. **Eliminate Mid-Rescue Gimbal Flipping & Slew-Collision Race (P0 — Fixes 97.7% of Self-Hits!)**:
   - **Latch `tgt_safe_y`** (`-128°` or `+52°`) once on `fallen_protect` entry (never flip 180° mid-rescue when `gx` crosses `±0.30`!).
   - **Gate hip leg-whip torque for `0.25–0.35 s`** (or hold safe low-profile leg angles until `|err_y| < 20°` or timeout `0.35 s`) AND boost fallen yaw slew torque (`±5.0–6.0 Nm` with fold held at `+20°` via stiffer fold PD) so the turret reaches the CAD-verified safe pocket BEFORE `±40 Nm` leg whips begin.
   - **Remove `<exclude body1="base_link" body2="gimbal_uwb_tray_link"/>`** (or replace `v4_guard_3` proxy with tight hull fit) in GPU training XML so RL feels ground-pinned tray↔base compression.
2. **Protect Mid-360 During Inverted (`turtle`) Roll-Over (P0)**:
   - Software tucking alone cannot stop the 22.6 kg inverted chassis from loading the top-mounted Mid-360 against concrete (`1,460–1,813 N` 10 ms median on `turtle`, `0/10` strict Gate 3). Add a **mechanical roll-cage / bumper arch** taller than the stowed Mid-360 dome before real-robot upside-down drop testing.
3. **Break the Deterministic Tail-Stand Dead-Zone (`-75°..-105°`, `88.6%` Fail) (P1)**:
   - Add deterministic zero-velocity tail-stand spawns (`pitch ∈ [-105°, -75°], roll ∈ [-30°, +30°], v_init = 0`) into Cohort 4 training AND/OR add a deterministic asymmetric hip-kick / leg-extension break-out when `gx < -0.75, |gy| < 0.35, |qd_w| > 20` (airborne wheels perched on `v4_guard_4`).
4. **Close the `GatedOrinE0V4` Blended-Zone Wheelie Gap (`4/100` RC) & Gate 2C Back-Spin (P1/P2)**:
   - Include `30°–55°` pitch-back standup transition states in `e0.pt`'s DAgger dataset (or tighten `g_tilt` onset from `0.55..0.85` to `0.72..0.90` so `rescue_mlp` finishes the full pull-up before handing off to `upright_mlp`).
   - Add negative-pitch (`-6°..-10°`) `STANDUP -> E0` handoff episodes to reduce `min_qdw` from `-25..-28 rad/s` to `> -14 rad/s`.
