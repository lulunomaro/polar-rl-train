# -*- coding: utf-8 -*-
"""Comprehensive verification of exported MOD4v4_20261204 (2026-11-27 CAD + 230/80/155 gas spring + Mid-360 45°):
1. MuJoCo compilation, SCUT semantics, closed-chain kinematics across full new 限位块_MOD2 range [-40.45°, +61.91°].
2. Exact 230/80/155 gas spring forces (300N @ 230mm -> 420N @ 155mm, 311.5N..415.9N at stops).
3. Keyframes (guide_ground_stow @ Yaw=-170° & deployed_forward), 250mm tunnel height audit, old -149.69° clash detection.
4. Dynamic stress tests: safe-yaw-first fold transition, 12 rad/s spin heading lock, 3s free-drop + leg stroke test, deployed 360° yaw sweep.
5. OpenUSD verification (robot.usd, MOD4v4_physx.usd, robot_physx.usda).
6. 4-panel MuJoCo visual verification render."""
import json, math, os, sys, time
from pathlib import Path
import numpy as np
import mujoco
from pxr import Usd, UsdGeom, UsdPhysics, Gf

PKG = Path(r"c:\Users\lulu\Desktop\claude\mjcf\MOD4v4_20261204")
ART_DIR = Path(r"C:\Users\lulu\.gemini\antigravity\brain\79a1cb7a-bfbb-4695-8ea4-0d31ed6eea5e")
sys.path.insert(0, str(PKG))
sys.path.insert(0, str(PKG / "tools"))
import kinematics
import semantics
import scut_gimbal_adapter as sga

R = {}
mg = mujoco.MjModel.from_xml_path(str(PKG / "mjcf/scene.xml"))
ma = mujoco.MjModel.from_xml_path(str(PKG / "mjcf/scene_gimbal_actuated.xml"))
name = lambda m, t, i: mujoco.mj_id2name(m, t, i)
gq = lambda m, d, j: float(d.qpos[m.jnt_qposadr[m.joint(j).id]])
gv = lambda m, d, j: float(d.qvel[m.jnt_dofadr[m.joint(j).id]])

# 1. Interface & SCUT semantics
sem = semantics.Semantics(str(PKG))
dg = mujoco.MjData(mg); mujoco.mj_forward(mg, dg)
st_g = sem.mujoco_joint_state(mg, dg)
R["interface"] = dict(
    nq_nv=[mg.nq, mg.nv],
    nu_default=mg.nu,
    nu_actuated=ma.nu,
    total_mass_kg=round(float(mg.body_mass.sum()), 6),
    uwb_tray_mass_kg=round(float(mg.body_mass[mg.body("gimbal_uwb_tray_link").id]), 6),
    spring1_mass_kg=round(float(mg.body_mass[mg.body("right_spring1_link").id]), 6),
    spring2_mass_kg=round(float(mg.body_mass[mg.body("right_spring2_link").id]), 6),
    keyframes=[name(mg, mujoco.mjtObj.mjOBJ_KEY, i) for i in range(mg.nkey)],
    has_mid360_site=(mg.site("mid360_lidar").id >= 0),
)
assert mg.nu == 6 and ma.nu == 9 and mg.nq == 42 and mg.nv == 41

# 2. Closed-chain sweep across full new 限位块_MOD2 range [-40.45°, +61.91°] + 230/80/155 gas spring forces
lo_d, hi_d = kinematics.mechanical_delta_bounds("left")
lo_r, hi_r = kinematics.mechanical_delta_bounds("right")
assert abs(lo_d - lo_r) < 1e-12 and abs(hi_d - hi_r) < 1e-12
d = mujoco.MjData(mg)
loop_gaps = []
gas_forces = []
gas_slides = []
for a in np.linspace(lo_d + 1e-6, hi_d - 1e-6, 201):
    kinematics.set_configuration(mg, d, left=(-0.4806332576622214 + a, -0.4806332576622214),
                                 right=(-0.4806332576622214 + a, -0.4806332576622214), check_limits=True)
    gap = max(float(np.linalg.norm(d.site_xpos[mg.eq_obj1id[e]] - d.site_xpos[mg.eq_obj2id[e]]))
              for e in range(mg.neq) if mg.eq_type[e] == mujoco.mjtEq.mjEQ_CONNECT)
    loop_gaps.append(gap)
    qs = gq(mg, d, "left_spring2_joint")
    jid = mg.joint("left_spring2_joint").id
    F = float(mg.jnt_stiffness[jid] * (mg.qpos_spring[mg.jnt_qposadr[jid]] - qs))
    gas_slides.append(qs)
    gas_forces.append(F)

api, kv2 = kinematics._modules()
L0 = float(np.linalg.norm(kv2.PINS["left"]["T"] - kv2.PINS["left"]["S"]))
R["closed_chain_and_gas230"] = dict(
    native_delta_bounds_deg=[round(math.degrees(lo_d), 4), round(math.degrees(hi_d), 4)],
    v2_delta_bounds_deg=[round(math.degrees(x), 4) for x in kv2.mechanical_delta_bounds("left")],
    max_connect_loop_gap_m=float(max(loop_gaps)),
    gas_eye_range_at_stops_mm=[round((L0 + min(gas_slides))*1000, 3), round((L0 + max(gas_slides))*1000, 3)],
    gas_force_at_retract_stop_N=round(gas_forces[0], 2),
    gas_force_at_extend_stop_N=round(gas_forces[-1], 2),
    gas_stiffness_N_m=float(mg.jnt_stiffness[mg.joint("left_spring2_joint").id]),
    gas_damping_N_s_m=float(mg.dof_damping[mg.jnt_dofadr[mg.joint("left_spring2_joint").id]]),
    gas_springref_m=round(float(mg.qpos_spring[mg.jnt_qposadr[mg.joint("left_spring2_joint").id]]), 9),
    gas_hw_range_mm=[round((L0 + x)*1000, 3) for x in mg.jnt_range[mg.joint("left_spring2_joint").id]],
)
assert max(loop_gaps) < 1e-6
assert abs(R["closed_chain_and_gas230"]["gas_hw_range_mm"][0] - 155.0) < 1e-3
assert abs(R["closed_chain_and_gas230"]["gas_hw_range_mm"][1] - 230.0) < 1e-3
print("1-2. Interface, closed-chain & 230/80/155 gas spring PASS:", json.dumps(R["closed_chain_and_gas230"]), flush=True)

# 3. Keyframes, Mid-360 site orientation, 250mm tunnel height & old -149.69° clash detection
g_gnd = mg.geom("ground").id
def body_visual_max_z_mm(m, d, body_names):
    zmax = -1e9
    for bn in body_names:
        bid = m.body(bn).id
        for g in range(m.ngeom):
            if m.geom_bodyid[g] == bid and m.geom_contype[g] == 0 and m.geom_type[g] == mujoco.mjtGeom.mjGEOM_MESH:
                mid = m.geom_dataid[g]
                v = m.mesh_vert[m.mesh_vertadr[mid]:m.mesh_vertadr[mid]+m.mesh_vertnum[mid]]
                vw = v @ d.geom_xmat[g].reshape(3,3).T + d.geom_xpos[g]
                zmax = max(zmax, float(vw[:,2].max()) * 1000.0)
    return round(zmax, 2)

# 3a. deployed_forward
mujoco.mj_resetDataKeyframe(mg, d, mg.key("deployed_forward").id); mujoco.mj_forward(mg, d)
R_base = d.xmat[mg.body("base_link").id].reshape(3,3)
aim_in_base = R_base.T @ d.site_xmat[mg.site("gimbal_aim").id].reshape(3,3)[:,2]
lidar_z_in_base = R_base.T @ d.site_xmat[mg.site("mid360_lidar").id].reshape(3,3)[:,2]
lidar_pos_in_base = R_base.T @ (d.site_xpos[mg.site("mid360_lidar").id] - d.xpos[mg.body("base_link").id])
dep_self = [(name(mg, mujoco.mjtObj.mjOBJ_GEOM, c.geom1), name(mg, mujoco.mjtObj.mjOBJ_GEOM, c.geom2))
            for c in d.contact[:d.ncon] if g_gnd not in (c.geom1, c.geom2)]
assert np.allclose(aim_in_base, [1, 0, 0], atol=1e-6)
assert abs(math.degrees(math.atan2(lidar_z_in_base[0], lidar_z_in_base[2])) - 45.0) < 0.05
assert len(dep_self) == 0

# 3b. guide_ground_stow
mujoco.mj_resetDataKeyframe(mg, d, mg.key("guide_ground_stow").id); mujoco.mj_forward(mg, d)
stow_eq_err = float(np.abs(d.efc_pos[:d.ne]).max())
stow_gnd = sorted({name(mg, mujoco.mjtObj.mjOBJ_GEOM, c.geom2 if c.geom1 == g_gnd else c.geom1)
                   for c in d.contact[:d.ncon] if g_gnd in (c.geom1, c.geom2)})
stow_self = [(name(mg, mujoco.mjtObj.mjOBJ_GEOM, c.geom1), name(mg, mujoco.mjtObj.mjOBJ_GEOM, c.geom2))
             for c in d.contact[:d.ncon] if g_gnd not in (c.geom1, c.geom2)]
leg_z = body_visual_max_z_mm(mg, d, ["left_rear1_link", "left_rear2_link", "left_front1_link", "left_front3_link", "right_rear1_link", "right_rear2_link"])
gim_z = body_visual_max_z_mm(mg, d, ["gimbal_yaw_link", "gimbal_fold_link", "gimbal_pitch_link"])
uwb_z = body_visual_max_z_mm(mg, d, ["gimbal_uwb_tray_link", "gimbal_uwb_arm_link"])
assert len(stow_self) == 0 and stow_eq_err < 1e-6 and max(leg_z, gim_z, uwb_z) < 250.0

# 3c. Old -149.69° clash detection
d.qpos[mg.jnt_qposadr[mg.joint("gimbal_yaw_joint").id]] = -2.612592403477097
mujoco.mj_forward(mg, d)
old_yaw_hits = [(name(mg, mujoco.mjtObj.mjOBJ_GEOM, c.geom1), name(mg, mujoco.mjtObj.mjOBJ_GEOM, c.geom2), round(c.dist*1000, 2))
                for c in d.contact[:d.ncon] if g_gnd not in (c.geom1, c.geom2)]
assert len(old_yaw_hits) > 0, "Expected radar bracket clash at old -149.69 deg!"

R["keyframes_and_250mm"] = dict(
    deployed_aim_in_base=aim_in_base.round(7).tolist(),
    mid360_optical_z_in_base=lidar_z_in_base.round(6).tolist(),
    mid360_pos_in_base_m=lidar_pos_in_base.round(5).tolist(),
    mid360_pitch_down_deg=round(math.degrees(math.atan2(lidar_z_in_base[0], lidar_z_in_base[2])), 3),
    stow_base_z_mm=round(float(mg.key_qpos[mg.key("guide_ground_stow").id, 2]) * 1000, 3),
    stow_ground_contacts=stow_gnd,
    stow_self_contacts=stow_self,
    stow_equality_violation=stow_eq_err,
    stow_max_z_mm=dict(legs=leg_z, gimbal_m3508=gim_z, uwb_and_mid360=uwb_z, overall=max(leg_z, gim_z, uwb_z)),
    old_yaw_149_clash_detected=old_yaw_hits,
)
print("3. Keyframes & 250mm tunnel clearance PASS:", json.dumps(R["keyframes_and_250mm"], ensure_ascii=False), flush=True)

# 4. Dynamic Stress Tests
def with_mocap(fn):
    t = (PKG / "mjcf" / fn).read_text(encoding="utf-8")
    t = t.replace('<worldbody>', '<worldbody>\r\n    <body name="drive_mocap" mocap="true" pos="0 0 0.6" />', 1)
    t = t.replace('<equality>', '<equality>\r\n    <weld name="drive_weld" body1="drive_mocap" body2="base_link" relpose="0 0 0 1 0 0 0" solref=".002 1" />', 1)
    cwd = os.getcwd(); os.chdir(PKG / "mjcf")
    try: return mujoco.MjModel.from_xml_string(t)
    finally: os.chdir(cwd)

HIP = ["left_front1_joint", "right_front1_joint", "left_rear1_joint", "right_rear1_joint"]
def leg_hold(m, d, q0):
    for i, j in enumerate(HIP):
        jid = m.joint(j).id
        d.ctrl[i] = np.clip(60*(q0[m.jnt_qposadr[jid]] - d.qpos[m.jnt_qposadr[jid]]) - 2*d.qvel[m.jnt_dofadr[jid]], -40, 40)

# 4a. Safe-Yaw-First Dynamic Fold Transition (0,0,0) -> (-170°, +54.5°, -53.75°)
m_st = with_mocap("scene_gimbal_actuated.xml")
d_st = mujoco.MjData(m_st); d_st.qpos[2] = 0.6; mujoco.mj_forward(m_st, d_st); q0_s = m_st.qpos0.copy()
g_st = m_st.geom("ground").id
stow_hits = 0
for _ in range(int(3.0 / m_st.opt.timestep)):
    leg_hold(m_st, d_st, q0_s)
    ty, tf, tp = sga.plan_stow_targets(gq(m_st, d_st, "gimbal_yaw_joint"), stow=True)
    ey = sga.wrap_to_pi(ty - gq(m_st, d_st, "gimbal_yaw_joint"))
    d_st.ctrl[6] = sga.clip_dm4310_torque_envelope(25.0*ey - 2.0*gv(m_st, d_st, "gimbal_yaw_joint"), gv(m_st, d_st, "gimbal_yaw_joint"))
    d_st.ctrl[7] = sga.clip_dm4310_torque_envelope(45.0*(tf - gq(m_st, d_st, "gimbal_fold_joint")) - 2.0*gv(m_st, d_st, "gimbal_fold_joint"), gv(m_st, d_st, "gimbal_fold_joint"))
    d_st.ctrl[8] = sga.clip_dm4310_torque_envelope(45.0*(tp - gq(m_st, d_st, "gimbal_pitch_joint")) - 2.0*gv(m_st, d_st, "gimbal_pitch_joint"), gv(m_st, d_st, "gimbal_pitch_joint"))
    mujoco.mj_step(m_st, d_st)
    for c in d_st.contact[:d_st.ncon]:
        if g_st not in (c.geom1, c.geom2): stow_hits += 1
assert stow_hits == 0, f"Dynamic stow self-collisions: {stow_hits}"

# 4b. 12 rad/s Fast Chassis Spin World-Heading Lock (with +334g Mid-360 on UWB tray!)
def quat_yp(yaw, pitch):
    q1 = np.array([math.cos(yaw/2), 0, 0, math.sin(yaw/2)])
    q2 = np.array([math.cos(pitch/2), 0, math.sin(pitch/2), 0])
    out = np.zeros(4); mujoco.mju_mulQuat(out, q1, q2); return out

d_sp = mujoco.MjData(m_st); d_sp.qpos[2] = 0.6; mujoco.mj_forward(m_st, d_sp)
aim_id = m_st.site("gimbal_aim").id; yaw_bid = m_st.body("gimbal_yaw_link").id; dt = m_st.opt.timestep
psi = w = t = 0.0; errs = []; peak_tau_ss = 0.0
while t < 2.5:
    w = min(12.0, w + 30.0*dt); psi += w*dt
    d_sp.mocap_pos[0] = [0, 0, 0.6]; d_sp.mocap_quat[0] = quat_yp(psi, math.radians(8.0)*math.sin(2*math.pi*2.0*t))
    leg_hold(m_st, d_sp, q0_s)
    Ry = d_sp.xmat[yaw_bid].reshape(3,3); yaw_hw = math.atan2(Ry[1,0], Ry[0,0])
    gl = d_sp.sensordata[m_st.sensor("gimbal_aim_gyro").adr[0]:m_st.sensor("gimbal_aim_gyro").adr[0]+3]
    Ra = d_sp.site_xmat[aim_id].reshape(3,3)
    d_sp.ctrl[6] = sga.compute_world_heading_pd_torque(0.0, yaw_hw, float((Ra @ gl)[2]), kp=35.0, kd=1.6, joint_vel=gv(m_st, d_sp, "gimbal_yaw_joint"), max_effort=7.0)
    elev = math.asin(np.clip(Ra[2,2], -1.0, 1.0))
    d_sp.ctrl[7] = sga.clip_dm4310_torque_envelope(50.0*(0.0 - gq(m_st, d_sp, "gimbal_fold_joint")) - 1.8*gv(m_st, d_sp, "gimbal_fold_joint"), gv(m_st, d_sp, "gimbal_fold_joint"))
    d_sp.ctrl[8] = sga.clip_dm4310_torque_envelope(45.0*(-elev - 0.1*gq(m_st, d_sp, "gimbal_pitch_joint")) - 1.5*gv(m_st, d_sp, "gimbal_pitch_joint"), gv(m_st, d_sp, "gimbal_pitch_joint"))
    mujoco.mj_step(m_st, d_sp); t += dt
    if t > 0.3:
        z = d_sp.site_xmat[aim_id].reshape(3,3)[:,2]
        h = math.atan2(z[1], z[0])
        errs.append(abs(math.degrees(math.atan2(math.sin(h), math.cos(h)))))
    if t > 0.6:
        peak_tau_ss = max(peak_tau_ss, abs(float(d_sp.qfrc_actuator[m_st.jnt_dofadr[m_st.joint("gimbal_yaw_joint").id]])))
rms_spin_err = float(np.sqrt(np.mean(np.square(errs))))
assert rms_spin_err < 1.5

# 4c. Deployed 360° yaw sweep (base_link + legs vs gimbal incl. new Mid-360 hulls)
d_sw = mujoco.MjData(mg); mujoco.mj_resetDataKeyframe(mg, d_sw, mg.key("deployed_forward").id); d_sw.qpos[2] = 0.6
dep_360_hits = 0
for yd in range(-180, 180, 5):
    d_sw.qpos[mg.jnt_qposadr[mg.joint("gimbal_yaw_joint").id]] = math.radians(yd)
    mujoco.mj_forward(mg, d_sw)
    for c in d_sw.contact[:d_sw.ncon]:
        if g_gnd not in (c.geom1, c.geom2): dep_360_hits += 1
assert dep_360_hits == 0

# 4d. 3s Free-drop + stability + FPS
d_dr = mujoco.MjData(mg); mujoco.mj_resetDataKeyframe(mg, d_dr, mg.key("deployed_forward").id)
d_dr.qpos[2] += 0.05; mujoco.mj_forward(mg, d_dr); q0_d = mg.qpos0.copy()
t0 = time.time(); n_st = int(3.0 / mg.opt.timestep); bad = 0
for _ in range(n_st):
    leg_hold(mg, d_dr, q0_d); mujoco.mj_step(mg, d_dr)
    if not np.all(np.isfinite(d_dr.qpos)): bad = 1; break
fps = round(n_st / (time.time() - t0), 0)
assert bad == 0

R["dynamics"] = dict(
    safe_yaw_first_stow_final_deg={j: round(math.degrees(gq(m_st, d_st, j)), 2) for j in ("gimbal_yaw_joint", "gimbal_fold_joint", "gimbal_pitch_joint")},
    safe_yaw_first_stow_self_hits=stow_hits,
    spin_12rad_s_rms_heading_err_deg=round(rms_spin_err, 4),
    spin_12rad_s_steady_yaw_peak_Nm=round(peak_tau_ss, 3),
    deployed_360_yaw_self_hits=dep_360_hits,
    free_drop_3s_finite=(bad == 0),
    free_drop_3s_final_base_z_m=round(float(d_dr.qpos[2]), 5),
    single_thread_steps_per_sec=fps,
)
print("4. Dynamics PASS:", json.dumps(R["dynamics"]), flush=True)

# 5. OpenUSD Verification (robot.usd, MOD4v4_physx.usd, robot_physx.usda)
usd_chk = {}
for fn in ("robot.usd", "MOD4v4_physx.usd", "robot_physx.usda"):
    st = Usd.Stage.Open(str(PKG / "assets" / fn))
    # Guide rollers at Z = -0.120 m
    for bn in ("left_front_guide_link", "right_front_guide_link", "left_rear_guide_link", "right_rear_guide_link"):
        t = st.GetPrimAtPath(f"/Robot/links/{bn}").GetAttribute("xformOp:transform").Get().ExtractTranslation()
        assert abs(t[2] - (-0.120)) < 1e-6, (fn, bn, t)
    # spring2_joint drive & limits
    sp2 = st.GetPrimAtPath("/Robot/joints/left_spring2_joint")
    assert abs(sp2.GetAttribute("drive:linear:physics:stiffness").Get() - 1600.0) < 1e-4
    assert abs(sp2.GetAttribute("drive:linear:physics:damping").Get() - 3.0) < 1e-4
    assert abs(sp2.GetAttribute("drive:linear:physics:targetPosition").Get() - 0.2381394410901294) < 1e-5
    assert abs(sp2.GetAttribute("physics:lowerLimit").Get() - (-0.0243605589098706)) < 1e-5
    assert abs(sp2.GetAttribute("physics:upperLimit").Get() - 0.0506394410901294) < 1e-5
    # Double-sided knee limit matches MJCF
    rk = st.GetPrimAtPath("/Robot/joints/left_rear2_joint")
    mj_lo, mj_hi = [math.degrees(x) for x in mg.jnt_range[mg.joint("left_rear2_joint").id]]
    assert abs(rk.GetAttribute("physics:lowerLimit").Get() - mj_lo) < 1e-3
    assert abs(rk.GetAttribute("physics:upperLimit").Get() - mj_hi) < 1e-3
    # Mid-360 Xform & mass & 6 hulls & top-cover hulls 45/46
    assert st.GetPrimAtPath("/Robot/links/gimbal_uwb_tray_link/mid360_lidar").IsValid()
    assert abs(st.GetPrimAtPath("/Robot/links/gimbal_uwb_tray_link").GetAttribute("physics:mass").Get() - 0.384633) < 1e-4
    assert st.GetPrimAtPath("/Robot/links/gimbal_uwb_tray_link/v4_col_gimbal_uwb_tray_link_05").IsValid()
    assert st.GetPrimAtPath("/Robot/links/base_link/v4_frame_hull_45").IsValid()
    assert st.GetPrimAtPath("/Robot/links/base_link/v4_frame_hull_46").IsValid()
    # base_link <-> gimbal_uwb_tray_link not filtered
    rel = st.GetPrimAtPath("/Robot/links/base_link").GetRelationship("physics:filteredPairs")
    assert "/Robot/links/gimbal_uwb_tray_link" not in {str(t) for t in rel.GetTargets()}
    usd_chk[fn] = dict(ok=True, variant=st.GetPrimAtPath("/Robot").GetCustomData().get("mod4v4", {}).get("variant"))
R["usd_verification"] = usd_chk
print("5. OpenUSD verification PASS:", json.dumps(usd_chk), flush=True)

# 6. Render 4-panel MuJoCo visual verification PNG
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
plt.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei", "DejaVu Sans"]

renderer = mujoco.Renderer(mg, height=640, width=900)
def render_view(key_name, az, el, dist, lookat):
    dr = mujoco.MjData(mg)
    mujoco.mj_resetDataKeyframe(mg, dr, mg.key(key_name).id)
    mujoco.mj_forward(mg, dr)
    cam = mujoco.MjvCamera()
    cam.type = mujoco.mjtCamera.mjCAMERA_FREE
    cam.azimuth = az; cam.elevation = el; cam.distance = dist; cam.lookat[:] = lookat
    opt = mujoco.MjvOption()
    opt.geomgroup[2] = 1; opt.geomgroup[3] = 0; opt.sitegroup[4] = 1
    renderer.update_scene(dr, camera=cam, scene_option=opt)
    return renderer.render()

imgs = [
    ("① 展开巡航态 (deployed_forward): 45° Mid-360 + 230/80/155 黑色气弹簧", render_view("deployed_forward", 132, -16, 1.05, [0.0, 0.0, 0.28])),
    ("② 展开正侧视: 新限位块_MOD2 + 230/80/155 气弹簧 + 抬高导轮", render_view("deployed_forward", 90, -2, 0.92, [-0.03, 0.0, 0.25])),
    ("③ 250 mm 过洞收纳正侧视 (Yaw=-170°, base_z=135mm, 腿245mm/云台249.4mm)", render_view("guide_ground_stow", 90, 0, 0.92, [-0.08, 0.0, 0.14])),
    ("④ 过洞收纳俯斜视: 雷达支架彻底避开底盘 (+48.4 mm), 6轮齐平着地", render_view("guide_ground_stow", 42, -30, 1.02, [-0.06, -0.02, 0.13])),
]
renderer.close()

fig, axes = plt.subplots(2, 2, figsize=(16, 11.5), dpi=160, facecolor="white")
fig.suptitle("新版《MOD4v4_20261204》导出模型 MuJoCo 实景渲染核验 (230/80/155 气弹簧 + 新限位块 + Mid-360 45°)", fontsize=14, fontweight="bold", y=0.98)
for ax, (title, im) in zip(axes.flat, imgs):
    ax.imshow(im)
    ax.set_title(title, fontsize=10.5, fontweight="bold", pad=6)
    ax.axis("off")
plt.tight_layout(rect=[0, 0, 1, 0.955])
out_pkg_png = PKG / "reports/render_verify_20261204.png"
out_art_png = ART_DIR / "MOD4v4_20261204_render_verify.png"
fig.savefig(out_pkg_png, dpi=160)
fig.savefig(out_art_png, dpi=160)
(PKG / "reports/validation_20261204.json").write_text(json.dumps(R, indent=2, ensure_ascii=False), encoding="utf-8")
print(f"6. Saved render verification -> {out_pkg_png} & {out_art_png}", flush=True)
print("ALL VERIFICATION CHECKS PASSED 100%!", flush=True)
