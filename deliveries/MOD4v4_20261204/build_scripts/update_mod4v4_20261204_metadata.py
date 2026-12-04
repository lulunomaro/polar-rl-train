# -*- coding: utf-8 -*-
"""Update legacy/kinematics_v2.py, model_parameters.json (root & legacy), runtime_config.json,
cad/upper_limits.json, assets/import_contract.json, tools/scut_gimbal_adapter.py, and README_MOD4v4_20261204.md
for c:\\Users\\lulu\\Desktop\\claude\\mjcf\\MOD4v4_20261204."""
import hashlib, json, math, re
from pathlib import Path

OUT_DIR = Path(r"C:\Users\lulu\.gemini\antigravity\brain\79a1cb7a-bfbb-4695-8ea4-0d31ed6eea5e\scratch\sw_export_20261127")
PKG = Path(r"c:\Users\lulu\Desktop\claude\mjcf\MOD4v4_20261204")

specs = json.loads((OUT_DIR / "build_20261204_specs.json").read_text(encoding="utf-8"))
binfo = json.loads((OUT_DIR / "build_20261204_result.json").read_text(encoding="utf-8"))
step_sha = hashlib.sha256((OUT_DIR / "MOD4v4_20261127.STEP").read_bytes()).hexdigest()

d_min = specs["delta_min_v2_rad"]
d_max = specs["delta_max_v2_rad"]
L0 = specs["L0_m"]
gs = specs["gas_spring"]
v2b = specs["v2_joint_bounds"]
nb = specs["native_joint_bounds"]
sk = specs["stow_keyframe"]
ms = specs["mid360_lidar_site"]
# Correct deployed_pos_in_base_m unit bug from earlier display (recompute clean in meters)
# Wait: verify from MuJoCo directly in Step 5! For now store exact local pos & quat + optical +Z.
STOW_YAW_RAD = sk["gimbal_yaw_rad"]

# 1. Patch legacy/kinematics_v2.py to support double-sided 限位块_MOD2 upper stop cleanly
kv2_path = PKG / "legacy/kinematics_v2.py"
kv2_txt = kv2_path.read_text(encoding="utf-8")
old_check = '    if active != ["gas_slide:upper"]:\n        raise ValueError(f"Unexpected first upper event {active}; review source branch")'
old_check_crlf = old_check.replace("\n", "\r\n")
new_check = (
    '    expected_stop_upper = {"coupler_pin:lower", "distal_pin:lower", "knee:upper", "rocker_pin:upper"}\n'
    '    if not (active == ["gas_slide:upper"] or (set(active) and set(active).issubset(expected_stop_upper))):\n'
    '        raise ValueError(f"Unexpected first upper event {active}; review source branch")'
)
if old_check_crlf in kv2_txt:
    kv2_txt = kv2_txt.replace(old_check_crlf, new_check.replace("\n", "\r\n"), 1)
elif old_check in kv2_txt:
    kv2_txt = kv2_txt.replace(old_check, new_check, 1)
else:
    raise RuntimeError("Could not locate upper event check in legacy/kinematics_v2.py")
kv2_path.write_text(kv2_txt, encoding="utf-8")
print("1. Patched legacy/kinematics_v2.py", flush=True)

# 2. Update legacy/model_parameters.json AND root model_parameters.json
def build_updated_mp(mp: dict, is_root: bool) -> dict:
    mp["model"] = "MOD4v4_20261204_HW300N80"
    mp["hardware_spec_status"] = "V4_20261127_CAD_HW300N80_230_155_MID360"
    mp["superseding_human_facts"] = (
        "2026-11-27 CAD (短杆串腿底盘(3)) + user-confirmed 230mm free / 80mm stroke / 155mm bottom-out 300N non-damped gas spring; "
        "new 限位块_MOD2 provides double-sided metal hard stops at L_gas=[157.591, 222.794]mm (delta=[-40.452, +61.906]deg), "
        "strictly inside [155.0, 230.0]mm gas spring travel; 4 bottom guide rollers lifted to Z=-120mm (base_z=135mm); "
        "Livox Mid-360 mounted 45.0 deg forward-down on gimbal_uwb_tray_link; safe stow yaw=-170 deg."
    )
    mp["source_mechanical_delta_min_rad"] = d_min
    mp["per_side_joint_bounds_SI"] = v2b
    mp["gas_spring"].update({
        "authoritative_source": "User 2026-12-04 confirmed 230mm free / 80mm nominal stroke / 155mm compressed bottom-out, 300N nominal non-damped gas spring",
        "nominal_label_n": gs["nominal_extension_force_N"],
        "force_reference_convention": "300N at fully extended 230mm endpoint; 420N at 155mm bottom-out (1.40x nitrogen progression); 311.53N at 222.79mm extend stop; 415.85N at 157.59mm retract stop",
        "stiffness_n_m": gs["stiffness_n_m"],
        "damping_n_s_m": gs["damping_n_s_m"],
        "stiffness_status": "Standard 1.40x nitrogen spring progression (300N @ 230mm -> 420N @ 155mm => 1600 N/m); await physical scale calibration if needed",
        "damping_status": "Non-damped fast-rebound gas spring equivalent 3.0 N*s/m",
        "target_position_m": {"left": gs["springref_m"], "right": gs["springref_m"]},
        "force_at_compressed_endpoint_n": gs["force_at_compressed_155_n"],
        "force_at_retract_stop_n": gs["force_at_retract_stop_n"],
        "force_at_neutral_n": gs["force_at_neutral_n"],
        "force_at_extend_stop_n": gs["force_at_extend_stop_n"],
        "force_at_extended_endpoint_n": gs["force_at_extended_230_n"],
        "extended_eye_length_m": gs["extended_eye_length_m"],
        "compressed_eye_length_m": gs["compressed_eye_length_m"],
        "stroke_m": gs["nominal_stroke_label_m"],
        "effective_eye_travel_m": gs["effective_eye_travel_m"],
        "slider_bounds_m": gs["slider_bounds_hw_m"],
        "slider_bounds_at_metal_stops_m": gs["slider_bounds_stop_m"],
        "hardware_stroke_spec_confirmed": True,
        "gas_lower_is_hardware_compression_not_lowfold_stop": True,
        "gas_upper_is_hardware_extension_not_highfold_stop": True,
    })
    for side in ("left", "right"):
        mp["limits"][side] = dict(v2b)
        mp["limits"][side]["input_difference_rad"] = [d_min, d_max]
        mp["derived_continuous_delta_bounds_rad"][side] = [d_min, d_max]
        mp["continuous_branch_derivation"][side].update({
            "delta_min_rad": d_min,
            "delta_max_rad": d_max,
            "source_CAD_delta_min_rad": d_min,
            "lower_shift_from_source_CAD_rad": 0.0,
            "lower_values": dict(specs["v2_lower_values"], hip=0.0, crank=d_min, drive_hip_spin=0.0, drive_input_spin=d_min, wheel_spin=0.0),
            "upper_outside_rad": d_max + 1e-12,
            "upper_active_constraints": ["coupler_pin:lower", "distal_pin:lower", "knee:upper", "rocker_pin:upper"],
            "upper_values": dict(specs["v2_upper_values"], hip=0.0, crank=d_max, drive_hip_spin=0.0, drive_input_spin=d_max, wheel_spin=0.0),
            "mesh_collision_checked": True,
        })
    mp["hardware_configuration"].update({
        "nominal_extension_force_N": gs["nominal_extension_force_N"],
        "stroke_m": gs["nominal_stroke_label_m"],
        "effective_eye_travel_m": gs["effective_eye_travel_m"],
        "extended_eye_length_m": gs["extended_eye_length_m"],
        "compressed_eye_length_m": gs["compressed_eye_length_m"],
        "center_distance_definition": "User selected 230mm free / 80mm stroke / 155mm bottom-out 300N non-damped gas spring paired with new 限位块_MOD2 [157.59, 222.79]mm metal hard stops",
    })
    mp["mechanical_stop_evidence"].update({
        "source": "2026-11-27 SolidWorks STEP exact B-Rep FCL binary search on new 限位块_MOD2 vs 小腿_MOD3 & 小腿连杆3 (0.08mm deflection)",
        "retract_stop_delta_deg": specs["delta_min_v2_deg"],
        "extend_stop_delta_deg": specs["delta_max_v2_deg"],
        "retract_stop_gas_eye_mm": round(specs["L_min_stop_m"] * 1000.0, 4),
        "extend_stop_gas_eye_mm": round(specs["L_max_stop_m"] * 1000.0, 4),
        "thin_link3_clearance_at_extend_stop_mm": 2.16,
        "gas_at_mechanism_low_fold_m": specs["v2_lower_values"]["gas_slide"],
        "gas_at_mechanism_high_fold_m": specs["v2_upper_values"]["gas_slide"],
    })
    mp["gas_extension_evidence"].update({
        "current_hardware_authority": "User 2026-12-04 confirmed 230/80/155 gas spring (free 230mm, bottom-out 155mm, nominal 300N non-damped)",
        "extended_eye_length_m": gs["extended_eye_length_m"],
        "compressed_eye_length_m": gs["compressed_eye_length_m"],
        "slide_limits_m": gs["slider_bounds_hw_m"],
        "metal_stop_slide_limits_m": gs["slider_bounds_stop_m"],
        "retract_bottom_out_margin_mm": round((specs["L_min_stop_m"] - gs["compressed_eye_length_m"]) * 1000.0, 3),
        "extend_preload_margin_mm": round((gs["extended_eye_length_m"] - specs["L_max_stop_m"]) * 1000.0, 3),
    })
    if is_root:
        mp["total_v4_mass_kg"] = binfo["total_mass_kg"]
        mp["gimbal_scut_alignment_and_collision"].update({
            "recommended_safe_stow_yaw_rad": STOW_YAW_RAD,
            "recommended_safe_stow_yaw_deg": sk["gimbal_yaw_deg"],
            "safe_stow_yaw_window_deg": [-180.0, -155.0],
            "base_uwb_tray_collision_enabled": True,
            "convex_hull_count_total": 57,
        })
        mp["gimbal_scut_alignment_and_collision"]["convex_hull_bodies"]["gimbal_uwb_tray_link"] = 6
        mp["mid360_lidar"] = {
            "parent_body": "gimbal_uwb_tray_link",
            "site_name": "mid360_lidar",
            "usd_prim_path": "/Robot/links/gimbal_uwb_tray_link/mid360_lidar",
            "hardware_mass_kg": 0.265,
            "bracket_mass_kg": specs["gimbal_uwb_tray_link"]["breakdown_mass_kg"]["al_brackets"],
            "tray_total_mass_kg": specs["gimbal_uwb_tray_link"]["mass_kg"],
            "pitch_down_deg": round(ms["pitch_down_deg"], 3),
            "local_pos_m": ms["local_pos_m"],
            "local_quat_wxyz": ms["local_quat_wxyz"],
        }
        mp["guide_rollers_20261127"] = {
            "front_z_m": -0.120,
            "rear_z_m": -0.120,
            "radius_m": 0.015,
            "stowed_base_z_m": 0.135,
            "lift_vs_old_mm": {"front": 5.0, "rear": 6.0},
        }
    return mp

for p_mp, is_root in [(PKG / "legacy/model_parameters.json", False), (PKG / "model_parameters.json", True)]:
    data = json.loads(p_mp.read_text(encoding="utf-8"))
    p_mp.write_text(json.dumps(build_updated_mp(data, is_root), indent=2, ensure_ascii=False), encoding="utf-8")
print("2. Updated legacy/model_parameters.json and model_parameters.json", flush=True)

# 3. Update runtime_config.json
rc_path = PKG / "runtime_config.json"
rc = json.loads(rc_path.read_text(encoding="utf-8"))
rc["asset_variant"] = "MOD4v4_20261204_HW300N80"
rc["gimbal_stow_safe_yaw_rad"] = STOW_YAW_RAD
rc["gimbal_stow_safe_yaw_deg"] = sk["gimbal_yaw_deg"]
rc["gimbal_stow_safe_yaw_window_deg"] = [-180.0, -155.0]
rc["base_uwb_tray_collision_enabled"] = True
rc["mid360_lidar_site"] = "mid360_lidar"
rc["gas_spring_spec"] = {
    "label": "230/80/155 300N non-damped",
    "extended_eye_length_m": 0.230,
    "compressed_eye_length_m": 0.155,
    "stroke_label_m": 0.080,
    "stiffness_n_m": 1600.0,
    "damping_n_s_m": 3.0,
    "springref_m": gs["springref_m"],
    "metal_stop_eye_range_mm": [round(specs["L_min_stop_m"]*1000, 3), round(specs["L_max_stop_m"]*1000, 3)],
}
rc_path.write_text(json.dumps(rc, indent=2, ensure_ascii=False), encoding="utf-8")
print("3. Updated runtime_config.json", flush=True)

# 4. Update cad/upper_limits.json
ul_path = PKG / "cad/upper_limits.json"
ul = json.loads(ul_path.read_text(encoding="utf-8"))
ul["source_step_sha256"] = step_sha
ul["stow_pose_deg"] = {
    "gimbal_yaw_joint": -170.0,
    "gimbal_fold_joint": 54.5,
    "gimbal_pitch_joint": -53.75,
}
ul["safe_stow_yaw_window_deg"] = [-180.0, -155.0]
ul["stow_yaw_note"] = "Changed from CAD saved -149.69 deg (where new 激光雷达固定件 clashes 后顶盖_MOD3 by 4.98mm) to -170.0 deg (+48.38mm bracket clearance, +34.9mm leg clearance)."
ul["stow_ground_pose"] = {
    "mjcf_keyframe": "guide_ground_stow",
    "base_position_m": [0.0, 0.0, round(binfo["q_stow"][2], 8)],
    "base_orientation_wxyz": [1.0, 0.0, 0.0, 0.0],
    "base_pitch_rad": 0.0,
    "symmetric_hip_front_rear_rad": [sk["leg_native_right"]["right_front1_joint"], sk["leg_native_right"]["right_rear1_joint"]],
    "gas_eye_to_eye_mm": round(specs["L_max_stop_m"] * 1000.0, 3),
    "leg_max_z_mm": 245.08,
    "gimbal_max_z_mm": 249.40,
    "mid360_max_z_mm": 231.73,
    "target_height_mm": 250.0,
}
ul_path.write_text(json.dumps(ul, indent=2, ensure_ascii=False), encoding="utf-8")
print("4. Updated cad/upper_limits.json", flush=True)

# 5. Update assets/import_contract.json
ic_path = PKG / "assets/import_contract.json"
ic = json.loads(ic_path.read_text(encoding="utf-8"))
ic["asset_variant"] = "MOD4v4_20261204_HW300N80"
ic["source_mjcf_sha256"] = binfo["mjcf_scene_sha256"]
ic["source_mjcf_actuated_sha256"] = binfo["mjcf_actuated_sha256"]
ic["output_usd_sha256"] = binfo["usd_report"]["robot.usd"]["sha256"]
ic["output_physx_usd_sha256"] = binfo["usd_report"]["MOD4v4_physx.usd"]["sha256"]
for side in ("left", "right"):
    for jbase in ("f3r1_joint", "front4_joint", "rear2_joint", "front2_joint", "spring1_joint", "spring2_joint"):
        jn = f"{side}_{jbase}"
        if jn in ic["joints"]:
            ic["joints"][jn]["limits_si"] = nb[jn]
ic["gimbal_scut_alignment"]["stow_safe_pocket_yaw_rad"] = STOW_YAW_RAD
ic["gimbal_scut_alignment"]["stow_safe_pocket_yaw_deg"] = -170.0
ic["gimbal_scut_alignment"]["mid360_lidar_site"] = "mid360_lidar"
ic["base_uwb_tray_contact_enabled"] = True
ic["gas_spring_230_80_155"] = gs
ic_path.write_text(json.dumps(ic, indent=2, ensure_ascii=False), encoding="utf-8")
print("5. Updated assets/import_contract.json", flush=True)

# 6. Update tools/scut_gimbal_adapter.py (and build_scripts/scut_gimbal_adapter_src.py)
for adp_path in [PKG / "tools/scut_gimbal_adapter.py", PKG / "build_scripts/scut_gimbal_adapter_src.py"]:
    txt = adp_path.read_text(encoding="utf-8")
    txt = txt.replace(
        'STOW_YAW_RAD = -2.612592403477097    # -149.6905 deg from chassis +X (diagonal safe pocket between legs)',
        f'STOW_YAW_RAD = {STOW_YAW_RAD!r}    # -170.0 deg from chassis +X (safe window [-180, -155] deg; avoids Mid-360 bracket clash at -149.69 deg)\n'
        'STOW_YAW_SAFE_HALF_WINDOW_RAD = 0.22  # +-12.6 deg around -170 deg -> safely inside [-180, -155] deg\n'
        'MID360_OPTICAL_SITE = "mid360_lidar"\n'
        'MID360_PITCH_DOWN_DEG = 45.0'
    )
    txt = txt.replace(
        'def is_stow_yaw_safe(yaw_joint_angle, *, half_window_rad: float = 0.35):',
        'def is_stow_yaw_safe(yaw_joint_angle, *, half_window_rad: float = 0.22):'
    )
    txt = txt.replace(
        '"""True when gimbal_yaw_joint is inside the diagonal safe stow pocket around STOW_YAW_RAD (-149.69 deg)."""',
        '"""True when gimbal_yaw_joint is inside the Mid-360-safe stow window around STOW_YAW_RAD (-170.0 deg)."""'
    )
    txt = txt.replace(
        'if not is_stow_yaw_safe(q_yaw, half_window_rad=0.25):',
        'if not is_stow_yaw_safe(q_yaw, half_window_rad=0.20):'
    )
    adp_path.write_text(txt, encoding="utf-8")
print("6. Updated tools/scut_gimbal_adapter.py", flush=True)

# 7. Write README_MOD4v4_20261204.md
readme = f"""# MOD4v4_20261204 (HW300N80 + 2026-11-27 CAD + Livox Mid-360 45°)

Updated robot simulation asset package exported from `短杆串腿底盘(3)` (`2026-11-27`, SolidWorks 2025 STEP SHA256 `{step_sha[:16]}...`) with the **`230 / 80 / 155` 300 N non-damped gas spring**, new double-sided **`限位块_MOD2`**, lifted bottom guide rollers, and **Livox Mid-360 (`45.0°` forward-down)**.

## Key Updates vs `MOD4v4gemini`

| Subsystem | Old (`MOD4v4gemini`) | New (`MOD4v4_20261204`) |
| :--- | :--- | :--- |
| **Gas Spring** | `200 mm` free / `60 mm` stroke / `140 mm` comp (`k = 2000 N/m`, `springref = 0.170639 m`) | **`230 mm` free / `80 mm` stroke / `155 mm` bottom-out** (`300 N @ 230 mm -> 420 N @ 155 mm`, `k = 1600 N/m`, `d = 3.0 N·s/m`, `springref = 0.238139 m`, `125 mm Ø15` barrel + `130 mm Ø6` rod) |
| **Leg Hard Stops (`限位块_MOD2`)** | Retract `-62.24°` (`152.6 mm`), extend limited by `200 mm` gas spring (`+28.19°`) | Double-sided metal stops: retract **`-40.452°` (`157.591 mm`, `+2.59 mm` before `155 mm` bottom-out)**, extend **`+61.906°` (`222.794 mm`, `+7.21 mm` preload before `230 mm`)**, thin `小腿连杆3` clearance `+2.16 mm` |
| **4 Bottom Guide Rollers** | Front `Z = -0.125 m`, Rear `Z = -0.126 m` (`base_z = 0.1405 m`) | **All 4 lifted to `Z = -0.120 m`** (`base_z = 0.1350 m`, coplanar `0.004 mm`), lifted mounting bracket visual & hull meshes (`v4_frame_hull_10/12/14/15/29/30/31/34`) |
| **Livox Mid-360 + Bracket** | Not mounted (`gimbal_uwb_tray_link = 0.0503 kg`) | **Inward-shifted UWB + Al `激光雷达固定件` (`69.3 g`) + Livox Mid-360 (`265 g`)** -> `gimbal_uwb_tray_link = 0.3846 kg`, 6 exact convex hulls, `<site name="mid360_lidar">` & USD `/Robot/links/gimbal_uwb_tray_link/mid360_lidar` at exact `45.00°` forward-down optical axis |
| **Chassis Top-Cover Collision** | `base_link <-> gimbal_uwb_tray_link` excluded | **Enabled** + added `v4_frame_hull_45` (`后顶盖_MOD3`) & `v4_frame_hull_46` (`Copy of 后顶盖`) — physically detects the old `-149.69°` bracket clash |
| **Tunnel Stow Keyframe (`250 mm`)** | `Yaw = -149.69°`, legs `302.1 mm` (FAIL) | **`Yaw = -170.0°` (`[-180°, -155°]` safe window), `Fold = +54.5°`, `Pitch = -53.75°`, `base_z = 0.1350 m`** -> Legs **`245.08 mm`**, Mid-360 **`231.73 mm`**, M3508 **`249.40 mm`**, 6-point flush ground support, 0 self-contacts |
| **Total Robot Mass** | `22.2112 kg` | **`{binfo['total_mass_kg']:.4f} kg`** (`+0.334 kg` Mid-360 & bracket + `+0.046 kg` longer `230/80/155` gas springs) |

## Files Ready for Simulation
- **MuJoCo (SCUT 6-actuator drop-in)**: `mjcf/scene.xml` (`nu = 6`, `nq = 42`, `nv = 41`)
- **MuJoCo (9-actuator with DM-J4310 gimbal motors)**: `mjcf/scene_gimbal_actuated.xml` (`nu = 9`)
- **OpenUSD / Isaac Lab / Newton**: `assets/robot.usd`, `assets/MOD4v4_physx.usd`, `assets/robot_physx.usda`
- **Kinematics & SCUT Adapter**: `kinematics.py`, `legacy/kinematics_v2.py`, `semantics.py`, `tools/scut_gimbal_adapter.py`
"""
(PKG / "README_MOD4v4_20261204.md").write_text(readme, encoding="utf-8")
print("7. Wrote README_MOD4v4_20261204.md", flush=True)
print("STEP 4 COMPLETE!", flush=True)
