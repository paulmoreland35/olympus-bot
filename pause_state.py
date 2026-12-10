"""
Shared trading-pause flag, checked by both the webhook path (main.py) and the
autonomous scanner (scanner.py).

TRADING_PAUSED env var only takes effect when the process starts, so toggling
it in Render requires a real redeploy to land -- a save that didn't trigger one
looks identical to "it's paused" from the dashboard while trades keep going
through. The runtime flag here is flipped in the running process immediately
(via main.py's /pause and /resume endpoints, or an internal safety trip) and
persisted to disk so it survives restarts/redeploys too.

Two kinds of pause:
  - "manual"  -- set via /pause. Stays paused indefinitely; only /resume
                 lifts it.
  - anything else (e.g. "loss_streak", "daily_drawdown") -- an automatic
    safety trip. Clears itself the moment a new calendar day starts, so
    "pause until next session" doesn't need a cron job or a running
    process -- it's just checked on the next is_trading_paused() call,
    whenever that happens to land.
A manual pause is never silently downgraded by an auto-trip that fires while
it's active -- pause_if_not_already() leaves it alone.
"""
import json
import logging
import os
import time
from datetime import date

logger = logging.getLogger(__name__)

TRADING_PAUSED_ENV = os.getenv("TRADING_PAUSED", "false").strip().lower() == "true"

_PAUSE_STATE_PATH = os.path.join(
    os.path.dirname(os.getenv("TRADE_LOG_PATH", "/tmp/trade_log.json")) or ".",
    "pause_state.json",
)

_AUTO_CLEAR_REASONS = {"loss_streak", "daily_drawdown"}


def _load_state() -> dict:
    try:
        if os.path.exists(_PAUSE_STATE_PATH):
            with open(_PAUSE_STATE_PATH, "r") as f:
                return json.load(f)
    except Exception as e:
        logger.warning(f"[Pause] Could not read {_PAUSE_STATE_PATH}: {e}")
    return {}


_state           = _load_state()
_runtime_paused  = bool(_state.get("paused", False))
_pause_reason    = _state.get("reason")
_pause_date      = _state.get("date")


def _persist() -> None:
    try:
        with open(_PAUSE_STATE_PATH, "w") as f:
            json.dump({
                "paused": _runtime_paused,
                "reason": _pause_reason,
                "date":   _pause_date,
                "at":     time.time(),
            }, f)
    except Exception as e:
        logger.warning(f"[Pause] Could not persist pause state to {_PAUSE_STATE_PATH}: {e}")


def _maybe_auto_clear() -> None:
    global _runtime_paused, _pause_reason, _pause_date
    if (_runtime_paused and _pause_reason in _AUTO_CLEAR_REASONS
            and _pause_date != str(date.today())):
        logger.warning(f"[Pause] New session — auto-clearing '{_pause_reason}' pause from {_pause_date}.")
        _runtime_paused = False
        _pause_reason   = None
        _pause_date     = None
        _persist()


def is_trading_paused() -> bool:
    _maybe_auto_clear()
    return TRADING_PAUSED_ENV or _runtime_paused


def pause_info() -> dict:
    """{'trading_paused': bool, 'pause_reason': str|None} -- reason is None
    when not paused, or when only the env var is forcing it (that one never
    has a 'reason')."""
    _maybe_auto_clear()
    return {
        "trading_paused": is_trading_paused(),
        "pause_reason":   _pause_reason if _runtime_paused else None,
    }


def set_paused(paused: bool) -> None:
    """Explicit /pause ('manual' -- stays until /resume) or /resume (clears
    unconditionally, including an active auto-trip)."""
    global _runtime_paused, _pause_reason, _pause_date
    _runtime_paused = paused
    _pause_reason   = "manual" if paused else None
    _pause_date     = str(date.today()) if paused else None
    _persist()


def pause_if_not_already(reason: str) -> bool:
    """Trip an automatic, self-clearing pause (loss streak / daily drawdown)
    unless a manual /pause is already in effect -- never downgrades that to
    one that clears itself at the next session. Returns True if this call
    changed anything."""
    global _runtime_paused, _pause_reason, _pause_date
    _maybe_auto_clear()
    if _runtime_paused and _pause_reason == "manual":
        return False
    if _runtime_paused and _pause_reason == reason and _pause_date == str(date.today()):
        return False
    _runtime_paused = True
    _pause_reason   = reason
    _pause_date     = str(date.today())
    _persist()
    logger.warning(f"[Pause] Auto-paused for the rest of the session — reason={reason}.")
    return True
