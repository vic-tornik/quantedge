"""USDT allocations within the simulated paper wallet."""
import time
from decimal import Decimal as D, localcontext

from engine import FEE, Fault, amount, dec


def require_paper(journal):
    if journal.mode != "paper":
        raise Fault("Strategy cash allocations are available in paper mode.")


def balances(journal):
    return dict(journal.db.execute("SELECT strategy,free FROM strategy_cash ORDER BY strategy"))


def available(total, allocations, strategy):
    with localcontext(prec=64):
        reserved = sum((D(value) for value in allocations.values()), D(0))
        if reserved > total:
            raise Fault("Paper cash allocations exceed the wallet balance. Inspect the journal before trading.")
        return D(allocations[strategy]) if strategy in allocations else total - reserved


def check_buy(journal, wallet, strategy, qty, price):
    allocations = balances(journal)
    if allocations and available(D(wallet["USDT"]), allocations, strategy) < qty * price * (1 + FEE):
        pool = f"{strategy} allocation" if strategy in allocations else "unallocated paper cash"
        raise Fault(f"Insufficient USDT in {pool}, including estimated commission.")


def report(journal):
    require_paper(journal)
    # One read statement captures wallet cash and dedicated allocations together.
    rows = journal.db.execute("""
        SELECT NULL,free FROM balances WHERE asset='USDT'
        UNION ALL SELECT strategy,free FROM strategy_cash ORDER BY 1
    """).fetchall()
    values = dict(rows)
    wallet = D(values.pop(None))
    return {"wallet_USDT": dec(wallet), "unallocated_USDT": dec(available(wallet, values, "manual")),
            "allocations_USDT": values}


def add_cash(before, change):
    with localcontext(prec=64):
        return before + change


def _post(journal, strategy, before, change, kind, ticket=None):
    if not journal.db.in_transaction:
        raise Fault("Cash postings require a journal transaction.")
    after = add_cash(before, change)
    if after < 0:
        raise Fault("Strategy cash would become negative.")
    journal.db.execute("""INSERT INTO strategy_cash VALUES(?,?)
        ON CONFLICT(strategy) DO UPDATE SET free=excluded.free""", (strategy, dec(after)))
    journal.db.execute("""INSERT INTO strategy_cash_entries(strategy,kind,delta,free_after,ticket,created)
        VALUES(?,?,?,?,?,?)""", (strategy, kind, dec(change), dec(after), ticket, time.time()))


def transfer(journal, strategy, kind, quantity):
    require_paper(journal)
    from risk import strategy_name
    strategy_name(strategy)
    if strategy == "manual":
        raise Fault("Manual orders draw from unallocated cash. Choose a named strategy.")
    if kind not in ("FUND", "RELEASE"):
        raise Fault("Choose FUND or RELEASE.")
    release_all = kind == "RELEASE" and quantity == "all"
    quantity = None if release_all else amount(quantity)
    with journal.lock():
        allocations = balances(journal)
        pool = available(D(journal.wallet()["USDT"]), allocations, "manual")
        before = D(allocations.get(strategy, "0"))
        if release_all:
            if not before:
                raise Fault("No allocated cash to release.")
            quantity = before
        room = pool if kind == "FUND" else before
        if quantity > room:
            raise Fault("Insufficient cash in the source pool.")
        _post(journal, strategy, before, quantity if kind == "FUND" else quantity.copy_negate(), kind)
        return report(journal)


def settle(journal, strategy, delta, side, ticket):
    if not delta:
        return
    cash = journal.db.execute("SELECT free FROM strategy_cash WHERE strategy=?", (strategy,)).fetchone()
    if cash is not None:
        _post(journal, strategy, D(cash["free"]), delta, side, ticket)


def history(journal, limit):
    require_paper(journal)
    if not 1 <= limit <= 100:
        raise Fault("Choose a cash history limit between 1 and 100.")
    return [dict(row) for row in journal.db.execute(
        "SELECT * FROM strategy_cash_entries ORDER BY id DESC LIMIT ?", (limit,))]
