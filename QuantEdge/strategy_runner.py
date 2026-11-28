"""Persistent paper strategy configuration and atomic candle evaluation."""
import time
from decimal import Decimal as D

from engine import FEE, Fault, StaleMarket, SYMBOLS, amount, dec
from risk import strategy_report
from signals import STRATEGIES, candles, decision
import strategy_cash


def paper_only(journal):
    if journal.mode != "paper":
        raise Fault("Automatic strategy execution is available in paper mode. Use preview for exchange orders.")


def profile(journal, symbol, strategy):
    row = journal.db.execute("SELECT * FROM strategy_profiles WHERE symbol=? AND strategy=?",
                             (symbol, strategy)).fetchone()
    return dict(row) if row else None


def configure(journal, symbol, strategy, budget=None, liquidity=None, enabled=None):
    paper_only(journal)
    if symbol not in SYMBOLS or strategy not in STRATEGIES or liquidity not in (None, "top", "depth"):
        raise Fault("Choose a supported symbol, strategy and liquidity model.")
    budget = dec(amount(budget)) if budget is not None else None
    with journal.lock():
        values = profile(journal, symbol, strategy) or {
            "symbol": symbol, "strategy": strategy, "budget": "8", "liquidity": "top", "enabled": 0,
        }
        for key, value in (("budget", budget), ("liquidity", liquidity), ("enabled", enabled)):
            if value is not None:
                values[key] = value
        journal.db.execute("""INSERT INTO strategy_profiles VALUES(:symbol,:strategy,:budget,:liquidity,:enabled)
          ON CONFLICT(symbol,strategy) DO UPDATE SET budget=excluded.budget,liquidity=excluded.liquidity,
          enabled=excluded.enabled""", values)
    return values


def profiles(journal):
    return [dict(row) for row in journal.db.execute("SELECT * FROM strategy_profiles ORDER BY symbol,strategy")]


def events(journal, limit=20):
    if not 1 <= limit <= 100:
        raise Fault("Choose a signal history limit between 1 and 100.")
    return [dict(row) for row in journal.db.execute("SELECT * FROM strategy_events ORDER BY id DESC LIMIT ?", (limit,))]


def last_bar(journal, symbol, strategy):
    last = journal.db.execute("SELECT max(bar_ms) FROM strategy_events WHERE symbol=? AND strategy=?",
                              (symbol, strategy)).fetchone()[0]
    legacy = journal.config(f"evaluated:{symbol}:{strategy}")
    return max(last if last is not None else -1, int(legacy) if legacy is not None else -1)


def quantity_for(journal, settings, side, market):
    _, info, book = market
    step = amount(next((f["stepSize"] for f in info["filters"] if f["filterType"] == "LOT_SIZE"), None))
    price = amount(book["askPrice" if side == "BUY" else "bidPrice"])
    symbol, strategy = settings["symbol"], settings["strategy"]
    tracked = strategy_report(journal)["strategies"].get(strategy, {})
    position = D(tracked.get("positions", {}).get(SYMBOLS[symbol], {}).get("quantity", "0"))
    desired = D(settings["budget"]) / price
    if side == "BUY" and position >= step:
        return D(0), price
    if side == "SELL":
        desired = min(position, desired)
    else:
        allocations = strategy_cash.balances(journal)
        if allocations:
            cash = strategy_cash.available(D(journal.wallet()["USDT"]), allocations, strategy)
            desired = min(desired, cash / (price * (1 + FEE)))
    return (desired // step) * step, price


def evaluate(desk, requested, bars, market, managed):
    """Commit one candle and its paper fill together, or roll both back."""
    journal = desk.j
    paper_only(journal)
    symbol, strategy = requested["symbol"], requested["strategy"]
    bar_ms, _, close = bars[-1]
    signal = decision([bar[2] for bar in bars], strategy)
    common = {"symbol": symbol, "strategy": strategy, "bar_open_utc_ms": str(bar_ms), "signal": signal}
    with journal.lock():
        stored = profile(journal, symbol, strategy)
        if (stored is not None and not stored["enabled"]) or (managed and not stored):
            return {**common, "outcome": "DISABLED", "already_evaluated": False}
        if bar_ms <= last_bar(journal, symbol, strategy):
            return {**common, "outcome": "ALREADY_EVALUATED", "already_evaluated": True}
        settings = stored or requested
        outcome, ticket, detail = "HOLD", None, None
        if signal != "HOLD":
            if market is None or time.monotonic() - market[0] > 5:
                raise Fault("Strategy quote exceeded the five-second freshness window. Retry on the next poll.")
            outcome, ticket, detail = execute_order(desk, settings, signal, market)
        journal.db.execute("""INSERT INTO strategy_events(symbol,strategy,bar_ms,bar_close,signal,
            outcome,ticket,detail,budget,liquidity,evaluated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (symbol, strategy, bar_ms, dec(close), signal, outcome, ticket["id"] if ticket else None,
             detail, settings["budget"], settings["liquidity"], time.time()))
        completed = {**common, "outcome": outcome, "already_evaluated": False}
        if ticket is not None:
            completed["order"] = ticket
        if detail:
            completed["reason"] = detail
        return completed


def execute_order(desk, settings, signal, market):
    journal = desk.j
    quantity, price = quantity_for(journal, settings, signal, market)
    if not quantity:
        return "SKIPPED", None, "No eligible quantity at this price and budget."
    journal.db.execute("SAVEPOINT strategy_order")
    try:
        ticket, held = desk.paper_strategy_order(settings, signal, quantity, price, market)
    except StaleMarket:
        raise
    except Fault as error:
        journal.db.execute("ROLLBACK TO strategy_order")
        journal.db.execute("RELEASE strategy_order")
        return "BLOCKED", None, str(error)
    journal.db.execute("RELEASE strategy_order")
    return "BLOCKED" if held else ticket["status"], ticket, held


def poll(desk, report, requested=None):
    paper_only(desk.j)
    managed = requested is None
    selected = [item for item in profiles(desk.j) if item["enabled"]] if managed else [requested]
    if not selected:
        report({"outcome": "NO_ENABLED_PROFILES"})
        return
    for symbol in dict.fromkeys(item["symbol"] for item in selected):
        group = [item for item in selected if item["symbol"] == symbol]
        try:
            bars = candles(desk.venue, symbol)
            closes = [bar[2] for bar in bars]
            needs_market = any(
                decision(closes, item["strategy"]) != "HOLD"
                and bars[-1][0] > last_bar(desk.j, symbol, item["strategy"])
                for item in group
            )
            market = (time.monotonic(), *desk.venue.market(symbol)) if needs_market else None
        except (Fault, OSError, KeyError, IndexError, TypeError, ArithmeticError) as error:
            if not managed:
                raise
            report({"symbol": symbol, "outcome": "MARKET_UNAVAILABLE", "error_type": type(error).__name__})
            continue
        for item in group:
            try:
                report(evaluate(desk, item, bars, market, managed))
            except Fault as error:
                if not managed:
                    raise
                report({"symbol": symbol, "strategy": item["strategy"], "outcome": "RETRY", "reason": str(error)})
