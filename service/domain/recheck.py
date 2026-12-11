"""Compatibility alias for the brick-position recheck domain module."""
from .brick_recheck import *  # noqa: F401,F403
from . import brick_recheck as _core

ACTIONS = _core.ACTIONS

# Common entry-point names expected by operator tooling.
plan_recheck_order = _core.plan_order
open_recheck_order = _core.open_order
claim_recheck_task = _core.claim_task
reply_recheck_task = _core.submit_reply
read_recheck_order = _core.read_order
