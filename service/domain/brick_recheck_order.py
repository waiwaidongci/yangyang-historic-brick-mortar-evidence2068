"""Compatibility alias for the brick recheck order module."""
from .brick_recheck import (  # noqa: F401
    ACTIONS,
    claim_task,
    configure,
    enumerate_worlds,
    open_order,
    plan_recheck,
    read_order,
    submit_reply,
)
from . import brick_recheck as _core  # noqa: F401

# Expose the full core namespace for `from service.domain.brick_recheck_order import *`.
__all__ = [name for name in dir(_core) if not name.startswith("_")]
