# Red-Team Audit #3: Reward Hacking, Eval Gaming & Physical Exploits

- **Target Delivery**: `F:\RMPOLAR-RL\MOD4V4_FULLDR_RESCUE_20261212` (`MOD4v4_20261204_HW300N80`)
- **Audit Scope**: Deep static audit of training/DR/eval/export pipelines + 232-job 400 Hz Full-Mesh CPU forensic sweep + 2,048-env RTX 4090 `mujoco_warp` Full SCUT-DR tail-risk sweep (`lc01@10.24.0.72`).
- **Full Forensic JSON**: `F:\RMPOLAR-RL\MOD4V4_FULLDR_RESCUE_20261212\reports\redteam_03_reward_hack_physics.json`
- **Verdict**: **REJECT FOR REAL-HARDWARE DEPLOYMENT.** Multiple P0 reward hacks, eval blind spots, Mid-360 LiDAR/gimbal destruction modes, and severe collapse of the unaudited Orin NX production weight (`deliverable/e0.pt` / ONNX).

---

## 1. Headline Scorecard: Claimed vs. Strict Full-Mesh vs. 2,048-Env Full SCUT-DR

| Domain / Benchmark | Claimed (`README.md`) | Strict Full-Mesh CPU (`E0_v4_r2s` + Experts) | Full-Mesh CPU Orin Single-MLP (`deliverable/e0.pt`) | 2,048-Env GPU Full SCUT-DR |
| :--- | :---: | :---: | :---: | :--- |
| **Acceptance Nominal (38 cases)** | `32/38` (`stair 11/11`, `jump 7/10`) | **`26/38`** (`stair 9/11`, `jump 3/10`) | `11/17` (`ramp 0/1`, `tunnel 0/2` w/ **10,196 roof hits**) | — |
| **Acceptance DR Stress (38 cases)** | `30/38` (`stair 11/11`, `jump 4/10`) | **`26/38`** (`stair 8/11`, `jump 3/10`) | **`5/17` (29.4%)** (`flat 3/8`, `yaw 2/6`, `ramp 0/1`, `tunnel 0/2`) | — |
| **Gate 2 (16-case 2Real Standing)** | Cherry-picked 7 cases (incl. failing `#15`) | **`7/16` (43.8%)** (`tau_p2p=14.6 Nm` on `+45mm CoM`) | **`9/16` (56.2%)** (`tau_p2p=16.2 Nm` on `+45mm CoM`) | **Regime (a)**: `70.9%` drift `>0.25m` (`P99=1.98m` / `e0.pt P99=3.20m`, `Max=12.9m`) |
| **Dynamic Cruise/Spin + 3D Push** | — | — | `spintrans_6_fwd`: **160 Mid-360 self-hits** (`54.3°` yaw RMS) | **Regime (b)**: `E0_v4_r2s` `99.46%` (11 falls) vs **`e0.pt` `84.38%` (320 falls; spin `72.3%`)** |
| **Gate 3 Random 3D Fallen Rescue** | `44/50` (`88.0%`) sync | Sync: `25/30` -> **`10/30` (33.3%) strict**; Real stagger+LPF: `24/30` -> **`7/30` (23.3%) strict** | Sync: `23/30` -> **`5/30` (16.7%) strict** (`23/30` self-hits up to **412.2 kN**) | **Regime (b2)**: `E0_v4_r2s` **`76.61%`** (`tail 60.6%`), `65.9%` gim-gnd hit; **`e0.pt` `58.79%`** (`tail 47.7%`) |
| **Stairs (`E_stair_v4_r2s`)** | `11/11` (Nom & DR) | `9/11` Nom / `8/11` DR (**16.7 kN** guard riser ram + Mid-360 hits + 22/22 roller bash) | — | **Regime (c1)**: `90.62%` raw (`step250 73.3%`), **`44.09%` gimbal hit** -> **`52.98%` clean**; `32.7%` belly `>200 N` (`double350 91.2%`) |
| **Jumps (`E_jump_v4_r2s`)** | `7/10` Nom / `4/10` DR | **`3/10`** Nom / **`3/10`** DR (`bridge270` 2.6–3.6 kN bounce; `plat380 0/3`) | — | **Regime (c2)**: **`8.94%` overall (183/2048)**; `flat 31.2%`, `bridge 5.6–6.3%`, **`plat380 0.00%` (0/847!)** |

> *Strict Full-Mesh Pass Criteria*: Original pass AND `self_hits == 0` AND (stairs: `chassis_riser_force <= 200 N`) AND (jumps: `obs_contact_force <= 200 N` on bridge/flat, `air_pitch <= 25°`, standing `|drift_x| <= 0.50 m`) AND (falls: `gim_gnd_force <= 100 N`, `mid360_gnd_force <= 100 N`, `closure <= 12 mm`).

---

## 2. Ranked Bugs (P0 / P1 / P2)

### P0 — Critical Reward Hacks, Eval Gaming & Physical Destruction

#### **P0-1: `E_jump_v4_r2s` Collapses to 8.94% Full-DR / 0.0% `plat380` (0/847) — Masked by Eval Loophole Permitting 2.6–3.6 kN Bridge Bouncing & Mid-360 Self-Hits**
- **Code**: `eval_mod4v4_acceptance.py:744-749,215`; `mod4v4_jump_fulldr_warp_gpu.py:130-156,665-710`; `checkpoints/jump_v4_r2s_4090_v2/TRAIN_COMPLETE.json`.
- **Reward Hack & Eval Loophole**:
  1. `eval_jumps()` never enforces `self_hits == 0`, obstacle contact force, `air_pitch`, or standing `drift_x`; `face_force` is computed in `_step_physics()` (line 215) and thrown away.
  2. In GPU training, all leg capsules map to class `0` (ignored), total obstacle force `info[:, 9]` is unused in reward, and `face_hit` only checks `|normal[0]| > 0.35 & pos_z < wall_h - 0.004` — letting the policy clip/vault the top lip of `bridge270` penalty-free.
- **Forensic Evidence**:
  - **All 3 "passing" Nominal `bridge270` runs bounced off `obs0`**: `v1.8_d1.60` (`right_tire -> obs0` **2,566.8 N**, `left_tire -> obs0` **2,322.0 N**), `v1.9_d1.0` (`right_tire` **3,584.4 N**, `left_tire` **3,127.9 N**, `v4_right_rear_roller` **2,380.0 N** + **7 Mid-360 self-hits** [14 in `FINAL_ACCEPTANCE_NOMINAL.json`] @ **1,402.2 N**), `v2.2_d1.35` (`v4_right_rear_roller` **3,447.0 N**, `left_tire` **2,953.1 N**).
  - **`flat_stand_h28_keep` (`passed: true`)**: pitched **28.0°** airborne (Nom) and drifted **-1.29 m backward** (DR Stress).
  - **`plat380` (0/3 Nom, 0/3 DR)**: `v4_frame_hull_43/19` & `motor_bay` smash obstacle at **5,344–8,812 N**; `plat380_v2.1_d1.40_h36` smashes **Mid-360 `gimbal_uwb_tray_link_03 -> obs0` @ 1,273.8 N**.
  - **2,048-Env GPU Full-DR**: `8.94%` success (`183/2048`; `1,035` tilt falls, `19` low-z crashes, `811` missed height/landing; `67.38%` `obs_face_hit`, `28.08%` `gimbal_hit`). `plat380` (`wh>=368mm`) = **0.00% (0/847)** (`TRAIN_COMPLETE.json` confirms `plat380_succ = 9/13,465 = 0.067%`, overall `10.8%`).

#### **P0-2: Unaudited Orin NX Deliverable (`deliverable/e0.pt` & ONNX) Catastrophically Collapses Across DR, Tunnel, Ramp, Spin & Rescue**
- **Code**: `export_mod4v4_r2s_orin.py:40-185`; `mod4v4_r2s_models.py:119-157`; `deliverable/ORIN_EXPORT_VERIFY.json`; `README.md:89-93,112-115`.
- **Root Cause**: `export_mod4v4_r2s_orin.py` distills dual-branch `SymmetricE0V4R2S` (removing `upright_gate`) into single-MLP `DistilledSingleMLPE0V4` using **ONLY Nominal-CAD rollouts** (0 DR, no ramp, no spin-translate, no tunnel-approach) and ONLY checks Gate 1 + calibration.
- **Forensic Evidence**:
  - **Nominal (11/17)**: `ramp_17deg` FAILS (`endX=3.07 m`); `tunnel` **0/2** — `approach` jams at `x=1.30 m` with **10,196 roof hits** crushing `gimbal_uwb_tray_link_02` (**13,432.3 N**), `v4_guard_2` (**3,992.7 N**), `gimbal_yaw_link_04` (**3,874.1 N**), `gimbal_uwb_tray_link_00` (**3,419.4 N**) + 9 self-hits; `stow_crawl` hits `gimbal_pitch_link_04` (**605.1 N**).
  - **DR Stress (5/17 = 29.4%)**: `cruise_1.8` crawls at `0.349 m/s` (`vxMAE=1.451`); `spin_6_yawlock` drops to `wz=1.51` and runs **6.87 m away**; `spintrans_6_fwd` suffers **160 Mid-360 self-hits @ 1,698.0 N** & `54.27°` yaw RMS; `ramp 0/1`; `tunnel 0/2` (2,144 roof hits @ **7,670.7 N**).
  - **2,048-Env GPU Full-DR**: Standing `P99 drift = 3.203 m` (**Max = 12.901 m**, `steady |vx| max = 3.10 m/s`); Dynamic+Push **`84.38%`** (320 tilt falls; `spin_4to10_push = 72.27%`); Fallen Rescue **`58.79%`** (`tail = 47.67%`, `turtle = 55.39%`, `70.02%` gimbal self-hit, `69.82%` gimbal ground hit).

#### **P0-3: Fallen Self-Rescue + `-170°` Gimbal Stow Destroys the Livox Mid-360 LiDAR (14–19/30 Concrete Slams up to 14 kN; 17–23/30 Right-Leg Crushes up to 135–412 kN)**
- **Code**: `mod4v4_e0_fulldr_rescue_warp_gpu.py:1100,1220-1255`; `audit_mod4v4_r2s.py:390-495`; `mod4v4_plant.py:341-387`; `mod4v4_r2s_plant.py:424-465`.
- **Root Causes**:
  1. Training Cohort 4 disables `gim_hit` termination (`& ~is_c4`), places **ZERO penalty on `f_gim_gnd`**, and rewards angular whip `0.55*(|wx|+|wy|)` while inverted.
  2. `prepare_mod4v4_gpu_xml` strips all convex leg hulls (`rear1`, `front1`, `spring1`, `spring2` have 0 geoms) AND adds `<exclude body1="base_link" body2="gimbal_uwb_tray_link"/>`, blinding GPU training to Mid-360 crushes.
  3. **`STOW_YAW_RAD = -170°` structural bug**: parking the asymmetric Mid-360 tray at `-170°` places it directly in the **RIGHT leg's 360° whip sweep** (`E0_v4_r2s` sync: `left_leg = 21` vs **`right_leg = 5,423`** self-hit substeps; stagger: `left = 23` vs **`right = 9,101`** + **`base_link = 938`**; `e0.pt`: `left = 185` vs **`right = 15,373`**).
  4. Gate 3 eval never checks `self_hits`, `gim_gnd_hits`, or torque/stop abuse, relaxes closure to `18 mm`, and omits real-car stagger/LPF/delay.
- **Forensic Evidence**:
  - **`E0_v4_r2s` Sync (30 falls)**: `25/30 (83.3%)` orig -> **`10/30 (33.3%)` strict** (`13/25` passing trials have self-hits, `12/25` smash Mid-360 `>100 N` on ground). Overall: `17/30` self-hits (max **134,673.5 N** `tray_03 <-> right_front3_link_01`), `14/30` Mid-360 ground hits (max **14,062.3 N**).
  - **`E0_v4_r2s` Real Stagger+LPF 0.30 (30 falls)**: `24/30 (80.0%)` orig (`turtle 4/6`) -> **`7/30 (23.3%)` strict**; `21/30` self-hits (`base_link:v4_frame_hull_45 <-> tray_03` **127,605.7 N**); `17/30` Mid-360 ground hits (med **2,125.4 N**, max **13,967.0 N**); closure **3.85 mm**; stop impact vel **47.9 rad/s**.
  - **2,048-Env GPU Full-DR (`E0_v4_r2s`)**: `76.61%` rescue (`tail 60.59%`, `turtle 76.75%`), **`65.92%` gimbal ground hit** (med **3,130 N**, P99 **23,834 N**, max **58,171 N**), **`60.16%` gimbal self-hit**.

#### **P0-4: `E_stair_v4_r2s` Exploits 16.7 kN Guard Riser-Ramming, 2.0–6.3 kN Roller Bashing & Mid-360 Leg Impacts (44.09% Gimbal Hits Across 2,048 DR Worlds)**
- **Code**: `eval_mod4v4_acceptance.py:595-605`; `mod4v4_stair_fulldr_warp_gpu.py:130-195,665-720`; `checkpoints/stair_v4_r2s_4090/TRAIN_COMPLETE.json`.
- **Reward Hack & Eval Loophole**:
  1. `eval_stairs()` checks ONLY `(not fell) and (deck_ok_ticks >= 20)` — ignoring logged `self_hits` (`FINAL_ACCEPTANCE_NOMINAL.json` has `double400: self_hits=3, passed=true`; `DR_STRESS` has `double400: self_hits=11`, `highspeed200: self_hits=2`, both `passed=true`) and ignoring chassis/roller riser impact forces.
  2. In `mod4v4_stair_fulldr_warp_gpu.py`, `stair_r2s_contacts` writes guide-roller force (class 3) to `out[w, 5]`, which **`stair_r2s_frame` never reads** -> zero penalty for roller ramming; `f_belly` penalty is capped at `<= 0.0096/tick` vs `+42.0` finish bonus (4,375x ratio); non-gimbal self-collisions are dropped; training `hold_len` is `18/22` ticks vs eval `32/38` ticks.
- **Forensic Evidence**:
  - `double350_rmuc_h28` (`passed: true`): rams `base_link:v4_guard_3 -> stair1` at **16,662.8 N** (28 substeps, 4.63 mm pen, Nom) and **15,602.1 N** (DR) + smashes `gimbal_uwb_tray_link_00` (**485 / 609 N**) and `gimbal_pitch_link_00` (**691.1 N**).
  - `double400_rmul_h28` (`passed: true`): **5 Mid-360 self-hits** Nom (up to **980.0 N**) and **20 self-hits** DR (**1,772.9 N**); `highspeed200` DR: **2 self-hits** (**2,249.5 N**).
  - **22/22 stair runs** smash the 7-gram `v4_*_roller` links into risers at **2,016.9–6,264.1 N** (`curb110` DR: **6,264.1 N**).
  - **2,048-Env GPU Full-DR**: `90.62%` raw success (`step250 73.28%`, `double400 86.90%`), **`44.09%` gimbal hit** (`double350 72.88%`, `double400 52.40%` — confirmed by `TRAIN_COMPLETE.json` `40.3%`) -> **`52.98%` clean success**; `32.67%` belly `>200 N` (**`91.19%` on `double350`**, P90 **14,507 N**, max **33,426 N**).

#### **P0-5: Zero-Drift & Anti-Oscillation Claim Refuted by Gate 2 (`7/16` FAIL) and 2,048-Env Standing (`70.9% > 0.25 m`, `P99 = 1.98 m`)**
- **Code**: `README.md:9-13,45-52`; `FINAL_AUDIT_G123_E0.json:41-237`; `play_mod4v4_r2s_wasd.py:225-235`.
- **Evidence**:
  - Gate 2 fails **9/16** cases for `E0_v4_r2s` (`7/16` = 43.8%) and **7/16** for `e0.pt` (`9/16`). `README.md` omits the 9 failures and showcases `15_gimbal_sweep_com-45` despite `"passed": false` (`end_x = -0.245 m`, SpotAnchor saturated at `+0.120`).
  - **13.8 Hz oscillation persists** on `+45 mm CoM` and `-3° IMU`: `09_com+45_SpotAnc` (`qdl_std = 1.719`, `tau_p2p = 14.59 Nm` for `E0_v4_r2s`; **`16.17 Nm`** for `e0.pt`), `08_com+45_noAnc` (`9.89 / 13.39 Nm`), `12_imu-3deg_SpotAnc` (`qdl_std = 1.416`, `tau_p2p = 8.63 Nm`, `end_x = +0.370 m`). `13_hip_bias+003_SpotAnc` drifts `+0.505 m` (`+0.513 m` `e0.pt`).
  - `play_mod4v4_r2s_wasd.py` secretly uses a **3x stronger PI SpotAnchor (`±0.35 m/s` vs `±0.12 m/s`)** to mask drift in the demo.
  - **2,048-Env GPU Standing (5.0 s, no SpotAnchor)**: `E0_v4_r2s` `|drift_x|` `P50 = 0.442 m`, `P90 = 1.064 m`, `P99 = 1.976 m`, `Max = 4.479 m` (`70.9% > 0.25 m`, `44.68% > 0.50 m`); `e0.pt` `P99 = 3.203 m`, `Max = 12.901 m`.

---

### P1 — High-Severity Sim2Sim Discrepancies & Mechanical Abuse

- **P1-1 (Warp-vs-FullMesh & Train-vs-Real Physics Gaps)**:
  1. **Stripped meshes & excluded contact** (`mod4v4_plant.py:341-387`): GPU XML deletes 113 convex collision meshes (`rear1/front1/spring1/spring2` have 0 geoms) and adds `<exclude body1="base_link" body2="gimbal_uwb_tray_link"/>`.
  2. **11.25x Guide-Roller Friction Mismatch**: GPU XML forces `friction="0.08 0.002 0.0001" priority="1"` on all 8 rollers vs full-mesh `friction="0.9 0.005 0.0001"` (no priority); `scut_dr_helper.py:68` stores `guide_gids` but never randomizes it.
  3. **Warp GPU Data Race & `mod 9` Stagger Corruption** (`mod4v4_r2s_plant.py:353-414`): parallel threads `(w, i)` write `exec_act[w, i]` (line 362) and concurrently read `exec_act[w, ahead/rear]` (lines 396–397) with no barrier; `slot = (slot + 8) % 9` conflicts with `(slot + offset) % 4 == i`, corrupting 4-phase CAN stagger on every wrap.
  4. **Missing Loop Dynamics & Dead DR**: `eval --dr-stress` omits stagger, LPF `α=0.30`, delay, noise, and joint damping/frictionloss; Gate 2 adds 4 LPFs never present in training and omits back-EMF; Stair/Jump DR omits `obs_delay` and `ext_wrench`; `wheel_stall` `[18.5, 28.2]` is inactive below `2.38 m/s` (5.776 Nm plateau dominates); MJCF `forcerange` silently clips `effort_scale > 1.0`.
- **P1-2 (Mechanical Hard-Stop Slamming & Zero Torque/Power Regularization)**:
  - Tunnel crawl braces on `限位块_MOD2` upper stop (`2.339 rad`) + all 4 passive leg limits for **62.5%–87.9%** of substeps (`cmdClp 61.2–86.2%`; `e0.pt` up to **97.99%** / `97.0%`).
  - `bridge270` slams lower stop (`0.553 rad`) **7.9%–14.6%** of substeps at **18.0–19.9 rad/s**; falls slam at **21.6–47.9 rad/s** with `hip_sat` up to **33.8–44.8%**, `gimbal_sat` **41.7–60.6%**, and mean `Στ²` up to **2,690–3,376 Nm²** (vs `14–79 Nm²` cruise; `622–651 Nm²` double350 stair). Zero hard-stop/power regularization exists in training (`applied[:4]^2` weight in E0 is `4e-5`).
- **P1-3 (High-Speed Undershoot, Nominal Tunnel Roof Slam & DR Spin Asymmetry)**:
  - `cruise_2.6_h32` reaches only `2.056 m/s` Nom (`1.882 m/s` DR); `E0_CALIBRATION.json` shows `cmd=2.5 -> 1.715 m/s` (**-31.4%**).
  - Nominal `tunnel:approach` slams `base_link:v4_guard_3 -> tunnel_roof` at **16,176.5 N** (5 hits).
  - DR spin doubles L/R hip torque asymmetry (`4.29–6.53 Nm` Nom -> `8.00–8.96 Nm` DR) and `Στ²` (`61–97` -> `125–164 Nm²`).

### P2 — Tail Risks & Closed-Loop Margin
- **P2-1 (Dynamic+Push Tail Risk)**: `E0_v4_r2s` has `99.46%` survival (11/2048 tilt falls, all in `spin_4to10_push` `98.44%` and `heavy_3d_push` `99.41%`); top killers: high `cmd_abs_wz` (`r=+0.107`), low `solref_dr` (`r=-0.063`), rearward `com_dx_mm` (`r=-0.061`, fail mean `-26.2 mm`), `obs_delay=1` (`r=+0.060`), tall stance (`r=+0.059`).
- **P2-2 (4-Bar Closure Integrity)**: Tight in acceptance (`0.09–1.69 mm`), gas spring slide hits `0.0%` across all 232 CPU runs, and `0` post-rescue 2.0 s relapses — but closure degrades **2.15x** under staggered falls (`3.85 mm` CPU, `9.34 mm` GPU 2,048-env) where Gate 3 silently relaxes the limit to `18 mm` (training `25 mm`).

---

## 3. Exact Colliding Geom Pairs (Full-Mesh 400 Hz Forensics)

| Suite / Case | Orig Pass | Exact Colliding Geom Pair | Hits (substeps / eps) | Peak Force (N) | Max Pen (mm) |
| :--- | :---: | :--- | :---: | ---: | ---: |
| `stair:double350_rmuc_h28` (Nom / DR) | `True` | `base_link:v4_guard_3 -> stair1:stair1_geom` | `28 / 3` | **16,662.8 / 15,602.1** | `4.63 / 4.23` |
| `stair:double350_rmuc_h28` (Nom / DR) | `True` | `gimbal_uwb_tray_link_00 <-> left_front4_link:left_distal_collision` | `1 / 1` | **485.0 / 609.0** | `0.94 / 2.34` |
| `stair:double350_rmuc_h28` (DR) | `True` | `gimbal_pitch_link_00 <-> right_front3_link_01` | `2` | **691.1** | `1.40` |
| `stair:double400_rmul_h28` (Nom) | `True` | `gimbal_uwb_tray_link_03 <-> left_rear2_link:{shin_tip,00,03}` | `5` | **980.0 / 952.6** | `2.38` |
| `stair:double400_rmul_h28` (DR) | `True` | `gimbal_uwb_tray_link_03 <-> left_front4_link:left_distal_collision` | `5` | **1,772.9** | `2.31` |
| `stair:double400_rmul_h28` (DR) | `True` | `gimbal_uwb_tray_link_03 <-> left_rear2_link_03` | `15` | **1,019.4** | `2.88` |
| `stair:highspeed200_h28_v2.6` (DR) | `True` | `gimbal_uwb_tray_link_03 <-> left_rear1_link_02` | `2` | **2,249.5** | `2.40` |
| `stair:ALL 22/22` (worst: `curb110` DR) | `True` | `*_guide_link:v4_*_roller -> stair{0,1}_geom` | `22/22 runs` | **2,016.9–6,264.1** | `5.05` |
| `jump:bridge270_v1.9_d1.0_h28` (Nom) | `True` | `gimbal_uwb_tray_link_03 <-> left_front4_link:left_distal_collision` | `7` (`14` in JSON) | **1,402.2** | `0.59` |
| `jump:bridge270` (All 3 Nom) | `True` | `{left,right}_tire & v4_*_rear_roller -> obs0:obs0_geom` | `42–64 / 5–22` | **2,566.8–3,584.4** | `6.03` |
| `jump:plat380_v2.1_d1.40_h36` (Nom) | `False` | `gimbal_uwb_tray_link_{03,02} -> obs0:obs0_geom` | `4 / 19` | **1,273.8 / 679.5** | `2.08` |
| `tunnel:approach` (`E0_v4_r2s` Nom) | `False` | `base_link:v4_guard_3 -> tunnel_roof:tunnel_roof_geom` | `5` | **16,176.5** | `1.89` |
| `tunnel:approach` (`e0.pt` Nom) | `False` | `gimbal_uwb_tray_link_{02,00} & yaw_04 & guard_2 -> tunnel_roof` | **10,196** | **13,432.3** | `2.62` |
| `yaw:spintrans_6_fwd` (`e0.pt` DR) | `False` | `gimbal_uwb_tray_link_03 <-> left_front4_link:left_distal_collision` | **160** | **1,698.0** | `2.05` |
| `falls_E0_v4_r2s_sync` (30 falls) | `25/30` | `gimbal_uwb_tray_link_03 <-> right_front3_link_01` | `422 (5/30 eps)` | **134,673.5** | — |
| `falls_E0_v4_r2s_sync` (30 falls) | `25/30` | `gimbal_uwb_tray_link_03 <-> right_front2_link:right_coupler` | `151 (6/30 eps)` | **32,044.3** | — |
| `falls_E0_v4_r2s_stagger` (30 falls) | `24/30` | `base_link:v4_frame_hull_45 <-> gimbal_uwb_tray_link_03` | `893 (5/30 eps)` | **127,605.7** | — |
| `falls_E0_v4_r2s_stagger` (30 falls) | `24/30` | `gimbal_uwb_tray_link_03 <-> right_front3_link_01` | `217 (9/30 eps)` | **53,744.6** | — |
| `falls_e0_distilled_sync` (30 falls) | `23/30` | `gimbal_uwb_tray_link_03 <-> right_front3_link_{01,rocker}` | `340 / 116` | **412,182.6 / 341,765.7** | — |
| `falls` (all 3 sets) | `72/90` | `gimbal_uwb_tray_link_* -> floor` (Mid-360 concrete slam) | `14 / 17 / 19 of 30` | **13,967–14,062.3** | — |

---

## 4. Hardware Abuse & Mechanical Limit Telemetry (Full-Mesh 400 Hz Worst-Case Summary)

| Suite | Max Closure / P99 (mm) | Stop Lo / Hi (%) | Cmd Clipped (%) | Max Stop Impact (rad/s) | Max Hip / Wh / Gim Sat (%) | Max Torque Jerk H/W | Max Mean `Στ²` (Nm²) | Max Chatter Leg/Wh |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | ---: | :---: |
| `Accept E0_v4_r2s Nom` (38) | `1.69 / 0.81` | `13.97 / 87.86` | `86.2` | `19.0` | `1.9 / 10.2 / 1.8` | `3.50 / 1.51` | `650.5` | `0.589 / 0.601` |
| `Accept E0_v4_r2s DR` (38) | `1.56 / 0.75` | `14.60 / 87.74` | `86.2` | `19.9` | `1.9 / 6.5 / 1.2` | `3.69 / 1.38` | `622.3` | `0.459 / 0.767` |
| `Accept e0.pt Nom` (17) | `0.27 / 0.12` | `81.01 / 97.49` | `95.8` | `4.4` | `0.0 / 34.9 / 50.3` | `1.34 / 1.31` | `518.1` | `0.112 / 0.762` |
| `Accept e0.pt DR` (17) | `0.67 / 0.31` | `60.61 / 97.99` | `97.0` | `5.1` | `0.1 / 9.7 / 13.8` | `1.55 / 1.78` | `494.3` | `0.150 / 0.785` |
| `Falls E0_v4_r2s Sync` (30) | `1.79 / 0.65` | `0.91 / 39.58` | `7.0` | `21.6` | `33.8 / 15.2 / 41.7` | `5.19 / 1.31` | `2,690.3` | `1.529 / 1.419` |
| `Falls E0_v4_r2s Stagger` (30) | **`3.85 / 1.40`** | `2.03 / 46.96` | `16.9` | **`47.9`** | `36.3 / 15.7 / 41.3` | `5.25 / 1.42` | `2,942.2` | `1.129 / 1.691` |
| `Falls e0.pt Sync` (30) | `2.69 / 0.97` | `5.90 / 62.20` | `48.7` | `34.2` | **`44.8 / 25.0 / 60.6`** | **`6.14 / 1.41`** | **`3,375.6`** | `1.118 / 1.499` |

---

## 5. 2,048-Env RTX 4090 `mujoco_warp` Full SCUT-DR Tail-Risk Audit

| Regime (2,048 Envs Each) | Policy | Survival / Raw Success | Clean / Tail Risk Metrics | Top DR Failure / Drift Correlates (Pearson `r`) |
| :--- | :--- | :---: | :--- | :--- |
| **(a) Standing (`cmd=0`, 5.0 s)** | `E0_v4_r2s` | `100.0%` | `\|drift_x\|` P50 `0.442m` / P90 `1.064m` / **P99 `1.976m`** / Max `4.479m` (`70.9% >0.25m`); `max_pitch` P99 `28.4°`; `wh_sat` P99 `8.91%` | `com_dx_mm` (`-0.120`), `solref_dr` (`-0.108`), `hip_q_bias` (`+0.081`), `imu_pitch` (`+0.075`) |
| **(a) Standing (`cmd=0`, 5.0 s)** | `e0.pt` | `99.95%` | `\|drift_x\|` P50 `0.433m` / P90 `1.088m` / **P99 `3.203m`** / **Max `12.901m`**; `steady \|vx\|` P99 `0.946` (max `3.10 m/s`); `max_pitch` P99 `34.9°` | `solref_dr` (`-0.163`), `com_dx_mm` (`-0.145`), `solref_tc` (`-0.112`), `imu_pitch` (`+0.078`) |
| **(b) Dynamic + 3D Push (5.0 s)** | `E0_v4_r2s` | `99.46%` (11 tilt falls) | `spin 98.44%`, `heavy_push 99.41%`; `vx_err` P50 `0.263` / P99 `1.108 m/s`; `max_pitch` P99 `34.5°` | `cmd_abs_wz` (`+0.107`), `solref_dr` (`-0.063`), `com_dx_mm` (`-0.061`), `obs_delay` (`+0.060`), `init_h` (`+0.059`) |
| **(b) Dynamic + 3D Push (5.0 s)** | `e0.pt` | **`84.38%`** (320 tilt falls) | **`spin 72.27%`**, `cruise 86.72%`, `heavy_push 87.89%`, `height 90.62%`; `vx_err` P99 `2.199 m/s`; `max_pitch` P90 `30.0°` | `cmd_abs_wz` (`+0.271`), `init_h` (`+0.265`), `obs_delay` (`+0.082`), `solref_tc` (`-0.071`) |
| **(b2) Fallen Rescue (5.2 s)** | `E0_v4_r2s` | **`76.61%`** | `nose 87.5%`, `side 80.7%`, `turtle 76.8%`, **`tail 60.6%`**; `gim_gnd_hit 65.92%` (med `3.13 kN`, max `58.2 kN`); `gim_self_hit 60.16%`; `closure` max `9.34 mm` | `hip_fricloss` (`-0.063`), `com_dz_mm` (`+0.061`), `kp_wh` (`-0.048`) |
| **(b2) Fallen Rescue (5.2 s)** | `e0.pt` | **`58.79%`** | `nose 71.4%`, `side 60.7%`, **`turtle 55.4%`**, **`tail 47.7%`**; `gim_gnd_hit 69.82%` (med `4.08 kN`); `gim_self_hit 70.02%`; `hip_sat` P99 `40.12%` | `com_dx_mm` (`-0.041`), `gim_kp` (`+0.039`), `kd_leg` (`+0.034`) |
| **(c1) Stairs Full-DR (480 st)** | `E_stair_v4_r2s` | `90.62%` raw | **`52.98%` clean** (`44.09%` gimbal hit: `double350 72.9%`, `double400 52.4%`); `32.67%` belly `>200 N` (`double350 91.2%`, P90 `14.5 kN`, max `33.4 kN`); `step250 73.3%` | `com_dx_mm` (`-0.129`, bottom 25% fail `16.4%`), `base_mass` (`+0.063`), `solref_dr` (`-0.046`) |
| **(c2) Jumps Full-DR (380 st)** | `E_jump_v4_r2s` | **`8.94%`** (`183/2048`) | `flat 31.2%`, `flat_tall 12.1%`, `bridge352 5.6%`, `bridge480 6.3%`, `plat_all 0.09%`, **`plat380 0.00%` (0/847!)**; `obs_face_hit 67.4%`, `gim_hit 28.1%` | `wall_height_m` (`+0.448`, top 25% fail `100%`), `runup_speed` (`+0.318`), `init_h` (`+0.207`), `kd_leg` (`+0.087`) |

---

## 6. Mandatory Remediation Checklist Before Any Hardware Trial

1. **Block `deliverable/e0.pt` / ONNX deployment immediately**: Export `SymmetricE0V4R2S` directly (or distill across Full SCUT-DR + ramp + tunnel + spin-translate + falls) and gate export on **all 4 Gates** (Gate 1/2/3/4 Nom + DR Stress).
2. **Fix Mid-360 survival in rescue**: Remove `<exclude body1="base_link" body2="gimbal_uwb_tray_link"/>` from GPU XML, add leg collision capsules for `rear1/front1/spring1/spring2`, re-enable `f_gim_gnd` penalty & termination in Cohort 4, and change `STOW_YAW_RAD` away from `-170°` (to the symmetric centerline `0°` or protected pocket outside both leg sweep envelopes).
3. **Close Stair & Jump reward/eval loopholes**: Enforce `self_hits == 0`, `chassis_riser_force <= 200 N`, `obs_force <= 200 N` (bridge/flat), `air_pitch <= 25°`, and `|drift_x| <= 0.50 m` in `eval_mod4v4_acceptance.py`; wire `out[w, 5]` (guide roller force) and `info[:, 9]` (jump obstacle force) into training rewards; fix guide-roller friction mismatch (`0.08` vs `0.90`); retrain `E_jump_v4_r2s` until Full-DR `plat380 > 70%` and `bridge > 85%`.
4. **Fix Warp physics & real-car stability**: Fix the `exec_act` GPU thread race and `mod 9` vs `mod 4` stagger corruption in `mod4v4_r2s_plant.py`; add hard-stop velocity and `Στ²` regularization; train Gate-2 standing across full `[+45, -50] mm` CoM & `±3°` IMU with real-car stagger + LPF `α=0.30` so Gate 2 passes `16/16` without demo-only `±0.35 m/s` SpotAnchor cheats.
