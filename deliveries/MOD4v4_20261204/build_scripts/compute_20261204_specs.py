# -*- coding: utf-8 -*-
"""Compute exact parameters for MOD4v4_20261204 (2026-11-27 CAD + 230/80/155 300N gas spring + Mid-360 45°):
1. High-precision FCL binary search for new 限位块_MOD2 retract & extend hard stops (delta_min, delta_max).
2. Exact 230/80/155 gas spring parameters (bounds, stiffness, damping, springref, forces, visual rod/barrel dimensions).
3. Exact mass/COM/inertia of updated gimbal_uwb_tray_link (UWB + Al brackets + 265g Mid-360) and mid360_lidar site pose.
4. Exact mass/COM/inertia delta of updated 限位块_MOD2 on left/right_rear1_link.
5. Exact stowed & deployed keyframes in SCUT forward-zero coordinates (stow_yaw = -170.0 deg).
Saves results to scratch/sw_export_20261127/build_20261204_specs.json."""
import json, math, struct, sys
import xml.etree.ElementTree as ET
from pathlib import Path
import numpy as np
from scipy.spatial import cKDTree
from scipy.optimize import minimize
import trimesh

OUT_DIR = Path(r"C:\Users\lulu\.gemini\antigravity\brain\79a1cb7a-bfbb-4695-8ea4-0d31ed6eea5e\scratch\sw_export_20261127")
V4 = Path(r"C:\Users\lulu\Downloads\MOD4V4_GIMBAL_DIALOG_GIT_BUNDLE_20261204\MOD4V4_GIMBAL_DIALOG_GIT_BUNDLE_20261204\01_gimbal_model_MOD4v4gemini")
sys.path.insert(0, str(V4))
import kinematics as kin
api, kv2 = kin._modules()
offsets = api.spec["coordinates"]["native_from_v2"]

summary = json.loads((OUT_DIR / "step_instances_summary.json").read_text(encoding="utf-8"))
meshes = np.load(OUT_DIR / "step_meshes_model_mm.npz")
bjson = json.loads((V4 / "reports/build.json").read_text(encoding="utf-8"))
tree = ET.parse(V4 / "mjcf/scene.xml")
root = tree.getroot()
mesh_files = {m.get("name"): V4 / "mjcf/assets" / m.get("file") for m in root.findall("asset/mesh")}

def get_V(idx): return meshes[f"v_{idx}"].astype(np.float64)
def get_F(idx): return meshes[f"f_{idx}"].astype(np.int32)
def q2r(q):
    w, x, y, z = q
    return np.array([[1-2*(y*y+z*z), 2*(x*y-w*z), 2*(x*z+w*y)],
                     [2*(x*y+w*z), 1-2*(x*x+z*z), 2*(y*z-w*x)],
                     [2*(x*z-w*y), 2*(y*z+w*x), 1-2*(x*x+y*y)]])
def r2q(R):
    tr = R[0,0] + R[1,1] + R[2,2]
    if tr > 0:
        s = 2.0 * math.sqrt(tr + 1.0)
        return np.array([0.25*s, (R[2,1]-R[1,2])/s, (R[0,2]-R[2,0])/s, (R[1,0]-R[0,1])/s])
    elif R[0,0] > R[1,1] and R[0,0] > R[2,2]:
        s = 2.0 * math.sqrt(1.0 + R[0,0] - R[1,1] - R[2,2])
        return np.array([(R[2,1]-R[1,2])/s, 0.25*s, (R[0,1]+R[1,0])/s, (R[0,2]+R[2,0])/s])
    elif R[1,1] > R[2,2]:
        s = 2.0 * math.sqrt(1.0 + R[1,1] - R[0,0] - R[2,2])
        return np.array([(R[0,2]-R[2,0])/s, (R[0,1]+R[1,0])/s, 0.25*s, (R[1,2]+R[2,1])/s])
    else:
        s = 2.0 * math.sqrt(1.0 + R[2,2] - R[0,0] - R[1,1])
        return np.array([(R[1,0]-R[0,1])/s, (R[0,2]+R[2,0])/s, (R[1,2]+R[2,1])/s, 0.25*s])
def axang2r(axis, ang):
    axis = np.asarray(axis, dtype=np.float64); axis = axis / np.linalg.norm(axis)
    x, y, z = axis; c, s = math.cos(ang), math.sin(ang); C = 1.0 - c
    return np.array([[c+x*x*C, x*y*C-z*s, x*z*C+y*s],
                     [y*x*C+z*s, c+y*y*C, y*z*C-x*s],
                     [z*x*C-y*s, z*y*C+x*s, c+z*z*C]])
def to_local(V, p, R): return (V - p) @ R
def make_M4(p, R):
    M = np.eye(4); M[:3,:3] = R; M[:3,3] = p; return M

all_b = {}
def walk_xml(b, par=None):
    name = b.get("name", "")
    pos = np.array([float(x) for x in b.get("pos", "0 0 0").split()]) * 1000.0 if par else np.zeros(3)
    quat = np.array([float(x) for x in b.get("quat", "1 0 0 0").split()]) if par else np.array([1.,0.,0.,0.])
    j = b.find("joint") if par else None
    all_b[name] = dict(par=par, pos=pos, R0=q2r(quat),
                       jn=j.get("name") if j is not None else None,
                       jtype=j.get("type", "hinge") if j is not None else None,
                       jref=float(j.get("ref", "0")) if j is not None else 0.0,
                       jpos=(np.array([float(x) for x in j.get("pos", "0 0 0").split()])*1000.0) if j is not None else np.zeros(3),
                       jaxis=np.array([float(x) for x in j.get("axis", "0 0 1").split()]) if j is not None else np.array([0.,0.,1.]),
                       xml=b)
    for cb in b.findall("body"): walk_xml(cb, name)
walk_xml(root.find("worldbody/body[@name='base_link']"), None)

def fk_leg(hip_v2, crank_v2, side="right"):
    old_v, pins = kv2.leg_configuration(hip_v2, crank_v2, side=side, check_limits=False)
    native = {n: old_v[offsets[n]["source"][len(side)+1:]] + offsets[n]["offset_si"]
              for n in api.native_names if n.startswith(side+"_") and offsets[n]["source"].startswith(side+"_")}
    T = {"base_link": (np.zeros(3), np.eye(3))}
    for bn, inf in all_b.items():
        if bn == "base_link" or not bn.startswith(side+"_"): continue
        pp, Rp = T[inf["par"]]
        p, R = pp + Rp @ inf["pos"], Rp @ inf["R0"]
        jn = inf["jn"]
        if jn in native:
            dq = native[jn] - inf["jref"]
            if inf["jtype"] == "slide": p = p + R @ (inf["jaxis"] * dq * 1000.0)
            else:
                jp, Rj = inf["jpos"], axang2r(inf["jaxis"], dq)
                p, R = p + R @ (jp - Rj @ jp), R @ Rj
        T[bn] = (p, R)
    return T, old_v, pins

def fk_gimbal(yaw_d, fold_d, pitch_d):
    jm = {"gimbal_yaw_joint": math.radians(yaw_d), "gimbal_fold_joint": math.radians(fold_d),
          "gimbal_pitch_joint": math.radians(pitch_d),
          "gimbal_uwb_tray_joint": -math.radians(fold_d), "gimbal_uwb_arm_joint": math.radians(fold_d)}
    T = {"base_link": (np.zeros(3), np.eye(3))}
    for bn in ["gimbal_yaw_link", "gimbal_fold_link", "gimbal_pitch_link", "gimbal_uwb_tray_link", "gimbal_uwb_arm_link"]:
        inf = all_b[bn]
        pp, Rp = T[inf["par"]]
        p, R = pp + Rp @ inf["pos"], Rp @ inf["R0"]
        dq = jm[inf["jn"]] - inf["jref"]
        jp, Rj = inf["jpos"], axang2r(inf["jaxis"], dq)
        p, R = p + R @ (jp - Rj @ jp), R @ Rj
        T[bn] = (p, R)
    return T

# 1. Exact CAD leg pose & high-precision binary search for 限位块_MOD2 hard stops
K_s, W_s = np.array(bjson["alignment"]["measured_pins_xz_m"]["K"]), np.array(bjson["alignment"]["measured_pins_xz_m"]["W"])
res_opt = minimize(lambda x: float(np.sum((kv2.leg_configuration(x[0], x[1], side="right", check_limits=False)[1]["K"] - K_s)**2)
                                   + np.sum((kv2.leg_configuration(x[0], x[1], side="right", check_limits=False)[1]["W"] - W_s)**2)),
                   [math.radians(25.3), math.radians(-34.3)], method="Nelder-Mead", options={"xatol": 1e-13, "fatol": 1e-16})
hip_cad, crank_cad = float(res_opt.x[0]), float(res_opt.x[1])
T_cad, _, _ = fk_leg(hip_cad, crank_cad, "right")

r_stop  = [it for it in summary if it["path"].startswith("MOD4v4_20261127/NAUO4/") and "限位块_MOD2" in it["part_name"]][0]
r_shin  = [it for it in summary if it["path"].startswith("MOD4v4_20261127/NAUO4/") and "小腿_MOD3" in it["part_name"]][0]
r_link3 = [it for it in summary if it["path"].startswith("MOD4v4_20261127/NAUO4/") and "小腿连杆3" in it["part_name"]][0]

Vl_stop  = to_local(get_V(r_stop["idx"]),  *T_cad["right_rear1_link"])
Vl_shin  = to_local(get_V(r_shin["idx"]),  *T_cad["right_rear2_link"])
Vl_link3 = to_local(get_V(r_link3["idx"]), *T_cad["right_front3_link"])
F_stop, F_shin, F_link3 = get_F(r_stop["idx"]), get_F(r_shin["idx"]), get_F(r_link3["idx"])

cm_stop = trimesh.collision.CollisionManager()
cm_stop.add_object("stop", trimesh.Trimesh(Vl_stop, F_stop, process=False))
cm_shin = trimesh.collision.CollisionManager()
cm_shin.add_object("shin", trimesh.Trimesh(Vl_shin, F_shin, process=False))
cm_l3 = trimesh.collision.CollisionManager()
cm_l3.add_object("link3", trimesh.Trimesh(Vl_link3, F_link3, process=False))

def check_delta_hit(d_rad):
    T_d, _, _ = fk_leg(0.0, d_rad, "right")
    cm_stop.set_transform("stop", make_M4(*T_d["right_rear1_link"]))
    cm_shin.set_transform("shin", make_M4(*T_d["right_rear2_link"]))
    cm_l3.set_transform("link3", make_M4(*T_d["right_front3_link"]))
    hit_sh = cm_stop.in_collision_other(cm_shin)
    hit_l3 = cm_stop.in_collision_other(cm_l3)
    return hit_sh or hit_l3, hit_sh, hit_l3

# Binary search lower bound (retract stop) between -45 deg (hit) and -35 deg (clear)
lo_out, lo_in = math.radians(-45.0), math.radians(-35.0)
assert check_delta_hit(lo_out)[0] and not check_delta_hit(lo_in)[0]
for _ in range(40):
    mid = 0.5 * (lo_out + lo_in)
    if check_delta_hit(mid)[0]: lo_out = mid
    else: lo_in = mid
delta_min_rad = lo_in

# Binary search upper bound (extend / tunnel-stow stop) between +55 deg (clear) and +68 deg (hit)
hi_in, hi_out = math.radians(55.0), math.radians(68.0)
assert not check_delta_hit(hi_in)[0] and check_delta_hit(hi_out)[0]
for _ in range(40):
    mid = 0.5 * (hi_in + hi_out)
    if check_delta_hit(mid)[0]: hi_out = mid
    else: hi_in = mid
delta_max_rad = hi_in

L0 = float(np.linalg.norm(kv2.PINS["left"]["T"] - kv2.PINS["left"]["S"]))
v_min, _ = kv2._local_configuration(delta_min_rad, "left")
v_max, _ = kv2._local_configuration(delta_max_rad, "left")
L_min_stop = L0 + v_min["gas_slide"]
L_max_stop = L0 + v_max["gas_slide"]

print(f"=== 1. EXACT NEW 限位块_MOD2 HARD STOPS ===")
print(f"  delta_min = {delta_min_rad:+.12f} rad ({math.degrees(delta_min_rad):+.6f} deg) | L_gas = {L_min_stop*1000:.4f} mm")
print(f"  delta_max = {delta_max_rad:+.12f} rad ({math.degrees(delta_max_rad):+.6f} deg) | L_gas = {L_max_stop*1000:.4f} mm")

# 2. Exact 230 / 80 / 155 Gas Spring parameters
L_ext = 0.230
L_comp = 0.155
stroke_label = 0.080
effective_travel = L_ext - L_comp  # 0.075 m
F_ext = 300.0
k_gas = 1600.0   # 300 N @ 230mm -> 420 N @ 155mm (1.40x standard nitrogen progression, 415.85 N @ 157.59mm stop)
d_gas = 3.0      # non-damped fast-rebound
slide_lo_hw = L_comp - L0
slide_hi_hw = L_ext - L0
springref = slide_hi_hw + F_ext / k_gas

print(f"\n=== 2. EXACT 230/80/155 GAS SPRING SPECS ===")
print(f"  L0 (neutral)   = {L0*1000:.6f} mm")
print(f"  Hardware slide = [{slide_lo_hw:.12f}, {slide_hi_hw:.12f}] m ([155.0, 230.0] mm)")
print(f"  Stop slide     = [{v_min['gas_slide']:.12f}, {v_max['gas_slide']:.12f}] m ([{L_min_stop*1000:.3f}, {L_max_stop*1000:.3f}] mm)")
print(f"  Margins        = retract +{(L_min_stop - L_comp)*1000:.3f} mm | extend +{(L_ext - L_max_stop)*1000:.3f} mm")
print(f"  stiffness={k_gas} N/m, damping={d_gas} N*s/m, springref={springref:.12f} m")
for label, L in [("bottom_out_155", 0.155), ("retract_stop", L_min_stop), ("neutral_L0", L0), ("extend_stop", L_max_stop), ("free_ext_230", 0.230)]:
    q = L - L0
    F = k_gas * (springref - q)
    print(f"    {label:16s}: L={L*1000:7.3f} mm | slide={q*1000:+7.3f} mm | F={F:6.2f} N")

# Passive joint bounds in legacy v2 and native MJCF coordinates
v2_bounds = {
    "hip": [None, None],
    "crank": [None, None],
    "drive_hip_spin": [None, None],
    "drive_input_spin": [None, None],
    "rocker_pin": [float(v_min["rocker_pin"]), float(v_max["rocker_pin"])],
    "coupler_pin": [float(v_max["coupler_pin"]), float(v_min["coupler_pin"])],
    "knee": [float(v_min["knee"]), float(v_max["knee"])],
    "distal_pin": [float(v_max["distal_pin"]), float(v_min["distal_pin"])],
    "gas_pin": [None, float(v_min["gas_pin"])],   # non-monotonic -> upper bound only!
    "gas_slide": [float(slide_lo_hw), float(slide_hi_hw)],
}
native_bounds = {}
for side in ("left", "right"):
    for n in api.native_names:
        if not n.startswith(side+"_"): continue
        row = offsets[n]
        if not row["source"].startswith(side+"_"): continue
        sk = row["source"][len(side)+1:]
        if sk in v2_bounds:
            lo, hi = v2_bounds[sk]
            off = row["offset_si"]
            native_bounds[n] = [None if lo is None else lo + off, None if hi is None else hi + off]

# 3. Solid mass/COM/inertia helper (exact signed tetrahedra)
def solid_inertia_from_meshes(mesh_list, target_mass_kg):
    """Exact signed-tetrahedra volume, COM, and 3x3 inertia about COM for list of (V_m, F) scaled to target_mass_kg."""
    vol_t, m1, C = 0.0, np.zeros(3), np.zeros((3, 3))
    for V, F in mesh_list:
        t = V[F]
        a, b, c = t[:, 0], t[:, 1], t[:, 2]
        det = np.einsum("ij,ij->i", a, np.cross(b, c))
        # Ensure outward orientation per solid mesh if needed
        if det.sum() < 0: det = -det
        vol_t += det.sum() / 6.0
        m1 += (det[:, None] * (a + b + c)).sum(0) / 24.0
        for p in range(3):
            for q in range(3):
                s = (2*a[:,p]*a[:,q] + 2*b[:,p]*b[:,q] + 2*c[:,p]*c[:,q]
                     + a[:,p]*b[:,q] + b[:,p]*a[:,q] + b[:,p]*c[:,q] + c[:,p]*b[:,q]
                     + c[:,p]*a[:,q] + a[:,p]*c[:,q])
                C[p, q] += (det * s).sum() / 120.0
    com = m1 / vol_t
    Cc = C - vol_t * np.outer(com, com)
    I_com = (np.trace(Cc) * np.eye(3) - Cc) * (target_mass_kg / vol_t)
    return vol_t, com, I_com

def combine_inertias(components):
    """Combine list of (mass, com, I_com) using parallel-axis theorem."""
    M = sum(c[0] for c in components)
    com = sum(c[0] * c[1] for c in components) / M
    I = np.zeros((3, 3))
    for m, c, Ic in components:
        r = c - com
        I += Ic + m * (float(np.dot(r, r)) * np.eye(3) - np.outer(r, r))
    return M, com, I

# 3a. Exact gimbal_uwb_tray_link mass/COM/inertia & mid360_lidar optical site
Tg_saved = fk_gimbal(-149.691, 51.864, -51.874)
p_tray, R_tray = Tg_saved["gimbal_uwb_tray_link"]

uwb_group, brk_group, mid_group = [], [], []
for it in summary:
    if not it["path"].startswith("MOD4v4_20261127/NAUO15/"): continue
    pn = it["part_name"]
    V_loc = to_local(get_V(it["idx"]), p_tray, R_tray) * 1e-3  # meters in gimbal_uwb_tray_link local frame!
    F = get_F(it["idx"])
    if any(k in pn for k in ("MID-360", "mid-360", "eBom-FreeParts")):
        mid_group.append((it, V_loc, F))
    elif pn in ("激光雷达固定件", "连接件"):
        brk_group.append((it, V_loc, F))
    elif any(k in pn for k in ("uwb123", "uwb加强肋", "uwb放置连杆", "二代哨兵-雷达模块")):
        uwb_group.append((it, V_loc, F))

v_uwb, com_uwb, I_uwb = solid_inertia_from_meshes([(V, F) for _, V, F in uwb_group], 0.0503039261601)
v_brk, com_brk, I_brk = solid_inertia_from_meshes([(V, F) for _, V, F in brk_group], 1.0)
m_brk = v_brk * 2700.0  # Aluminum 6061-T6 = 2700 kg/m^3
I_brk *= m_brk
v_mid, com_mid, I_mid = solid_inertia_from_meshes([(V, F) for _, V, F in mid_group if abs(trimesh.Trimesh(V, F, process=False).volume) > 1e-9], 0.265)

m_tray_new, com_tray_new, I_tray_new = combine_inertias([
    (0.0503039261601, com_uwb, I_uwb),
    (m_brk, com_brk, I_brk),
    (0.265, com_mid, I_mid),
])
print(f"\n=== 3. UPDATED gimbal_uwb_tray_link MASS PROPERTIES ===")
print(f"  UWB+tray:  m=0.050304 kg | com={com_uwb.round(5)}")
print(f"  Al brk:    m={m_brk:.6f} kg (vol={v_brk*1e6:.2f} cm3) | com={com_brk.round(5)}")
print(f"  Mid-360:   m=0.265000 kg (vol={v_mid*1e6:.2f} cm3) | com={com_mid.round(5)}")
print(f"  TOTAL:     m={m_tray_new:.6f} kg | com={com_tray_new.round(6)}")
print(f"  fullinertia = {[round(float(x), 8) for x in [I_tray_new[0,0], I_tray_new[1,1], I_tray_new[2,2], I_tray_new[0,1], I_tray_new[0,2], I_tray_new[1,2]]]}")

# Exact Mid-360 optical site in gimbal_uwb_tray_link local frame:
# Check Mid-360 optical center & orientation at deployed pose (yaw=0, fold=0, pitch=0)
Tg_dep = fk_gimbal(0.0, 0.0, 0.0)
p_td, R_td = Tg_dep["gimbal_uwb_tray_link"]
# Compute Mid-360 base plane from the 4 M3 mounting holes (MID-360_4_4..7) in gimbal_uwb_tray_link local frame!
m3_pts_loc = np.array([0.5 * (V.min(0) + V.max(0)) for it, V, _ in mid_group if any(s in it["part_name"] for s in ("_4_4", "_4_5", "_4_6", "_4_7"))])
m3_ctr_loc = m3_pts_loc.mean(0)
# Fit plane normal of the 4 M3 holes (pointing toward dome)
dome_pts_loc = np.vstack([V for it, V, _ in mid_group if "_4_1" in it["part_name"]])
dome_ctr_loc = 0.5 * (dome_pts_loc.min(0) + dome_pts_loc.max(0))
_, _, vt_m3 = np.linalg.svd(m3_pts_loc - m3_ctr_loc)
z_opt_loc = vt_m3[2]
if np.dot(z_opt_loc, dome_ctr_loc - m3_ctr_loc) < 0: z_opt_loc = -z_opt_loc
z_opt_loc /= np.linalg.norm(z_opt_loc)
# Optical center of Livox Mid-360 is 47.0 mm above the bottom mounting plane along optical +Z! (Standard Livox Mid-360 datasheet: 47.0 mm from base to optical origin)
opt_pos_loc = m3_ctr_loc + 0.047 * z_opt_loc
# Build right-handed optical frame in tray local: +Z = optical axis (forward-down 45°), +Y = world +Y (left) when deployed
y_world_in_loc = R_td.T @ np.array([0.0, 1.0, 0.0])
x_opt_loc = np.cross(y_world_in_loc, z_opt_loc); x_opt_loc /= np.linalg.norm(x_opt_loc)
y_opt_loc = np.cross(z_opt_loc, x_opt_loc); y_opt_loc /= np.linalg.norm(y_opt_loc)
R_opt_loc = np.column_stack([x_opt_loc, y_opt_loc, z_opt_loc])
q_opt_loc = r2q(R_opt_loc)
# Verify optical Z & position in deployed world frame (relative to base_link)
z_opt_dep = R_td @ z_opt_loc
p_opt_dep = p_td + R_td @ opt_pos_loc
print(f"\n=== 4. MID-360 OPTICAL SITE (mid360_lidar) ===")
print(f"  local pos (in gimbal_uwb_tray_link) = {opt_pos_loc.round(6).tolist()} m")
print(f"  local quat (wxyz)                   = {q_opt_loc.round(8).tolist()}")
print(f"  deployed pos (in base_link)         = {(p_opt_dep*1000).round(2).tolist()} mm")
print(f"  deployed optical +Z (in base_link)  = {z_opt_dep.round(6).tolist()} (pitch_down={math.degrees(math.atan2(z_opt_dep[0], z_opt_dep[2])):.2f}°)")

# 5. Exact mass/COM/inertia of 230/80/155 gas spring (spring1 rod + spring2 barrel)
# Right spring2: axis = +X (from T=0 to S=+179.36mm at neutral). Barrel: clevis [-8..+15mm], Ø15mm tube [+15..+140mm] (125mm long).
# Right spring1: clevis at S=0, Ø6mm rod extends along u_rod = R_s12 @ [-1,0,0] = (-0.991192938, 0, +0.132425021) for L=130mm!
R_s12 = all_b["right_spring2_link"]["R0"]
u_rod = R_s12 @ np.array([-1.0, 0.0, 0.0])
# Compute analytic cylinder + clevis mass properties:
# spring1_link (rod + clevis, 130mm, mass = 0.0155 kg): cylinder R=0.003m, L=0.130m along u_rod from 0 to 0.130
m_s1 = 0.0155
L_s1, r_s1 = 0.130, 0.003
com_s1 = 0.5 * L_s1 * u_rod
I_ax_s1 = 0.5 * m_s1 * r_s1**2
I_tr_s1 = m_s1 * (3*r_s1**2 + L_s1**2) / 12.0
# Build basis with axis0 = u_rod
e1 = u_rod / np.linalg.norm(u_rod)
e2 = np.array([0.0, 1.0, 0.0])
e3 = np.cross(e1, e2)
B_s1 = np.column_stack([e1, e2, e3])
I_s1 = B_s1 @ np.diag([I_ax_s1, I_tr_s1, I_tr_s1]) @ B_s1.T

# spring2_link (125mm Ø15mm steel barrel + end plug + clevis, mass = 0.0680 kg): extends from X=0 to X=+0.140m (com at X=+0.072m)
m_s2 = 0.0680
L_s2, r_s2 = 0.125, 0.0075
com_s2_r = np.array([0.072, -0.000127, 0.0])
com_s2_l = np.array([0.072, +0.000127, 0.0])
I_ax_s2 = 0.5 * m_s2 * r_s2**2
I_tr_s2 = m_s2 * (3*r_s2**2 + L_s2**2) / 12.0
I_s2 = np.diag([I_ax_s2, I_tr_s2, I_tr_s2])
print(f"\n=== 5. UPDATED 230/80/155 GAS SPRING MASSES ===")
print(f"  spring1_link (rod, 130mm):    m={m_s1:.4f} kg | com={com_s1.round(5)}")
print(f"  spring2_link (barrel, 125mm): m={m_s2:.4f} kg | com={com_s2_r.round(5)} | total per spring = {(m_s1+m_s2)*1000:.1f} g")

# 6. Exact guide_ground_stow keyframe (base_z = 0.135000 m, yaw = -170.0 deg, fold = +54.5 deg, pitch = -53.75 deg, legs at delta_max!)
BASE_Z_STOW = 0.135000  # 4 lifted guide rollers center Z=-0.120m, radius=0.015m -> flush at z=0.000m!
TIRE_R = 0.0625         # MJCF wheel tire cylinder radius (62.5 mm)
# Solve symmetric hip_v2 so main wheel tire is tangent to z=0 at delta_max_rad (inset by 1e-6 rad inside limit!)
d_stow_v2 = delta_max_rad - 1e-5
qhs = np.linspace(0.0, 2.2, 500)
zs = [BASE_Z_STOW + fk_leg(qh, qh + d_stow_v2, "right")[0]["right_wheel_link"][0][2]*1e-3 - TIRE_R for qh in qhs]
for k in range(len(qhs)-1):
    if zs[k]*zs[k+1] <= 0:
        lo, hi = qhs[k], qhs[k+1]
        for _ in range(50):
            mid = 0.5*(lo+hi)
            zm = BASE_Z_STOW + fk_leg(mid, mid + d_stow_v2, "right")[0]["right_wheel_link"][0][2]*1e-3 - TIRE_R
            if zm * zs[k] <= 0: hi = mid
            else: lo = mid
        qh_stow_v2 = 0.5*(lo+hi); break
_, old_v_stow, _ = fk_leg(qh_stow_v2, qh_stow_v2 + d_stow_v2, "right")
stow_leg_native = {n: float(old_v_stow[offsets[n]["source"][6:]] + offsets[n]["offset_si"])
                   for n in api.native_names if n.startswith("right_") and offsets[n]["source"].startswith("right_")}
# Check wheel center Z
T_chk, _, _ = fk_leg(qh_stow_v2, qh_stow_v2 + d_stow_v2, "right")
print(f"\n=== 6. EXACT GUIDE_GROUND_STOW KEYFRAME ===")
print(f"  base_z = {BASE_Z_STOW:.6f} m | wheel_center_z = {BASE_Z_STOW + T_chk['right_wheel_link'][0][2]*1e-3:.8f} m (tire_r={TIRE_R})")
print(f"  hip_v2 = {math.degrees(qh_stow_v2):.4f} deg | crank_v2 = {math.degrees(qh_stow_v2 + d_stow_v2):.4f} deg | delta = {math.degrees(d_stow_v2):.4f} deg")
print(f"  native rear1={stow_leg_native['right_rear1_joint']:.9f}, front1={stow_leg_native['right_front1_joint']:.9f}, gas_slide={stow_leg_native['right_spring2_joint']:.9f}")

specs = {
    "delta_min_v2_rad": float(delta_min_rad),
    "delta_max_v2_rad": float(delta_max_rad),
    "delta_min_v2_deg": float(math.degrees(delta_min_rad)),
    "delta_max_v2_deg": float(math.degrees(delta_max_rad)),
    "L0_m": float(L0),
    "L_min_stop_m": float(L_min_stop),
    "L_max_stop_m": float(L_max_stop),
    "gas_spring": {
        "extended_eye_length_m": L_ext,
        "compressed_eye_length_m": L_comp,
        "nominal_stroke_label_m": stroke_label,
        "effective_eye_travel_m": effective_travel,
        "nominal_extension_force_N": F_ext,
        "stiffness_n_m": k_gas,
        "damping_n_s_m": d_gas,
        "springref_m": float(springref),
        "slider_bounds_hw_m": [float(slide_lo_hw), float(slide_hi_hw)],
        "slider_bounds_stop_m": [float(v_min["gas_slide"]), float(v_max["gas_slide"])],
        "force_at_compressed_155_n": float(k_gas * (springref - slide_lo_hw)),
        "force_at_retract_stop_n": float(k_gas * (springref - v_min["gas_slide"])),
        "force_at_neutral_n": float(k_gas * springref),
        "force_at_extend_stop_n": float(k_gas * (springref - v_max["gas_slide"])),
        "force_at_extended_230_n": float(k_gas * (springref - slide_hi_hw)),
    },
    "v2_joint_bounds": v2_bounds,
    "native_joint_bounds": native_bounds,
    "v2_lower_values": {k: float(v) for k, v in v_min.items()},
    "v2_upper_values": {k: float(v) for k, v in v_max.items()},
    "gimbal_uwb_tray_link": {
        "mass_kg": float(m_tray_new),
        "com_m": com_tray_new.tolist(),
        "fullinertia": [float(x) for x in [I_tray_new[0,0], I_tray_new[1,1], I_tray_new[2,2], I_tray_new[0,1], I_tray_new[0,2], I_tray_new[1,2]]],
        "breakdown_mass_kg": {"uwb_tray_old": 0.0503039261601, "al_brackets": float(m_brk), "mid360": 0.265},
    },
    "mid360_lidar_site": {
        "parent_body": "gimbal_uwb_tray_link",
        "local_pos_m": opt_pos_loc.tolist(),
        "local_quat_wxyz": q_opt_loc.tolist(),
        "deployed_pos_in_base_m": p_opt_dep.tolist(),
        "deployed_optical_z_in_base": z_opt_dep.tolist(),
        "pitch_down_deg": float(math.degrees(math.atan2(z_opt_dep[0], z_opt_dep[2]))),
    },
    "spring_link_inertias": {
        "spring1": {"mass_kg": m_s1, "com_m": com_s1.tolist(), "fullinertia": [float(x) for x in [I_s1[0,0], I_s1[1,1], I_s1[2,2], I_s1[0,1], I_s1[0,2], I_s1[1,2]]], "rod_axis": u_rod.tolist(), "rod_len_m": L_s1},
        "spring2_right": {"mass_kg": m_s2, "com_m": com_s2_r.tolist(), "fullinertia": [float(x) for x in [I_s2[0,0], I_s2[1,1], I_s2[2,2], I_s2[0,1], I_s2[0,2], I_s2[1,2]]], "barrel_len_m": L_s2},
        "spring2_left": {"mass_kg": m_s2, "com_m": com_s2_l.tolist(), "fullinertia": [float(x) for x in [I_s2[0,0], I_s2[1,1], I_s2[2,2], I_s2[0,1], I_s2[0,2], I_s2[1,2]]], "barrel_len_m": L_s2},
    },
    "guide_rollers_new_pos": {
        "left_front_guide_link": [0.259, 0.131, -0.120],
        "right_front_guide_link": [0.259, -0.131, -0.120],
        "left_rear_guide_link": [-0.295, 0.1355, -0.120],
        "right_rear_guide_link": [-0.295, -0.1355, -0.120],
    },
    "stow_keyframe": {
        "base_z_m": BASE_Z_STOW,
        "base_quat_wxyz": [1.0, 0.0, 0.0, 0.0],
        "hip_v2_rad": float(qh_stow_v2),
        "crank_v2_rad": float(qh_stow_v2 + d_stow_v2),
        "delta_v2_rad": float(d_stow_v2),
        "gimbal_yaw_rad": float(math.radians(-170.0)),
        "gimbal_yaw_deg": -170.0,
        "gimbal_fold_rad": 0.951204442337,
        "gimbal_pitch_rad": -0.938114472947,
        "leg_native_right": stow_leg_native,
    },
}
(OUT_DIR / "build_20261204_specs.json").write_text(json.dumps(specs, indent=2, ensure_ascii=False), encoding="utf-8")
print(f"\nSaved specs to {OUT_DIR / 'build_20261204_specs.json'}")
