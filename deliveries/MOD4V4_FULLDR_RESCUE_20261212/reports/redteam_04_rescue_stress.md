# Red-Team Audit #4: Full-Posture Random Fallen Self-Rescue Stress Report

**Target**: `MOD4v4_20261204_HW300N80` (`MOD4V4_FULLDR_RESCUE_20261212`)  
**Engine**: Unmodified Full-Mesh CPU MuJoCo (`scene_gimbal_actuated.xml`, 113 convex hulls) on remote `lc01@10.24.0.72` (CPU-only, ≤28 workers)  
**Total Full-Mesh Episodes Executed**: **1,361**  
**Audit Date**: `2026-12-12 22:34:58`  
**Structured Data**: [`redteam_04_rescue_stress.json`](redteam_04_rescue_stress.json)

---

## Executive Verdict

- **`E0_v4_r2s.pt` (Dual-Branch)**: **CONDITIONAL FAIL (Hardware-Destructive Self-Collision & Dead-Zone Blockers)**  
  Maintains **88.0%** rescue rate on both 200-fall Monte Carlo (`176/200`) and 100-fall adversarial Real-Car `controller.py` (`88/100`), with `0` closure violations (`max 2.10 mm`). **However**, full-mesh contact telemetry exposes two P0 real-robot killers completely missed by Gate 3:
  1. **Right-leg ↔ Livox Mid-360 tray scissor-crush** in **60.5% (`121/200`)** of Suite A and **58.0% (`58/100`)** of Real-Car rescues (peaking at `527.6 kN` @ 400 Hz and `9.43 MN` rigid pinch @ 2 kHz, catapulting the 22.6 kg robot `3.56–4.29 m` airborne!).
  2. **Livox Mid-360 ground crushing** during active rescue in **57.0% (`114/200`)** of falls with sustained **`4,561 N` (10 ms)** and **`937 N` (50 ms, 4.2× robot weight)** forces.
- **`e0.pt` & `e0_v4_r2s_symmetric.onnx` (Orin NX Deliverable)**: **HARD REJECT — P0 RELEASE BLOCKER**  
  Suffers severe distillation collapse (**`MAE = 2.468`, `RMSE = 3.839`, `Max = 12.0`** on fallen states): drops to **83.5%** on MC-200, **82.0%** on Real-Car 100, **73.3% (-20.0 pp)** on Dynamic Knock-Over, **60.0% (-20.0 pp)** on Side Grid, and **27.6% (`32/116`)** on post-rescue handoff — **including `0/29 (0.0%)` on `stow_f`**, where pressing `F` causes an **uncontrollable `+2.45 m/s` runaway (`6–11 m`) stuck at `z = 0.187 m`** even from normal upright standing!

---

## 1. Ranked Bug Summary (P0 / P1 / P2)

| Rank | Sev | Finding | Key Evidence |
| :--- | :---: | :--- | :--- |
| **BUG-01** | **P0** | **Right-Leg ↔ Mid-360 Tray Scissor-Crush Self-Collision** | `121/200` (60.5%) Suite A, `58/100` Real-Car (`E0_v4_r2s`); `144/200` (72.0%), `79/100` (`e0.pt`). `gimbal_uwb_tray_link` tucked at `-170°` is directly struck by `right_front3/front2/rear2_link` during 360° leg whips (10 ms pinch `1,043 kN`; 2 kHz pinch `9.43 MN` launches robot `4.29 m` high). Gate 3 never checked `self_hits`! |
| **BUG-02** | **P0** | **Orin `e0.pt` / ONNX Tunnel-Stow (`F`) Runaway** | **`0/29 (0.0%)`** post-rescue `stow_f`. Reproduces from normal upright standing: `e0.pt` bolts forward at **`+2.453 m/s` (`+6.03 m`)** stuck at **`z = 0.187 m`** (+52 mm above tunnel ceiling clearance), vs `E0_v4_r2s` `z = 0.135 m, vx = +0.002 m/s`. Root cause: `export_mod4v4_r2s_orin.py` omitted `0.28 -> 0.135 m` crouch transitions. |
| **BUG-03** | **P0** | **Mid-360 LiDAR Ground Crushing During Active Rescue** | Hits floor in **57.0%** (`E0_v4_r2s`) / **68.0%** (`e0.pt`) of MC-200 falls even with `fallen_protect=ON`. Sustained **10 ms peak = `4,560.7 N` (465 kgf)**, **50 ms peak = `936.7 N` (95.5 kgf)**, max impulse `705.6 N·s`. Turning `fallen_protect=OFF` increases Mid-360 impulse **4.34×** (`8.73 -> 37.85 N·s`) and DM-J4310 Joule heat **+82%**. |
| **BUG-04** | **P0** | **Orin `e0.pt` Distillation Collapse (35° Wheelie Trap & Dynamic/Handoff Collapse)** | Open-loop fallen `MAE = 2.468`, `RMSE = 3.839` (`onnx` matches `e0.pt` to `3.8e-6`). Dynamic knock-over collapses **`93.3% -> 73.3%` (-20 pp)**; Side Grid **`80.0% -> 60.0%` (-20 pp)**; Real-Car `spin_x8` handoff **`2/14` (14.3%)**, `sprint_w18` **`4/14`**. Unique `e0.pt` failure: permanent 31°–39° full-throttle wheelie (`upright = 0.775–0.856`, `act_w = ±6.0`). |
| **BUG-05** | **P1** | **Tail-Stand Dead-Zone (`pitch -75°..-105°, roll ±30°`)** | **82.9% failure (`29/35`)** on `E0_v4_r2s`, **91.4% (`32/35`)** on `e0.pt`. Rigid attractor at `upright = -0.080` (`pitch = -94.6°, z = 0.299 m`), statically perched on `v4_guard_4` (`222.9 N`) + rear rollers, **both tires airborne by 40 mm (`z = 0.102 m`)**, outputting symmetric `act = [1.16, 1.95, 1.16, 1.95, -6, -6]`. Accounts for **33% of all `E0_v4_r2s` Suite A fails**, both ramp downhill tails, and wall tail. |
| **BUG-06** | **P1** | **Premature Upright-Only Handoff & Overhead-Leg `g_up=0` Trap** | `5/12 (41.7%)` of Real-Car `E0_v4_r2s` fails end upright (`0.87–0.91`) on 1 wheel + side roller with the opposite leg flipped overhead (`|dq_r| = 1.52–1.57 rad`, `g_up = 0.0`). `FALLEN_EXIT_UPRIGHT = 0.86` ignores `|dq_r|` & `|v_xy|`, causing **19/116** immediate secondary falls (`trig=1`), and still letting **3/14** Real-Car robots unlock gimbal at `trig=10` while one leg is overhead (`|dq_r| = 1.40–1.65 rad`), causing `10.0 m` runaway + `10,385` gimbal-leg hits! |
| **BUG-07** | **P1** | **Side-Pitch `+43°` Diagonal Wedge Dead-Zone & Sloped-Ramp Roll-Off** | Wedge at `roll = ±96°..±105°, pitch = +42°..+45°` (`upright = -0.08..-0.18, z = 0.265–0.275 m`, resting directly on Mid-360 tray `60.1 N`, `mid360_z = 38 mm`, both wheels airborne) drives **29% (`7/24`)** of Suite A `E0_v4_r2s` fails. On 10°/17° ramps (`15/20 = 75%`), 3/5 failures stand up (`1.000`) then roll off the ramp downhill due to missing slope-hold brake. |
| **BUG-08** | **P2** | **PI `SpotAnchor` Integrator Windup & ZOH Chatter Post-Rescue** | Real-Car post-rescue `hold_spotanchor` fails `7/14` (`trig1`) / `4/14` (`trig10`) on `E0_v4_r2s` (`10/14` fail on `e0.pt`, drift up to `12.23 m`) due to residual handoff momentum (`0.85–3.39 m/s`) winding up PI integrator. Under 400 Hz 100-Hz-ZOH sim, stiffer PI gains amplify baseline ZOH hip chatter (`1.97 -> 2.62 rad/s`). |

---

## 2. Task 1: 300-Fall Full-Mesh Monte Carlo & Real-Car `controller.py` Comparison

### 2.1 Overall & Telemetry Summary (`E0_v4_r2s.pt` vs Distilled Orin `e0.pt`)

| Metric | MC-200 `E0_v4_r2s.pt` | MC-200 `e0.pt` (Orin) | Real-Car 100 `E0_v4_r2s.pt` | Real-Car 100 `e0.pt` (Orin) |
| :--- | :---: | :---: | :---: | :---: |
| **Overall Pass Rate** | **176 / 200 (88.0%)** | **167 / 200 (83.5%)** | **88 / 100 (88.0%)** | **82 / 100 (82.0%)** |
| Nominal / SCUT DR Split | 93.1% (94/101) / 82.8% (82/99) | 85.1% (86/101) / 81.8% (81/99) | 88.0% (all Real-Car DR) | 82.0% (all Real-Car DR) |
| Time-to-Rescue `P50 / P90 / Max` | `1.77 / 3.06 / 5.84 s` | `2.02 / 4.47 / 6.92 s` | `1.88 / 3.62 / 6.24 s` | `2.35 / 4.82 / 6.76 s` |
| `max closure_mm` (`>12 mm` / `>18 mm`) | `2.10 mm` (`0 / 0`) | `2.13 mm` (`0 / 0`) | `0.66 mm` (`0 / 0`) | `0.54 mm` (`0 / 0`) |
| **Mid-360 Active Ground Hits (Cases)** | **114 / 200 (57.0%)** | **136 / 200 (68.0%)** | **51 / 100 (51.0%)** | **63 / 100 (63.0%)** |
| **Mid-360 Active Peak Force (`P90 / Max`)** | **`6,041 / 18,010 N`** | **`7,877 / 17,537 N`** | **`22,986 / 146,957 N`** | **`59,126 / 372,431 N`** |
| **Gimbal Active Ground Hits (`P90 / Max`)** | `123/200` (`6,956 / 18,644 N`) | `146/200` (`8,578 / 18,913 N`) | `54/100` (`25,979 / 146,957 N`) | `69/100` (`59,309 / 372,431 N`) |
| **Gimbal Self-Collision Hits (Cases / Max)** | **`121/200` (`527.6 kN`)** | **`144/200` (`663.2 kN`)** | **`58/100` (`9.43 MN` pinch)** | **`79/100` (`9.10 MN` pinch)** |
| **Peak Hip Torque / Sat % (`Mean / P90`)** | `43.16 Nm` / `18.3% / 34.9%` | `43.16 Nm` / `23.8% / 43.2%` | `32.00 Nm` (0.8×) / `26.9% / 49.1%` | `32.00 Nm` (0.8×) / `31.0% / 54.7%` |
| Wheel Sat % / Gimbal Sat % / RMS Torque | `56.3% / 23.3% / 2.04 Nm` | `57.1% / 27.0% / 2.20 Nm` | `56.4% / 23.3% / 2.07 Nm` | `61.3% / 23.9% / 2.02 Nm` |

*Paired McNemar breakdown*: MC-200 (`both_pass=153, both_fail=10, only_E0_v4_r2s=23, only_e0=14`, Δ = **-4.5 pp**); Real-Car 100 (`both_pass=74, both_fail=4, only_E0_v4_r2s=14, only_e0=8`, Δ = **-6.0 pp**).  
*ONNX Verification*: Open-loop `e0.pt` vs `e0_v4_r2s_symmetric.onnx` max error = **`3.8e-6`** (wrapped) and **`7.6e-6`** (multi-turn `±3π` hip angles). On 21 closed-loop spot-check falls (3/category), ONNX passed `18/21` vs `e0.pt` `17/21` (1 borderline chaotic divergence), confirming ONNX faithfully reproduces `e0.pt`'s broken distillation weights.

### 2.2 Per-Category Breakdown (Exact Same Seeds)

| Fall Category | MC-200 `E0_v4_r2s` | MC-200 `e0.pt` | Δ (MC) | Real-Car `E0_v4_r2s` | Real-Car `e0.pt` | Δ (Real-Car) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| `nose` (`+48°..+115°`) | 27/30 (90.0%) | 25/30 (83.3%) | -6.7 pp | 14/15 (93.3%) | 14/15 (93.3%) | 0.0 pp |
| `tail` (`-115°..-48°`) | 25/30 (83.3%) | 23/30 (76.7%) | -6.6 pp | 13/15 (86.7%) | 13/15 (86.7%) | 0.0 pp |
| `side_l` (`-118°..-65°`) | 26/30 (86.7%) | 27/30 (90.0%) | +3.3 pp | 14/15 (93.3%) | 13/15 (86.7%) | -6.6 pp |
| `side_r` (`+65°..+118°`) | 26/30 (86.7%) | 29/30 (96.7%) | +10.0 pp | 12/15 (80.0%) | 11/15 (73.3%) | -6.7 pp |
| `turtle` (`±120°..±178°`) | 24/30 (80.0%) | 23/30 (76.7%) | -3.3 pp | 15/15 (100.0%) | 13/15 (86.7%) | -13.3 pp |
| `diagonal` (`±40°..±85°` both) | **24/25 (96.0%)** | **20/25 (80.0%)** | **-16.0 pp** | 11/13 (84.6%) | 10/13 (76.9%) | -7.7 pp |
| `so3_uniform` (Haar SO(3)) | **24/25 (96.0%)** | **20/25 (80.0%)** | **-16.0 pp** | 9/12 (75.0%) | 8/12 (66.7%) | -8.3 pp |

---

## 3. Task 2: Non-Flat Terrain, Dynamic Knock-Over & Gimbal Protection (60 Cases × 2 Models)

| Stress Suite | Cases | `E0_v4_r2s.pt` | `e0.pt` (Orin) | Key Failure Modes |
| :--- | :---: | :---: | :---: | :--- |
| **2A. Sloped Ramp (10° & 17°)** | 20 | **15 / 20 (75.0%)** | **15 / 20 (75.0%)** | Both models lock in tail-stand dead-zone on `r10/r17_downhill_tail` (`v4_guard_4`); 3/5 other fails stand upright (`1.000`) then roll off the ramp downhill (no slope brake). |
| **2B. 200 mm Step & 1 m Wall** | 15 | **12 / 15 (80.0%)** | **12 / 15 (80.0%)** | Both fail `wall_tail_pinned` (`upright=-0.080`) & `step_turtle_straddle` (`e0.pt` stuck crouched on guide rollers at `z=0.135 m`); `E0_v4_r2s` wedges in `step_side_l_parallel` (`pitch=+42.3°`). |
| **2C. Dynamic Knock-Over** (8 cruise + 7 spin 8 rad/s) | 15 | **14 / 15 (93.3%)** | **11 / 15 (73.3%)** | **`e0.pt` collapses -20.0 pp**: gets trapped in permanent 31°–39° wheelie (`upright=0.775..0.856`) on 4 cases (`cruise20_headon_flip`, `cruise18_rear_ram`, `cruise20_rear_tail_ram`, `spin+8_side_slam_nom`) that `E0_v4_r2s` recovers cleanly to `1.000`! |

### 3.1 Task 2D: Gimbal Protection OFF vs ON (10 Paired Falls)

| Policy & Mode | Pass | Mid-360 Max (N) | Mid-360 Mean Impulse (N·s) | Gimbal Mean Impulse (N·s) | Gimbal Self-Hit Duration (ms) | DM-J4310 Sat % / RMS Torque |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| `E0_v4_r2s` **Prot OFF** | 10/10 | `8,155 N` | **`37.85 N·s`** | **`47.00 N·s`** | `173.2 ms` (6/10) | `17.0%` / **`2.94 Nm`** |
| `E0_v4_r2s` **Prot ON** | 10/10 | `5,828 N` (-29%) | **`8.73 N·s` (-77%)** | **`18.37 N·s` (-61%)** | `79.0 ms` (6/10) | `26.3%` / **`2.18 Nm`** (-26%) |
| `e0.pt` **Prot OFF** | 8/10 | `7,162 N` | **`95.08 N·s`** | **`194.87 N·s`** | `1,354.5 ms` (7/10) | `30.1%` / **`3.77 Nm`** |
| `e0.pt` **Prot ON** | 8/10 | `5,538 N` (-23%) | **`84.64 N·s`** | **`103.65 N·s` (-47%)** | `1,201.8 ms` (7/10) | `30.4%` / **`2.47 Nm`** (-34%) |

> **Verdict**: Real-car operation **WITHOUT** fallen gimbal protection multiplies Mid-360 floor impulse by **4.34×** and DM-J4310 thermal dissipation (∝ τ_rms²) by **+82% to +133%**. However, **even WITH protection ON**, Part 3C proves the right 5-bar linkage (`right_front3/front2/rear2_link`) still scissor-crushes `gimbal_uwb_tray_link` in 10/15 high-impact cases (and tightening `err_y` from `0.35` to `0.20 rad` only trims `base_link<->tray` from `5 -> 4` cases without fixing the leg-tray clash!).

---

## 4. Task 3: Failure Cluster Anatomy & Post-Rescue Transition Stability

### 4.1 Exact Tail Dead-Zone Map (`E0_v4_r2s.pt`: `46/75`, `e0.pt`: `41/75`)

```text
E0_v4_r2s.pt Tail Grid (OK=t_rescue_s, X=end_upright):
pitch\roll |  -30° |  -15° |    0° |  +15° |  +30°
-----------|-------|-------|-------|-------|------
   -50°    | OK 0.7 | OK 0.6 | OK 1.0 | OK 0.6 | OK 0.7
   -55°    | OK 0.6 | OK 0.6 | OK 0.6 | OK 0.6 | OK 0.6
   -60°    | OK 0.6 | OK 0.6 | OK 0.6 | OK 0.6 | OK 0.6
   -65°    | OK 0.6 | OK 0.6 | OK 0.6 | OK 0.6 | OK 0.6
   -70°    | OK 0.8 | OK 0.7 | OK 0.6 | OK 0.7 | OK 0.8
   -75°    | OK 2.3 | X-0.08 | X-0.08 | X-0.08 | OK 2.0
   -80°    | X-0.08 | X-0.08 | X-0.08 | X-0.08 | OK 2.4
   -85°    | X-0.08 | X-0.08 | X-0.08 | X-0.08 | X-0.08
   -90°    | X-0.08 | X-0.08 | X-0.08 | X-0.08 | X-0.08
   -95°    | OK 2.3 | OK 2.0 | X-0.08 | X-0.08 | OK 2.7
  -100°    | X-0.08 | X-0.08 | X-0.08 | X-0.08 | X-0.08
  -105°    | X-0.08 | OK 2.8 | X-0.08 | X-0.08 | X-0.08
  -110°    | OK 1.8 | OK 3.7 | OK 2.6 | OK 2.0 | OK 1.8
  -115°    | X-0.15 | OK 1.8 | OK 1.5 | OK 1.8 | OK 2.5
  -120°    | OK 1.8 | OK 1.8 | OK 1.7 | OK 1.7 | OK 1.8
```

- **Exact Dead-Zone Coordinates**: **`pitch ∈ [-75°, -105°]` × `roll ∈ [-30°, +30°]`** -> **`29/35 (82.9%)` fail on `E0_v4_r2s.pt`**, **`32/35 (91.4%)` fail on `e0.pt`**.
- **Exact Physical Trap**: Every failure settles to `roll = ±180°, pitch = -85.4°` (`upright = -0.080, z = 0.299 m`), resting on flat rear armor `v4_guard_4` (`222.9 N`) + rear guide rollers (`20.5 N`) with both tires **40 mm off the ground** (`tire_z = 0.102 m`), spinning both airborne wheels `-6.0` symmetrically forever.
- **Side Grid (`roll +70°..+110° × pitch -30°..+45°`)**: `E0_v4_r2s` `24/30 (80.0%)` vs `e0.pt` **`18/30 (60.0%)`** — failures concentrate at `pitch ∈ [+25°, +45°]` landing in the `+43°` diagonal wedge resting directly on the Mid-360 tray (`60.1 N`, `mid360_z = 38 mm`).

### 4.2 Post-Rescue Handoff Stress (30 Rescued Robots × 4 Commands = 116 Active Handoffs/Config)

| Model & Trigger | `hold_spotanchor` (Nom / RC) | `sprint_w18` (Nom / RC) | `spin_x8` (Nom / RC) | `stow_f` (Nom / RC) | Secondary Falls |
| :--- | :---: | :---: | :---: | :---: | :---: |
| `E0_v4_r2s` **Immediate (`trig=1`)** | 0/15* / 7/14 | 13/15 / 10/14 | 13/15 / 10/14 | 13/15 / 10/14 | **19 / 116** |
| `E0_v4_r2s` **Settled (`trig=10`)** | 0/15* / 10/14 | **15/15** / 11/14 | **15/15** / 11/14 | **15/15** / 11/14 | **3 / 116** |
| **`e0.pt` Immediate (`trig=1`)** | 0/15* / **4/14** | 10/15 / **4/14** | 12/15 / **2/14** | **0/15 / 0/14 (0.0%)** | **32 / 116** |

*\*Note on Nominal 400 Hz `hold_spotanchor`*: At `trig=10`, `E0_v4_r2s` had **0/15 secondary falls and 15/15 `drift < 0.17 m`**, failing only `qdl_std < 0.90` because 400 Hz 100-Hz-ZOH torque-hold has a baseline standing chatter of `1.97 rad/s` (vs `0.05 rad/s` on 2 kHz inner MIT PD), amplified to `2.62 rad/s` by `play_mod4v4_r2s_wasd.py`'s stiffer PI gains. On **Real-Car 2 kHz**, all `hold_spotanchor` failures (`7/14` trig1, `4/14` trig10 on `E0_v4_r2s`; `10/14` on `e0.pt`) are genuine secondary tip-overs, overhead-leg lockups, or `12.2 m` integrator/wheelie runaways!

---

## 5. Actionable Engineering Fixes Required Before Hardware Deployment

1. **Fix `e0.pt` / ONNX Distillation (P0 Blocker)**: Add `0.28 -> 0.135 m` crouch-transition & stationary `h=0.135` rollouts, 200+ DR fallen DAgger trajectories (including 30°–45° tilt recovery), and mandatory Gate 2 + Gate 3 + Gate 4 verification directly on `e0.pt`/ONNX before sign-off (or deploy `SymmetricE0V4R2S` directly to ONNX — it is tiny enough for <0.3 ms inference on Orin NX!).
2. **Eliminate Right-Leg ↔ Mid-360 Tray Scissor-Crush & Ground Crushing (P0 Hardware Killer)**:
   - Add a mechanical protective roll-cage / bumper arch above the Mid-360 AND penalize full-mesh `gimbal <-> leg` & `gimbal <-> ground` contact forces in Stage 1B RL/DAgger.
   - Change `fallen_protect` to immediately tuck fold/pitch inside a safe non-protruding pose when `upright < 0.72` (never command extended `f=0, p=0` while yaw is pinned!), tighten `STOW_YAW_HALF_WIN` to `0.20 rad`, and gate hip overhead whip angles so legs stay clear of the turret azimuth!
3. **Break the Tail-Stand (`-75°..-105°`) & Side-Pitch (`+43°`) Dead-Zones (P1)**: Add a small time/state-driven asymmetric kick or forward leg-kick recovery when `gx < -0.75, |gy| < 0.35, |qd_w| > 20` (detecting airborne wheels on `v4_guard_4`!) to tip off the rear guard onto the wheels or side.
4. **Harden Rescue-Exit & Handoff Gate (P1)**: Require **`upright > 0.90` AND `max(|dq_rear|) < 0.80 rad` AND `|v_xy| < 0.50 m/s` held for `≥ 15 ticks (0.30 s)`** before exiting `fallen_protect`, engaging `SpotAnchor`, or accepting `W/X/F` operator commands!
