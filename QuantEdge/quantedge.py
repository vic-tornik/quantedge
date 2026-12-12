"""QuantEdge local trading terminal. Run python quantedge.py --help."""
import argparse
import asyncio
import json
import os
import sqlite3
import sys
import time
from dashboard import serve

from engine import Desk, Fault, Journal, SYMBOLS, amount, dec
from exchange import Binance
from signals import STRATEGIES, candles, decision, fixture, replay
from verification import verify
from foundation import sync_fills, snapshot, export_postgres, health_view, market_view
from depth import depth_view
from liquidity import estimate
from risk import configure, strategy_report
import loss_limits
import strategy_runner
import strategy_cash
import account_audit


def parser():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--mode", choices=("paper", "testnet", "live"), default="paper")
    cmd = p.add_subparsers(dest="action", required=True)
    cmd.add_parser("strategies",help="show recorded-fill positions and P&L per strategy")
    baseline = cmd.add_parser("account-baseline", help="capture signed exchange balances for reconciliation")
    baseline.add_argument("--replace", action="store_true", help="create a new baseline after investigating drift")
    baseline.add_argument("--note", help="reason for capturing a new baseline")
    cmd.add_parser("account-audit", help="reconcile signed exchange balances against recorded fills")
    cmd.add_parser("account-audit-status", help="show the saved account reconciliation result")
    audit_policy = cmd.add_parser("account-audit-policy", help="set the exchange audit policy")
    audit_policy.add_argument("policy", choices=("report-only","hold-buys"))
    cmd.add_parser("reconcile", help="query outstanding tickets and show remaining recovery holds")
    cmd.add_parser("risk",help="show configured exposure caps")
    cmd.add_parser("risk-status", help="show loss limits, last equity observation and buy holds")
    caps_cmd=cmd.add_parser("risk-config",help="persist wallet risk limits for this mode")
    caps_cmd.add_argument("--total-cap")
    caps_cmd.add_argument("--asset-cap")
    caps_cmd.add_argument("--strategy-cap")
    caps_cmd.add_argument("--daily-loss", help="sampled drawdown from the first UTC daily equity value, in USDT")
    caps_cmd.add_argument("--drawdown-pct", help="sampled drawdown from peak equity, in percent")
    clear_cmd = cmd.add_parser("risk-clear",help="remove optional exposure caps for this mode")
    clear_cmd.add_argument("--loss-controls", action="store_true", help="clear loss controls and their history")
    cmd.add_parser("risk-reset-drawdown", help="clear the drawdown hold and start a new equity peak")
    collect_cmd = cmd.add_parser("collect", help="collect WebSocket quotes and portfolio snapshots")
    collect_cmd.add_argument("--stale-seconds", type=int, default=10)
    cmd.add_parser("portfolio", help="reconcile recorded fills and snapshot portfolio using fresh collected quotes")
    cmd.add_parser("health", help="show collector, persistence and market freshness status")
    cmd.add_parser("depth", help="show synchronized top-20 depth for collected markets")
    estimate_cmd = cmd.add_parser("estimate",help="estimate hypothetical fills from fresh recorded depth")
    estimate_cmd.add_argument("symbol",choices=SYMBOLS)
    estimate_cmd.add_argument("side",choices=("BUY","SELL"))
    estimate_cmd.add_argument("quantity")
    estimate_cmd.add_argument("price",help="maximum buy or minimum sell price in USDT")
    backup = cmd.add_parser("journal-backup", help="write a consistent SQLite backup")
    backup.add_argument("destination")
    verify_backup = cmd.add_parser("journal-verify-backup", help="check the backup mode and SQLite integrity")
    verify_backup.add_argument("backup")
    restore = cmd.add_parser("journal-restore", help="restore a backup to a new paused state directory")
    restore.add_argument("backup")
    restore.add_argument("destination")
    prune = cmd.add_parser("prune-market", help="verify a batch of unchanged market rows against PostgreSQL")
    prune.add_argument("--keep-days", type=int, default=7)
    prune.add_argument("--batch", type=int, default=1000)
    prune.add_argument("--apply", action="store_true", help="remove the verified batch from the local journal")
    cmd.add_parser("export-postgres", help="export durable events and journal data to QE_POSTGRES_DSN")
    v = cmd.add_parser("verify-testnet", help="check public access, signed validation or a virtual order")
    group = v.add_mutually_exclusive_group()
    group.add_argument("--public-only", action="store_true", help="check market access without credentials")
    group.add_argument("--exercise", action="store_true", help="send one virtual-money IOC buy and query it")
    group.add_argument("--ticket", metavar="ID", help="check an existing ticket directly at Testnet")
    v.add_argument("--symbol", choices=SYMBOLS, default="BTCUSDT")
    v.add_argument("--budget", default="8", help="maximum test USDT before fees for the example ticket")
    cmd.add_parser("balance", help="show available BTC, ETH and USDT")
    cmd.add_parser("orders", help="show the latest 100 local tickets")
    dashboard_cmd = cmd.add_parser("dashboard", help="open a local read-only order monitor")
    dashboard_cmd.add_argument("--port",type=int,default=8765,help="local TCP port; 0 selects an available port")
    for action in ("quote","preview","signal","watch"):
        c = cmd.add_parser(action)
        c.add_argument("symbol", choices=SYMBOLS)
        if action == "preview":
            c.add_argument("--strategy",default="manual",help="strategy attribution tag")
            c.add_argument("--liquidity",choices=("top","depth"),default="top",help="paper fill model")
            c.add_argument("side", choices=("BUY", "SELL"))
            c.add_argument("quantity", help="base asset units")
            c.add_argument("price", help="limit price in USDT per base unit")
        if action in ("signal","watch"):
            c.add_argument("strategy", choices=STRATEGIES)
        if action == "watch":
            c.add_argument("--liquidity",choices=("top","depth"),default="top",help="paper fill model")
            c.add_argument("--cycles", type=int, default=1, help="one evaluation per minute")
            c.add_argument("--budget", default="8", help="USDT per paper entry")
    profile = cmd.add_parser("strategy-config", help="configure a paper strategy for a symbol")
    profile.add_argument("symbol", choices=SYMBOLS)
    profile.add_argument("strategy", choices=STRATEGIES)
    profile.add_argument("--budget", help="maximum USDT notional per strategy order")
    profile.add_argument("--liquidity", choices=("top", "depth"))
    enabled = profile.add_mutually_exclusive_group()
    enabled.add_argument("--enable", dest="enabled", action="store_const", const=1)
    enabled.add_argument("--disable", dest="enabled", action="store_const", const=0)
    cmd.add_parser("strategy-cash", help="show dedicated and unallocated paper USDT")
    for action, help_text in (("strategy-fund", "allocate paper USDT to a named strategy"),
                              ("strategy-release", "return strategy cash to the unallocated pool")):
        transfer = cmd.add_parser(action, help=help_text)
        transfer.add_argument("strategy")
        transfer.add_argument("amount", help="USDT amount" if action == "strategy-fund" else "USDT amount or all")
    cash_history = cmd.add_parser("strategy-cash-history", help="show paper allocation and settlement history")
    cash_history.add_argument("--limit", type=int, default=20)
    cmd.add_parser("strategy-list", help="show saved strategy settings")
    history = cmd.add_parser("strategy-history", help="show completed signal evaluations")
    history.add_argument("--limit", type=int, default=20)
    managed = cmd.add_parser("strategy-run", help="evaluate all enabled paper strategies")
    managed.add_argument("--cycles", type=int, default=1)
    managed.add_argument("--interval", type=int, default=5, help="seconds between polling cycles")
    cmd.add_parser("replay", help="run both strategies on the bundled offline fixture")
    backtest = cmd.add_parser("backtest", help="simulate historical candles offline")
    backtest.add_argument("symbol", choices=SYMBOLS)
    source = backtest.add_mutually_exclusive_group(required=True)
    source.add_argument("--csv", help="local CSV with complete one-minute OHLC candles")
    source.add_argument("--binance-zip", nargs="+", help="local Binance Spot 1m archives in date order")
    source.add_argument("--fixture", action="store_true", help="use the bundled synthetic candles")
    backtest.add_argument("--strategy", choices=(*STRATEGIES, "both"), default="both")
    backtest.add_argument("--capital", default="100", help="starting USDT cash")
    backtest.add_argument("--budget", default="10", help="maximum USDT notional per entry")
    backtest.add_argument("--fee-bps", default="10", help="commission in basis points per fill")
    backtest.add_argument("--slippage-bps", default="5", help="adverse price change in basis points per fill")
    backtest.add_argument("--start-ms", type=int, help="evaluation start candle open in UTC milliseconds")
    backtest.add_argument("--curve", action="store_true", help="include closing equity for each evaluation candle")
    c = cmd.add_parser("submit")
    c.add_argument("id")
    c.add_argument("--confirm-live", metavar="ORDER_ID", help="repeat this exact ticket ID to arm a live order")
    c = cmd.add_parser("status")
    c.add_argument("id")
    cmd.add_parser("pause", help="persistently block new submissions for this mode")
    resume = cmd.add_parser("resume")
    resume.add_argument("--confirm-restored", action="store_true",
                        help="confirm that you reviewed exchange activity since the backup")
    return p


def show(obj):
    print(json.dumps(obj, indent=2), flush=True)


def run_strategies(args, desk, report):
    strategy_runner.paper_only(desk.j)
    if not 1 <= args.cycles <= 1440:
        raise Fault("Choose 1 to 1440 cycles.")
    interval = getattr(args, "interval", 60)
    if not 2 <= interval <= 60:
        raise Fault("Choose a strategy polling interval from 2 to 60 seconds.")
    requested = None
    if args.action == "watch":
        requested = {"symbol": args.symbol, "strategy": args.strategy,
                     "budget": dec(amount(args.budget)), "liquidity": args.liquidity}
    for n in range(args.cycles):
        strategy_runner.poll(desk, report, requested)
        if n + 1 < args.cycles:
            time.sleep(interval)


def run(args):
    if args.action == "verify-testnet" and args.mode != "testnet":
        raise Fault("Use --mode testnet verify-testnet.")
    if args.action == "backtest":
        from backtest import run as run_backtest
        return run_backtest(args)
    if args.action == "replay":
        return [replay(fixture(), strategy) for strategy in STRATEGIES]
    if args.action.startswith("journal-"):
        import journal_maintenance as maintenance
        if args.action == "journal-backup":
            return maintenance.backup(args.mode, os.getenv("QE_STATE_DIR"), args.destination)
        if args.action == "journal-verify-backup":
            return maintenance.verify_backup(args.mode, args.backup)
        if args.action == "journal-restore":
            return maintenance.restore(args.mode, args.backup, args.destination)
    journal = Journal(args.mode, os.getenv("QE_STATE_DIR"))
    venue = Binance(args.mode)
    desk = Desk(journal, venue)
    try:
        if args.action == "strategies":
            return strategy_report(journal)
        if args.action == "account-baseline":
            return account_audit.capture(journal, venue, args.replace, args.note)
        if args.action == "account-audit":
            return account_audit.observe(journal, venue)
        if args.action == "account-audit-status":
            return account_audit.status(journal)
        if args.action == "account-audit-policy":
            return account_audit.set_policy(journal, args.policy)
        if args.action == "reconcile":
            from reconciliation import reconcile
            return reconcile(journal, venue)
        if args.action == "risk":
            return json.loads(journal.config("risk_caps","{}"))
        if args.action == "risk-status":
            return loss_limits.status(journal)
        if args.action == "risk-config":
            return configure(journal,args.total_cap,args.asset_cap,args.strategy_cap,
                             daily_loss=args.daily_loss,drawdown_pct=args.drawdown_pct)
        if args.action == "risk-reset-drawdown":
            loss_limits.reset_drawdown(journal)
            return loss_limits.status(journal)
        if args.action == "risk-clear":
            if args.loss_controls:
                loss_limits.clear(journal)
                return loss_limits.status(journal)
            journal.db.execute("DELETE FROM config WHERE k='risk_caps'")
            return {"exposure_caps":"cleared"}
        if args.action == "estimate":
            return estimate(journal,args.symbol,args.side,args.quantity,args.price)
        if args.action == "depth":
            return depth_view(journal)
        if args.action == "health":
            return {"mode":journal.mode,"components":health_view(journal),"markets":market_view(journal),
                    "submissions_paused":journal.config("paused") == "1",
                    "restore_review_pending":journal.config("restore_review_pending") == "1"}
        if args.action == "collect":
            from collector import collect
            if not 2 <= args.stale_seconds <= 60:
                raise Fault("Choose a stale threshold between 2 and 60 seconds.")
            return asyncio.run(collect(journal,venue,show,args.stale_seconds))
        if args.action == "portfolio":
            sync_fills(journal,venue)
            return snapshot(journal,venue)
        if args.action == "prune-market":
            from journal_maintenance import prune_market
            return prune_market(journal, os.getenv("QE_POSTGRES_DSN"),args.keep_days,args.batch,args.apply)
        if args.action == "export-postgres":
            if not os.getenv("QE_POSTGRES_DSN"):
                raise Fault("Set QE_POSTGRES_DSN to your PostgreSQL connection string.")
            return export_postgres(journal,os.environ["QE_POSTGRES_DSN"])
        if args.action == "verify-testnet":
            return verify(desk, args, show)
        if args.action == "dashboard":
            if not 0 <= args.port <= 65535:
                raise Fault("Choose a dashboard port from 0 to 65535.")
            return serve(journal,args.port)
        if args.action == "balance":
            _, wallet = desk.account()
            return {asset: wallet.get(asset, "0") for asset in ("USDT","BTC","ETH")}
        if args.action == "quote":
            return venue.quote(args.symbol)
        if args.action == "preview":
            return desk.preview(args.symbol, args.side, args.quantity, args.price,args.liquidity,args.strategy)
        if args.action == "submit":
            return desk.submit(args.id, args.confirm_live == args.id)
        if args.action == "status":
            return desk.status(args.id)
        if args.action == "orders":
            return journal.history()
        if args.action == "pause":
            journal.set("paused", "1")
            return {"mode": args.mode, "submissions_paused": True}
        if args.action == "resume":
            from journal_maintenance import resume
            return resume(journal, venue, args.confirm_restored)
        if args.action == "signal":
            bars = candles(venue, args.symbol)
            return {"symbol": args.symbol, "strategy": args.strategy, "bar_open_ms": bars[-1][0],
                    "close": dec(bars[-1][2]), "signal": decision([b[2] for b in bars], args.strategy)}
        if args.action == "strategy-config":
            return strategy_runner.configure(journal, args.symbol, args.strategy,
                                             args.budget, args.liquidity, args.enabled)
        if args.action == "strategy-cash":
            return strategy_cash.report(journal)
        if args.action in ("strategy-fund", "strategy-release"):
            kind = "FUND" if args.action == "strategy-fund" else "RELEASE"
            return strategy_cash.transfer(journal, args.strategy, kind, args.amount)
        if args.action == "strategy-cash-history":
            return strategy_cash.history(journal, args.limit)
        if args.action == "strategy-list":
            return strategy_runner.profiles(journal)
        if args.action == "strategy-history":
            return strategy_runner.events(journal, args.limit)
        if args.action in ("watch", "strategy-run"):
            run_strategies(args, desk, show)
    finally:
        journal.db.close()


if __name__ == "__main__":
    try:
        result = run(parser().parse_args())
        if result is not None:
            show(result)
    except ImportError:
        sys.exit("Install the foundation dependencies with python -m pip install -r requirements.txt")
    except KeyboardInterrupt:
        sys.exit(0)
    except (Fault, sqlite3.Error, OSError, ArithmeticError, KeyError, IndexError, TypeError) as err:
        sys.exit(f"QuantEdge: {err}")
