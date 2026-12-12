"""Operator-run Binance Spot Testnet checks. No production endpoints."""
import json
import time
from decimal import Decimal as D

from engine import TERMINAL, Fault, amount, check_market, dec, limits
from foundation import sync_fills


def verify(desk, args, report):
    if desk.j.mode != "testnet" or desk.venue.mode != "testnet":
        raise Fault("Run with --mode testnet.")
    if args.ticket:
        return verify_execution(desk, args.ticket)

    start_ms = time.time_ns() // 1_000_000
    server_ms = int(desk.venue.request("GET", "time")["serverTime"])
    end_ms = time.time_ns() // 1_000_000
    offset = server_ms - (start_ms + end_ms) // 2
    report({"stage": "server_time", "round_trip_ms": end_ms-start_ms, "estimated_offset_ms": offset})
    if end_ms < start_ms or end_ms-start_ms > 1500 or abs(offset) > 750:
        raise Fault("Clock estimate has excessive delay or offset. Synchronize the clock and retry.")
    symbol = args.symbol
    info, book = desk.venue.market(symbol)
    price = amount(book["askPrice"])
    step = amount({f["filterType"]: f for f in info["filters"]}["LOT_SIZE"]["stepSize"])
    qty = (min(amount(args.budget), limits()[0]) / price // step) * step
    if qty <= 0:
        raise Fault("Budget is below one quantity increment.")
    check_market(info, book, symbol, "BUY", qty, price)
    report({"stage": "market_rules", "symbol": symbol, "qty": dec(qty), "price": dec(price),
            "limit_notional_USDT": dec(qty * price)})
    if args.public_only:
        return {"verified": "public clock, market data and local order filters"}
    ticket = desk.preview(symbol, "BUY", dec(qty), dec(price))
    report({"stage": "account_and_preview", "ticket": ticket["id"]})
    desk.venue.validate_test_order(ticket)
    report({"stage": "signed_order_validation", "accepted": True})
    if not args.exercise:
        return {"verified": "signed Testnet validation", "submitted": False}
    result = desk.submit(ticket["id"])
    report({"stage": "testnet_submission", "ticket": ticket["id"], "status": result["status"]})
    if result["status"] == "REJECTED":
        raise Fault("Testnet submission rejected. Inspect the ticket with status.")
    return verify_execution(desk, ticket["id"])


def verify_receipt(desk, oid):
    # Explicitly query the exchange even when the local journal already has a terminal receipt.
    ticket = desk.j.row(oid)
    if ticket["sent"] is None or ticket["status"] == "REJECTED":
        raise Fault("Choose a dispatched Testnet ticket with a possible exchange receipt.")
    if desk.venue.identity() != ticket["uid"]:
        raise Fault("Use the Testnet account that submitted this ticket.")
    receipt = desk.venue.lookup(ticket)
    with desk.j.lock():
        current = desk.j.row(oid)
        if current != ticket:
            raise Fault("Ticket changed during receipt verification. Retry with the same ID.")
        if ticket["status"] in TERMINAL:
            original = json.loads(ticket["result"])
            if (any(receipt[k] != original[k] for k in ("orderId","clientOrderId","symbol","side",
                                                       "status","timeInForce","type"))
                    or any(D(receipt[k]) != D(original[k]) for k in ("origQty","price","executedQty","cummulativeQuoteQty"))):
                raise Fault("Exchange receipt conflicts with the saved execution. Inspect exchange history.")
        else:
            desk.record(ticket, receipt)
    if receipt["status"] not in TERMINAL:
        raise Fault(f"Ticket {oid} is still active. Repeat verify-testnet --ticket {oid}.")
    return {"verified": "terminal order retrieved from Testnet", "ticket": oid,
            "status": receipt["status"], "executed_qty": receipt["executedQty"]}


def verify_execution(desk, oid):
    result = verify_receipt(desk, oid)
    try:
        sync_fills(desk.j, desk.venue, ticket_id=oid)
    except (Fault, ArithmeticError, KeyError, TypeError, OSError) as error:
        raise Fault(f"Could not verify fills for {oid}. Use verify-testnet --ticket {oid} to retry. ({type(error).__name__})") from None
    with desk.j.lock():
        row = desk.j.db.execute("""SELECT o.status,o.result FROM orders o
            JOIN verified_fills v ON v.ticket=o.id AND v.receipt=o.result WHERE o.id=?""", (oid,)).fetchone()
        if row is None or row["status"] != result["status"]:
            raise Fault(f"Fill verification is pending for {oid}. Retry with --ticket {oid}.")
        fills = 0
        fees = {}
        for item in desk.j.db.execute("SELECT commission,commission_asset FROM recorded_fills WHERE ticket=?", (oid,)):
            asset = item["commission_asset"]
            fees[asset] = fees.get(asset, D(0)) + D(item["commission"])
            fills += 1
        return {**result, "ledger_verified": True, "execution_observed": D(result["executed_qty"]) > 0,
                "recorded_fills": fills, "commissions": {asset:dec(fee) for asset,fee in fees.items()}}
