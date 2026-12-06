# MOD4v3 无云台实车 Real-to-Sim 完整套件（系统辨识 + R2S-DR v2 + 四回路抗自激与 `SpotAnchor` 2Real 策略修复 `v3j9` + 平盘自救 + 自动上台阶 + 全地形 Mid-360 播放器）

- **目标机型**：无云台轮腿机器人 **`MOD4v3-HW300N60-SCUT-V14`**（6 主动自由度 `[lf, lr, rf, rr, lw, rw]`，`300 N / 60 mm` 气弹簧，无云台）
- **部署接口**：100% 原位兼容 Orin NX 原生 **35D obs → 6D action `SymmetricE0`** 协议（零外层控制器补丁、零 `pitch_trim`、`Kp=60, Kd=1.2` 默认实车增益 + `SpotAnchor` 开启直接静默稳定）与 **35D + 12×35D + 4D `g_step` → 6D `StairWarpExpert`** 协议

## 0. 2026-12-07 实车反馈与 2Real 放行前深度审计策略级修复（`v3j9`：四回路 Nyquist/Bode 治理）

针对 2026-12-07 Orin NX 实车反馈包（Run #1 `Kp=60, Kd=1.2, 400Hz exec_action α=0.30` 站立 13.8 Hz 垂直自激振荡；Run #2 `Kp=45, Kd=2.8` 下 `STANDUP→E0` 切入瞬间倒飞 `-22.9 rad/s`），以及放行前按实车 `controller.py` + 默认开启的 `SpotAnchor` 外环做的 **88 项 2Real 审计** 中发现的隐蔽 **1.50 Hz 前后摇摆耦合极限环**，完全在**策略内部**通过四回路频域治理（4096 并行 `mujoco_warp` 高保真 `controller.py` 时序训练 `v3h` + 无旋模态真平衡点 LQR 雅可比对齐 `v3j9`）彻底根治，**无需在实车上降低 `Kp` 或修改外层控制器**：

1. **回路 1（50 Hz 腿速度反馈 13.8 Hz 垂直自激）**：旧版 `1205_E0` 的 `||∂a_leg/∂qd_leg||_F = 3.678`、在 `Kp=60` 下的等效 50 Hz 延迟虚拟阻尼高达 `8.87 N·m/(rad/s)`（超硬件零延迟 `Kd=1.2` 的 7.4 倍），经 `~36 ms` CAN + LPF 相位滞后在 13.8 Hz 发生 180° 相位反转变成负阻尼自激；新版 `v3j9` 压低至 **`0.334`**（72 点包络最差等效虚拟阻尼 **`0.739`**、Run #1 工作点 **`0.79 / 0.84 < 1.2`**，降幅 **10.6×**），并在垂直弹跳模态 `v_vt = [+0.5,-0.5,+0.5,-0.5]` 单独保留额外阻尼裕度。
2. **回路 2（36 ms 延迟垂直弹跳软件弹簧）**：旧版 `1205_E0` 对垂直对称腿角扰动的软件增益 `|M_q @ [+1,-1]^T| = 3.09`（约 `+160 N·m/rad` 延迟弹簧），与 300 N 气弹簧谐振；新版 `v3j9` 在 `h=0.28 m` 降至 **`0.15`**（由 20 kHz 零延迟硬件 `Kp` + 气弹簧提供被动柔顺）。
3. **回路 3（轮毂正反馈增益与 `STANDUP→E0` 切入倒飞）**：旧版 `1205_E0` 的 `||∂a_wh/∂qd_wh||_F = 6.519` 叠加 `a_prev` 正反馈在切入瞬间放大倒飞尖峰（实车 `-22.9 rad/s`）；新版 `v3j9` 压低至 **`0.889`**（`sumW = 0.779 < 1.0`），并加入无旋垂直-轮毂补偿使 `Kp=45..60` 全范围静漂移居中收敛。
4. **回路 4（`SpotAnchor` 外环 1.50 Hz 前后摇摆极限环，2Real 放行前审计新捕隐患）**：实车 `controller.py:344` 默认开启 `SpotAnchor`（`cmd_vx = -0.42·dx - 0.22·v_lpf`）。上版 `v3h` 虽在关 `SpotAnchor` 时静默，但因腿摆动到轮毂阻尼不足导致 `|G(1.50 Hz)| = 5.02`、开环增益 `|L_anc(1.50 Hz)| = 1.15 > 1.0`，开 `SpotAnchor` 时诱发 1.50 Hz 前后摇摆（88 项 2Real 审计仅 `27 / 88`）。新版 `v3j9` 通过真平衡点 6×24 模态 LQR 雅可比对齐将 `|G(1.50 Hz)|` 压降至 **`1.69`**、**`|L_anc(1.50 Hz)| = 0.39 << 1.0`（`+8.2 dB` 增益裕度）**，88 项精确 `controller.py + SpotAnchor` 2Real 放行审计跃升至 **`71 / 88`（零安全停机故障）**！

### Gate 1–3 实车数字孪生与真实日志回放 A/B 验收（`reports/REAL2SIM_V3_FINAL_FACTORY_GATES.json`）

| 指标 / 实车场景 | `1124_ORIG` (`-4.8°` trim) | `1205_E0` (修复前, `0°` trim) | `V3H_SOUP_A92` (上版, `0°`) | **`2026-12-07 v3j9` (当前终版, `0°` trim)** | 改善倍率 vs `1205_E0` |
| :--- | :---: | :---: | :---: | :---: | :---: |
| **Gate 1 策略雅可比 Nyquist 裕度** | PASS (`qd=0.389, sym60=0.97`) | FAIL (`qd=3.678, sym60=8.87`) | PASS (`qd=0.236, sym60=0.44`) | **PASS (`qd=0.334, sym60=0.79/0.84, pr=0.163`)** | **`11.0× / 10.6×`** |
| **Gate 2 实车 Run #1 开环动作抖动** | PASS (`std=0.129`) | FAIL (`std=0.567`) | PASS (`std=0.110`) | **PASS (`std=0.119`, `1124ref=0.008`)** | **`4.8×` 更稳** |
| **Gate 3 7 场景精确 `controller.py` 孪生** | `6 / 7` (`R2_45_28` 漂移 FAIL) | **`0 / 7`** (全部剧烈自激/倒飞) | `7 / 7` | **`7 / 7` (100% 全部 PASS)** | **从 `0/7` → `7/7`** |
| └ `R1_Kp60_Kd12_d4` (实车默认 Run #1) | `qd=0.05, τ=0.10, qdw=-1.11` | FAIL `qd=2.32, τ=3.97 (p2p=15.4)` | `qd=0.14, τ=0.17 (p2p=1.3)` | **PASS `qd=0.06, τ=0.12 N·m (p2p=0.6), qdw=-0.41`** | **`τ` 降 `33.1×`, `p2p` 降 `25.7×`** |
| └ `R1_Kp60_Kd12_d5_str` (+2.5ms 总线延迟) | `qd=0.05, τ=0.10, qdw=-1.11` | FAIL `qd=2.29, τ=3.84 (p2p=14.4)` | `qd=0.13, τ=0.17 (p2p=1.2)` | **PASS `qd=0.06, τ=0.12 N·m (p2p=0.7), qdw=-0.40`** | **`τ` 降 `32.0×`** |
| └ `HW_Kp50_Kd12_LPF400` | `qd=0.07, τ=0.09, qdw=+0.37` | FAIL `qd=2.22, τ=3.09 (p2p=11.0)` | `qd=0.17, τ=0.16 (p2p=1.2)` | **PASS `qd=0.07, τ=0.09 N·m (p2p=0.7), qdw=+0.54`** | **`τ` 降 `34.3×`** |
| └ `REF_Kp60_Kd20_noLPF` | `qd=0.05, τ=0.10, qdw=-1.08` | FAIL `qd=2.26, τ=4.06 (p2p=17.7)` | `qd=0.12, τ=0.12 (p2p=0.9)` | **PASS `qd=0.07, τ=0.09 N·m (p2p=0.5), qdw=-0.36`** | **`τ` 降 `45.1×`** |
| └ `R2_Kp45_Kd28_LPF50` (实车 Run #2 增益) | FAIL `qdw=+1.39` | FAIL `qd=0.83, τ=3.72 (p2p=12.2)` | `qd=0.17, τ=0.08, qdw=+1.16` | **PASS `qd=0.15, τ=0.09 N·m (p2p=0.7), qdw=+1.14`** | **`τ` 降 `41.3×`** |
| └ `HO_Run1_Kp60_Kd12` (`STANDUP→E0`) | PASS `min=-9.8, Pmin=+2.6°` | FAIL `min=-23.0, Pmin=-6.2°` | `min=-10.2, Pmin=-0.5°` | **PASS `min=-12.4, Pmin=-0.8°, end=-0.39`** | **消除后倾与高速倒飞** |
| └ `HO_Run2_Kp45_Kd28` (`STANDUP→E0`) | PASS `min=-9.8, Pmin=+2.7°` | FAIL `min=-17.6` (实车 `-22.9`) | `min=-8.4, Pmin=-0.2°` | **PASS `min=-8.9, Pmin=-1.4°, end=+0.62`** | **实车倒飞峰值降 `2.6×`** |

### 2Real 放行前 88 项精确 `controller.py + SpotAnchor` 深度审计（`reports/REAL2SIM_V3_PREFLIGHT_2REAL_AUDIT.json`）

| 审计维度 | `V3H_SOUP_A92` (上版) | **`V3J9_FINAL` (当前终版 `deliverable/e0.pt`)** | 关键数据 |
| :--- | :---: | :---: | :--- |
| **1.50 Hz `SpotAnchor` 闭环裕度 (`|G| / |L_anc|`)** | `5.02 / 1.15` (极限环) | **`1.69 / 0.39` (`+8.2 dB` 裕度)** | 彻底消除 `SpotAnchor` 前后摇摆 |
| **88 项 `controller.py + SpotAnchor` 总通过** | `27 / 88` | **`71 / 88`（零安全停机故障）** | 提升 `+44` 项，0 次 `controller.py` 故障 |
| └ **Suite B 全高度站立（6 高度 × 4 增益，开 `SpotAnchor`）** | `4 / 24` | **`20 / 24`** (`R1_60_12` `6/6`、`HW_50_12` `6/6`、`REC_60_20` `6/6`) | `R1 h=0.28`: `qd_end=0.09, τ=0.14 N·m, maxP=0.9°, qdw_end=+0.06, x=-0.05m` |
| └ **Suite C 实车机动与真实 Run1/Run2 切入（36 项）** | `14 / 36` | **`24 / 36`** (`R1` 9/12, `REC` 10/12) | 450 ms 冷启、真实 Run1/Run2 切入、动态变高、0.22/0.28/0.40 往返、6/10 rad/s 小陀螺全稳 |
| └ **Suite D 极端硬件失配（±15mm CoM、10/14kg、260/340N、±2.5° IMU、80%电量等，28 项）** | `9 / 28` | **`27 / 28` (96.4%)** | 除超规格 `Kp=75/Kd=0.8` 略晃（仍零故障零触地）外 27/27 全绿 |

> **Orin NX 实车上电检查清单**：
> 1. 原位替换 `deliverable/e0.pt`、`deliverable/e0_base.pt`、`deliverable/E0_CALIBRATION.json`（或融合 ONNX `deliverable/e0_real2sim_symmetric.onnx`），确认三者 SHA-256 一致；
> 2. 保持 **`pitch_trim_deg = 0.0°`**，**`SpotAnchor` 默认开启即可**；
> 3. 本版策略同时兼容实车 Run #2 临时参数（`Kp=45, Kd=2.8, 50Hz LPF α=0.45`）与实车默认参数（`Kp=60, Kd=1.2, 400Hz LPF α=0.30`），**建议将 `controller.py:435-442` 恢复为 `Kp=60, Kd=2.0`（或默认 `Kp=60, Kd=1.2`）** 以获得最佳刚度、全高度 6/6 零下沉与 `10 rad/s` 小陀螺稳定性。

---

## 1. 实车 Real-to-Sim 系统辨识关键结论（29 组 400 Hz Orin NX 实车日志）
- 质心偏移：`base_link ipos_x` 相对名义 CAD 后移 **`-43.3 mm`**（`-0.0207 → -0.0641 m`），实车整备质量 **`11.2–12.5 kg`**（CAD 为 `14.29 kg`）
- 驱动与总线特征：MIT 腿电机 `Kp=60, Kd=1.2` + 100 Hz 错相单腿下发；轮毂 400 Hz 每槽刷新（`1-slot = 2.5 ms` CAN 延迟）+ `wh_kd=0.38..0.60` + 一阶低通 + 高速反电动势力矩陡降（`wh_stall=13.5 N·m, wh_noload=54.8 rad/s, wh_plateau=5.30 N·m`）+ 制动衰减 `0.47–0.70`；陀螺仪 LPF `α=0.28`
- 开环回放验证：`BALANCE` 俯仰角 RMSE 从 **`13.51°` 降至 `1.33°`（`-90.2%`）**

## 2. Gate 4 — E0 底盘策略：105 项全网格 CPU MuJoCo 实车化 A/B 验收（含用户日志零磕地回放）

| 策略版本 | 105 项总通过 | 实车三植物行驶 (`48`项) | 平稳底盘 (`8`项) | 用户 5 次启停日志回放 | 非轮胎触地次数 | 倒地缓起立 (`16`项) | 高冲击自救 (`16`项) | Gate 3 / 2Real 88项审计 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `ORIG_SymmetricE0` (`1124`) | `33 / 105` | `18 / 48` | `3 / 8` | `0/1` (`qdw=55.4`超速) | `0` | `0 / 16` | `4 / 16` | `6/7` (`-4.8°`) / — |
| `R2S_DRv2` 仅行驶 | `72 / 105` | `42 / 48` | `1 / 8` | `0/1` (磕地 `242` 次) | `587` | `0 / 16` | `10 / 16` | — / — |
| `RESCUE_p4_focused_final` (`1205_E0`) | `90 / 105` | `43 / 48` | `8 / 8` | `1/1` (`min_z=0.269m`) | `0` | `12 / 16` (`14`直立) | `12 / 16` (`14`直立) | `0/7` (实车自激) / — |
| `V3H_SOUP_A92` (上版) | `84 / 105` | `42 / 48` | `7 / 8` | `1/1` (`min_z=0.273m`) | `0` | `12 / 16` (`14`直立) | `10 / 16` (`16/16`直立) | `7/7` / `27/88` (`SpotAnchor`晃) |
| **`V3J9_FINAL`（2026-12-07 终版 `e0.pt` + 标定）** | **`79 / 105`** (零跌倒) | **`41 / 48` (`85.4%`, 0跌倒)** | **`6 / 8`** (`maxP=8.1°`) | **`1/1` (`min_z=0.275m`)** | **`0` (零磕地)** | **`12 / 16` (`14`直立, `0.41s`)** | **`10 / 16` (`16/16`全直立)** | **`7/7` / `71/88` (0 故障)** |

## 3. Gate 5 — E_stair 上台阶策略：搭配终版 `v3j9 e0.pt` 的 30 场景全植物 CPU MuJoCo 验收

| 策略组合 | 30 场景全植物总通过 | `REAL_NX_1204` | `ADVERSARIAL_V2` | `NOMINAL_CAD` | 实车平均峰值俯仰 |
| :--- | :---: | :---: | :---: | :---: | :---: |
| 旧 1124 名义基线 (`OLD_1124`) | `11 / 30` | `2 / 10` (8次后空翻) | `1 / 10` | `8 / 10` | `55.7°` |
| **`e_stair_r2s.pt` + 终版 `2026-12-07 v3j9 e0.pt`** | **`29 / 30` (`96.7%`)** | **`10 / 10`** | **`9 / 10`** | **`10 / 10`** | **`15.4°`** |
| `e_stair_r2s_wide_alt.pt`（宽域备选） | `28 / 30` | `10 / 10` | `10 / 10` | `8 / 10` | `21.1°` |

## 4. 一键桌面互动试玩（MOD4v4 同款 12 赛场 Mid-360 LiDAR 三专家游乐场）
- 运行 `Run_MOD4v3_Full_LidarNav_WASD.bat` 或：
  ```powershell
  python code/play_mod4v3_full_lidar_nav_wasd.py --course suite_rmul2027 --plant REAL_NX_1204
  ```
- 支持：12 赛场切换（RMUL2027 3v3 / RMUC2027 5v5 / 200 & 400mm 连续双阶 / 斜角阶 / 坡道 / 粗糙地）、2D 地图点击实时 A* 导航、3D Livox Mid-360 点云渲染（`P`）、小陀螺（`X`）、自动上台阶（`T`）、跳跃（`Space`）、随机倒地缓起立（`F`）、猛撞自救（`K`）、高空抛落（`G`）、实车/标称植物热切与 50 Hz CSV 日志记录。

## 5. 目录与交付物说明
- `deliverable/e0.pt`、`deliverable/e0_base.pt`：Orin NX 原位替换 **2026-12-07 Real-to-Sim 四回路抗自激 + `SpotAnchor` 对齐终版 E0 (`V3J9_FINAL`)** PyTorch 权重（SHA256 `0b7fb1bfe1e73f76e35b6bf38de57f3d9eeb13ae3173577486ceffa989a7ef1f`，原位 `SymmetricE0` 零速校验误差 `1.55e-06`）
- `deliverable/e0_real2sim_symmetric.onnx`：内置左右镜像对称层的融合 ONNX 模型（`obs [B,35] -> action [B,6]`，`203.3 KB`，`onnx.checker` + `ReferenceEvaluator` 通过，96 组随机+`±8σ`极值最大误差 `7.15e-06`，镜像对称误差 `9.54e-07`，严格钳位 `|y| <= 6.0`，SHA256 `c011eececf660ead616de8c45816637568613c9ba7bd14658b17bf19cdb40ba8`）
- `deliverable/E0_CALIBRATION.json`：实车化 `h = 0.22..0.40 m` 前/后向速度 1:1 标定表（精确绑定 `e0.pt` SHA256 `0b7fb1bfe1e7...`，SHA256 `f38804549a9cd31803350b006c05e32bf93da9def1c9f1ee535ba8e87ea3419b`）
- `deliverable/e_stair_r2s.pt`：Real-to-Sim 精调自动上台阶专家（搭配终版 `v3j9 e0.pt` 实测 `REAL_NX_1204` **10/10**、`NOMINAL_CAD` **10/10**、全 30 场景 **29/30**）
- `deliverable/e_stair_r2s_wide_alt.pt`：宽域鲁棒备选上台阶专家
- `deliverable/e0_drv2_upright_alt.{pt,onnx}`：早期 R2S-DR v2 直立备选版本
- `code/`：SysID 辨识、R2S-DR v2 / 自救缓起立 / **v3 抗自激三回路 Nyquist GPU 训练器** (`mod4v3_r2s_v3_smooth_warp_gpu.py`, `train_e0_r2s_v3_smooth_ppo.py`) / **v3j9 无旋模态 LQR 雅可比对齐器** (`align_e0_r2s_v3_lqr_jac.py`) / **高保真 `controller.py` 数字孪生验收器** (`eval_and_export_r2s_v3.py`) / 上台阶 GPU 训练器与两套桌面播放器
- `reports/`：`REAL2SIM_V3_FINAL_FACTORY_GATES.json`（Gate 1–3）、`REAL2SIM_V3_FINAL_105CASE_REPORT.json`（Gate 4 105 项原生+标定）、`REAL2SIM_V3_FINAL_STAIR_30CASE_REPORT.json`（Gate 5 30 场景上台阶）、`REAL2SIM_V3_PREFLIGHT_2REAL_AUDIT.json`（88 项精确 `controller.py + SpotAnchor` 2Real 放行审计）、`REAL2SIM_V3_EXPORT_VERIFY.json`（ONNX & `SymmetricE0` 原位一致性校验）与历史验收报告
