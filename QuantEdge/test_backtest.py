import csv
import tempfile
import unittest
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from backtest import MINUTE_MS, read_archives, read_bars
from engine import Fault
from quantedge import parser, run


class BacktestTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.directory = Path(folder.name)
        self.base_time = 1735689600000

    def candles(self):
        flat = [("100", "100")] * 20
        return flat + [("100","110"),("125","90"),("80","80")]

    def csv(self, candles=None):
        path = self.directory / "candles.csv"
        with path.open("w", newline="") as file:
            writer = csv.writer(file)
            writer.writerow(["open_time_ms","open","high","low","close"])
            for i, (opening, close) in enumerate(candles or self.candles()):
                writer.writerow([self.base_time+i*MINUTE_MS, opening,
                                 max(opening,close,key=D), min(opening,close,key=D),close])
        return path

    def run_backtest(self, path, *args):
        return run(parser().parse_args(["backtest","BTCUSDT","--csv",str(path),*args]))

    def test_next_open_fees_slippage_and_accounting(self):
        path = self.csv()
        report = self.run_backtest(path,"--strategy","breakout","--fee-bps","100",
                                   "--slippage-bps","100","--curve")
        strategy, = report["results"]
        buy, sell = strategy["fills"]
        self.assertEqual(buy["signal_open_time_ms"], self.base_time+20*MINUTE_MS)
        self.assertEqual(buy["fill_open_time_ms"], self.base_time+21*MINUTE_MS)
        self.assertEqual(D(buy["price"]), D("126.25"))
        self.assertEqual(D(buy["commission"]), D("0.10"))
        self.assertEqual(D(sell["price"]), D("79.20"))
        self.assertEqual(strategy["closed_trades"],1)
        self.assertEqual(strategy["winning_trades"],0)
        self.assertEqual(D(strategy["open_base_quantity"]), 0)
        self.assertEqual(D(strategy["unrealized_PnL_USDT"]), 0)
        self.assertAlmostEqual(D(strategy["ending_equity_USDT"])-100,
                               D(strategy["realized_PnL_USDT"]), places=20)
        self.assertEqual(len(strategy["equity_curve"]),2)
        self.assertEqual(D(strategy["max_close_drawdown_pct"]),
                         100-D(strategy["ending_equity_USDT"]))

    def test_evaluation_start_uses_earlier_bars_only_as_signal_history(self):
        path = self.csv()
        final_bar = self.base_time+22*MINUTE_MS
        report = self.run_backtest(path, "--strategy", "breakout", "--start-ms", str(final_bar))
        strategy, = report["results"]
        self.assertEqual(report["pre_evaluation_bars"],22)
        self.assertEqual(report["evaluated_bars"],1)
        self.assertEqual(strategy["fills"],[])
        self.assertEqual(D(strategy["ending_equity_USDT"]),100)
        with self.assertRaisesRegex(Fault,"21 warm-up"):
            self.run_backtest(path, "--start-ms",str(final_bar+1))

    def test_final_position_is_marked_and_future_close_does_not_change_open_fill(self):
        candles = self.candles()[:-1]
        path = self.csv(candles)
        first = self.run_backtest(path,"--strategy","breakout")["results"][0]
        candles[-1] = ("125","135")
        second = self.run_backtest(self.csv(candles),"--strategy","breakout")["results"][0]
        self.assertEqual(first["fills"],second["fills"])
        self.assertEqual(first["closed_trades"],0)
        self.assertGreater(D(first["open_base_quantity"]),0)
        self.assertLess(D(first["ending_equity_USDT"]), D(second["ending_equity_USDT"]))

    def test_bad_csv_rejected_without_repairing_data(self):
        header = "open_time_ms,open,high,low,close\n"
        path = self.directory/"bad.csv"
        for rows in ("0,100,90,99,100\n","0,100,100,100,NaN\n",
                     "0,100,100,100,100\n0,100,100,100,100\n",
                     "0,100,100,100,100\n120000,100,100,100,100\n",
                     "0,100,100,100,100,extra\n"):
            with self.subTest(rows=rows):
                path.write_text(header+rows)
                with self.assertRaisesRegex(Fault,"CSV line"):
                    read_bars(path)
        with patch("backtest.time.time_ns", return_value=(self.base_time+22*MINUTE_MS)*1_000_000):
            with self.assertRaisesRegex(Fault,"has not closed"):
                self.run_backtest(self.csv())

    def archive(self, name, opening, units, close_offset=0):
        path = self.directory / name
        closing = opening + MINUTE_MS * units - 1 + close_offset
        row = f"{opening},100,101,99,100,0,{closing},0,0,0,0,0\n"
        with ZipFile(path,"w") as archive:
            archive.writestr(path.stem+".csv",row)
        return path

    def test_archive_timestamp_units_and_cross_file_alignment(self):
        a = self.archive("BTCUSDT-1m-2024-12-31.zip",self.base_time-MINUTE_MS,1)
        b = self.archive("BTCUSDT-1m-2025-01-01.zip",self.base_time*1000,1000)
        self.assertEqual([bar.time for bar in read_archives([a,b],"BTCUSDT")],
                         [self.base_time-MINUTE_MS,self.base_time])
        with self.assertRaisesRegex(Fault,"consecutive"):
            read_archives([b,a],"BTCUSDT")
        with self.assertRaisesRegex(Fault,"ETHUSDT"):
            read_archives([a,b],"ETHUSDT")
        b = self.archive(b.name,self.base_time*1000,1000,close_offset=-1)
        with self.assertRaisesRegex(Fault,"closed one-minute kline"):
            read_archives([a,b],"BTCUSDT")

    def test_multi_strategy_fixture_never_opens_journal_or_transport(self):
        args = parser().parse_args(["--mode","live","backtest","ETHUSDT","--fixture",
                                    "--capital","5","--budget","10","--fee-bps","10"])
        with patch("quantedge.Journal", side_effect=AssertionError), patch("quantedge.Binance",side_effect=AssertionError):
            report = run(args)
        self.assertEqual(report["source"],"synthetic fixture")
        self.assertEqual([s["strategy"] for s in report["results"]],["breakout","reversion"])
        self.assertTrue(all(D(s["cash_USDT"]) >= 0 for s in report["results"]))
        self.assertTrue(all("equity_curve" not in s for s in report["results"]))


if __name__ == "__main__":
    unittest.main()
