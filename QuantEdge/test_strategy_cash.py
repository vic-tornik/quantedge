import json
import os
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from decimal import Decimal as D
from unittest.mock import patch

from dashboard import page
from engine import Desk, Fault, Journal
from foundation import ingest_quote, snapshot
from quantedge import parser, run
from risk import strategy_report
from strategy_cash import history, report, transfer
from test_quantedge import Venue


class StrategyCashTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = directory.name
        self.journal = Journal("paper", self.directory)
        self.addCleanup(self.journal.db.close)
        self.venue = Venue()
        self.desk = Desk(self.journal,self.venue)
        env = patch.dict(os.environ, QE_ORDER_CAP="10", QE_DAILY_CAP="30", QE_STATE_DIR=self.directory)
        env.start()
        self.addCleanup(env.stop)

    def order(self, name, side="BUY", quantity="0.08", price=None):
        price = price or ("100" if side == "BUY" else "99.9")
        return self.desk.preview("BTCUSDT",side,quantity,price,strategy=name)["id"]

    def fund(self, strategy, value):
        return transfer(self.journal, strategy, "FUND", value)

    def test_recheck_preview_after_cash_allocation(self):
        old = self.order("manual")
        self.fund("alpha","95")
        with self.assertRaisesRegex(Fault,"unallocated paper cash"):
            self.desk.submit(old)
        with self.assertRaisesRegex(Fault,"unallocated paper cash"):
            self.order("beta")
        self.assertEqual(self.journal.row(old)["status"],"PREVIEW")
        self.assertEqual(self.desk.submit(self.order("alpha"))["status"],"FILLED")
        self.assertEqual(D(report(self.journal)["unallocated_USDT"]),D(5))

    def test_commission_reservation_partial_fill_and_sale(self):
        self.fund("alpha","8")
        with self.assertRaisesRegex(Fault,"commission"):
            self.order("alpha")
        self.fund("alpha","2")
        self.venue.book["askQty"] = "0.06"
        order = self.desk.submit(self.order("alpha"))
        self.assertEqual(order["status"],"EXPIRED")
        self.assertEqual(D(json.loads(order["result"])["executedQty"]),D("0.06"))
        self.assertEqual(D(report(self.journal)["allocations_USDT"]["alpha"]),D("3.994"))
        sale = self.desk.submit(self.order("alpha","SELL","0.06"))
        self.assertEqual(sale["status"],"FILLED")
        self.assertEqual(D(report(self.journal)["allocations_USDT"]["alpha"]),D("9.982006"))
        self.assertEqual(D(report(self.journal)["unallocated_USDT"]),D(90))
        self.assertEqual([row["ticket"] for row in history(self.journal,2)], [sale["id"],order["id"]])

    def test_rounding_exact_release_and_zero_allocation_persist(self):
        self.fund("alpha","8.000000000001")
        self.desk.submit(self.order("alpha",quantity="0.05"))
        transfer(self.journal,"alpha","RELEASE","all")
        reopened = Journal("paper",self.directory)
        with closing(reopened.db):
            funds = report(reopened)
            self.assertEqual(D(funds["allocations_USDT"]["alpha"]),D(0))
            self.assertEqual(D(funds["wallet_USDT"]), D(funds["unallocated_USDT"]))
            with self.assertRaisesRegex(Fault,"alpha allocation"):
                Desk(reopened,self.venue).preview("BTCUSDT","BUY","0.05","100",strategy="alpha")

    def test_competing_buys_preserve_the_allocation(self):
        self.fund("alpha","10")
        tickets = [self.order("alpha"),self.order("alpha")]
        start = threading.Barrier(2)
        def contender(ticket):
            journal = Journal("paper",self.directory)
            with closing(journal.db):
                start.wait(5)
                try:
                    return Desk(journal,Venue()).submit(ticket)["status"]
                except Fault as error:
                    self.assertIn("alpha allocation",str(error))
                    return "BLOCKED"
        with ThreadPoolExecutor(2) as executor:
            self.assertCountEqual(list(executor.map(contender,tickets)), ["FILLED","BLOCKED"])
        self.assertEqual(D(report(self.journal)["allocations_USDT"]["alpha"]),D("1.992"))
        self.assertEqual([row["kind"] for row in history(self.journal,20)],["BUY","FUND"])

    def test_equity_requires_marks_and_allocation_is_not_wallet_income(self):
        self.fund("alpha","10")
        self.assertEqual(strategy_report(self.journal)["strategies"]["alpha"]["equity_USDT"],"10")
        self.assertEqual(snapshot(self.journal)["equity_USDT"],"100")
        self.desk.submit(self.order("alpha"))
        self.assertIsNone(strategy_report(self.journal)["strategies"]["alpha"]["equity_USDT"])
        ingest_quote(self.journal,{"s":"BTCUSDT","u":1,"b":"99.9","a":"100"})
        self.assertEqual(D(strategy_report(self.journal)["strategies"]["alpha"]["equity_USDT"]),D("9.984"))
        self.assertIn("Paper cash",page(self.journal))

    def test_cli_funding_and_releasing_and_mode_guard(self):
        cli = parser()
        run(cli.parse_args(["strategy-fund","breakout","25"]))
        run(cli.parse_args(["strategy-release","breakout","5"]))
        values = run(cli.parse_args(["strategy-cash"]))
        self.assertEqual(values["allocations_USDT"], {"breakout":"20"})
        self.assertEqual(values["unallocated_USDT"], "80")
        recent = run(cli.parse_args(["strategy-cash-history","--limit","1"]))
        self.assertEqual(recent[0]["kind"],"RELEASE")
        for command in (["strategy-fund","manual","1"],["strategy-fund","breakout","81"],
                        ["strategy-release","breakout","21"], ["--mode","testnet","strategy-cash"]):
            with self.subTest(command=command), self.assertRaises(Fault):
                run(cli.parse_args(command))


if __name__ == "__main__":
    unittest.main()
