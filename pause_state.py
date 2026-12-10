"""
Shared trading-pause flag, checked by both the webhook path (main.py) and the
autonomous scanner (scanner.py).

TRADING_PAUSED env var only takes effect when the process starts, so toggling
it in Render requires a real redeploy to land -- a save that didn't trigger one
looks identical to "it's paused" from the dashboard while trades keep going
through. The runtime flag here is flipped in the running process immediately
(via main.py's /pause and /resume endpoints) and persisted to disk so it
survives restarts/redeploys too.
"""
import json
import logging
import os
import time

logger = logging.getLogger(__name__)

TRADING_PAUSED_ENV = os.getenv("TRADING_PAUSED", "false").strip().lower() == "true"

_PAUSE_STATE_PATH = os.path.join(
    os.path.dirname(os.getenv("TRADE_LOG_PATH", "/tmp/trade_log.json")) or ".",
    "pause_state.json",
)


def _load_runtime_pause() -> bool:
    try:
        if os.path.exists(_PAUSE_STATE_PATH):
            with open(_PAUSE_STATE_PATH, "r") as f:
                return bool(json.load(f).get("paused", False))
    except Exception as e:
        logger.warning(f"[Pause] Could not read {_PAUSE_STATE_PATH}: {e}")
    return False


_runtime_paused = _load_runtime_pause()


def is_trading_paused() -> bool:
    return TRADING_PAUSED_ENV or _runtime_paused


def set_paused(paused: bool) -> None:
    global _runtime_paused
    _runtime_paused = paused
    try:
        with open(_PAUSE_STATE_PATH, "w") as f:
            json.dump({"paused": paused, "at": time.time()}, f)
    except Exception as e:
        logger.warning(f"[Pause] Could not persist pause state to {_PAUSE_STATE_PATH}: {e}")
