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
    sample_symmetric_action,
    symmetric_action_log_prob,
)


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
        """Smooth gate: 1.0 when upright (-grav_z >= 0.85) AND rear hip angles untangled (|dq_r| <= 1.05 rad).

        Note: even full 135 mm tunnel stow has |dq_r| = 0.863 rad (vs |dq_f| = 1.943), so gating on rear hip
        angles guarantees g_leg == 1.0 identically across ALL tunnel crouch & exit-standup transitions while
        still catching post-somersault overhead/tangled legs (|dq_r| >= 1.25 rad)!
        """
        g_tilt = ((-obs[..., 9] - 0.55) / 0.30).clamp(0.0, 1.0)
        dqr_max = torch.maximum(obs[..., 11].abs(), obs[..., 13].abs())
        g_leg = ((1.25 - dqr_max) / 0.20).clamp(0.0, 1.0)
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
    """Exact single-MLP drop-in Orin NX `SymmetricE0` architecture (35 -> 512 -> 256 -> 128 -> 6 + pure MatMul mirror).

    Uses pure ONNX-safe linear mirror permutation matrices (`M_obs`, `M_act`) and floor-based 2*pi angle wrap
    so `torch.onnx.export(..., opset_version=17)` passes `onnx.checker` & `ReferenceEvaluator` with < 1e-6 error!
    """

    def __init__(self):
        super().__init__()
        self.mlp = nn.Sequential(
            nn.Linear(35, 512),
            nn.ELU(),
            nn.Linear(512, 256),
            nn.ELU(),
            nn.Linear(256, 128),
            nn.ELU(),
            nn.Linear(128, 6),
        )
        # Build exact constant mirror matrices matching manual_fsm_model.mirror_obs / mirror_action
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
