# Red-Team Audit #1: 2Real 4-Loop Stability, Real `controller.py` Hardware Mismatch, `STANDUP->E0` Handoff & ONNX/Student Parity

- **Target Delivery**: `F:\RMPOLAR-RL\MOD4V4_FULLDR_RESCUE_20261212` (`MOD4v4_20261204_HW300N80`)
- **Models Audited**: Teacher `deliverable/E0_v4_r2s.pt` (`c3965c9e...`), Orin Student `deliverable/e0.pt` (`18edb6cd...`), `deliverable/e0_base.pt` (`4f3a5c2f...`), ONNX `deliverable/e0_v4_r2s_symmetric.onnx` (`3a4ab6ff...`), Calibration `deliverable/E0_CALIBRATION.json` (`e3c5279f...`)
- **Compute**: `lc01@10.24.0.72` (Dual RTX 4090, `CUDA_VISIBLE_DEVICES=0`, 24 CPU workers, 868 full-mesh 2 kHz/400 Hz MuJoCo simulations + 126-point dense Jacobians + 10,000-state divergence map)
- **Structured Data**: `F:\RMPOLAR-RL\MOD4V4_FULLDR_RESCUE_20261212\reports\redteam_01_2real_onnx_audit.json`

## Overall Verdict: **HARD NO-GO FOR REAL ORIN NX DEPLOYMENT**

- **4-Loop 2Real Stability**: **FAIL** — Loop 1 (13.8 Hz vertical bounce) was suppressed (`0/280` high-freq oscillation), **but at the cost of breaking Loop 4 (`SpotAnchor` 1.2–1.8 Hz fore-aft rocking limit cycle) across 16/16 Bode & closed-loop points** (`|G(1.5 Hz)| = 7.01–9.15`, `|L_anc(1.5 Hz)| = 1.60–2.09`, **Gain Margin `-4.1` to `-6.4 dB`**). Real-car `controller.py` 140-scenario sweep passes only **15.7% (22/140)** on Teacher and **17.9% (25/140)** on Student; `STANDUP -> E0` handoff passes only **3.1% (3/96)** / **2.1% (2/96)** with backward fly-away down to **`-27.3 rad/s` (`-1.71 m/s`)**.
- **Teacher (`E0_v4_r2s.pt`) vs Orin Student (`e0.pt`) Parity**: **CATASTROPHIC FAIL** — `deliverable/e0.pt` **crashes on load** in Orin NX `SymmetricE0` (`512-256-128` vs `256-128-64`), `E0_CALIBRATION.json` **crashes on load** (`KeyError: 'speeds'`), open-loop divergence hits **`12.000` (full opposite rail `-6` vs `+6`)** on 94.6% of extreme-tilt and 15.1% of fallen states, and closed-loop DR acceptance collapses from **15/17 (0 falls, 0 self-hits)** on Teacher to **5/17 (4 falls, 187 self-hits, 2,128 tunnel roof-hits)** on Student!
- **ONNX (`e0_v4_r2s_symmetric.onnx`) vs Student (`e0.pt`) Parity**: **PASS (Exact Mirror of Broken Student)** — `onnx.checker` + `ReferenceEvaluator` across 256 stratified states matches `e0.pt` to `max |Δa| = 2.38e-6`, strictly clamped `<= 6.0`, meaning ONNX faithfully reproduces every failure of `e0.pt`.

---

## Ranked Bugs

### [P0 CRITICAL] BUG-01: Loop-4 `SpotAnchor` 1.2–1.8 Hz Rocking Limit Cycle Across Entire Envelope (`16/16` Bode/CL Rock; `99/140` Teacher & `97/140` Student Sweep Failures)
- **Root Cause**: `mod4v4_r2s_ppo.py:120-129` penalized the *full* Frobenius norm `||J[:4, qd_leg]||_F <= 0.34` (instead of projecting onto the vertical-bounce mode `v_vt = [+0.5, -0.5, +0.5, -0.5]` as in MOD4v3 `v3j9`), indiscriminately crushing fore-aft leg-swing damping while forcing high common-mode leg position feedback `leg_q_int ∈ [1.56, 1.78]` and omitting Loop-4 margin completely.
- **Exact Gate 2 Root-Cause Proof (`com+45` & `imu-3deg`)**: FFT + trajectory Jacobian analysis proves Gate 2's `09_com+45_SpotAnc` (`qdl_std = 1.72`, `tau_p2p = 14.59 Nm` Teacher / `16.17 Nm` Student) and `12_imu-3deg_SpotAnc` (`qdl_std = 1.42`, `tau_p2p = 8.62 Nm`) are **NOT 13.8 Hz vertical bounce** (`qdl_hf_rms <= 0.13 rad/s` across all 280 cases!). They are a **1.33–1.67 Hz fore-aft pendulum/leg-swing limit cycle** (`fft_qd = 1.33 Hz @ 2.28 rad/s`, `fft_P = 1.33 Hz @ 4.97°`, `fft_vx = 1.33 Hz @ 0.234 m/s`), where `J_wh_cvx` drops to `-0.015` and trajectory `sym60` spikes to `1.42`. Even **without `SpotAnchor`**, `08_com+45_noAnc` self-excites at **1.33–1.67 Hz** (`tau_p2p = 9.89 Nm` Teacher / `13.39 Nm` Student).
- **Loop-4 Bode Sine-Sweep & Closed-Loop Verification** (exact real `controller.py` `SpotAnchor` `C_anc(s) = 0.42/s + 0.22/(1+0.025s)`):

| Point | Teacher `|G(1.5)|` | Teacher `|L_anc(1.5)|` | Teacher Peak `|L|` / GM | Teacher CL `vx_std` (`p2p`) / `qdl` / `τ_p2p` | Student `|G(1.5)|` | Student `|L_anc(1.5)|` | Student Peak `|L|` / GM | Student CL `vx_std` (`p2p`) / `qdl` / `τ_p2p` |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `h24, Kd1.2` | 4.45 | **1.02** | 1.02@1.5Hz (`-0.1 dB`) | `0.182` (`0.58`) / 0.58 / 1.46 | 3.29 | 0.75 | **1.18@1.2Hz (`-1.4 dB`)** | `0.275` (`0.82`) / 0.82 / 2.07 |
| `h24, Kd2.0` | 1.00 | 0.23 | 0.61@1.0Hz (`+4.3 dB`) | `0.053` (`0.18`) / 0.11 / 0.66 | 0.65 | 0.15 | 0.94@1.0Hz (`+0.6 dB`) | `0.142` (`0.43`) / 0.32 / 1.23 |
| **`h28, Kd1.2`** | **7.56** | **1.73** | **2.19@1.8Hz (`-4.7 dB`)** | **`0.496` (`1.47 m/s`) / 1.48 / 5.40** | **7.01** | **1.60** | **1.82@1.8Hz (`-4.1 dB`)** | **`0.415` (`1.29 m/s`) / 1.25 / 6.46** |
| `h28, Kd2.0` | 3.54 | 0.81 | **1.00@1.2Hz (`0.0 dB`)** | `0.205` (`0.63`) / 0.52 / 1.21 | 1.16 | 0.27 | **1.19@1.0Hz (`-0.3 dB`)** | `0.236` (`0.71`) / 0.51 / 1.76 |
| **`h34, Kd1.2`** | **8.58** | **1.96** | **2.37@1.8Hz (`-5.8 dB`)** | **`0.552` (`1.71 m/s`) / 1.46 / 6.48** | **9.15** | **2.09** | **2.69@1.8Hz (`-6.4 dB`)** | **`0.602` (`1.78 m/s`) / 1.69 / 9.32** |
| `h34, Kd2.0` | 4.87 | **1.11** | **1.27@1.2Hz (`-2.1 dB`)** | `0.337` (`1.02`) / 0.71 / 1.98 | 1.67 | 0.38 | **1.21@1.0Hz (`-0.4 dB`)** | `0.329` (`0.99`) / 0.70 / 4.16 |
| `h40, Kd1.2` | 5.26 | **1.20** | **1.20@1.5Hz (`-1.6 dB`)** | `0.345` (`1.05`) / 0.78 / 2.07 | 6.28 | **1.43** | **1.62@1.8Hz (`-3.1 dB`)** | `0.450` (`1.32`) / 1.18 / 5.91 |
| `h40, Kd2.0` | 1.08 | 0.25 | 0.68@0.8Hz (`+3.5 dB`) | `0.065` (`0.22`) / 0.08 / 0.61 | 1.32 | 0.30 | 0.63@1.0Hz (`+4.1 dB`) | `0.053` (`0.19`) / 0.06 / 0.60 |

- **Worst Sweep Rocking**: Teacher `delay2_kd12_com+45` (`tau_p2p = 18.65 Nm`, `qdl_std = 2.219 @ 1.4 Hz`, `vx_std = 0.190`); Student `corner_fwd_com_imu_neg` (`tau_p2p = 21.99 Nm`, `qdl_std = 2.156 @ 1.4 Hz`) and `com+55_anc_real_full_kd12` (`tau_p2p = 19.64 Nm`).
- **Repro**: `h=0.28 m, Kp=60, Kd=1.2, 100 Hz stagger, 400 Hz LPF 0.30, obs_delay=4, real controller.py SpotAnchor ON` (even at `com_dx = 0 mm`!).

---

### [P0 CRITICAL] BUG-02: Orin NX Drop-In Contract Completely Broken (`e0.pt` & `E0_CALIBRATION.json` Crash Immediately on Load)
- **`SymmetricE0.load_e0()` Crash**: Orin NX `manual_fsm_model.py:21-23` defines `35 -> 256 -> 128 -> 64 -> 6` (matching `weights/e0.pt` and MOD4v3 `deliverable/e0.pt`). `export_mod4v4_r2s_orin.py` exported `DistilledSingleMLPE0V4` (`35 -> 512 -> 256 -> 128 -> 6`) without `distribution.std_param` or `action_order`. Loading into `SymmetricE0` throws:
  `RuntimeError: size mismatch for 0.weight: copying a param with shape torch.Size([512, 35]) from checkpoint, the shape in current model is torch.Size([256, 35])` (7 mismatched tensors).
- **`SymmetricE0.load_calibration()` Crash**: `deliverable/E0_CALIBRATION.json` contains only `["asset", "e0_sha256", "cmd_vx_grid", "measured_vx", "pitch_trim_deg"]` — missing `speeds`, `heights`, `raw_demands`, `raw_demands_reverse`, `e0_base_sha256`. Calling `load_calibration()` throws `KeyError: 'speeds'`.
- **SHA-256 & Forward Contract Mismatch**: `e0.pt` (`736,711 B`, `18edb6cd...`) and `e0_base.pt` (`736,845 B`, `4f3a5c2f...`) differ by 134 bytes and have different SHA-256 hashes (identical weights, zip prefix difference), breaking SHA-256 lockstep verification. Furthermore, `SymmetricE0` applies `observation()` speed/height warping without `2*pi` angle wrap, whereas `DistilledSingleMLPE0V4` / ONNX applies floor-based `2*pi` wrap + `clamp(-14, 14)` without `observation()`.

---

### [P0 CRITICAL] BUG-03: Catastrophic Teacher-vs-Student Divergence & Closed-Loop Collapse of `deliverable/e0.pt` (Never Audited on Gate 2/3/4!)
- **10,000-State Open-Loop Divergence (`E0_v4_r2s.pt` vs `e0.pt`)**:

| Regime (`n=1,250` each) | Mean `|Δa|` | P95 `|Δa|` | Max `|Δa|` (`leg` / `wh`) | `> 0.50` | `> 1.00` |
| :--- | :---: | :---: | :---: | :---: | :---: |
| `upright_standing` | 0.0349 | 0.1635 | 0.3561 (`0.157` / `0.356`) | 0.0% | 0.0% |
| `high_speed_cruise` | 0.0602 | 0.3707 | 0.6835 (`0.240` / `0.683`) | 1.3% | 0.0% |
| `spin_top` | 0.0652 | 0.4010 | 0.8082 (`0.378` / `0.808`) | 2.3% | 0.0% |
| `tunnel_crouch` | 0.0994 | 0.4553 | 0.7645 (`0.765` / `0.750`) | 2.8% | 0.0% |
| `handoff_transients` | 0.1094 | 0.5845 | **1.2450** (`0.553` / `1.245`) | 8.6% | 0.5% |
| **`fallen_postures`** | 0.2209 | **2.5724** | **12.0000** (`5.864` / `12.000`) | **28.2%** | **15.1%** |
| **`extreme_tilt` (25–62°)** | **1.5897** | **9.7942** | **12.0000** (`9.256` / `12.000`) | **99.6%** | **94.6%** |
| **`ood_4sigma`** | **2.7331** | **12.0000** | **12.0000** (`10.761` / `12.000`) | **100.0%** | **99.8%** |

- **Closed-Loop Full-Mesh Acceptance Parity (`E0_v4_r2s.pt` vs `e0.pt`)**:

| Mode / Model | `flat_cruise` | `yaw_and_spin` | `tunnel_250mm` | `ramp_17deg` | Total | Catastrophic Student Failures |
| :--- | :---: | :---: | :---: | :---: | :---: | :--- |
| Teacher Nominal | `6/8` | `6/6` | `1/2` | `PASS` | `14/17` | — |
| **Student Nominal** | `5/8` | `6/6` | **`0/2`** | **`FAIL`** | **`11/17`** | `approach_fold`: **`10,196 roof_hits`, `9 self_hits`**, stuck at `1.3 m`; `ramp_17deg` stalled at `3.07 m`; `cruise_1.8` `vx_mae=0.475` |
| Teacher DR Stress | `6/8` | `6/6` | `2/2` | `PASS` | `15/17` | 0 falls, 0 self-hits, 0 roof-hits |
| **Student DR Stress** | **`3/8`** | **`2/6`** | **`0/2`** | **`FAIL`** | **`5/17`** | **4 FALLS** (`cruise_2.6` 48.7°, `tall_h42` 46.9°, `spin_-8`, `spintrans_-6`); `spin_6` flew **`6.87 m`** (`wz=1.51`); `spintrans_6_fwd` **`160 self_hits`**, `yaw_rms=54.3°`; `tunnel` **`2,127 roof_hits`, `25 self_hits`**; `ramp_17deg` **`2 self_hits`** |

- **Closed-Loop Velocity Calibration Divergence**: On nominal CAD, `e0.pt` lags Teacher by `-0.326 m/s` at `cmd=+2.0` (`1.471` vs `1.798`) and `-0.345 m/s` at `cmd=+2.5` (`1.715` vs `2.060`). On real-car plant (`CoM -45 mm, IMU +2°, Kp=60/Kd=1.2, stagger`), `cmd=+2.5` collapses to **`+1.083 m/s` vs Teacher `+1.939 m/s` (`-0.856 m/s`)**, and `cmd=0.0` drifts at `-0.164 m/s` (Teacher) / `-0.102 m/s` (Student).
- **Gate 3 (50 Paired Random Falls)**: Teacher `43/50 (86.0%)` vs Student `42/50 (84.0%)` (held up on flat ground falls because distillation included 30 fall episodes, but lacks DR/extreme-tilt generalization).

---

### [P0 CRITICAL] BUG-04: `STANDUP -> E0` Real Handoff Fails 97% of Cases (`3/96` Teacher, `2/96` Student) with Backward Fly-Away to `-27.3 rad/s`
- **96 Handoff Cases × 2 Models = 192 Simulations** (exact `controller.py` `holdoff=450 ms`, `wheel_ramp=60 ms`, `SpotAnchor` ON):
  - **Teacher**: `3/96 PASS (3.1%)` — `93/96` `SPOTANCHOR_ROCK_1P5HZ`, **`47/96 (49%)` `BACKWARD_FLYAWAY`**, `9/96` `WHEEL_KICK_SPIKE` (`>22 rad/s`). Worst: `ho_ext_h36_p-10_vx-0.3_R1_60_12` (`min_qdw = -27.3 rad/s` = `-1.71 m/s`, `min_x = -0.280 m`), `ho_ext_h26_p-10_vx-0.3_R1_60_12` (`min_qdw = -26.1 rad/s`, `P_min = -12.3°`), `R2_45_28` worst `min_x = -0.388 m`.
  - **Student**: `2/96 PASS (2.1%)` — `94/96` `SPOTANCHOR_ROCK_1P5HZ`, **`38/96 (40%)` `BACKWARD_FLYAWAY`**, `21/96` `HANDOFF_DRIFT`. Worst: `ho_ext_h26_p-10_vx-0.3_R1_60_12` (`min_qdw = -22.5 rad/s`), `R2_45_28` worst `min_x = -0.444 m`.
  - **Exact Run #2 Real-Log Handoffs (`h=0.23, pitch=+9°, wy=-1.10, qdw=+11.0`)**: Only `2/8` pass (both `com=-45mm` + `R1_60_12`). At `com=0`, `R1_60_12` reverses to `-13.4` / `-10.7 rad/s` and locks into 1.4 Hz rocking (`qdl_std = 1.41 / 1.19`); `R2_45_28` drifts `+0.31 / +0.32 m` + 0.6 Hz rocks.
  - **`prev_a = 0` vs `prev_a = q_init`**: At `h = 0.22–0.23 m`, `prev_a = 0` nearly **doubles peak hip torque spikes** (`22.9–23.4 Nm` vs `11.9–13.6 Nm`).

---

### [P1 HIGH] BUG-05: Runaway Translation Drift (`39/140` Teacher, `45/140` Student) & `SpotAnchor` Learner Lockout
- **Hip Encoder Zero-Offset (`±0.035 rad`)**: Enforced `leg_q_int ~ 1.65` turns encoder offset into permanent wheel velocity (`+0.224 m/s`, saturating `SpotAnchor`'s `±0.12 m/s` cap) -> `hip_bias+0035_noAnc`: `+1.011 m` (T) / `+1.025 m` (S); `hip_bias+0035_Anc`: `+0.807 m` (T) / `+0.734 m` (S); `corner_fwd_com_hip_pos`: **`+1.034 m` (T) / `+1.153 m` (S)**.
- **Compound Real-Car Backward Drift**: `corner_low22_com-45_imu+3` drifts **`-1.317 m` (`vx = -0.223 m/s`)** on Teacher and **`-1.151 m` (`-0.202 m/s`)** on Student; `corner_real_typical_R1` (`CoM -45, mass 0.88x, IMU +1.5°, wheel_stall=13.5`) drifts **`-0.358 m` (T) / `-0.302 m` (S)**; `spring082_com-45_Anc` drifts **`-0.402 m` (T) / `-0.288 m` (S)**.
- **Root Cause of Learner Lockout**: Real `controller.py:363-365` gates `learned_pitch_rad` behind `|obs_pitch| < 0.035 rad (2.0°)` AND `max(|qd_w|) < 2.4 rad/s`. Under real CoM/IMU mismatch or 1.4 Hz rocking, `obs_pitch` exceeds `2.0°`, freezing `learned_pitch_rad = 0.00°` permanently while the robot runs away!

---

### [P1 HIGH] BUG-06: Hardcoded Run #2 Gains in Real `controller.py` (`Kp=45, Kd=2.8, 50 Hz LPF 0.45`) Fail `10/10` Standing Cases
- Real `runtime_ref/controller.py:435-442` still hardcodes `Kp=45, Kd=2.8, leg_act_lpf_alpha=0.45` (50 Hz leg EMA). Across all 5 R2 scenarios (`nom`, `com-45`, `com+45`, `imu-3`, `corner_real_typical_R2`), **0/5 pass on Teacher and 0/5 pass on Student** due to a **0.6–0.9 Hz slow rocking limit cycle** (`vx_std = 0.10–0.21 m/s`).

---

### [P1 HIGH] BUG-07: MOD4v4 Geometry & Fallen Self-Rescue Blocked by Real `controller.py` / `control_math.py`
- `control_math.py:15` clamps `delta` to MOD4v3 `(0.1727, 1.7509)` rad and `controller.py:727` refuses arming above `1.92` rad — incompatible with MOD4v4 `LEG_DELTA_BOUNDS_V4 = (0.5529, 2.3394)`: `h=0.42 m` (`delta = 1.839`) is clipped; `h=0.44 m` (`1.998`) and **tunnel stow `0.135 m` (`2.339 rad`)** violate both clip and arm guard. `controller.py:640` also clamps teleop height to `[0.22, 0.35] m`.
- `controller.py:563` cuts power in **0 ms** at `tilt > 63°` (`FALLEN_GRAVITY_Z`) and lines `690-699` clamp `|d_l-d_r| <= 0.55`, `|m_l-m_r| <= 0.45` — completely blocking MOD4v4's 3D fallen self-rescue on real Orin NX unless `controller.py` is updated.

---

### [P1 HIGH] BUG-08: `audit_mod4v4_r2s.py` Mis-Models `controller.py` (9 Discrepancies) & `README.md` Hid Gate 2's Actual `7/16` (43.8%) Failure
- `reports/FINAL_AUDIT_G123_E0.json` actually **FAILED Gate 2 at `7/16` (43.8%)** (and our run of `e0.pt` gets `9/16`), yet `README.md` Section 2.1 omitted the `7/16` score and cherry-picked only passing rows.
- **9 Discrepancies (`audit_mod4v4_r2s.py` vs real `controller.py`)**: (1) `SpotAnchor` 200 Hz vs 400 Hz; (2) wrong gains `-0.55/-0.35` vs `-0.42/-0.22`; (3) missing `v_lpf` (`tau=25 ms`) phase lag; (4) missing `±0.14 m` sliding anti-windup, heading hold, and `learned_pitch_rad`; (5) missing wheel back-EMF stall curve; (6) missing `SAFE_EFFORT` (`32/5.5 Nm`) & handoff ramps (`450/60 ms`); (7) missing Run #2 50 Hz LPF (`0.45`); (8) missing `STANDUP -> E0` handoff & safety cutoffs; (9) `deliverable/e0.pt` never audited on Gate 2, 3, or 4.

---

### [P2 MEDIUM] BUG-09: Dense 126-Point Jacobian Violations Outside Gate 1's 3 Nominal Points
- Across `6 heights [0.22..0.42] × 7 pitches [-8..+8°] × 3 hip_bias [-0.03..+0.03]`:
  - **Teacher**: `sumW > 0.72` on `32/126` (`max 0.768`), `leg_q_int < 1.56` on `29/126` (`min 1.509`), `sym60 > 0.60` on `7/126` (`max 0.719`, and **`1.42`** on `09_com+45_SpotAnc` trajectory!), `frob_leg_qd > 0.34` on `3/126` (`max 0.345`).
  - **Student**: `frob_prev > 0.30` on **`31/126`** (`max 0.341` vs Teacher `0/126`), `leg_q_int < 1.56` on **`60/126`** (`min 1.412`), `sumW > 0.72` on `15/126` (`max 0.818`).

---

## 280-Case Real-Car `controller.py` Sweep Summary

| Group (`n` per model) | Teacher Pass | Student Pass | Dominant Failure Mode(s) |
| :--- | :---: | :---: | :--- |
| `com_sweep` (28) | `8/28` | `12/28` | `SPOTANCHOR_ROCK_1P5HZ` (all `com >= 0` w/ Anc & `com >= +25` w/o Anc); `RUNAWAY_DRIFT` (`com <= -45` w/o Anc) |
| `imu_sweep` (16) | `1/16` | `2/16` | `SPOTANCHOR_ROCK_1P5HZ` (`imu <= -2°` & `+2°` w/ Anc); `RUNAWAY_DRIFT` (`±3.5°`) |
| `kp_kd_map` (20) | `2/20` | `0/20` | `SPOTANCHOR_ROCK_1P5HZ` across virtually entire `Kp [45..70] × Kd [0.8..2.8]` grid |
| `r2_and_learner` (6) | `1/6` | `1/6` | All 4 `R2_50hz_leg` cases fail `0.6–0.9 Hz` rocking; `R1_com+45_nolearn` fails `1.4 Hz` (`16.6–17.8 Nm`) |
| `obs_delay` (16) | `1/16` | `0/16` | `SPOTANCHOR_ROCK_1P5HZ` across `delay ∈ {2,4,6,8}` (`tau_p2p` up to `18.65 Nm`) |
| `hw_perturb` (24) | `4/24` | `4/24` | `hip_bias ±0.035` runaway (`+1.01 m / -0.82 m`); `can_drop/bat/mass/spring/mu` rock at `1.4–1.7 Hz` |
| `gimbal_sweep` (8) | `2/8` | `2/8` | `SPOTANCHOR_ROCK_1P5HZ` (`gim_com+45` `tau_p2p = 16.71 / 18.35 Nm`) |
| `height_delta` (10) | `2/10` | `2/10` | `SPOTANCHOR_ROCK_1P5HZ` across `h = 0.24..0.40` (`h34` `tau_p2p = 9.49 Nm` on Student) |
| `compound_corners` (12) | `1/12` | `2/12` | `corner_low22_com-45_imu+3` `-1.32 m`; `corner_fwd_com_imu_neg` `21.99 Nm`; `corner_real_typical_R1` `-0.36 m` |
| **TOTAL (140 × 2 = 280)** | **`22/140 (15.7%)`** | **`25/140 (17.9%)`** | **Teacher: 99 Rock / 39 Drift / 0 Fall / 0 13.8Hz** · **Student: 97 Rock / 45 Drift / 0 Fall / 0 13.8Hz** |
