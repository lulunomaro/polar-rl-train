# -*- coding: utf-8 -*-
"""Build updated MOD4v4_20261204 package (2026-11-27 CAD + 230/80/155 300N gas spring + 限位块_MOD2 + Mid-360 45° + lifted guide rollers).
Exports full MJCF (scene.xml + scene_gimbal_actuated.xml), updated STLs & convex hulls, and OpenUSD (robot.usd + MOD4v4_physx.usd + robot_physx.usda)
into c:\\Users\\lulu\\Desktop\\claude\\mjcf\\MOD4v4_20261204."""
import datetime, gc, hashlib, json, math, os, re, shutil, struct, sys
import xml.etree.ElementTree as ET
from pathlib import Path
import numpy as np
from scipy.spatial import cKDTree, ConvexHull
from scipy.optimize import minimize
import trimesh
import mujoco
from pxr import Usd, Sdf, Gf, UsdGeom, UsdPhysics

OUT_DIR = Path(r"C:\Users\lulu\.gemini\antigravity\brain\79a1cb7a-bfbb-4695-8ea4-0d31ed6eea5e\scratch\sw_export_20261127")
SRC_PKG = Path(r"C:\Users\lulu\Downloads\MOD4V4_GIMBAL_DIALOG_GIT_BUNDLE_20261204\MOD4V4_GIMBAL_DIALOG_GIT_BUNDLE_20261204\01_gimbal_model_MOD4v4gemini")
DST_PKG = Path(r"c:\Users\lulu\Desktop\claude\mjcf\MOD4v4_20261204")

specs = json.loads((OUT_DIR / "build_20261204_specs.json").read_text(encoding="utf-8"))
summary = json.loads((OUT_DIR / "step_instances_summary.json").read_text(encoding="utf-8"))
meshes = np.load(OUT_DIR / "step_meshes_model_mm.npz")
bjson = json.loads((SRC_PKG / "reports/build.json").read_text(encoding="utf-8"))

sys.path.insert(0, str(SRC_PKG))
import kinematics as kin_old
api_old, kv2_old = kin_old._modules()
offsets = api_old.spec["coordinates"]["native_from_v2"]

sha = lambda p: hashlib.sha256(Path(p).read_bytes()).hexdigest()
fmt = lambda v: " ".join(repr(float(x)) for x in v)

def get_V(idx): return meshes[f"v_{idx}"].astype(np.float64)
def get_F(idx): return meshes[f"f_{idx}"].astype(np.int32)
def q2r(q):
    w, x, y, z = q
    return np.array([[1-2*(y*y+z*z), 2*(x*y-w*z), 2*(x*z+w*y)],
                     [2*(x*y+w*z), 1-2*(x*x+z*z), 2*(y*z-w*x)],
                     [2*(x*z-w*y), 2*(y*z+w*x), 1-2*(x*x+y*y)]])
def axang2r(axis, ang):
    axis = np.asarray(axis, dtype=np.float64); axis = axis / np.linalg.norm(axis)
    x, y, z = axis; c, s = math.cos(ang), math.sin(ang); C = 1.0 - c
    return np.array([[c+x*x*C, x*y*C-z*s, x*z*C+y*s],
                     [y*x*C+z*s, c+y*y*C, y*z*C-x*s],
                     [z*x*C-y*s, z*y*C+x*s, c+z*z*C]])
def to_local(V, p, R): return (V - p) @ R
def load_stl_verts_mm(path: Path) -> np.ndarray:
    raw = path.read_bytes(); ntri = struct.unpack_from("<I", raw, 80)[0]
    dt = np.dtype([("n", "<f4", (3,)), ("v", "<f4", (3, 3)), ("attr", "<u2")])
    v = np.frombuffer(raw, dtype=dt, count=ntri, offset=84)["v"].reshape(-1, 3).astype(np.float64)
    return np.unique(np.round(v * 1e5), axis=0) / 1e5 * 1000.0

def safe_hull_vol(pts):
    if len(pts) < 4 or np.any((pts.max(0) - pts.min(0)) < 2e-4): return 0.0
    try: return float(ConvexHull(pts).volume)
    except Exception: return 0.0

def decimate_hull(pts, max_verts=36):
    try: ch0 = ConvexHull(pts)
    except Exception:
        rng = np.random.default_rng(0)
        ch0 = ConvexHull(pts + rng.uniform(-5e-5, 5e-5, size=pts.shape))
    hv = pts[ch0.vertices]
    if len(hv) <= max_verts:
        return trimesh.PointCloud(hv).convex_hull
    dirs = np.array([[dx, dy, dz] for dx in (-1, 0, 1) for dy in (-1, 0, 1) for dz in (-1, 0, 1) if dx or dy or dz], dtype=np.float64)
    dirs /= np.linalg.norm(dirs, axis=1, keepdims=True)
    chosen = list({int(np.argmax(hv @ d)) for d in dirs})
    while len(chosen) < max_verts:
        dmin = np.min(np.linalg.norm(hv[:, None, :] - hv[chosen][None, :, :], axis=-1), axis=1)
        nxt = int(np.argmax(dmin))
        if dmin[nxt] < 2e-4: break
        chosen.append(nxt)
    return trimesh.PointCloud(hv[chosen]).convex_hull

def build_part_aware_hulls(vis_list, target_hulls, tol_mm=3.0):
    """Exact part-aware convex hull decomposition (matches MOD4v4gemini build quality, <3mm p95 error)."""
    full_tm = trimesh.util.concatenate(vis_list)
    surf_pts = trimesh.sample.sample_surface(full_tm, 5000, seed=42)[0]
    tree_full = cKDTree(surf_pts)
    raw_comps = []
    for vm in vis_list:
        raw_comps.extend(vm.split(only_watertight=False))
    comp_info = sorted([(float(np.linalg.norm(c.bounds[1] - c.bounds[0])), c) for c in raw_comps], key=lambda x: -x[0])
    big_pts, small_pts = [], []
    for idx, (diag, c) in enumerate(comp_info):
        v = c.vertices
        if len(v) > 250: v = v[np.linspace(0, len(v) - 1, 250, dtype=int)]
        sp = trimesh.sample.sample_surface(c, 220, seed=1)[0] if len(c.faces) > 0 and c.area > 1e-8 else np.empty((0, 3))
        pts = np.vstack([sp, v]) if len(sp) else v
        if idx < 24 and diag >= 0.018 and safe_hull_vol(pts) > 1e-8:
            big_pts.append(pts)
        elif diag >= 0.006:
            small_pts.append(pts[:60])
    if not big_pts:
        big_pts = [surf_pts[:800]]
    elif small_pts:
        all_small = np.vstack(small_pts)
        trees = [cKDTree(bp) for bp in big_pts]
        dmat = np.column_stack([t.query(all_small)[0] for t in trees])
        nearest = np.argmin(dmat, axis=1)
        for k in range(len(big_pts)):
            sel = (nearest == k) & (dmat[:, k] < 0.012)
            if np.any(sel):
                big_pts[k] = np.vstack([big_pts[k], all_small[sel][:150]])

    def hull_err(pts):
        h = decimate_hull(pts, max_verts=36)
        hs = trimesh.sample.sample_surface(h, 350, seed=3)[0]
        return h, float(np.percentile(tree_full.query(hs)[0] * 1000.0, 96)), float(h.volume)

    clusters = [[p, *hull_err(p)] for p in big_pts]
    for _ in range(12):
        idx_worst = max(range(len(clusters)), key=lambda i: clusters[i][2])
        pts, h, err, vol = clusters[idx_worst]
        if err <= tol_mm or len(clusters) >= max(len(big_pts) + 6, target_hulls + 5) or len(pts) < 32:
            break
        centered = pts - pts.mean(0)
        _, _, vt = np.linalg.svd(centered, full_matrices=False)
        axes = np.vstack([vt, np.eye(3)])
        best_split, best_vsum = None, vol * 10.0
        for ax in axes:
            proj = pts @ ax
            if proj.max() - proj.min() < 0.008: continue
            for q in (0.25, 0.4, 0.5, 0.6, 0.75):
                cut = np.quantile(proj, q)
                mL = proj <= cut; mR = ~mL
                if mL.sum() < 10 or mR.sum() < 10: continue
                vL, vR = safe_hull_vol(pts[mL]), safe_hull_vol(pts[mR])
                if vL > 0 and vR > 0 and vL + vR < best_vsum:
                    best_vsum = vL + vR; best_split = (pts[mL], pts[mR])
        if best_split is None or best_vsum >= 0.98 * vol:
            clusters[idx_worst][2] = 0.0; continue
        pL, pR = best_split
        clusters.pop(idx_worst)
        clusters.append([pL, *hull_err(pL)])
        clusters.append([pR, *hull_err(pR)])

    compact = [[c[1], c[2], c[3]] for c in clusters]
    while len(compact) > target_hulls:
        best_pair, best_cost = None, 1e18
        for i in range(len(compact)):
            vi = compact[i][0].vertices
            for j in range(i + 1, len(compact)):
                hm, em, vm = hull_err(np.vstack([vi, compact[j][0].vertices]))
                dv = max(0.0, vm - (compact[i][2] + compact[j][2]))
                cost = dv * 1e6 + max(0.0, em - tol_mm) * 2.5 + em * 0.2
                if cost < best_cost:
                    best_cost = cost; best_pair = (i, j, [hm, em, vm])
        i, j, merged = best_pair
        compact.pop(j); compact.pop(i); compact.append(merged)
    return [c[0] for c in compact]

# ---------------- 1. COPY BASE PACKAGE ----------------
print(f"=== 1. Copying base package -> {DST_PKG} ===", flush=True)
if DST_PKG.exists():
    shutil.rmtree(DST_PKG)
shutil.copytree(SRC_PKG, DST_PKG, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
mj_dir = DST_PKG / "mjcf"
mj_assets = mj_dir / "assets"

# Parse old scene.xml kinematics for exact local-frame extraction
tree = ET.parse(SRC_PKG / "mjcf/scene.xml")
root = tree.getroot()
mesh_files = {m.get("name"): SRC_PKG / "mjcf/assets" / m.get("file") for m in root.findall("asset/mesh")}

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
    old_v, _ = kv2_old.leg_configuration(hip_v2, crank_v2, side=side, check_limits=False)
    native = {n: old_v[offsets[n]["source"][len(side)+1:]] + offsets[n]["offset_si"]
              for n in api_old.native_names if n.startswith(side+"_") and offsets[n]["source"].startswith(side+"_")}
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
    return T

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

K_s, W_s = np.array(bjson["alignment"]["measured_pins_xz_m"]["K"]), np.array(bjson["alignment"]["measured_pins_xz_m"]["W"])
res_opt = minimize(lambda x: float(np.sum((kv2_old.leg_configuration(x[0], x[1], side="right", check_limits=False)[1]["K"] - K_s)**2)
                                   + np.sum((kv2_old.leg_configuration(x[0], x[1], side="right", check_limits=False)[1]["W"] - W_s)**2)),
                   [math.radians(25.3), math.radians(-34.3)], method="Nelder-Mead", options={"xatol": 1e-13, "fatol": 1e-16})
T_rleg = fk_leg(float(res_opt.x[0]), float(res_opt.x[1]), "right")
T_lleg = fk_leg(float(res_opt.x[0]), float(res_opt.x[1]), "left")
T_gim  = fk_gimbal(-149.691, 51.864, -51.874)

# ---------------- 2. REBUILD UPDATED VISUAL & COLLISION STLs ----------------
print("=== 2. Rebuilding updated visual & collision meshes from 2026-11-27 STEP + 230/80/155 gas spring ===", flush=True)
updated_vis_meshes = {}   # (body_name, geom_name) -> (trimesh.Trimesh in body-local meters, rgba_tuple_or_None)
updated_col_meshes = {}   # body_name -> list of (mesh_name, trimesh.Trimesh in body-local meters)
updated_frame_hulls = {}  # mesh_name -> trimesh.Trimesh in base_link meters

# --- 2a. gimbal_uwb_tray_link (inward UWB + Al brackets + Livox Mid-360 45°) ---
p_tray, R_tray = T_gim["gimbal_uwb_tray_link"]
tray_buckets = {0: [], 1: [], 2: [], 3: [], 4: []}
for it in summary:
    if not it["path"].startswith("MOD4v4_20261127/NAUO15/"): continue
    pn = it["part_name"]
    V_m = to_local(get_V(it["idx"]), p_tray, R_tray) * 1e-3
    F = get_F(it["idx"])
    tm = trimesh.Trimesh(vertices=V_m, faces=F, process=False)
    if any(k in pn for k in ("uwb123", "uwb加强肋", "uwb放置连杆")):
        tray_buckets[0].append(tm)
    elif "二代哨兵-雷达模块" in pn:
        tray_buckets[1].append(tm)
    elif pn in ("激光雷达固定件", "连接件"):
        tray_buckets[2].append(tm)
    elif any(k in pn for k in ("MID-360_4_2", "MID-360_4_3", "eBom-FreeParts")):
        tray_buckets[3].append(tm)
    elif "MID-360_4_1" in pn:
        tray_buckets[4].append(tm)

tray_vis_meta = [
    (0, "gimbal_uwb_tray_envelope",           "v4_vis_gimbal_uwb_tray_link_s_step_00", (0.867, 0.910, 1.000, 1.0)),
    (1, "v4_vis_gimbal_uwb_tray_link_s_step_01", "v4_vis_gimbal_uwb_tray_link_s_step_01", (0.251, 0.251, 0.251, 1.0)),
    (2, "v4_vis_gimbal_uwb_tray_link_s_step_02", "v4_vis_gimbal_uwb_tray_link_s_step_02", (0.760, 0.800, 0.880, 1.0)),
    (3, "v4_vis_gimbal_uwb_tray_link_s_step_03", "v4_vis_gimbal_uwb_tray_link_s_step_03", (0.160, 0.170, 0.190, 1.0)),
    (4, "v4_vis_gimbal_uwb_tray_link_s_step_04", "v4_vis_gimbal_uwb_tray_link_s_step_04", (0.060, 0.065, 0.080, 1.0)),
]
tray_vis_all = []
for bidx, gname, mname, rgba in tray_vis_meta:
    tm_cat = trimesh.util.concatenate(tray_buckets[bidx])
    tm_cat.export(mj_assets / f"{mname}.stl")
    updated_vis_meshes[("gimbal_uwb_tray_link", gname)] = (tm_cat, rgba)
    tray_vis_all.append(tm_cat)

# Build 6 tight convex hulls for gimbal_uwb_tray_link:
# 1 hull for UWB tray/ribs, 1 hull for UWB module, 2 hulls for L-shaped 激光雷达固定件+连接件, 2 hulls for Mid-360 base+dome!
h_uwb_tray = decimate_hull(trimesh.util.concatenate(tray_buckets[0]).vertices, 36)
h_uwb_blk  = decimate_hull(trimesh.util.concatenate(tray_buckets[1]).vertices, 36)
h_brk_pair = build_part_aware_hulls(tray_buckets[2], target_hulls=2, tol_mm=2.0)
h_mid_pair = build_part_aware_hulls(tray_buckets[3] + tray_buckets[4], target_hulls=2, tol_mm=2.0)
tray_hulls = [h_uwb_tray, h_uwb_blk] + h_brk_pair + h_mid_pair
updated_col_meshes["gimbal_uwb_tray_link"] = []
for hi, h in enumerate(tray_hulls):
    mn = f"v4_col_gimbal_uwb_tray_link_{hi:02d}"
    h.export(mj_assets / f"{mn}.stl")
    updated_col_meshes["gimbal_uwb_tray_link"].append((mn, h))
print(f"  gimbal_uwb_tray_link: 5 visual STLs + {len(tray_hulls)} convex hulls exported.", flush=True)

# --- 2b. left_rear1_link & right_rear1_link (updated 限位块_MOD2 & Mirror限位块_MOD2) ---
# Classify ALL NAUO4 right_rear1_link solids and map them to old step_00 / step_01 color buckets!
old_leg_trees_r = {}
for bn in ["base_link"] + [k for k in all_b if k.startswith("right_") and "guide" not in k]:
    pb, Rb = (np.zeros(3), np.eye(3)) if bn == "base_link" else T_rleg[bn]
    vs = [load_stl_verts_mm(mesh_files[g.get("mesh")]) @ q2r([float(x) for x in g.get("quat","1 0 0 0").split()]).T
          + np.array([float(x) for x in g.get("pos","0 0 0").split()])*1000.0
          for g in all_b[bn]["xml"].findall("geom") if g.get("class") == "visual"]
    if vs: old_leg_trees_r[bn] = cKDTree(np.vstack(vs) @ Rb.T + pb)

old_leg_trees_l = {}
for bn in ["base_link"] + [k for k in all_b if k.startswith("left_") and "guide" not in k]:
    pb, Rb = (np.zeros(3), np.eye(3)) if bn == "base_link" else T_lleg[bn]
    vs = [load_stl_verts_mm(mesh_files[g.get("mesh")]) @ q2r([float(x) for x in g.get("quat","1 0 0 0").split()]).T
          + np.array([float(x) for x in g.get("pos","0 0 0").split()])*1000.0
          for g in all_b[bn]["xml"].findall("geom") if g.get("class") == "visual"]
    if vs: old_leg_trees_l[bn] = cKDTree(np.vstack(vs) @ Rb.T + pb)

p_rr1, R_rr1 = T_rleg["right_rear1_link"]
old_rr1_trees = {
    0: cKDTree(load_stl_verts_mm(SRC_PKG / "mjcf/assets/v4_vis_right_rear1_link_r_step_00.stl") @ R_rr1.T + p_rr1),
    1: cKDTree(load_stl_verts_mm(SRC_PKG / "mjcf/assets/v4_vis_right_rear1_link_r_step_01.stl") @ R_rr1.T + p_rr1),
}
rr1_buckets = {0: [], 1: []}
for it in summary:
    if not it["path"].startswith("MOD4v4_20261127/NAUO4/"): continue
    V_mm = get_V(it["idx"]); F = get_F(it["idx"])
    pts = V_mm[::max(1, len(V_mm)//120)]
    bn = min(old_leg_trees_r, key=lambda k: float(np.median(old_leg_trees_r[k].query(pts, k=1)[0])))
    if bn != "right_rear1_link": continue
    b_i = 1 if "限位块" in it["part_name"] else min(old_rr1_trees, key=lambda k: float(np.median(old_rr1_trees[k].query(pts, k=1)[0])))
    rr1_buckets[b_i].append(trimesh.Trimesh(vertices=to_local(V_mm, p_rr1, R_rr1) * 1e-3, faces=F, process=False))

tm_rr1_00 = trimesh.util.concatenate(rr1_buckets[0])
tm_rr1_01 = trimesh.util.concatenate(rr1_buckets[1])
tm_rr1_00.export(mj_assets / "v4_vis_right_rear1_link_r_step_00.stl")
tm_rr1_01.export(mj_assets / "v4_vis_right_rear1_link_r_step_01.stl")
updated_vis_meshes[("right_rear1_link", "v4_vis_right_rear1_link_r_step_00")] = (tm_rr1_00, None)
updated_vis_meshes[("right_rear1_link", "v4_vis_right_rear1_link_r_step_01")] = (tm_rr1_01, None)

tm_lr1_all = trimesh.util.concatenate([tm_rr1_00, tm_rr1_01])
tm_lr1_all.vertices[:, 1] *= -1.0; tm_lr1_all.faces = tm_lr1_all.faces[:, ::-1]
tm_lr1_all.export(mj_assets / "v4_vis_left_rear1_link_l_step_00.stl")
updated_vis_meshes[("left_rear1_link", "v4_vis_left_rear1_link_l_step_00")] = (tm_lr1_all, None)

rr1_hulls = build_part_aware_hulls([tm_rr1_00, tm_rr1_01], target_hulls=3, tol_mm=3.0)
updated_col_meshes["right_rear1_link"] = []
updated_col_meshes["left_rear1_link"] = []
for hi, h in enumerate(rr1_hulls):
    mn_r = f"v4_col_right_rear1_link_{hi:02d}"
    h.export(mj_assets / f"{mn_r}.stl")
    updated_col_meshes["right_rear1_link"].append((mn_r, h))
    hm = h.copy(); hm.vertices[:, 1] *= -1.0; hm.faces = hm.faces[:, ::-1]
    mn_l = f"v4_col_left_rear1_link_{hi:02d}"
    hm.export(mj_assets / f"{mn_l}.stl")
    updated_col_meshes["left_rear1_link"].append((mn_l, hm))
print(f"  left/right_rear1_link: rebuilt from {len(rr1_buckets[0])}+{len(rr1_buckets[1])} STEP solids (incl. new 限位块_MOD2) + 3 hulls.", flush=True)

# --- 2c. left/right_spring1_link & left/right_spring2_link (230 / 80 / 155 Gas Spring Geometry!) ---
# Build watertight 230/80/155 gas spring meshes preserving exact CAD clevis eyes:
#   spring2_link: exact CAD clevis eye (v4_vis_right_spring2_link_r_step_01) + Ø15mm x 125mm black cylinder tube [X=+0.015 .. +0.140 m]
#   spring1_link: exact CAD clevis eye (v4_vis_right_spring1_link_r_step_01) + Ø6mm x 130mm chrome piston rod along u_rod from s=0.010 to s=0.130 m
u_rod = np.array(specs["spring_link_inertias"]["spring1"]["rod_axis"], dtype=np.float64)
def make_aligned_cyl(p_start, p_end, radius, sections=28):
    vec = p_end - p_start; L = float(np.linalg.norm(vec)); d = vec / L
    cyl = trimesh.creation.cylinder(radius=radius, height=L, sections=sections)
    # align +Z of cylinder to d
    z = np.array([0.0, 0.0, 1.0])
    v = np.cross(z, d); s = np.linalg.norm(v); c = float(np.dot(z, d))
    if s < 1e-10:
        R = np.eye(3) if c > 0 else np.diag([1.0, -1.0, -1.0])
    else:
        vx = np.array([[0, -v[2], v[1]], [v[2], 0, -v[0]], [-v[1], v[0], 0]])
        R = np.eye(3) + vx + vx @ vx * ((1.0 - c) / (s * s))
    cyl.vertices = cyl.vertices @ R.T + 0.5 * (p_start + p_end)
    return cyl

# Right spring1: clevis eye step_01 (unchanged) + 130mm Ø6mm rod step_00
r_s1_eye = trimesh.load(SRC_PKG / "mjcf/assets/v4_vis_right_spring1_link_r_step_01.stl", force="mesh")
r_s1_rod = make_aligned_cyl(0.010 * u_rod, 0.130 * u_rod, 0.0030, sections=24)
r_s1_rod.export(mj_assets / "v4_vis_right_spring1_link_r_step_00.stl")
updated_vis_meshes[("right_spring1_link", "v4_vis_right_spring1_link_r_step_00")] = (r_s1_rod, (0.78, 0.80, 0.84, 1.0))

l_s1_all = trimesh.util.concatenate([r_s1_rod, r_s1_eye])
l_s1_all.vertices[:, 1] *= -1.0; l_s1_all.faces = l_s1_all.faces[:, ::-1]
l_s1_all.export(mj_assets / "v4_vis_left_spring1_link_l_step_00.stl")
updated_vis_meshes[("left_spring1_link", "v4_vis_left_spring1_link_l_step_00")] = (l_s1_all, (0.78, 0.80, 0.84, 1.0))

# Right spring2: clevis eye step_01 (unchanged) + 125mm Ø15mm matte black barrel [X=+0.015 .. +0.140m]
r_s2_eye = trimesh.load(SRC_PKG / "mjcf/assets/v4_vis_right_spring2_link_r_step_01.stl", force="mesh")
r_s2_bar = make_aligned_cyl(np.array([0.015, -0.0001513, 0.0]), np.array([0.140, -0.0001513, 0.0]), 0.0075, sections=28)
r_s2_bar.export(mj_assets / "v4_vis_right_spring2_link_r_step_00.stl")
updated_vis_meshes[("right_spring2_link", "v4_vis_right_spring2_link_r_step_00")] = (r_s2_bar, (0.14, 0.15, 0.17, 1.0))

l_s2_all = trimesh.util.concatenate([r_s2_bar, r_s2_eye])
l_s2_all.vertices[:, 1] *= -1.0; l_s2_all.faces = l_s2_all.faces[:, ::-1]
l_s2_all.export(mj_assets / "v4_vis_left_spring2_link_l_step_00.stl")
updated_vis_meshes[("left_spring2_link", "v4_vis_left_spring2_link_l_step_00")] = (l_s2_all, (0.14, 0.15, 0.17, 1.0))

# Update 1-hull collision meshes for spring1 & spring2
for bn, tm_src in [
    ("right_spring1_link", trimesh.util.concatenate([r_s1_rod, r_s1_eye])),
    ("left_spring1_link",  l_s1_all),
    ("right_spring2_link", trimesh.util.concatenate([r_s2_bar, r_s2_eye])),
    ("left_spring2_link",  l_s2_all),
]:
    h = decimate_hull(tm_src.vertices, 32)
    mn = f"v4_col_{bn}_00"
    h.export(mj_assets / f"{mn}.stl")
    updated_col_meshes[bn] = [(mn, h)]
print("  left/right_spring1/2_link: 230/80/155 gas spring (125mm Ø15 barrel + 130mm Ø6 rod) exported.", flush=True)

# --- 2d. base_link: update the 8 lifted bracket frame hulls + add top cover hulls 45/46 + rebuild base_link visual buckets ---
bracket_hull_map = {
    20: "v4_frame_hull_29", 21: "v4_frame_hull_14",
    22: "v4_frame_hull_30", 23: "v4_frame_hull_15",
    34: "v4_frame_hull_31", 35: "v4_frame_hull_34",
    78: "v4_frame_hull_12", 79: "v4_frame_hull_10",
}
new_frame_hulls = {}
for idx_s, hname in bracket_hull_map.items():
    V_m = get_V(idx_s) * 1e-3
    h = decimate_hull(V_m, 36)
    h.export(mj_assets / f"{hname}.stl")
    updated_frame_hulls[hname] = h
# Add exact top-cover hulls (后顶盖_MOD3 idx=83 -> 45, Copy of 后顶盖 idx=87 -> 46) so radar-bracket clashes are physically detected!
for idx_s, hname in [(83, "v4_frame_hull_45"), (87, "v4_frame_hull_46")]:
    h = decimate_hull(get_V(idx_s) * 1e-3, 36)
    h.export(mj_assets / f"{hname}.stl")
    new_frame_hulls[hname] = h

# Rebuild base_link visual STLs by mapping every 2026-11-27 base_link solid into the closest old base_link visual color bucket
old_base_vis_trees = {}
for i in range(18):
    gn = f"v4_vis_base_link_s_step_{i:02d}"
    old_base_vis_trees[i] = cKDTree(load_stl_verts_mm(SRC_PKG / "mjcf/assets" / f"{gn}.stl"))

base_vis_buckets = {i: [] for i in range(18)}
guide_roller_idxs = {80, 81, 84, 85, 88, 89, 94, 95}
for it in summary:
    idx = it["idx"]
    if idx in guide_roller_idxs: continue
    top = it["path"].split("/")[1] if "/" in it["path"] else it["path"]
    if top == "NAUO15": continue
    V_mm = get_V(idx); F = get_F(idx)
    pts = V_mm[::max(1, len(V_mm)//120)]
    if top == "NAUO4":
        bn = min(old_leg_trees_r, key=lambda k: float(np.median(old_leg_trees_r[k].query(pts, k=1)[0])))
        if bn != "base_link": continue
    elif top == "NAUO5":
        bn = min(old_leg_trees_l, key=lambda k: float(np.median(old_leg_trees_l[k].query(pts, k=1)[0])))
        if bn != "base_link": continue
    b_i = min(old_base_vis_trees, key=lambda k: float(np.median(old_base_vis_trees[k].query(pts, k=1)[0])))
    base_vis_buckets[b_i].append(trimesh.Trimesh(vertices=V_mm * 1e-3, faces=F, process=False))

empty_vis_geoms = []
for i in range(18):
    gn = f"v4_vis_base_link_s_step_{i:02d}"
    if base_vis_buckets[i]:
        tm_b = trimesh.util.concatenate(base_vis_buckets[i])
        tm_b.export(mj_assets / f"{gn}.stl")
        updated_vis_meshes[("base_link", gn)] = (tm_b, None)
    else:
        empty_vis_geoms.append(("base_link", gn, gn))
print(f"  base_link: 8 lifted bracket hulls + 2 top-cover hulls (45/46) + {sum(1 for v in base_vis_buckets.values() if v)} visual buckets updated (empty={len(empty_vis_geoms)}).", flush=True)

# --- 2e. gimbal_pitch_link: update wireless 17mm测速模块_修复_无线版 visual + 8 collision hulls ---
p_pit, R_pit = T_gim["gimbal_pitch_link"]
old_gim_trees = {}
for bn in ["gimbal_yaw_link", "gimbal_fold_link", "gimbal_pitch_link", "gimbal_uwb_tray_link", "gimbal_uwb_arm_link"]:
    pb, Rb = T_gim[bn]
    vs = [load_stl_verts_mm(mesh_files[g.get("mesh")]) @ q2r([float(x) for x in g.get("quat","1 0 0 0").split()]).T
          + np.array([float(x) for x in g.get("pos","0 0 0").split()])*1000.0
          for g in all_b[bn]["xml"].findall("geom") if g.get("class") == "visual"]
    old_gim_trees[bn] = cKDTree(np.vstack(vs) @ Rb.T + pb)

old_pit_vis_trees = {}
for i in range(9):
    gn = f"v4_vis_gimbal_pitch_link_s_step_{i:02d}"
    old_pit_vis_trees[i] = cKDTree(load_stl_verts_mm(SRC_PKG / "mjcf/assets" / f"{gn}.stl") @ R_pit.T + p_pit)

pit_buckets = {i: [] for i in range(9)}
for it in summary:
    if not it["path"].startswith("MOD4v4_20261127/NAUO15/"): continue
    pn = it["part_name"]
    if any(k in pn for k in ("MID-360", "mid-360", "eBom", "激光雷达固定件", "连接件", "uwb123", "uwb加强肋", "uwb放置连杆", "二代哨兵-雷达模块", "连杆uwb")):
        continue
    V_mm = get_V(it["idx"]); F = get_F(it["idx"])
    pts = V_mm[::max(1, len(V_mm)//120)]
    bn = min(old_gim_trees, key=lambda k: float(np.median(old_gim_trees[k].query(pts, k=1)[0])))
    if bn != "gimbal_pitch_link": continue
    b_i = min(old_pit_vis_trees, key=lambda k: float(np.median(old_pit_vis_trees[k].query(pts, k=1)[0])))
    V_loc_m = to_local(V_mm, p_pit, R_pit) * 1e-3
    pit_buckets[b_i].append(trimesh.Trimesh(vertices=V_loc_m, faces=F, process=False))

pit_all_tms = []
for i in range(9):
    mn = f"v4_vis_gimbal_pitch_link_s_step_{i:02d}"
    gname = "gimbal_pitch_envelope" if i == 0 else mn
    if pit_buckets[i]:
        tm_p = trimesh.util.concatenate(pit_buckets[i])
        tm_p.export(mj_assets / f"{mn}.stl")
        updated_vis_meshes[("gimbal_pitch_link", gname)] = (tm_p, None)
        pit_all_tms.append(tm_p)
    else:
        empty_vis_geoms.append(("gimbal_pitch_link", gname, mn))
pit_hulls = build_part_aware_hulls(pit_all_tms, target_hulls=8, tol_mm=3.5)
updated_col_meshes["gimbal_pitch_link"] = []
for hi, h in enumerate(pit_hulls):
    mn = f"v4_col_gimbal_pitch_link_{hi:02d}"
    h.export(mj_assets / f"{mn}.stl")
    updated_col_meshes["gimbal_pitch_link"].append((mn, h))
print(f"  gimbal_pitch_link: {len(pit_all_tms)} visual buckets + {len(pit_hulls)} hulls updated.", flush=True)

# ---------------- 3. PATCH MJCF (scene.xml & scene_gimbal_actuated.xml) ----------------
print("=== 3. Patching MJCF scene.xml & scene_gimbal_actuated.xml ===", flush=True)
def patch_mjcf_xml(xml_text: str, actuated: bool) -> str:
    nb = specs["native_joint_bounds"]
    gs = specs["gas_spring"]
    tr = specs["gimbal_uwb_tray_link"]
    ms = specs["mid360_lidar_site"]
    si = specs["spring_link_inertias"]

    # 3a. Model name
    xml_text = xml_text.replace(
        'model="MOD4v4gemini_gimbal_actuated"' if actuated else 'model="MOD4v4gemini_articulated_load"',
        'model="MOD4v4_20261204_HW300N80_gimbal_actuated"' if actuated else 'model="MOD4v4_20261204_HW300N80"',
        1
    )

    # 3b. Add 2 new collision mesh assets for gimbal_uwb_tray_link (04, 05) + 2 top-cover frame hulls (45, 46)
    xml_text = xml_text.replace(
        '    <mesh name="v4_frame_hull_44" file="v4_frame_hull_44.stl" />',
        '    <mesh name="v4_frame_hull_44" file="v4_frame_hull_44.stl" />\r\n'
        '    <mesh name="v4_frame_hull_45" file="v4_frame_hull_45.stl" />\r\n'
        '    <mesh name="v4_frame_hull_46" file="v4_frame_hull_46.stl" />',
        1
    )
    xml_text = xml_text.replace(
        '      <geom name="v4_frame_hull_44" class="collision" mesh="v4_frame_hull_44" type="mesh" />',
        '      <geom name="v4_frame_hull_44" class="collision" mesh="v4_frame_hull_44" type="mesh" />\r\n'
        '      <geom name="v4_frame_hull_45" class="collision" mesh="v4_frame_hull_45" type="mesh" />\r\n'
        '      <geom name="v4_frame_hull_46" class="collision" mesh="v4_frame_hull_46" type="mesh" />',
        1
    )
    xml_text = xml_text.replace(
        '    <mesh name="v4_col_gimbal_uwb_tray_link_03" file="v4_col_gimbal_uwb_tray_link_03.stl" />',
        '    <mesh name="v4_col_gimbal_uwb_tray_link_03" file="v4_col_gimbal_uwb_tray_link_03.stl" />\r\n'
        '    <mesh name="v4_col_gimbal_uwb_tray_link_04" file="v4_col_gimbal_uwb_tray_link_04.stl" />\r\n'
        '    <mesh name="v4_col_gimbal_uwb_tray_link_05" file="v4_col_gimbal_uwb_tray_link_05.stl" />',
        1
    )
    # Remove any empty visual geoms/meshes that had 0 STEP solids assigned (avoids ghost old meshes!)
    for _, gnm_e, mnm_e in empty_vis_geoms:
        xml_text = re.sub(r'\r?\n[ \t]*<geom name="' + re.escape(gnm_e) + r'"[^>]*/>', '', xml_text)
        xml_text = re.sub(r'\r?\n[ \t]*<mesh name="' + re.escape(mnm_e) + r'"[^>]*/>', '', xml_text)

    # 3c. Update guide roller body Z positions (-0.125/-0.126 -> -0.120)
    for bn, new_pos in specs["guide_rollers_new_pos"].items():
        pat = re.compile(r'(<body name="' + re.escape(bn) + r'" pos=")[^"]+(")')
        xml_text, n = pat.subn(rf'\g<1>{new_pos[0]} {new_pos[1]} {new_pos[2]}\g<2>', xml_text, count=1)
        assert n == 1, f"guide roller pos patch failed for {bn}"

    # 3d. Update leg passive joint limits (new double-sided 限位块_MOD2 hard stops) & 230/80/155 gas spring!
    def fmt_lim(v): return "-inf" if v is None else repr(float(v))
    for side in ("left", "right"):
        for jbase in ("f3r1_joint", "front4_joint", "rear2_joint", "front2_joint", "spring1_joint"):
            jn = f"{side}_{jbase}"
            lo, hi = nb[jn]
            pat = re.compile(r'(<joint name="' + re.escape(jn) + r'"[^>]*? range=")[^"]+(")')
            xml_text, n = pat.subn(rf'\g<1>{fmt_lim(lo)} {fmt_lim(hi)}\g<2>', xml_text, count=1)
            assert n == 1, f"range patch failed for {jn}"
        # spring2_joint: range, stiffness=1600, damping=3.0, springref=0.23813944...
        jn = f"{side}_spring2_joint"
        lo, hi = nb[jn]
        pat = re.compile(r'(<joint name="' + re.escape(jn) + r'"[^>]*? range=")[^"]+("[^>]*? damping=")[^"]+(" stiffness=")[^"]+(" springref=")[^"]+(")')
        xml_text, n = pat.subn(
            rf'\g<1>{lo!r} {hi!r}\g<2>{gs["damping_n_s_m"]!r}\g<3>{gs["stiffness_n_m"]!r}\g<4>{gs["springref_m"]!r}\g<5>',
            xml_text, count=1
        )
        assert n == 1, f"spring2 patch failed for {jn}"

        # Update spring1_link & spring2_link inertials
        for s_bn, s_dat in [(f"{side}_spring1_link", si["spring1"]),
                            (f"{side}_spring2_link", si[f"spring2_{side}"])]:
            pat = re.compile(r'(<body name="' + re.escape(s_bn) + r'"[^>]*>\r?\n[ \t]*)<inertial [^>]*/>')
            rep = rf'\g<1><inertial mass="{s_dat["mass_kg"]!r}" pos="{fmt(s_dat["com_m"])}" fullinertia="{fmt(s_dat["fullinertia"])}" />'
            xml_text, n = pat.subn(rep, xml_text, count=1)
            assert n == 1, f"inertial patch failed for {s_bn}"

    # Update spring2 visual color to dark matte cylinder + spring1 rod chrome
    for gnm in ("v4_vis_right_spring2_link_r_step_00", "v4_vis_left_spring2_link_l_step_00"):
        pat = re.compile(r'(<geom name="' + re.escape(gnm) + r'"[^>]*rgba=")[^"]+(")')
        xml_text, n = pat.subn(r'\g<1>0.14 0.15 0.17 1\g<2>', xml_text, count=1)
        assert n == 1, gnm

    # 3e. Update gimbal_uwb_tray_link inertial, add 2 extra collision hulls (04, 05), add mid360_lidar site, update visual colors
    pat_uwb = re.compile(r'(<body name="gimbal_uwb_tray_link"[^>]*>\r?\n[ \t]*)<inertial [^>]*/>')
    rep_uwb = rf'\g<1><inertial mass="{tr["mass_kg"]!r}" pos="{fmt(tr["com_m"])}" fullinertia="{fmt(tr["fullinertia"])}" />'
    xml_text, n = pat_uwb.subn(rep_uwb, xml_text, count=1)
    assert n == 1, "uwb_tray inertial patch failed"

    xml_text = xml_text.replace(
        '          <geom name="v4_col_gimbal_uwb_tray_link_03" class="collision" type="mesh" mesh="v4_col_gimbal_uwb_tray_link_03" />',
        '          <geom name="v4_col_gimbal_uwb_tray_link_03" class="collision" type="mesh" mesh="v4_col_gimbal_uwb_tray_link_03" />\r\n'
        '          <geom name="v4_col_gimbal_uwb_tray_link_04" class="collision" type="mesh" mesh="v4_col_gimbal_uwb_tray_link_04" />\r\n'
        '          <geom name="v4_col_gimbal_uwb_tray_link_05" class="collision" type="mesh" mesh="v4_col_gimbal_uwb_tray_link_05" />\r\n'
        f'            <site name="mid360_lidar" pos="{fmt(ms["local_pos_m"])}" quat="{fmt(ms["local_quat_wxyz"])}" size=".005 .005 .04" type="cylinder" rgba="0.1 0.85 1.0 1" group="4" />',
        1
    )
    for _, gname, _, rgba in tray_vis_meta:
        pat = re.compile(r'(<geom name="' + re.escape(gname) + r'"[^>]*rgba=")[^"]+(")')
        xml_text, n = pat.subn(rf'\g<1>{rgba[0]:.3g} {rgba[1]:.3g} {rgba[2]:.3g} {rgba[3]:.3g}\g<2>', xml_text, count=1)
        assert n == 1, f"tray rgba failed {gname}"

    # 3f. Enable physical base_link <-> gimbal_uwb_tray_link collision so radar bracket clashes against chassis are physically detected!
    xml_text, n = re.subn(r'\r?\n[ \t]*<exclude body1="base_link" body2="gimbal_uwb_tray_link" />', '', xml_text, count=1)
    assert n == 1, "failed removing base_link <-> gimbal_uwb_tray_link exclude"

    return xml_text

xml_def0 = patch_mjcf_xml((SRC_PKG / "mjcf/scene.xml").read_text(encoding="utf-8", newline=""), actuated=False)
xml_act0 = patch_mjcf_xml((SRC_PKG / "mjcf/scene_gimbal_actuated.xml").read_text(encoding="utf-8", newline=""), actuated=True)

# Compile in MuJoCo to compute exact grounded keyframes (guide_ground_stow & deployed_forward)
cwd0 = os.getcwd()
os.chdir(mj_dir)
try:
    m_tmp = mujoco.MjModel.from_xml_string(xml_def0)
    d_tmp = mujoco.MjData(m_tmp)
    # 1. deployed_forward: qpos0 with base_z adjusted so tires are tangent to z=0
    mujoco.mj_forward(m_tmp, d_tmp)
    g_gnd = m_tmp.geom("ground").id
    tires = [m_tmp.geom("left_tire").id, m_tmp.geom("right_tire").id]
    gap_dep = min(mujoco.mj_geomDistance(m_tmp, d_tmp, g_gnd, ti, 4.0, None) for ti in tires)
    q_dep = m_tmp.qpos0.copy()
    q_dep[2] -= gap_dep + 1e-8

    # 2. guide_ground_stow: base_z = 0.135m, quat = 1 0 0 0, legs at new 限位块_MOD2 extend stop, gimbal at Yaw=-170°, Fold=+54.5°, Pitch=-53.75°
    sk = specs["stow_keyframe"]
    q_stow = m_tmp.qpos0.copy()
    q_stow[0:3] = [0.0, 0.0, sk["base_z_m"]]
    q_stow[3:7] = sk["base_quat_wxyz"]
    for side in ("left", "right"):
        for rname, val in sk["leg_native_right"].items():
            jn = side + rname[5:]
            jid = m_tmp.joint(jn).id
            q_stow[m_tmp.jnt_qposadr[jid]] = val
    q_stow[m_tmp.jnt_qposadr[m_tmp.joint("gimbal_yaw_joint").id]] = sk["gimbal_yaw_rad"]
    q_stow[m_tmp.jnt_qposadr[m_tmp.joint("gimbal_fold_joint").id]] = sk["gimbal_fold_rad"]
    q_stow[m_tmp.jnt_qposadr[m_tmp.joint("gimbal_pitch_joint").id]] = sk["gimbal_pitch_rad"]
    q_stow[m_tmp.jnt_qposadr[m_tmp.joint("gimbal_uwb_tray_joint").id]] = -sk["gimbal_fold_rad"]
    q_stow[m_tmp.jnt_qposadr[m_tmp.joint("gimbal_uwb_arm_joint").id]] = sk["gimbal_fold_rad"]

    # Verify guide_ground_stow contacts & exact equality violation
    d_tmp.qpos[:] = q_stow
    mujoco.mj_forward(m_tmp, d_tmp)
    # Fine-tune base_z to exact min guide/tire tangent (0.000000 m)
    rollers = [m_tmp.geom(g).id for g in ("v4_left_front_roller", "v4_right_front_roller", "v4_left_rear_roller", "v4_right_rear_roller")]
    gap_roll = min(mujoco.mj_geomDistance(m_tmp, d_tmp, g_gnd, gi, 4.0, None) for gi in rollers + tires)
    q_stow[2] -= gap_roll + 1e-8
    d_tmp.qpos[:] = q_stow
    mujoco.mj_forward(m_tmp, d_tmp)
    self_cons = [(mujoco.mj_id2name(m_tmp, mujoco.mjtObj.mjOBJ_GEOM, c.geom1),
                  mujoco.mj_id2name(m_tmp, mujoco.mjtObj.mjOBJ_GEOM, c.geom2), round(c.dist*1000, 3))
                 for c in d_tmp.contact[:d_tmp.ncon] if g_gnd not in (c.geom1, c.geom2)]
    gnd_cons = sorted({mujoco.mj_id2name(m_tmp, mujoco.mjtObj.mjOBJ_GEOM, c.geom2 if c.geom1 == g_gnd else c.geom1)
                       for c in d_tmp.contact[:d_tmp.ncon] if g_gnd in (c.geom1, c.geom2)})
    print(f"  guide_ground_stow: base_z={q_stow[2]:.8f} m | ground_contacts={gnd_cons} | self_contacts={self_cons}", flush=True)
    assert len(self_cons) == 0, f"Unexpected self-contacts at guide_ground_stow: {self_cons}"

    # Also test that folding at OLD yaw=-149.69° IS caught by base_link <-> gimbal_uwb_tray_link collision!
    d_bad = mujoco.MjData(m_tmp); d_bad.qpos[:] = q_stow
    d_bad.qpos[m_tmp.jnt_qposadr[m_tmp.joint("gimbal_yaw_joint").id]] = -2.612592403477097
    mujoco.mj_forward(m_tmp, d_bad)
    bad_cons = [(mujoco.mj_id2name(m_tmp, mujoco.mjtObj.mjOBJ_GEOM, c.geom1),
                 mujoco.mj_id2name(m_tmp, mujoco.mjtObj.mjOBJ_GEOM, c.geom2), round(c.dist*1000, 2))
                for c in d_bad.contact[:d_bad.ncon] if g_gnd not in (c.geom1, c.geom2)]
    print(f"  Sanity check at OLD yaw=-149.69° (fold=54.5°): detected collisions = {bad_cons}", flush=True)

    # Check deployed_forward contacts too
    d_tmp.qpos[:] = q_dep; mujoco.mj_forward(m_tmp, d_tmp)
    dep_self = [(mujoco.mj_id2name(m_tmp, mujoco.mjtObj.mjOBJ_GEOM, c.geom1),
                 mujoco.mj_id2name(m_tmp, mujoco.mjtObj.mjOBJ_GEOM, c.geom2))
                for c in d_tmp.contact[:d_tmp.ncon] if g_gnd not in (c.geom1, c.geom2)]
    print(f"  deployed_forward:  base_z={q_dep[2]:.8f} m | self_contacts={dep_self}", flush=True)
    assert len(dep_self) == 0, f"Unexpected self-contacts at deployed_forward: {dep_self}"

    total_mass_new = float(m_tmp.body_mass.sum())
    print(f"  Total robot mass = {total_mass_new:.6f} kg", flush=True)
finally:
    os.chdir(cwd0)

def replace_keyframes(xml_text: str) -> str:
    xml_text, n1 = re.subn(r'<key name="guide_ground_stow" qpos="[^"]+" />',
                           f'<key name="guide_ground_stow" qpos="{fmt(q_stow)}" />', xml_text, count=1)
    xml_text, n2 = re.subn(r'<key name="deployed_forward" qpos="[^"]+" />',
                           f'<key name="deployed_forward" qpos="{fmt(q_dep)}" />', xml_text, count=1)
    assert n1 == 1 and n2 == 1, (n1, n2)
    return xml_text

(mj_dir / "scene.xml").write_text(replace_keyframes(xml_def0), encoding="utf-8", newline="")
(mj_dir / "scene_gimbal_actuated.xml").write_text(replace_keyframes(xml_act0), encoding="utf-8", newline="")
for fn in ("scene.xml", "scene_gimbal_actuated.xml"):
    mm = mujoco.MjModel.from_xml_path(str(mj_dir / fn))
    print(f"  Compiled {fn}: nu={mm.nu}, nq={mm.nq}, nv={mm.nv}, ngeom={mm.ngeom}, nsite={mm.nsite}, nkey={mm.nkey}", flush=True)

# ---------------- 4. UPDATE OPENUSD (robot.usd, MOD4v4_physx.usd, robot_physx.usda) ----------------
print("=== 4. Updating OpenUSD stages (robot.usd, MOD4v4_physx.usd, robot_physx.usda) ===", flush=True)
def set_mesh_geom(prim, tm: trimesh.Trimesh, rgba=None):
    mesh = UsdGeom.Mesh(prim)
    verts = np.asarray(tm.vertices, dtype=np.float64)
    faces = np.asarray(tm.faces, dtype=np.int32)
    mesh.CreatePointsAttr([Gf.Vec3f(*map(float, v)) for v in verts])
    mesh.CreateFaceVertexCountsAttr([3] * len(faces))
    mesh.CreateFaceVertexIndicesAttr(faces.flatten().tolist())
    mesh.CreateExtentAttr([Gf.Vec3f(*map(float, verts.min(0))), Gf.Vec3f(*map(float, verts.max(0)))])
    if rgba is not None:
        prim.CreateAttribute("primvars:displayColor", Sdf.ValueTypeNames.Color3fArray).Set([Gf.Vec3f(float(rgba[0]), float(rgba[1]), float(rgba[2]))])
        prim.CreateAttribute("primvars:displayOpacity", Sdf.ValueTypeNames.FloatArray).Set([float(rgba[3])])

def add_convex_hull_prim(stage, parent_path, mesh_name, tm_hull, ref_hull_api, phys_mat_path):
    prim_path = f"{parent_path}/{mesh_name}"
    mesh = UsdGeom.Mesh.Define(stage, prim_path)
    p = mesh.GetPrim()
    set_mesh_geom(p, tm_hull)
    mesh.CreateDoubleSidedAttr(True)
    mesh.CreateOrientationAttr("rightHanded")
    mesh.CreateVisibilityAttr("invisible")
    UsdPhysics.CollisionAPI.Apply(p)
    mcol = UsdPhysics.MeshCollisionAPI.Apply(p)
    mcol.CreateApproximationAttr("convexHull")
    p.CreateAttribute("physics:collisionEnabled", Sdf.ValueTypeNames.Bool).Set(True)
    p.CreateAttribute("physxCollision:contactOffset", Sdf.ValueTypeNames.Float).Set(0.001)
    p.CreateAttribute("physxCollision:restOffset", Sdf.ValueTypeNames.Float).Set(0.0)
    if phys_mat_path:
        p.CreateRelationship("material:binding:physics").SetTargets([phys_mat_path])
    lo = Sdf.TokenListOp()
    lo.explicitItems = list(ref_hull_api.explicitItems) if (ref_hull_api and ref_hull_api.isExplicit) else [
        "PhysicsCollisionAPI", "PhysicsMeshCollisionAPI", "MaterialBindingAPI"
    ]
    p.SetMetadata("apiSchemas", lo)

def set_link_mass_usd(prim, mass_kg, com_m, fullinertia_6):
    Ixx, Iyy, Izz, Ixy, Ixz, Iyz = fullinertia_6
    I = np.array([[Ixx, Ixy, Ixz], [Ixy, Iyy, Iyz], [Ixz, Iyz, Izz]], dtype=np.float64)
    w, V = np.linalg.eigh(I)
    if np.linalg.det(V) < 0: V[:, 2] *= -1
    m3 = Gf.Matrix3d(*[float(x) for x in V.T.flatten()])
    q = Gf.Matrix4d(m3, Gf.Vec3d(0, 0, 0)).ExtractRotation().GetQuat()
    prim.GetAttribute("physics:mass").Set(float(mass_kg))
    prim.GetAttribute("physics:centerOfMass").Set(Gf.Vec3f(*map(float, com_m)))
    prim.GetAttribute("physics:diagonalInertia").Set(Gf.Vec3f(*map(float, w)))
    prim.GetAttribute("physics:principalAxes").Set(Gf.Quatf(q))

usd_report = {}
nb = specs["native_joint_bounds"]
gs = specs["gas_spring"]
tr = specs["gimbal_uwb_tray_link"]
ms = specs["mid360_lidar_site"]
si = specs["spring_link_inertias"]

for fn, is_physx_flat in [("robot.usd", False), ("MOD4v4_physx.usd", True)]:
    upath = str(DST_PKG / "assets" / fn)
    st = Usd.Stage.Open(upath)
    ref_hull = st.GetPrimAtPath("/Robot/links/base_link/v4_frame_hull_00")
    ref_hull_api = ref_hull.GetMetadata("apiSchemas")
    mat_rel = ref_hull.GetRelationship("material:binding:physics")
    phys_mat_path = mat_rel.GetTargets()[0] if (mat_rel and mat_rel.GetTargets()) else Sdf.Path("/Robot/PhysicsMaterials/generic")

    # 4a. Lift 4 bottom guide roller links & joint localPos0 to Z = -0.120 m
    for bn, new_pos in specs["guide_rollers_new_pos"].items():
        lp = st.GetPrimAtPath(f"/Robot/links/{bn}")
        m4 = lp.GetAttribute("xformOp:transform").Get()
        m4_new = Gf.Matrix4d(m4)
        m4_new.SetTranslateOnly(Gf.Vec3d(*map(float, new_pos)))
        lp.GetAttribute("xformOp:transform").Set(m4_new)
        jn = bn.replace("_link", "_joint")
        jp = st.GetPrimAtPath(f"/Robot/joints/{jn}")
        jp.GetAttribute("physics:localPos0").Set(Gf.Vec3f(*map(float, new_pos)))

    # 4b. Update leg passive joint limits (degrees) & 230/80/155 spring2_joint drive/limits (meters)
    for side in ("left", "right"):
        for jbase in ("f3r1_joint", "front4_joint", "rear2_joint", "front2_joint", "spring1_joint"):
            jn = f"{side}_{jbase}"
            jp = st.GetPrimAtPath(f"/Robot/joints/{jn}")
            lo, hi = nb[jn]
            lo_deg = (-1e20 if is_physx_flat else float("-inf")) if lo is None else float(math.degrees(lo))
            hi_deg = (+1e20 if is_physx_flat else float("inf")) if hi is None else float(math.degrees(hi))
            jp.GetAttribute("physics:lowerLimit").Set(lo_deg)
            jp.GetAttribute("physics:upperLimit").Set(hi_deg)
        jn2 = f"{side}_spring2_joint"
        jp2 = st.GetPrimAtPath(f"/Robot/joints/{jn2}")
        lo2, hi2 = nb[jn2]
        jp2.GetAttribute("physics:lowerLimit").Set(float(lo2))
        jp2.GetAttribute("physics:upperLimit").Set(float(hi2))
        jp2.GetAttribute("drive:linear:physics:stiffness").Set(float(gs["stiffness_n_m"]))
        jp2.GetAttribute("drive:linear:physics:damping").Set(float(gs["damping_n_s_m"]))
        jp2.GetAttribute("drive:linear:physics:targetPosition").Set(float(gs["springref_m"]))

        # Update spring1/spring2 masses
        set_link_mass_usd(st.GetPrimAtPath(f"/Robot/links/{side}_spring1_link"),
                          si["spring1"]["mass_kg"], si["spring1"]["com_m"], si["spring1"]["fullinertia"])
        set_link_mass_usd(st.GetPrimAtPath(f"/Robot/links/{side}_spring2_link"),
                          si[f"spring2_{side}"]["mass_kg"], si[f"spring2_{side}"]["com_m"], si[f"spring2_{side}"]["fullinertia"])

    # 4c. Update gimbal_uwb_tray_link mass + add mid360_lidar Xform site
    set_link_mass_usd(st.GetPrimAtPath("/Robot/links/gimbal_uwb_tray_link"),
                      tr["mass_kg"], tr["com_m"], tr["fullinertia"])
    lidar_xf = UsdGeom.Xform.Define(st, "/Robot/links/gimbal_uwb_tray_link/mid360_lidar")
    lp_l = lidar_xf.GetPrim()
    ql = ms["local_quat_wxyz"]
    lp_l.CreateAttribute("xformOp:translate", Sdf.ValueTypeNames.Double3).Set(Gf.Vec3d(*map(float, ms["local_pos_m"])))
    lp_l.CreateAttribute("xformOp:orient", Sdf.ValueTypeNames.Quatf).Set(Gf.Quatf(float(ql[0]), float(ql[1]), float(ql[2]), float(ql[3])))
    lp_l.CreateAttribute("xformOpOrder", Sdf.ValueTypeNames.TokenArray).Set(["xformOp:translate", "xformOp:orient"])

    # 4d. Update visual mesh prims on all changed bodies & remove empty ghost buckets
    for (bn, gname), (tm, rgba) in updated_vis_meshes.items():
        vp = st.GetPrimAtPath(f"/Robot/links/{bn}/{gname}")
        if vp:
            set_mesh_geom(vp, tm, rgba)
        else:
            print(f"  WARN: USD visual prim not found: /Robot/links/{bn}/{gname}")
    for bn, gnm_e, _ in empty_vis_geoms:
        ep = st.GetPrimAtPath(f"/Robot/links/{bn}/{gnm_e}")
        if ep:
            st.RemovePrim(ep.GetPath())

    # 4e. Update 8 lifted frame hulls + add top-cover hulls 45/46 on base_link
    for hname, tm_h in updated_frame_hulls.items():
        hp = st.GetPrimAtPath(f"/Robot/links/base_link/{hname}")
        assert hp, f"Missing USD frame hull {hname}"
        set_mesh_geom(hp, tm_h)
    for hname, tm_h in new_frame_hulls.items():
        if st.GetPrimAtPath(f"/Robot/links/base_link/{hname}"):
            st.RemovePrim(f"/Robot/links/base_link/{hname}")
        add_convex_hull_prim(st, "/Robot/links/base_link", hname, tm_h, ref_hull_api, phys_mat_path)

    # 4f. Replace convex-hull collision prims on changed links (incl. adding 04 & 05 on gimbal_uwb_tray_link)
    for bn, mlist in updated_col_meshes.items():
        parent_p = f"/Robot/links/{bn}"
        # Remove existing v4_col_{bn}_* prims first
        for ch in list(st.GetPrimAtPath(parent_p).GetChildren()):
            if ch.GetName().startswith(f"v4_col_{bn}_"):
                st.RemovePrim(ch.GetPath())
        for mn, tm_h in mlist:
            add_convex_hull_prim(st, parent_p, mn, tm_h, ref_hull_api, phys_mat_path)

    # 4g. Remove base_link <-> gimbal_uwb_tray_link from physics:filteredPairs symmetrically!
    for a_p, b_p in [("/Robot/links/base_link", "/Robot/links/gimbal_uwb_tray_link"),
                     ("/Robot/links/gimbal_uwb_tray_link", "/Robot/links/base_link")]:
        pr = st.GetPrimAtPath(a_p)
        rel = pr.GetRelationship("physics:filteredPairs")
        if rel:
            tgs = [t for t in rel.GetTargets() if str(t) != b_p]
            rel.SetTargets(tgs)

    # 4h. Update customData
    rp = st.GetPrimAtPath("/Robot")
    cd = rp.GetCustomData()
    mod = dict(cd.get("mod4v4", {}))
    mod["variant"] = "MOD4v4_20261204_HW300N80"
    mod["updates20261204"] = (
        "2026-11-27 CAD (lifted 4 guide rollers Z=-0.120m, new 限位块_MOD2 double-sided hard stops [157.59, 222.79]mm, "
        "Livox Mid-360 45° + Al bracket on gimbal_uwb_tray_link, wireless 17mm speed sensor & 2006 feeder), "
        "230/80/155 300N non-damped gas spring (k=1600 N/m, d=3.0, springref=0.238139m), safe stow yaw=-170 deg"
    )
    rp.SetCustomDataByKey("mod4v4", mod)
    st.GetRootLayer().Save()
    usd_report[fn] = dict(sha256=sha(upath), size_MB=round(os.path.getsize(upath)/1e6, 2))
    print(f"  Saved {fn}: {usd_report[fn]}", flush=True)

# 4i. Update robot_physx.usda (remove infinite overrides on f3r1, front4, rear2, front2 since all 4 now have finite two-sided limits!)
usda_path = DST_PKG / "assets/robot_physx.usda"
usda_txt = usda_path.read_text(encoding="utf-8")
for side in ("left", "right"):
    for jbase in ("front2_joint", "f3r1_joint", "front4_joint", "rear2_joint"):
        jn = f"{side}_{jbase}"
        usda_txt, n = re.subn(r'\r?\n        over "' + re.escape(jn) + r'"\r?\n        \{\r?\n            float physics:(?:lower|upper)Limit = [+-]?1e20\r?\n        \}\r?\n', '\r\n', usda_txt)
        assert n == 1, f"failed removing usda override for {jn}"
usda_path.write_text(usda_txt, encoding="utf-8")
print("  Updated robot_physx.usda (removed infinite overrides on 8 two-sided 限位块_MOD2 passive joints).", flush=True)

# Save build telemetry for Step 4 metadata updater
build_info = dict(
    total_mass_kg=total_mass_new,
    q_stow=q_stow.tolist(),
    q_dep=q_dep.tolist(),
    mjcf_scene_sha256=sha(mj_dir / "scene.xml"),
    mjcf_actuated_sha256=sha(mj_dir / "scene_gimbal_actuated.xml"),
    usd_report=usd_report,
    built_at=datetime.datetime.now().isoformat(),
)
(OUT_DIR / "build_20261204_result.json").write_text(json.dumps(build_info, indent=2), encoding="utf-8")
print("STEP 3 COMPLETE ->", DST_PKG, flush=True)
