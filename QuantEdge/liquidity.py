"""Hypothetical IOC fills from the currently published depth levels."""
from decimal import Decimal as D

from depth import depth_view
from engine import FEE, SYMBOLS, Fault, amount, dec


def walk(side, quantity, limit_price, levels):
    if side not in ("BUY","SELL"):
        raise Fault("Choose BUY or SELL.")
    qty, limit = amount(quantity), amount(limit_price)
    remaining, total = qty, D(0)
    fills = []
    parsed = [(D(p),D(q)) for p,q in levels]
    if any(not p.is_finite() or not q.is_finite() or p <= 0 or q < 0 for p,q in parsed):
        raise Fault("Invalid liquidity levels.")
    parsed.sort(reverse=side == "SELL")
    if len({p for p,q in parsed}) != len(parsed):
        raise Fault("Duplicate liquidity price level.")
    best = parsed[0][0] if parsed else None
    for price, available in parsed:
        if remaining == 0 or (side == "BUY" and price > limit) or (side == "SELL" and price < limit):
            break
        filled = min(remaining,available)
        if not filled:
            continue
        quote = filled * price
        fills.append({"price":dec(price),"qty":dec(filled),
                      "commission":dec(quote*FEE),"commissionAsset":"USDT"})
        remaining -= filled
        total += quote
    executed = qty-remaining
    average = total/executed if executed else None
    slippage = None
    if average is not None and best is not None:
        slippage = ((average/best-1) if side == "BUY" else (1-average/best))*10000
    return {"status":"FILLED" if not remaining else "EXPIRED", "executedQty":dec(executed),
            "unfilledQty":dec(remaining), "cummulativeQuoteQty":dec(total),
            "commissionUSDT":dec(total*FEE),
            "average_price":dec(average) if average is not None else None,
            "slippage_bps":dec(slippage) if slippage is not None else None,
            "fills":fills}


def estimate(journal, symbol, side, quantity, price, paper_inventory=False):
    if symbol not in SYMBOLS or side not in ("BUY","SELL"):
        raise Fault("Choose a supported market and BUY or SELL.")
    view = next(item for item in depth_view(journal) if item["symbol"] == symbol)
    if not view["fresh"] or view["age_seconds"] > 2:
        raise Fault("Depth is unavailable or older than two seconds. Start the collector and retry.")
    book = view["book"]
    levels = book["asks" if side == "BUY" else "bids"]
    if paper_inventory:
        used = {D(row["price"]):D(row["qty"]) for row in journal.db.execute(
            "SELECT price,qty FROM paper_depth_usage WHERE symbol=? AND update_id=? AND side=?",
            (symbol,str(book["lastUpdateId"]),side))}
        levels = [(p,dec(max(D(q)-used.get(D(p),D(0)),D(0)))) for p,q in levels]
    result = walk(side,quantity,price,levels)
    result.update(symbol=symbol, side=side, source="recorded depth",
                  depth_update_id=str(book["lastUpdateId"]), depth_age_seconds=view["age_seconds"],
                  simulated=True, available_levels=len(levels))
    return result


def reserve_paper_depth(journal, result):
    # Called under the order submission transaction, alongside wallet and order writes.
    for fill in result["fills"]:
        key = (result["symbol"],result["depth_update_id"],result["side"],dec(D(fill["price"]).normalize()))
        row = journal.db.execute("SELECT qty FROM paper_depth_usage WHERE symbol=? AND update_id=? AND side=? AND price=?",key).fetchone()
        quantity = D(row["qty"]) if row else D(0)
        journal.db.execute("INSERT OR REPLACE INTO paper_depth_usage VALUES(?,?,?,?,?)",
                           (*key,dec(quantity+D(fill["qty"]))))
