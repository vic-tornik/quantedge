"""Restart-safe collection store and transactional PostgreSQL analytics export."""
import json
import time
from contextlib import nullcontext
from decimal import Decimal as D
from pathlib import Path

from engine import SYMBOLS, TERMINAL, VENUE_ACTIVE, Fault, validate_receipt
from portfolio import calculate

DDL = """
CREATE TABLE IF NOT EXISTS account_checkpoints(
 id INTEGER PRIMARY KEY AUTOINCREMENT,uid TEXT NOT NULL,created REAL NOT NULL,note TEXT NOT NULL,
 observed TEXT NOT NULL,ledger TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS order_recovery(
 ticket TEXT PRIMARY KEY, attempts INTEGER NOT NULL, retry_at REAL NOT NULL, detail TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS verified_fills(ticket TEXT PRIMARY KEY, receipt TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS ticket_strategies(ticket TEXT PRIMARY KEY,strategy TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS strategy_profiles(
 symbol TEXT NOT NULL,strategy TEXT NOT NULL,budget TEXT NOT NULL,liquidity TEXT NOT NULL,
 enabled INTEGER NOT NULL,PRIMARY KEY(symbol,strategy));
CREATE TABLE IF NOT EXISTS strategy_events(
 id INTEGER PRIMARY KEY AUTOINCREMENT,symbol TEXT NOT NULL,strategy TEXT NOT NULL,
 bar_ms INTEGER NOT NULL,bar_close TEXT NOT NULL,signal TEXT NOT NULL,outcome TEXT NOT NULL,
 ticket TEXT,detail TEXT,budget TEXT NOT NULL,liquidity TEXT NOT NULL,evaluated_at REAL NOT NULL,
 UNIQUE(symbol,strategy,bar_ms));
CREATE TABLE IF NOT EXISTS strategy_cash(strategy TEXT PRIMARY KEY,free TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS strategy_cash_entries(
 id INTEGER PRIMARY KEY AUTOINCREMENT,strategy TEXT NOT NULL,kind TEXT NOT NULL,delta TEXT NOT NULL,
 free_after TEXT NOT NULL,ticket TEXT UNIQUE,created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS ticket_models(ticket TEXT PRIMARY KEY,liquidity TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS paper_depth_usage(
 symbol TEXT NOT NULL,update_id TEXT NOT NULL,side TEXT NOT NULL,price TEXT NOT NULL,qty TEXT NOT NULL,
 PRIMARY KEY(symbol,update_id,side,price));
CREATE TABLE IF NOT EXISTS depth_events(
 id INTEGER PRIMARY KEY AUTOINCREMENT,symbol TEXT NOT NULL,kind TEXT NOT NULL,
 received REAL NOT NULL,payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS depth_latest(symbol TEXT PRIMARY KEY,received REAL NOT NULL,payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS market_events(
 id INTEGER PRIMARY KEY AUTOINCREMENT, symbol TEXT NOT NULL, update_id TEXT NOT NULL,
 bid TEXT NOT NULL, ask TEXT NOT NULL, received REAL NOT NULL);
CREATE TABLE IF NOT EXISTS market_latest(
 symbol TEXT PRIMARY KEY, update_id TEXT, bid TEXT, ask TEXT, received REAL);
CREATE TABLE IF NOT EXISTS recorded_fills(
 id TEXT PRIMARY KEY, ticket TEXT NOT NULL, symbol TEXT NOT NULL, side TEXT NOT NULL,
 qty TEXT NOT NULL, quote_qty TEXT NOT NULL, commission TEXT NOT NULL,
 commission_asset TEXT NOT NULL, ts INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS recorded_fills_ticket ON recorded_fills(ticket);
CREATE TABLE IF NOT EXISTS portfolio_snapshots(
 id INTEGER PRIMARY KEY AUTOINCREMENT, received REAL NOT NULL, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS collector_health(
 component TEXT PRIMARY KEY, state TEXT NOT NULL, received REAL NOT NULL, detail TEXT NOT NULL);
"""


def initialize(journal):
    journal.db.executescript(DDL)
    if journal.mode == "paper" or journal.config("receipt_review_v1"):
        return
    with journal.lock():
        if journal.config("receipt_review_v1"):
            return
        rows = journal.db.execute("SELECT * FROM orders WHERE sent IS NOT NULL").fetchall()
        for row in rows:
            if row["status"] not in VENUE_ACTIVE | TERMINAL:
                continue
            if row["status"] == "REJECTED" and row["result"] != "Exchange returned HTTP 400, Binance error -2010.":
                continue
            try:
                receipt = json.loads(row["result"])
                validate_receipt(row, receipt)
                if receipt["status"] != row["status"]:
                    raise Fault("Conflicting saved status.")
            except (KeyError, TypeError, ValueError, ArithmeticError):
                journal.db.execute("UPDATE orders SET status='UNKNOWN' WHERE id=?", (row["id"],))
        journal.set("receipt_review_v1", "1")


def ingest_quote(journal, event, received=None):
    symbol = event["s"]
    if symbol not in SYMBOLS:
        raise Fault("Unexpected stream symbol.")
    bid, ask = D(event["b"]), D(event["a"])
    if not bid.is_finite() or not ask.is_finite() or bid <= 0 or ask < bid:
        raise Fault("Invalid book ticker.")
    update_id = int(event["u"])
    if update_id < 0:
        raise Fault("Invalid book update ID.")
    received = time.time() if received is None else received
    row = (symbol, str(update_id), str(bid), str(ask), received)
    with journal.lock():
        previous = journal.db.execute("SELECT update_id FROM market_latest WHERE symbol=?", (symbol,)).fetchone()
        if previous and update_id <= int(previous[0]):
            return False
        journal.db.execute("INSERT INTO market_events(symbol,update_id,bid,ask,received) VALUES(?,?,?,?,?)", row)
        journal.db.execute("INSERT OR REPLACE INTO market_latest VALUES(?,?,?,?,?)", row)
    return True


def set_health(journal, component, state, detail=""):
    journal.db.execute("INSERT OR REPLACE INTO collector_health VALUES(?,?,?,?)",
                       (component,state,time.time(),detail))


def health_view(journal):
    return [dict(row) for row in journal.db.execute("SELECT * FROM collector_health ORDER BY component")]


def market_view(journal, stale_seconds=None, now=None):
    if stale_seconds is None:
        stale_seconds = float(journal.config("market_stale_seconds","10"))
    now = time.time() if now is None else now
    result = []
    for symbol in SYMBOLS:
        row = journal.db.execute("SELECT * FROM market_latest WHERE symbol=?", (symbol,)).fetchone()
        if row:
            item = dict(row)
            item["age_seconds"] = max(0, now-item["received"])
            item["stale"] = (not 0 <= now-item["received"] <= stale_seconds
                             or journal.config("stream_state","connected") != "connected")
        else:
            item = {"symbol":symbol, "bid":None, "ask":None, "stale":True, "age_seconds":None}
        result.append(item)
    return result


def exchange_trades(venue, ticket, receipt):
    expected = D(receipt["executedQty"])
    if not expected.is_finite() or not 0 <= expected <= D(ticket["qty"]):
        raise Fault("Invalid executed quantity in saved order.")
    params = {"symbol": ticket["symbol"], "orderId": receipt["orderId"], "fromId": 0, "limit": 1000}
    trades = []
    quantity = D(0)
    quote_total = D(0)
    while quantity < expected:
        page = venue.request("GET", "myTrades", params.copy(), signed=True)
        if not isinstance(page, list) or len(page) > params["limit"]:
            raise Fault("Invalid trade history page.")
        for trade in page:
            trade_id = trade["id"]
            qty, quote, fee = (D(trade[k]) for k in ("qty", "quoteQty", "commission"))
            if (type(trade_id) is not int or trade_id < params["fromId"]
                    or trade["orderId"] != receipt["orderId"] or trade["symbol"] != ticket["symbol"]
                    or trade["isBuyer"] is not (ticket["side"] == "BUY")
                    or not all(v.is_finite() for v in (qty, quote, fee))
                    or qty <= 0 or quote <= 0 or fee < 0
                    or not isinstance(trade["commissionAsset"], str) or not trade["commissionAsset"]
                    or type(trade["time"]) is not int or trade["time"] < 0):
                raise Fault("Trade history does not match the order.")
            params["fromId"] = trade_id + 1
            quantity += qty
            quote_total += quote
        trades.extend(page)
        if len(page) < params["limit"]:
            break
    if quantity != expected or ("cummulativeQuoteQty" in receipt and quote_total != D(receipt["cummulativeQuoteQty"])):
        raise Fault("Trade history and order execution disagree. Reconcile the order and retry.")
    return trades


def sync_fills(journal, venue, locked=False, incremental=False, *, ticket_id=None):
    # All orders are scanned so a restart or a receipt overwritten by lookup cannot lose fills.
    query = "SELECT o.* FROM orders o WHERE o.sent IS NOT NULL"
    if incremental and journal.mode != "paper":
        query += " AND NOT EXISTS (SELECT 1 FROM verified_fills v WHERE v.ticket=o.id AND v.receipt=o.result)"
    params = ()
    if ticket_id is not None:
        query += " AND o.id=?"
        params = (ticket_id,)
    orders = [dict(r) for r in journal.db.execute(query + " ORDER BY o.sent,o.rowid", params)]
    if journal.mode != "paper":
        uid = venue.identity()
        with (nullcontext() if locked else journal.lock()):
            if journal.config("account") is None:
                journal.set("account",uid)
            if uid != journal.config("account"):
                raise Fault("Portfolio collector requires the journal's bound exchange account.")
    for ticket in orders:
        if ticket["status"] in ("SENDING","UNKNOWN"):
            continue
        if journal.mode != "paper" and ticket["uid"] != uid:
            raise Fault("Ticket belongs to another account.")
        receipt = {}
        try:
            receipt = json.loads(ticket["result"] or "{}")
        except ValueError:
            if ticket["status"] == "REJECTED":
                continue
            raise Fault("Unreadable saved order receipt.") from None
        if not isinstance(receipt, dict):
            raise Fault("Invalid saved order receipt.")
        if journal.mode == "paper":
            qty = D(receipt.get("executedQty","0"))
            legacy_id = ticket["symbol"]+":"+ticket["id"]
            legacy = journal.db.execute("SELECT 1 FROM recorded_fills WHERE id=?",(legacy_id,)).fetchone()
            if qty and receipt.get("fills") and not legacy:
                trades = [{
                    "id":ticket["id"]+"/"+str(index),"qty":fill["qty"],
                    "quoteQty":str(D(fill["price"])*D(fill["qty"])),
                    "commission":fill["commission"],"commissionAsset":fill["commissionAsset"],
                    "time":ticket["sent"]*1000,
                } for index,fill in enumerate(receipt["fills"])]
                if sum((D(t["qty"]) for t in trades),D(0)) != qty:
                    raise Fault("Paper fill levels disagree with executed quantity.")
            else:
                trades = [] if qty == 0 else [{
                "id":ticket["id"], "qty":str(qty), "quoteQty":receipt["cummulativeQuoteQty"],
                "commission":receipt["commissionUSDT"], "commissionAsset":"USDT",
                "time":ticket["sent"]*1000,
                }]
        elif "orderId" in receipt:
            trades = exchange_trades(venue, ticket, receipt)
        elif ticket["status"] == "REJECTED":
            continue
        else:
            raise Fault("Exchange order receipt lacks its order ID.")
        with (nullcontext() if locked else journal.lock()):
            if journal.mode != "paper" and journal.row(ticket["id"])["result"] != ticket["result"]:
                continue
            for trade in trades:
                fid = ticket["symbol"] + ":" + str(trade["id"])
                values = (fid,ticket["id"],ticket["symbol"],ticket["side"],trade["qty"],trade["quoteQty"],
                          trade["commission"],trade["commissionAsset"],trade["time"])
                existing = journal.db.execute("SELECT * FROM recorded_fills WHERE id=?", (fid,)).fetchone()
                if existing and tuple(existing) != values:
                    raise Fault("Recorded fill conflicts with exchange history.")
                journal.db.execute("INSERT OR IGNORE INTO recorded_fills VALUES(?,?,?,?,?,?,?,?,?)", values)
            if journal.mode != "paper":
                recorded = journal.db.execute("SELECT count(*) FROM recorded_fills WHERE ticket=?", (ticket["id"],)).fetchone()[0]
                if recorded != len(trades):
                    raise Fault("Recorded fills conflict with the trade history.")
                if ticket["status"] in TERMINAL:
                    journal.db.execute("INSERT OR REPLACE INTO verified_fills VALUES(?,?)",
                                       (ticket["id"], ticket["result"]))



def unverified_order_count(journal):
    return journal.db.execute("""SELECT count(*) FROM orders o WHERE o.sent IS NOT NULL
        AND o.status != 'REJECTED' AND NOT EXISTS (SELECT 1 FROM verified_fills v
        WHERE v.ticket=o.id AND v.receipt=o.result)""").fetchone()[0]


def snapshot(journal, venue=None, stale_seconds=None):
    import account_audit
    import loss_limits
    balances = None
    account_uid = None
    account_received = time.time()
    account_started_at = account_received
    account_started = time.monotonic()
    before = None
    if journal.mode != "paper":
        # Exchange I/O must complete before acquiring the local write lock.
        before = loss_limits.exchange_marker(journal)
        account = venue.request("GET","account",signed=True)
        account_uid, _, totals = account_audit.parse_balances(account)
        balances = {asset:str(quantity) for asset,quantity in totals.items()}
        account_received = time.time()
    # Paper wallet and imported fills must refer to the same committed execution state.
    with journal.lock():
        if journal.mode == "paper":
            sync_fills(journal,None,locked=True)
        if account_uid is not None and account_uid != journal.config("account"):
            raise Fault("Exchange account changed.")
        current_sample = (journal.mode != "paper" and not before[1]
                          and before == loss_limits.exchange_marker(journal)
                          and time.monotonic() - account_started <= 5)
        if loss_limits.settings(journal):
            if journal.mode == "paper":
                loss_limits.observe(journal, journal.wallet())
            elif current_sample:
                loss_limits.observe(journal, balances, account_started_at=account_started_at)
        if current_sample and account_audit.checkpoint(journal):
            try:
                account_audit.compare(journal, account_uid, balances, started_at=account_started_at)
            except account_audit.SupersededSample:
                pass
        return _snapshot(journal,balances,stale_seconds,account_received)


def _snapshot(journal, balances, stale_seconds, account_received):
    quotes = market_view(journal,stale_seconds)
    marks = {SYMBOLS[q["symbol"]]: str((D(q["bid"])+D(q["ask"]))/2) for q in quotes if not q["stale"]}
    if journal.mode == "paper":
        balances = journal.wallet()
    fills = [dict(r) for r in journal.db.execute("SELECT * FROM recorded_fills ORDER BY ts,rowid")]
    result = calculate(fills, balances, marks)
    result.update(balances=balances, mode=journal.mode, fills=len(fills), market=quotes,
                  received=time.time(), account_received=account_received,
                  scope="Whole wallet equity; cost basis and P&L from QuantEdge-recorded fills")
    if journal.mode == "paper":
        from strategy_cash import report
        result["strategy_cash"] = report(journal)
    else:
        unverified = unverified_order_count(journal)
        result["unverified_orders"] = unverified
        if unverified:
            result["realized_USDT"] = result["unrealized_USDT"] = None
            result["accounting_issues"].append("Order reconciliation is pending.")
        result["accounting_issues"].append("External trades, transfers and opening inventory are outside the tracked P&L.")
    journal.db.execute("INSERT INTO portfolio_snapshots(received,payload) VALUES(?,?)", (result["received"],json.dumps(result)))
    return result


def latest_snapshot(journal):
    row = journal.db.execute("SELECT payload FROM portfolio_snapshots ORDER BY id DESC LIMIT 1").fetchone()
    return json.loads(row[0]) if row else None


def export_postgres(journal, dsn):
    try:
        return _export_postgres(journal, dsn)
    except ImportError:
        raise
    except Exception as err:
        raise Fault(f"PostgreSQL export failed ({type(err).__name__}). Check service availability and credentials.") from None


def _export_postgres(journal, dsn):
    # The cursor advances only with the PostgreSQL transaction. Retrying is idempotent.
    import psycopg
    schema = Path(__file__).with_name("schema.sql").read_text()
    with psycopg.connect(dsn, connect_timeout=5) as pg:
        pg.execute("SELECT pg_advisory_xact_lock(716492)")
        pg.execute(schema)
        with journal.lock():
            instance = journal.config("analytics_instance")
            if not instance:
                import uuid
                instance = uuid.uuid4().hex
                journal.set("analytics_instance",instance)
            cash_rows = journal.db.execute("SELECT * FROM strategy_cash").fetchall()
            cash_end = journal.db.execute("SELECT coalesce(max(id),0) FROM strategy_cash_entries").fetchone()[0]
        key = instance + ":" + journal.mode
        cursor = pg.execute("SELECT event_id,snapshot_id FROM qe_cursors WHERE scope=%s FOR UPDATE",(key,)).fetchone()
        event_id, snap_id = cursor or (0,0)
        for r in journal.db.execute("SELECT * FROM market_events WHERE id>? ORDER BY id",(event_id,)):
            pg.execute("INSERT INTO qe_market_events VALUES(%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                       (key,*tuple(r)))
            event_id = r["id"]
        event_end = journal.db.execute("SELECT coalesce(max(id),0) FROM strategy_events").fetchone()[0]
        for r in journal.db.execute("SELECT * FROM orders"):
            pg.execute("""INSERT INTO qe_orders VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
             ON CONFLICT(scope,id) DO UPDATE SET status=EXCLUDED.status,receipt=EXCLUDED.receipt,sent=EXCLUDED.sent""",
                       (key,r["id"],r["symbol"],r["side"],r["qty"],r["price"],r["created"],r["sent"],r["status"],r["result"]))
        for r in journal.db.execute("SELECT * FROM recorded_fills"):
            pg.execute("INSERT INTO qe_fills VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING", (key,*tuple(r)))
        for r in journal.db.execute("SELECT * FROM ticket_models"):
            pg.execute("INSERT INTO qe_ticket_models VALUES(%s,%s,%s) ON CONFLICT DO NOTHING",(key,*tuple(r)))
        for r in journal.db.execute("SELECT * FROM ticket_strategies"):
            pg.execute("INSERT INTO qe_ticket_strategies VALUES(%s,%s,%s) ON CONFLICT DO NOTHING",(key,*tuple(r)))
        for r in journal.db.execute("SELECT * FROM strategy_profiles"):
            pg.execute("""INSERT INTO qe_strategy_profiles VALUES(%s,%s,%s,%s,%s,%s)
                       ON CONFLICT(scope,symbol,strategy) DO UPDATE SET budget=EXCLUDED.budget,
                       liquidity=EXCLUDED.liquidity,enabled=EXCLUDED.enabled""", (key,*tuple(r)))
        event_start = pg.execute("SELECT coalesce(max(id),0) FROM qe_strategy_events WHERE scope=%s",
                                 (key,)).fetchone()[0]
        for r in journal.db.execute("SELECT * FROM strategy_events WHERE id>? AND id<=? ORDER BY id",
                                    (event_start,event_end)):
            pg.execute("""INSERT INTO qe_strategy_events VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                       ON CONFLICT DO NOTHING""", (key,*tuple(r)))
        for row in cash_rows:
            pg.execute("""INSERT INTO qe_strategy_cash VALUES(%s,%s,%s)
                       ON CONFLICT(scope,strategy) DO UPDATE SET free=EXCLUDED.free""", (key,*tuple(row)))
        cash_start = pg.execute("SELECT coalesce(max(id),0) FROM qe_strategy_cash_entries WHERE scope=%s",
                                 (key,)).fetchone()[0]
        for row in journal.db.execute("SELECT * FROM strategy_cash_entries WHERE id>? AND id<=? ORDER BY id",
                                      (cash_start,cash_end)):
            pg.execute("INSERT INTO qe_strategy_cash_entries VALUES(%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                       (key,*tuple(row)))
        pg.execute("INSERT INTO qe_risk_config VALUES(%s,%s) ON CONFLICT(scope) DO UPDATE SET caps=EXCLUDED.caps",
                   (key,journal.config("risk_caps","{}")))
        loss = journal.db.execute("SELECT k,v FROM config WHERE k IN ('loss_limits','loss_state')").fetchall()
        values = dict(loss)
        pg.execute("""INSERT INTO qe_loss_risk VALUES(%s,%s,%s) ON CONFLICT(scope) DO UPDATE
                   SET limits=EXCLUDED.limits,observation=EXCLUDED.observation""",
                   (key,values.get("loss_limits","{}"),values.get("loss_state","{}")))
        for r in journal.db.execute("SELECT * FROM portfolio_snapshots WHERE id>? ORDER BY id",(snap_id,)):
            pg.execute("INSERT INTO qe_snapshots VALUES(%s,%s,%s,%s) ON CONFLICT DO NOTHING",(key,r["id"],r["received"],r["payload"]))
            payload=json.loads(r["payload"])
            for asset, quantity in payload["balances"].items():
                pg.execute("INSERT INTO qe_balances VALUES(%s,%s,%s,%s) ON CONFLICT DO NOTHING",(key,r["id"],asset,quantity))
            snap_id=r["id"]
        pg.execute("""INSERT INTO qe_cursors VALUES(%s,%s,%s) ON CONFLICT(scope) DO UPDATE SET
                    event_id=EXCLUDED.event_id,snapshot_id=EXCLUDED.snapshot_id""",(key,event_id,snap_id))
        depth_cursor = pg.execute("SELECT event_id FROM qe_depth_cursors WHERE scope=%s",(key,)).fetchone()
        depth_id = depth_cursor[0] if depth_cursor else 0
        for r in journal.db.execute("SELECT * FROM depth_events WHERE id>? ORDER BY id",(depth_id,)):
            pg.execute("INSERT INTO qe_depth_events VALUES(%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                       (key,*tuple(r)))
            depth_id = r["id"]
        pg.execute("""INSERT INTO qe_depth_cursors VALUES(%s,%s) ON CONFLICT(scope) DO UPDATE SET
                   event_id=EXCLUDED.event_id""",(key,depth_id))
    return {"market_events_through":event_id,"snapshots_through":snap_id,"depth_events_through":depth_id}
