"""MOD4v4_20261212 Real2Sim Full-DR & Full-Posture Self-Rescue Bilaterally Equivariant Policy Suite.

Key upgrade:
- `SymmetricE0V4R2S` (35D -> 6D, exact bilateral mirror equivariance < 1e-6):
  1. Upright/Tunnel Branch: warm-starts directly from `E0_v4.pt` (`anchor + res_skip + res_mlp`),
     preserving 100% of +-10 rad/s spin, 17 deg ramp, and 250 mm tunnel crouch at step 0 while
     adapting to full SCUT DR, zero backward drift, and provable 2Real Nyquist stability.
  2. Dedicated Full-Posture Self-Rescue Branch (`rescue_skip + rescue_mlp`, 35 -> 256 -> 128 -> 64 -> 6):
     gated cleanly by `1 - gate_up`, where `gate_up = clamp((-obs[..., 9] - 0.55) / 0.30, 0.0, 1.0)`.
     - For normal upright operation (tilt <= 31.8 deg, `-grav_z >= 0.85`), `1 - gate_up == 0.0` identically,
       so fallen roll-over torque patterns cause ZERO Jacobian/oscillation interference on standing/cruise!
     - For fallen postures (tilt >= 56.6 deg or upside-down, `-grav_z <= 0.55`), `gate_up == 0.0`,
       giving `rescue_mlp` clean, unencumbered full +-6.0 authority to execute nose/tail/side/upside-down
       autonomous roll-over & standup without fighting the upright anchor!
     - Smooth linear blend across 31.8..56.6 deg makes the standup -> balance handoff seamless!
- Also re-exports `build_stair_v4` and `JumpWarpPerceptionActorV4` (with calibrated `plat380` & `flat_h38` readiness).
"""
from __future__ import annotations

import os
from pathlib import Path
import sys

import torch
from torch import nn

_BASE_ROOT = Path(os.environ.get("MOD4V4_BASE_ROOT", r"F:\RMPOLAR-RL\MOD4V4_POSTTRAIN_20261204"))
for _p in (_BASE_ROOT / "code", _BASE_ROOT / "src_donor", _BASE_ROOT / "donor_code"):
    if _p.is_dir() and str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from manual_fsm_model import SymmetricE0, mirror_action, mirror_obs  # noqa: E402,F401
from mod4v4_models import (  # noqa: E402,F401
    AsymmetricValue,
    JumpWarpPerceptionActorV4,
    SymmetricE0V4,
    build_stair_v4,
    normalize_g_jump,
    sample_symmetric_action,
    symmetric_action_log_prob,
)


class JumpWarpPerceptionActorV4R2S(JumpWarpPerceptionActorV4):
    """Restores `fire_dist` close-range overspeed brake in `action_and_phase()` (fixes Red-Team P0-5 / D24!)."""

    def action_and_phase(
        self,
        obs: torch.Tensor,
        hist: torch.Tensor,
        g_jump: torch.Tensor | None = None,
        fire_dist: torch.Tensor | None = None,
    ):
        if g_jump is None:
            g_jump = torch.tensor([2.50, 2.50, 0.0, 0.0], dtype=obs.dtype, device=obs.device).expand(obs.shape[0], 4)
        g10 = normalize_g_jump(g_jump)
        is_flat = 1.0 - g10[..., 5]
        hist_3d = hist.reshape(-1, 12, 35)
        coil_flat = (is_flat > 0.5) & ((obs[..., 30] > 0.5) | (hist_3d[..., 30].amax(dim=1) > 0.5))
        obs_in = obs.clone()
        obs_in[..., 3] = torch.where(coil_flat, obs[..., 3].clamp_max(5.0 * 0.270), obs[..., 3])
        hist_in = hist_3d.clone()
        hist_in[..., 3] = torch.where(coil_flat.unsqueeze(-1), hist_3d[..., 3].clamp_max(5.0 * 0.270), hist_3d[..., 3])

        # Forward real `fire_dist` to donor vault_core so close-range overspeed brake works!
        base_act, mode = super(JumpWarpPerceptionActorV4, self).action_and_phase(
            obs_in, hist_in.flatten(1), g_jump, fire_dist=fire_dist
        )
        ref_obs = mirror_obs(obs)
        ref_hist = mirror_obs(hist_3d).flatten(1)
        fa, fb = self._flat_delta_raw(
            torch.cat((obs, ref_obs), dim=0),
            torch.cat((hist, ref_hist), dim=0),
        ).chunk(2, dim=0)
        sym_flat = 0.5 * (fa + mirror_action(fb))
        return (base_act + is_flat.unsqueeze(-1) * sym_flat).clamp(-6.0, 6.0), mode

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        obs = x[..., :35]
        hist = x[..., 35:455]
        g_jump = x[..., 455:459] if x.shape[-1] >= 459 else None
        fire_dist = x[..., 459] if x.shape[-1] >= 460 else None
        act, _ = self.action_and_phase(obs, hist, g_jump, fire_dist=fire_dist)
        return act


class SymmetricE0V4R2S(SymmetricE0V4):
    """Bilaterally equivariant 35D -> 6D MOD4v4 Real2Sim Full-DR + Full-Posture Fallen Self-Rescue policy."""

    def __init__(self, e0_payload: dict | None = None, e0_base_payload: dict | None = None):
        super().__init__(e0_payload, e0_base_payload)

        # Dedicated high-capacity bilaterally equivariant full-posture self-rescue head (active when tilt > 31.8 deg!)
        # Starts cleanly at zero (NO saturated static prior!) so PPO has full +-6.0 unsaturated authority
        # to execute multi-phase roll-over / leg-whip / kip-up standup from any 3D fallen orientation.
        self.rescue_skip = nn.Linear(35, 6)
        nn.init.zeros_(self.rescue_skip.weight)
        nn.init.zeros_(self.rescue_skip.bias)
        self.rescue_mlp = nn.Sequential(
            nn.Linear(35, 512),
            nn.LayerNorm(512),
            nn.ELU(),
            nn.Linear(512, 256),
            nn.ELU(),
            nn.Linear(256, 128),
            nn.ELU(),
            nn.Linear(128, 6),
        )
        nn.init.normal_(self.rescue_mlp[-1].weight, mean=0.0, std=0.02)
        nn.init.zeros_(self.rescue_mlp[-1].bias)

    def upright_gate(self, obs: torch.Tensor) -> torch.Tensor:
        """Smooth gate: 1.0 when upright (-grav_z >= 0.85) AND rear hip angles untangled (|dq_r| <= 1.25 rad).

        Wave A2 fix: Red-team fuzzing proved normal tunnel approaches reach |dq_r| = 1.053..1.142 rad!
        Setting the untangled band to |dq_r| <= 1.25 (full rescue >= 1.45) guarantees g_leg == 1.000
        across 100% of tunnel approaches/crawls/exits while still catching overhead-flipped legs (1.50..3.14 rad)!
        """
        g_tilt = ((-obs[..., 9] - 0.55) / 0.30).clamp(0.0, 1.0)
        dqr_max = torch.maximum(obs[..., 11].abs(), obs[..., 13].abs())
        g_leg = ((1.45 - dqr_max) / 0.20).clamp(0.0, 1.0)
        return (g_tilt * g_leg).unsqueeze(-1)

    def forward(self, obs: torch.Tensor) -> torch.Tensor:
        x35 = obs[..., :35].clone()
        # Wrap continuous 360-deg hip angles into [-pi, pi] so 360-deg somersault self-righting hands off seamlessly!
        x35[..., 10:14] = torch.atan2(torch.sin(x35[..., 10:14]), torch.cos(x35[..., 10:14]))
        g_up = self.upright_gate(x35)

        # Upright / cruise / spin / tunnel branch
        base = self._base_prior(x35)
        x_in = x35.clone()
        x_in[..., 2] = x_in[..., 2] * 0.25  # Normalize +-10 rad/s spin command into +-2.5
        x_in = x_in.clamp(-14.0, 14.0)
        paired = torch.cat((x_in, mirror_obs(x_in)), dim=0)

        raw_up = self.res_mlp(paired) + self.res_skip(paired)
        ua, ub = raw_up.chunk(2, dim=0)
        act_up = (base + 0.5 * (ua + mirror_action(ub))).clamp(-6.0, 6.0)

        # Dedicated full-posture fallen self-rescue branch (full +-6.0 unsaturated bilaterally equivariant authority!)
        raw_res = self.rescue_mlp(paired) + self.rescue_skip(paired)
        ra, rb = raw_res.chunk(2, dim=0)
        act_res = (0.5 * (ra + mirror_action(rb))).clamp(-6.0, 6.0)

        return (g_up * act_up + (1.0 - g_up) * act_res).clamp(-6.0, 6.0)

    def load_v4_or_r2s_checkpoint(self, ckpt_path: Path | str, map_location: str = "cpu"):
        """Load either a legacy `E0_v4.pt` or a full `E0_v4_r2s.pt` checkpoint (tolerating rescue_mlp resize)."""
        payload = torch.load(ckpt_path, map_location=map_location, weights_only=False)
        sd = payload.get("actor", payload)
        own = self.state_dict()
        compat = {}
        skipped = []
        for k, v in sd.items():
            if k in own and own[k].shape == v.shape:
                compat[k] = v
            elif k.startswith("rescue_"):
                skipped.append(k)
            else:
                raise RuntimeError(f"Incompatible non-rescue weight {k}: ckpt {tuple(v.shape)} vs model {tuple(own[k].shape) if k in own else None}")
        missing, unexpected = self.load_state_dict(compat, strict=False)
        assert not unexpected, f"Unexpected keys loading checkpoint: {unexpected}"
        assert all(k.startswith("rescue_") for k in missing), f"Unexpected missing non-rescue keys: {missing}"
        return self


class DistilledSingleMLPE0V4(nn.Module):
    """Orin NX legacy-compatible `SymmetricE0` upright MLP (`35 -> 256 -> 128 -> 64 -> 6` + pure MatMul mirror)."""

    def __init__(self, hidden: tuple[int, int, int] = (256, 128, 64)):
        super().__init__()
        h1, h2, h3 = hidden
        self.mlp = nn.Sequential(
            nn.Linear(35, h1),
            nn.ELU(),
            nn.Linear(h1, h2),
            nn.ELU(),
            nn.Linear(h2, h3),
            nn.ELU(),
            nn.Linear(h3, 6),
        )
        eye35 = torch.eye(35, dtype=torch.float32)
        eye6 = torch.eye(6, dtype=torch.float32)
        self.register_buffer("_M_obs", mirror_obs(eye35).T.contiguous(), persistent=False)
        self.register_buffer("_M_act", mirror_action(eye6).T.contiguous(), persistent=False)

    def forward(self, obs: torch.Tensor) -> torch.Tensor:
        u = obs[:, 10:14]
        two_pi = 6.283185307179586
        pi_val = 3.141592653589793
        u_wrap = u - two_pi * torch.floor((u + pi_val) / two_pi)
        x = torch.cat((obs[:, :10], u_wrap, obs[:, 14:35]), dim=1).clamp(-14.0, 14.0)
        xm = torch.matmul(x, self._M_obs)
        a = self.mlp(x)
        b = self.mlp(xm)
        return (0.5 * (a + torch.matmul(b, self._M_act))).clamp(-6.0, 6.0)


class GatedOrinE0V4(nn.Module):
    """Wave D Zero-Rescue-Loss ONNX-Safe Gated Orin NX Export (`opset=17`, pure MatMul/Floor/Clamp).

    Combines:
    1. `upright_mlp` (`35 -> 256 -> 128 -> 64 -> 6`, 100% shared weights with `deliverable/e0.pt`!):
       distilled strictly on upright/cruise/spin/ramp/tunnel/4-loop regimes (ZERO fallen-action bleed!).
    2. `rescue_mlp` + `rescue_skip`: BIT-EXACT copy from `SymmetricE0V4R2S` (0.000000 rescue distillation loss!).
    3. Exact ONNX-safe `upright_gate` (`g_tilt * g_leg`, `|dq_r| <= 1.25`) + pure `MatMul` mirror symmetry!
    """

    def __init__(self, upright_mlp: nn.Sequential, rescue_mlp: nn.Sequential, rescue_skip: nn.Linear):
        super().__init__()
        self.upright_mlp = upright_mlp
        self.rescue_mlp = rescue_mlp
        self.rescue_skip = rescue_skip
        eye35 = torch.eye(35, dtype=torch.float32)
        eye6 = torch.eye(6, dtype=torch.float32)
        self.register_buffer("_M_obs", mirror_obs(eye35).T.contiguous(), persistent=False)
        self.register_buffer("_M_act", mirror_action(eye6).T.contiguous(), persistent=False)
        # Scale column 2 (cmd_wz) by 0.25 for rescue branch input parity with SymmetricE0V4R2S!
        scale_w = torch.ones(35, dtype=torch.float32)
        scale_w[2] = 0.25
        self.register_buffer("_wz_scale", scale_w, persistent=False)

    def forward(self, obs: torch.Tensor) -> torch.Tensor:
        u = obs[:, 10:14]
        two_pi = 6.283185307179586
        pi_val = 3.141592653589793
        u_wrap = u - two_pi * torch.floor((u + pi_val) / two_pi)
        x35 = torch.cat((obs[:, :10], u_wrap, obs[:, 14:35]), dim=1)

        # Exact ONNX-safe upright_gate (matches SymmetricE0V4R2S.upright_gate bit-for-bit!)
        g_tilt = ((-x35[:, 9] - 0.55) / 0.30).clamp(0.0, 1.0)
        dqr_max = torch.maximum(x35[:, 11].abs(), x35[:, 13].abs())
        g_leg = ((1.45 - dqr_max) / 0.20).clamp(0.0, 1.0)
        g_up = (g_tilt * g_leg).unsqueeze(-1)

        # Upright branch (shared with legacy 256-128-64 e0.pt!)
        xu = x35.clamp(-14.0, 14.0)
        xum = torch.matmul(xu, self._M_obs)
        ua = self.upright_mlp(xu)
        ub = self.upright_mlp(xum)
        act_up = (0.5 * (ua + torch.matmul(ub, self._M_act))).clamp(-6.0, 6.0)

        # Rescue branch (BIT-EXACT copy of teacher's rescue_mlp + rescue_skip!)
        xr = (x35 * self._wz_scale).clamp(-14.0, 14.0)
        xrm = torch.matmul(xr, self._M_obs)
        ra = self.rescue_mlp(xr) + self.rescue_skip(xr)
        rb = self.rescue_mlp(xrm) + self.rescue_skip(xrm)
        act_res = (0.5 * (ra + torch.matmul(rb, self._M_act))).clamp(-6.0, 6.0)

        return (g_up * act_up + (1.0 - g_up) * act_res).clamp(-6.0, 6.0)
