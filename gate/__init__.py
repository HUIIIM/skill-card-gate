"""skill-card-gate: feed skill cards with a built-in send gate.

The gate package derives from the sibling template HUIIIM/agent-send-gate
(same author, MIT; see NOTICE). Cards declare their tools at read/draft/send
tiers; send-tier calls never execute without out-of-band human approval.

Names are imported lazily, so `python -m gate.send_gate` runs the module
once instead of importing it twice.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

__all__ = ["GateError", "GateResult", "SendGate", "StoreCorrupt"]

if TYPE_CHECKING:
    from .send_gate import GateError, GateResult, SendGate, StoreCorrupt


def __getattr__(name: str) -> Any:
    if name in __all__:
        from . import send_gate

        return getattr(send_gate, name)
    raise AttributeError(f"module 'gate' has no attribute {name!r}")
