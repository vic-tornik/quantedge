"""Persistent, sampled wallet equity limits for a single trading journal."""
import json
import time
from decimal import Decimal as D

from engine import ACTIVE, SYMBOLS, Fault, amount, dec
from foundation import market_view


def settings(journal):
    return json.loads(journal.config("loss_limits", "{}"))


def configure(journal, daily_loss, drawdown_pct):
    updates = {}
    if daily_loss is not None:
        updates["daily_loss_USDT"] = dec(amount(daily_loss))
    if drawdown_pct is not None:
        percent = amount(drawdown_pct)
        if percent > 100:
            raise Fault("Drawdown percentage must be at most 100.")
        updates["drawdown_pct"] = dec(percent)
    limits = settings(journal)
    if updates:
        limits.update(updates)
        journal.set("loss_limits", json.dumps(limits))
    return limits


def clear(journal):
    with journal.lock():
        journal.db.execute("DELETE FROM config WHERE k IN ('loss_limits', 'loss_state')")


def reset_drawdown(journal):
    with journal.lock():
        values = state(journal)
        for key in ("peak_USDT", "drawdown_pct", "drawdown_tripped"):
            values.pop(key, None)
        journal.set("loss_state", json.dumps(values))


def state(journal):
    return json.loads(journal.config("loss_state", "{}"))


def status(journal):
    limits = settings(journal)
    values = state(journal)
    if values.get("day") != int(time.time()) // 86400:
        for key in ("day", "opening_USDT", "daily_loss_USDT", "daily_tripped"):
            values.pop(key, None)
    return {"limits": limits, "last_observation": values,
            "buy_hold": bool(values.get("daily_tripped") or values.get("drawdown_tripped"))}


def observe(journal, balances, book=None, *, now=None, account_started_at=None):
    """Accumulate one fresh valuation in the caller's write transaction."""
    limits = settings(journal)
    if not limits:
        return None
    now = time.time() if now is None else now
    values = state(journal)
    if (now if account_started_at is None else account_started_at) < values.get("observed_at", 0):
        return "Wallet equity observation predates the last sample."
    marks = {SYMBOLS[q["symbol"]]: D(q["bid"]) for q in market_view(journal, now=now)
             if not q["stale"]}
    marks["USDT"] = D(1)
    if book is not None:
        marks[SYMBOLS[book["symbol"]]] = D(book["bidPrice"])
    equity = D(0)
    for asset, balance in balances.items():
        quantity = D(balance)
        if not quantity.is_finite() or quantity < 0:
            return "Valid wallet balances are required for loss controls."
        if quantity:
            if asset not in marks:
                return f"Fresh valuation required for held {asset} before increasing exposure."
            equity += quantity * marks[asset]

    day = int(now) // 86400
    if day != values.get("day"):
        values.update(day=day, opening_USDT=dec(equity), daily_tripped=False)
    peak = max(equity, D(values.get("peak_USDT", "0")))
    drawdown = (peak - equity) * 100 / peak if peak else D(0)
    loss = max(D(0), D(values["opening_USDT"]) - equity)
    daily_limit = limits.get("daily_loss_USDT")
    drawdown_limit = limits.get("drawdown_pct")
    values.update(
        equity_USDT=dec(equity), observed_at=now, peak_USDT=dec(peak),
        daily_loss_USDT=dec(loss), drawdown_pct=dec(drawdown),
        daily_tripped=bool(values["daily_tripped"] or
                           (daily_limit is not None and loss >= D(daily_limit))),
        drawdown_tripped=bool(values.get("drawdown_tripped") or
                              (drawdown_limit is not None and drawdown >= D(drawdown_limit))),
    )
    journal.set("loss_state", json.dumps(values))
    if values["drawdown_tripped"]:
        return "Drawdown limit tripped. New buys are blocked."
    if values["daily_tripped"]:
        return "UTC daily loss limit tripped. New buys are blocked."
    return None


def exchange_marker(journal):
    states = sorted(ACTIVE)
    params = ",".join("?" for _ in states)
    row = journal.db.execute(f"""
        SELECT (SELECT v FROM config WHERE k='last_reserved'),
               EXISTS(SELECT 1 FROM orders WHERE status IN ({params}))
    """, states).fetchone()
    return tuple(row)
