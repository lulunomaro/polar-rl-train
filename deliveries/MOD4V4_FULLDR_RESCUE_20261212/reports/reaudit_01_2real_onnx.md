# Independent Red-Team Re-Audit #1: 2Real 4-Loop Stability, Orin NX Contract, `stow_f`, Handoff & ONNX Verification (Post Wave A–D)

- **Target Delivery**: `F:\RMPOLAR-RL\MOD4V4_FULLDR_RESCUE_20261212` (`MOD4v4_20261204_HW300N80`)
- **Baseline Compared Against**: [redteam_01_2real_onnx_audit.md](file:///F:/RMPOLAR-RL/MOD4V4_FULLDR_RESCUE_20261212/reports/redteam_01_2real_onnx_audit.md)
- **Audited Artifacts (`deliverable/`, strictly read-only)**:
  - Teacher `E0_v4_r2s.pt` (`2,142,041 B`, SHA-256 `828e9170122ae953...`)
  - Orin Student `e0.pt` & `e0_base.pt` (`206,462 B` each, **byte-identical**, SHA-256 `15726dfc0ea73c9b...`)
  - ONNX `e0_v4_r2s_symmetric.onnx` (`965,450 B`, SHA-256 `606f4105e5039c15...`, `GatedOrinE0V4`, opset 17)
  - `E0_CALIBRATION.json` (`1,306 B`, SHA-256 `2ba7c64a536059e7...`) & `ORIN_EXPORT_VERIFY.json` (`3,106 B`, SHA-256 `5af244bda0e215d6...`, **`"passed": false`**)
- **Compute**: `lc01@10.24.0.72` (**CPU ONLY** `CUDA_VISIBLE_DEVICES=""`, max 16 workers, `OMP_NUM_THREADS=1`; 1,024 full-mesh MuJoCo simulations + 378 dense 6×35 Jacobians + 10,000-state 4-way divergence map across Teacher / Student / Live `SymmetricE0` / ONNX)
- **Structured Data**: [reaudit_01_2real_onnx.json](file:///F:/RMPOLAR-RL/MOD4V4_FULLDR_RESCUE_20261212/reports/reaudit_01_2real_onnx.json)

---

## Overall Verdict: **NO-GO FOR REAL ORIN NX DEPLOYMENT**

Wave A–D delivered **five real, verified breakthroughs**:
1. **Orin NX Live Load & SHA-256 Lockstep FIXED**: `SymmetricE0().load_e0(e0.pt, e0_base.pt).load_calibration(E0_CALIBRATION.json)` loads cleanly with zero errors; `e0.pt` and `e0_base.pt` are exact `256-128-64` and byte-for-byte identical.
2. **ONNX Fallen Self-Rescue Distillation Collapse 100% FIXED**: `GatedOrinE0V4` (`e0_v4_r2s_symmetric.onnx`) matches Teacher to **`max |Δa| = 1.14e-5 < 1e-4`** across all `2,059` pure-fallen (`g_up == 0`) states, and achieves **`45/50 (90.0%)`** on live closed-loop Gate 3 (vs Teacher `44/50 (88.0%)`).
3. **Nominal `stow_f` `+2.45 m/s` Runaway FIXED**: All 4 artifacts (`E0_v4_r2s.pt`, `e0.pt`, live `SymmetricE0`, ONNX) pass nominal `0.28 -> 0.135 m` stow (`end_x ∈ [-0.094, +0.118] m`, `mean_vx ∈ [-0.083, -0.034] m/s`, `end_z = 0.135 m`).
4. **Student Upright Full-Mesh DR Acceptance Collapse FIXED**: `e0.pt` jumped from **`5/17` (4 falls, 187 self-hits, 2,127 roof-hits) -> `14/17` (0 falls, 0 self-hits, 4 roof-hits)** on DR stress and **`11/17 -> 14/17`** on Nominal (now matching Teacher!).
5. **Teacher Loop-4 Bode Margins Flipped All-Positive**: Teacher peak `|G(1.5 Hz)|` dropped **3.8–5.7×** (`7.56 -> 1.45` at `h28_kd12`, `8.58 -> 2.28` at `h34_kd12`), all 8/8 Gain Margins are positive (`+0.97` to `+8.67 dB` vs `-5.85 dB` before), Teacher 140-case sweep more than doubled (`15.7% -> 36.4%`), and Teacher exact Run #2 `R1_60_12` handoffs are **4/4 PASS**.

**However, deployment remains BLOCKED by four hard P0/P1 ship-stoppers:**
1. **[P0] `e0.pt` (and ONNX's upright branch) FAIL Gate 1 (`ORIN_EXPORT_VERIFY.json` itself reports `"passed": false`) and STILL ROCK on 8/8 Loop-4 Bode points** (`frob_prev = 0.377 > 0.36` at `h28`, spiking to **`0.6192`** on the 126-pt grid; `h34_kd12` still has **negative Gain Margin `-1.84 dB`**, `vx_std = 0.335 (1.00 m/s) @ 1.2 Hz`, `τ_p2p = 5.10 Nm`). Student 140-case sweep is only **`31/140 (22.1%)`** (`0/20 kp_kd_map`, `0/16 obs_delay`) and Student 96-case handoff is only **`5/96 (5.2%)`**.
2. **[P0] Split-Brain Self-Rescue Loss in `deliverable/e0.pt`**: Because Wave D trained `e0.pt` strictly on `-grav_z >= 0.72` upright states, bare `e0.pt` **collapsed on Gate 3 from `42/50 (84.0%)` -> `15/50 (30.0%)`** (`side_l 1/10`, `side_r 1/10`, **`turtle 0/10`**!). Any Orin NX deployment running `SymmetricE0(e0.pt)` loses fallen self-rescue entirely; only `e0_v4_r2s_symmetric.onnx` has the rescue head (yet inherits Student's broken Loop-4 upright rocking).
3. **[P0] Residual 2Real Drift Regressions, Unsolved `STANDUP -> E0` Backward Fly-Away, & Unfixed `R2_50hz` Gains**: Official **Gate 2 REGRESSED** (`Teacher 7/16 -> 6/16`, `Student 9/16 -> 6/16`); Teacher sweep `RUNAWAY_DRIFT` **regressed `39 -> 47`** (`corner_low22_com-45_imu+3`: `-1.32 m -> -2.954 m`, `h22_kd12`: `-0.957 m` at `com=0`); `STANDUP -> E0` still fails `72.9%` on Teacher (`26/96`) and `94.8%` on Student (`5/96`) with `31/96` backward fly-aways down to **`-26.44` / `-27.17 rad/s`** (Gate 2C: `4/8` Tea / `5/8` Stu); `R2_50hz` (`Kp=45, Kd=2.8, 50 Hz LPF 0.45`) still fails **`0/6`** on both models.
4. **[P1] Real-Car `stow_f` Failures, Uncalibrated Identity `E0_CALIBRATION.json`, & `SymmetricE0` Forward Gaps**: Under 400 Hz staggered CAN + DR, Student fails **`0/5` real-car `stow_f`** (`mean_vx = -0.176..-0.188 m/s` backward creep even at nominal `com=0, imu=0`), and Teacher **falls** at `imu+2.5°` (`end_z = 0.308 m`). `E0_CALIBRATION.json` writes uncalibrated identity `raw_demands` despite `-0.613 m/s` lag at `cmd=+2.5`, and `SymmetricE0` lacks `2π` hip-angle wrapping (`max |Δa| = 4.223`) and warps `h > 0.38` / `vx > 2.2`.

---

## Before-vs-After Executive Scorecard

| Audit Dimension | Before (2026-12-12) | After Wave A–D (2026-12-14) | Delta / Status |
| :--- | :---: | :---: | :--- |
| **Orin `SymmetricE0.load_e0()`** | **CRASH** (`512-256-128` mismatch) | **PASS** (`256-128-64`, `std_param`, `action_order`) | **FIXED** |
| **Orin `load_calibration()`** | **CRASH** (`KeyError: 'speeds'`) | **PASS** (loads cleanly; **identity `raw_demands` stub**) | **SCHEMA FIXED / UNCALIBRATED** |
| **`e0.pt` vs `e0_base.pt` SHA-256** | **MISMATCH** (134 B diff) | **BYTE-IDENTICAL** (`15726dfc...`) | **FIXED** |
| **`ORIN_EXPORT_VERIFY.json` `passed`** | N/A (not verified) | **`false`** (Student Gate 1 fail: `frob_prev=0.377`) | **SELF-FAIL** |
| **Gate 1 Nominal (3-pt)** | Tea `PASS` / Stu `PASS` | Tea **`PASS`** / Stu **`FAIL`** (`frob_prev=0.377`) | **STUDENT REGRESSION** |
| **126-pt Grid `frob_prev` Max** | Tea `0.240` / Stu `0.341` | Tea `0.380` (`3>0.36`) / Stu **`0.619`** (`34>0.36`) | **REGRESSION** |
| **Loop-4 Bode Rocking (8 pts each)** | Tea `8/8` (`GM -5.85 dB`) / Stu `8/8` (`-6.41 dB`) | Tea **`4/8` (`GM +0.97..+8.67 dB`)** / Stu **`8/8` (`GM -1.84 dB`)** | **TEA IMPROVED / STU STILL FAIL** |
| **Official Gate 2 (16-case)** | Tea `7/16` / Stu `9/16` | Tea **`6/16`** / Stu **`6/16`** | **REGRESSED (-1 / -3)** |
| **Official Gate 2B (27-case Loop-4)** | N/A | Tea **`15/27`** / Stu **`13/27`** | **FAIL** |
| **Official Gate 2C (8-case Handoff)** | N/A | Tea **`4/8`** / Stu **`5/8`** | **FAIL** |
| **140-Case Real-Car Sweep** | Tea `22/140 (15.7%)` / Stu `25/140 (17.9%)` | Tea **`51/140 (36.4%)`** / Stu **`31/140 (22.1%)`** | **IMPROVED, STILL FAIL** |
| **96-Case `STANDUP -> E0` Handoff** | Tea `3/96 (3.1%)` / Stu `2/96 (2.1%)` | Tea **`26/96 (27.1%)`** / Stu **`5/96 (5.2%)`** | **TEA R1 FIXED / OVERALL FAIL** |
| **Exact Run #2 Handoffs (8-case)** | Tea `2/8` / Stu `2/8` | Tea **`4/8` (4/4 R1, 0/4 R2)** / Stu **`2/8` (2/4 R1, 0/4 R2)** | **TEA R1 FIXED / STU & R2 FAIL** |
| **`stow_f` Nominal (4 artifacts)** | Stu **FAIL (`+2.45 m/s` runaway)** | **4/4 PASS** (`end_x ∈ [-0.094, +0.118] m`) | **FIXED (NOMINAL)** |
| **`stow_f` Real-Car Stagger + DR** | Untested | Tea **`4/5`** (1 fall `imu+2.5°`) / Stu **`0/5`** (`-0.18 m/s` creep) | **NEW FAILURE EXPOSED** |
| **ONNX Pure-Fallen vs Teacher** | `max = 12.000` (collapsed) | **`max = 1.14e-5 < 1e-4`** (`n=2,059`, `mean=4.61e-7`) | **100% FIXED** |
| **Gate 3 Paired 50 Falls (Closed-Loop)** | Tea `43/50 (86%)` / Stu `42/50 (84%)` | Tea **`44/50 (88%)`** / **ONNX `45/50 (90%)`** / Stu **`15/50 (30%)`** | **ONNX WIN / `e0.pt` COLLAPSE** |
| **Acceptance Nominal (17-case)** | Tea `14/17` / Stu `11/17` | Tea **`14/17`** / Stu **`14/17`** | **STUDENT FIXED (+3)** |
| **Acceptance DR Stress (17-case)** | Tea `15/17` / Stu `5/17` (4 falls, 187 self-hits) | Tea **`15/17`** / Stu **`14/17`** (`0` falls, `0` self-hits) | **STUDENT FIXED (+9)** |

---

## Detailed Findings & Evidence

### 1. Orin NX Drop-In Contract, `E0_CALIBRATION.json`, & Live `SymmetricE0` Forward Parity
- **Pass**: `e0.pt` (`206,462 B`) and `e0_base.pt` (`206,462 B`) are byte-identical (`SHA-256 = 15726dfc0ea73c9b1b891ed5b4c45eb0097193013eaee42eedd75434e24545da`), exact `35 -> 256 -> 128 -> 64 -> 6`, containing `distribution.std_param` and `action_order`. Both `SymmetricE0.load_e0()` and `SymmetricE0.load_calibration()` succeed cleanly with 100% SHA-256 lockstep across `E0_CALIBRATION.json` and `ORIN_EXPORT_VERIFY.json`.
- **Gap 1 — `ORIN_EXPORT_VERIFY.json` self-reports `"passed": false`**: Even the export pipeline's own gate failed because `gate1_student.worst.frob_prev = 0.377 > 0.36` at `h = 0.28 m`.
- **Gap 2 — Uncalibrated `E0_CALIBRATION.json`**: `raw_demands` and `raw_demands_reverse` are hardcoded identity `[0.0, 0.5, 1.0, 1.5, 2.0, 2.5]` at all 4 heights `[0.24, 0.28, 0.34, 0.40]`, even though the file's own `measured_vx` shows `-0.332 m/s` lag at `cmd=+2.0` (`1.6679`) and **`-0.613 m/s` lag at `cmd=+2.5`** (`1.8870`).
- **Gap 3 — Live `SymmetricE0.forward()` vs `DistilledSingleMLPE0V4(e0.pt)` Divergences**:
  - Zero divergence (`0.0000`) at `stand_h28_vx0`, `cruise_h28_vx1.5`, `stow_h135_vx0`, `spin_h28_wz10`, and `handoff_transients`.
  - **High-speed height warp**: At `vx = 2.5 / 2.6`, `SymmetricE0.observation()` activates `speed_blend` (`h -> 0.3075 / 0.32 m`) and clamps `vx -> 2.5`, producing `max |Δa| = 0.183 / 0.274` (and `+0.064 / +0.076 m/s` closed-loop velocity delta at `cmd=+2.5`).
  - **Tall stance clip**: At `h = 0.40 / 0.42 m`, `effective_height()` clips height to `0.3933 / 0.395 m` (`max |Δa| = 0.022 / 0.073`, increasing `frob_prev > 0.36` grid violations from `34/126` to `55/126`).
  - **Missing `2π` hip-angle wrap**: Adding `+2π` to `q_leg` yields **`max |Δa| = 4.2228`** on `SymmetricE0` (`0.0000` on `DistilledSingleMLPE0V4` and ONNX), causing `mean=1.539, max=9.199` divergence on multi-rotation fallen legs.
- **Gap 4 — Unpatched `controller.py` Geometry/Safety Guards**: MOD4v4 IK deltas (`h=0.42: 1.839`, `h=0.44: 1.998`, tunnel stow `0.135 m: 2.339 rad`) still exceed MOD4v3 `control_math.py` `DELTA_MAX = 1.751` and `controller.py` arm guard `1.92`, and `controller.py`'s `63°` instant cutoff still blocks real-robot fallen self-rescue unless patched.

---

### 2. Dense 126-Point 4-Loop Jacobian Audit & Gate 1 Cross-Check
Across `6 heights [0.22..0.42] × 7 pitches [-8..+8°] × 3 hip_bias [-0.03..+0.03]` (126 states, exact central-diff `eps = 1e-3`):

| Metric | Teacher Before -> After | Student `e0.pt` Before -> After | Live `SymmetricE0` After | Notes |
| :--- | :---: | :---: | :---: | :--- |
| **Gate 1 Nominal (3-pt)** | `PASS` -> **`PASS`** | `PASS` -> **`FAIL`** | **`FAIL`** | Student `frob_prev = 0.377 > 0.36` at `h28` |
| **Worst `frob_leg_qd`** | `0.345` -> `0.512` (`0 > 0.65`) | `0.306` -> `0.500` (`0 > 0.65`) | `0.492` | Vertical mode `qd_vert` well-controlled (`0.239 / 0.249`) |
| **Worst `sym60`** | `0.719` -> `1.164` (`1 > 1.15`) | `0.593` -> `0.934` (`0 > 1.00`) | `0.942` | Relaxed via mode-projected vertical damping |
| **Worst `frob_prev`** | `0.240` -> **`0.380`** (`3 > 0.36`) | `0.341` -> **`0.619`** (`34 > 0.36`) | **`0.619`** (`55 > 0.36`) | **Major Student regression** (`h=0.22, p=-8°, hb=+0.03`) |
| **Worst `sumW`** | `0.768` -> `0.871` (`0 > 0.92`) | `0.818` -> `0.886` (`0 > 0.92`) | `0.880` | `21/126` Tea & `51/126` Stu exceed `0.72` |
| **`leg_q_int` Range** | `[1.509, 1.723]` -> `[1.454, 1.728]` | `[1.412, 1.683]` -> `[1.510, 1.852]` | `[1.538, 1.852]` | Student exceeds `1.78` on `21/126` points |
| **Mirror Equivariance (256)** | `0.00e+00` -> `0.00e+00` | `0.00e+00` -> `0.00e+00` | `0.00e+00` | Exact bilateral symmetry preserved |

---

### 3. Loop-4 `SpotAnchor` Bode Sine-Sweep & Closed-Loop Rocking (`h × Kd`)
Exact real `controller.py` `SpotAnchor` `C_anc(s) = 0.42/s + 0.22/(1 + 0.025s)`, 100 Hz staggered leg CAN, 400 Hz LPF 0.30, `obs_delay=4`:

| Point | Teacher `\|G(1.5)\|` (Old→New) | Teacher `\|L_anc(1.5)\|` / GM | Teacher CL `vx_std` (`p2p`) / `qdl` / `τ_p2p` / Rock | Student `\|G(1.5)\|` (Old→New) | Student `\|L_anc(1.5)\|` / GM | Student CL `vx_std` (`p2p`) / `qdl` / `τ_p2p` / Rock |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| `h24, Kd1.2` | `4.45 → 0.78` | `0.18` / **`+8.7 dB`** | `0.039` (`0.13`) / `0.039` / `0.71` / **PASS** | `3.29 → 1.10` | `0.25` / `+3.0 dB` | `0.087` (`0.28`) / `0.189` / `0.75` / **ROCK (0.8 Hz)** |
| `h24, Kd2.0` | `1.00 → 0.50` | `0.11` / **`+5.0 dB`** | `0.050` (`0.16`) / `0.051` / `0.73` / **PASS** | `0.65 → 0.52` | `0.12` / `+3.7 dB` | `0.092` (`0.28`) / `0.163` / `0.71` / **ROCK (0.8 Hz)** |
| **`h28, Kd1.2`** | **`7.56 → 1.45`** | `0.33` / **`+2.2 dB`** | `0.079` (`0.26`) / `0.151` / `0.97` / **ROCK (0.8 Hz)** | **`7.01 → 2.30`** | `0.52` / **`+0.3 dB`** | **`0.218` (`0.66`) / `0.557` / `1.01` / ROCK (1.2 Hz)** |
| `h28, Kd2.0` | `3.54 → 0.84` | `0.19` / `+4.1 dB` | `0.097` (`0.30`) / `0.152` / `0.99` / **ROCK (0.8 Hz)** | `1.16 → 0.88` | `0.20` / `+3.0 dB` | `0.159` (`0.49`) / `0.331` / `0.83` / **ROCK (1.0 Hz)** |
| **`h34, Kd1.2`** | **`8.58 → 2.28`** | `0.52` / **`+1.0 dB`** | `0.126` (`0.40`) / `0.234` / `1.37` / **ROCK (1.0 Hz)** | **`9.15 → 4.83`** | **`1.10` / `-1.8 dB`** | **`0.335` (`1.00`) / `0.859` / `5.10` / ROCK (1.2 Hz)** |
| `h34, Kd2.0` | `4.87 → 1.02` | `0.23` / `+2.1 dB` | `0.111` (`0.34`) / `0.163` / `1.20` / **ROCK (0.8 Hz)** | `1.67 → 0.81` | `0.19` / `+0.4 dB` | `0.190` (`0.57`) / `0.378` / `1.09` / **ROCK (1.0 Hz)** |
| `h40, Kd1.2` | `5.26 → 1.46` | `0.33` / **`+5.6 dB`** | `0.047` (`0.16`) / `0.043` / `0.66` / **PASS** | `6.28 → 1.40` | `0.32` / `+1.3 dB` | `0.113` (`0.36`) / `0.201` / `0.45` / **ROCK (1.0 Hz)** |
| `h40, Kd2.0` | `1.08 → 0.81` | `0.18` / **`+7.7 dB`** | `0.052` (`0.17`) / `0.040` / `0.65` / **PASS** | `1.32 → 0.41` | `0.09` / `+2.7 dB` | `0.095` (`0.30`) / `0.141` / `0.54` / **ROCK (0.8 Hz)** |

- **Root Cause of Student Loop-4 Degradation**: While Wave B/C mode-projected regularization eliminated Teacher's violent 1.5–1.8 Hz negative-margin limit cycle (flipping all 8 Teacher GMs positive and slashing `τ_p2p` at `h34_kd12` from `6.48 -> 1.37 Nm`), Wave D's `256-128-64` DAgger distillation only matched equilibrium Jacobians weakly (`7.0 * l_jac` vs `16.0 * l_up + 50.0 * l_eq`), allowing Student `frob_prev` to double (`0.377 / 0.619`) and pushing `peak|L|` back above `1.0` (`1.07` at `h28_kd12`, `1.24` at `h34_kd12`, `GM = -1.84 dB`).

---

### 4. 10,000-State Teacher vs Student (`e0.pt`) vs ONNX (`GatedOrinE0V4`) Divergence Map

| Regime (`n=1,250` each) | Teacher vs `e0.pt` Mean / P95 / Max (`>1.0`) | Teacher vs ONNX Mean / P95 / Max (`>1.0`) | PyTorch Gated vs ONNX Max | Student vs Live `SymmetricE0` Max |
| :--- | :---: | :---: | :---: | :---: |
| `upright_standing` | `0.0359` / `0.1621` / `0.3006` (`0.0%`) | `0.0359` / `0.1621` / `0.3006` (`0.0%`) | `1.07e-6` | `0.0798` |
| `high_speed_cruise` | `0.0378` / `0.2163` / `0.6417` (`0.0%`) | `0.0378` / `0.2163` / `0.6417` (`0.0%`) | `9.54e-7` | `0.1061` |
| `spin_top` | `0.0522` / `0.2798` / `0.6207` (`0.0%`) | `0.0522` / `0.2798` / `0.6207` (`0.0%`) | `1.43e-6` | `0.0000` |
| `tunnel_crouch` | `0.0471` / `0.1638` / `0.5084` (`0.0%`) | `0.0471` / `0.1638` / `0.5084` (`0.0%`) | `9.54e-7` | `0.0000` |
| `handoff_transients` | `0.1007` / `0.5715` / `1.1737` (`0.4%`) | `0.1007` / `0.5715` / `1.1737` (`0.4%`) | `1.43e-6` | `1.00e-6` |
| **`extreme_tilt` (25–62°)** | `1.5517` / `8.9525` / `12.000` (`92.0%`) | `0.4953` / `2.7455` / `6.0874` (`42.6%`) | `4.63e-6` | `2.00e-6` |
| **`fallen_postures`** | **`1.8220` / `11.038` / `12.000` (`55.6%`)** | **`0.0572` / `0.5949` / `3.2025` (`1.4%`)** | `7.63e-6` | `9.1992` |
| `ood_4sigma` | `2.7974` / `12.000` / `12.000` (`99.8%`) | `0.1079` / `2.1931` / `8.6124` (`7.0%`) | `1.43e-5` | `12.000` |

- **ONNX Pure-Fallen (`g_up == 0`) Exactness Proof**:
  - Across **all `2,059` pure-fallen states** (`g_up == 0`, across `fallen_postures`, `extreme_tilt`, `ood_4sigma`): ONNX vs Teacher **`max |Δa| = 1.14e-5`** (`mean = 4.61e-7`) — **well below `1e-4`**!
  - Inside `fallen_postures` (`n=1,250`): `704` pure-fallen frames (`g_up == 0`) match Teacher to **`1.14e-5`**; `96` blend-zone frames (`0 < g_up < 1`) peak at **`3.2025`**; `450` recovered-upright frames (`g_up == 1`) peak at **`2.2371`** (reflecting the `-grav_z >= 0.72` filter gap in `student.upright_mlp`).
  - Across **all `6,250` pure-upright states** (`g_up == 1`): ONNX vs `e0.pt` **`max |Δa| = 1.43e-6`**.
  - **ONNX Structural/Safety Check**: `onnx.checker` PASS, `all_finite = True`, `max_abs = 6.0000`, `mirror_max_err = 0.00e+00`.
  - **Warning on `e0.pt` (bare PyTorch)**: On the `2,059` pure-fallen states, `e0.pt` vs Teacher has `mean = 2.928, max = 12.000` (vs `mean = 0.221` before Wave D) because fallen training data was intentionally removed from `e0.pt`.

---

### 5. `stow_f` Anti-Runaway Verification (Nominal & Real-Car Stagger Stress)

| Test Case (`3.0 s`, `cmd_vx = 0`) | Teacher (`E0_v4_r2s.pt`) | Student (`e0.pt`) | Live `SymmetricE0` / ONNX |
| :--- | :---: | :---: | :---: |
| **`stow_f` Nominal (`0.28 → 0.135`)** | **PASS** (`x=+0.064`, `vx=-0.083`, `z=0.135`) | **PASS** (`x=+0.118`, `vx=-0.034`, `z=0.135`) | `Sym`: **PASS** (`+0.118`) / `ONNX`: **PASS** (`-0.094`, `vx=-0.083`) |
| `stow_hold135` Nominal (`0.135` static) | **PASS** (`x=-0.023`, `vx=-0.009`, `z=0.135`) | **PASS** (`x=-0.100`, `vx=-0.036`, `z=0.135`) | — |
| `stow_f` Real-Car Stagger (`nom`) | **PASS** (`x=+0.363`, `vx=-0.030`, `z=0.135`) | **FAIL** (`x=-0.118`, **`vx=-0.188`**, `z=0.138`) | — |
| `stow_f` Real-Car Stagger (`com-45`) | **PASS** (`x=+0.115`, `vx=-0.001`, `z=0.135`) | **FAIL** (`x=-0.288`, **`vx=-0.176`**, `z=0.135`) | — |
| `stow_f` Real-Car Stagger (`com+45`) | **PASS** (`x=+0.448`, `vx=-0.007`, `z=0.135`) | **FAIL** (`x=+0.152`, **`vx=-0.182`**, `z=0.146`) | — |
| `stow_f` Real-Car Stagger (`imu+2.5°`) | **FAIL — FELL** (`z=0.308`, `max_vx=1.019`) | **FAIL** (`x=-0.179`, **`vx=-0.184`**, `z=0.139`) | — |
| `stow_f` Real-Car Stagger (`imu-2.5°`) | **PASS** (`x=+0.280`, `vx=-0.001`, `z=0.135`) | **FAIL** (`x=-0.107`, **`vx=-0.183`**, `z=0.138`) | — |

- Nominal `stow_f` runaway (`+2.45 m/s`) is genuinely resolved on all 4 artifacts. However, under real-car 400 Hz staggered CAN + LPF 0.30 + `Kp=60/Kd=1.2`, **`e0.pt` consistently creeps backward at `-0.176..-0.188 m/s` (0/5 pass)**, and Teacher tips over at `imu+2.5°`.

---

### 6. 140-Case Real-Car `controller.py` Sweep & Official Gate 2 / 2B

| Group (`n` per model) | Teacher Before → After | Student Before → After | Remaining Dominant Failure Mode(s) |
| :--- | :---: | :---: | :--- |
| `com_sweep` (28) | `8/28` → **`10/28`** | `12/28` → **`9/28`** | Tea passes `com ∈ [-55..0]` w/ Anc (`Kd1.2`), fails all `com >= +25` (`1.1 Hz` rock up to `8.59 Nm`) & `com <= -45 / >= +25` w/o Anc (drift) |
| `imu_sweep` (16) | `1/16` → **`3/16`** | `2/16` → **`4/16`** | `RUNAWAY_DRIFT` (`±3.5°` up to `+0.70 m`) & `SPOTANCHOR_ROCK` (`-2°` & Student `+2°`) |
| `kp_kd_map` (20) | `2/20` → **`7/20`** | `0/20` → **`0/20`** | Tea passes `Kp=60/Kd∈{0.8,1.2}` & `Kp=70/Kd∈{0.8..2.0}`, fails `Kd>=1.6` & `Kp=45`; **Student fails ALL 20/20** (`SPOTANCHOR_ROCK`) |
| `r2_and_learner` (6) | `1/6` → **`1/6`** | `1/6` → **`1/6`** | **All 4/4 `R2_50hz` (`Kp=45, Kd=2.8, 50 Hz LPF 0.45`) STILL FAIL** (`0.57 Hz` rocking, `vx_std = 0.11–0.24 m/s`) |
| `obs_delay` (16) | `1/16` → **`3/16`** | `0/16` → **`0/16`** | Tea passes `delay 4/6/8 @ com=0, Kd1.2`; `com+45` still rocks (`delay2_kd12_com+45`: `τ_p2p = 9.23 Nm`); **Student fails 0/16** |
| `hw_perturb` (24) | `4/24` → **`12/24`** | `4/24` → **`7/24`** | `hip_bias ±0.035` drifts **`+1.279 m / -0.951 m`** (Tea), `+1.036 m / -0.767 m` (Stu); `com+45` perturbations still rock (`8.61 Nm`) |
| `gimbal_sweep` (8) | `2/8` → **`5/8`** | `2/8` → **`3/8`** | `gim_com+45`, `gim_imu-25`, `gim_R2_com-45` fail; Student also fails `gim_nom_Anc` & `gim_nom_noAnc` |
| `height_delta` (10) | `2/10` → **`6/10`** | `2/10` → **`4/10`** | `h22` drifts **`-0.957 m`** (Tea) / rocks **`8.06 Nm, qdl=1.534`** (Stu); Student also fails `h40` |
| `compound_corners` (12) | `1/12` → **`4/12`** | `2/12` → **`3/12`** | `corner_low22_com-45_imu+3`: **`-2.954 m` (`vx=-0.55 m/s`)** Tea; `corner_real_typical_R1`: `-0.515 m` Tea / `-0.311 m` Stu; `corner_light_spr_stiff_kd08`: **`9.92 Nm`** Tea / `6.82 Nm` Stu |
| **TOTAL (140 × 2 = 280)** | **`22/140 (15.7%)` → `51/140 (36.4%)`** | **`25/140 (17.9%)` → `31/140 (22.1%)`** | **Tea: `58` Rock / `47` Drift / `0` Fall / `0` 13.8Hz** · **Stu: `83` Rock / `39` Drift / `0` Fall / `0` 13.8Hz** (`23` Tea-PASS / Stu-FAIL disagreements!) |

- **Official Gate 2 (16-case)**: Teacher **`7/16 → 6/16`**, Student **`9/16 → 6/16`**. Loop-1 (`13.8 Hz`) remains strictly `0/280` (`max_qdl_hf = 0.0765` Tea / `0.0375` Stu), and `08_com+45_noAnc` self-excitation vanished (`9.89 → 0.86 Nm`), but steady-state drift under CoM/IMU/hip-bias offsets keeps `10/16` cases failing.
- **Official Gate 2B (27-case Loop-4)**: Teacher **`15/27`**, Student **`13/27`** (exact match with `ORIN_EXPORT_VERIFY.json`). All `com+45` cases still fail (`h34_kp60_kd12_com+45` `τ_p2p = 10.26 Nm` Tea / `8.23 Nm` Stu), all `h24_com-45` fail backward drift (`-0.59..-0.88 m` Tea), and Student additionally fails nominal `h34_com+0` (`5.32 Nm`).

---

### 7. 96-Case `STANDUP -> E0` Handoff Audit & Official Gate 2C
- **Teacher (`E0_v4_r2s.pt`)**: **`3/96 (3.1%) → 26/96 (27.1%)`** (`handoff_grid 20/80`, `handoff_extreme 2/8`, **`handoff_run2_exact 4/8`**).
  - **Run #2 Exact (`h=0.23, pitch=+9°, wy=-1.10, qdw=+11.0`)**: **All 4/4 `R1_60_12` cases PASS** (both `com=0` & `com=-45`, `pazero` & `paq_init`; `min_qdw = -2.26..-3.88 rad/s`, `vx_std = 0.022–0.053`, down from `-13.4 rad/s` rocking!). **All 4/4 `R2_45_28` cases still FAIL** (`vx_std = 0.157–0.225`).
  - **Remaining Failures**: `58/96` `SPOTANCHOR_ROCK_1P5HZ`, **`31/96` `BACKWARD_FLYAWAY`** (worst: `ho_ext_h36_p-10_vx-0.3_R1_60_12` **`min_qdw = -26.44 rad/s`**, `ho_h22_p-5_vx-0.3_pazero_R2_45_28` **`min_x = -0.491 m`**), `8/96` `WHEEL_KICK_SPIKE`, `29/96` `HANDOFF_DRIFT`.
- **Student (`e0.pt`)**: **`2/96 (2.1%) → 5/96 (5.2%)`** (`handoff_grid 2/80`, `handoff_extreme 1/8`, `handoff_run2_exact 2/8`).
  - **`89/96` STILL FAIL `SPOTANCHOR_ROCK_1P5HZ`**, `31/96` `BACKWARD_FLYAWAY` (worst `min_qdw = -27.17 rad/s`, `min_x = -0.637 m`), `40/96` `HANDOFF_DRIFT`. On Run #2 exact `com=0`, Student `R1_60_12` still rocks (`vx_std = 0.058–0.065, qdl = 0.39–0.46`).
- **`prev_a = 0` vs `q_init` Torque Spike**: Unchanged — at `h = 0.22 m`, `prev_a = 0` still doubles peak hip torque (`23.44 Nm` vs `11.12–11.32 Nm`).
- **Official Gate 2C (8-case)**: Teacher **`4/8`**, Student **`5/8`** (both fail `p-8/vx-0.3`, `p-10/vx-0.3` with `-23.8..-28.3 rad/s` fly-away, and `R2_45_28 p-6`; Teacher also fails `ho_h23_p+9_run2_R1` with `end_x = -0.406 m`).

---

### 8. Closed-Loop Parity: Gate 3 (50 Paired Falls), Full-Mesh Acceptance (17-Case), & Velocity Calibration

#### Gate 3 (50 Paired Random Falls × 3 Models, exact seeds `20261212 + k*9973`)
| Model | Overall | `nose` | `tail` | `side_l` | `side_r` | `turtle` | Verdict |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :--- |
| Teacher `E0_v4_r2s.pt` (Before → After) | `43/50 (86%)` → **`44/50 (88.0%)`** | `9/10` | `7/10` | `9/10` | `10/10` | `9/10` | **PASS** |
| **ONNX `e0_v4_r2s_symmetric.onnx`** (Live RefEval) | `42/50` (old) → **`45/50 (90.0%)`** | `9/10` | `7/10` | **`10/10`** | **`10/10`** | **`9/10`** | **PASS (Matches/Beats Teacher!)** |
| **Student `e0.pt`** (Bare PyTorch) | `42/50 (84%)` → **`15/50 (30.0%)`** | `6/10` | `7/10` | **`1/10`** | **`1/10`** | **`0/10`** | **CATASTROPHIC REGRESSION** |

#### Full-Mesh Acceptance Parity (Nominal & DR Stress, 17 Cases)
| Mode / Model | `flat_cruise` | `yaw_and_spin` | `tunnel_250mm` | `ramp_17deg` | Total (Old → New) | Remaining Failures |
| :--- | :---: | :---: | :---: | :---: | :---: | :--- |
| Teacher Nominal | `6/8` | `6/6` | `1/2` | `PASS` | `14/17 → 14/17` | `cruise_2.6` (`vx_mae=0.584`), `start_stop_2.0` (`0.573`), `tunnel` (`7 roof_hits`) |
| **Student Nominal** | `6/8` | `6/6` | `1/2` | **`PASS`** | **`11/17 → 14/17`** | Matches Teacher identically (`0.591`, `0.622`, `6 roof_hits`, `0 self_hits`) |
| Teacher DR Stress | `6/8` | `6/6` | `2/2` | `PASS` | `15/17 → 15/17` | `cruise_2.6` (`0.695`), `start_stop_2.0` (`0.589`); `0` falls/self/roof hits |
| **Student DR Stress** | **`6/8`** | **`6/6`** | **`1/2`** | **`PASS`** | **`5/17 → 14/17`** | **`0` falls, `0` self-hits** (was `4` falls, `187` self-hits); `tunnel` `4 roof_hits` |

#### Closed-Loop Velocity Calibration (`cmd_vx ∈ [-2.0..+2.5]`)
- **Nominal CAD**: Student tracks Teacher within `≤ 0.073 m/s` everywhere (`cmd=+2.5`: Teacher `1.892` vs Student `1.890` vs Live `SymmetricE0` `1.954`, gap slashed from `-0.345` to `-0.002 m/s`). However, Teacher's own speed ceiling dropped from `2.060 -> 1.892 m/s`, causing persistent `cruise_2.6` failure.
- **Real-Car Plant (`CoM -45, mass 0.90x, IMU +2°, Kp=60/Kd=1.2, stagger`)**: Student tracks Teacher tightly across forward speeds (`cmd=+2.5`: `1.740` vs `1.790`, down from `-0.856 m/s` gap), **but overshoots reverse `cmd=-2.0` by `-0.472 m/s` (`-2.719` vs `-2.247 m/s`)**, and `cmd=0.0` still drifts backward (`-0.183 m/s` Tea / `-0.100 m/s` Stu).

---

## Remaining Actionable Fix List (Required Before Real Orin NX GO)

1. **Fix Student `e0.pt` Gate-1 & Loop-4 Distillation Regression (P0)**: Re-distill `upright_mlp` with explicit `frob_prev <= 0.30` and Loop-4 closed-loop / `G(1.5 Hz)` Jacobian matching across `h ∈ [0.22, 0.42]`, pitch `[-8, +8°]`, and `com ±45 mm` so `ORIN_EXPORT_VERIFY.json` passes Gate 1 (`frob_prev <= 0.36`) and Student Loop-4 Bode matches Teacher's positive Gain Margins (`h34_kd12 GM > +2 dB`, `kp_kd_map` & `obs_delay` no longer `0/20` & `0/16`).
2. **Resolve Orin NX Deployment Path (`e0.pt` vs `e0_v4_r2s_symmetric.onnx`) (P0)**: Either deploy `e0_v4_r2s_symmetric.onnx` as the sole Orin NX runtime artifact (since `e0.pt` has only `30%` Gate 3 and `0/10` turtle rescue!) AND include `tilt ∈ [32°, 57°]` states when distilling `upright_mlp` to close the blend-zone divergence (`max 6.087`), OR explicitly document `e0.pt` as upright-only (no self-rescue).
3. **Eliminate Teacher/Student Residual 2Real Drift, Negative-Pitch Handoff Fly-Away & `R2_50hz` Rocking (P0)**: Reduce low-height (`h=0.22–0.24`) backward drift (`-2.95 m` on `corner_low22`), add negative-pitch (`-5°..-10°, vx=-0.3`) handoff damping to kill `-26..-28 rad/s` backward fly-away, widen `controller.py` `learned_pitch_rad` gating, and replace hardcoded `R2` gains (`Kp=45, Kd=2.8, 50 Hz LPF 0.45`) in Orin `controller.py` with verified `R1` gains + MOD4v4 `LEG_DELTA_BOUNDS_V4`.
4. **Calibrate `E0_CALIBRATION.json` & Fix Real-Car `stow_f` Creep (P1)**: Populate true inverted `raw_demands` / `raw_demands_reverse` tables (not identity) to close the `-0.613 m/s` velocity lag, and add 400 Hz staggered-CAN + DR `stow_f` rollouts to DAgger so `e0.pt` stops `-0.18 m/s` backward creep under real-car stagger.
