"""Durable local orders and bounded Spot execution."""
import json
import os
import re
import sqlite3
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal as D
from pathlib import Path

from exchange import Fault, VenueError, require_spot_trading

SYMBOLS = {"BTCUSDT": "BTC", "ETHUSDT": "ETH"}
TERMINAL = {"FILLED", "EXPIRED", "EXPIRED_IN_MATCH", "CANCELED", "REJECTED"}
VENUE_ACTIVE = {"NEW", "PARTIALLY_FILLED", "PENDING_NEW", "PENDING_CANCEL"}
ACTIVE = VENUE_ACTIVE | {"SENDING", "UNKNOWN"}
FEE = D("0.001")


FRESH_SECONDS = 5


@dataclass(frozen=True)
class AccountSample:
    started: float
    started_at: float
    last_reserved: str | None
    uid: str
    free: dict
    totals: dict | None


class StaleMarket(Fault):
    pass


def amount(value):
    s = str(value)
    if not re.fullmatch(r"[0-9]{1,12}(\.[0-9]{1,12})?", s) or D(s) <= 0:
        raise Fault("Enter a positive plain decimal with at most 12 integer and 12 fractional digits.")
    return D(s)


def dec(value):
    return format(value, "f")


def validate_receipt(t, result):
    qty = D(t["qty"])
    executed = D(result["executedQty"])
    status = result["status"]
    quote = D(result["cummulativeQuoteQty"])
    if (result["clientOrderId"] != t["id"] or result["symbol"] != t["symbol"]
            or result["side"] != t["side"] or status not in TERMINAL | VENUE_ACTIVE
            or type(result["orderId"]) is not int or result["orderId"] < 0
            or D(result["origQty"]) != qty or D(result["price"]) != D(t["price"])
            or result["type"] != "LIMIT" or result["timeInForce"] != "IOC"
            or not executed.is_finite() or not 0 <= executed <= qty
            or not quote.is_finite() or quote < 0 or bool(quote) != bool(executed)
            or (status == "FILLED" and executed != qty)
            or (status == "PARTIALLY_FILLED" and not 0 < executed < qty)
            or (status in {"NEW", "PENDING_NEW", "REJECTED"} and executed)):
        raise Fault("Exchange result mismatches the original ticket.")
    return executed, quote


def journal_path(mode, home=None):
    return Path(home or Path.home() / ".quantedge") / (mode + ".sqlite")


class Journal:
    def __init__(self, mode, home=None):
        path = journal_path(mode,home)
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.mode = mode
        self.db = sqlite3.connect(path, isolation_level=None, timeout=15)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            PRAGMA synchronous=FULL;
            CREATE TABLE IF NOT EXISTS orders(
              id TEXT PRIMARY KEY, symbol TEXT, side TEXT, qty TEXT, price TEXT,
              created INTEGER, sent INTEGER, status TEXT, uid TEXT, result TEXT);
            CREATE INDEX IF NOT EXISTS orders_status ON orders(status);
            CREATE INDEX IF NOT EXISTS orders_sent ON orders(sent) WHERE sent IS NOT NULL;
            CREATE TABLE IF NOT EXISTS config(k TEXT PRIMARY KEY, v TEXT);
            CREATE TABLE IF NOT EXISTS balances(asset TEXT PRIMARY KEY, free TEXT);
            INSERT OR IGNORE INTO balances VALUES('USDT','100'),('BTC','0'),('ETH','0');
        """)
        from foundation import initialize
        initialize(self)

    @contextmanager
    def lock(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def config(self, key, default=None):
        item = self.db.execute("SELECT v FROM config WHERE k=?", (key,)).fetchone()
        return item[0] if item else default

    def set(self, key, value):
        self.db.execute("INSERT OR REPLACE INTO config VALUES(?,?)", (key, value))

    def row(self, oid):
        row = self.db.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
        if not row:
            raise Fault(f"Unknown order ID in {self.mode} mode.")
        return dict(row)

    def history(self):
        return [dict(row) for row in self.db.execute("SELECT * FROM orders ORDER BY rowid DESC LIMIT 100")]

    def wallet(self):
        return dict(self.db.execute("SELECT asset,free FROM balances"))


def limits():
    return (amount(os.getenv("QE_ORDER_CAP", "10")), amount(os.getenv("QE_DAILY_CAP", "30")))


def check_market(info, book, symbol, side, qty, price):
    if (info["symbol"] != symbol or book["symbol"] != symbol or info["status"] != "TRADING"
            or not info["isSpotTradingAllowed"] or "LIMIT" not in info["orderTypes"]
            or info["quoteAsset"] != "USDT" or info["baseAsset"] != SYMBOLS[symbol]):
        raise Fault("Pair unavailable for Spot limit orders.")
    filters = {f["filterType"]: f for f in info["filters"]}
    for value, name, low, high, step in (
        (price, "PRICE_FILTER", "minPrice", "maxPrice", "tickSize"),
        (qty, "LOT_SIZE", "minQty", "maxQty", "stepSize"),
    ):
        f = filters[name]
        lower, upper, interval = (D(f[k]) for k in (low, high, step))
        if (lower and value < lower) or (upper and value > upper) or (interval and value % interval):
            raise Fault(f"{name} failed. Minimum {lower}, maximum {upper}, increment {interval}.")
    total = qty * price
    for name in ("MIN_NOTIONAL", "NOTIONAL"):
        if name in filters:
            f = filters[name]
            if total < D(f["minNotional"]) or ("maxNotional" in f and total > D(f["maxNotional"])):
                raise Fault(f"{name} failed for {dec(total)} USDT.")
    bid, ask = amount(book["bidPrice"]), amount(book["askPrice"])
    if bid > ask or (ask - bid) / bid > D(".005"):
        raise Fault("Crossed or wide bid/ask spread.")
    if abs(price / (ask if side == "BUY" else bid) - 1) > D(".01"):
        raise Fault("Limit price must be within 1% of the current executable quote.")
    if total > limits()[0]:
        raise Fault("Order notional exceeds QE_ORDER_CAP.")


class Desk:
    def __init__(self, journal, venue):
        self.j = journal
        self.venue = venue

    def _market_sample(self, symbol):
        return time.monotonic(), *self.venue.market(symbol)

    @staticmethod
    def _check_market_sample(sample, symbol, side, qty, price):
        started, info, book = sample
        if time.monotonic() - started > FRESH_SECONDS:
            raise StaleMarket("Market request exceeded the five-second freshness window.")
        check_market(info, book, symbol, side, qty, price)
        return book

    def market(self, symbol, side, qty, price):
        return self._check_market_sample(self._market_sample(symbol), symbol, side, qty, price)

    def account(self):
        if self.j.mode == "paper":
            return "paper", self.j.wallet()
        return self.venue.account()

    def preview(self, symbol, side, quantity, limit_price, liquidity="top", strategy="manual"):
        from risk import strategy_name
        strategy_name(strategy)
        if liquidity not in ("top","depth") or (liquidity == "depth" and self.j.mode != "paper"):
            raise Fault("Depth execution simulation requires paper mode.")
        if symbol not in SYMBOLS or side not in ("BUY", "SELL"):
            raise Fault("Choose BTCUSDT or ETHUSDT and BUY or SELL.")
        qty, price = amount(quantity), amount(limit_price)
        uid, wallet = self.account()
        book = self.market(symbol, side, qty, price)
        self.funds(wallet, symbol, side, qty, price)
        depth_estimate = None
        if liquidity == "depth":
            from liquidity import estimate
            depth_estimate = estimate(self.j,symbol,side,quantity,limit_price,paper_inventory=True)
        with self.j.lock():
            if self.j.mode == "paper" and side == "BUY":
                from strategy_cash import check_buy
                check_buy(self.j, self.j.wallet(), strategy, qty, price)
            oid = self._create_ticket(symbol, side, qty, price, uid, liquidity, strategy)
        return dict(self.j.row(oid), bid=book["bidPrice"], ask=book["askPrice"],
                    limit_notional=dec(qty * price), mode=self.j.mode,liquidity=liquidity,
                    depth_estimate=depth_estimate,strategy=strategy)

    def _create_ticket(self, symbol, side, qty, price, uid, liquidity, strategy):
        oid = "qe" + uuid.uuid4().hex
        self.j.db.execute("INSERT INTO orders VALUES(?,?,?,?,?,?,NULL,'PREVIEW',?,NULL)",
                          (oid, symbol, side, dec(qty), dec(price), int(time.time()), uid))
        self.j.db.execute("INSERT INTO ticket_models VALUES(?,?)", (oid, liquidity))
        self.j.db.execute("INSERT INTO ticket_strategies VALUES(?,?)", (oid, strategy))
        return oid

    def paper_strategy_order(self, profile, side, quantity, price, market):
        if self.j.mode != "paper" or not self.j.db.in_transaction:
            raise Fault("Automated orders require a paper strategy transaction.")
        qty, price = amount(dec(quantity)), amount(dec(price))
        oid = self._create_ticket(profile["symbol"], side, qty, price, "paper",
                                  profile["liquidity"], profile["strategy"])
        _, held = self._reserve(oid, market)
        if held:
            self.j.db.execute("UPDATE orders SET status='REJECTED',result=? WHERE id=?", (held, oid))
        return self.j.row(oid), held

    @staticmethod
    def funds(wallet, symbol, side, qty, price):
        asset, required = ("USDT", qty * price * (1 + FEE)) if side == "BUY" else (SYMBOLS[symbol], qty)
        if D(wallet.get(asset, "0")) < required:
            raise Fault(f"Insufficient free {asset}.")

    def submit(self, oid, arm=False):
        if self.j.mode == "live" and (not arm or os.getenv("QE_ENABLE_LIVE") != "YES"):
            raise Fault("Live submission requires QE_ENABLE_LIVE=YES and explicit live confirmation.")
        ticket = self._submission_ticket(oid)
        account = self._account_sample(ticket) if self.j.mode != "paper" else None
        if account is not None:
            self._check_account_age(account)
        market = self._market_sample(ticket["symbol"])
        with self.j.lock():
            t, held = self._reserve(oid, market, account)
        if held:
            raise Fault(held)
        if self.j.mode == "paper":
            return self.j.row(oid)
        # SENDING is the dispatch boundary. Only this invocation may issue the POST.
        # A pause blocks later reservations. Recovery always uses a lookup.
        try:
            reply = self.venue.place(t)
            with self.j.lock():
                current = self.j.row(oid)
                if current["status"] in ACTIVE:
                    self.record(current, reply)
        except VenueError as err:
            certain = err.status == 400 and (err.code in {-1013, -1100, -1111, -1021, -1022}
                                             or err.definite_order_reject)
            self.dispatch_error(oid, "REJECTED" if certain else "UNKNOWN", str(err))
        except (OSError, ValueError, KeyError, TypeError, ArithmeticError):
            self.dispatch_error(oid, "UNKNOWN", "Unconfirmed exchange response")
        return self.j.row(oid)

    def _submission_ticket(self, oid):
        ticket = self.j.row(oid)
        if ticket["status"] != "PREVIEW":
            raise Fault(f"Order is already {ticket['status']}. Use status; do not submit again.")
        if self.j.config("restore_review_pending") == "1":
            raise Fault("Restored exchange journal requires review before submission.")
        if self.j.config("paused") == "1":
            raise Fault("Submissions paused.")
        if self.j.db.execute("SELECT 1 FROM orders WHERE status NOT IN ('PREVIEW','FILLED','EXPIRED','EXPIRED_IN_MATCH','CANCELED','REJECTED') LIMIT 1").fetchone():
            raise Fault("Resolve the outstanding order using status before trading.")
        if not 0 <= int(time.time()) - ticket["created"] <= 60:
            raise Fault("Preview expired. Create a fresh preview.")
        return ticket

    def _account_sample(self, ticket):
        from account_audit import parse_balances, policy
        from risk import wallet_limits_configured
        marker = self.j.config("last_reserved")
        started, started_at = time.monotonic(), time.time()
        totals = None
        if ticket["side"] == "BUY" and (policy(self.j) == "hold-buys" or wallet_limits_configured(self.j)):
            account = self.venue.request("GET", "account", signed=True)
            require_spot_trading(account)
            uid, wallet, totals = parse_balances(account)
        else:
            uid, wallet = self.account()
        if uid != ticket["uid"]:
            raise Fault("Account identity changed. Use the original account.")
        return AccountSample(started, started_at, marker, uid, wallet, totals)

    def _reserve(self, oid, market, account=None):
        from account_audit import compare, policy
        from risk import check, wallet_limits_configured

        t = self._submission_ticket(oid)
        if account is None:
            if self.j.mode != "paper":
                raise Fault("Exchange submission requires a fresh account sample.")
            uid, wallet = self.account()
            holdings = None
        else:
            if account.last_reserved != self.j.config("last_reserved"):
                raise Fault("Another order was reserved during preflight. Retry submission with fresh balances.")
            self._check_account_age(account)
            uid, wallet, holdings = account.uid, account.free, account.totals
        if uid != t["uid"] or uid != self.j.config("account", uid):
            raise Fault("Account identity changed. Use the original account.")
        if account is not None and t["side"] == "BUY":
            audit_required = policy(self.j) == "hold-buys"
            if holdings is None and (audit_required or wallet_limits_configured(self.j)):
                raise Fault("Wallet risk settings changed during preflight. Retry submission.")
            if audit_required:
                audit = compare(self.j, uid, holdings, started_at=account.started_at)
                if audit is None or audit["state"] != "matched":
                    return t, "Account audit is unresolved. Use account-audit to check balances before buying."
        qty, price = D(t["qty"]), D(t["price"])
        self.funds(wallet, t["symbol"], t["side"], qty, price)
        if self.j.mode == "paper" and t["side"] == "BUY":
            from risk import ticket_strategy
            from strategy_cash import check_buy
            check_buy(self.j, wallet, ticket_strategy(self.j, oid), qty, price)
        book = self._check_market_sample(market, t["symbol"], t["side"], qty, price)
        held = check(self.j, t, wallet, book, account_holdings=holdings,
                     account_started_at=account.started_at if account else None)
        if held:
            return t, held
        now = int(time.time())
        if not 0 <= now - t["created"] <= 60:
            raise Fault("Preview expired. Create a fresh preview.")
        today = now - now % 86400
        usage = sum((D(q)*D(p) for q,p in self.j.db.execute(
            "SELECT qty,price FROM orders WHERE sent>=?", (today,))), D(0))
        if usage + qty*price > limits()[1]:
            raise Fault("UTC daily submitted-notional cap reached.")
        if account is not None:
            self._check_account_age(account)
        if time.monotonic() - market[0] > FRESH_SECONDS:
            raise StaleMarket("Quote became stale before dispatch. Retry submission.")
        self.j.set("account", uid)
        if self.j.mode == "paper":
            result = self.paper_fill(t, book, wallet)
            self.j.db.execute("UPDATE orders SET sent=?,status=?,result=? WHERE id=?",
                              (now, result["status"], json.dumps(result), oid))
            from loss_limits import observe
            observe(self.j, self.j.wallet(), book)
            return t, None
        self.j.set("last_reserved", oid)
        self.j.db.execute("UPDATE orders SET sent=?,status='SENDING' WHERE id=?", (now, oid))
        return t, None

    @staticmethod
    def _check_account_age(sample):
        if time.monotonic() - sample.started > FRESH_SECONDS:
            raise Fault("Account data exceeded the five-second freshness window. Retry submission.")

    def dispatch_error(self, oid, status, detail):
        # A concurrent lookup may already have recorded a confirmed exchange state.
        with self.j.lock():
            self.j.db.execute("UPDATE orders SET status=?,result=? WHERE id=? AND status='SENDING'",
                              (status, detail, oid))

    def record(self, t, result):
        executed, quote = validate_receipt(t, result)
        if t["status"] in VENUE_ACTIVE:
            previous = json.loads(t["result"])
            if (result["orderId"] != previous["orderId"] or executed < D(previous["executedQty"])
                    or quote < D(previous["cummulativeQuoteQty"])):
                raise Fault("Exchange receipt conflicts with previously confirmed execution.")
        self.j.db.execute("UPDATE orders SET status=?,result=? WHERE id=?",
                          (result["status"], json.dumps(result), t["id"]))

    def status(self, oid):
        t = self.j.row(oid)
        if self.j.mode == "paper" or t["status"] not in ACTIVE:
            return t
        uid = self.venue.identity()
        if uid != t["uid"] or uid != self.j.config("account", uid):
            raise Fault("Use the original account to query this order.")
        response = self.venue.lookup(t)
        with self.j.lock():
            current = self.j.row(oid)
            if (current["status"], current["result"]) == (t["status"], t["result"]):
                self.record(current, response)
            return self.j.row(oid)

    def paper_fill(self, t, book, wallet):
        from liquidity import walk, estimate, reserve_paper_depth
        buying = t["side"] == "BUY"
        model = self.j.db.execute("SELECT liquidity FROM ticket_models WHERE ticket=?",(t["id"],)).fetchone()
        if model and model["liquidity"] == "depth":
            result = estimate(self.j,t["symbol"],t["side"],t["qty"],t["price"],paper_inventory=True)
            reserve_paper_depth(self.j,result)
        else:
            result = walk(t["side"],t["qty"],t["price"],
                          [(book["askPrice" if buying else "bidPrice"],book["askQty" if buying else "bidQty"])])
            result.update(source="REST top of book",simulated=True)
        filled, total, fee = (D(result[k]) for k in ("executedQty","cummulativeQuoteQty","commissionUSDT"))
        base = SYMBOLS[t["symbol"]]
        delta = (-total if buying else total) - fee
        from risk import ticket_strategy
        from strategy_cash import add_cash, settle
        balances = {base: D(wallet[base]) + (filled if buying else -filled),
                    "USDT": add_cash(D(wallet["USDT"]), delta)}
        settle(self.j, ticket_strategy(self.j, t["id"]), delta, t["side"], t["id"])
        self.j.db.executemany("UPDATE balances SET free=? WHERE asset=?",
                              [(dec(v), k) for k,v in balances.items()])
        return result
