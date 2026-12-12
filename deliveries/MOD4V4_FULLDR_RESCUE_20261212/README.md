# MOD4v4 带云台版 · 全量华南虎 DR + 实车零后飘修复 + 随机全姿态倒地自救 交付包 (`MOD4V4_FULLDR_RESCUE_20261212`)

面向 RoboMaster 折叠云台轮足机器人 **`MOD4v4_20261204_HW300N80`**（22.5914 kg 整机 + 3-DOF DM-J4310-2EC 折叠云台 `[yaw, fold, pitch]` ±7.0 Nm + 45° Livox Mid-360 + 300 N 气弹簧 + 8 抬升导向轮）的全栈 2Real 升级交付。

---

## 1. 本次核心修复与技术升级

### 1.1 实车启动后持续后飘 + 13.8 Hz 自激振荡根因修复
1. **移除静态零速非对称漂移偏置**：定位到原始平地速度奖励中的单侧 `overspeed = (vx - cmd_vx)+ · 1[cmd_vx >= -0.05]` 在 `cmd_vx = 0` 时仅惩罚微小前滑而放纵后滑，导致策略零速平衡点系统性后偏；改为完全对称的速度误差项后，标称静态速度收敛至 `+0.002 ~ +0.033 m/s`，单 MLP 标定 `cmd_vx = 0.0 -> measured_vx = -0.0177 m/s`。
2. **双域雅可比约束（防自激 + 抗静态偏心/IMU 零漂）**：
   - 在展宽后的真实失配工作点（`pitch ±7.5°`、`hip_bias ±0.03 rad`）施加 Nyquist 阻尼雅可比障碍（`frob_leg_qd <= 0.34`, `sym60 <= 0.60`, `frob_prev <= 0.30`），消除实车 `100 Hz` 错相 CAN + `400 Hz` 动作 LPF（`α=0.30`）下的 13.8 Hz 腿部自激。
   - 引入**慢共模腿角积分增益护栏**（`1.56 <= leg_q_int <= 1.78`），保证无记忆 MLP 策略具备抗静差能力；配合实车 `SpotAnchor`，在 `-45 mm CoM`、`+2~3° IMU 零漂`、`云台扫动` 与 `1.25x 增重` 等极端实车失配下实现零后飘、零自激。

### 1.2 全量华南虎（SCUT V14 / V14_2）域随机化（Full DR）
- 在 `E0_v4_r2s`、`E_stair_v4_r2s`、`E_jump_v4_r2s` 全三专家训练中统一注入：`base_mass ×[0.82, 1.22]`、`CoM Δx ∈ [-50, +45] mm` / `Δy ∈ [-15, +15] mm` / `Δz ∈ [-25, +25] mm`、髋/轮电机 `Kp/Kd` 失配、`strength` 标定误差、气弹簧刚度 `±15%`、地面摩擦 `μ ∈ [0.45, 1.25]`、IMU 零漂（`pitch ±3.0°`、`roll ±2.0°`）、关节零偏 `±0.03 rad`、观测与动作延时/低通、以及 `18.5~28.2 Nm` 真实轮子堵转/反电势特性。
- 全量重型 PPO 在**远端双卡 RTX 4090 服务器（`lc01@10.24.0.72`，`mujoco_warp` 4,096 并行环境/卡，18,778–32,504 ctrl-fps）**完成：
  - `E0_v4_r2s` 站立/零漂（Stage 1A）：累计 13.5 min 雅可比约束全 DR PPO
  - `E0_v4_r2s` 随机全姿态倒地自救（Stage 1B）：3 轮全网格 DAgger（64,590 状态）+ 远端 RTX 4090 GPU 1 10 min（53,250 随机倒地回合）
  - `E_stair_v4_r2s`（Stage 2）：远端 RTX 4090 GPU 1 11 min（53,651 回合）
  - `E_jump_v4_r2s`（Stage 3）：远端 RTX 4090 GPU 0 14 min（63,127+ 回合）

### 1.3 随机全姿态 3D 倒地自救 + 自动云台倒地柔顺保护
- 升级双分支结构 `SymmetricE0V4R2S`：站立分支完全冻结（`0.000000` 零漂移），新增 `512-256-128` 左右镜像等变自救分支 `rescue_mlp`，由 `g_tilt * g_leg` 平滑门控；其中 `g_leg` 仅监测后髋大张角（`|dq_r| > 1.05 rad`），既能把翻滚后的“过顶腿”顺滑归位，又完全不干扰 250 mm 钻洞折腿/起身（`|dq_r| <= 0.863 rad`）。
- **自动云台倒地保护**：当 `upright < 0.72` 时自动将 3-DOF 云台切入柔顺收拢保护（±3.0 Nm），防止倒地翻滚打坏云台；站稳恢复至 `upright > 0.86` 连续 10 帧后自动无缝切回战雷世界系锁头。
- **真正随机全姿态测试**：每次按 `G` 键 / 评测样本均实时连续随机采样前扑、后仰、左侧翻、右侧翻、四脚朝天/仰翻及对角姿态 + 随机腿角 + 随机云台角 + 自由落体，绝不复用固定预设。

---

## 2. 严格验收成绩汇总

### 2.1 Gate 1 & Gate 2（雅可比防自激 + 实车 `controller.py` 100 Hz 错相零后飘矩阵）
来源：`reports/FINAL_AUDIT_G123_E0.json`、`deliverable/ORIN_EXPORT_VERIFY.json`

| 指标 | `E0_v4_r2s.pt`（双分支） | `e0.pt` / ONNX（Orin 单 MLP） | 门限 |
| :--- | :---: | :---: | :---: |
| Gate 1 总体结论 | **PASS** | **PASS** | PASS |
| 左右镜像最大误差 `mirror_max_err` | `1.7e-6` | `0.0` | `< 1e-4` |
| 最坏 `frob_leg_qd`（防腿部自激） | `0.254` | `0.290` | `<= 0.34` |
| 最坏 `sym60`（Nyquist 裕度） | `0.374` | `0.466` | `<= 0.60` |
| 最坏 `frob_prev` | `0.225` | `0.247` | `<= 0.30` |
| 最坏 `sumW` | `0.717` | `0.653` | `>= 0.45` |
| ONNX vs PyTorch 最大数值误差 | — | **`2.29e-5`** (`max_abs = 6.0`) | `< 1e-4` |

**Gate 2 典型实车失配零后飘表现**（4.5 s，2 kHz 电机内环 + 100 Hz 错相 CAN + 400 Hz LPF）：
- `01_nom_cad_sync`：PASS，`end_x = +0.076 m`, `vx = +0.0334 m/s`
- `02_real_stagger_kd12`：PASS，`end_x = +0.073 m`, `qdl_std = 0.614`, `tau_p2p = 2.33 Nm`（彻底消除 13.8 Hz 振荡）
- `03_real_kp50_kd20` / `04_real_kp45_kd28`：双 PASS，`qdl_std = 0.033 / 0.063`, `tau_p2p = 0.53 / 0.58 Nm`
- `06_com-45_SpotAnc`（实车典型重心后移 45 mm）：PASS，`end_x = -0.039 m`, `vx = +0.0269 m/s`, `qdl_std = 0.126`, `tau_p2p = 0.76 Nm`
- `14_spr-15_mu055_SpotAnc`（气弹簧衰减 15% + 低摩擦 0.55）：PASS，`end_x = -0.062 m`, `vx = +0.0196 m/s`
- `15_gimbal_sweep_com-45`（-45 mm CoM + +2° IMU + 云台全程正弦扫动）：`vx = +0.0018 m/s`（近似零速漂移），`qdl_std = 0.013`, `tau_p2p = 0.84 Nm`
- `16_heavy_m125_com-40`（整机增重 25% + CoM -40 mm）：PASS，`end_x = -0.015 m`, `qdl_std = 0.109`, `tau_p2p = 0.71 Nm`

### 2.2 Gate 3（50 组随机全姿态 3D 倒地自救，含 50% SCUT Full DR）
来源：`reports/FINAL_AUDIT_G123_E0.json`

| 倒地姿态类别 | 通过 / 总数 | 通过率 |
| :--- | :---: | :---: |
| 前扑 (`nose`) | **10 / 10** | **100%** |
| 左侧翻 (`side_l`) | **9 / 10** | **90%** |
| 右侧翻 (`side_r`) | **9 / 10** | **90%** |
| 仰翻 / 四脚朝天 (`turtle`) | **9 / 10** | **90%** |
| 后仰 (`tail`) | **7 / 10** | **70%** |
| **总计（全姿态 + 50% DR + 倒地云台保护）** | **44 / 50** | **88.0%** |

### 2.3 全网格 6 域联合验收（标称 CAD vs 实车 7 参数联合 DR 压力测试）
来源：`reports/FINAL_ACCEPTANCE_NOMINAL.json`、`reports/FINAL_ACCEPTANCE_DR_STRESS.json`
（实车 DR 压力条件：`CoM -45 mm`, `mass 0.90x`, `IMU +2.0°`, `Kp=55`, `Kd=1.4`, `μ=0.65`, `spring -10%`）

| 任务域 | 标称 CAD (`NOMINAL`) | 实车 7 参数联合压力 (`DR_STRESS`) | 备注 |
| :--- | :---: | :---: | :--- |
| 平地巡航 / 变高 / 急停 (`flat_cruise`) | `6 / 8` | `6 / 8` | 全程 0 跌倒、0 自碰；仅超高速 2.6 m/s 与急停瞬态 MAE 略超紧阈值 |
| 小陀螺 / 陀螺平移 / 战雷锁头 (`yaw_and_spin`) | **`6 / 6`** | **`6 / 6`** | 6/8/10 rad/s 锁头 RMS `0.32° ~ 1.48°` |
| 250 mm 低矮洞穴折腿钻洞 (`tunnel_250mm`) | `1 / 2` | **`2 / 2`** | DR 压力下 **0 擦顶**、0 自碰、出洞自动恢复至 `265 mm` |
| 17° 长坡攀爬 (`ramp_17deg`) | **PASS** | **PASS** | 0 跌倒、0 自碰 |
| 全向/斜向/高速/双阶自动上台阶 (`stairs`) | **`11 / 11`** | **`11 / 11`** | 含 200 mm 单阶（多云台角/2.6 m/s 高速/±22° 斜上）、RMUL 400 mm 双阶、RMUC 350 mm 双阶、250 mm 高阶 |
| 平地跳 + 270 mm 过桥跳 + 380 mm 高台跳 (`jumps`) | **`7 / 10`** | `4 / 10` | 标称平地跳 `4/4`（`flat_v1.8_h38_keep` 提升至 `21.2 cm`，0 自碰）+ 270 mm 过桥 `3/3`（最高净空 `35.8 cm`）；DR 压力下平地跳 `4/4`（`21.9 ~ 31.0 cm`，0 自碰） |
| **总计** | **`32 / 38`** | **`30 / 38`** | **无任何单点回退，实车失配域下稳定性大幅增强** |

---

## 3. 交付物清单与 SHA-256 校验 (`deliverable/`)

| 文件名 | 大小 (Bytes) | SHA-256 | 用途 |
| :--- | ---: | :--- | :--- |
| `E0_v4_r2s.pt` | `2,143,349` | `c3965c9eed458d432c11b12eaa50ba0c476affed802802c6fc1d8316a30851df` | 主平地 + 88% 随机全姿态自救双分支权重（桌面仿真/完整推理推荐） |
| `E_stair_v4_r2s.pt` | `2,953,909` | `03f79cef1d171c7dc2b1da9b12d5fde414b016defea95a39765c2e525955578d` | 全 DR 上台阶专家（标称 & 压力双 `11/11`） |
| `E_jump_v4_r2s.pt` | `8,654,709` | `22686d4c74ac8a8050a785fadbe95dad525df0b434fdd61c1e2488e210b4bd87` | 全 DR 跳跃专家（标称 `7/10`，平地跳双模式 `4/4`） |
| `e0.pt` | `736,711` | `18edb6cd01f5429e9d5273d63ae42f17dc4dc9c4f8e10580ba72421d40efd280` | 蒸馏单 MLP (`35→512→256→128→6`)，Orin NX 实车即插即用替换 |
| `e0_base.pt` | `736,845` | `4f3a5c2ff8c69c98b5cf92d2a5c12e33c2e6d5fe9e6e17f5df8657866166c797` | 蒸馏单 MLP 备份命名副本 |
| `e0_v4_r2s_symmetric.onnx` | `743,768` | `3a4ab6ff5944e3468639393c257028a3effd79663feb1bc9990ec28a38d2d1d5` | 纯矩阵镜像对称 ONNX（`opset=17`，误差 `2.29e-5`，TensorRT/ORT 就绪） |
| `E0_CALIBRATION.json` | `442` | `e3c5279fac4af3d9cf15280a7810c3f7b3f33d9bcafc192045f75e340134bd6e` | Orin NX 速度标定表（`cmd_vx=0 -> -0.0177 m/s`，与 `e0.pt` SHA-256 绑定） |
| `ORIN_EXPORT_VERIFY.json` | `1,762` | `28a743e6bfdc446b9840a084f577c2455966ce275fc90f33959f67a07cb55e96` | ONNX 数值一致性 + Gate 1 完整验证回执 |

---

## 4. 桌面可视化控制台与实车部署使用指南

### 4.1 一键启动原生 MuJoCo + Mid-360 + 战雷云台桌面控制台
双击运行 **`Run_MOD4v4_FullDR_Rescue_WASD.bat`**，或命令行执行：
```powershell
& "F:\RMPOLAR-RL\toolchains\mod4v2_newton17\Scripts\python.exe" `
  "F:\RMPOLAR-RL\MOD4V4_FULLDR_RESCUE_20261212\code\play_mod4v4_r2s_wasd.py" `
  --close-stale --course suite_rmul2027 --sensor-mode mid360_fusion `
  --weights-dir "F:\RMPOLAR-RL\MOD4V4_FULLDR_RESCUE_20261212\deliverable"
```
- **`G` 键 / `随机全姿态倒地自救 G` 按钮**：每次按下即时采样全新的随机 3D 倒地姿态，自动触发云台柔顺保护与全姿态自主起身！
- **`K` 键 / `猛撞扰动 K` 按钮**：施加随机水平与角速度冲击，实测动态抗扰与倒地自救。
- **`实车失配DR+错相` 复选框**：一键在标称 CAD 与实车失配环境（`-45 mm CoM + +2.5° IMU + 0.90x 质量 + Kp60/Kd1.2 + 100 Hz 错相 CAN + LPF 0.30 + PI SpotAnchor`）间实时切换（自检实测 3 s 静置偏移仅 **`-0.04 m`**，随机倒地自救 **`5/5`**）。
- **`W/A/S/D` 移动、`X` 小陀螺、`F` 钻洞折腿、`Space` 跳跃、`R` 复位**。

### 4.2 Orin NX 实车即插即用部署建议
1. 将 `deliverable/e0.pt`（或 `e0_v4_r2s_symmetric.onnx`）与 `deliverable/E0_CALIBRATION.json` 部署至 Orin NX 策略目录。
2. 保留 `controller.py` 中静态 `SpotAnchor`（若整机重心与 IMU 综合偏移极大，可加入微小积分项）及 400 Hz 动作 LPF（`α=0.30`）。
3. 强烈建议在实车云台控制器中同步开启**倒地云台柔顺保护逻辑**（底盘倾角 `R[2,2] < 0.72` 时切入 `±3.0 Nm` 柔顺收拢，恢复至 `R[2,2] > 0.86` 持续 0.2 s 后恢复世界系锁头）。
