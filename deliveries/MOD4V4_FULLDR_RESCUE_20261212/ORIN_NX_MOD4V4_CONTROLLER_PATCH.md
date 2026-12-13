# Orin NX 实车 `controller.py` / `control_math.py` 适配补丁清单（MOD4v4 带云台版）

> **背景**：红队子代理 #1 对 `MOD4V3_REAL2SIM_FEEDBACK_20261207/runtime_ref/{controller.py, control_math.py}` 的源码审计发现，旧版无云台实车运行时代码存在 **4 处硬编码冲突**，若不更新将直接阻断 MOD4v4 高站姿、250 mm 钻洞、正常刚度站立与全姿态倒地自救。

---

## 1. 恢复正常实车刚度与 400 Hz LPF（修复 BUG-06）
旧版 `controller.py:435-442` 仍硬编码 Run #2 临时救火增益（`Kp=45, Kd=2.8` + 50 Hz LPF `0.45`），导致 0.6–0.9 Hz 慢摇：
```python
# 改为 MOD4v4 实车标称增益（已通过 4 回路模态 LQR 对齐验收）
LEG_KP = 60.0
LEG_KD = 1.2          # 或 1.4~2.0 均可，全频段增益裕度 > +6 dB
ACTION_LPF_400HZ = 0.30
USE_50HZ_LPF = False
```

## 2. 更新 MOD4v4 机械限位块范围与遥操作站高（修复 BUG-07a）
旧版 `control_math.py:15` 与 `controller.py:640, 727` 使用 MOD4v3 限位，会截断 MOD4v4 的 `0.42 m` 高姿与 `0.135 m` 钻洞收腿：
```python
# control_math.py
DELTA_MIN_RAD = 0.552946    # 原 0.1727 -> MOD4v4 限位块_MOD2 下止点
DELTA_MAX_RAD = 2.339433    # 原 1.7509 -> MOD4v4 限位块_MOD2 上止点（支持 135 mm 钻洞！）

# controller.py
ARM_DELTA_GUARD = (0.45, 2.40)   # 原 (0.05, 1.92)
TELEOP_H_MIN = 0.135             # 允许 F 键 250 mm 钻洞收腿
TELEOP_H_MAX = 0.420             # 原 0.350 -> 支持 420 mm 高姿巡航/越障
```

## 3. 接入倒地云台安全收拢保护与受控全姿态自救使能（修复 BUG-07b & Mid-360 防护）
旧版 `controller.py:563` 在 `tilt > 63°` 时 0 ms 断电，且 lines `690-699` 强制钳位左右腿差，屏蔽了 3D 倒地自救；同时倒地时云台若不保护会砸毁 Mid-360：
1. **当使能 `RESCUE_ARMED = True` 且使用 `e0_v4_r2s_symmetric.onnx` 时**：
   - 将 `tilt > 63°` 立即断电改为仅在电机过温/过流/CAN 掉线/急停拍下时断电，倾倒时自动切入 `FALLEN_RESCUE` 状态（放开 `|d_l-d_r|` 与 `|m_l-m_r|` 腿差钳位，允许左右非对称翻身）。
   - **同步开启 CAD 标定零剪夹云台倒地保护（`fallen_protect`）**：
     - 当底盘 `R[2,2] < 0.72` 进入保护：立即令 **`fold = +20.0° (+0.3491 rad)`**、**`pitch = -28.0° (-0.4887 rad)`**（100 mm 全向安全间隙，绝不伸直顶地！），yaw **始终锁定距离当前角度最近的居中安全口袋（`-128°` 或 `+52°`，最大转角 `<= 90°`，禁止途中按 `gx` 做 180° 翻转扫腿！）**，三轴限幅 **`±3.5 Nm`**。
     - 退出保护要求：**`R[2,2] > 0.88`** 且 **`max(|dq_r|) < 1.15 rad`** 连续 10 帧（0.20 s，兼容 `0.86 rad` 过洞蹲姿且阻断 `1.50~3.14 rad` 过顶腿误退出；低矮天花板下当 `R[2,2] > 0.65` 时隧道 `+54.5°` 收拢优先于 `+20°` 倒地收拢！）。

## 4. 解除 `SpotAnchor` 偏心学习死锁（修复 BUG-05）
旧版 `controller.py:363-365` 在 `|obs_pitch| >= 2.0°` 或 `max(|qd_w|) >= 2.4 rad/s` 时停止更新 `learned_pitch_rad`，正好在大重心偏心时锁死：
- 放宽至 `|obs_pitch| < 7.5°` 且 `abs(mean_qdw) < 3.0 rad/s` 且非倒地/非遥控输入时允许慢速自适应学习（限幅 `±3.5°`），并在自救起身后的前 0.50 s 清零 `SpotAnchor` 位置积分防积分风靡。

## 5. 推荐实车推理选择
- **全功能首选（站立 + 巡航 + 陀螺 + 钻洞 + 全姿态 3D 倒地自救）**：直接部署 **`deliverable/e0_v4_r2s_symmetric.onnx`**（内含 `upright_gate` 与 0 损失精确拷贝的自救分支，OR/TRT 推理 `< 0.15 ms`）。
- **旧版 `SymmetricE0` PyTorch 兼容回退（仅直立/巡航/陀螺/钻洞）**：加载 **`deliverable/e0.pt`** + **`deliverable/e0_base.pt`**（严格 `35→256→128→64→6` 架构，相同 SHA-256）+ **`deliverable/E0_CALIBRATION.json`**（完整 `speeds/heights/raw_demands/raw_demands_reverse` schema）。
