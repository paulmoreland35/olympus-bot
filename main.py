"""
Olympus → TradeLocker Webhook Server
-------------------------------------
Receives TradingView alerts and places trades on TradeLocker with
automatic 2% risk-based position sizing.

TradingView alert message format (just paste {{alert.message}}):
{
  "secret": "olympus_paul_2024",
  "raw":    "{{alert.message}}"
}

Olympus sends everything needed in its message:
  🚀 BUY GBPUSD | 1 | 01:19 | ENTRY: 1.359 | SL: 1.355 | TP1: 1.363 | TP2: 1.366 | TP3: 1.379 | R:R 1:1
"""

import logging
import os
import re
import time
import json
import threading

from flask import Flask, request, jsonify
from dotenv import load_dotenv

from tradelocker_client import TradeLockerClient
from risk import calculate_lots, calculate_default_sl
from parser import parse_olympus_message, remap_symbol
from trailing import TrailingStopManager, BREAKEVEN_TP_RATIO, LOCK_IN_TP_RATIO
from trade_log import TradeLog
from scanner import start_scanner_thread

# ------------------------------------------------------------------
# Setup
# ------------------------------------------------------------------

load_dotenv()
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger(__name__)

app = Flask(__name__)

# ------------------------------------------------------------------
# Config from .env
# ------------------------------------------------------------------

TL_BASE_URL    = os.getenv("TL_BASE_URL",      "https://live.tradelocker.com/backend-api")
TL_EMAIL       = os.getenv("TL_EMAIL",          "")
TL_PASSWORD    = os.getenv("TL_PASSWORD",       "")
TL_SERVER      = os.getenv("TL_SERVER_LIVE") or os.getenv("TL_SERVER", "LIVVFX")
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET",    "")
# Mirror/forward: if set, every accepted webhook signal is relayed to these
# partner bots' /webhook so each trades the same alerts (sized to its own
# account). FORWARD_TO_URL/FORWARD_TO_SECRET is partner #1 for backward
# compatibility; add more accounts with FORWARD_TO_URL_2/FORWARD_TO_SECRET_2,
# FORWARD_TO_URL_3/FORWARD_TO_SECRET_3, etc. — each is a separate deployment
# of this same bot pointed at a different TradeLocker account.
FORWARD_TO_URL    = os.getenv("FORWARD_TO_URL",    "")
FORWARD_TO_SECRET = os.getenv("FORWARD_TO_SECRET", "")


def _load_forward_targets():
    targets = []
    if FORWARD_TO_URL:
        targets.append((
            os.getenv("FORWARD_TO_LABEL", "partner"),
            FORWARD_TO_URL,
            FORWARD_TO_SECRET,
        ))
    n = 2
    while True:
        url = os.getenv(f"FORWARD_TO_URL_{n}", "")
        if not url:
            break
        targets.append((
            os.getenv(f"FORWARD_TO_LABEL_{n}", f"partner{n}"),
            url,
            os.getenv(f"FORWARD_TO_SECRET_{n}", ""),
        ))
        n += 1
    return targets


FORWARD_TARGETS = _load_forward_targets()
if FORWARD_TARGETS:
    logger.info(
        f"[Mirror] {len(FORWARD_TARGETS)} partner account(s) configured: "
        + ", ".join(label for label, _url, _secret in FORWARD_TARGETS)
    )
RISK_PCT       = float(os.getenv("RISK_PCT",    "0.02"))
# Fixed lot size for EVERY trade (overrides risk-based sizing entirely).
# 0 = disabled (use dynamic RISK_PCT sizing). Set e.g. 0.01 per-deployment.
FIXED_LOT      = float(os.getenv("FIXED_LOT",    "0"))
DEFAULT_SL_PCT = float(os.getenv("DEFAULT_SL_PCT", "0.01"))
# When an alert has no take-profit, set TP at this multiple of the SL distance
# (e.g. 1.5 = risk:reward of 1.5:1). Tunable via env without a code change.
DEFAULT_TP_RR  = float(os.getenv("DEFAULT_TP_RR", "1.5"))
# Per-indicator fixed-point SL/TP overrides, for indicators whose alerts
# carry no SL/TP of their own. Configure via SL_POINTS_<NAME>/TP_POINTS_<NAME>
# env vars (e.g. SL_POINTS_ELITE=60, TP_POINTS_ELITE=30) — <NAME> is matched
# case-insensitively against the raw alert text, or an explicit "source"
# field in the JSON payload. Only applies to the matching indicator; every
# other signal missing SL/TP still uses DEFAULT_SL_PCT/DEFAULT_TP_RR below.
# Only makes sense for point-based instruments (indices) — don't configure
# on deployments also trading forex/metals.
# DEFAULT_SL_POINTS/DEFAULT_TP_POINTS are kept as the legacy name for
# "PHOENIX" specifically, so already-configured deployments keep working.
_LEGACY_POINTS_ALIASES = {"PHOENIX": ("DEFAULT_SL_POINTS", "DEFAULT_TP_POINTS")}

# Extra raw-text phrases that also count as a match for a given name, for
# indicators whose alert text doesn't always contain the name itself (e.g.
# Phoenix's "Day Trader"/"Scalper" sub-modes). Add more per-deployment via
# SOURCE_ALIASES_<NAME>="phrase one,phrase two" without a code change.
_BUILTIN_RAW_TEXT_ALIASES = {"PHOENIX": ["day trader", "scalper"]}


def _raw_text_aliases_for(name: str) -> list:
    aliases = list(_BUILTIN_RAW_TEXT_ALIASES.get(name, []))
    extra = os.getenv(f"SOURCE_ALIASES_{name}", "")
    aliases += [a.strip().lower() for a in extra.split(",") if a.strip()]
    return aliases


def _lookup_named_points_override(raw_body: str, data):
    """
    Find a per-indicator fixed SL/TP point override for this signal. Matched
    by "?source=" on the webhook URL, an explicit "source" field in the
    JSON payload, or by a configured <NAME> (or one of its raw-text
    aliases) appearing case-insensitively in the raw alert text. Returns
    (sl_points, tp_points, name) or None if nothing is configured/matches.
    """
    explicit_source = (
        request.args.get("source", "").strip().upper()
        or (str(data.get("source", "")).strip().upper() if isinstance(data, dict) else "")
    )
    raw_lower = raw_body.lower()

    names = {key[len("SL_POINTS_"):] for key in os.environ if key.startswith("SL_POINTS_")}
    names.update(_LEGACY_POINTS_ALIASES.keys())

    for name in names:
        sl_key, tp_key = _LEGACY_POINTS_ALIASES.get(name, (f"SL_POINTS_{name}", f"TP_POINTS_{name}"))
        try:
            sl_pts = float(os.getenv(sl_key, "0"))
            tp_pts = float(os.getenv(tp_key, "0"))
        except ValueError:
            continue
        if sl_pts <= 0 or tp_pts <= 0:
            continue
        text_match = name.lower() in raw_lower or any(
            alias in raw_lower for alias in _raw_text_aliases_for(name)
        )
        if explicit_source == name or text_match:
            return sl_pts, tp_pts, name
    return None


def _detect_source(raw_body, data):
    """
    Best-effort indicator/scanner name for per-source P&L attribution.
    Priority: "?source=" on the webhook URL  ->  explicit "source" field
    in JSON  ->  the indicator name that prefixes the raw alert text
    (everything before the first BUY/SELL)  ->  "JSON/manual" for
    source-less structured alerts  ->  "unknown".

    The URL param is the one that works for EVERY alert type, including
    indicators (e.g. Optimal Scanner, Elite Smart Money Scanner) that call
    alert() directly in Pine — TradingView ignores whatever's typed in
    the Message box for those, so a JSON "source" field can never reach
    us; only the webhook URL itself is under your control there. Add
    "&source=<name>" to that alert's webhook URL for exact tagging
    regardless of its alert type.
    """
    url_source = request.args.get("source")
    if url_source:
        return url_source.strip()[:40] or "unknown"

    text = ""
    if isinstance(data, dict):
        if data.get("source"):
            return str(data["source"]).strip()[:40] or "unknown"
        if data.get("raw"):
            text = str(data.get("raw"))
    if not text:
        text = raw_body or ""
    text = text.strip()
    if not text:
        return "JSON/manual"
    # Indicator name = the text before the first BUY/SELL keyword,
    # with emojis/punctuation stripped.
    head = re.split(r'\b(?:BUY|SELL)\b', text, flags=re.IGNORECASE)[0]
    head = re.sub(r'[^A-Za-z0-9 &]+', ' ', head)
    head = re.sub(r'\s+', ' ', head).strip()
    return head[:40] if head else "unknown"

# Daily drawdown limit — bot stops taking new trades for the rest of the day
# once account balance drops this % below the day's opening balance.
# e.g. 0.15 = halt if down 15% on the day. With BOT_ONLY_DRAWDOWN on (the
# default), this is measured against scanner/bot trades' own realized P&L.
MAX_DAILY_DRAWDOWN_PCT = float(os.getenv("MAX_DAILY_DRAWDOWN_PCT", "0.15"))

# Max scanner-placed trades allowed open at the same time. Manual trades on
# the same account don't count. Reinstated after unbounded stacking (removed
# entirely per an earlier request) was the direct trigger for the October
# wipeout.
MAX_OPEN_SCANNER_TRADES = int(os.getenv("MAX_OPEN_SCANNER_TRADES", "5"))

# Consecutive scanner-trade losses (win or breakeven resets the count) before
# pausing new trades for the rest of the session.
MAX_SCANNER_LOSS_STREAK = int(os.getenv("MAX_SCANNER_LOSS_STREAK", "5"))

# How often the trailing loop polls open positions (seconds).
# 8s balances catching fast scalps against TradeLocker's rate limit on the
# /positions endpoint — 5s + the per-position quote calls was triggering 429s
# that stopped the loop from reading positions at all (breaking trailing).
TRAILING_POLL_SEC = int(os.getenv("TRAILING_POLL_SEC", "8"))

# Master pause switch — stops new trades from both the webhook and the
# autonomous scanner without touching TradingView alerts. Existing open
# positions still get managed by the trailing loop (SL/TP still apply) —
# this only blocks new entries. See pause_state.py: the TRADING_PAUSED env
# var only takes effect on a redeploy, so use the /pause and /resume
# endpoints below instead — they flip a flag in the running process
# immediately and persist it to disk so it survives restarts too.
from pause_state import is_trading_paused, set_paused, pause_if_not_already, pause_info, TRADING_PAUSED_ENV
if TRADING_PAUSED_ENV:
    logger.warning("[Pause] TRADING_PAUSED env var is set — no new trades will be placed.")
if is_trading_paused():
    logger.warning("[Pause] Trading is paused — no new trades will be placed until /resume is called.")

# Direction filter — set LONGS_ONLY=true to ignore every SELL signal (both
# webhook and scanner). Shorts systematically underperform longs on trending
# indices; this drops them entirely. Per-deployment via env.
LONGS_ONLY = os.getenv("LONGS_ONLY", "false").strip().lower() == "true"
if LONGS_ONLY:
    logger.warning("[Filter] LONGS_ONLY is set — SELL signals will be ignored.")

# Ticker blocklist — comma-separated symbols to reject outright, e.g.
# BLOCKED_TICKERS=NAS100,US30. Checked after symbol remapping, so it matches
# the broker's own instrument name regardless of what the alert called it.
# A server-side backstop for "stop trading this instrument" independent of
# whatever's still configured on the TradingView side.
BLOCKED_TICKERS = {t.strip().upper() for t in os.getenv("BLOCKED_TICKERS", "").split(",") if t.strip()}
if BLOCKED_TICKERS:
    logger.warning(f"[Filter] BLOCKED_TICKERS set — rejecting: {', '.join(sorted(BLOCKED_TICKERS))}")

# ------------------------------------------------------------------
# Trailing stop manager + trade log (singletons)
# ------------------------------------------------------------------

trailing_manager = TrailingStopManager()
trade_log        = TradeLog()

# Tracks the most recent inbound TradingView webhook so we can confirm alerts
# are actually reaching the bot (read by /report and the daily email).
WEBHOOK_STATUS = {
    "last_received_utc": None,   # ISO timestamp of the last webhook hit
    "last_summary":      None,   # e.g. "BUY NAS100" or "rejected: bad secret"
    "total_received":    0,      # count since this deploy
    "last_accepted_utc": None,   # last webhook that passed auth + parsed OK
    "last_raw":           None,  # full raw body of the last webhook hit (secret redacted) — debug only, never exposed via /report
}

# Short rolling history of raw webhook bodies (secret redacted), newest
# last — debug only, read via /last-webhook. A single "last_raw" slot
# means checking only periodically can miss a distinct scanner's format
# entirely if another one fires in between checks; keeping the last 20
# lets us see every scanner that has fired recently, not just the latest.
from collections import deque as _deque
RAW_WEBHOOK_HISTORY = _deque(maxlen=20)


def _forward_signal(action, ticker, entry, sl, tp1, dry_run):
    """Relay an accepted signal to every partner bot (mirror). Best-effort —
    each target is independent, so one down/slow partner never blocks the
    others or this bot's own trade."""
    if not FORWARD_TARGETS:
        return
    import requests as _rq
    for label, url, secret in FORWARD_TARGETS:
        try:
            payload = {
                "secret": secret,
                "action": action,
                "ticker": ticker,
                "price":  entry,
            }
            if sl and sl > 0:
                payload["sl"] = sl
            if tp1 and tp1 > 0:
                payload["tp"] = tp1
            if dry_run:
                payload["dry_run"] = True
            # Short timeout so a slow/down partner never blocks our own trade.
            r = _rq.post(url, json=payload, timeout=8)
            logger.info(f"[Mirror] Forwarded {action.upper()} {ticker} -> {label} ({url}) "
                        f"(status {r.status_code})")
        except Exception as e:
            logger.warning(f"[Mirror] Forward to {label} ({url}) failed (own trade unaffected): {e}")


def _record_webhook(summary: str, accepted: bool = False, count: bool = True, raw: str = None):
    from datetime import datetime as _dt, timezone as _tz
    now = _dt.now(_tz.utc).isoformat()
    WEBHOOK_STATUS["last_received_utc"] = now
    WEBHOOK_STATUS["last_summary"]      = summary
    if count:
        WEBHOOK_STATUS["total_received"] += 1
    if accepted:
        WEBHOOK_STATUS["last_accepted_utc"] = now
    if raw is not None:
        # Redact the webhook secret wherever it appears (e.g. embedded in a
        # JSON "secret" field) before storing — this is surfaced by a
        # secret-protected debug endpoint, but never leak the secret itself.
        masked = raw
        if WEBHOOK_SECRET:
            masked = masked.replace(WEBHOOK_SECRET, "***REDACTED***")
        masked = masked[:2000]
        WEBHOOK_STATUS["last_raw"] = masked
        RAW_WEBHOOK_HISTORY.append({"received_utc": now, "raw": masked})

# Start autonomous scanner at module load (runs under gunicorn, not just __main__)
if os.getenv("TWELVE_DATA_API_KEY"):
    start_scanner_thread()

# Start the daily report emailer (only on the bot that has RESEND_API_KEY set)
from daily_report import start_report_thread, send_report_now
if os.getenv("RESEND_API_KEY"):
    start_report_thread()

# ------------------------------------------------------------------
# Daily drawdown tracker
# ------------------------------------------------------------------

from datetime import date as _date

_drawdown_lock       = threading.Lock()
_day_open_balance    = 0.0   # balance recorded at first trade of the day
_day_open_date       = None  # the calendar date that balance belongs to

# Bot-only drawdown accounting. When BOT_ONLY_DRAWDOWN is on, the daily loss
# limit is measured against the BOT'S OWN realized P&L only — the user's manual
# trades on the same account never count, so they can't halt the bot.
BOT_ONLY_DRAWDOWN = os.getenv("BOT_ONLY_DRAWDOWN", "true").lower() == "true"
_bot_positions    = {}       # position_id(str) -> ticker, positions the bot opened
_bot_day_pnl      = 0.0      # sum of realized P&L of bot positions closed today
_bot_pnl_date     = None     # calendar date _bot_day_pnl belongs to


def _register_bot_position(position_id: str, ticker: str):
    """Mark a position as bot-owned so its close counts toward bot-only P&L."""
    with _drawdown_lock:
        _bot_positions[str(position_id)] = ticker
    logger.info(f"[BotDD] Tracking bot position {position_id} ({ticker}).")


def _record_bot_close(position_id: str, pnl: float):
    """Add a closed bot position's realized P&L to today's bot P&L tally."""
    global _bot_day_pnl, _bot_pnl_date
    pid = str(position_id)
    with _drawdown_lock:
        if pid not in _bot_positions:
            return  # not a bot position (manual trade) — ignore
        today = _date.today()
        if _bot_pnl_date != today:
            _bot_day_pnl  = 0.0
            _bot_pnl_date = today
        _bot_day_pnl += float(pnl or 0)
        _bot_positions.pop(pid, None)
        running = _bot_day_pnl
    logger.info(f"[BotDD] Bot position {pid} closed P&L ${pnl:,.2f} — "
                f"bot day P&L now ${running:,.2f}.")


_scanner_loss_streak = 0


def _record_scanner_trade_outcome(pnl: float):
    """
    Consecutive-loss circuit breaker for scanner trades only — a win or
    breakeven resets the streak, a loss extends it, and hitting
    MAX_SCANNER_LOSS_STREAK pauses new trades for the rest of the session
    (auto-clears at the next calendar day, same as the daily drawdown halt).
    """
    global _scanner_loss_streak
    with _drawdown_lock:
        if pnl is not None and pnl < 0:
            _scanner_loss_streak += 1
        elif pnl is not None and pnl > 0:
            _scanner_loss_streak = 0
        streak = _scanner_loss_streak
    if streak >= MAX_SCANNER_LOSS_STREAK:
        if pause_if_not_already("loss_streak"):
            logger.warning(
                f"[LossStreak] {streak} consecutive scanner-trade losses — "
                f"pausing new trades until the next session."
            )


def _link_trade_position(client, trade_id: str, ticker: str, action: str,
                          entry: float = 0, tp1: float = 0):
    """
    Background lookup that links a freshly-placed order to its broker
    position ID (retrying, since the position may not be visible via the
    API for a moment right after the order fills, and TradeLocker's
    positions endpoint can also rate-limit under a burst of near-
    simultaneous orders), tags it as bot-owned for bot-only drawdown
    accounting, and — if the broker dropped the TP on the order — hands
    the intended TP1 to the trailing manager so two-stage breakeven/
    lock-in still works off it. Always run off-thread from the webhook
    response — TradingView times out webhook deliveries after just a few
    seconds, so this must never block the response.

    Candidates are ranked by closeness of openPrice to our own entry price
    and claimed atomically via trade_log.try_claim_position(), so that
    several same-ticker-same-side trades opened within the same second
    (a real scenario — TradeLocker positions endpoint has returned
    multiple matches for a single burst of alerts) each land on their own
    distinct broker position instead of racing for the same one.
    """
    matched = False
    # 3 attempts is enough for the position to appear; get_open_positions now
    # absorbs 429s internally with backoff, so we no longer need a long burst
    # of rapid lookups here (that burst was itself triggering the rate limit).
    for attempt in range(3):
        try:
            candidates = [
                p for p in client.get_open_positions()
                if p.get("name", "").upper() == ticker.upper() and p.get("side") == action
            ]
            candidates.sort(key=lambda p: abs(float(p.get("openPrice", 0) or 0) - entry))
            for p in candidates:
                if trade_log.try_claim_position(trade_id, str(p["id"])):
                    if BOT_ONLY_DRAWDOWN and str(p["id"]) not in _bot_positions:
                        _register_bot_position(str(p["id"]), ticker)
                    if tp1 and tp1 > 0 and not (p.get("takeProfit") or 0):
                        trailing_manager.register_tp(str(p["id"]), tp1)
                    matched = True
                    break
        except Exception as e:
            err = str(e)
            logger.warning(f"[TradeLog] Position lookup failed (attempt {attempt + 1}): {e}")
            if "429" in err or "Too Many Requests" in err.lower():
                time.sleep(5)
                continue
        if matched:
            break
        time.sleep(2)
    if not matched:
        logger.warning(f"Could not link trade {trade_id} to a position ID after retries.")


def _reconcile_and_cleanup(client) -> dict:
    """
    Close out trade-log entries that never got linked to a broker position
    by matching them against TradeLocker's own order history (broker
    truth, independent of this log's own bookkeeping) — used by both the
    /reconcile-trades endpoint and the trailing loop's periodic auto-run.

    Anything still unmatched against closed history is NOT auto-closed as
    a phantom, even if it's also absent from current open positions — that
    combination was assumed to mean "never filled", but LIVVFX/TradeLocker
    has been observed returning an empty positions list while the market
    is simply closed, for real positions that are just frozen until it
    reopens. Auto-closing on that basis already mis-marked 3 real open
    trades once. These are only surfaced as "no_fill_candidates" for a
    human to check against the broker's own app before ever calling
    mark_unlinked on them manually via /mark-unlinked.
    """
    closed = client.get_closed_trades()
    open_positions = client.get_open_positions()

    result = trade_log.reconcile_orphans(closed)

    open_ticker_sides = {
        (str(p.get("name", "")).upper(), p.get("side")) for p in open_positions
    }
    no_fill_candidates = []
    for trade_id in result["unmatched"]:
        ts = trade_log.get_ticker_side(trade_id)
        if ts is not None and ts not in open_ticker_sides:
            no_fill_candidates.append(trade_id)
    result["no_fill_candidates"] = no_fill_candidates
    return result


def _update_day_open(balance: float):
    """Record today's opening balance on the first call each day."""
    global _day_open_balance, _day_open_date
    today = _date.today()
    with _drawdown_lock:
        if _day_open_date != today:
            _day_open_balance = balance
            _day_open_date    = today
            logger.info(
                f"[Drawdown] New trading day {today} — "
                f"day-open balance: ${balance:,.2f}"
            )


def _is_halted(current_balance: float) -> tuple[bool, str]:
    """
    Returns (halted, reason_string).
    Halted = True when today's loss has hit MAX_DAILY_DRAWDOWN_PCT.

    BOT_ONLY_DRAWDOWN on  -> measured against the bot's own realized P&L only
                             (manual trades excluded, so they never halt it).
    BOT_ONLY_DRAWDOWN off -> measured against whole-account balance (legacy).
    """
    with _drawdown_lock:
        open_bal = _day_open_balance
        bot_pnl  = _bot_day_pnl if _bot_pnl_date == _date.today() else 0.0

    if open_bal <= 0:
        return False, ""

    limit = MAX_DAILY_DRAWDOWN_PCT

    if BOT_ONLY_DRAWDOWN:
        limit_usd = limit * open_bal
        if bot_pnl <= -limit_usd:
            reason = (
                f"Bot daily loss limit reached: bot is down ${-bot_pnl:,.2f} today "
                f"(limit ${limit_usd:,.2f} = {limit*100:.0f}% of ${open_bal:,.2f}). "
                f"Manual trades excluded. No new bot trades until tomorrow."
            )
            return True, reason

        # Hard backstop — bot-only tracking depends entirely on every trade
        # successfully linking to its broker position (see
        # _link_trade_position). If linking fails en masse (e.g. the
        # broker rate-limiting under heavy trade volume, as happened on
        # 2026-10-28), bot_pnl silently stays at 0 regardless of real
        # losses, and the check above never fires no matter how much the
        # account actually loses. Independent of bot-only tracking, halt
        # anyway if the WHOLE account has fallen further than a wide
        # multiple of the normal limit — wide enough to never trip on
        # ordinary manual trading, but tight enough to catch exactly the
        # silent-tracking-failure scenario that let a 35% loss go uncaught.
        hard_mult = float(os.getenv("HARD_BACKSTOP_MULT", "1.5"))
        hard_loss_pct = (open_bal - current_balance) / open_bal
        if hard_loss_pct >= limit * hard_mult:
            reason = (
                f"HARD BACKSTOP: whole-account loss {hard_loss_pct*100:.1f}% today "
                f"exceeds {hard_mult:.1f}x the normal {limit*100:.0f}% bot-only limit, "
                f"even though tracked bot P&L (${bot_pnl:,.2f}) didn't trip it — "
                f"likely a position-linking failure masking real losses. "
                f"Day-open: ${open_bal:,.2f} | Now: ${current_balance:,.2f}. "
                f"No new trades until tomorrow."
            )
            return True, reason
        return False, ""

    loss_pct = (open_bal - current_balance) / open_bal
    if loss_pct >= limit:
        reason = (
            f"Daily drawdown limit reached: account is down "
            f"{loss_pct*100:.1f}% today "
            f"(limit {limit*100:.0f}%). "
            f"Day-open: ${open_bal:,.2f} | Now: ${current_balance:,.2f}. "
            f"No new trades until tomorrow."
        )
        return True, reason

    return False, ""

# ------------------------------------------------------------------
# Background trailing stop loop
# ------------------------------------------------------------------

def _trailing_loop():
    """
    Daemon thread that wakes up every TRAILING_POLL_SEC seconds,
    fetches all open positions from TradeLocker, and:
      - Applies breakeven / trailing SL moves
      - Detects closed positions and logs the exit to the trade log
    Works on ALL open positions — bot-placed and manual alike.
    """
    client       = None
    prev_pos_map: dict[str, dict] = {}   # position_id → last known position data
    _last_reconcile = 0.0                 # epoch secs of last orphan reconcile

    while True:
        try:
            # Periodically reconcile orphaned trade-log entries against broker
            # history (every 5 min). Live position-linking can fail under rate
            # limits, leaving entries stuck "open" with no outcome — this closes
            # them out from broker truth so per-scanner P&L actually populates.
            # Trades absent from both open and closed broker state are only
            # logged as no-fill candidates, never auto-closed — LIVVFX has been
            # observed returning an empty positions list while the market is
            # simply closed, which mis-marked 3 real open trades as phantom
            # when this used to auto-close them. Use /mark-unlinked manually,
            # after checking the broker's own app, if one is confirmed dead.
            if client is not None and (time.time() - _last_reconcile) > 300:
                try:
                    res = _reconcile_and_cleanup(client)
                    if res.get("matched"):
                        logger.info(f"[Reconcile] Closed {len(res['matched'])} orphaned trades.")
                    if res.get("no_fill_candidates"):
                        logger.info(f"[Reconcile] {len(res['no_fill_candidates'])} trade(s) look "
                                    f"like no-fills (no matching open or closed position) — NOT "
                                    f"auto-closed, check broker app + /mark-unlinked if confirmed: "
                                    f"{res['no_fill_candidates']}")
                except Exception as rec_err:
                    logger.warning(f"[Reconcile] Failed: {rec_err}")
                _last_reconcile = time.time()

            # (Re-)authenticate when client is missing
            if client is None:
                if not TL_EMAIL or not TL_PASSWORD:
                    time.sleep(TRAILING_POLL_SEC)
                    continue
                client = TradeLockerClient(
                    base_url=TL_BASE_URL,
                    email=TL_EMAIL,
                    password=TL_PASSWORD,
                    server=TL_SERVER,
                )
                client.authenticate()
                logger.info("[Trailing] Loop client authenticated.")

            # Anchor today's opening balance once per day (for daily P&L in the
            # report). Only hits the balance API when the calendar day flips.
            if _day_open_date != _date.today():
                try:
                    _update_day_open(client.get_balance())
                except Exception as anchor_err:
                    logger.warning(f"[Trailing] Could not anchor day-open: {anchor_err}")

            positions    = client.get_open_positions()
            current_ids  = {p["id"] for p in positions}

            # Enrich each position with a LIVE market price so the trailing
            # manager triggers on the real price, not one inferred from P&L +
            # an assumed contract size. Fail-safe: if the quote fetch fails,
            # leave it unset and the manager falls back to its P&L derivation.
            #
            # Fetch ONE quote per unique ticker, not per position — with the
            # per-symbol stacking limit removed, many open positions can
            # share the same ticker (e.g. a dozen NAS100 trades at once), and
            # fetching the same symbol's price redundantly for each was what
            # scaled this loop's API call count with open-position count
            # rather than with instrument count, overwhelming TradeLocker's
            # rate limit on 2026-10-28 and starving every trade's position
            # linking of working lookups for the rest of the day.
            quote_cache: dict[str, float] = {}
            for p in positions:
                name = p.get("name", "")
                if name not in quote_cache:
                    try:
                        px = client.get_quote(name)
                        quote_cache[name] = px if px and px > 0 else None
                    except Exception:
                        quote_cache[name] = None
                px = quote_cache.get(name)
                if px:
                    p["currentPrice"] = px

            # ---- Detect closed positions ----
            for pid, last_pos in prev_pos_map.items():
                if pid not in current_ids:
                    # Position has closed since last poll
                    entry      = last_pos.get("openPrice", 0)
                    last_pnl   = last_pos.get("unrealisedPnl", 0)
                    side       = last_pos.get("side", "")
                    ticker     = last_pos.get("name", "?")

                    # Approximate exit price from last known P&L
                    from risk import _contract_size
                    qty      = last_pos.get("qty", 0)
                    contract = _contract_size(ticker)
                    if entry and qty and contract:
                        price_move  = last_pnl / (qty * contract) if (qty * contract) else 0
                        exit_price  = (entry + price_move) if side == "buy" else (entry - price_move)
                    else:
                        exit_price = entry

                    # Determine exit reason
                    sl = last_pos.get("stopLoss", 0)
                    tp = last_pos.get("takeProfit", 0)
                    if sl and abs(exit_price - sl) / sl < 0.001:
                        reason = "sl"
                    elif tp and abs(exit_price - tp) / tp < 0.001:
                        reason = "tp1"
                    else:
                        reason = "manual"

                    trade_log.log_exit(pid, exit_price, last_pnl, reason)

                    # Bot-only drawdown: if this was a bot-owned position,
                    # add its realized P&L to today's bot tally. Check
                    # ownership before _record_bot_close pops it, so the
                    # loss-streak breaker below only ever counts scanner
                    # trades, never the user's own manual trades.
                    was_bot_position = str(pid) in _bot_positions
                    _record_bot_close(str(pid), last_pnl)
                    if was_bot_position:
                        _record_scanner_trade_outcome(last_pnl)

            # Update previous position map
            prev_pos_map = {p["id"]: p for p in positions}

            if not positions:
                logger.debug("[Trailing] No open positions.")
            else:
                updates = trailing_manager.process(positions)
                for pos_id, new_sl in updates:
                    try:
                        client.modify_position_sl(pos_id, new_sl)
                    except Exception as modify_err:
                        logger.error(
                            f"[Trailing] Failed to update SL for position "
                            f"{pos_id} → {new_sl}: {modify_err}"
                        )

        except Exception as e:
            err = str(e)
            if "401" in err or "Unauthorized" in err.lower():
                logger.warning("[Trailing] Auth expired — re-authenticating.")
                client = None
            elif "429" in err or "Too Many Requests" in err.lower():
                logger.warning("[Trailing] Rate limited — backing off 60s.")
                time.sleep(60)
                continue
            elif any(x in err for x in ("502", "503", "Bad Gateway", "Service Unavailable")):
                logger.warning(f"[Trailing] Broker server error — backing off 30s. ({err[:80]})")
                time.sleep(30)
                continue
            else:
                logger.error(f"[Trailing] Unexpected error — reinitialising client: {e}")
                client = None

        time.sleep(TRAILING_POLL_SEC)


_trailing_thread = threading.Thread(
    target=_trailing_loop, daemon=True, name="trailing-loop"
)
_trailing_thread.start()
logger.info(f"[Trailing] Background loop started (polling every {TRAILING_POLL_SEC}s).")

# ------------------------------------------------------------------
# Health check
# ------------------------------------------------------------------

@app.route("/", methods=["GET"])
def health():
    # RAILWAY_GIT_COMMIT_SHA (Railway) / RENDER_GIT_COMMIT (Render) are each
    # auto-injected by their respective host on every deploy — lets you
    # confirm each account's bot is actually running the latest pushed code
    # (hit / on each deployment and compare to `git log`), whichever host
    # it's running on.
    commit = (os.getenv("RAILWAY_GIT_COMMIT_SHA") or os.getenv("RENDER_GIT_COMMIT") or "unknown")[:7]
    # trade_log defaults to /tmp, which Railway wipes on every redeploy — a
    # non-/tmp path here means TRADE_LOG_PATH is pointed at a mounted
    # Volume and trade history will actually survive future deploys.
    log_path = trade_log.log_path
    return jsonify({
        "status":              "Olympus bot is running ✓",
        "commit":              commit,
        "trade_log_path":      log_path,
        "trade_log_persistent": not log_path.startswith("/tmp"),
        **pause_info(),
    }), 200

# ------------------------------------------------------------------
# Trailing stop status
# ------------------------------------------------------------------

@app.route("/trailing", methods=["GET"])
def trailing_status():
    """Shows all positions currently being trailed."""
    return jsonify(trailing_manager.status()), 200

# ------------------------------------------------------------------
# Daily risk status
# ------------------------------------------------------------------

@app.route("/risk", methods=["GET"])
def risk_status():
    """Shows today's drawdown vs the 7% limit."""
    try:
        client = TradeLockerClient(
            base_url=TL_BASE_URL, email=TL_EMAIL,
            password=TL_PASSWORD, server=TL_SERVER,
        )
        client.authenticate()
        current_balance = client.get_balance()
    except Exception:
        current_balance = 0.0

    with _drawdown_lock:
        open_bal  = _day_open_balance
        open_day  = str(_day_open_date)

    loss_pct  = ((open_bal - current_balance) / open_bal * 100) if open_bal > 0 else 0
    halted, _ = _is_halted(current_balance)

    return jsonify({
        "trading_day":        open_day,
        "day_open_balance":   round(open_bal, 2),
        "current_balance":    round(current_balance, 2),
        "loss_today_pct":     round(loss_pct, 2),
        "daily_limit_pct":    round(MAX_DAILY_DRAWDOWN_PCT * 100, 1),
        "trading_halted":     halted,
        "status":             "🔴 HALTED — limit hit" if halted else "🟢 Trading allowed",
    }), 200

@app.route("/positions", methods=["POST", "GET"])
def positions():
    """
    Raw open positions straight from the broker — ticker, side, entry,
    SL, TP, qty — regardless of whether the bot placed them. Trailing
    manages every open position the same way, bot-placed or manual, but
    only if it has a stop loss set; this is the direct way to check that,
    since /trailing only shows positions it's already tracking (which
    silently excludes anything with no SL) and /trades only knows about
    trades the bot itself logged. Secret-protected — this is account data.
    """
    secret = request.args.get("secret") or (request.get_json(silent=True) or {}).get("secret")
    if WEBHOOK_SECRET and secret != WEBHOOK_SECRET:
        return jsonify({"error": "Unauthorized"}), 401

    try:
        client = TradeLockerClient(
            base_url=TL_BASE_URL, email=TL_EMAIL,
            password=TL_PASSWORD, server=TL_SERVER,
        )
        client.authenticate()
        raw = client.get_open_positions()
    except Exception as e:
        return jsonify({"error": "Broker connection failed", "detail": str(e)}), 502

    out = [{
        "id":         p.get("id"),
        "ticker":     p.get("name"),
        "side":       p.get("side"),
        "qty":        p.get("qty"),
        "entry":      p.get("openPrice"),
        "sl":         p.get("stopLoss") or None,
        "tp":         p.get("takeProfit") or None,
        "has_sl":     bool(p.get("stopLoss")),
        "has_tp":     bool(p.get("takeProfit")),
    } for p in raw]

    return jsonify({"count": len(out), "positions": out}), 200

# ------------------------------------------------------------------
# Trade log endpoints
# ------------------------------------------------------------------

@app.route("/trades", methods=["GET"])
def trades_summary():
    """Overall performance summary + recent closed trades."""
    return jsonify({
        "summary": trade_log.summary(),
        "recent":  trade_log.get_recent(20),
    }), 200

@app.route("/trades/open", methods=["GET"])
def trades_open():
    """All currently open (not yet exited) trades."""
    return jsonify(trade_log.get_open_trades()), 200

@app.route("/trades-by-source", methods=["GET"])
def trades_by_source():
    """
    Win/loss and net P&L broken down by originating scanner/indicator, so you
    can see exactly which signal source is winning or losing. Only counts
    trades logged since source-tagging was added. ?limit=N caps how many
    recent closed trades are considered (default 1000).
    """
    try:
        limit = int(request.args.get("limit", "1000"))
    except Exception:
        limit = 1000
    closed = trade_log.get_recent(limit)

    def _agg(rows):
        wins   = [r for r in rows if r.get("outcome") == "win"]
        losses = [r for r in rows if r.get("outcome") == "loss"]
        net    = sum(float(r.get("pnl") or 0) for r in rows)
        return {
            "trades":   len(rows),
            "wins":     len(wins),
            "losses":   len(losses),
            "win_rate_pct": round(100 * len(wins) / len(rows), 1) if rows else 0,
            "net_pnl":  round(net, 2),
        }

    by_source = {}
    for r in closed:
        src = r.get("source") or "unknown"
        by_source.setdefault(src, []).append(r)

    out = {"total_closed": len(closed), "by_source": {}}
    for src, rows in sorted(by_source.items(), key=lambda kv: _agg(kv[1])["net_pnl"]):
        agg = _agg(rows)
        # also split each source by side
        agg["buy"]  = _agg([r for r in rows if r.get("side") == "buy"])
        agg["sell"] = _agg([r for r in rows if r.get("side") == "sell"])
        out["by_source"][src] = agg
    return jsonify(out), 200

# ------------------------------------------------------------------
# Daily report endpoint — machine-readable snapshot for the report agent
# ------------------------------------------------------------------

@app.route("/report", methods=["GET"])
def report():
    """
    Returns a JSON snapshot of account performance for the daily report:
      account balance/equity, day-open balance + drawdown, open positions,
      closed-trade history (TP/SL outcomes), and scanner health.
    Pulls live data straight from TradeLocker so it survives redeploys.
    """
    out = {"account": os.getenv("TL_ACC_NUM", "default"), "server": TL_SERVER}

    # --- Broker data ---
    try:
        client = TradeLockerClient(
            base_url=TL_BASE_URL, email=TL_EMAIL,
            password=TL_PASSWORD, server=TL_SERVER,
        )
        client.authenticate()
        balance = client.get_balance()
        out["balance"]    = round(balance, 2)
        out["account_id"] = client.account_id

        try:
            open_positions = client.get_open_positions()
        except Exception as e:
            open_positions = []
            out["open_positions_error"] = str(e)
        out["open_positions"] = [
            {
                "ticker": p.get("name"), "side": p.get("side"),
                "qty": p.get("qty"), "entry": p.get("openPrice"),
                "sl": p.get("stopLoss"), "tp": p.get("takeProfit"),
                "unrealised_pnl": p.get("unrealisedPnl"),
            }
            for p in open_positions
        ]

        # Closed trades window. Default 24h (daily scope); ?days=N widens it
        # for per-symbol performance analysis. Win/loss is by price direction.
        try:
            days = max(1, min(int(request.args.get("days", "1")), 90))
        except Exception:
            days = 1
        since_ms = int(time.time() * 1000) - days * 24 * 3600 * 1000
        closed = client.get_closed_trades(since_ms=since_ms)
        out["window_days"] = days
        wins   = [c for c in closed if c.get("outcome") == "win"]
        losses = [c for c in closed if c.get("outcome") == "loss"]
        out["closed_trades"] = [
            {
                "ticker": c.get("name"), "side": c.get("side"),
                "qty": c.get("qty"), "entry": c.get("openPrice"),
                "exit": c.get("closePrice"), "move": c.get("move"),
                "outcome": (c.get("outcome") or "").upper(),
                "reason": (c.get("exit_reason") or "").upper(),
                "closed_at": c.get("closedAt"),
            }
            for c in closed
        ]
        out["stats"] = {
            "total_closed": len(closed),
            "wins": len(wins),
            "losses": len(losses),
            "win_rate_pct": round(100 * len(wins) / len(closed), 1) if closed else 0,
        }

        # Drawdown state
        with _drawdown_lock:
            day_open = _day_open_balance
            bot_pnl  = _bot_day_pnl if _bot_pnl_date == _date.today() else 0.0
            bot_pos_count = len(_bot_positions)
        out["day_open_balance"] = round(day_open, 2)
        if day_open > 0:
            out["day_pnl"]      = round(balance - day_open, 2)
            out["day_pnl_pct"]  = round(100 * (balance - day_open) / day_open, 2)
        out["drawdown_mode"]    = "bot_only" if BOT_ONLY_DRAWDOWN else "whole_account"
        out["bot_day_pnl"]      = round(bot_pnl, 2)
        out["bot_open_tracked"] = bot_pos_count
        if BOT_ONLY_DRAWDOWN and day_open > 0:
            out["bot_loss_limit_usd"] = round(MAX_DAILY_DRAWDOWN_PCT * day_open, 2)
        halted, halt_reason = _is_halted(balance)
        out["drawdown_halted"] = halted
        out["drawdown_reason"] = halt_reason or None

    except Exception as e:
        out["broker_error"] = str(e)
        logger.error(f"[Report] Broker fetch failed: {e}")

    # --- Scanner health ---
    try:
        from scanner import SCANNER_STATUS
        out["scanner"] = dict(SCANNER_STATUS)
        out["scanner"]["api_key_set"] = bool(os.getenv("TWELVE_DATA_API_KEY"))
    except Exception as e:
        out["scanner"] = {"error": str(e)}

    # --- Webhook (TradingView alerts) health ---
    # last_raw is debug-only (full alert text) — never expose it on this
    # public, unauthenticated endpoint. Use /last-webhook (secret-protected).
    out["webhooks"] = {k: v for k, v in WEBHOOK_STATUS.items() if k != "last_raw"}

    # --- Local trade log (entries the bot itself placed this deploy) ---
    try:
        out["bot_logged_trades"] = trade_log.get_open_trades()
    except Exception:
        pass

    # --- Per-scanner (source) win/loss, for the daily report ---
    try:
        closed = trade_log.get_recent(1000)
        by_src = {}
        for r in closed:
            by_src.setdefault(r.get("source") or "unknown", []).append(r)
        src_out = {}
        for src, rows in by_src.items():
            wins = [r for r in rows if r.get("outcome") == "win"]
            src_out[src] = {
                "trades": len(rows),
                "wins": len(wins),
                "losses": len([r for r in rows if r.get("outcome") == "loss"]),
                "win_rate_pct": round(100 * len(wins) / len(rows), 1) if rows else 0,
                "net_pnl": round(sum(float(r.get("pnl") or 0) for r in rows), 2),
            }
        out["by_source"] = src_out
    except Exception:
        out["by_source"] = {}

    return jsonify(out), 200

@app.route("/scalp-backtest", methods=["GET"])
def scalp_backtest():
    """
    Dry-run gold scalp backtest — places NO trades. Tunable via query params:
      ?interval=5min&bars=1000&tp_usd=5&sl_usd=5&lot=0.10&spread_price=0.30
      &ema_fast=9&ema_slow=21&max_hold=24
    """
    from scalper import run_backtest
    def f(name, default, cast):
        try:    return cast(request.args.get(name, default))
        except Exception: return default
    result = run_backtest(
        interval=request.args.get("interval", "5min"),
        bars=f("bars", 1000, int),
        ema_fast=f("ema_fast", 9, int),
        ema_slow=f("ema_slow", 21, int),
        tp_usd=f("tp_usd", 5.0, float),
        sl_usd=f("sl_usd", 5.0, float),
        lot=f("lot", 0.10, float),
        spread_price=f("spread_price", 0.30, float),
        max_hold=f("max_hold", 24, int),
    )
    return jsonify(result), 200

@app.route("/fix-open-tps", methods=["POST", "GET"])
def fix_open_tps():
    """
    Attach a take-profit to any open position that is missing one, derived
    from its entry + stop distance at DEFAULT_TP_RR (or ?rr=N override).
    Secret-protected. Lets me set TPs on already-open trades on request.
    """
    secret = request.args.get("secret") or (request.get_json(silent=True) or {}).get("secret")
    if WEBHOOK_SECRET and secret != WEBHOOK_SECRET:
        return jsonify({"error": "Unauthorized"}), 401
    try:
        rr = float(request.args.get("rr", DEFAULT_TP_RR))
    except Exception:
        rr = DEFAULT_TP_RR

    try:
        client = TradeLockerClient(
            base_url=TL_BASE_URL, email=TL_EMAIL,
            password=TL_PASSWORD, server=TL_SERVER,
        )
        client.authenticate()
        positions = client.get_open_positions()
    except Exception as e:
        return jsonify({"error": "Broker connection failed", "detail": str(e)}), 502

    fixed, skipped = [], []
    for p in positions:
        pid   = str(p.get("id"))
        entry = float(p.get("openPrice") or 0)
        sl    = float(p.get("stopLoss") or 0)
        tp    = float(p.get("takeProfit") or 0)
        side  = str(p.get("side", "")).lower()
        name  = p.get("name")
        if tp > 0:
            skipped.append({"ticker": name, "reason": "already has TP", "tp": tp})
            continue
        if entry <= 0 or sl <= 0:
            skipped.append({"ticker": name, "reason": "no entry/SL to derive TP from"})
            continue
        sl_dist = abs(entry - sl)
        new_tp  = (entry + sl_dist * rr) if side == "buy" else (entry - sl_dist * rr)
        new_tp  = round(new_tp, 5)
        try:
            client.modify_position_tp(pid, new_tp)
            fixed.append({"ticker": name, "side": side, "entry": entry,
                          "sl": sl, "new_tp": new_tp, "rr": rr})
        except Exception as e:
            skipped.append({"ticker": name, "reason": f"broker error: {e}"})

    return jsonify({"fixed": fixed, "skipped": skipped,
                    "open_positions": len(positions)}), 200

@app.route("/instruments", methods=["GET", "POST"])
def instruments():
    """
    List every tradable instrument name on this account, exactly as
    TradeLocker returns them — for diagnosing "Instrument not found" errors
    without guessing symbol names. Secret-protected. Optional q=substring
    filters the list (case-insensitive).

    Prefer POST with a JSON body ({"secret": "...", "q": "..."}) over the
    query string — a secret with special characters (#, &, +) can get
    mangled or truncated in a URL, especially when pasted into a browser.
    """
    body = request.get_json(silent=True) or {}
    secret = body.get("secret") or request.args.get("secret")
    if WEBHOOK_SECRET and secret != WEBHOOK_SECRET:
        return jsonify({"error": "Unauthorized"}), 401

    try:
        client = TradeLockerClient(
            base_url=TL_BASE_URL, email=TL_EMAIL,
            password=TL_PASSWORD, server=TL_SERVER,
        )
        client.authenticate()
        url = f"{client.base_url}/trade/accounts/{client.account_id}/instruments"
        resp = client.session.get(url, timeout=15)
        resp.raise_for_status()
        data = resp.json()
        names = sorted(
            str(inst.get("name", "")) for inst in data.get("d", {}).get("instruments", [])
        )
    except Exception as e:
        return jsonify({"error": "Broker connection failed", "detail": str(e)}), 502

    q = (body.get("q") or request.args.get("q") or "").upper()
    if q:
        names = [n for n in names if q in n.upper()]

    return jsonify({"count": len(names), "instruments": names}), 200

@app.route("/quote-test", methods=["GET"])
def quote_test():
    """Diagnostic: confirm live quotes work (the linchpin of trailing). Secret-protected."""
    secret = request.args.get("secret")
    if WEBHOOK_SECRET and secret != WEBHOOK_SECRET:
        return jsonify({"error": "Unauthorized"}), 401
    symbols = (request.args.get("symbols") or "NAS100,US30,XAUUSD").split(",")
    out = {}
    try:
        client = TradeLockerClient(
            base_url=TL_BASE_URL, email=TL_EMAIL,
            password=TL_PASSWORD, server=TL_SERVER,
        )
        client.authenticate()
        for s in symbols:
            s = s.strip()
            if not s:
                continue
            px = client.get_quote(s)
            out[s] = px
    except Exception as e:
        out["error"] = str(e)
    return jsonify(out), 200

@app.route("/pause", methods=["POST", "GET"])
def pause_trading():
    """
    Instantly stop new trades (webhook + scanner) without a redeploy.
    Flips an in-process flag immediately and persists it to disk next to
    the trade log, so it survives restarts too. Secret-protected.
    """
    secret = request.args.get("secret") or (request.get_json(silent=True) or {}).get("secret")
    if WEBHOOK_SECRET and secret != WEBHOOK_SECRET:
        return jsonify({"error": "Unauthorized"}), 401
    set_paused(True)
    logger.warning("[Pause] Trading paused via /pause endpoint — no new trades will be placed.")
    return jsonify({"status": "paused", "trading_paused": True}), 200

@app.route("/resume", methods=["POST", "GET"])
def resume_trading():
    """
    Undo /pause. If TRADING_PAUSED env var is also set to true, trading
    stays paused until that's cleared (and redeployed) too.
    """
    secret = request.args.get("secret") or (request.get_json(silent=True) or {}).get("secret")
    if WEBHOOK_SECRET and secret != WEBHOOK_SECRET:
        return jsonify({"error": "Unauthorized"}), 401
    set_paused(False)
    logger.warning("[Pause] Trading resumed via /resume endpoint.")
    return jsonify({
        "status": "resumed",
        "trading_paused": is_trading_paused(),
        "note": None if not TRADING_PAUSED_ENV else
                "TRADING_PAUSED env var is still true — trading stays paused until that's cleared and redeployed.",
    }), 200

@app.route("/last-webhook", methods=["GET"])
def last_webhook():
    """
    Debug endpoint: returns the full raw body of the most recent inbound
    webhook hit (secret redacted), regardless of whether it parsed or was
    accepted, plus a short rolling history (last 20) so a periodic check
    doesn't miss a distinct scanner's format just because another one
    fired more recently. Lets us see exactly what any TradingView
    indicator actually sends on its first real alert, without needing a
    screenshot. Secret-protected since /report intentionally omits this
    (it's unauthenticated).
    """
    secret = request.args.get("secret")
    if WEBHOOK_SECRET and secret != WEBHOOK_SECRET:
        return jsonify({"error": "Unauthorized"}), 401
    return jsonify({
        "last_received_utc": WEBHOOK_STATUS.get("last_received_utc"),
        "last_summary":      WEBHOOK_STATUS.get("last_summary"),
        "last_raw":          WEBHOOK_STATUS.get("last_raw"),
        "history":           list(RAW_WEBHOOK_HISTORY),
    }), 200

@app.route("/reset-drawdown", methods=["POST", "GET"])
def reset_drawdown():
    """
    Re-anchor the daily drawdown baseline to the CURRENT balance, clearing a
    halt so the bot can trade again. Secret-protected.
    """
    secret = request.args.get("secret") or (request.get_json(silent=True) or {}).get("secret")
    if WEBHOOK_SECRET and secret != WEBHOOK_SECRET:
        return jsonify({"error": "Unauthorized"}), 401

    global _day_open_balance, _day_open_date, _bot_day_pnl, _bot_pnl_date
    try:
        client = TradeLockerClient(
            base_url=TL_BASE_URL, email=TL_EMAIL,
            password=TL_PASSWORD, server=TL_SERVER,
        )
        client.authenticate()
        bal = client.get_balance()
    except Exception as e:
        return jsonify({"error": "Broker auth/balance failed", "detail": str(e)}), 502

    with _drawdown_lock:
        _day_open_balance = bal
        _day_open_date    = _date.today()
        # Also clear the bot-only P&L tally so a bot-mode halt lifts too.
        _bot_day_pnl      = 0.0
        _bot_pnl_date     = _date.today()
    logger.info(f"[Drawdown] Manually reset — new day-open anchor ${bal:,.2f}. Bot un-halted.")
    return jsonify({"status": "drawdown_reset", "new_day_open_balance": round(bal, 2),
                    "drawdown_mode": "bot_only" if BOT_ONLY_DRAWDOWN else "whole_account",
                    "halted": False}), 200

@app.route("/reconcile-trades", methods=["POST", "GET"])
def reconcile_trades():
    """
    Close out trade-log entries that never got linked to a broker position
    (the position-linking race fixed on 2026-09-02 could leave a handful
    stuck "open" forever with no exit recorded) by matching them against
    TradeLocker's own order history — broker truth, independent of this
    log's own bookkeeping. Secret-protected since it writes to the log.

    Anything still unmatched against closed history AND absent from
    current open positions is surfaced as a "no_fill_candidates" entry,
    NOT auto-closed — that combination was previously assumed to mean the
    order never filled, but LIVVFX/TradeLocker has been observed returning
    an empty positions list while the market is simply closed, for real
    positions that are just frozen until it reopens. Check the broker's
    own app before closing anything out via /mark-unlinked.
    """
    secret = request.args.get("secret") or (request.get_json(silent=True) or {}).get("secret")
    if WEBHOOK_SECRET and secret != WEBHOOK_SECRET:
        return jsonify({"error": "Unauthorized"}), 401

    try:
        client = TradeLockerClient(
            base_url=TL_BASE_URL, email=TL_EMAIL,
            password=TL_PASSWORD, server=TL_SERVER,
        )
        client.authenticate()
        result = _reconcile_and_cleanup(client)
    except Exception as e:
        return jsonify({"error": "Broker auth/history fetch failed", "detail": str(e)}), 502

    logger.info(f"[TradeLog] Reconciled orphans — matched {len(result['matched'])}, "
                f"no-fill candidates (NOT auto-closed, check broker app first) "
                f"{len(result['no_fill_candidates'])}.")
    return jsonify(result), 200

@app.route("/mark-unlinked", methods=["POST"])
def mark_unlinked_endpoint():
    """
    Manually close out one specific trade_id as "unlinked" (never actually
    filled) — only ever call this after checking the broker's own app
    directly and confirming no such position exists there, open or
    otherwise. This never touches the broker itself, only this log's
    bookkeeping. Secret-protected.
    """
    body = request.get_json(silent=True) or {}
    secret = request.args.get("secret") or body.get("secret")
    if WEBHOOK_SECRET and secret != WEBHOOK_SECRET:
        return jsonify({"error": "Unauthorized"}), 401
    trade_id = body.get("trade_id", "")
    if not trade_id:
        return jsonify({"error": "trade_id required"}), 400
    trade_log.mark_unlinked(trade_id)
    return jsonify({"status": "marked_unlinked", "trade_id": trade_id}), 200

@app.route("/reopen-trade", methods=["POST"])
def reopen_trade_endpoint():
    """
    Undo a /mark-unlinked (or auto-reconcile-era) call on a specific
    trade_id, reopening it. Only succeeds if that trade's exit_reason is
    "unlinked" — never reopens a real broker-confirmed exit. Secret-protected.
    """
    body = request.get_json(silent=True) or {}
    secret = request.args.get("secret") or body.get("secret")
    if WEBHOOK_SECRET and secret != WEBHOOK_SECRET:
        return jsonify({"error": "Unauthorized"}), 401
    trade_id = body.get("trade_id", "")
    if not trade_id:
        return jsonify({"error": "trade_id required"}), 400
    ok = trade_log.reopen(trade_id)
    return jsonify({"status": "reopened" if ok else "not_found_or_not_unlinked",
                     "trade_id": trade_id}), (200 if ok else 404)

@app.route("/send-report", methods=["POST", "GET"])
def send_report():
    """Manually trigger the daily report email (for testing)."""
    secret = request.args.get("secret") or (request.get_json(silent=True) or {}).get("secret")
    if WEBHOOK_SECRET and secret != WEBHOOK_SECRET:
        return jsonify({"error": "Unauthorized"}), 401
    ok = send_report_now()
    return jsonify({"sent": ok}), (200 if ok else 502)

@app.route("/coach", methods=["POST", "GET"])
def coach():
    """
    On-demand AI coaching note — same analysis as the daily report's
    Coach's Notes section (win rate, streaks, drawdown risk, concrete
    adjustments), available anytime instead of waiting for the scheduled
    email. Returns the note as JSON rather than sending an email. Requires
    ANTHROPIC_API_KEY on this deployment. Secret-protected.
    """
    body = request.get_json(silent=True) or {}
    secret = body.get("secret") or request.args.get("secret")
    if WEBHOOK_SECRET and secret != WEBHOOK_SECRET:
        return jsonify({"error": "Unauthorized"}), 401

    if not os.getenv("ANTHROPIC_API_KEY"):
        return jsonify({"error": "ANTHROPIC_API_KEY not set on this deployment"}), 400

    from daily_report import _parse_sources, _fetch, _generate_coaching

    accounts_data = [(label, _fetch(url)) for label, url in _parse_sources()]
    coaching_html = _generate_coaching(accounts_data)
    if not coaching_html:
        return jsonify({"error": "Coaching generation failed or returned nothing — check logs"}), 502

    coaching_text = re.sub(r"<[^>]+>", "\n", coaching_html)
    coaching_text = re.sub(r"\n{2,}", "\n\n", coaching_text).strip()

    return jsonify({"coaching_text": coaching_text, "coaching_html": coaching_html}), 200

# ------------------------------------------------------------------
# Webhook endpoint
# ------------------------------------------------------------------

@app.route("/webhook", methods=["POST"])
def webhook():

    # 1. Parse body — support 3 formats:
    #    A) JSON: {"secret":..., "raw":"{{alert.message}}"}   ← preferred
    #    B) JSON: {"secret":..., "action":"buy", "ticker":..., "price":..., "sl":..., "tp":...}
    #       (also accepts "side"/"entry"/"tp1" as aliases — some indicators'
    #       {{alert.message}} already resolves to structured JSON like this)
    #    C) Plain text: raw Olympus message sent directly (no JSON wrapper)

    raw_body = request.get_data(as_text=True).strip()
    data = request.get_json(silent=True)
    if data is None and raw_body.startswith("{"):
        # TradingView's webhook POST is often sent as text/plain even when
        # the body is itself JSON (a known TradingView quirk — e.g. an
        # indicator whose {{alert.message}} resolves to a JSON object), so
        # Flask's content-type-gated get_json() misses it. Parse it directly.
        try:
            candidate = json.loads(raw_body)
            if isinstance(candidate, dict):
                data = candidate
        except (ValueError, TypeError):
            pass

    # Record that *something* arrived (confirms TradingView is reaching us).
    _record_webhook(summary=(raw_body[:60] or "JSON payload"), raw=raw_body)

    # Dry-run flag: runs the WHOLE pipeline (auth, balance, risk, sizing) but
    # NEVER places a real order. Lets us safely test against a live account.
    dry_run = bool(data.get("dry_run")) if data else False

    # Confidence/quality score for the signal-quality filter below (4c) —
    # from the JSON body's "score" field (checked there directly), or from
    # the Olympus-format parser if the message carries one in plain text
    # (e.g. "... | Confluence: 65%"). None when nothing provided a score.
    signal_score = None

    if data:
        # JSON received
        logger.info(f"Webhook received (JSON): {data}")

        # 2. Verify secret — accept it either in the JSON body or, for a
        #    payload with no "secret" field of its own (e.g. an indicator
        #    sending its own structured JSON directly, nothing we control),
        #    via ?secret=... on the webhook URL instead.
        provided_secret = data.get("secret") or request.args.get("secret")
        if WEBHOOK_SECRET and provided_secret != WEBHOOK_SECRET:
            logger.warning("Webhook secret mismatch — rejected.")
            _record_webhook(summary="rejected: bad/missing secret", count=False)
            return jsonify({"error": "Unauthorized"}), 401

        raw = data.get("raw", "").strip()

        if raw:
            # Format A — JSON wrapper with {{alert.message}}
            try:
                parsed = parse_olympus_message(raw)
            except ValueError as e:
                logger.error(f"Message parse error: {e}")
                return jsonify({"error": "Could not parse Olympus message", "detail": str(e)}), 400
        else:
            # Format B — manual JSON fields
            parsed = None

        if parsed:
            action = parsed["action"]
            ticker = parsed["ticker"]
            entry  = parsed["entry"]
            sl     = parsed["sl"]
            tp1    = parsed["tp1"]
            signal_score = parsed.get("score")
        else:
            action = str(data.get("action") or data.get("side", "")).lower().strip()
            ticker = str(data.get("ticker", "")).upper().strip()
            entry  = float(data.get("price") or data.get("entry", 0) or 0)
            sl     = float(data.get("sl", 0) or 0)
            tp1    = float(data.get("tp") or data.get("tp1", 0) or 0)

    elif raw_body:
        # Format C — plain text Olympus message (alert message box not yet
        # updated to JSON). There's no JSON body to carry a "secret" field
        # here, so the secret must come from the URL instead — append
        # ?secret=... to the webhook URL in TradingView's alert dialog.
        if WEBHOOK_SECRET and request.args.get("secret") != WEBHOOK_SECRET:
            logger.warning("Webhook secret mismatch (plain text) — rejected.")
            _record_webhook(summary="rejected: bad/missing secret", count=False)
            return jsonify({"error": "Unauthorized"}), 401

        logger.info(f"Webhook received (plain text): {raw_body}")
        try:
            parsed = parse_olympus_message(raw_body)
        except ValueError as e:
            logger.error(f"Could not parse plain text message: {e}")
            return jsonify({"error": "Could not parse message", "detail": str(e)}), 400

        action = parsed["action"]
        ticker = parsed["ticker"]
        entry  = parsed["entry"]
        sl     = parsed["sl"]
        tp1    = parsed["tp1"]
        signal_score = parsed.get("score")

    else:
        logger.warning("Empty request body received.")
        return jsonify({"error": "Empty request"}), 400

    # Normalise the symbol so a universal "{{ticker}}" message works on any
    # chart (strips exchange prefix, maps aliases + per-broker index names).
    ticker = remap_symbol(ticker)

    # 4. Validate
    if action not in ("buy", "sell"):
        return jsonify({"error": f"Invalid action '{action}'"}), 400
    if not ticker:
        return jsonify({"error": "Missing ticker"}), 400
    if entry <= 0:
        return jsonify({"error": "Invalid entry price"}), 400

    # 4a. Ticker blocklist — checked before anything else can act on the
    #     signal, and before it's forwarded to any partner account.
    if ticker in BLOCKED_TICKERS:
        logger.info(f"[Filter] BLOCKED_TICKERS set — ignoring {action.upper()} {ticker}.")
        _record_webhook(summary=f"blocked: BLOCKED_TICKERS ({ticker})", count=False)
        return jsonify({"status": "blocked",
                        "reason": f"{ticker} is in BLOCKED_TICKERS — signal ignored."}), 200

    # 4b. Direction filter — LONGS_ONLY drops SELL signals (shorts underperform
    #     on trending indices). Not forwarded to partners either.
    if LONGS_ONLY and action == "sell":
        logger.info(f"[Filter] LONGS_ONLY set — ignoring SELL {ticker}.")
        _record_webhook(summary=f"blocked: LONGS_ONLY (SELL {ticker})", count=False)
        return jsonify({"status": "blocked",
                        "reason": "LONGS_ONLY is set — SELL signals are ignored."}), 200

    # 4c. Signal-quality filter — some indicators attach a confidence
    #     "grade" (A/B/C/D/F, e.g. SD AI's JSON) and/or numeric "score" to
    #     their alert, rating how strong that particular signal is —
    #     either as a JSON field or embedded in plain text (e.g. ICT
    #     Confluence Scanner's "... | Confluence: 65%", surfaced as
    #     signal_score by the parser). Gate on it when configured, so only
    #     the higher-quality signals from a scanner actually get traded
    #     instead of every signal it fires. No-op (nothing filtered) unless
    #     both the alert carries the field AND the matching MIN_* env var
    #     is set.
    effective_score = signal_score
    if effective_score is None and isinstance(data, dict):
        effective_score = data.get("score")

    min_score = os.getenv("MIN_SIGNAL_SCORE")
    if min_score and effective_score is not None:
        try:
            score = float(effective_score)
            if score < float(min_score):
                msg = f"score {score} below MIN_SIGNAL_SCORE={min_score}"
                logger.info(f"[Filter] {ticker} signal rejected — {msg}.")
                _record_webhook(summary=f"blocked: low score ({ticker})", count=False)
                return jsonify({"status": "blocked", "reason": msg}), 200
        except (TypeError, ValueError):
            pass

    if isinstance(data, dict):
        min_grade = os.getenv("MIN_SIGNAL_GRADE")
        if min_grade and data.get("grade"):
            rank = {"A": 0, "B": 1, "C": 2, "D": 3, "F": 4}
            got  = rank.get(str(data["grade"]).strip().upper())
            need = rank.get(min_grade.strip().upper())
            if got is not None and need is not None and got > need:
                msg = f"grade {data['grade']} below MIN_SIGNAL_GRADE={min_grade}"
                logger.info(f"[Filter] {ticker} signal rejected — {msg}.")
                _record_webhook(summary=f"blocked: low grade ({ticker})", count=False)
                return jsonify({"status": "blocked", "reason": msg}), 200

    # Alert accepted — auth passed and message parsed into a valid signal.
    # count=False: this request was already counted on arrival above.
    _record_webhook(summary=f"{action.upper()} {ticker}", accepted=True, count=False)

    # Mirror: forward this signal to a partner bot (e.g. Derrick's) so it
    # trades the same alerts, sized to its own account. Best-effort and
    # non-blocking — never let a mirror failure affect this bot's own trade.
    _forward_signal(action, ticker, entry, sl, tp1, dry_run)

    # 4b. Paused — signal received and forwarded to any partners, but this
    # account itself takes no new trade.
    if is_trading_paused():
        logger.info(f"[Pause] Signal {action.upper()} {ticker} received but trading is paused — no order placed.")
        return jsonify({"status": "paused", "note": "Trading is paused on this account — no order placed.",
                        "ticker": ticker, "action": action}), 200

    # 5. Connect to TradeLocker
    try:
        client = TradeLockerClient(
            base_url=TL_BASE_URL,
            email=TL_EMAIL,
            password=TL_PASSWORD,
            server=TL_SERVER,
        )
        client.authenticate()
    except Exception as e:
        logger.error(f"TradeLocker auth failed: {e}")
        return jsonify({"error": "Broker authentication failed", "detail": str(e)}), 502

    # 6. Get live balance
    balance = client.get_balance()
    logger.info(f"Account balance: ${balance:,.2f}")

    # 6a. Daily drawdown gate
    _update_day_open(balance)
    halted, halt_reason = _is_halted(balance)
    if halted:
        logger.warning(f"[Drawdown] TRADE BLOCKED — {halt_reason}")
        # Persist the halt so a restart mid-day can't silently clear it (the
        # balance-based check above is otherwise stateless across restarts)
        # — it self-clears at the next session the same way a loss-streak
        # pause does.
        pause_if_not_already("daily_drawdown")
        return jsonify({"status": "blocked", "reason": halt_reason}), 403

    # 6b. Max concurrent scanner trades — caps how many bot-placed trades
    # can be open at once (manual trades on the same account don't count;
    # trade_log only ever holds an "open" entry for trades this bot itself
    # placed). Reinstated after the October incident, where removing this
    # entirely let positions stack unboundedly on the same ticker.
    open_scanner_trades = len(trade_log.get_open_trades())
    if open_scanner_trades >= MAX_OPEN_SCANNER_TRADES:
        logger.warning(
            f"[Concurrency] TRADE BLOCKED — {open_scanner_trades} scanner trades "
            f"already open (limit {MAX_OPEN_SCANNER_TRADES})."
        )
        return jsonify({
            "status": "blocked",
            "reason": f"{open_scanner_trades} scanner trades already open "
                      f"(limit {MAX_OPEN_SCANNER_TRADES}).",
        }), 403

    # Per-indicator fixed-point SL/TP — scoped to whichever indicator this
    # signal is actually from (via raw text match or explicit "source"
    # field), so e.g. Phoenix and Elite Smart Money Scanner can each have
    # their own fixed sizing without affecting each other or anything else.
    points_override = _lookup_named_points_override(raw_body, data)

    # 7. Fallback SL if missing
    if not sl or sl <= 0:
        if points_override:
            sl_pts, _tp_pts, src_name = points_override
            sl = (entry - sl_pts) if action == "buy" else (entry + sl_pts)
            sl = round(sl, 5)
            logger.info(f"Using fixed {src_name} SL ({sl_pts} points): {sl}")
        else:
            sl = calculate_default_sl(entry, action, DEFAULT_SL_PCT)
            logger.info(f"Using default SL: {sl}")

    # 7a. Fallback TP if missing — signals like "Buy Signal/Sell Signal" send no
    #     take-profit, so derive one from a fixed point distance (per-indicator
    #     override, if configured) or the SL distance at DEFAULT_TP_RR.
    if (not tp1 or tp1 <= 0) and sl and sl > 0:
        if points_override:
            _sl_pts, tp_pts, src_name = points_override
            tp1 = (entry + tp_pts) if action == "buy" else (entry - tp_pts)
            tp1 = round(tp1, 5)
            logger.info(f"Using fixed {src_name} TP ({tp_pts} points): {tp1}")
        else:
            sl_dist = abs(entry - sl)
            if sl_dist > 0:
                tp1 = (entry + sl_dist * DEFAULT_TP_RR) if action == "buy" \
                      else (entry - sl_dist * DEFAULT_TP_RR)
                tp1 = round(tp1, 5)
                logger.info(f"Using default TP (R:R {DEFAULT_TP_RR}): {tp1}")

    # 7b. Minimum R:R filter — TP must be at least 1.0x the SL distance
    #     Olympus signals are 1:1 by design, so we allow anything >= 1.0.
    if tp1 and tp1 > 0 and sl and sl > 0:
        sl_dist = abs(entry - sl)
        tp_dist = abs(tp1 - entry)
        rr      = tp_dist / sl_dist if sl_dist > 0 else 0
        # Tolerance for float rounding — an exact 1:1 signal (e.g. entry/SL/TP
        # all derived from the same price feed) can compute to 0.999999999...
        # rather than precisely 1.0, which would otherwise wrongly block
        # every intentional 1:1 Olympus signal.
        if rr < 1.0 - 1e-6:
            msg = (
                f"R:R too low for {ticker}: {rr:.2f} "
                f"(TP={tp1}, SL={sl}, entry={entry}). "
                f"Minimum required: 1.0 — signal skipped."
            )
            logger.warning(f"[Risk] {msg}")
            return jsonify({"status": "blocked", "reason": msg}), 403
        logger.info(f"[Risk] R:R check passed: {rr:.2f} ✓")

    # 8. Calculate lot size. Priority:
    #    (a) FIXED_LOT env  -> every trade uses this exact lot size
    #    (b) LOT_OVERRIDE_<TICKER> env -> fixed lot for that one symbol
    #    (c) dynamic sizing -> RISK_PCT of balance based on SL distance
    lots = None
    if FIXED_LOT > 0:
        lots = FIXED_LOT
        logger.info(f"[Risk] Using FIXED_LOT for all trades: {lots}")
    else:
        override_key = f"LOT_OVERRIDE_{ticker.upper()}"
        lot_override = os.getenv(override_key, "").strip()
        if lot_override:
            try:
                lots = float(lot_override)
                logger.info(f"[Risk] Using lot override for {ticker}: {lots} (via {override_key})")
            except ValueError:
                logger.warning(f"Invalid {override_key}='{lot_override}', falling back to dynamic sizing.")
        if lots is None:
            try:
                lots = calculate_lots(
                    balance=balance,
                    entry_price=entry,
                    stop_loss_price=sl,
                    risk_pct=RISK_PCT,
                    ticker=ticker,
                )
            except Exception as e:
                logger.error(f"Position sizing error: {e}")
                return jsonify({"error": "Position sizing failed", "detail": str(e)}), 400

    logger.info(
        f"Trade: {action.upper()} {ticker} | "
        f"Lots: {lots} | Entry: {entry} | SL: {sl} | TP1: {tp1}"
    )

    # 8b. DRY RUN — stop here. Everything above (auth, balance, drawdown gate,
    #     risk checks, lot sizing) has run for real, but NO order is sent.
    if dry_run:
        logger.info(f"[DRY RUN] Would place {action.upper()} {ticker} | lots={lots} "
                    f"| entry={entry} | SL={sl} | TP1={tp1} — NO order sent.")
        return jsonify({
            "status":   "dry_run_ok",
            "note":     "Pipeline validated end-to-end. NO real order was placed.",
            "ticker":   ticker,
            "action":   action,
            "lots":     lots,
            "entry":    entry,
            "sl":       sl,
            "tp1":      tp1 if tp1 and tp1 > 0 else None,
            "balance":  balance,
            "risked":   round(balance * RISK_PCT, 2),
        }), 200

    # 9. Place order with SL and TP1
    try:
        order = client.place_market_order(
            symbol=ticker,
            side=action,
            qty=lots,
            stop_loss=sl,
            take_profit=tp1 if tp1 and tp1 > 0 else None,
        )
    except Exception as e:
        logger.error(f"Order failed: {e}")
        return jsonify({"error": "Order failed", "detail": str(e)}), 502

    # 10. Order placed. TP1 (if any) gets handed to the trailing manager
    # once _link_trade_position resolves the real position_id below — the
    # trailing manager keys its state by position_id, not order_id, so
    # registering here (before that lookup) would never actually be read.
    order_id = str(order.get("d", {}).get("orderId", "") if isinstance(order.get("d"), dict) else "")

    # Log the entry (tagged with the originating scanner/indicator so we can
    # attribute win/loss per source — see /trades-by-source).
    signal_source = _detect_source(raw_body, data)
    trade_id = trade_log.log_entry(
        ticker=ticker, side=action, lots=lots,
        entry=entry, sl=sl, tp1=tp1,
        balance=balance, order_id=order_id, source=signal_source,
    )

    # 10b. Link this log entry to its broker position ID so the trailing
    # loop can later match the close back to this trade (position_id
    # starts as None otherwise, and log_exit() can never find it — every
    # trade would sit "open" forever in bot_logged_trades). The position
    # may not be visible via the API for a moment right after the order
    # fills, so retry instead of checking only once — candidates are
    # ranked by entry-price closeness and claimed atomically so multiple
    # same-ticker-same-side trades opened close together each land on
    # their own distinct position instead of racing for the same one.
    # The same lookup also tags the position as bot-owned for bot-only
    # drawdown accounting, and registers TP1 with the trailing manager if
    # the broker dropped it. Runs in the background — TradingView times
    # out webhook deliveries after just a few seconds, so this must never
    # block the response.
    threading.Thread(
        target=_link_trade_position,
        args=(client, trade_id, ticker, action, entry, tp1 or 0),
        daemon=True,
        name="link-trade-position",
    ).start()

    # 11. Success response
    tp_dropped = order.pop("_tp_dropped", False)
    response = {
        "status":   "order_placed",
        "ticker":   ticker,
        "action":   action,
        "lots":     lots,
        "entry":    entry,
        "sl":       sl,
        "tp1":      tp1 if not tp_dropped else None,
        "tp_note":  "TP rejected by broker (price moved) — order placed with SL only" if tp_dropped else None,
        "trailing": f"breakeven at {BREAKEVEN_TP_RATIO*100:.0f}% to TP, locks in at {LOCK_IN_TP_RATIO*100:.0f}%",
        "balance":  balance,
        "risked":   round(balance * RISK_PCT, 2),
        "order":    order,
    }
    if tp_dropped:
        logger.warning(f"Order placed WITHOUT TP (SL attached): {response}")
    else:
        logger.info(f"Success: {response}")
    return jsonify(response), 200


# ------------------------------------------------------------------
# Run
# ------------------------------------------------------------------

if __name__ == "__main__":
    port = int(os.getenv("PORT", 5000))
    logger.info(f"Starting Olympus bot on port {port}...")
    app.run(host="0.0.0.0", port=port)
