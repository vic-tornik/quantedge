import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import Mock, patch

from dashboard import page
from engine import Desk, Fault, Journal
from quantedge import parser, run
from strategy_runner import configure, evaluate, events, poll
from test_quantedge import Venue


def breakout_bars():
    return [(i*60000, D(100), D(100 if i < 20 else 101)) for i in range(21)]


class StrategyRunnerTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = directory.name
        self.journal = Journal("paper", self.directory)
        self.addCleanup(self.journal.db.close)
        self.venue = Venue()
        self.desk = Desk(self.journal, self.venue)
        self.bars = breakout_bars()
        self.settings = configure(self.journal, "BTCUSDT", "breakout", enabled=1)
        env = patch.dict(os.environ, QE_ORDER_CAP="10", QE_DAILY_CAP="30", QE_STATE_DIR=self.directory)
        env.start()
        self.addCleanup(env.stop)

    def market(self):
        return time.monotonic(), *self.venue.market("BTCUSDT")

    def test_competing_runners_and_restart_deduplicate(self):
        barrier = threading.Barrier(2)
        def contender(_):
            journal = Journal("paper", self.directory)
            with closing(journal.db):
                barrier.wait(5)
                return evaluate(Desk(journal, self.venue), self.settings, self.bars, self.market(), True)
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(contender, range(2)))
        self.assertCountEqual([result["outcome"] for result in results], ["FILLED","ALREADY_EVALUATED"])
        journal = Journal("paper", self.directory)
        with closing(journal.db):
            result = evaluate(Desk(journal,self.venue), self.settings, self.bars, None, True)
            self.assertTrue(result["already_evaluated"])
            signal, = events(journal)
            self.assertEqual(journal.row(signal["ticket"])["status"],"FILLED")
            self.assertEqual(len(journal.history()),1)
        self.assertEqual(D(self.journal.wallet()["USDT"]), D("91.992"))

    def test_process_death_rolls_back_balance_receipt_and_signal(self):
        from strategy_cash import history, report, transfer
        transfer(self.journal, "breakout", "FUND", "10")
        script = """
import os
import time
from engine import Desk, Journal
from strategy_runner import evaluate, profile
from test_strategy_runner import breakout_bars
from test_quantedge import Venue

journal = Journal("paper", os.environ["QE_STATE_DIR"])
venue = Venue()
desk = Desk(journal, venue)
fill = desk.paper_fill
def interrupt(*args):
    fill(*args)
    os._exit(71)
desk.paper_fill = interrupt
market = time.monotonic(), *venue.market("BTCUSDT")
evaluate(desk, profile(journal, "BTCUSDT", "breakout"), breakout_bars(), market, True)
"""
        child = subprocess.run([sys.executable, "-c", script], cwd=Path(__file__).parent,
                               capture_output=True, timeout=10)
        self.assertEqual(child.returncode, 71, child.stderr.decode())
        self.assertEqual(self.journal.wallet()["USDT"], "100")
        self.assertEqual(report(self.journal)["allocations_USDT"], {"breakout":"10"})
        self.assertEqual([row["kind"] for row in history(self.journal,10)],["FUND"])
        self.assertEqual(events(self.journal), [])
        self.assertEqual(self.journal.history(), [])
        result = evaluate(self.desk, self.settings, self.bars, self.market(), True)
        self.assertEqual(result["outcome"], "FILLED")

    def test_buy_is_sized_to_dedicated_cash_including_fee(self):
        from strategy_cash import report, transfer
        transfer(self.journal,"breakout","FUND","6.005")
        result = evaluate(self.desk,self.settings,self.bars,self.market(),True)
        self.assertEqual(result["outcome"],"FILLED")
        self.assertEqual(D(result["order"]["qty"]),D("0.059"))
        self.assertEqual(D(report(self.journal)["allocations_USDT"]["breakout"]),D("0.0991"))

    def test_existing_checkpoint_blocks_old_bars(self):
        self.journal.set("evaluated:BTCUSDT:breakout", str(self.bars[-1][0]+60000))
        result = evaluate(self.desk, self.settings, self.bars, None, True)
        self.assertTrue(result["already_evaluated"])
        self.assertEqual(self.journal.history(), [])

    def test_disabled_and_risk_blocked_decisions(self):
        configure(self.journal, "BTCUSDT", "breakout", enabled=0)
        self.assertEqual(evaluate(self.desk,self.settings,self.bars,None,True)["outcome"],"DISABLED")
        self.assertEqual(events(self.journal),[])
        configure(self.journal, "BTCUSDT", "breakout", enabled=1)
        self.journal.set("paused","1")
        result = evaluate(self.desk,self.settings,self.bars,self.market(),True)
        self.assertEqual(result["outcome"],"BLOCKED")
        self.assertEqual(events(self.journal)[0]["detail"],"Submissions paused.")
        self.assertEqual(self.journal.history(),[])
        self.assertIn("Recent signal decisions",page(self.journal))

    def test_loss_trigger_is_saved_when_strategy_order_is_rejected(self):
        from risk import configure as risk_configure
        from loss_limits import observe, status
        risk_configure(self.journal, daily_loss="1")
        with self.journal.lock():
            observe(self.journal, self.journal.wallet())
            self.journal.db.execute("UPDATE balances SET free='98' WHERE asset='USDT'")
        result = evaluate(self.desk,self.settings,self.bars,self.market(),True)
        self.assertEqual(result["outcome"],"BLOCKED")
        self.assertEqual(result["order"]["status"],"REJECTED")
        self.assertIsNone(result["order"]["sent"])
        self.assertTrue(status(self.journal)["buy_hold"])

    def test_market_failure_leaves_candle_retryable(self):
        self.venue.market = Mock(side_effect=Fault("Timeout"))
        report = Mock()
        with patch("strategy_runner.candles", return_value=self.bars):
            poll(self.desk, report)
            self.assertEqual(report.call_args.args[0]["outcome"],"MARKET_UNAVAILABLE")
            self.assertEqual(events(self.journal),[])
            self.venue.market.side_effect = Venue().market
            poll(self.desk, report)
            self.assertEqual(report.call_args.args[0]["outcome"],"FILLED")

    def test_stale_market_is_retryable(self):
        _, info, book = self.market()
        with self.assertRaisesRegex(Fault,"freshness"):
            evaluate(self.desk,self.settings,self.bars,(time.monotonic()-6,info,book),True)
        self.assertEqual(events(self.journal),[])

    def test_cli_saved_profile_and_paper_only_guard(self):
        cli = parser()
        run(cli.parse_args(["strategy-config","BTCUSDT","breakout","--budget","7","--enable"]))
        with patch("quantedge.Binance", return_value=self.venue), patch(
                "strategy_runner.candles", return_value=self.bars), patch("quantedge.show"):
            run(cli.parse_args(["strategy-run"]))
        entry, = run(cli.parse_args(["strategy-history"]))
        self.assertEqual(entry["budget"], "7")
        self.assertEqual(D(self.journal.row(entry["ticket"])["qty"]),D("0.07"))
        with self.assertRaisesRegex(Fault,"paper mode"):
            run(cli.parse_args(["--mode","testnet","strategy-run"]))


if __name__ == "__main__":
    unittest.main()
