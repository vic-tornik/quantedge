"""Offline, next-open simulation of the existing Spot signals."""
import csv
import io
import re
import time
from collections import deque
from dataclasses import dataclass
from decimal import Decimal as D
from pathlib import Path
from zipfile import BadZipFile, ZipFile

from engine import SYMBOLS, Fault, amount, dec
from portfolio import calculate
from signals import STRATEGIES, decision, fixture

MINUTE_MS = 60_000
WARMUP_BARS = 21
MAX_BARS = 525_600
REQUIRED = {"open_time_ms", "open", "high", "low", "close"}


@dataclass(frozen=True)
class Bar:
    time: int
    opening: D
    close: D


def append_bar(bars, ts, prices):
    if ts % MINUTE_MS or (bars and ts != bars[-1].time + MINUTE_MS):
        raise Fault("Candles must be aligned, unique and consecutive one-minute bars.")
    opening, high, low, close = (amount(value) for value in prices)
    if low > min(opening, close) or high < max(opening, close):
        raise Fault("Open and close must be within the candle's low and high.")
    if len(bars) >= MAX_BARS:
        raise Fault(f"Use at most {MAX_BARS} candles per backtest.")
    bars.append(Bar(ts, opening, close))


def read_bars(path):
    """Read a complete one-minute OHLC series with UTC open times."""
    bars = []
    try:
        with open(path, encoding="utf-8-sig", newline="") as source:
            reader = csv.DictReader(source, strict=True)
            header = reader.fieldnames or []
            if not REQUIRED.issubset(header) or len(set(header)) != len(header):
                raise Fault("CSV requires unique columns open_time_ms, open, high, low and close.")
            for row in reader:
                try:
                    if None in row or any(value is None for value in row.values()):
                        raise Fault("CSV row does not match the header.")
                    raw_time = row["open_time_ms"]
                    if not re.fullmatch(r"[0-9]{1,13}", raw_time):
                        raise Fault("Use a UTC millisecond open timestamp.")
                    append_bar(bars, int(raw_time), (row[key] for key in ("open", "high", "low", "close")))
                except Fault as error:
                    raise Fault(f"CSV line {reader.line_num}: {error}") from None
    except (UnicodeError, csv.Error) as error:
        raise Fault(f"Could not read candle CSV: {error}") from None
    return bars


def read_archives(paths, symbol):
    """Read official daily/monthly Spot archives in ascending order."""
    bars = []
    for path in map(Path, paths):
        if not re.fullmatch(rf"{symbol}-1m-[0-9]{{4}}-[0-9]{{2}}(?:-[0-9]{{2}})?\.zip", path.name):
            raise Fault(f"{path.name}: expected a {symbol} one-minute Spot archive with its original name.")
        count = len(bars)
        try:
            with ZipFile(path) as archive:
                members = archive.infolist()
                if (len(members) != 1 or members[0].filename != path.stem + ".csv"
                        or members[0].file_size > 16 * 1024 * 1024):
                    raise Fault("Expected one matching CSV member up to 16 MiB.")
                with archive.open(members[0]) as member, io.TextIOWrapper(member, encoding="ascii", newline="") as file:
                    reader = csv.reader(file, strict=True)
                    for row in reader:
                        try:
                            if len(row) != 12 or not all(re.fullmatch(r"[0-9]{1,16}", row[i]) for i in (0, 6)):
                                raise Fault("Expected a 12-column Spot candle with numeric timestamps.")
                            opening, closing = int(row[0]), int(row[6])
                            units = 1000 if closing - opening == MINUTE_MS * 1000 - 1 else 1
                            if opening % units or closing - opening != MINUTE_MS * units - 1:
                                raise Fault("Expected a closed one-minute kline in milliseconds or microseconds.")
                            append_bar(bars, opening // units, row[1:5])
                        except Fault as error:
                            raise Fault(f"Line {reader.line_num}: {error}") from None
                if len(bars) == count:
                    raise Fault("Archive contains no candles.")
        except (Fault, BadZipFile, UnicodeError, csv.Error, RuntimeError, NotImplementedError) as error:
            raise Fault(f"{path.name}: {error}") from None
    return bars


def rate(value):
    if re.fullmatch(r"0{1,12}(\.0{1,12})?", str(value)):
        return D(0)
    parsed = amount(value)
    if parsed >= 10_000:
        raise Fault("Fees and slippage must each be under 10,000 basis points.")
    return parsed / 10_000


def purchase(cash, budget, price, fee_rate):
    quote = min(budget, cash / (1 + fee_rate))
    fee = quote * fee_rate
    if quote + fee > cash:
        quote = quote.next_minus()
        fee = quote * fee_rate
    return quote / price, quote, fee


def simulate(bars, start, symbol, strategy, capital, budget, fee_rate, slippage, include_curve):
    asset = SYMBOLS[symbol]
    window = deque(maxlen=WARMUP_BARS)
    window.extend(bar.close for bar in bars[max(0, start-WARMUP_BARS):start])
    signal = decision(list(window), strategy)
    signal_time = bars[start-1].time if start else None
    cash = peak = capital
    position = worst_drawdown = slippage_cost = D(0)
    fills = []
    curve = []
    round_trips = wins = 0
    for index in range(start, len(bars)):
        bar = bars[index]
        side = signal
        if side == "BUY" and position == 0 and cash > 0:
            price = bar.opening * (1 + slippage)
            position, quote, fee = purchase(cash, budget, price, fee_rate)
            quantity = position
            entry_cost = quote + fee
            cash -= entry_cost
        elif side == "SELL" and position > 0:
            price = bar.opening * (1 - slippage)
            quantity = position
            quote = quantity * price
            fee = quote * fee_rate
            cash += quote - fee
            position = D(0)
            round_trips += 1
            wins += quote - fee > entry_cost
        else:
            side = None
        if side is not None:
            adverse_cost = abs(price - bar.opening) * quantity
            slippage_cost += adverse_cost
            fills.append({
                "symbol": symbol, "side": side, "signal_open_time_ms": signal_time,
                "fill_open_time_ms": bar.time, "price": dec(price), "qty": dec(quantity),
                "quote_qty": dec(quote), "commission": dec(fee), "commission_asset": "USDT",
                "slippage_USDT": dec(adverse_cost),
            })
        equity = cash + position * bar.close
        peak = max(peak, equity)
        worst_drawdown = max(worst_drawdown, (peak - equity) * 100 / peak)
        if include_curve:
            curve.append({"open_time_ms": bar.time, "close_equity_USDT": dec(equity)})
        window.append(bar.close)
        signal = decision(list(window), strategy)
        signal_time = bar.time

    ledger = calculate(fills, {"USDT": cash, asset: position}, {asset: bars[-1].close})
    marked = D(ledger["equity_USDT"])
    result = {
        "strategy": strategy, "ending_equity_USDT": dec(marked), "cash_USDT": dec(cash),
        "open_base_quantity": dec(position), "net_return_pct": dec((marked / capital - 1) * 100),
        "max_close_drawdown_pct": dec(worst_drawdown),
        "realized_PnL_USDT": ledger["realized_USDT"], "unrealized_PnL_USDT": ledger["unrealized_USDT"],
        "fees_USDT": ledger["fees"].get("USDT", "0"),
        "slippage_cost_USDT": dec(slippage_cost),
        "closed_trades": round_trips, "winning_trades": wins,
        "win_rate_pct": dec(D(wins) * 100 / round_trips) if round_trips else None,
        "fills": fills,
    }
    if include_curve:
        result["equity_curve"] = curve
    return result


def run(args):
    if args.csv:
        bars, source = read_bars(args.csv), "historical CSV"
    elif args.binance_zip:
        bars, source = read_archives(args.binance_zip, args.symbol), "Binance Spot archives"
    else:
        bars, source = [Bar(*bar) for bar in fixture()], "synthetic fixture"
    if len(bars) <= WARMUP_BARS:
        raise Fault(f"Backtesting requires at least {WARMUP_BARS + 1} candles.")
    if bars[-1].time + MINUTE_MS > time.time_ns() // 1_000_000:
        raise Fault("The last candle has not closed.")
    start = WARMUP_BARS
    if args.start_ms is not None:
        index, remainder = divmod(args.start_ms - bars[0].time, MINUTE_MS)
        if remainder or not WARMUP_BARS <= index < len(bars):
            raise Fault("Evaluation start must match an input candle and follow at least 21 warm-up candles.")
        start = index
    capital, budget = amount(args.capital), amount(args.budget)
    fee_rate, slippage = rate(args.fee_bps), rate(args.slippage_bps)
    selected = STRATEGIES if args.strategy == "both" else (args.strategy,)
    hold_price = bars[start].opening * (1 + slippage)
    hold_qty, hold_quote, hold_fee = purchase(capital, capital, hold_price, fee_rate)
    hold_equity = capital - (hold_quote + hold_fee) + hold_qty * bars[-1].close
    return {
        "source": source,
        "symbol": args.symbol, "candle_interval_ms": MINUTE_MS,
        "first_candle_open_time_ms": bars[0].time, "evaluation_start_ms": bars[start].time,
        "last_candle_open_time_ms": bars[-1].time, "pre_evaluation_bars": start,
        "evaluated_bars": len(bars)-start, "initial_USDT": dec(capital),
        "entry_budget_USDT_before_fee": dec(budget),
        "fee_bps": dec(fee_rate * 10_000), "slippage_bps": dec(slippage * 10_000),
        "buy_and_hold": {"ending_equity_USDT": dec(hold_equity),
                         "net_return_pct": dec((hold_equity / capital - 1) * 100)},
        "results": [simulate(bars, start, args.symbol, strategy, capital, budget,
                             fee_rate, slippage, args.curve) for strategy in selected],
    }
