# Red-Team #2 Report: Operator Logic & Multi-Expert Router Fuzzer (`MOD4v4_20261204_HW300N80`)

**Verdict: FAIL — 16 Verified Bugs (6 P0 Critical, 6 P1 High, 4 P2 Medium)**  
**Campaign Scope**: 163 unique adversarial operator/router scenarios across Groups A–F, executed on **unmodified full-mesh 400 Hz CPU MuJoCo** on `lc01@10.24.0.72` (28 CPU workers, **386 total simulations** across Nominal CAD, Real-Car DR `-45 mm CoM / +2.5° IMU / Kd=1.2 / LPF 0.30 / 100 Hz stagger / SpotAnchor`, Real-Car DR `+45 mm CoM / -2.5° IMU / Kd=1.2`, and 24 A/B causal diagnostics).  
**Full Structured JSON**: [redteam_02_operator_fuzzer.json](file:///F:/RMPOLAR-RL/MOD4V4_FULLDR_RESCUE_20261212/reports/redteam_02_operator_fuzzer.json)

---

## 1. Executive Pass/Fail Breakdown (Groups A–F)

| Group | Focus | Nominal CAD | Real-Car DR (`-45mm/+2.5°/Kd1.2`) | Real-Car DR (`+45mm/-2.5°/Kd1.2`) | False `rescue_mlp` (No-Fall, Nom / DR-) | `r2s_ovr` Mid-Op Kills (Nom / DR-) | Self-Hits (Nom / DR-) | Roof Hits (Nom / DR-) |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **A** | Violent WASD, Height Spam & `e0.pt` vs `E0_v4_r2s` | **24/28** (85.7%) | **22/28** (78.6%) | **6/6** (100.0%) | 2 / 1 | 0 / 0 | 2 / 5 | 0 / 0 |
| **B** | Small-Top Spin (`X`) Combos & Ramp/Kick | **22/26** (84.6%) | **17/26** (65.4%) | **4/6** (66.7%) | 2 / 6 | 0 / 0 | 3 / 8 | 0 / 0 |
| **C** | Stair Aborts, Weird Angles, Descents & Walls | **38/39** (97.4%) | **30/39** (76.9%) | **5/6** (83.3%) | 12 / 10 | 0 / 1 (stair) | 0 / 7 | 0 / 0 |
| **D** | Jump (`E_jump`) Edge Combos, Bridges & `plat380` | **14/32** (43.8%) | **14/32** (43.8%) | **3/7** (42.9%) | 5 / 12 | 9 / 9 (jump+stair) | 10 / 14 | 0 / 0 |
| **E** | 250 mm Tunnel Edge Cases & Rescue Hunt | **13/22** (59.1%) | **13/22** (59.1%) | **3/6** (50.0%) | 4 / 9 | 0 / 0 | 1 / 2 | 5 / 6 |
| **F** | Mid-360 / Perception Fault Injection | **12/16** (75.0%) | **12/16** (75.0%) | **3/5** (60.0%) | 5 / 7 | 1 / 1 (jump) | 3 / 2 | 0 / 0 |
| **TOTAL (A–F)** | **163 Unique Scenarios (362 Main Runs)** | **123/163 (75.5%)** | **108/163 (66.3%)** | **24/36 (66.7%)** | **30 / 45** | **10 / 11** | **19 / 38** | **5 / 6** |

> **AB Diagnostics (24 runs)**:
> - `AB_NO_OVR` (`enable_r2s_override=False` on 8 jump/stair cases × Nom & DR-): `3/8` Nom, `2/8` DR-. Proves `plat380` fails `0/6` even *without* the `-obs[9] < 0.80` override (insufficient clearance `26.9–34.9 cm < 38 cm`), AND removing the override without a proper fallen threshold causes **509–931 gimbal-ground smashes** once flipped.
> - `AB_ZOH_BUG` (exact `play_mod4v4_r2s_wasd._step_real_dr` with `sub % 4 == 0` ZOH bug): `5/8` pass; on `C23_stair200_slam_v28_h28`, self-hits jump **3 → 16** and `|dq_r|` spikes **1.14 → 2.035 rad** (100% false `g_leg` rescue).

---

## 2. Static Control Logic & State-Machine Audit

Audited [mod4v4_runtime.py](file:///F:/RMPOLAR-RL/MOD4V4_POSTTRAIN_20261204/code/mod4v4_runtime.py), [mod4v4_mid360_sim.py](file:///F:/RMPOLAR-RL/MOD4V4_POSTTRAIN_20261204/code/mod4v4_mid360_sim.py), [play_mod4v4_r2s_wasd.py](file:///F:/RMPOLAR-RL/MOD4V4_FULLDR_RESCUE_20261212/code/play_mod4v4_r2s_wasd.py), [mod4v4_r2s_models.py](file:///F:/RMPOLAR-RL/MOD4V4_FULLDR_RESCUE_20261212/code/mod4v4_r2s_models.py), [mod4v4_r2s_plant.py](file:///F:/RMPOLAR-RL/MOD4V4_FULLDR_RESCUE_20261212/code/mod4v4_r2s_plant.py), [play_mod4v4_lidar_nav_wasd.py](file:///F:/RMPOLAR-RL/MOD4V4_POSTTRAIN_20261204/code/play_mod4v4_lidar_nav_wasd.py), [eval_mod4v4_r2s_acceptance.py](file:///F:/RMPOLAR-RL/MOD4V4_FULLDR_RESCUE_20261212/code/eval_mod4v4_r2s_acceptance.py), [terrain_sensor_4d.py](file:///F:/RMPOLAR-RL/MOD4V4_POSTTRAIN_20261204/src_donor/terrain_sensor_4d.py), and [mid360_stair_nav_detector.py](file:///F:/RMPOLAR-RL/MOD4V4_POSTTRAIN_20261204/src_donor/mid360_stair_nav_detector.py).

| Subsystem | Trigger / Transition Rule | Critical Static Defect Found |
| :--- | :--- | :--- |
| **`E0_v4_r2s.upright_gate`** (`mod4v4_r2s_models.py:68-78`) | `g_up = g_tilt * g_leg`; `g_tilt` ramps at `-obs[9] < 0.85` (`31.8°`), `g_leg` ramps at `max(\|dq_r\|) > 1.05 rad` | **`g_leg` triggers `rescue_mlp` even at 0° tilt!** Dynamic tunnel approaches & stair swings routinely hit `\|dq_r\| = 1.05–2.32 rad`. `g_tilt` has only `29.3°` margin under `+2.5°` IMU bias (`12.3°` on a 17° ramp). |
| **`Mod4v4R2SUnifiedPolicy.act`** (`play_mod4v4_r2s_wasd.py:77-84`) | `if -obs[9] < 0.80` (`36.9°`, 0 hysteresis, IMU-biased) → kill `E_stair`/`E_jump`, call `E0` | **Never tested in `eval_mod4v4_r2s_acceptance.py`!** Kills `E_jump`/`E_stair` mid-flight, **skips `self.history` update** (stale 12-frame history on recovery), and **never resets `self.jump_pulse`** (leaking `obs[30]=1` after recovery). |
| **`fallen_protect`** (`play_mod4v4_r2s_wasd.py:214-220`) | Enter `rmat[2,2] < 0.72` (`43.9°`), exit `> 0.86` for 10 ticks → compliant `±3 Nm` gimbal tuck | Uncoordinated 3rd tilt threshold (world-frame vs IMU-biased `0.80` vs `0.85`); falsely tucks turret during steep jumps/ramps/reverse tunnel. |
| **`E_jump` vs `tunnel_stow` & `spin`** (`mod4v4_mid360_sim.py:592,675`, `mod4v4_runtime.py:200`) | `request_jump()` unconditionally sets `jump_active=True`; `allow_auto_stow` checks `not jump_active` | **Zero mutual exclusion!** Pressing `Space` inside a 250 mm tunnel disables `auto_stow` (`eff_ceil=inf`), **unfolding the turret into the ceiling while launching upward!** Pressing `F` inside a tunnel suppresses `auto_stow` for 2.5 s unconditionally. |
| **`GimbalYawController`** (`mod4v4_runtime.py:80-150`) | `auto_stow` overrides `mode` in `step_command`, leaving `self.mode="spin"` latched; `plan_stow_targets_np` holds `q_yaw=-170°` while `q_fold > 15°` | Exiting tunnel with `mode="spin"` projects `+W` by `cos(-170°) = -0.985` → **reverses back into tunnel → infinite livelock!** Also in `follow` mode with `aim_override`, `A/D` sets `vy_aim` projected by `sin(0)=0` and `cmd_wz` ignores `wz_manual` → **100% dead `A/D`!** |
| **`E_stair` Router** (`mod4v4_runtime.py:279-295`) | `fwd_intent = obs[0] > 0.12`, `hold_len = 18..22` (vs `32..38` in acceptance eval!), instant 0 on `obs[0] < -0.05` | `SpotAnchor` writes `dr_anc_cvx` (up to `+0.35 m/s`) into `obs[0]`, **false-triggering `E_stair` while standing motionless!** |
| **`Mod4v4R2SPlayground.tick()`** (`play_mod4v4_r2s_wasd.py:384-391`) | Calls `poll_keys()` on every `1 ms` Tkinter callback BEFORE `super().tick()`'s 50 Hz gate & `last_keyset` update | **Consumes Windows `GetAsyncKeyState` `0x0001` edge bits** (dropping quick `Space/F/X/M` taps) AND **multi-fires `G`/`K` 10–20× per press**! `K` also collides with gimbal pitch-down (`mod4v4_mid360_sim.py:691`). |
| **`_step_real_dr`** (`play_mod4v4_r2s_wasd.py:258-285`) | Monkey-patches `compute_chassis_torque_cpu` inside parent `for sub in range(8): if sub % 4 == 0: d.ctrl[:4] = tau_ch[:4]` | Parent `sub % 4 == 0` **discards 75% of staggered 400 Hz leg PD updates**, and `_dr_chassis_fn` omits motor speed-torque back-EMF curves. |

---

## 3. Ranked Bugs (P0 / P1 / P2)

### P0 — Critical / Deployment Blockers

1. **P0-1 · Distilled Orin NX Student (`deliverable/e0.pt` & `e0_v4_r2s_symmetric.onnx`) Catastrophically Flips on Tall Cruise, Slalom, Spin-DR & Hits Tunnel Roof**
   - **Head-to-Head (`E0_v4_r2s.pt` vs `deliverable/e0.pt`)**:
     - `A24_stu_e0_estop25_h42`: `e0.pt` **FLIPS UPSIDE DOWN** on Nominal (`up=-1.00`, `313` self-hits, `135` gimbal-ground hits) & Real-DR (`up=-1.00`, `43` self-hits, `51` gim-gnd) vs `E0_v4_r2s` (`A10`) **PASS** (`pitch=5.3°/13.3°`, `0` hits).
     - `A26_stu_e0_slalom_v24` (`h=0.38`): `e0.pt` **FLIPS** on Nominal (`up=-0.09`, `pitch=90°`) & Real-DR (`up=-1.00`, **`1,512` self-hits**, `44` gim-gnd) vs `E0_v4_r2s` (`A07`) **PASS** (`pitch=4.0°/10.8°`).
     - `A25_stu_e0_hspam_chaos`: `e0.pt` **FLIPS** on Real-DR (`up=-1.00`, `605` self-hits, `167` gim-gnd); `50.1°` pitch + self-hit on Nominal.
     - `A28_stu_e0_spin10_trans`: `e0.pt` **FLIPS** on Real-DR (`up=-1.00`, `mean_wz=0.68`).
     - `E21_stu_e0_tunnel_crawl`: `e0.pt` **5 roof hits** (Nominal, `pitch=43.9°`) and **11 roof hits** (Real-DR, `pitch=48.7°`, `18` false `fallen_protect` ticks) vs `E0_v4_r2s` **0 roof hits**.
   - **Action**: Block hardware deployment of `deliverable/e0.pt` / ONNX until re-distilled with full tall-stance (`0.38–0.42 m`), high-speed slalom, spin-DR, and tunnel rollouts.

2. **P0-2 · Missing Tunnel/Jump Mutual Exclusion: `Space` or `F` Inside 250 mm Tunnel Slams Directly Into Ceiling (`625–4,227` Roof Hits)**
   - `E10_tunnel_press_Space_auto`: **`1,635` (Nom) / `1,650` (DR) roof hits** — `request_jump()` disables `allow_auto_stow`, immediately unfolding the turret into the ceiling while `E_jump` fires upward!
   - `E11_tunnel_press_Space_manF`: **`625` (Nom) / `647` (DR) roof hits** — `Space` fires `E_jump` even under manual `F` stow!
   - `E12_tunnel_press_F_inside`: **`4,227` (Nom) / `4,215` (DR) roof hits** — `F` suppresses `auto_stow` for 2.5 s with zero overhead clearance check!
   - `D17_jump_with_F_stow` & `D18_toggle_F_mid_air`: `26–49` tire-vs-chassis-guard self-hits + `41–44` ticks of 100% false `g_leg` rescue!

3. **P0-3 · 1 kHz `poll_keys()` Race in `Mod4v4R2SPlayground.tick()` Swallows Edge Keys & Multi-Fires `G`/`K` 10–20× Per Press**
   - [play_mod4v4_r2s_wasd.py:384-391](file:///F:/RMPOLAR-RL/MOD4V4_FULLDR_RESCUE_20261212/code/play_mod4v4_r2s_wasd.py#L384-L391) calls `poll_keys()` at ~1 kHz unconditionally before `super().tick()` checks `now >= self.next_tick` (50 Hz) and updates `self.last_keyset` ([play_mod4v4_lidar_nav_wasd.py:739-748](file:///F:/RMPOLAR-RL/MOD4V4_POSTTRAIN_20261204/code/play_mod4v4_lidar_nav_wasd.py#L739-L748)). Consumes Windows `0x0001` latch bits for all edge keys and stacks 10–20× `do_kick()` / `do_random_fall()` calls per keypress. Plus `K` collides with gimbal pitch-down (`mod4v4_mid360_sim.py:691`).

4. **P0-4 · Severe Mid-360 Pod (`gimbal_uwb_tray_link`) vs Leg Self-Collisions (`313–2,860 N`) Across Spin, Height Spam, Stair Slam & Tunnel-Exit-Stair**
   - Full-mesh self-collisions occurred in **19/163 Nominal**, **38/163 Real-DR(-45)**, and **7/36 Real-DR(+45)** runs.
   - Exact MuJoCo contact inspection proves `gimbal_uwb_tray_link:v4_col_gimbal_uwb_tray_link_03` slams into `left_front4_link:left_distal_collision`, `right_front4_link:right_distal_collision`, and `left_rear2_link` while upright:
     - `B01_spin_p6_from_v20 [DR-]`: **598 hits (2,860.3 N)** at `pitch=12.5°`
     - `B08_spin_hspam_24_42_wz8`: **44 hits (1,542.3 N)** on **Nominal CAD** / **257 hits** on DR-
     - `B10/B11/B21 [DR-]`: **228–357 hits**; `D13 [DR-]`: **241 hits (313.4 N)**; `E16 [Nom]`: **94 hits (1,566.7 N)**; `C23 [DR+]`: **4 hits (2,020.1 N)**.

5. **P0-5 · `E_jump` Broken on `plat380` (`0/12`), `bridge270` DR (`0/4`), Steer/Spin Jumps (`0/8`), Disabled `fire_dist` Brake & Mid-Air `r2s_override` Kills**
   - `D28–D32 plat380`: **`0/12` PASS** (peak clearance `22.6–37.6 cm < 38 cm`; every case hits wall and falls/flips).
   - `D23–D26 bridge270 [DR-]`: **`0/4` PASS** (bounces backward `end_x=0.83..3.35 < 3.50`, self-hits, `r2s_override` mid-air kills `kj=1`, `3–26` false `fallen_protect` ticks).
   - `D24_bridge270_fast_v26_d065 [Nom]`: **FAIL** because [mod4v4_models.py:243](file:///F:/RMPOLAR-RL/MOD4V4_POSTTRAIN_20261204/code/mod4v4_models.py#L243) hardcodes `fire_dist=None`, silently disabling the close-range overspeed brake `max_v_safe = fire_dist / 0.36`.
   - `D10/D11/D13/D14` (jump while spinning `X` or steering `W+A/D`): **`0.0 cm` takeoff** (`air=False`, 42-tick timeout).
   - Tall open-flat jumps underperform/flip: `D04` (`10.7 cm`), `D07` (`6.6 cm` Nom / `10.1 cm` DR-), `D05 [DR+]` (**FELL**, `pitch=68.9°`).
   - `Mod4v4R2SUnifiedPolicy.act` (`-obs[9] < 0.80`) killed `E_jump` mid-air in **8 Nom + 10 DR- + 2 DR+** cases and killed `E_stair` in **2 Nom + 1 DR-** cases without updating `self.history` or clearing `self.jump_pulse`.

6. **P0-6 · Tunnel-Exit Spin Livelock Trap (`E09`, `E17`) & Reverse Tunnel-Exit Roof Wedge Jam (`E08`: `1,385` Roof Hits, `3,358 N`)**
   - `E09_tunnel_press_X_inside` & `E17_tunnel_exit_spin10`: Pressing `X` inside/at tunnel exit leaves `mode="spin"`. At `x=4.79 m`, `auto_stow` clears while `q_yaw=-170°` is still unfolding → `cos(-170°)=-0.985` projects `+W` backward → drives back under roof → re-triggers `auto_stow` → chassis-frame `+W` drives forward → **infinite oscillatory livelock at `x=4.62..4.79 m, z=0.14 m`!**
   - `E08_tunnel_reverse_out [Nom]`: Backward lookahead (`mod4v4_mid360_sim.py:518`) only checks `s <= +0.25 m`, releasing `auto_stow` at `x=1.90 m` while `v4_guard_3` is still under the `x=2.20 m` lintel → **`3,358.3 N` impact & permanent wedge (`1,385` roof hits) at `x=1.94 m`!**

### P1 — High Severity

7. **P1-1 · Widespread False `rescue_mlp` Activations During Normal Upright Operations (`30/163` Nom, `45/163` DR-, `5/36` DR+ Non-Falling Runs)**
   - `g_leg` (`|dq_r| > 1.05 rad`) fires at **100% upright (`g_tilt=1.0`)** in **14 Nom / 25 DR- / 3 DR+** non-falling runs, directly contradicting `mod4v4_r2s_models.py:71` — including **all normal tunnel approaches (`E01–E06, E22`: `|dq_r| = 1.053–1.142`, up to `24.8%` rescue)**, stair slams (`C23`: `92%`), oblique stairs (`C17`: `100%`), tunnel-exit stair (`E16`: `100%`, `|dq_r|=2.323`), and delayed stairs (`F10/F11`: `100%`).
   - `g_tilt` (`tilt > 31.8°`, `29.3°` under `+2.5°` IMU) fires in **21 Nom / 26 DR-** non-falling runs (stairs `C12–C16/C21–C22`, 400 mm descents `C32–C34`, tall flat jumps `D03–D05/D07/D20`, ramp spin `B22`).
8. **P1-2 · `SpotAnchor` False-Triggers `E_stair` While Standing Still (`C38_stand_stair200_anchor [DR-]`: `175/200` Ticks in `E_stair` With Zero Keys!)** — `dr_anc_cvx` (`+0.35 m/s`) injected into `obs[0]` triggers `fwd_intent > 0.12`, pitching the stationary robot to `33.3°`.
9. **P1-3 · `A`/`D` Steering 100% Dead in `follow` Mode With Mouse Aim Active (`A18_follow_mode_dead_AD`)** — `0.001 m` lateral displacement on Nominal & Real-DR because `sin(q_yaw) ≈ 0` and `cmd_wz` ignores `wz_manual`.
10. **P1-4 · Turning Away After Pressing `Space` Before Obstacle Falsely Fires `vault_core` (`D27_bridge270_turn_away`)** — losing `raw_has_obs` sets `jump_latched_g[0] = -0.40 <= 0.56`, launching obstacle vault into open space (`75/73` ticks).
11. **P1-5 · Perception Fragility (`±30 mm` Noise & `100 ms` Delay) & `±45°` Oblique Stair Failure**:
    - `F15_noise30mm_stair200`: fails BOTH Nom (`e1=0`, bilateral matcher rejects noisy riser) & DR- (`end_x=-0.14`). *(Positive: `F14_noise30mm_flat_v18` had `0` false stair triggers; `C35/C36/C39` 450/550 mm walls had `0` false stair triggers in both `TerrainSensor4D` and `Mid360ScrollingSubmap`.)*
    - `F12_delay100ms_bridge270`: **`0/3` PASS** (Nom/DR-/DR+ all hit bridge face); `F11_delay100ms_double400`: `4–8` self-hits + 100% false `g_leg` rescue; `F16_noise30mm_bridge270`: self-hit Nom, fails DR-.
    - `C17/C18_stair200_oblique_±45deg`: stalls on Nom & DR- (`22` self-hits) and **flips** on `C18 [DR-]` (`52` self-hits, `1` gim-gnd). `C22` slow `0.20 m/s` crawl stalls on DR- (`end_x=-1.14`).
12. **P1-6 · Spin Instability on 17° Ramp (`B22`), 8-Dir Sweep DR (`B18`), Spin+Kick DR (`B26`) & Spin-Into-Tunnel Stall (`E19`)**:
    - `B22` flips on Nom (`up=0.37`) & DR+ (`up=0.29`); `B18` flips on DR- (`up=0.51`); `B26` flips upside-down on DR- (`up=-0.98`); `E19` stalls at `x=1.79/1.11 m` before entering tunnel.

### P2 — Medium / Packaging / Consistency Bugs

13. **P2-1 · `_step_real_dr` 100 Hz ZOH Bug (`play_mod4v4_r2s_wasd.py:258-285`)**: Discards 3/4 of staggered leg PD substeps via parent `if sub % 4 == 0:` and omits motor back-EMF limits (`AB_ZOH_BUG_C23` self-hits jump `3 → 16`).
14. **P2-2 · Standalone `deliverable/` Packaging Crash**: `deliverable/e0.pt` (512-256-128 student) collides with the 256-128-64 `SymmetricE0` anchor filename; `load_e0_model(deliverable/E0_v4_r2s.pt, deliverable/)` throws `RuntimeError` size mismatch without sibling `weights/e0.pt`.
15. **P2-3 · Operator Lifecycle Inconsistencies**: `trigger_random_fall()` doesn't reset `gimbal.mode`/`manual_stow`; HUD `"折叠过洞 F"` button traps `auto_stow` instead of suppressing it; `close_stale()` omits `play_mod4v4_r2s_wasd.py`.
16. **P2-4 · Rear-CoM Asymmetric Velocity Drift (`A01 [DR-]` drifts `-7.11 m`, `D16 [DR-]` drifts `-7.73 m`) & False `fallen_protect` Tuck (2 Nom / 9 DR- / 1 DR+ Non-Falling Runs)**.

---

## 4. False `rescue_mlp` / `r2s_override` / `fallen_protect` Summary

| Plant Mode | Non-Falling Runs With `g_rescue > 0.01` | Caused by `g_leg` (`\|dq_r\|>1.05`) | Caused by `g_tilt` (`tilt>31.8°`) | `r2s_override` Killed `E_stair` | `r2s_override` Killed `E_jump` | False `fallen_protect` (No-Fall) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **Nominal CAD (163)** | **30** (18.4%) | 14 | 21 | 2 | 8 | 2 |
| **Real-Car DR `-45mm/+2.5°` (163)** | **45** (27.6%) | 25 | 26 | 1 | 10 | 9 |
| **Real-Car DR `+45mm/-2.5°` (36)** | **5** (13.9%) | 3 | 2 | 0 | 2 | 1 |

Worst non-falling upright `g_rescue` false triggers: `E16_tunnel_exit_stair200 [Nom]` (`g_rescue=1.00`, `|dq_r|=2.323`, `19` ticks), `C17_stair200_oblique_p45 [DR-]` (`g_rescue=1.00`, `|dq_r|=1.761`, `11` ticks), `D17_jump_with_F_stow [Nom/DR-]` (`g_rescue=1.00`, `44` ticks), `D18_toggle_F_mid_air [DR-]` (`g_rescue=1.00`, `41` ticks), `F10/F11_delay100ms_stair/double400` (`g_rescue=1.00`, `|dq_r|=1.27–1.32`), `E04_tunnel_approach_v12_y0 [DR-]` (`g_rescue=0.236`, `|dq_r|=1.097` while `g_tilt=1.000`).

---

## 5. Exact Repro Commands

All 386 runs are reproducible directly on `lc01@10.24.0.72` from our isolated scratch harness (read-only on task files):

```bash
# Full 386-job campaign (28 CPUs, ~75s):
CUDA_VISIBLE_DEVICES="" OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 \
  "/home/lc01/Zonglin Li/zonglin2/envs/mod4/bin/python" \
  "/home/lc01/Zonglin Li/zonglin2/tasks/MOD4V4_FULLDR_RESCUE_20261212/redteam/s2_fuzzer/fuzz_operator_router.py" \
  --workers 28 --out "/home/lc01/Zonglin Li/zonglin2/tasks/MOD4V4_FULLDR_RESCUE_20261212/redteam/s2_fuzzer/repro_full.json"

# Fast targeted repro of top P0/P1 bugs (~6s):
CUDA_VISIBLE_DEVICES="" OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 \
  "/home/lc01/Zonglin Li/zonglin2/envs/mod4/bin/python" \
  "/home/lc01/Zonglin Li/zonglin2/tasks/MOD4V4_FULLDR_RESCUE_20261212/redteam/s2_fuzzer/fuzz_operator_router.py" \
  --workers 16 --only A18_follow_mode_dead_AD,A24_stu_e0_estop25_h42,A26_stu_e0_slalom_v24,B01_spin_p6_from_v20,B08_spin_hspam_24_42_wz8,C38_stand_stair200_anchor,D13_jump_steer_WA_v16,D24_bridge270_fast_v26_d065,D27_bridge270_turn_away,D28_plat380_std_v18_d105,E08_tunnel_reverse_out,E09_tunnel_press_X_inside,E10_tunnel_press_Space_auto,E12_tunnel_press_F_inside,E16_tunnel_exit_stair200,F12_delay100ms_bridge270,F15_noise30mm_stair200 \
  --out "/home/lc01/Zonglin Li/zonglin2/tasks/MOD4V4_FULLDR_RESCUE_20261212/redteam/s2_fuzzer/repro_p0.json"

# Exact colliding geom-pair & trace inspector:
CUDA_VISIBLE_DEVICES="" OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 \
  "/home/lc01/Zonglin Li/zonglin2/envs/mod4/bin/python" \
  "/home/lc01/Zonglin Li/zonglin2/tasks/MOD4V4_FULLDR_RESCUE_20261212/redteam/s2_fuzzer/deep_diag.py"
```
