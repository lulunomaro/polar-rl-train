"""MOD4v3-HW300N60-SCUT-V14 (Non-Gimbal) Full-Arena Real-to-Sim + Mid-360 LiDAR + 3-Expert Simulation.

Combines:
  - Non-gimbal MOD4v3 full-mesh CAD plant (`MOD4v3_HW300N60_R3/mjcf/scene.xml`) merged cleanly into
    ALL 12 full arenas (RMUL2027 3v3, RMUC2027 5v5, Proving Ground, Non-Gimbal Showcase, Stairs, Ramps, Flat, Rough)
  - Authentic 400 Hz Real-to-Sim physics (`REAL_NX_1204` default | `ADVERSARIAL_V2` | `WORST_STRESS` | `NOMINAL_CAD`)
  - Unified 3-Expert 50 Hz Policy Router:
      * E0       : Hot-swappable Real-to-Sim Zero-Bonk Flat + Self-Rescue + Gentle Standup Champion (`deliverable/e0.pt`)
      * E_stair  : Automatic Mid-360 perception-guided stair climbing (`StairWarpExpert`, `stair_warp_train_r5/model_008m.pt`)
      * E_jump   : Manual `Space`/`J` perception-guided jump (`JumpWarpPerceptionActor`, `jump_warp_train_r4/model_004m.pt`)
  - Authentic Livox Mid-360 3D LiDAR (`base_link` front-deck mount) + 2 cm ElevationMap + A* WaypointFollower
  - Random Fallen Gentle Standup (`F`), High-Impact Kick Self-Rescue (`K`), Air-Drop (`G`), Spin-Top (`X`), & 50 Hz CSV log!
"""
from __future__ import annotations

from collections import deque
import copy
import json
import math
from pathlib import Path
import sys
import tempfile
import time
import xml.etree.ElementTree as ET

import mujoco as mj
import numpy as np
from scipy.ndimage import label
import torch

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
MOD4V4_ROOT = Path(r"F:\RMPOLAR-RL\MOD4V4_POSTTRAIN_20261204")
DONOR_SRC = MOD4V4_ROOT / "src_donor"
DONOR_WEIGHTS = MOD4V4_ROOT / "deliverable"
WASD_DIR = MOD4V4_ROOT / "maps" / "wasd"
ELEV_DIR = MOD4V4_ROOT / "maps" / "elevation"
RMUL_ASSETS = MOD4V4_ROOT / "assets" / "rmul2027"
REAL_META = ROOT / "real_data" / "real2sim_nx_20261205" / "meta"

for p in (HERE, DONOR_SRC):
    s = str(p)
    if p.is_dir() and s not in sys.path:
        sys.path.insert(0, s)

from eval_and_export_drv2 import PLANT_CONFIGS_V2
from eval_and_export_r2s import (
    ACT_NAMES,
    ACTIVE_JNTS,
    CLOSURE_SITES,
    DELIV_DIR,
    Q_DEF,
    WHEEL_R,
    XML_PATH,
    UnifiedSymmetricE0Export,
)
from jump_warp_model import JumpWarpPerceptionActor
from lidar_nav_planner import ElevationMap, WaypointFollower
from manual_fsm_model import SymmetricE0
from mid360_sensor import LivoxMid360Sensor, Mid360Config
from mid360_stair_nav_detector import Mid360PointCloudNavDetector
from stair_warp_model import StairWarpExpert
from terrain_sensor_4d import EMPTY_JUMP_NP, EMPTY_NP, TerrainSensor4D

SUBSTEPS = 8

PLAYER_SUITES = (
    ("1 · RMUL2027 官方 3v3 全赛场 (Mid360点云+台阶+桥台)", "suite_rmul2027"),
    ("2 · RMUC2027 官方 5v5 全赛场 (Mid360点云+坡道+高地)", "suite_rmuc2027"),
    ("3 · 无云台综合演示场 (单双阶/270桥/380高台/17°坡/小陀螺)", "suite_mod4v3"),
    ("4 · 综合试炼场 · 五车道", "suite_proving"),
    ("5 · 200 mm 单阶 (自动上台阶)", "step_20"),
    ("6 · +25° 斜向 200 mm", "oblique_20"),
    ("7 · -25° 斜向 200 mm", "oblique_20_negative"),
    ("8 · 110 mm 路沿", "curb_11"),
    ("9 · 西入口 400 mm 连续双阶", "rm27_west_400"),
    ("10 · 东入口 400 mm 连续双阶", "rm27_east_400"),
    ("11 · 平地 0~3 m/s (小陀螺/跳跃/自救/缓起立)", "flat"),
    ("12 · L9 崎岖路面", "rough_L9"),
)

PLANT_LABELS = {
    "REAL_NX_1204": "实车辨识 REAL_NX_1204 (默认)",
    "NOMINAL_CAD": "理想名义 NOMINAL_CAD (14.29kg)",
    "REAL_NX_ADVERSARIAL_V2": "极端对抗 ADVERSARIAL_V2 (欠压/偏置/丢包)",
    "REAL_NX_WORST_STRESS": "重压滞后 WORST_STRESS (3+3延迟/弱Kp)",
}

FALLEN_PRESETS = [
    ("belly_rear",   "后摆趴地",   [+2.54, +0.90, +2.54, +0.90],   0.0,    0.0, 180),
    ("belly_front",  "前摆趴地",   [-0.60, -2.35, -0.60, -2.35],   0.0,    0.0, 180),
    ("tail_slump",   "尾倾-32°",   [+0.62, -1.12, +0.68, -1.08], -32.0,    0.0,  60),
    ("nose_slump",   "前倾+34°",   [+1.15, +0.05, +1.15, +0.05], +34.0,    0.0,  60),
    ("asym_side45",  "侧倒-42°",   [+2.60, +1.02, +1.60, -0.15],  -4.0,  -42.0,  70),
    ("side85_left",  "左躺-85°",   [+1.20, -0.35, +1.35, -0.25],  -8.0,  -85.0, 160),
    ("side85_right", "右躺+85°",   [+1.35, -0.25, +1.20, -0.35],  -8.0,  +85.0, 160),
    ("inverted_155", "倒扣+155°",  [+1.50, -0.20, +1.45, -0.25],  -5.0, +155.0, 180),
]

GUIDE_WHEEL_NAMES = tuple(f"guide_wheel_{i:02d}" for i in range(8))


def _load_mod4v3_base_tree() -> ET.ElementTree:
    """Load non-gimbal MOD4v3 scene.xml with absolute meshdir, tactical skybox, and clean geom groups.

    Geom group contract (exact MOD4v4 convention):
      group 2 = MOD4v3 robot visual meshes (rendered, excluded from Mid-360 rays)
      group 5 = MOD4v3 robot collision hulls/tires/guide wheels (hidden in 3D viewer, excluded from Mid-360 rays, full physics!)
      group 3 = static arena collision geoms (hit by Mid-360 rays!)
      group 4 = static arena visual-only CAD meshes (e.g. RMUL2027 .obj, rendered cleanly)
      group 1 = external dynamic obstacles (hit by Mid-360 rays & rendered)
    """
    tree = ET.parse(XML_PATH)
    root = tree.getroot()
    comp = root.find("compiler")
    if comp is None:
        comp = ET.Element("compiler")
        root.insert(0, comp)
    comp.set("meshdir", str((XML_PATH.parent / "assets").resolve()))

    # Enhance lighting & skybox
    vis = root.find("visual")
    if vis is None:
        vis = ET.SubElement(root, "visual")
    hl = vis.find("headlight")
    if hl is None:
        hl = ET.SubElement(vis, "headlight")
    hl.set("ambient", "0.30 0.32 0.36")
    hl.set("diffuse", "0.62 0.64 0.68")
    hl.set("specular", "0.24 0.24 0.26")

    # Set default collision class to group 5 and visual class to group 2
    dflt = root.find("default")
    if dflt is not None:
        for sub in dflt.findall("default"):
            if sub.get("class") == "collision":
                g = sub.find("geom")
                if g is not None:
                    g.set("group", "5")
            elif sub.get("class") == "visual":
                g = sub.find("geom")
                if g is not None:
                    g.set("group", "2")

    wb = root.find("worldbody")
    assert wb is not None
    # Clean studio lights
    for l in list(wb.findall("light")):
        wb.remove(l)
    ET.SubElement(
        wb, "light", pos="0 -3 6", dir="0 0.3 -1", directional="true",
        ambient="0.28 0.30 0.34", diffuse="0.82 0.84 0.88", specular="0.28 0.28 0.30", castshadow="true",
    )
    ET.SubElement(
        wb, "light", pos="5 5 5", dir="-1 -1 -1.2", directional="true",
        diffuse="0.40 0.44 0.48", specular="0.14 0.14 0.18", castshadow="false",
    )

    # Explicitly tag every robot geom (including tires & guide_wheel_00..07 which had group="3"!)
    base_body = wb.find("body[@name='base_link']")
    assert base_body is not None
    for g in base_body.iter("geom"):
        is_vis = (g.get("class") == "visual") or (g.get("contype") == "0" and g.get("conaffinity") == "0")
        if is_vis:
            g.set("group", "2")
        else:
            g.set("group", "5")

    # Add tactical skybox gradient
    asset = root.find("asset")
    if asset is None:
        asset = ET.Element("asset")
        root.insert(1, asset)
    if not any(t.tag == "texture" and t.get("type") == "skybox" for t in asset):
        asset.insert(
            0,
            ET.Element(
                "texture",
                type="skybox",
                builtin="gradient",
                rgb1="0.38 0.54 0.72",
                rgb2="0.10 0.15 0.22",
                width="256",
                height="256",
            ),
        )
    return tree


def _collect_arena_elements(arena_xml: Path) -> tuple[list[ET.Element], list[ET.Element], bool]:
    """Extract non-robot worldbody & asset elements from an official arena XML."""
    aroot = ET.parse(arena_xml).getroot()
    awb = aroot.find("worldbody")
    aasset = aroot.find("asset")
    assert awb is not None

    wb_items: list[ET.Element] = []
    ref_meshes: set[str] = set()
    ref_mats: set[str] = set()
    ref_hfields: set[str] = set()
    has_ground = False

    for ch in awb:
        if ch.tag == "body" and ch.get("name") == "base_link":
            continue
        if ch.tag == "light":
            continue
        clone = copy.deepcopy(ch)
        for el in clone.iter():
            if el.tag == "geom":
                gname = el.get("name") or ""
                if gname == "ground" or el.get("type") == "plane" or "floor" in gname or "prism" in gname:
                    has_ground = True
                if el.get("contype", "1") != "0":
                    el.set("contype", "1")
                    el.set("conaffinity", "3")
                    el.set("group", "3")
                    el.set("solref", "0.0012 1")
                    el.set("friction", "0.9 0.005 0.0001")
                else:
                    el.set("group", "4")
            if el.get("mesh"):
                ref_meshes.add(el.get("mesh"))
            if el.get("material"):
                ref_mats.add(el.get("material"))
            if el.get("hfield"):
                ref_hfields.add(el.get("hfield"))
        wb_items.append(clone)

    asset_items: list[ET.Element] = []
    ref_texs: set[str] = set()
    if aasset is not None:
        for el in aasset:
            if el.tag == "material" and el.get("name") in ref_mats and el.get("texture"):
                ref_texs.add(el.get("texture"))
        for el in aasset:
            name = el.get("name") or ""
            keep = (
                (el.tag == "mesh" and name in ref_meshes)
                or (el.tag == "material" and name in ref_mats)
                or (el.tag == "texture" and name in ref_texs)
                or (el.tag == "hfield" and name in ref_hfields)
            )
            if not keep:
                continue
            aclone = copy.deepcopy(el)
            f_attr = aclone.get("file", "")
            if f_attr:
                norm = f_attr.replace("\\", "/")
                if "assets/rmul2027/" in norm:
                    local_f = RMUL_ASSETS / Path(norm).name
                    aclone.set("file", str(local_f.resolve()))
            asset_items.append(aclone)
    return asset_items, wb_items, has_ground


def _apply_plant_physics(m: mj.MjModel, cfg: dict) -> None:
    """Apply Real-to-Sim hardware parameters (mass, CoM shift, gas spring, damping, friction) in-place."""
    sl_j = mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, "left_spring2_joint")
    sr_j = mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, "right_spring2_joint")
    m.body_ipos[1, 0] += cfg["dx_com"]
    m.body_ipos[1, 1] += cfg["dy_com"]
    m.body_mass[1] *= cfg["base_mass_scale"]
    m.body_inertia[1] *= cfg["base_mass_scale"]
    m.jnt_stiffness[sl_j] *= cfg["gas_spring_l"]
    m.jnt_stiffness[sr_j] *= cfg["gas_spring_r"]
    for jn in ("left_wheel_joint", "right_wheel_joint"):
        va = m.jnt_dofadr[mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, jn)]
        m.dof_damping[va] = cfg["wheel_damping"]
        m.dof_frictionloss[va] = cfg["wheel_frictionloss"]
    for jn in ACTIVE_JNTS[:4]:
        va = m.jnt_dofadr[mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, jn)]
        m.dof_damping[va] = cfg["leg_damping"]
        m.dof_frictionloss[va] = cfg["leg_frictionloss"]
    lw_gid = mj.mj_name2id(m, mj.mjtObj.mjOBJ_GEOM, "left_tire")
    rw_gid = mj.mj_name2id(m, mj.mjtObj.mjOBJ_GEOM, "right_tire")
    if lw_gid >= 0:
        m.geom_friction[lw_gid, 0] = cfg["tire_mu_l"]
    if rw_gid >= 0:
        m.geom_friction[rw_gid, 0] = cfg["tire_mu_r"]
    gnd_gid = mj.mj_name2id(m, mj.mjtObj.mjOBJ_GEOM, "ground")
    if gnd_gid >= 0:
        m.geom_friction[gnd_gid, 0] = 0.5 * (cfg["tire_mu_l"] + cfg["tire_mu_r"])


def _compile_tree(root: ET.Element) -> mj.MjModel:
    xml_str = ET.tostring(root, encoding="unicode")
    with tempfile.NamedTemporaryFile("w", suffix=".xml", delete=False, encoding="utf-8") as tf:
        tf.write(xml_str)
        tmp_path = Path(tf.name)
    try:
        return mj.MjModel.from_xml_path(str(tmp_path))
    finally:
        tmp_path.unlink(missing_ok=True)


def _build_hfield_arena(course: str, npz_path: Path, base_tree: ET.ElementTree, downsample: int = 2) -> tuple[mj.MjModel, dict]:
    zdata = np.load(npz_path)
    xs = zdata["x"].astype(np.float64)
    ys = zdata["y"].astype(np.float64)
    h_full = zdata["height"].astype(np.float64)
    c_full = zdata["ceiling"].astype(np.float64)
    valid = zdata["valid"].astype(bool)

    ds = max(1, int(downsample))
    xs_ds = xs[::ds]
    ys_ds = ys[::ds]
    h_ds = np.where(valid[::ds, ::ds] & np.isfinite(h_full[::ds, ::ds]), h_full[::ds, ::ds], 0.0)
    h_min = float(np.nanmin(h_ds))
    h_max = float(np.nanmax(h_ds))
    h_span = max(0.05, h_max - h_min)
    h_norm = np.clip((h_ds - h_min) / h_span, 0.0, 1.0).astype(np.float32)

    nrow, ncol = h_norm.shape
    rx = 0.5 * float(xs_ds[-1] - xs_ds[0])
    ry = 0.5 * float(ys_ds[-1] - ys_ds[0])
    cx = 0.5 * float(xs_ds[-1] + xs_ds[0])
    cy = 0.5 * float(ys_ds[-1] + ys_ds[0])

    root = base_tree.getroot()
    wb = root.find("worldbody")
    asset = root.find("asset")
    assert wb is not None and asset is not None

    gnd = wb.find("geom[@name='ground']")
    if gnd is not None:
        gnd.set("pos", f"{cx:.3f} {cy:.3f} {h_min - 0.12:.4f}")
        gnd.set("size", f"{rx + 8.0:.1f} {ry + 8.0:.1f} 0.1")
        gnd.set("group", "3")
        gnd.set("contype", "1")
        gnd.set("conaffinity", "3")

    hf_name = f"arena_hf_{course}"
    ET.SubElement(
        asset, "hfield", name=hf_name, nrow=str(nrow), ncol=str(ncol),
        size=f"{rx:.4f} {ry:.4f} {h_span:.4f} 0.2500",
    )
    rgba = "0.24 0.34 0.42 1" if course == "suite_rmuc2027" else "0.38 0.44 0.36 1"
    ET.SubElement(
        wb, "geom", name=f"arena_hf_geom_{course}", type="hfield", hfield=hf_name,
        pos=f"{cx:.4f} {cy:.4f} {h_min:.4f}", rgba=rgba,
        contype="1", conaffinity="3", group="3", solref="0.0012 1", friction="0.9 0.005 0.0001",
    )

    # Low tunnel overhead roofs if present
    low_c = np.isfinite(c_full) & (c_full < 0.45) & valid
    if np.any(low_c):
        lbl, ncomp = label(low_c)
        for cid in range(1, ncomp + 1):
            ys_c, xs_c = np.nonzero(lbl == cid)
            if len(xs_c) < 12:
                continue
            x0, x1 = float(xs[xs_c].min()), float(xs[xs_c].max())
            y0, y1 = float(ys[ys_c].min()), float(ys[ys_c].max())
            z_flr = float(np.nanmedian(h_full[ys_c, xs_c]))
            clr = float(np.nanmedian(c_full[ys_c, xs_c]))
            thick = 0.08
            ET.SubElement(
                wb, "geom", name=f"arena_tunnel_roof_{cid}", type="box",
                pos=f"{0.5*(x0+x1):.4f} {0.5*(y0+y1):.4f} {z_flr + clr + 0.5*thick:.4f}",
                size=f"{max(0.05, 0.5*(x1-x0)):.4f} {max(0.05, 0.5*(y1-y0)):.4f} {0.5*thick:.4f}",
                rgba="0.86 0.62 0.22 0.78", contype="1", conaffinity="3", group="3",
                solref="0.0012 1", friction="0.9 0.005 0.0001",
            )

    m = _compile_tree(root)
    hf_id = mj.mj_name2id(m, mj.mjtObj.mjOBJ_HFIELD, hf_name)
    adr = int(m.hfield_adr[hf_id])
    m.hfield_data[adr : adr + nrow * ncol] = h_norm.ravel()

    meta_json = WASD_DIR / f"{course}.json"
    meta = json.loads(meta_json.read_text(encoding="utf-8")) if meta_json.is_file() else {}
    meta["course"] = course
    meta["hide_group3"] = False
    if "spawns" not in meta or not meta["spawns"]:
        meta["spawns"] = [{"name": "默认起点", "x": 0.0, "y": 0.0, "yaw_deg": 0.0}]
    return m, meta


def _build_mod4v3_showcase() -> tuple[mj.MjModel, dict]:
    """Build 6-zone non-gimbal MOD4v3 showcase matching `suite_mod4v4.npz` exact coordinates."""
    base_tree = _load_mod4v3_base_tree()
    root = base_tree.getroot()
    wb = root.find("worldbody")
    assert wb is not None
    gnd = wb.find("geom[@name='ground']")
    if gnd is not None:
        gnd.set("size", "22 22 0.1")
        gnd.set("group", "3")
        gnd.set("contype", "1")
        gnd.set("conaffinity", "3")
        gnd.set("solref", "0.0012 1")
        gnd.set("friction", "0.9 0.005 0.0001")

    obstacles = [
        dict(name="v3_tunnel_roof", type="box", pos="3.60 10.0 0.300", size="1.60 1.20 0.050",
             rgba="0.90 0.72 0.18 0.78", contype="1", conaffinity="3", group="3", solref="0.0012 1", friction="0.9 0.005 0.0001"),
        dict(name="v3_tunnel_left", type="box", pos="3.60 11.15 0.125", size="1.60 0.05 0.125",
             rgba="0.50 0.56 0.62 1", contype="1", conaffinity="3", group="3", solref="0.0012 1"),
        dict(name="v3_tunnel_right", type="box", pos="3.60 8.85 0.125", size="1.60 0.05 0.125",
             rgba="0.50 0.56 0.62 1", contype="1", conaffinity="3", group="3", solref="0.0012 1"),
        dict(name="v3_plat380", type="box", pos="5.70 6.0 0.19", size="2.50 1.40 0.19",
             rgba="0.82 0.30 0.34 1", contype="1", conaffinity="3", group="3", solref="0.0012 1", friction="0.9 0.005 0.0001"),
        dict(name="v3_bridge270", type="box", pos="3.176 2.0 0.135", size="0.176 1.40 0.135",
             rgba="0.95 0.50 0.14 1", contype="1", conaffinity="3", group="3", solref="0.0012 1", friction="0.9 0.005 0.0001"),
        dict(name="v3_stair200", type="box", pos="4.70 -6.0 0.10", size="2.50 1.40 0.10",
             rgba="0.20 0.58 0.84 1", contype="1", conaffinity="3", group="3", solref="0.0012 1", friction="0.9 0.005 0.0001"),
        dict(name="v3_dbl_step1", type="box", pos="4.70 -10.0 0.10", size="2.50 1.40 0.10",
             rgba="0.18 0.66 0.72 1", contype="1", conaffinity="3", group="3", solref="0.0012 1", friction="0.9 0.005 0.0001"),
        dict(name="v3_dbl_step2", type="box", pos="6.00 -10.0 0.20", size="2.50 1.40 0.20",
             rgba="0.14 0.45 0.68 1", contype="1", conaffinity="3", group="3", solref="0.0012 1", friction="0.9 0.005 0.0001"),
    ]
    s_rad = math.radians(17.0)
    rz_c = 2.0 * math.sin(s_rad) - 0.10 * math.cos(s_rad) - 0.008
    q_ramp = f"{math.cos(-0.5 * s_rad):.6f} 0 {math.sin(-0.5 * s_rad):.6f} 0"
    obstacles.append(
        dict(name="v3_ramp17", type="box", pos=f"9.60 10.0 {rz_c:.5f}", quat=q_ramp, size="2.00 1.30 0.10",
             rgba="0.34 0.72 0.40 1", contype="1", conaffinity="3", group="3", solref="0.0012 1", friction="0.9 0.005 0.0001")
    )
    for ob in obstacles:
        ET.SubElement(wb, "geom", ob)
    m = _compile_tree(root)
    meta = dict(
        course="suite_mod4v3",
        elev_course="suite_mod4v4",
        hide_group3=False,
        spawns=[
            dict(name="200 mm 单阶自动攀爬道 (W直冲自动上台阶)", x=0.0, y=-6.0, yaw_deg=0.0),
            dict(name="400 mm 连续双阶自动攀爬道", x=0.0, y=-10.0, yaw_deg=0.0),
            dict(name="RMUL 270×352 mm 橙色矮桥跳台 (W+Space 跳过)", x=0.2, y=2.0, yaw_deg=0.0),
            dict(name="380 mm 实体高台跳跃道 (W+Space 跳上)", x=0.2, y=6.0, yaw_deg=0.0),
            dict(name="开阔平地 · 小陀螺 X / 倒地缓起立 F / 猛撞 K", x=0.0, y=-2.0, yaw_deg=0.0),
            dict(name="17° 大斜坡道", x=6.0, y=10.0, yaw_deg=0.0),
        ],
    )
    return m, meta


def build_mod4v3_scene(course: str, plant_cfg: dict) -> tuple[mj.MjModel, dict]:
    """Build non-gimbal MOD4v3 MjModel merged into any of the 12 full arenas with Real-to-Sim plant params."""
    if course == "suite_mod4v3":
        m, meta = _build_mod4v3_showcase()
        _apply_plant_physics(m, plant_cfg)
        return m, meta

    base_tree = _load_mod4v3_base_tree()
    if course in ("suite_rmuc2027", "rough_L9"):
        npz_path = ELEV_DIR / f"{course}.npz"
        ds = 2 if course == "suite_rmuc2027" else 1
        m, meta = _build_hfield_arena(course, npz_path, base_tree, downsample=ds)
        _apply_plant_physics(m, plant_cfg)
        return m, meta

    if course == "suite_rmul2027":
        arena_xml = WASD_DIR / "rmul2027_3v3_stiff_v1.xml"
        meta_path = WASD_DIR / "rmul2027_3v3_stiff_v1.json"
    else:
        arena_xml = WASD_DIR / f"{course}_stiff_v1.xml"
        meta_path = WASD_DIR / f"{course}.json"

    meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.is_file() else {}
    meta["course"] = course
    meta["hide_group3"] = (course == "suite_rmul2027")
    if "spawns" not in meta or not meta["spawns"]:
        meta["spawns"] = [{"name": "默认起点", "x": 0.0, "y": 0.0, "yaw_deg": 0.0}]

    asset_items, wb_items, has_ground = _collect_arena_elements(arena_xml)
    root = base_tree.getroot()
    wb = root.find("worldbody")
    asset = root.find("asset")
    assert wb is not None and asset is not None

    if has_ground:
        gnd = wb.find("geom[@name='ground']")
        if gnd is not None:
            wb.remove(gnd)

    existing_assets = {(el.tag, el.get("name")) for el in asset}
    for el in asset_items:
        key = (el.tag, el.get("name"))
        if key not in existing_assets:
            asset.append(el)
            existing_assets.add(key)

    for el in wb_items:
        wb.append(el)

    m = _compile_tree(root)
    _apply_plant_physics(m, plant_cfg)
    return m, meta


def build_ik_bank_v3(cache_path: Path | None = None) -> dict[str, np.ndarray]:
    """Precompute closed-chain standing qpos across heights 0.21..0.43 m for instant spawning on any arena."""
    if cache_path is not None and cache_path.is_file():
        z = np.load(cache_path)
        return {k: z[k] for k in ("heights", "qpos")}

    m = mj.MjModel.from_xml_path(str(XML_PATH))
    d = mj.MjData(m)
    qadr = [m.jnt_qposadr[mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, n)] for n in ACTIVE_JNTS]
    vadr = [m.jnt_dofadr[mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, n)] for n in ACTIVE_JNTS]
    drvs = [
        (m.jnt_qposadr[mj.mj_name2id(m, mj.mjtObj.mjOBJ_JOINT, n)], i)
        for i, n in enumerate(["left_front1_drive_joint", "left_rear1_drive_joint",
                               "right_front1_drive_joint", "right_rear1_drive_joint"])
    ]
    lw = mj.mj_name2id(m, mj.mjtObj.mjOBJ_GEOM, "left_tire")
    rw = mj.mj_name2id(m, mj.mjtObj.mjOBJ_GEOM, "right_tire")

    heights = np.linspace(0.21, 0.43, 45, dtype=np.float64)
    qpos_bank = np.zeros((len(heights), m.nq), dtype=np.float64)
    g_save = m.opt.gravity.copy()
    m.opt.gravity[:] = 0.0
    for k, h_init in enumerate(heights):
        mj.mj_resetData(m, d)
        s = float(np.clip((0.338 - h_init) / 0.30, -0.35, 0.48))
        qf = Q_DEF[0] - s + 0.14
        qr = Q_DEF[1] + s + 0.14
        ql = [qf, qr, qf, qr]
        for _ in range(90):
            d.qpos[0:3] = [0.0, 0.0, 0.65]
            d.qpos[3:7] = [1.0, 0.0, 0.0, 0.0]
            d.qvel[0:6] = 0.0
            for i in range(4):
                d.qpos[qadr[i]] = ql[i]
                d.qvel[vadr[i]] = 0.0
            for dq, src in drvs:
                d.qpos[dq] = ql[src]
            mj.mj_step(m, d)
        d.qvel[:] = 0.0
        mj.mj_forward(m, d)
        d.qpos[2] -= min(float(d.geom_xpos[lw, 2]), float(d.geom_xpos[rw, 2])) - WHEEL_R
        qpos_bank[k] = d.qpos.copy()
    m.opt.gravity[:] = g_save

    # Compute exact achieved standing heights from wheel bottom to base_link
    achieved_h = qpos_bank[:, 2].copy()
    if cache_path is not None:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        np.savez_compressed(cache_path, heights=achieved_h, qpos=qpos_bank)
    return dict(heights=achieved_h, qpos=qpos_bank)


def _geom_vertical_extent(m: mj.MjModel, gids: np.ndarray, xmat: np.ndarray) -> np.ndarray:
    out = np.zeros(len(gids), dtype=np.float64)
    for k, gid in enumerate(gids):
        gt = int(m.geom_type[gid])
        sz = m.geom_size[gid]
        R = xmat[gid].reshape(3, 3)
        if gt == int(mj.mjtGeom.mjGEOM_SPHERE):
            out[k] = float(sz[0])
        elif gt == int(mj.mjtGeom.mjGEOM_CYLINDER):
            nz = float(R[2, 2])
            out[k] = float(sz[0]) * math.sqrt(max(0.0, 1.0 - nz * nz)) + float(sz[1]) * abs(nz)
        elif gt == int(mj.mjtGeom.mjGEOM_CAPSULE):
            nz = float(R[2, 2])
            out[k] = float(sz[0]) + float(sz[1]) * abs(nz)
        else:
            out[k] = float(sz[0]) * abs(float(R[2, 0])) + float(sz[1]) * abs(float(R[2, 1])) + float(sz[2]) * abs(float(R[2, 2]))
    return out


class Mod4v3UnifiedPolicy:
    """Non-Gimbal MOD4v3 Unified 3-Expert Policy Router (`E0` + `E_stair` + `E_jump`)."""

    def __init__(self):
        torch.set_num_threads(1)
        self.e0_policies: dict[str, tuple[str, torch.nn.Module]] = {}
        champ_p = DELIV_DIR / "e0.pt"
        if champ_p.is_file():
            self.e0_policies["RESCUE_NOBONK"] = ("★ Real2Sim平盘+自救+缓起立 (默认)", UnifiedSymmetricE0Export(champ_p).eval())
        alt_p = DELIV_DIR / "e0_drv2_upright_alt.pt"
        if alt_p.is_file():
            self.e0_policies["DRV2_ALT"] = ("仅行驶稳态版 R2S-DR v2", UnifiedSymmetricE0Export(alt_p).eval())
        orig_e0 = DONOR_WEIGHTS / "e0.pt"
        orig_e0b = DONOR_WEIGHTS / "e0_base.pt"
        cal_p = REAL_META / "E0_CALIBRATION.json"
        if orig_e0.is_file() and orig_e0b.is_file() and cal_p.is_file():
            e0_ck = torch.load(orig_e0, map_location="cpu", weights_only=False)
            e0b_ck = torch.load(orig_e0b, map_location="cpu", weights_only=False)
            cal = json.loads(cal_p.read_text(encoding="utf-8"))
            self.e0_policies["ORIG_E0"] = ("原始1124名义基线 ORIG_E0", SymmetricE0().load_e0(e0_ck, e0b_ck).load_calibration(cal).eval())

        self.e0_key = "RESCUE_NOBONK" if "RESCUE_NOBONK" in self.e0_policies else next(iter(self.e0_policies))

        # Load non-gimbal StairWarpExpert (prefer Real-to-Sim post-trained `deliverable/e_stair_r2s.pt` when available!)
        stair_donor_p = DONOR_SRC / "weights" / "stair_donor.pt"
        if not stair_donor_p.is_file():
            stair_donor_p = DONOR_WEIGHTS / "stair_donor.pt"
        r2s_stair_p = DELIV_DIR / "e_stair_r2s.pt"
        stair_ckpt_p = r2s_stair_p if r2s_stair_p.is_file() else (DONOR_SRC / "stair_warp_train_r5" / "model_008m.pt")
        self.stair_ckpt_name = stair_ckpt_p.name
        stair_donor = torch.load(stair_donor_p, map_location="cpu", weights_only=False)
        stair_sd = torch.load(stair_ckpt_p, map_location="cpu", weights_only=False)["actor"]
        has_hs = any(k.startswith("hs_delta.") for k in stair_sd)
        self.stair = StairWarpExpert(stair_donor, enable_hs_residual=has_hs).eval()
        self.stair.load_state_dict(stair_sd, strict=True)

        # Load non-gimbal JumpWarpPerceptionActor (11月24日 dual-core flat + obstacle vault jumper)
        jump_donor_p = DONOR_SRC / "weights" / "jump_r10_donor.pt"
        if not jump_donor_p.is_file():
            jump_donor_p = DONOR_WEIGHTS / "jump_r10_donor.pt"
        jump_ckpt_p = DONOR_SRC / "jump_warp_train_r4" / "model_004m.pt"
        jump_sd = torch.load(jump_ckpt_p, map_location="cpu", weights_only=False)["actor"]
        self.jump = JumpWarpPerceptionActor(jump_donor_p).eval()
        self.jump.load_state_dict(jump_sd, strict=True)

        self.assist = True
        self.reset_history()

    @property
    def e0(self) -> torch.nn.Module:
        return self.e0_policies[self.e0_key][1]

    def set_e0(self, key: str) -> bool:
        if key in self.e0_policies:
            self.e0_key = key
            return True
        return False

    def reset_history(self):
        self.history = None
        self.stair_hold_ticks = 0
        self.jump_active = False
        self.jump_fired = False
        self.jump_is_obstacle_mode = False
        self.jump_ticks = 0
        self.jump_fire_ticks = 0
        self.jump_pulse = 0
        self.jump_seen_air = False
        self.landing_ticks = 0
        self.jump_latched_g = None
        self.jump_fire_dist = None
        self.last_mode = -100.0
        self.route = {"e0": 1.0, "e1": 0.0, "e2": 0.0}

    def request_jump(self) -> bool:
        if self.jump_active:
            return False
        self.jump_active = True
        self.jump_fired = False
        self.jump_is_obstacle_mode = False
        self.jump_ticks = 0
        self.jump_fire_ticks = 0
        self.jump_pulse = 0
        self.jump_seen_air = False
        self.landing_ticks = 0
        self.jump_latched_g = None
        self.jump_fire_dist = None
        return True

    @torch.inference_mode()
    def act(
        self,
        obs: np.ndarray,
        g_step: np.ndarray,
        ceiling: float,
        physical: dict,
        key_held: bool = False,
        g_jump: np.ndarray | None = None,
        allow_experts: bool = True,
    ) -> tuple[np.ndarray, dict[str, float]]:
        gj_raw = EMPTY_JUMP_NP.copy() if g_jump is None else np.asarray(g_jump, dtype=np.float32).copy()
        if not self.jump_active:
            self.jump_latched_g = None
            self.jump_fire_dist = None
            self.jump_is_obstacle_mode = False
        raw_has_obs = bool(gj_raw[0] <= 2.25 and (gj_raw[2] > 0.05 or (gj_raw[1] - gj_raw[0]) > 0.20))
        allow_obs_latch = (not self.jump_fired) or self.jump_is_obstacle_mode
        if self.jump_active and allow_obs_latch and raw_has_obs:
            self.jump_latched_g = gj_raw.copy()
        elif self.jump_active and allow_obs_latch and self.jump_latched_g is not None and not raw_has_obs:
            span_l = max(0.08, float(self.jump_latched_g[1] - self.jump_latched_g[0]))
            self.jump_latched_g = np.array([-0.40, -0.40 + span_l, self.jump_latched_g[2], self.jump_latched_g[3]], dtype=np.float32)
        if self.jump_active and self.jump_fired and not self.jump_is_obstacle_mode:
            gj = EMPTY_JUMP_NP.copy()
            has_jump_obs = False
        else:
            gj = self.jump_latched_g.copy() if (self.jump_active and self.jump_latched_g is not None) else gj_raw
            has_jump_obs = bool(raw_has_obs or (self.jump_active and self.jump_latched_g is not None))

        x = torch.as_tensor(np.asarray(obs, dtype=np.float32)).reshape(1, 35).clone()

        # If robot is genuinely fallen / tipped over, cancel stair/jump experts so E0 self-rescue owns 100% control!
        if not allow_experts:
            self.stair_hold_ticks = 0
            if not self.jump_seen_air:
                self.jump_active = False
                self.jump_fired = False
                self.jump_is_obstacle_mode = False

        v_runup_override = None
        if self.jump_active and not self.jump_fired:
            if has_jump_obs:
                x_coil_chk = x.clone()
                x_coil_chk[:, 3] = min(float(x[0, 3]), 5.0 * 0.255)
                gj_t0 = torch.as_tensor(gj, dtype=torch.float32).reshape(1, 4)
                ready_t, v_run_t = self.jump.fire_ready(x_coil_chk, gj_t0)
                body_still_tall = float(physical.get("body_height", 0.26)) > 0.315 and float(gj[0]) > 0.74
                if (bool(ready_t[0]) and not body_still_tall) or float(gj[0]) <= 0.56 or self.jump_ticks >= 85:
                    self.jump_fired = True
                    self.jump_is_obstacle_mode = True
                    self.jump_fire_ticks = 0
                    self.jump_pulse = 26
                    self.jump_fire_dist = float(gj[0])
                else:
                    v_runup_override = float(v_run_t[0])
            else:
                self.jump_fired = True
                self.jump_is_obstacle_mode = False
                self.jump_fire_ticks = 0
                self.jump_pulse = 12
                self.jump_fire_dist = None
                self.jump_latched_g = None
                gj = EMPTY_JUMP_NP.copy()
                has_jump_obs = False

        x[:, 30] = float((key_held and self.jump_fired) or self.jump_pulse > 0)
        self.jump_pulse = max(0, self.jump_pulse - 1)

        # Velocity-proportional Time-To-Contact (TTC) stair trigger
        # Prevent initial entry while still reversing rapidly (v < -0.35 m/s) so E0 finishes braking first!
        v_wheel_est = 0.5 * (float(x[0, 20]) + float(x[0, 21])) * 10.0 * WHEEL_R
        d_trig = min(2.00, 1.00 + 0.55 * max(0.0, v_wheel_est - 1.15))
        step_ahead = bool(g_step[1] > 0.06 and g_step[0] <= d_trig)
        fwd_intent = float(x[0, 0]) > 0.12
        not_spinning = abs(float(x[0, 2])) < 2.2
        entry_vel_ok = (self.stair_hold_ticks > 0) or (v_wheel_est > -0.35)
        hold_len = 24 if v_wheel_est <= 1.50 else 30
        if allow_experts and not self.jump_active and self.assist and step_ahead and fwd_intent and not_spinning and entry_vel_ok:
            self.stair_hold_ticks = hold_len
        else:
            self.stair_hold_ticks = max(0, self.stair_hold_ticks - 1)
            if not step_ahead and float(x[0, 0]) < 0.18 and self.stair_hold_ticks > 4:
                self.stair_hold_ticks = 4
        if float(x[0, 0]) < -0.05 or not self.assist or self.jump_active or not allow_experts or not not_spinning:
            self.stair_hold_ticks = 0

        if not self.jump_active and not self.stair_hold_ticks and ceiling < 0.36:
            x[:, 3] = min(float(x[0, 3]), 5.0 * 0.22)

        if self.history is None:
            self.history = x[:, None].repeat(1, 12, 1)
        else:
            self.history = torch.cat((self.history[:, 1:], x[:, None]), 1)
        signature = torch.cat((x, self.history.flatten(1)), 1)

        if self.jump_active:
            self.jump_ticks += 1
            if not self.jump_fired:
                x_run = x.clone()
                if v_runup_override is not None:
                    x_run[:, 0] = v_runup_override
                x_run[:, 3] = min(float(x_run[0, 3]), 5.0 * 0.255)
                action = self.e0(x_run)
                self.last_mode = -50.0
                self.route = {"e0": 0.0, "e1": 0.0, "e2": 1.0}
            else:
                self.jump_fire_ticks += 1
                gj_t = torch.as_tensor(gj, dtype=torch.float32).reshape(1, 4)
                fd_t = None if self.jump_fire_dist is None else torch.tensor([self.jump_fire_dist], dtype=torch.float32)
                action, mode = self.jump.action_and_phase(x, self.history.flatten(1), gj_t, fire_dist=fd_t)
                self.last_mode = float(mode[0])
                self.jump_seen_air |= bool(physical["airborne"])
                stable = bool(physical["stable"]) and self.jump_seen_air
                self.landing_ticks = self.landing_ticks + 1 if stable else 0
                self.route = {"e0": 0.0, "e1": 0.0, "e2": 1.0}
                recent_key = bool(x[0, 30] > 0.5 or self.history[:, :, 30].amax() > 0.5)
                max_jticks = 185 if self.jump_is_obstacle_mode else 120
                takeoff_timeout = (self.jump_fire_ticks >= 42) and (not self.jump_seen_air)
                if (self.landing_ticks >= 10 and not recent_key) or takeoff_timeout or self.jump_ticks >= max_jticks:
                    self.jump_active = False
                    self.jump_fired = False
                    self.jump_is_obstacle_mode = False
                    self.jump_latched_g = None
                    self.jump_fire_dist = None
        elif self.stair_hold_ticks > 0:
            action = self.stair(torch.cat((signature, torch.as_tensor(g_step, dtype=torch.float32).reshape(1, 4)), 1))
            self.route = {"e0": 0.0, "e1": 1.0, "e2": 0.0}
        else:
            action = self.e0(x)
            self.route = {"e0": 1.0, "e1": 0.0, "e2": 0.0}

        return action.clamp(-6.0, 6.0)[0].numpy().copy().astype(np.float32), self.route.copy()


def _ingest_points(det: Mid360PointCloudNavDetector, pts_w: np.ndarray, base_pos_w: np.ndarray, z_foot: float) -> None:
    det._tick += 1
    det.last_points_world = pts_w
    det.submap.update(pts_w, float(base_pos_w[0]), float(base_pos_w[1]), float(z_foot))
    if det.prior_map is not None:
        det._update_dynamic_obstacles(pts_w)


class Mod4v3FullNavSimulation:
    """Complete Non-Gimbal MOD4v3 Real-to-Sim + 12-Arena + Mid-360 LiDAR + 3-Expert + Self-Rescue Simulator."""

    def __init__(
        self,
        policy: Mod4v3UnifiedPolicy,
        *,
        plant_key: str = "REAL_NX_1204",
        sensor_mode: str = "mid360_fusion",
        enable_log: bool = True,
    ):
        self.policy = policy
        self.plant_key = plant_key
        self.cfg = PLANT_CONFIGS_V2[plant_key]
        self.sensor_mode = sensor_mode

        self.ik_bank = build_ik_bank_v3(cache_path=ROOT / "cache" / "ik_bank_mod4v3.npz")
        self.mid360_cfg = Mid360Config.from_json(DONOR_SRC / "mid360_extrinsic.json")
        self.mid360_sensor = LivoxMid360Sensor(self.mid360_cfg)
        self.mid360_detector: Mid360PointCloudNavDetector | None = None

        self.m: mj.MjModel | None = None
        self.d: mj.MjData | None = None
        self.scene_meta: dict = {}
        self.course: str = "suite_rmul2027"
        self.elevation: ElevationMap | None = None
        self.terrain_sensor: TerrainSensor4D | None = None
        self._ray_gid = np.zeros(1, dtype=np.int32)
        self.robot_bodies: set[int] = set()
        self.measured_gids: np.ndarray = np.zeros(0, dtype=np.int32)
        self.tire_gids: list[int] = []
        self.last_sensor_origin_w = np.zeros(3, dtype=np.float32)

        # Operator controls
        self.max_vx: float = 1.4
        self.max_wz: float = 2.2
        self.target_h: float = 0.28
        self.spin_mode: bool = False
        self.spin_dir: float = 1.0
        self.spin_speed: float = 6.0
        self.spin_ref_yaw: float = 0.0
        self.kick_strength: float = 1.0
        self.standup_delay_s: float = 0.45

        self.cmd_vx: float = 0.0
        self.cmd_wz: float = 0.0
        self.cmd_h: float = 0.28
        self.raw_keys: set[str] = set()
        self.last_g = EMPTY_NP.copy()
        self.last_g_jump = EMPTY_JUMP_NP.copy()
        self.ceiling: float = float("inf")
        self.jump_z_ref: float | None = None
        self.route = {"e0": 1.0, "e1": 0.0, "e2": 0.0}
        self.closure_mm: float = 0.0
        self.steps: int = 0
        self.paused: bool = False
        self.rng = np.random.default_rng()

        # Navigation
        self.follower: WaypointFollower | None = None
        self.planned_path: list[tuple[float, float]] = []
        self.nav_goal: tuple[float, float] | None = None
        self.nav_speed: float = 1.0
        self.replan_count: int = 0

        # Self-rescue / fallen standup state
        self.wait_limp_ticks: int = 0
        self.event_label: str = "就绪 · 平盘/小陀螺/上台阶/跳跃/自救"
        self.event_start_step: int = 0
        self.event_standup_time_s: float | None = None
        self.event_need_standup: bool = False
        self.upright_streak: int = 0
        self.impact_arrow: tuple[np.ndarray, np.ndarray, float] | None = None
        self.last_metrics: dict = dict(
            route="E0", vx=0.0, wz=0.0, body_height=0.28, pitch_deg=0.0, roll_deg=0.0,
            qdw=0.0, tau_leg=0.0, clos_mm=0.0, airborne=False, up_now=True,
        )
        self.hist_pitch = deque(maxlen=150)
        self.hist_qdw = deque(maxlen=150)

        # 50 Hz CSV telemetry log
        self.log_fp = None
        self.log_path: Path | None = None
        if enable_log:
            log_dir = ROOT / "logs"
            log_dir.mkdir(parents=True, exist_ok=True)
            self.log_path = log_dir / f"full_play_{time.strftime('%Y%m%d_%H%M%S')}.csv"
            self.log_fp = self.log_path.open("w", encoding="utf-8", newline="")
            self.log_fp.write("step,t_s,course,plant,e0_key,route,cmd_vx,cmd_wz,cmd_h,vx,wz,body_h,pitch_deg,roll_deg,qdw,tau_leg,clos_mm\n")

    def close_log(self):
        if self.log_fp is not None:
            try:
                self.log_fp.flush()
                self.log_fp.close()
            except Exception:
                pass
            self.log_fp = None

    def _resolve_indices(self):
        self.qadr = [self.m.jnt_qposadr[mj.mj_name2id(self.m, mj.mjtObj.mjOBJ_JOINT, n)] for n in ACTIVE_JNTS]
        self.vadr = [self.m.jnt_dofadr[mj.mj_name2id(self.m, mj.mjtObj.mjOBJ_JOINT, n)] for n in ACTIVE_JNTS]
        self.aids = [mj.mj_name2id(self.m, mj.mjtObj.mjOBJ_ACTUATOR, n) for n in ACT_NAMES]
        self.drvs = [
            (self.m.jnt_qposadr[mj.mj_name2id(self.m, mj.mjtObj.mjOBJ_JOINT, n)], i)
            for i, n in enumerate(["left_front1_drive_joint", "left_rear1_drive_joint",
                                   "right_front1_drive_joint", "right_rear1_drive_joint"])
        ]
        self.s_pairs = [
            (mj.mj_name2id(self.m, mj.mjtObj.mjOBJ_SITE, a), mj.mj_name2id(self.m, mj.mjtObj.mjOBJ_SITE, b))
            for a, b in CLOSURE_SITES
        ]
        self.base_id = mj.mj_name2id(self.m, mj.mjtObj.mjOBJ_BODY, "base_link")
        self.robot_bodies = {int(self.base_id)}
        changed = True
        while changed:
            changed = False
            for b in range(1, self.m.nbody):
                if int(self.m.body_parentid[b]) in self.robot_bodies and b not in self.robot_bodies:
                    self.robot_bodies.add(b)
                    changed = True

        self.tire_gids = [
            mj.mj_name2id(self.m, mj.mjtObj.mjOBJ_GEOM, "left_tire"),
            mj.mj_name2id(self.m, mj.mjtObj.mjOBJ_GEOM, "right_tire"),
        ]
        gids = list(self.tire_gids)
        for gn in GUIDE_WHEEL_NAMES:
            gid = mj.mj_name2id(self.m, mj.mjtObj.mjOBJ_GEOM, gn)
            if gid >= 0:
                gids.append(gid)
        self.measured_gids = np.array(gids, dtype=np.int32)

        self.q_off = np.array(self.cfg["q_zero_off"], dtype=np.float64)
        self.total_mass = float(self.m.body_mass[list(self.robot_bodies)].sum())
        self.slope_fx = self.total_mass * 9.81 * math.sin(math.radians(self.cfg["slope_deg"]))
        self.imu_p_rad = math.radians(self.cfg["imu_pitch_deg"])
        self.imu_r_rad = math.radians(self.cfg["imu_roll_deg"])

    def load_scene(self, course: str, spawn_idx: int = 0, height: float | None = None) -> dict:
        self.course = course
        self.cfg = PLANT_CONFIGS_V2[self.plant_key]
        self.m, self.scene_meta = build_mod4v3_scene(course, self.cfg)
        self.d = mj.MjData(self.m)
        self._resolve_indices()

        elev_key = self.scene_meta.get("elev_course", course)
        elev_npz = ELEV_DIR / f"{elev_key}.npz"
        self.elevation = ElevationMap(elev_npz)
        self.terrain_sensor = TerrainSensor4D(self.elevation)
        self.mid360_detector = Mid360PointCloudNavDetector(
            prior_map=None if self.sensor_mode == "mid360_online" else self.elevation,
            config=self.mid360_cfg,
            mode="online_pc" if self.sensor_mode == "mid360_online" else "fusion",
        )
        if height is not None:
            self.target_h = float(height)
        self.reset_at_spawn(spawn_idx)
        return self.scene_meta

    def set_plant(self, plant_key: str, keep_course: bool = True) -> None:
        if plant_key not in PLANT_CONFIGS_V2:
            return
        self.plant_key = plant_key
        self.cfg = PLANT_CONFIGS_V2[plant_key]
        if keep_course and self.m is not None:
            x, y, yaw = self.pose()
            self.m, self.scene_meta = build_mod4v3_scene(self.course, self.cfg)
            self.d = mj.MjData(self.m)
            self._resolve_indices()
            self._spawn_standing_at(x, y, yaw)
            self.event_label = f"切换模型: {plant_key}"

    def ground_z(self, x: float, y: float, z_top: float | None = None) -> float:
        if self.elevation is not None:
            h = float(self.elevation.sample(x, y))
            if np.isfinite(h):
                return h
        if self.m is None or self.d is None:
            return 0.0
        dist = mj.mj_ray(
            self.m, self.d,
            np.array([float(x), float(y), float(z_top or 4.0)], dtype=np.float64),
            np.array([0.0, 0.0, -1.0], dtype=np.float64),
            np.array([0, 0, 0, 1, 0, 0], dtype=np.uint8),
            True, -1, self._ray_gid,
        )
        return float((z_top or 4.0) - dist) if dist >= 0 else 0.0

    def _reset_r2s_buffers(self, is_fallen: bool = False):
        q_enc0 = np.array([self.d.qpos[self.qadr[i]] + self.q_off[i] for i in range(4)], dtype=np.float64)
        a0 = np.zeros(6, dtype=np.float32)
        if is_fallen:
            a0[:4] = np.clip((((q_enc0 - Q_DEF[:4] + math.pi) % (2.0 * math.pi) - math.pi) * 2.0), -6.0, 6.0)
        self.act_fifo = [a0.copy() for _ in range(10)]
        self.tau_fifo = [np.zeros(6, dtype=np.float64) for _ in range(8)]
        self.p_des_hold = q_enc0.copy()
        self.wh_tau_filt = np.zeros(2, dtype=np.float64)
        self.gyro_filt = self.d.qvel[3:6].copy()
        self.prev_a = a0.copy()
        self.last_sensor = None

    def _warmup_mid360(self) -> None:
        if self.sensor_mode == "prior_only" or self.mid360_detector is None or self.m is None or self.d is None:
            return
        z_foot = self.ground_z(float(self.d.qpos[0]), float(self.d.qpos[1]))
        R_wb = self.d.xmat[self.base_id].reshape(3, 3)
        for _ in range(3):
            sc = self.mid360_sensor.scan(self.m, self.d, self.d.qpos[:3], R_wb, n_rays=3600)
            self.last_sensor_origin_w = sc["sensor_origin_w"]
            _ingest_points(self.mid360_detector, sc["points_world"], self.d.qpos[:3], z_foot)

    def _spawn_standing_at(self, x: float, y: float, yaw: float) -> None:
        h_req = float(np.clip(self.target_h, 0.225, 0.42))
        i_h = int(np.argmin(np.abs(self.ik_bank["heights"] - h_req)))
        q_pose = self.ik_bank["qpos"][i_h].copy()
        gz = self.ground_z(x, y)

        self.d.qpos[:] = q_pose
        self.d.qpos[0] = x
        self.d.qpos[1] = y
        self.d.qpos[2] = gz + float(self.ik_bank["heights"][i_h]) + 0.002
        self.d.qpos[3:7] = [math.cos(0.5 * yaw), 0.0, 0.0, math.sin(0.5 * yaw)]
        self.d.qvel[:] = 0.0
        self.d.ctrl[:] = 0.0
        self.d.xfrc_applied[:] = 0.0
        mj.mj_forward(self.m, self.d)

        self.policy.reset_history()
        self._reset_r2s_buffers(is_fallen=False)
        self.cmd_vx = 0.0
        self.cmd_wz = 0.0
        self.cmd_h = h_req
        self.spin_mode = False
        self.spin_ref_yaw = yaw
        self.raw_keys = set()
        self.follower = None
        self.planned_path = []
        self.nav_goal = None
        self.jump_z_ref = None
        self.wait_limp_ticks = 0
        self.event_need_standup = False
        self.event_standup_time_s = None
        self.upright_streak = 0
        self.impact_arrow = None
        self.last_g = EMPTY_NP.copy()
        self.last_g_jump = EMPTY_JUMP_NP.copy()
        self.ceiling = float("inf")
        self.route = {"e0": 1.0, "e1": 0.0, "e2": 0.0}

        self.mid360_sensor.reset()
        if self.mid360_detector is not None:
            self.mid360_detector.reset(x, y)
            self._warmup_mid360()

    def reset_at_spawn(self, spawn_idx: int = 0) -> dict:
        spawns = self.scene_meta.get("spawns", [{"name": "默认起点", "x": 0.0, "y": 0.0, "yaw_deg": 0.0}])
        spawn = spawns[int(np.clip(spawn_idx, 0, len(spawns) - 1))]
        x = float(spawn["x"])
        y = float(spawn["y"])
        yaw = math.radians(float(spawn.get("yaw_deg", 0.0)))
        self._spawn_standing_at(x, y, yaw)
        self.event_label = f"已复位: {spawn.get('name', '默认起点')}"
        return spawn

    def trigger_fallen(self, preset_key: str = "RANDOM") -> str:
        """Drop robot into a random or preset fallen pose right onto current terrain elevation for gentle standup!"""
        x, y, yaw = self.pose()
        gz = self.ground_z(x, y)
        if preset_key == "RANDOM":
            _, label, ql, p_deg, r_deg, settle_n = FALLEN_PRESETS[int(self.rng.integers(0, len(FALLEN_PRESETS)))]
            yaw = float(self.rng.uniform(-math.pi, math.pi))
        else:
            row = next((r for r in FALLEN_PRESETS if r[0] == preset_key), FALLEN_PRESETS[0])
            _, label, ql, p_deg, r_deg, settle_n = row

        mj.mj_resetData(self.m, self.d)
        pr, rr = math.radians(p_deg), math.radians(r_deg)
        cp, sp = math.cos(pr / 2), math.sin(pr / 2)
        cr, sr = math.cos(rr / 2), math.sin(rr / 2)
        cy, sy = math.cos(yaw / 2), math.sin(yaw / 2)
        # Yaw * Pitch * Roll quaternion
        q_pr = np.array([cr * cp, sr * cp, cr * sp, -sr * sp])
        q_y = np.array([cy, 0.0, 0.0, sy])
        w1, x1, y1, z1 = q_y
        w2, x2, y2, z2 = q_pr
        quat = np.array([
            w1 * w2 - x1 * x2 - y1 * y2 - z1 * z2,
            w1 * x2 + x1 * w2 + y1 * z2 - z1 * y2,
            w1 * y2 - x1 * z2 + y1 * w2 + z1 * x2,
            w1 * z2 + x1 * y2 - y1 * x2 + z1 * w2,
        ])
        quat /= max(1e-9, float(np.linalg.norm(quat)))

        # Close kinematic loop cleanly in zero-g, then settle onto local terrain gz
        g_save = self.m.opt.gravity.copy()
        self.m.opt.gravity[:] = 0.0
        for _ in range(75):
            self.d.qpos[0:3] = [x, y, gz + 0.58]
            self.d.qpos[3:7] = quat
            self.d.qvel[0:6] = 0.0
            for i in range(4):
                self.d.qpos[self.qadr[i]] = ql[i]
                self.d.qvel[self.vadr[i]] = 0.0
            for dq, src in self.drvs:
                self.d.qpos[dq] = ql[src]
            mj.mj_step(self.m, self.d)
        self.m.opt.gravity[:] = g_save
        self.d.qvel[:] = 0.0
        mj.mj_forward(self.m, self.d)
        # Drop height to just above terrain gz and settle passively
        lowest_z = float(self.d.geom_xpos[self.measured_gids, 2].min()) - 0.06
        self.d.qpos[2] -= max(0.0, lowest_z - (gz + 0.03))
        mj.mj_forward(self.m, self.d)
        self.d.ctrl[:] = 0.0
        for _ in range(settle_n):
            mj.mj_step(self.m, self.d)
        self.d.qvel[:] = 0.0
        mj.mj_forward(self.m, self.d)

        self.policy.reset_history()
        self._reset_r2s_buffers(is_fallen=True)
        self.spin_mode = False
        self.follower = None
        self.planned_path = []
        self.nav_goal = None
        self.cmd_vx = 0.0
        self.cmd_wz = 0.0
        self.wait_limp_ticks = int(round(self.standup_delay_s / 0.02))
        self.event_label = f"随机倒地缓起立: {label} (倒地静止 {self.standup_delay_s:.2f}s 后起立)"
        self.event_start_step = self.steps + self.wait_limp_ticks
        self.event_standup_time_s = None
        self.event_need_standup = True
        self.upright_streak = 0
        return self.event_label

    def trigger_kick(self, direction: str = "RANDOM") -> str:
        """Apply a high-impact velocity + angular impulse kick for self-rescue testing."""
        self.wait_limp_ticks = 0
        self.policy.jump_active = False
        self.policy.stair_hold_ticks = 0
        r = self.d.xmat[self.base_id].reshape(3, 3)
        fwd = r[:, 0].copy()
        left = r[:, 1].copy()
        s = float(self.kick_strength)
        if direction == "RANDOM":
            ang = float(self.rng.uniform(-math.pi, math.pi))
            dv_vec = (math.cos(ang) * fwd + math.sin(ang) * left) * float(self.rng.uniform(1.3, 2.2)) * s
            dwy = float(self.rng.uniform(-5.5, 5.5)) * s
            dwx = float(self.rng.uniform(-4.5, 4.5)) * s
            lbl = f"随机猛撞 ({math.degrees(ang):+.0f}°, {s:.1f}x)"
        elif direction == "FRONT":
            dv_vec = -fwd * 1.9 * s; dwy = -5.0 * s; dwx = 0.0; lbl = f"正面撞击 ({s:.1f}x)"
        elif direction == "BACK":
            dv_vec = fwd * 1.9 * s; dwy = +5.0 * s; dwx = 0.0; lbl = f"追尾猛撞 ({s:.1f}x)"
        else:
            sgn = 1.0 if direction == "LEFT" else -1.0
            dv_vec = sgn * left * 1.7 * s; dwy = 0.0; dwx = -sgn * 4.5 * s; lbl = f"侧向撞击 ({s:.1f}x)"

        self.d.qvel[0:3] += dv_vec
        self.d.qvel[3] += dwx
        self.d.qvel[4] += dwy
        p0 = self.d.xpos[self.base_id].copy() + np.array([0.0, 0.0, 0.08])
        arrow_vec = dv_vec / max(1e-6, float(np.linalg.norm(dv_vec))) * 0.65
        self.impact_arrow = (p0 - arrow_vec, p0, time.monotonic() + 1.0)
        self.event_label = f"高冲击自救: {lbl}"
        self.event_need_standup = False
        return self.event_label

    def trigger_airdrop(self) -> str:
        """Toss robot 0.70 m above local terrain with random tumble for mid-air landing self-rescue."""
        x, y, _ = self.pose()
        gz = self.ground_z(x, y)
        self.wait_limp_ticks = 0
        self.policy.jump_active = False
        self.policy.stair_hold_ticks = 0
        self.d.qpos[2] = gz + 0.72
        self.d.qvel[0:3] = [float(self.rng.uniform(-0.8, 0.8)), float(self.rng.uniform(-0.8, 0.8)), 0.35]
        self.d.qvel[3:6] = [float(self.rng.uniform(-3.5, 3.5)), float(self.rng.uniform(-4.0, 4.0)), float(self.rng.uniform(-2.0, 2.0))]
        mj.mj_forward(self.m, self.d)
        self.event_label = "高空抛落翻滚自救 (0.72 m)"
        self.event_start_step = self.steps
        self.event_standup_time_s = None
        self.event_need_standup = True
        self.upright_streak = 0
        return self.event_label

    def pose(self) -> tuple[float, float, float]:
        r = self.d.xmat[self.base_id].reshape(3, 3)
        return float(self.d.qpos[0]), float(self.d.qpos[1]), math.atan2(float(r[1, 0]), float(r[0, 0]))

    def measure(self) -> dict:
        r = self.d.xmat[self.base_id].reshape(3, 3)
        pitch = math.asin(float(np.clip(-r[2, 0], -1.0, 1.0)))
        roll = math.atan2(float(r[2, 1]), float(r[2, 2]))

        gids = self.measured_gids
        points = self.d.geom_xpos[gids]
        ext = _geom_vertical_extent(self.m, gids, self.d.geom_xmat)
        lowest = points[:, 2] - ext

        loads = np.zeros(2, dtype=np.float64)
        ground_contacts = 0.0
        contact_force = np.zeros(6, dtype=np.float64)
        tire_index = {int(g): i for i, g in enumerate(self.tire_gids)}
        for i in range(self.d.ncon):
            c = self.d.contact[i]
            a, b = int(c.geom[0]), int(c.geom[1])
            a_rob = int(self.m.geom_bodyid[a]) in self.robot_bodies
            b_rob = int(self.m.geom_bodyid[b]) in self.robot_bodies
            if a_rob == b_rob:
                continue
            mj.mj_contactForce(self.m, self.d, i, contact_force)
            world = c.frame.reshape(3, 3).T @ contact_force[:3]
            ground_contacts += float(np.linalg.norm(world))
            if a in tire_index:
                loads[tire_index[a]] -= world[2]
            if b in tire_index:
                loads[tire_index[b]] += world[2]

        ground = self.ground_z(float(self.d.qpos[0]), float(self.d.qpos[1]))
        vx = float(np.dot(self.d.qvel[:2], r[:2, 0]) / max(0.01, np.linalg.norm(r[:2, 0])))
        airborne = (ground_contacts < 1.0) and (float(lowest.min()) - ground > 0.006)
        stable = (
            float(loads.min()) > 5.0
            and abs(pitch) < math.radians(10.0)
            and abs(roll) < math.radians(8.0)
            and abs(float(self.d.qvel[2])) < 0.35
            and float(np.linalg.norm(self.d.qvel[3:5])) < 0.8
        )
        return dict(
            pitch=pitch,
            roll=roll,
            vx=vx,
            lowest=float(lowest.min()),
            tire_low=float(lowest[:2].min()),
            ground=ground,
            loads=loads,
            airborne=airborne,
            stable=stable,
            closure_mm=self.closure_mm,
            body_height=float(self.d.qpos[2]) - ground,
        )

    def request_jump(self) -> bool:
        self.spin_mode = False
        return self.policy.request_jump()

    def toggle_spin(self, ref_yaw: float | None = None) -> bool:
        self.spin_mode = not self.spin_mode
        if self.spin_mode:
            self.follower = None
            self.nav_goal = None
            _, _, yaw = self.pose()
            self.spin_ref_yaw = float(yaw if ref_yaw is None else ref_yaw)
            self.event_label = f"小陀螺启动 ({self.spin_dir * self.spin_speed:+.1f} rad/s · WASD可陀螺平移)"
        else:
            self.event_label = "小陀螺停止 · 平盘直行"
        return self.spin_mode

    def navigate_to(self, x: float, y: float, speed: float = 1.0):
        px, py, _ = self.pose()
        self.spin_mode = False
        self.nav_goal = (float(x), float(y))
        self.nav_speed = float(speed)
        dyn_blk = (
            self.mid360_detector.dyn_blocked
            if (self.mid360_detector is not None and self.mid360_detector.last_dyn_cells_count > 0)
            else None
        )
        self.planned_path = self.elevation.plan((px, py), (x, y), dynamic_blocked=dyn_blk)
        self.follower = WaypointFollower(self.planned_path, speed)
        return self.planned_path

    def _build_obs(self, cmd_vx: float, cmd_wz: float, cmd_h: float, limp_now: bool) -> np.ndarray:
        r = self.d.xmat[self.base_id].reshape(3, 3)
        g_true = r.T @ np.array([0.0, 0.0, -1.0])
        cp, sp = math.cos(self.imu_p_rad), math.sin(self.imu_p_rad)
        cr, sr = math.cos(self.imu_r_rad), math.sin(self.imu_r_rad)
        r_bias = np.array([[cp, 0.0, sp], [0.0, 1.0, 0.0], [-sp, 0.0, cp]]) @ np.array([[1.0, 0.0, 0.0], [0.0, cr, -sr], [0.0, sr, cr]])
        g_obs = r_bias @ g_true

        q_enc = np.array([self.d.qpos[self.qadr[i]] + self.q_off[i] - Q_DEF[i] for i in range(4)], dtype=np.float64)
        qd_enc = np.array([self.d.qvel[self.vadr[i]] for i in range(6)], dtype=np.float64) * 0.1
        sensor_now = np.concatenate([self.gyro_filt * 0.5, g_obs, q_enc, np.zeros(2), qd_enc]).astype(np.float32)

        if self.last_sensor is not None and self.cfg["drop_prob"] > 0.0 and self.rng.random() < self.cfg["drop_prob"]:
            sensor_used = self.last_sensor
        else:
            sensor_used = sensor_now
        self.last_sensor = sensor_used

        obs = np.zeros(35, dtype=np.float32)
        obs[0] = 0.0 if limp_now else float(cmd_vx)
        obs[2] = 0.0 if limp_now else float(cmd_wz)
        obs[3] = 5.0 * float(cmd_h)
        obs[4:22] = sensor_used
        obs[22:28] = self.prev_a
        obs[28] = 1.0
        return obs

    def step(
        self,
        pressed: set[str],
        command: tuple[float, float] | None = None,
        cam_fwd_yaw: float | None = None,
    ) -> None:
        if self.paused or self.m is None or self.d is None:
            return
        keys = set(pressed)
        rising = keys - self.raw_keys
        if "space" in rising or "j" in rising:
            self.request_jump()
        if "t" in rising:
            self.policy.assist = not self.policy.assist
        if "x" in rising:
            self.toggle_spin(ref_yaw=cam_fwd_yaw)
        if "v" in rising:
            self.spin_dir *= -1.0
        self.raw_keys = keys

        x, y, yaw = self.pose()
        meas = self.measure()
        z_foot_est = float(meas["tire_low"]) if not meas["airborne"] else self.ground_z(x, y)

        # Live Livox Mid-360 3D LiDAR raycast (25 Hz)
        if self.sensor_mode in ("mid360_fusion", "mid360_online") and self.mid360_detector is not None:
            if self.steps % 2 == 0:
                R_wb = self.d.xmat[self.base_id].reshape(3, 3)
                sc = self.mid360_sensor.scan(self.m, self.d, self.d.qpos[:3], R_wb, n_rays=3200)
                self.last_sensor_origin_w = sc["sensor_origin_w"]
                _ingest_points(self.mid360_detector, sc["points_world"], self.d.qpos[:3], z_foot_est)
            if self.follower is not None and not self.follower.done and self.nav_goal is not None and self.steps % 8 == 0:
                if self.mid360_detector.is_path_blocked(self.planned_path, x, y):
                    try:
                        self.planned_path = self.elevation.plan((x, y), self.nav_goal, dynamic_blocked=self.mid360_detector.dyn_blocked)
                        self.follower = WaypointFollower(self.planned_path, self.nav_speed)
                        self.replan_count += 1
                    except ValueError:
                        pass

        # Q/E stance height adjustment
        self.target_h = float(np.clip(self.target_h + 0.0024 * (int("e" in keys) - int("q" in keys)), 0.225, 0.42))

        if not self.policy.jump_active:
            self.jump_z_ref = None
        elif self.jump_z_ref is None:
            self.jump_z_ref = z_foot_est

        # Sample 4D terrain features (`g_step`, `g_jump`, `ceiling`)
        if self.sensor_mode in ("mid360_fusion", "mid360_online") and self.mid360_detector is not None:
            self.last_g, self.ceiling, _ = self.mid360_detector.sample(x, y, yaw, z_foot=z_foot_est)
            self.last_g_jump = self.mid360_detector.sample_jump(x, y, yaw, z_ref=self.jump_z_ref, z_foot=z_foot_est)
        elif self.terrain_sensor is not None:
            self.last_g, self.ceiling, _ = self.terrain_sensor.sample(x, y, yaw)
            self.last_g_jump = self.terrain_sensor.sample_jump(x, y, yaw, z_ref=self.jump_z_ref)
        else:
            self.last_g = EMPTY_NP.copy()
            self.last_g_jump = EMPTY_JUMP_NP.copy()
            self.ceiling = float("inf")

        limp_now = self.wait_limp_ticks > 0
        if limp_now:
            self.wait_limp_ticks -= 1
            self.cmd_vx = 0.0
            self.cmd_wz = 0.0
        elif command is not None:
            self.cmd_vx, self.cmd_wz = float(command[0]), float(command[1])
        else:
            manual = bool(keys & {"w", "a", "s", "d"})
            if manual:
                self.follower = None
                self.nav_goal = None

            if self.follower is not None:
                goal_vx, goal_wz = self.follower.command(x, y, yaw)
                self.cmd_vx += (float(goal_vx) - self.cmd_vx) / 7.0
                self.cmd_wz += (float(goal_wz) - self.cmd_wz) / 6.0
            elif self.spin_mode:
                # Full Spin-Top + omnidirectional WASD translation relative to camera/reference heading!
                fwd = int("w" in keys) - int("s" in keys)
                lat = int("a" in keys) - int("d" in keys)
                ref = float(cam_fwd_yaw if cam_fwd_yaw is not None else self.spin_ref_yaw)
                v_scale = min(0.85, self.max_vx)
                vx_w = (fwd * math.cos(ref) - lat * math.sin(ref)) * v_scale
                vy_w = (fwd * math.sin(ref) + lat * math.cos(ref)) * v_scale
                # Project world-frame desired translation onto instantaneous spinning chassis heading (no LPF lag!)
                self.cmd_vx = float(np.clip(vx_w * math.cos(yaw) + vy_w * math.sin(yaw), -0.95, 0.95))
                goal_wz = self.spin_dir * self.spin_speed
                self.cmd_wz += (goal_wz - self.cmd_wz) / 4.5
            else:
                fwd = int("w" in keys) - int("s" in keys)
                lat = int("a" in keys) - int("d" in keys)
                goal_vx = fwd * self.max_vx
                goal_wz = lat * self.max_wz
                self.cmd_vx += (goal_vx - self.cmd_vx) / 6.0
                self.cmd_wz += (goal_wz - self.cmd_wz) / 5.0
                if abs(self.cmd_vx) < 1e-3 and goal_vx == 0.0:
                    self.cmd_vx = 0.0
                if abs(self.cmd_wz) < 1e-3 and goal_wz == 0.0:
                    self.cmd_wz = 0.0

        dh = float(np.clip(self.target_h - self.cmd_h, -0.007, 0.007))
        self.cmd_h = float(np.clip(self.cmd_h + dh, 0.225, 0.42))

        obs = self._build_obs(self.cmd_vx, self.cmd_wz, self.cmd_h, limp_now=limp_now)
        # Only suppress stair/jump experts when genuinely fallen/tipped over (never kill E_stair at 30 deg pitch on a 200 mm step lip!)
        up_for_experts = (
            (not limp_now)
            and abs(math.degrees(meas["pitch"])) < 55.0
            and abs(math.degrees(meas["roll"])) < 45.0
            and float(meas["body_height"]) > 0.14
        )
        if limp_now:
            action = self.prev_a.copy()
            self.route = {"e0": 1.0, "e1": 0.0, "e2": 0.0}
        else:
            action, self.route = self.policy.act(
                obs,
                g_step=self.last_g,
                ceiling=self.ceiling,
                physical=meas,
                key_held=bool(keys & {"space", "j"}),
                g_jump=self.last_g_jump,
                allow_experts=up_for_experts,
            )
            self.prev_a = action.copy()

        # Authentic 400 Hz Real-to-Sim physics stepping:
        # - E0 & E_stair use LEG_DELTA_BOUNDS [0.17265, 1.75089] + exact Real-to-Sim bus/motor dynamics
        # - E_jump (`route['e2']` once fired) uses exact `jump360_gpu.py` continuous 2*pi unwrap (unclamped delta) + 100 Hz leg torque hold!
        in_jump_flight = bool(self.route["e2"] > 0.5 and self.policy.jump_fired)
        ad = int(self.cfg["act_delay"])
        cd = int(self.cfg["can_delay"])
        if self.cfg["jitter"]:
            u = self.rng.random()
            ad = int(np.clip(ad + (2 if u < 0.04 else (1 if u < 0.24 else (-1 if u < 0.38 else 0))), 0, 7))
            u2 = self.rng.random()
            cd = int(np.clip(cd + (1 if u2 < 0.20 else (-1 if u2 < 0.32 else 0)), 0, 5))

        sub_max_qdw = 0.0
        sub_max_tl = 0.0
        two_pi = 2.0 * math.pi
        for sub in range(SUBSTEPS):
            raw_g = self.d.qvel[3:6].copy()
            ga = self.cfg["gyro_lpf_alpha"]
            self.gyro_filt[:2] = (1.0 - ga) * self.gyro_filt[:2] + ga * raw_g[:2]
            self.gyro_filt[2] = raw_g[2]

            if limp_now:
                tau_apply = np.zeros(6, dtype=np.float64)
            else:
                self.act_fifo.append(action)
                self.act_fifo.pop(0)
                a_now = self.act_fifo[-1 - ad]
                if self.cfg["stagger_legs"]:
                    leg_slot = (self.steps * 8 + sub) % 4
                    for fi, ri in [(0, 1), (2, 3)]:
                        fg = Q_DEF[fi] + 0.5 * a_now[fi]
                        rg = Q_DEF[ri] + 0.5 * a_now[ri]
                        fq = self.d.qpos[self.qadr[fi]] + self.q_off[fi]
                        rq = self.d.qpos[self.qadr[ri]] + self.q_off[ri]
                        delta = fg - rg
                        delta += round((fq - rq - delta) / two_pi) * two_pi
                        if not in_jump_flight:
                            delta = float(np.clip(delta, 0.17265192458887935, 1.7508937980913823))
                        rg_u = rg + round((rq - rg) / two_pi) * two_pi
                        if leg_slot == fi:
                            self.p_des_hold[fi] = rg_u + delta
                        if leg_slot == ri:
                            self.p_des_hold[ri] = rg_u
                else:
                    if sub % 4 == 0:
                        for fi, ri in [(0, 1), (2, 3)]:
                            fg = Q_DEF[fi] + 0.5 * a_now[fi]
                            rg = Q_DEF[ri] + 0.5 * a_now[ri]
                            fq = self.d.qpos[self.qadr[fi]] + self.q_off[fi]
                            rq = self.d.qpos[self.qadr[ri]] + self.q_off[ri]
                            delta = fg - rg
                            delta += round((fq - rq - delta) / two_pi) * two_pi
                            if not in_jump_flight:
                                delta = float(np.clip(delta, 0.17265192458887935, 1.7508937980913823))
                            rg_u = rg + round((rq - rg) / two_pi) * two_pi
                            self.p_des_hold[fi] = rg_u + delta
                            self.p_des_hold[ri] = rg_u

                tau_now = np.zeros(6, dtype=np.float64)
                for i in range(4):
                    qi_enc = self.d.qpos[self.qadr[i]] + self.q_off[i]
                    qdi = self.d.qvel[self.vadr[i]]
                    raw_t = self.cfg["leg_kp"] * (self.p_des_hold[i] - qi_enc) - self.cfg["leg_kd"] * qdi
                    hi = min(max(53.333333 * (1.0 - qdi / 16.75516), 0.0), self.cfg["leg_plateau"]) * self.cfg["leg_gain"]
                    lo = max(min(-53.333333 * (1.0 + qdi / 16.75516), 0.0), -self.cfg["leg_plateau"]) * self.cfg["leg_gain"]
                    tau_now[i] = np.clip(raw_t * self.cfg["leg_gain"], lo, hi)
                for wi, i in enumerate((4, 5)):
                    qdi = self.d.qvel[self.vadr[i]]
                    v_t = float(np.clip(10.0 * a_now[i], -150.0, 150.0))
                    raw_t = self.cfg["wh_kd"] * (v_t - qdi)
                    wa = self.cfg["wh_lpf_alpha"]
                    self.wh_tau_filt[wi] = (1.0 - wa) * self.wh_tau_filt[wi] + wa * raw_t
                    eff = self.cfg["wh_gain"] * (self.cfg["wh_brk_gain"] if (self.wh_tau_filt[wi] * qdi < 0.0 and abs(qdi) > 2.0) else 1.0)
                    hi = min(max(self.cfg["wh_stall"] * (1.0 - qdi / self.cfg["wh_noload"]), 0.0), self.cfg["wh_plateau"])
                    lo = max(min(-self.cfg["wh_stall"] * (1.0 + qdi / self.cfg["wh_noload"]), 0.0), -self.cfg["wh_plateau"])
                    tau_now[i] = np.clip(self.wh_tau_filt[wi] * eff, lo, hi)

                self.tau_fifo.append(tau_now)
                self.tau_fifo.pop(0)
                tau_apply = self.tau_fifo[-1 - cd]

            for i in range(6):
                self.d.ctrl[self.aids[i]] = tau_apply[i]
            self.d.xfrc_applied[self.base_id, 0] = self.slope_fx
            mj.mj_step(self.m, self.d)
            sub_max_qdw = max(sub_max_qdw, abs(float(self.d.qvel[self.vadr[4]])), abs(float(self.d.qvel[self.vadr[5]])))
            sub_max_tl = max(sub_max_tl, float(np.max(np.abs(tau_apply[:4]))))

        self.steps += 1
        self.closure_mm = 1000.0 * max(
            float(np.linalg.norm(self.d.site_xpos[a] - self.d.site_xpos[b])) for a, b in self.s_pairs
        )
        if (not np.isfinite(self.d.qpos).all()) or (float(self.d.qpos[2]) < -2.0):
            self.reset_at_spawn(0)
            return

        meas_after = self.measure()
        p_deg = math.degrees(meas_after["pitch"])
        r_deg = math.degrees(meas_after["roll"])
        bh = float(meas_after["body_height"])
        up_now = (abs(p_deg) < 15.0) and (abs(r_deg) < 12.0) and (bh > 0.21)
        if not limp_now and self.event_need_standup:
            if up_now:
                self.upright_streak += 1
                if self.event_standup_time_s is None and self.upright_streak >= 20:
                    self.event_standup_time_s = round((self.steps - self.event_start_step - 20) * 0.02, 2)
                    self.event_label = f"起立成功! 用时 {self.event_standup_time_s:.2f}s (平稳站立)"
            else:
                self.upright_streak = 0

        route_name = "E_jump" if self.route["e2"] else ("E_stair" if self.route["e1"] else ("FALLEN" if limp_now else ("SPIN" if self.spin_mode else "E0")))
        self.hist_pitch.append(p_deg)
        self.hist_qdw.append(sub_max_qdw)
        self.last_metrics = dict(
            route=route_name,
            vx=float(meas_after["vx"]),
            wz=float(self.d.qvel[5]),
            body_height=bh,
            pitch_deg=p_deg,
            roll_deg=r_deg,
            qdw=sub_max_qdw,
            tau_leg=sub_max_tl,
            clos_mm=self.closure_mm,
            airborne=bool(meas_after["airborne"]),
            up_now=up_now,
        )
        if self.log_fp is not None:
            self.log_fp.write(
                f"{self.steps},{self.steps*0.02:.2f},{self.course},{self.plant_key},{self.policy.e0_key},{route_name},"
                f"{self.cmd_vx:.3f},{self.cmd_wz:.3f},{self.cmd_h:.3f},"
                f"{meas_after['vx']:.3f},{float(self.d.qvel[5]):.3f},{bh:.4f},{p_deg:.2f},{r_deg:.2f},"
                f"{sub_max_qdw:.2f},{sub_max_tl:.2f},{self.closure_mm:.3f}\n"
            )
            if self.steps % 50 == 0:
                self.log_fp.flush()
