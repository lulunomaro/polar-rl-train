# Red-Team Re-Audit #3 (Post Wave A–D): Reward Hacking, Physics Exploits & 2,048-Env GPU SCUT-DR Tail Audit

- **Target Delivery**: `F:\RMPOLAR-RL\MOD4V4_FULLDR_RESCUE_20261212` (`MOD4v4_20261204_HW300N80`) on `lc01@10.24.0.72`
- **Baseline Compared Against**: [redteam_03_reward_hack_physics.md](file:///F:/RMPOLAR-RL/MOD4V4_FULLDR_RESCUE_20261212/reports/redteam_03_reward_hack_physics.md)
- **Full Forensic JSON**: [reaudit_03_reward_hack_physics.json](file:///F:/RMPOLAR-RL/MOD4V4_FULLDR_RESCUE_20261212/reports/reaudit_03_reward_hack_physics.json)
- **Audit Scope**: Static code/XML/weight provenance audit (strictly read-only on `code/` and `deliverable/`) + 302-job 400 Hz Full-Mesh CPU forensic sweep (7 workers, `OMP_NUM_THREADS=1`) + 2,048-env RTX 4090 GPU 1 (`CUDA_VISIBLE_DEVICES=1`) `mujoco_warp` Full SCUT-DR sweep across `E0_v4_r2s.pt`, `e0.pt`, `GatedOrinE0V4` (`e0_v4_r2s_symmetric.onnx`, verified `max_diff = 5.96e-6` vs PyTorch), `E_stair_v4_r2s.pt`, and `E_jump_v4_r2s.pt`.
- **Verdict**: **STILL REJECT FOR REAL-HARDWARE DEPLOYMENT.** Wave A–D fixed several real infrastructure bugs (`exec_act` Warp race, `.remainder_(36)` CAN stagger wrap, `0.90` roller friction in GPU XML, partial leg collision proxies, `e0.pt` upright DAgger, 13.8 Hz bounce damping). **However, ALL FIVE P0 blockers remain unresolved or regressed**, and Wave B2/D introduced two severe new regressions: (1) `deliverable/E0_v4_r2s.pt` silently splices near-identical **old 12/12 rescue weights** (`max diff = 0.00193`) instead of Wave B2 rescue, leaving Mid-360 concrete slams (`15–19/30` up to **22.5 kN**) & self-crushes (`21/30` up to **223.4 kN**) completely unfixed; and (2) `deliverable/e0.pt` (upright-only DAgger) **amputated fallen self-rescue (`58.79% -> 15.23%` GPU, `23/30 -> 7/30` CPU)** while BOTH `e0.pt` and `e0_v4_r2s_symmetric.onnx` **fail their own `ORIN_EXPORT_VERIFY.json` (`passed: false`)** on Gate 1 (`frob_prev = 0.377 > 0.36`).

---

## 1. Deliverable Provenance Verification (`sha256` & Weight Diff)

| Deliverable File | Exact Checkpoint Provenance (`sha256`) | Key Forensic Finding |
| :--- | :--- | :--- |
| `deliverable/E0_v4_r2s.pt` | `checkpoints/e0_waveb2_hybrid/b1v6_plus_1212res.pt` (`828e9170…`) | Upright `res_*` is bit-identical (`0.00e+00`) to `e0_waveb1_v6/b1v6_dc18.pt`; **rescue `rescue_*` has `max diff = 0.00193` vs old 12/12 `e0_stage1b_4090/model_final.pt`** (Wave B2 retrained rescue was NOT shipped!). |
| `deliverable/E_stair_v4_r2s.pt` | `checkpoints/stair_wavec1_4090/model_final.pt` (`ce1122b5…`) | `TRAIN_COMPLETE.json` already showed `43,005 / 110,778 = 38.8%` gimbal hit episodes during training. |
| `deliverable/E_jump_v4_r2s.pt` | `checkpoints/jump_wavec2_v2_4090/model_006m.pt` (`5ed150e9…`) | `model_006m.pt.json` recorded **`plat380_succ = 3 / 2,355 (0.13%)`** and **`bridge_hurdle_succ = 0`**. (Even `v3` finished at `1 / 15,573 = 0.0064%` and `0` bridges!) |
| `deliverable/e0.pt` & `e0_base.pt` | Wave D 3-round upright-only DAgger (`15726dfc…`) | `ORIN_EXPORT_VERIFY.json` = **`"passed": false`** (`gate1_student.passed=false`, `gate2=6/16`, `gate2b=13/27`, `gate2c=5/8`); trained strictly on `obs[:, 9] <= -0.72` (**0% fallen states**). |
| `deliverable/e0_v4_r2s_symmetric.onnx` | `GatedOrinE0V4` (`606f4105…`) | Verified `max_diff = 5.96e-6` vs PyTorch; pairs `e0.pt`'s Gate-1-failing upright MLP with `E0_v4_r2s.pt`'s old 12/12 rescue MLP. |

---

## 2. Headline Before-vs-After Scorecard (`Audit #3` -> `Re-Audit #3`)

| Domain / Benchmark | Before (`redteam_03`) | After (`reaudit_03`) | Delta / Status |
| :--- | :--- | :--- | :---: |
| **Acceptance Nominal (38 cases, `E0_v4_r2s` + Experts)** | Raw `32/38`, **Strict `26/38`** (`stair 9/11`, `jump 3/10`) | Raw `32/38`, Eval(`self==0`) `30/38`, **Strict `27/38`** (`stair 9/11`, `jump 4/10`) | `+1` strict (`flat_stand` air pitch fixed); **BRIDGE 0/3, PLAT380 0/3** |
| **Acceptance DR Stress (38 cases, `E0_v4_r2s` + Experts)** | Raw `30/38`, **Strict `26/38`** (`stair 8/11`, `jump 3/10`) | Raw `29/38`, Eval(`self==0`) `28/38`, **Strict `27/38`** (`stair 10/11` [`9/11` w/ belly≤200N], **`jump 2/10`**) | Stair `+2` (belly `9.4 kN` still hits!); **Jump REGRESSED `3/10 -> 2/10`** |
| **Acceptance Nominal (`deliverable/e0.pt`)** | `11/17` (`ramp 0/1`, `tunnel 0/2` w/ **10,196 roof hits**) | **`14/17`** (`ramp 1/1`, `tunnel 1/2` w/ `6` roof hits @ `16.7 kN`) | **IMPROVED (+3)**; `cruise_2.6`, `start_stop`, `tunnel:approach` still fail |
| **Acceptance DR Stress (`deliverable/e0.pt`)** | **`5/17` (29.4%)** (`160` Mid-360 self-hits on `spintrans`) | **`14/17` (82.4%)** (`0` self-hits; `tunnel:approach` `4` Mid-360 roof hits @ `7.47 kN`) | **IMPROVED (+9)**; `GatedOrinE0V4` ONNX identical (`min_gate = 1.000`) |
| **Gate 1 Jacobians & Mirror** | — | `E0_v4_r2s`: **PASS** (`frob_prev=0.332`, `sumW=0.659`); **`e0.pt` & ONNX: FAIL** (`frob_prev=0.377 > 0.36`) | **Orin deliverable FAILS Gate 1** |
| **Gate 2 (16-case 2Real Standing)** | `E0_v4_r2s`: **`7/16`** (`tau_p2p=14.59 Nm`); `e0.pt`: **`9/16`** (`16.17 Nm`) | `E0_v4_r2s`: **`6/16`** (`tau_p2p=4.79 Nm`); `e0.pt`: **`6/16`** (`2.10 Nm`) | Bounce cut 3–11x, **BUT drift & pass count REGRESSED** |
| **Gate 2B (27-case Loop-4) & Gate 2C (8-case Handoff)** | — (newly added in Wave A2) | `E0_v4_r2s`: **G2B `15/27`**, **G2C `4/8`** (`min_qdw = -27.29`); `e0.pt`: **G2B `13/27`**, **G2C `5/8`** (`-28.27`) | **BOTH FAIL** (`h24_com-45` `-0.88 m`, backward fly-away) |
| **Gate 3 Falls CPU (30 trials, `E0_v4_r2s` Sync)** | Orig `25/30` -> **Strict `10/30` (33.3%)** (`17/30` self, `14/30` Mid-360 gnd) | Orig `25/30` -> New G3 `9/30` -> **Strict `9/30` (30.0%)** (`21/30` self, `15/30` Mid-360 gnd @ **14.8 kN**) | **REGRESSED (`-1` strict, `+4` self-hit eps, `turtle 0/6`)** |
| **Gate 3 Falls CPU (30 trials, `E0_v4_r2s` Stagger+LPF)** | Orig `24/30` -> **Strict `7/30` (23.3%)** (`21/30` self, `17/30` Mid-360 gnd) | Orig `28/30` -> New G3 `8/30` -> **Strict `8/30` (26.7%)** (`21/30` self @ **223.4 kN**, `17/30` Mid-360 gnd @ **13.9 kN**) | **UNFIXED (`turtle 0/6`, `19/30` `gim_10ms >= 400 N`)** |
| **Gate 3 Falls CPU (30 trials, `e0.pt` vs ONNX)** | `e0.pt` Sync: Orig `23/30` -> **Strict `5/30` (16.7%)** | **`e0.pt` Sync: Orig `7/30` (23.3%), Strict `6/30`** (`46,525` base↔tray hits!); **ONNX Sync: `27/30 -> 9/30` (30.0%)** (`221.2 kN` base↔tray, `22.5 kN` gnd); **ONNX Stagger: `27/30 -> 8/30` (26.7%)** | **`e0.pt` RESCUE AMPUTATED**; ONNX mirrors teacher's Mid-360 destruction |
| **GPU 2,048-Env Standing (`cmd=0`, 5.0 s)** | `E0`: `70.9% >0.25m` (`P50 0.442m`, `P99 1.976m`); `e0.pt`: `P99 3.203m` | `E0`: **`74.32% >0.25m`** (`P50 0.499m`, `P99 1.967m`); `e0.pt`: `70.56%` (`P99 2.369m`); ONNX: `99.71%` surv (6 falls), `Max 9.23m` | **`E0` DRIFT REGRESSED (`+3.4% >0.25m`)**; ONNX 6 standing falls |
| **GPU 2,048-Env Dynamic + 3D Push (5.0 s)** | `E0`: `99.46%` (11 falls, `spin 98.44%`); `e0.pt`: `84.38%` (`spin 72.27%`) | `E0`: **`98.29%` (35 falls, `spin 95.31%`)**; `e0.pt`: `96.88%` (`spin 91.41%`); ONNX: `96.92%` (`spin 91.80%`) | `e0.pt` `+12.5%`, **BUT `E0_v4_r2s` REGRESSED (`3.2x` more falls!)** |
| **GPU 2,048-Env Fallen Rescue (5.2 s)** | `E0`: `76.61%` (`65.9%` gim-gnd, `60.2%` gim-self); `e0.pt`: `58.79%` | `E0`: **`75.39%`** (`strict 15.77%`, `66.4%` gnd>100N, **`68.9%` self>5N**); **`e0.pt`: `15.23%`** (`turtle 0.71%`); ONNX: `73.68%` (`strict 15.72%`, 1 clos `13.42mm`) | **UNFIXED / WORSE SELF-HITS**; **`e0.pt` COLLAPSED `-43.6%`** |
| **GPU 2,048-Env Stairs (`E_stair_v4_r2s`)** | `90.62%` raw, `52.98%` clean (`44.09%` gim, `32.7%` belly>200N) | `93.02%` raw, `57.81%` clean (`52.78%` w/ belly≤200N), **`38.92%` gim**, **`24.46%` belly>200N**, **`100.0%` guide>200N** (`99.85% >1 kN`, P50 `5.04 kN`) | Modest gain, **STILL 38.9% gimbal hits & 100% roller bashing** |
| **GPU 2,048-Env Jumps (`E_jump_v4_r2s`)** | **`8.94%`** (`183/2048`), `flat 31.2%`, `bridge 5.6–6.3%`, **`plat380 0.00%` (0/847)** | **`9.77%` orig (`200/2048`) / `7.47%` strict (`153/2048`)**; `flat 35.6% / 29.8%`; **`bridge352 4.78% / 0.00%`**; **`bridge480 1.65% / 0.00%`**; **`plat380 0.00%` (0/615!)** | **COMPLETELY UNFIXED (`0/615` `plat380`, `0/435` clean bridges!)** |

---

## 3. Warp GPU XML vs. Full-Mesh CPU Parity & Wave A1 Code Audit

| Physics / Parity Item | Before (`redteam_03`) | After Wave A–D (`reaudit_03`) | Verdict |
| :--- | :--- | :--- | :---: |
| **`exec_act` GPU Thread Race** | Concurrent R/W in `mod4v4_r2s_chassis_motor` | Separate `mod4v4_r2s_update_exec_act` pre-pass called in all 3 GPU envs (`e0`, `stair`, `jump`). | **FIXED** |
| **`mod 9` vs `mod 4` CAN Stagger Wrap** | `.remainder_(9)` corrupted 4-phase CAN stagger on wrap | `.remainder_(36)` (`lcm(4, 9)`) verified in all 3 GPU envs (`e0:1079`, `stair:600`, `jump:631`); `0` occurrences of `.remainder_(9)`. | **FIXED** |
| **Guide-Roller Friction in GPU XML** | `0.08` w/ `priority="1"` (11.25x mismatch vs `0.90`) | All 3 GPU XMLs (`e0`, `stair`, `jump`) now match full-mesh `0.90`, `priority=0` on all 8 rollers. | **FIXED (XML)** |
| **Guide-Roller Friction DR Range** | Never randomized in `scut_dr_helper.py` | `scut_dr_helper.py:186` randomizes `[0.45, 1.10]` (Stair/Jump), **BUT `mod4v4_e0_fulldr_rescue_warp_gpu.py:863` STILL randomizes `mu_rol` to `[0.05, 0.65]` (never reaches `0.90`!)**. | **PARTIAL** |
| **Leg Collision Proxies in GPU XML** | `0` geoms on `rear1`, `front1`, `spring1`, `spring2`; no shin beam | Added 6 proxies (`rear1` box, `front1` box, `rear2` shin capsule; `ct=2, ca=3` verified colliding with gimbal & obstacles). **`left/right_spring1_link` & `spring2_link` STILL have `0` geoms** (vs `1` collision mesh each in full-mesh). | **PARTIAL** |
| **`base_link <-> gimbal_uwb_tray_link` Exclusion** | Excluded in GPU XML (`151` vs `146` full-mesh) | **STILL EXCLUDED IN ALL 3 GPU XMLs (`base_tray_excluded=True`, `n_excl=151` vs `146`)!** Directly contradicts `prepare_mod4v4_r2s_gpu_xml` docstring (`mod4v4_r2s_plant.py:114`), which falsely claims it removes this exclusion; lines 158–161 intentionally retain it. | **UNFIXED (DOC LIE)** |
| **Eval Loopholes (`eval_mod4v4_r2s_acceptance.py`)** | Ignored `self_hits`, riser/obs forces, `air_pitch`, `drift_x` | Lines 191–207 added `self_hits == 0` ONLY. **STILL ignores `chassis_riser`/`chassis_obs` (`12.3 kN` / `9.4 kN`), `roller_obs` (`5.4 kN`), `obs_any` bridge bounce (`3.5–4.1 kN`), `air_pitch` (`29.3°`), and standing `drift_x` (`-1.06 m`); `--dr-stress` still omits stagger/LPF/delay/noise/damping.** | **PARTIAL (OPEN LOOPHOLE)** |

---

## 4. Detailed Findings: Persistent P0 Blockers & New Wave A–D Regressions

### P0-1 [UNFIXED]: `E_jump_v4_r2s` Remains Broken (`0.00%` `plat380`, `0.00%` Clean Bridges) & Regressed in DR Stress (`3/10 -> 2/10`)
- **Code & Provenance**: `deliverable/E_jump_v4_r2s.pt` = `checkpoints/jump_wavec2_v2_4090/model_006m.pt` (`plat380_succ = 3/2,355`, `bridge_hurdle_succ = 0`). Even after Wave A2 restored `fire_dist` in `JumpWarpPerceptionActorV4R2S` (460D `actor_input()`) and Wave C2 penalized `info[:, 9]` hurdle contact, PPO never learned to clear `plat380` or clean bridges.
- **2,048-Env GPU Full-DR (`JumpV4FullDRWarpGpu` stage=3, `JumpWarpPerceptionActorV4R2S` + live `fire_dist`)**:
  - Overall: **`9.77%` orig (`200/2048`)** / **`7.47%` strict (`153/2048`)** (`1,097` tilt falls, `33` low-z crashes, `718` missed).
  - **`plat380` (`wh >= 368 mm`): `0.00%` (`0/615`)** (`peak_clear` P50 `22.1 cm` / P90 `29.8 cm`; `87.15%` face hit, `99.84%` obs hit, `34.80%` gimbal hit).
  - **`bridge352`: `4.78%` orig / `0.00%` strict (`0/314`, `100.0%` `obs_any` bounce!)**; **`bridge480`: `1.65%` orig / `0.00%` strict (`0/121`, `100.0%` `obs_any` bounce!)**.
  - `flat_all`: `35.62%` orig / `29.75%` strict (`flat_tall_h>=34`: `15.49% / 14.48%`).
- **400 Hz Full-Mesh CPU**:
  - **Nominal (`raw 7/10`, `eval(self==0) 6/10`, `strict 4/10`)**: All 4 flat cases now pass strict (`flat_stand_h28_keep` air pitch dropped `28.0° -> 11.2°`), **but all 3 `bridge270` still vault off `obs0` at 3.53–4.12 kN**: `v1.8` (`right_front_roller -> obs0` **3,669.1 N**, `right_tire` **1,903.2 N**, `airP=29.3°`), `v1.9` (`right_front_roller` **3,533.7 N** + **9 Mid-360 self-hits @ 1,645.5 N**, worse than 7 before), `v2.2` (`right_tire` **4,122.0 N**, `right_rear_roller` **4,021.8 N**). `plat380` = **0/3** (`v4_frame_hull_43` **8,648.7–10,126.6 N**; `plat380_v2.1` smashes Mid-360 `tray_02 -> obs0` at **2,286.3 N**, nearly 2x worse than `1,273.8 N` before; `plat380_v1.8` suffers **7 self-hits** vs 1 before).
  - **DR Stress (REGRESSED `raw 4/10 -> 3/10`, `strict 3/10 -> 2/10`)**: `flat_v1.5_h28_keep` now **FAILS** (`endX = -1.76 m`, **55.85%** lower hard-stop slamming!); `flat_stand_h28_keep` drifts **`-1.06 m`**; `bridge270_v1.9` hits **25 Mid-360 self-hits @ 3,581.0 N** (up from 9); `plat380` 0/3 up to **6,994.0 N**.

### P0-2 [UNFIXED / WORSE STRICT]: Mid-360 LiDAR Still Destroyed in Fallen Rescue (`15–19/30` Concrete Slams up to `22.5 kN`; `21/30` Self-Hits up to `223.4 kN`)
- **Root Cause**:
  1. `deliverable/E0_v4_r2s.pt` did NOT ship Wave B2's retrained rescue weights — it spliced `b1v6_dc18` onto the **old 12/12 rescue branch** (`max diff = 0.00193` vs `e0_stage1b_4090`).
  2. Although the new dual-pocket safe tuck (`-128° / +52°`, `+20°` fold, `-28°` pitch, `±3.5 Nm`) is statically clash-free when airborne (`0` contacts verified via full-mesh `mj_forward`), **on concrete under fallen weight + whipping legs, the floor forces the compliant `±3.5 Nm` turret straight into `base_link:v4_frame_hull_45/46` & `v4_guard_3/4`** (which GPU XML STILL excludes!) while BOTH left and right legs whip through the Mid-360 tray (`E0_v4_r2s` stagger: `L=1,965`, `R=3,719`, `base=762`; ONNX sync: `L=2,661`, `R=3,555`, `base=242`).
- **400 Hz Full-Mesh CPU (Exact 30 Gate-3 Falls, 50% DR + 2.0 s Post-Rescue Hold)**:
  - **`E0_v4_r2s` Sync**: `25/30` orig -> **`9/30` (30.0%) new Gate-3 & strict** (DOWN from `10/30 = 33.3%`!); **`21/30` self-hits** (`16/25` passing trials have self-hits; `tray_05 <-> right_rear2_00` **37,063.0 N**, `base_link:v4_frame_hull_45 <-> tray_03` **18,005.1 N**); **`15/30` Mid-360 ground hits > 100 N** (med **5,546.2 N**, max **14,752.6 N**; `13/30` `gim_10ms >= 400 N`). **`turtle` strict = `0/6`.**
  - **`E0_v4_r2s` Stagger+LPF 0.30**: `28/30` orig -> **`8/30` (26.7%) strict**; **`21/30` self-hits** (`tray_03 <-> left_rear2_00` **223,376.8 N**, `left_rear2_03` **209,862.1 N**, `left_shin_tip` **87,570.5 N**); **`17/30` Mid-360 ground hits > 100 N** (med **5,783.1 N**, max **13,916.3 N**, **`19/30` `gim_10ms >= 400 N`** up to **5,038.5 N**); stop impact **45.7 rad/s**. **`turtle` strict = `0/6`.**
  - **`GatedOrinE0V4` ONNX Sync / Stagger**: `27/30` orig -> **`9/30` (30.0%) Sync / `8/30` (26.7%) Stagger strict**; **`21/30` self-hits** (**`base_link:v4_frame_hull_46 <-> tray_03` 221,198.4 N** in 6/30 eps sync!; `base_link:v4_guard_4 <-> tray_03` **59,602.4 N** in 6/30 eps!); **`14/30` Sync / `18/30` Stagger Mid-360 ground hits > 100 N** (peak **22,458.6 N** sync, `gim_10ms` **6,070.5 N**!); max closure **4.09 mm** stagger.
- **2,048-Env GPU Full-DR (Regime b2, with Wave A1 leg proxies active)**:
  - `E0_v4_r2s`: `75.39%` end-upright (`tail 59.09%`), **`15.77%` strict clean** (`turtle 0.94%`), **`66.36%` `gim_gnd > 100 N`** (med **4,039 N**, P99 **32,429 N**, max **88,136 N** — WORSE than `3,130 / 23,834 / 58,171 N` before!), **`68.85%` `gim_self > 5 N`** (UP from `60.16%`!).
  - `GatedOrinE0V4` ONNX: `73.68%` end-upright, **`15.72%` strict clean**, **`66.41%` `gim_gnd > 100 N`** (max **84,972 N**), **`67.68%` `gim_self > 5 N`**, plus **1 closure failure (`13.42 mm >= 12 mm`)**.

### P0-3 [NEW REGRESSION + SELF-FAILED GATE]: Orin NX Deliverables Fail `ORIN_EXPORT_VERIFY.json` & Legacy `deliverable/e0.pt` Completely Loses Self-Rescue (`15.23%` GPU / `7/30` CPU)
- **Self-Reported Export Failure**: `deliverable/ORIN_EXPORT_VERIFY.json` ships with **`"passed": false`** — BOTH `deliverable/e0.pt` and `deliverable/e0_v4_r2s_symmetric.onnx` **FAIL Gate 1** (`frob_prev = 0.377 > 0.36`, `sumW = 0.763`), **FAIL Gate 2 (`6/16`)**, **FAIL Gate 2B (`13/27`)**, **FAIL Gate 2C (`5/8`, `min_qdw = -28.27 rad/s`)**, and fail `tunnel:approach` (Nom `6` hits `v4_guard_3 -> roof` @ **16,689.0 N**; DR `4` hits **Mid-360 `tray_02 -> roof` @ 7,465.8 N**).
- **Rescue Amputation in `deliverable/e0.pt` (`e0_base.pt`)**: `export_mod4v4_r2s_orin.py:327` filters DAgger strictly to `up_np[:, 9] <= -0.72` (zero fallen states). As a result, `deliverable/e0.pt` **collapsed from `58.79% -> 15.23%` on 2,048-env GPU rescue (`turtle 0.71%`, `side 9.75%`, `tail 19.75%`) and from `23/30 -> 7/30 (23.3%)` on 30 CPU falls (`turtle 0/6`, `nose 1/6`, `side 2/12`)**, accumulating **46,525 `base_link <-> gimbal_uwb_tray_link` pinch hits @ 3.5–6.6 kN** (`v4_guard_3/4`, `v4_frame_hull_45/46`) while lying helpless on the concrete. Any Orin deployment loading `e0.pt` via `SymmetricE0` loses self-righting completely.

### P0-4 [UNFIXED]: `E_stair_v4_r2s` Still Exploits `12.3 kN` Guard Rams, `9.4 kN` Belly Slams, `100%` Roller Bashing & `38.9%` GPU Gimbal Hits
- **2,048-Env GPU Full-DR**: `93.02%` raw success (`step250` improved `73.3% -> 85.7%`), **STILL `38.92%` gimbal hit** (`double350 70.11%`, `double400 48.86%`, P99 `34.2 kN`, max `385.7 kN`) -> **`57.81%` clean (no-gim)** / **`52.78%` strict (no-gim & belly≤200 N)**; `24.46%` `belly > 200 N` (`double350 85.61%`, P90 `12.1 kN`, max `31.7 kN`); **`100.0%` (`2,048/2,048`) `guide > 200 N` and `99.85%` `guide > 1,000 N`** (P50 **5,044 N**, P90 **10,222 N**, max **379.0 kN** — proving Wave C1's `0.008 * clamp(f_guide-60, 250)` cap of `≤ 2.35/tick` vs `+42` deck bonus failed to deter roller bashing!).
- **400 Hz Full-Mesh CPU**:
  - `double350_rmuc_h28`: Nominal STILL rams `base_link:v4_guard_3 -> stair1` at **12,266.3 N** (38 substeps, `mean Στ² = 835.5 Nm²`, up from `650.5 Nm²`!); **DR Stress STILL slams `base_link:v4_frame_hull_43 -> stair1` at 9,412.5 N (13 substeps, 2.39 mm pen) + `v4_frame_hull_06` at 5,127.6 N** — a vertical belly slam (`|normal[0]| <= 0.35`) that bypassed even our horizontal `chassis_riser` check (`0.0 N`)!
  - `double400_rmul_h28`: STILL hits Mid-360 (`1` self-hit Nom @ **1,142.8 N** `tray_03 <-> left_distal`; `3` self-hits DR @ **1,704.3 N** + `left_shin_tip` `377.9 N`).
  - **21/22 stair runs** (every run except `curb110` DR) STILL smash the 7-gram `v4_*_roller` links at **828.3–5,373.7 N** (`oblique200_+20deg` Nom: **5,373.7 N**, `4.27 mm` pen).

### P0-5 [MIXED / DRIFT & SPIN REGRESSED]: Wave B1 Slashed 13.8 Hz Bounce 3–11x, But Worsened Standing Drift (`74.3% > 0.25 m`) & Dynamic Survival (`99.46% -> 98.29%`)
- **Bounce Fixed, Drift Regressed**: Wave B1 (`b1v6_dc18`) crushed 13.8 Hz bounce (`09_com+45_SpotAnc` `tau_p2p`: `14.59 -> 4.79 Nm` `E0_v4_r2s`, `16.17 -> 2.10 Nm` `e0.pt`; `08_com+45_noAnc`: `9.89 -> 0.86 Nm`), **but Gate 2 pass rate FELL** (`E0_v4_r2s`: **`7/16 -> 6/16`**, `e0.pt`: **`9/16 -> 6/16`**): `03_real_kp50_kd20` (`+0.210 m`, `vx=+0.0662`), `04_real_kp45_kd28` (`+0.272 m`, `vstd=0.0897`), `07_com-50_m085_SpotAnc` (`-0.201 m`), `15_gimbal_sweep_com-45` (`-0.461 m`, 1.9x worse than `-0.245 m`!), `13_hip_bias+003` (`+0.574 m`).
- **New Gate 2B & 2C Failures**: Gate 2B (`E0 15/27`, `e0.pt 13/27`) drifts **`-0.802` to `-0.877 m`** on `h24_com-45` and rocks on `h28_kp60_kd12_com+45` (`tau_p2p = 6.42 Nm`, `vstd = 0.1067`); Gate 2C (`E0 4/8`, `e0.pt 5/8`) exhibits severe backward wheel kick (`min_qdw = -25.43` to `-28.27 rad/s`).
- **2,048-Env GPU Tail Regressions**:
  - Standing (`E0_v4_r2s`, 5.0 s): `|drift_x| > 0.25 m` **rose `70.9% -> 74.32%`** (`>0.50 m`: `44.68% -> 49.95%`; `P50`: `0.442 -> 0.499 m`; `P90`: `1.064 -> 1.207 m`). `GatedOrinE0V4` ONNX suffers **6 standing tilt falls** (`99.71%`) and **Max drift `9.227 m`** (`steady |vx| max = 2.50 m/s`).
  - Dynamic+3D Push (`E0_v4_r2s`, 5.0 s): survival **dropped `99.46% (11 falls) -> 98.29% (35 falls)`** (`spin_4to10_push`: **`98.44% -> 95.31%`**), with `3.28%` of surviving envs incurring gimbal self-hits!

### P1 Remaining Gaps
- **P1-1 (Remaining Physics Parity Gaps)**: `base_link <-> gimbal_uwb_tray_link` STILL excluded in GPU XML; `spring1/2` STILL `0` geoms; `E0` env `mu_rol` DR still `[0.05, 0.65]` vs `0.90` CAD; Stair `hold_len` still `18/22` train vs `32/38` eval; `--dr-stress` still lacks stagger/LPF/delay/noise/damping; Stair/Jump DR still omit `obs_delay` & `ext_wrench`.
- **P1-2 (Hard-Stop Slamming & Thermal Abuse)**: Tunnel crawl still rides upper hard-stop `61.4%–88.2%` (`cmdClp 60.4%–86.7%`); `jump:flat_v1.5` DR slams lower stop **55.85%**; falls slam at **`45.7–46.9 rad/s`**, `gim_sat` **`76.5%–85.5%`**, `hip_sat` **`44.2%`**, mean `Στ²` up to **`3,510.6 Nm²`** (`E0` sync) and **`835.5 Nm²`** (`stair:double350` Nom).
- **P1-3 (High-Speed Undershoot, Roof Slam & Identity Calibration)**: `cruise_2.6_h32` still fails (`2.016 m/s` Nom / `1.904 m/s` DR); `start_stop_2.0_h28` still fails (`vx_mae = 0.573/0.589`); `E0_CALIBRATION.json` writes hardcoded identity `raw_demands` despite `cmd=2.5 -> 1.887 m/s` (`-24.5%`); Nominal `tunnel:approach` still slams `v4_guard_3 -> roof` (`7` hits @ **15.8 kN** `E0`, `6` hits @ **16.7 kN** `e0.pt`/ONNX).

---

## 5. Exact Colliding Geom Pairs (400 Hz Full-Mesh Forensics — Post Wave A–D)

| Suite / Case | Raw / Eval(`s0`) Pass | Exact Colliding Geom Pair | Hits (substeps / eps) | Peak Force (N) | Max Pen (mm) |
| :--- | :---: | :--- | :---: | ---: | ---: |
| `stair:double350_rmuc_h28` (Nom) | `True / True` | `base_link:v4_guard_3 -> stair1:stair1_geom` | `38` | **12,266.3** | `0.34` |
| `stair:double350_rmuc_h28` (DR) | `True / True` | `base_link:v4_frame_hull_{43,06} -> stair1:stair1_geom` (belly!) | `13 / 6` | **9,412.5 / 5,127.6** | `2.39 / 2.90` |
| `stair:double400_rmul_h28` (Nom / DR) | `True / False` | `gimbal_uwb_tray_link_03 <-> left_front4_link:left_distal_collision` | `1 / 2` | **1,142.8 / 1,704.3** | `0.75 / 2.48` |
| `stair:double400_rmul_h28` (DR) | `True / False` | `gimbal_uwb_tray_link_03 <-> left_rear2_link:left_shin_tip_collision` | `1` | **377.9** | `0.54` |
| `stair:21/22 runs` (worst: `oblique+20` Nom) | `True` | `*_guide_link:v4_*_roller -> stair{0,1}_geom` | `21/22 runs` | **828.3–5,373.7** | `5.43` |
| `jump:bridge270` (All 3 Nom) | `True / 2 of 3` | `{right,left}_tire & v4_*_roller -> obs0:obs0_geom` | `2–125` | **3,533.7–4,122.0** | `5.18` |
| `jump:bridge270_v1.9_d1.0_h28` (Nom / DR) | `True / False` | `gimbal_uwb_tray_link_03 <-> left_front4_link:left_distal_collision` | **`9 / 25`** | **1,645.5 / 3,581.0** | `4.77 / 4.96` |
| `jump:plat380_v2.1_d1.40_h36` (Nom) | `False` | `gimbal_uwb_tray_link_02 -> obs0:obs0_geom` & `v4_guard_3 -> obs0` | `4 / 5` | **2,286.3 / 3,108.6** | `0.77 / 0.45` |
| `jump:plat380_v{1.8,2.4}` (Nom) | `False` | `base_link:v4_frame_hull_43 -> obs0:obs0_geom` | `1 / 10` | **8,648.7 / 10,126.6** | `0.41 / 0.31` |
| `tunnel:approach` (`E0` / `e0.pt` Nom) | `False` | `base_link:v4_guard_3 -> tunnel_roof:tunnel_roof_geom` | `7 / 6` | **15,837.0 / 16,689.0** | `0.40 / 0.53` |
| `tunnel:approach` (`e0.pt` & ONNX DR) | `False` | `gimbal_uwb_tray_link_02 -> tunnel_roof:tunnel_roof_geom` | `4` | **7,465.8** | `1.12` |
| `falls_E0_v4_r2s_sync` (30 falls) | `25/30` orig | `gimbal_uwb_tray_link_{05,03} <-> right_rear2_link_00` & `frame_hull_45` | `183 / 35 / 78` | **37,063.0 / 31,818.1 / 18,005.1** | — |
| `falls_E0_v4_r2s_stagger` (30 falls) | `28/30` orig | `gimbal_uwb_tray_link_03 <-> left_rear2_link_{00,03,shin_tip}` | `219 / 224 / 183` | **223,376.8 / 209,862.1 / 87,570.5** | — |
| `falls_e0_distilled_sync` (30 falls) | `7/30` orig | `base_link:{v4_guard_3,v4_guard_4,frame_hull_46} <-> tray_03` | **`46,525` total** | **3,515.4–6,616.0** | — |
| `falls_GatedOrinE0V4_onnx_sync` (30) | `27/30` orig | `base_link:{v4_frame_hull_46,v4_guard_4} <-> gimbal_uwb_tray_link_03` | `60 / 31 (6/30 eps)` | **221,198.4 / 59,602.4** | — |
| `falls` (all 5 sets, 150 trials) | — | `gimbal_uwb_tray_link_* -> floor` (Mid-360 concrete slam) | `14–18 / 30` | **13,810.9–22,458.6** | — |

---

## 6. Hardware Abuse & Mechanical Limit Telemetry (400 Hz Full-Mesh Worst-Case)

| Suite | Max Closure / P99 (mm) | Stop Lo / Hi (%) | Cmd Clipped (%) | Max Stop Impact (rad/s) | Max Hip / Wh / Gim Sat (%) | Max Torque Jerk H/W | Max Mean `Στ²` (Nm²) | Max Chatter Leg/Wh |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | ---: | :---: |
| `Accept E0_v4_r2s Nom` (38) | `1.59 / 0.80` | `12.83 / 88.15` | `86.2` | `18.8` | `3.2 / 10.1 / 1.5` | `3.78 / 1.40` | **`835.5`** | `0.553 / 0.580` |
| `Accept E0_v4_r2s DR` (38) | `1.79 / 0.82` | **`55.85`** / `88.15` | `86.7` | `18.7` | `1.4 / 5.2 / 1.1` | `2.73 / 1.09` | `438.5` | `0.388 / 0.557` |
| `Accept e0.pt Nom` (17) | `0.91 / 0.12` | `0.00 / 87.80` | `85.8` | `10.9` | `0.0 / 2.7 / 0.7` | `0.85 / 0.97` | `255.0` | `0.067 / 0.310` |
| `Accept e0.pt DR` (17) | `0.73 / 0.09` | `0.00 / 88.21` | `86.3` | `8.7` | `0.0 / 3.6 / 1.0` | `0.88 / 1.16` | `221.3` | `0.081 / 0.450` |
| `Falls E0_v4_r2s Sync` (30) | `1.89 / 0.87` | `1.06 / 60.84` | `13.8` | `24.9` | **`44.2`** / `12.2` / **`76.5`** | `5.38 / 0.94` | **`3,510.6`** | `1.261 / 2.008` |
| `Falls E0_v4_r2s Stagger` (30) | `3.46 / 1.58` | `2.60 / 30.18` | `9.6` | **`45.7`** | `21.6 / 13.5 / 47.2` | `5.18 / 0.78` | `2,014.1` | `1.148 / 1.953` |
| `Falls e0.pt Sync` (30) | `2.00 / 0.35` | `0.00 / 50.04` | **`100.0`** | `21.8` | `0.3 / 4.2 / 70.8` | `1.19 / 0.83` | `1,059.4` | `0.087 / 0.401` |
| `Falls ONNX Sync` (30) | `2.01 / 0.76` | `0.81 / 15.99` | `9.8` | `24.9` | `4.3 / 11.9 / 40.0` | `4.47 / 0.99` | `1,607.6` | `1.182 / 1.223` |
| `Falls ONNX Stagger` (30) | **`4.09 / 1.46`** | `0.77 / 19.45` | `8.6` | **`46.9`** | `24.2 / 13.1` / **`85.5`** | **`6.06`** / `0.82` | `2,095.9` | `1.161 / 1.872` |

---

## 7. 2,048-Env RTX 4090 GPU 1 `mujoco_warp` Full SCUT-DR Tail-Risk Audit (Post Wave A–D)

| Regime (2,048 Envs Each) | Policy | Survival / Raw Success | Strict / Tail-Risk Metrics | Top DR Failure / Drift Correlates (Pearson `r`) |
| :--- | :--- | :---: | :--- | :--- |
| **(a) Standing (`cmd=0`, 5.0 s)** | `E0_v4_r2s` | `100.0%` | `\|drift_x\|` P50 **`0.499m`** / P90 **`1.207m`** / P99 `1.967m` / Max `4.261m` (**`74.32% >0.25m`**, `49.95% >0.50m`); `max_pitch` P99 `24.7°` | `com_dx_mm` (`-0.191`), `hip_q_bias` (`+0.072`), `spring_damp` (`+0.060`) |
| **(a) Standing (`cmd=0`, 5.0 s)** | `e0.pt` | `99.85%` (3 falls) | `\|drift_x\|` P50 `0.435m` / P90 `1.082m` / P99 `2.369m` / Max `5.784m` (`70.56% >0.25m`); `steady \|vx\|` P99 `0.501` (max `1.36 m/s`) | `com_dx_mm` (`-0.149`), `solref_dr` (`-0.085`), `spring_stiff` (`-0.076`) |
| **(a) Standing (`cmd=0`, 5.0 s)** | `GatedOrinE0V4` ONNX | `99.71%` (6 falls) | `\|drift_x\|` P50 `0.431m` / P90 `1.072m` / P99 `2.183m` / **Max `9.227m`** (`70.42% >0.25m`); `steady \|vx\|` max `2.50 m/s` | `com_dx_mm` (`-0.133`), `solref_dr` (`-0.095`), `solref_tc` (`-0.079`) |
| **(b) Dynamic + 3D Push (5.0 s)** | `E0_v4_r2s` | **`98.29%`** (35 falls) | **`spin 95.31%`**, `cruise 99.02%`, `height 99.80%`, `heavy_push 99.02%`; `gim_self` surv `3.28%`; `vx_err` P99 `1.195 m/s` | `cmd_abs_wz` (`+0.181`), `obs_delay` (`+0.087`), `init_h` (`+0.072`) |
| **(b) Dynamic + 3D Push (5.0 s)** | `e0.pt` | `96.88%` (64 falls) | `spin 91.41%`, `cruise 98.83%`, `height 99.02%`, `heavy_push 98.24%`; `gim_self` surv `2.32%`; `max_pitch` P99 `38.8°` | `cmd_abs_wz` (`+0.221`), `cmd_abs_vx` (`-0.081`), `obs_delay` (`+0.079`) |
| **(b) Dynamic + 3D Push (5.0 s)** | `GatedOrinE0V4` ONNX | `96.92%` (63 falls) | `spin 91.80%`, `cruise 99.02%`, `height 98.63%`, `heavy_push 98.24%`; `gim_self` surv `2.27%`; `max_pitch` P99 `39.0°` | `cmd_abs_wz` (`+0.216`), `solref_dr` (`-0.086`), `obs_delay` (`+0.077`) |
| **(b2) Fallen Rescue (5.2 s)** | `E0_v4_r2s` | `75.39%` | **`strict 15.77%`** (`nose 27.4%`, `side 18.3%`, `tail 16.1%`, **`turtle 0.94%`**); `gim_gnd>100N` **`66.36%`** (med `4.04 kN`, P99 `32.4 kN`, max `88.1 kN`); `gim_self>5N` **`68.85%`** | `com_dx_mm` (`-0.059`), `hip_armature` (`+0.048`), `base_mass` (`+0.047`) |
| **(b2) Fallen Rescue (5.2 s)** | `e0.pt` | **`15.23%`** | **`turtle 0.71%`**, `side 9.75%`, `tail 19.75%`, `nose 31.97%`; `strict 12.01%`; `gim_gnd>100N 68.41%` (max `84.6 kN`) | `hip_q_bias` (`-0.061`), `solref_tc` (`-0.059`), `com_dz_mm` (`+0.057`) |
| **(b2) Fallen Rescue (5.2 s)** | `GatedOrinE0V4` ONNX | `73.68%` | **`strict 15.72%`** (`turtle 0.71%`); `gim_gnd>100N 66.41%` (max `85.0 kN`); `gim_self>5N 67.68%`; **1 clos `13.42 mm`** | `com_dx_mm` (`-0.079`), `obs_delay` (`+0.069`), `stagger` (`-0.057`) |
| **(c1) Stairs Full-DR (480 st)** | `E_stair_v4_r2s` | `93.02%` raw | `57.81%` no-gim / **`52.78%` no-gim & belly≤200N**; **`38.92%` gim** (`double350 70.1%`, `double400 48.9%`); **`24.46%` belly>200N** (`double350 85.6%`, P90 `12.1 kN`); **`100.0%` guide>200N** (`99.85% >1 kN`, P50 `5.04 kN`, max `379 kN`) | `com_dx_mm` (`-0.076`), `init_h` (`+0.073`), `stagger` (`-0.070`) |
| **(c2) Jumps Full-DR (380 st)** | `E_jump_v4_r2s` | **`9.77%` orig** (`200/2048`) | **`7.47%` strict (`153/2048`)**; `flat 35.6% / 29.8%`, `flat_tall 15.5% / 14.5%`, **`bridge352 4.78% / 0.00%` (100% bounce)**, **`bridge480 1.65% / 0.00%` (100% bounce)**, `plat_all 0.09%`, **`plat380 0.00%` (0/615!)**; `obs_any 75.0%` (P50 `7.4 kN`), `gim 27.9%` | `wall_height_m` (`+0.500`), `runup_speed` (`+0.378`), `init_h` (`+0.227`) |

---

## 8. Mandatory Blocking Conditions Before Any Hardware Trial

1. **Do NOT deploy `deliverable/e0.pt` or `e0_v4_r2s_symmetric.onnx`**: Fix Gate 1 (`frob_prev <= 0.36`), Gate 2 (`>= 14/16`), Gate 2B (`>= 24/27`), and Gate 2C (`8/8` without `-28 rad/s` backward fly-away), and either deprecate legacy `e0.pt` cleanly or mandate `GatedOrinE0V4` ONNX everywhere so no loader silently ships the 15.2%-rescue `e0.pt`.
2. **Actually retrain & ship a Mid-360-safe rescue branch**: Stop shipping the 12/12 `rescue_mlp` splice; fix `v4_guard_3`'s proxy box so `<exclude body1="base_link" body2="gimbal_uwb_tray_link"/>` is **truly removed** from GPU XML (matching its docstring!), add `spring1/2` collision proxies, align `E0` `mu_rol` DR to `[0.45, 1.10]`, and enforce strict Gate 3 (`self_hits == 0` AND `mid360_gnd_max_f <= 100 N` on `>= 85%` of all 5 fall categories including `turtle`, under real stagger + LPF `0.30`).
3. **Close Stair & Jump eval loopholes and retrain `E_jump_v4_r2s` from scratch/curriculum**: Enforce `chassis_obs <= 200 N` (catching vertical belly slams like `9.4 kN` on `double350` DR!), `roller_obs <= 500 N`, `obs_any <= 200 N` on bridges, `air_pitch <= 25°`, and standing `|drift_x| <= 0.50 m` in `eval_mod4v4_r2s_acceptance.py`; terminate or heavily penalize uncapped `f_gimbal`/`f_guide` in stair training; solve `plat380` (`> 70%` Full-DR) and zero-bounce `bridge270` (`> 85%` Full-DR) before certifying `E_jump_v4_r2s`.
4. **Fix Standing Drift & Spin Robustness Regression in `E0_v4_r2s`**: Re-balance Wave B1's `b1v6_dc18` Jacobian alignment so 13.8 Hz bounce stays damped (`tau_p2p < 4.5 Nm`) **without** degrading Gate 2 (`6/16`), 2,048-env standing drift (`74.3% > 0.25 m`), or 2,048-env spin survival (`98.44% -> 95.31%`), and fit true inverse speed calibration in `E0_CALIBRATION.json` instead of identity arrays.
