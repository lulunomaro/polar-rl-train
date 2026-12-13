# MOD4v4 带云台版 · 全量华南虎 DR + 4-Loop 实车防抖 + 零损 ONNX 随机倒地自救 交付包 (`MOD4V4_FULLDR_RESCUE_20261212`, v2 红队加固版)

面向 RoboMaster 折叠云台轮足机器人 **`MOD4v4_20261204_HW300N80`**（22.5914 kg 整机 + 3-DOF DM-J4310-2EC 折叠云台 `[yaw, fold, pitch]` ±7.0 Nm + 45° Livox Mid-360 + 300 N 气弹簧 + 8 抬升导向轮）的全栈 2Real 升级与 4 路红队交叉审计加固交付。

---

## 1. 本次红队修复与核心技术升级 (`2026-12-14 v2`)

### 1.1 物理保真与 Warp GPU 零作弊修复（Wave A1）
1. **消除 Warp GPU 并发竞态与错相周期截断**：拆分无竞态的 `mod4v4_r2s_update_exec_act` 前置核函数，并将 `slot` 模运算由 `remainder(9)` 修为 `remainder(36) = lcm(4, 9)`，彻底还原实车 4 相位 `100 Hz` 错相 CAN。
2. **恢复 GPU 碰撞代理与真实导轮摩擦**：在全部 3 个 GPU 训练环境中恢复 6 处腿部碰撞代理（`rear1` / `front1` / `rear2` 胫骨胶囊），将 8 个导向轮摩擦由虚假 `0.08` 恢复至全网格真实 **`0.90`**（DR 范围 `[0.45, 1.10]`）。
3. **CAD 标定 20° 最近口袋安全收头保护**：摒弃旧 `-170°/+54.5°` 倒地收头，升级为 **`fold=+20.0°, pitch=-28.0°, ±3.5 Nm`** 并**锁定最近居中安全口袋（`-128°` 或 `+52°`，转角 `<= 90°`，杜绝途中 180° 翻转扫腿）**；Gate 3-50 零自碰率由 **`0% → 68.0%`**，中位 10 ms 雷达压地力由 **`970 N → 0.0 N`**。

### 1.2 4-Loop 模态 LQR 雅可比对齐（Wave B1）与零自碰自救（Wave B2）
- 移植并升级 6×24 模态 LQR 对齐（`code/align_e0_v4_4loop.py`）：仅削弱 13.8 Hz 垂向弹跳模态 `P_vt @ J_leg_qd @ P_vt`，完整保留前后摆腿阻尼 `l_sw` 与 `cmd_vx` 轮子前馈，使 Teacher Loop-4 `SpotAnchor` 8/8 频响幅值裕度**由 `-5.85 dB` 全部转正至 `+0.97~+8.67 dB`**，`09_com+45` 力矩抖动由 `14.59 → 4.79 Nm`，Run #2 `R1_60_12` 交接 **`4/4 PASS`**，单轴 `-45 mm CoM` 稳态漂移压至 **`+0.0025 m/s`**。
- 结合双分支 `SymmetricE0V4R2S`（`upright_gate` 隧道 `g_leg` 展宽至 `1.25~1.45 rad`，隧道全程 `0` 误触发）：200 局随机全姿态倒地自救达 **`92.0%`**（实车 2 kHz DR 100 局 **`92.0%`**），`+43°` 对角死区 **`100% (10/10)`**，起身交接 **0 次二次摔倒**。

### 1.3 操作逻辑与多专家路由全面加固（Wave A2 + 复审补丁）
- 新建统一加固运行时 `code/mod4v4_r2s_runtime.py`：修复隧道内按 `Space`/`F` 撞顶（`E10/E11/E12/D17` 撞顶 `4,227 → 0`）、空中按 `F`（`D18`）、倒车出洞卡顶（`E08` 对称 `±0.62 m` 净空前瞻）、出洞 `X` 静默起旋（`E09/E17`）、`fallen_protect` 过洞蹲姿死锁（`E06`）与退出死锁（`P1-7`）、`SpotAnchor` 串入上台阶（`C38`）、跟随模式 `A/D` 转向（`A18`）、背向取消跳（`D27`）、`fire_dist` 近距减速（`D24`），以及桌面控制台严格 50 Hz `poll_keys()` 与 `K`(俯仰下) / `B`(猛撞扰动) 按键解绑。
- 全套 362 局实景 Fuzz 通过率由 **`70.4% → 76.0%`**（含 ONNX 总计 **`287/376 = 76.3%`**），其中隧道对抗组达 **`18/22 Nom / 19/22 DR-`**（0 摔倒）。

### 1.4 零自救损失 Orin NX 门控 ONNX 与全 DR 上台阶/跳跃升级（Wave C & D）
- **`deliverable/e0_v4_r2s_symmetric.onnx`（`GatedOrinE0V4`，`opset=17`）**：共享 3 轮全 DR DAgger 直立网络 + **位精确拷贝** `rescue_mlp`/`rescue_skip` + 纯 ONNX `upright_gate`，彻底根除旧版单 MLP 蒸馏崩溃（倒地误差 `12.0 → 1.14e-5`，**实车 100 局自救 `90.0%`**，**Gate 3-50 `45/50 = 90.0%`**，起身交接 **`105/108 = 97.2%`**）。
- **`deliverable/e0.pt` & `deliverable/e0_base.pt`**：严格 `35→256→128→64→6` legacy `SymmetricE0` 兼容架构、字节级相同 SHA-256，与 `E0_CALIBRATION.json` 联合实测 `SymmetricE0().load_e0().load_calibration()` 一次通过；DR 全网格验收由 **`5/17 → 14/17`**（0 摔倒 0 自碰），2,048 并发抗推 **`96.9%`**，标称 `stow_f` 滑行 **`0.118 m`**（原 `+5.0 m` 撞墙）。
- **`deliverable/E_stair_v4_r2s.pt`**：远端 4090 4,096 并发全 DR 重训，2,048 并发成功率 **`93.0%`**（`step20 99.0%`），严格零自碰全网格 **Nom `10/11` / DR `10/11`**（原始双 **`11/11`**），云台碰触下降 **15.1%**。
- **`deliverable/E_jump_v4_r2s.pt`**：接入 `fire_dist` + `body_tall` 预蹲并重训，`plat380` 跃起高度提升 `+5.5 cm` 至 **`37.9 cm Nom / 39.6 cm DR`**，标称平地跳 `4/4`、过桥 `2/3` 零自碰。

---

## 2. 交付物清单与 SHA-256 校验 (`deliverable/`)

| 文件名 | 大小 (Bytes) | SHA-256 | 用途与部署建议 |
| :--- | ---: | :--- | :--- |
| `E0_v4_r2s.pt` | `2,142,041` | `828e9170122ae9532c2f9ab03e6985a2769f0c3d78f3368dddcff6454fd71f28` | 主平地（4-Loop 静音）+ 92% 全姿态自救双分支权重（桌面仿真推荐） |
| `e0_v4_r2s_symmetric.onnx` | `965,450` | `606f4105e5039c15fcc21dbf3307c2b578c29302206119a5cd7c20021e4bac88` | **Orin NX 全功能部署首选**（`GatedOrinE0V4`，0 损失自救 `90.0%`，`opset=17`） |
| `e0.pt` | `206,462` | `15726dfc0ea73c9b1b891ed5b4c45eb0097193013eaee42eedd75434e24545da` | legacy `SymmetricE0` (`256-128-64`) 直立/巡航/陀螺/钻洞兼容权重 |
| `e0_base.pt` | `206,462` | `15726dfc0ea73c9b1b891ed5b4c45eb0097193013eaee42eedd75434e24545da` | 与 `e0.pt` 字节一致的 SHA-256 绑定基线副本 |
| `E0_CALIBRATION.json` | `1,306` | `2ba7c64a536059e71a909b185e513e2d060714c5d78c1e72829194f56e6531c0` | `SymmetricE0.load_calibration()` 全字段兼容标定表 |
| `E_stair_v4_r2s.pt` | `2,954,103` | `ce1122b5b6e309cc22164168c62a720d1e837afc2daffc9047ac0937507e9561` | 全 DR 抗云台碰触上台阶专家（严格零自碰双 `10/11`，原始双 `11/11`） |
| `E_jump_v4_r2s.pt` | `8,656,576` | `5ed150e999c921d24bb9f503f17776972ca6078a6615c0b92e8a265ad5c322d2` | 全 DR `fire_dist` 跳跃专家（最高跃起 `37.9~39.6 cm`） |
| `ORIN_EXPORT_VERIFY.json` | `3,106` | `5af244bda0e215d6ea10daf18898c0d2a4b47bee7eb34d9c1e7c65d42d7ea15e` | Wave D 完整闭环导出验证回执（含诚实 Gate 1/2/2B/2C/`stow_f` 记录） |

---

## 3. 完整红队复审报告与实车适配补丁
- **红队修复后 4 路独立复审总报告**：`reports/REDTEAM_POSTFIX_CROSS_AUDIT_20261214.md`（诚实记录全部已修复项与残余物理限制，如 22.59 kg 380 mm 高台极限、仰翻需机械防滚弓、静态尾立死区等）
- **Orin NX `controller.py` / `control_math.py` 必打适配补丁**：`ORIN_NX_MOD4V4_CONTROLLER_PATCH.md`

---

## 4. 一键启动桌面交互控制台
双击 **`Run_MOD4v4_FullDR_Rescue_WASD.bat`** 或命令行运行：
```powershell
& "F:\RMPOLAR-RL\toolchains\mod4v2_newton17\Scripts\python.exe" `
  "F:\RMPOLAR-RL\MOD4V4_FULLDR_RESCUE_20261212\code\play_mod4v4_r2s_wasd.py" `
  --close-stale --course suite_rmul2027 --sensor-mode mid360_fusion `
  --weights-dir "F:\RMPOLAR-RL\MOD4V4_FULLDR_RESCUE_20261212\deliverable"
```
- **`W/A/S/D`** 移动、**`X`** 小陀螺、**`F`** 钻洞折腿（低矮顶棚/腾空自动互锁）、**`Space`** 跳跃、**`I/K`** 云台俯仰、**`G`** 真随机全姿态倒地自救、**`B`** 猛撞扰动、**`R`** 复位、**`实车失配DR+错相`** 一键切换真实 400 Hz 错相实车失配环境。
