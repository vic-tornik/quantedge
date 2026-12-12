"""Recorded-fill strategy attribution and optional exposure limits in USDT."""
from contextlib import nullcontext
from decimal import Decimal as D
import json
import re
import time

from engine import ACTIVE, SYMBOLS, Fault, amount, dec
from foundation import market_view, sync_fills
from portfolio import calculate
import loss_limits
import strategy_cash


def strategy_name(name):
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}",name):
        raise Fault("Strategy name must start with a lowercase letter and contain up to 32 letters, digits, underscores or hyphens.")
    return name


def ticket_strategy(journal, ticket_id):
    row = journal.db.execute("SELECT strategy FROM ticket_strategies WHERE ticket=?", (ticket_id,)).fetchone()
    return row[0] if row else "manual"


def strategy_report(journal):
    with (nullcontext() if journal.db.in_transaction else journal.lock()):
        if journal.mode == "paper":
            sync_fills(journal,None,locked=True)
        tags = dict(journal.db.execute("SELECT ticket,strategy FROM ticket_strategies"))
        grouped = {}
        quantities = {}
        for row in journal.db.execute("SELECT * FROM recorded_fills ORDER BY ts,rowid"):
            fill = dict(row)
            name = tags.get(fill["ticket"],"manual")
            grouped.setdefault(name,[]).append(fill)
            quantities[fill["ticket"]] = quantities.get(fill["ticket"],D(0))+D(fill["qty"])
        incomplete = []
        for row in journal.db.execute("SELECT id,result,status FROM orders WHERE sent IS NOT NULL"):
            if row["status"] == "REJECTED":
                continue
            try:
                result = json.loads(row["result"] or "{}")
                if (row["status"] in ACTIVE or "executedQty" not in result
                        or D(result["executedQty"]) != quantities.get(row["id"],D(0))):
                    incomplete.append(row["id"])
            except (ValueError,AttributeError,TypeError,ArithmeticError):
                incomplete.append(row["id"])
        pending_strategies = {tags.get(ticket, "manual") for ticket in incomplete}
        marks = {SYMBOLS[q["symbol"]]:q["bid"] for q in market_view(journal) if not q["stale"]}
        reports = {}
        allocations = strategy_cash.balances(journal) if journal.mode == "paper" else {}
        for name in sorted(grouped.keys() | allocations.keys()):
            report = calculate(grouped.get(name, []), {}, marks)
            cash = allocations.get(name)
            report["cash_USDT"] = cash
            report["equity_USDT"] = None
            if cash is not None and report["unrealized_USDT"] is not None:
                inventory = sum((D(mark)*D(report["positions"][asset]["quantity"])
                                 for asset, mark in marks.items()), D(0))
                report["equity_USDT"] = dec(D(cash) + inventory)
            if name in pending_strategies:
                report["realized_USDT"] = report["unrealized_USDT"] = report["equity_USDT"] = None
                report["accounting_issues"].append("Order reconciliation is pending.")
            reports[name] = report
        return {"strategies":reports,"incomplete_tickets":incomplete,
                "scope":"QuantEdge-recorded fills only; untagged legacy orders belong to manual."}


def configure(journal, total=None, asset=None, strategy=None, *, daily_loss=None, drawdown_pct=None):
    caps = {}
    for name,value in (("total",total),("asset",asset),("strategy",strategy)):
        if value is not None:
            caps[name] = dec(amount(value))
    with journal.lock():
        current = json.loads(journal.config("risk_caps","{}"))
        current.update(caps)
        if caps:
            journal.set("risk_caps",json.dumps(current))
        loss = loss_limits.configure(journal, daily_loss, drawdown_pct)
    if daily_loss is not None or drawdown_pct is not None:
        return {"exposure_caps": current, "loss_limits": loss}
    return current


def wallet_limits_configured(journal):
    return bool(json.loads(journal.config("risk_caps", "{}")) or loss_limits.settings(journal))


def check(journal, ticket, wallet, quote, *, account_holdings=None, account_started_at=None):
    loss_enabled = bool(loss_limits.settings(journal))
    started = time.monotonic()
    name = ticket_strategy(journal, ticket["id"])
    caps = json.loads(journal.config("risk_caps","{}"))
    has_named = journal.db.execute("SELECT 1 FROM ticket_strategies WHERE strategy!='manual' LIMIT 1").fetchone()
    if not caps and not loss_enabled and name == "manual" and not has_named:
        return
    ownership_check = ticket["side"] == "SELL" and (name != "manual" or has_named)
    strategy_cap = ticket["side"] == "BUY" and "strategy" in caps
    report = strategy_report(journal) if ownership_check or strategy_cap else {"strategies": {}}
    positions = report["strategies"].get(name,{}).get("positions",{})
    base = SYMBOLS[ticket["symbol"]]
    owned = D(positions.get(base,{}).get("quantity","0"))
    if ticket["side"] == "SELL" and name != "manual":
        if report["incomplete_tickets"] or owned < D(ticket["qty"]):
            raise Fault("Strategy cannot sell unowned or unreconciled inventory. Refresh the portfolio ledger.")
    if ticket["side"] == "SELL" and name == "manual" and has_named:
        reserved = sum((D(s["positions"][base]["quantity"]) for tag,s in report["strategies"].items() if tag != "manual"),D(0))
        if report["incomplete_tickets"] or D(ticket["qty"]) > max(D(wallet.get(base,"0"))-reserved,D(0)):
            raise Fault("Manual sale would consume another strategy's recorded inventory.")
    if ticket["side"] == "SELL":
        if loss_enabled and journal.mode == "paper":
            loss_limits.observe(journal, wallet, quote)
        return
    if not caps and not loss_enabled:
        return
    holdings = wallet if account_holdings is None else account_holdings
    marks = {SYMBOLS[q["symbol"]]:D(q["ask"]) for q in market_view(journal) if not q["stale"]}
    marks[base] = D(quote["askPrice"])
    exposure = {}
    for asset,quantity in holdings.items():
        qty = D(quantity)
        if asset == "USDT" or qty == 0:
            continue
        if "total" not in caps and not ("asset" in caps and asset == base):
            continue
        if asset not in marks:
            raise Fault(f"Fresh valuation required for held {asset} before increasing exposure.")
        exposure[asset] = qty*marks[asset]
    addition = D(ticket["qty"])*max(D(ticket["price"]),marks[base])
    projected = {
        "total":sum(exposure.values(),D(0))+addition,
        "asset":exposure.get(base,D(0))+addition,
    }
    if "strategy" in caps:
        if report["incomplete_tickets"]:
            raise Fault("Reconcile recorded fills before using strategy exposure limits.")
        strategy_exposure = D(0)
        for asset,position in positions.items():
            qty = D(position["quantity"])
            if qty:
                if asset not in marks:
                    raise Fault("Fresh strategy marks are required.")
                strategy_exposure += qty*marks[asset]
        projected["strategy"] = strategy_exposure+addition
    for key,cap in caps.items():
        if projected[key] > D(cap):
            raise Fault(f"{key.capitalize()} exposure would exceed its {cap} USDT cap.")
    if time.monotonic()-started > 2:
        raise Fault("Exposure evaluation exceeded two seconds. Retry with fresh market data.")
    if loss_enabled:
        return loss_limits.observe(journal, holdings, quote, account_started_at=account_started_at)
