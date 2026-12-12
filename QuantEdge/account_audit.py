"""Reconcile exchange wallet units against a signed balance checkpoint and recorded fills."""
import json
import re
import time
from collections import defaultdict
from decimal import Decimal as D, localcontext

from engine import SYMBOLS, Fault, dec
from loss_limits import exchange_marker


class SupersededSample(Fault):
    pass


def require_exchange(journal):
    if journal.mode == "paper":
        raise Fault("Account reconciliation requires testnet or live mode.")


def account_amount(value):
    if not isinstance(value, str) or not re.fullmatch(r"(?:[0-9]{1,24}(?:\.[0-9]{1,24})?|\.[0-9]{1,24})", value):
        raise Fault("Invalid exchange balance or fill amount.")
    return D(value)


def parse_balances(account):
    rows = account["balances"]
    if not isinstance(rows, list) or str(account["uid"]) in ("", "None"):
        raise Fault("Invalid exchange account response.")
    free, totals = {}, {}
    with localcontext(prec=64):
        for row in rows:
            asset = row["asset"]
            if not isinstance(asset, str) or not asset or asset in free:
                raise Fault("Invalid or duplicate exchange balance asset.")
            free[asset] = account_amount(row["free"])
            totals[asset] = free[asset] + account_amount(row["locked"])
    return str(account["uid"]), free, totals


def verified_delta(journal):
    """Expected changes in asset units, independent of marks and cost basis."""
    net = defaultdict(D)
    for row in journal.db.execute("""SELECT f.* FROM recorded_fills f
        JOIN orders o ON o.id=f.ticket JOIN verified_fills v ON v.ticket=o.id AND v.receipt=o.result
        ORDER BY f.rowid"""):
        asset = SYMBOLS[row["symbol"]]
        side = row["side"]
        if side not in ("BUY", "SELL"):
            raise Fault("Invalid side in verified fill.")
        sign = 1 if side == "BUY" else -1
        net[asset] += sign * account_amount(row["qty"])
        net["USDT"] -= sign * account_amount(row["quote_qty"])
        net[row["commission_asset"]] -= account_amount(row["commission"])
    return net


def checkpoint(journal):
    return journal.db.execute("SELECT * FROM account_checkpoints ORDER BY id DESC LIMIT 1").fetchone()


def policy(journal):
    return journal.config("account_audit_policy", "report-only")


def set_policy(journal, value):
    require_exchange(journal)
    with journal.lock():
        if value == "hold-buys" and checkpoint(journal) is None:
            raise Fault("Capture an account baseline before enabling the buy hold.")
        journal.set("account_audit_policy", value)
    return status(journal)


def status(journal):
    require_exchange(journal)
    # Read the baseline and its latest comparison from one SQLite snapshot.
    baseline = journal.db.execute("""SELECT b.id,b.created,b.note,
        (SELECT v FROM config WHERE k='account_audit_result') AS result,
        (SELECT v FROM config WHERE k='last_reserved') AS last_reserved,
        (SELECT v FROM config WHERE k='account_audit_policy') AS policy
        FROM account_checkpoints b ORDER BY b.id DESC LIMIT 1""").fetchone()
    latest = json.loads(baseline["result"]) if baseline and baseline["result"] else None
    return {"mode": journal.mode, "policy": (baseline["policy"] if baseline else None) or "report-only",
            "baseline": {"id": baseline["id"], "created": baseline["created"], "note": baseline["note"]}
                        if baseline else None,
            "latest": latest,
            "sample_predates_order": bool(latest and latest["last_reserved"] != baseline["last_reserved"])}


def capture(journal, venue, replace, note):
    require_exchange(journal)
    if replace and (not note or not note.strip()):
        raise Fault("Give a note describing why the baseline is being replaced.")
    if note is not None and len(note) > 200:
        raise Fault("Baseline note must be at most 200 characters.")
    return observe(journal, venue, create=True, replace=replace, note=note)


def observe(journal, venue, *, create=False, replace=False, note=None):
    from foundation import sync_fills, unverified_order_count
    require_exchange(journal)
    if not create and checkpoint(journal) is None:
        raise Fault("Capture an account baseline first.")
    sync_fills(journal, venue, incremental=True)
    marker = exchange_marker(journal)
    started_at = time.time()
    started = time.monotonic()
    uid, _, totals = parse_balances(venue.request("GET", "account", signed=True))
    with journal.lock():
        if time.monotonic() - started > 5 or marker != exchange_marker(journal):
            raise Fault("Account sample is stale or overlapped an order. Retry reconciliation.")
        if uid != journal.config("account"):
            raise Fault("Exchange account changed.")
        if create:
            previous = checkpoint(journal)
            latest = json.loads(journal.config("account_audit_result", "{}"))
            if previous and started_at < max(previous["created"], latest.get("checked_at", 0)):
                raise SupersededSample("A newer account baseline has already been recorded. Retry reconciliation.")
            if previous and not replace:
                raise Fault("A baseline exists. Use --replace with a note after investigating the difference.")
            if marker[1] or unverified_order_count(journal):
                raise Fault("Reconcile outstanding orders and fills before capturing a baseline.")
            with localcontext(prec=64):
                ledger = {asset: dec(value) for asset, value in verified_delta(journal).items()}
                observed = {asset: dec(value) for asset, value in totals.items() if value}
            journal.db.execute("INSERT INTO account_checkpoints(uid,created,note,observed,ledger) VALUES(?,?,?,?,?)",
                               (uid, time.time(), note or "", json.dumps(observed), json.dumps(ledger)))
            # This sample created the checkpoint and is its first comparison.
            started_at = None
        compare(journal, uid, totals, started_at=started_at)
        return status(journal)


def compare(journal, uid, totals, *, started_at=None):
    """Record the comparison inside an existing write transaction."""
    from foundation import unverified_order_count
    baseline = checkpoint(journal)
    if baseline is None:
        return None
    if uid != baseline["uid"] or uid != journal.config("account"):
        raise Fault("Account baseline belongs to a different exchange account.")
    previous = json.loads(journal.config("account_audit_result", "{}"))
    if started_at is not None and started_at < max(baseline["created"], previous.get("checked_at", 0)):
        raise SupersededSample("A newer account observation has already been recorded. Retry reconciliation.")
    pending = unverified_order_count(journal)
    result = {"baseline_id": baseline["id"], "checked_at": time.time(),
              "pending_orders": pending, "differences": {}, "state": "ledger_pending" if pending else "matched",
              "last_reserved": journal.config("last_reserved")}
    if not pending:
        with localcontext(prec=64):
            observed = {asset: D(value) for asset, value in json.loads(baseline["observed"]).items()}
            ledger_at_capture = {asset: D(value) for asset, value in json.loads(baseline["ledger"]).items()}
            current = verified_delta(journal)
            for asset in sorted(observed.keys() | ledger_at_capture.keys() | current.keys() | totals.keys()):
                expected = observed.get(asset, D(0)) + current.get(asset, D(0)) - ledger_at_capture.get(asset, D(0))
                actual = D(totals.get(asset, 0))
                if actual != expected:
                    result["differences"][asset] = {"expected": dec(expected), "actual": dec(actual),
                                                    "delta": dec(actual - expected)}
        if result["differences"]:
            result["state"] = "drift"
    journal.set("account_audit_result", json.dumps(result))
    return result
