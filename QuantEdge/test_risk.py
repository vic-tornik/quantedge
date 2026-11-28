import json
import os
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal as D
import threading
import unittest
from unittest.mock import patch

from engine import Desk, Fault, Journal
from risk import configure, strategy_report
import test_foundation as fixtures
from test_quantedge import Venue


class StrategyRiskTests(unittest.TestCase):
    setUp = fixtures.FoundationTests.setUp

    def preview(self,name="alpha",side="BUY"):
        return Desk(self.j,Venue()).preview("BTCUSDT",side,"0.08","99.9" if side == "SELL" else "100",strategy=name)["id"]

    def test_strategy_inventory_and_ownership(self):
        desk=Desk(self.j,Venue())
        desk.submit(self.preview())
        report=strategy_report(self.j)
        self.assertEqual(D(report["strategies"]["alpha"]["positions"]["BTC"]["quantity"]),D(".08"))
        with self.assertRaises(Fault):
            desk.submit(self.preview("beta","SELL"))
        with self.assertRaises(Fault):
            desk.submit(self.preview("manual","SELL"))
        self.assertEqual(desk.submit(self.preview("alpha","SELL"))["status"],"FILLED")
        self.assertEqual(D(strategy_report(self.j)["strategies"]["alpha"]["positions"]["BTC"]["quantity"]),D(0))

    def test_persisted_total_cap_rechecked_at_submission(self):
        ticket=self.preview()
        configure(self.j,total="5")
        reopened=Journal("paper",self.folder.name)
        with closing(reopened.db), self.assertRaisesRegex(Fault,"Total exposure"):
            Desk(reopened,Venue()).submit(ticket)
        self.assertEqual(self.j.row(ticket)["status"],"PREVIEW")
        self.assertEqual(D(self.j.wallet()["USDT"]),D(100))

    def test_strategy_cap_is_independent(self):
        configure(self.j,strategy="10")
        desk=Desk(self.j,Venue())
        desk.submit(self.preview("alpha"))
        with self.assertRaisesRegex(Fault,"Strategy exposure"):
            desk.submit(self.preview("alpha"))
        self.assertEqual(desk.submit(self.preview("beta"))["status"],"FILLED")

    def test_asset_cap_and_missing_valuation(self):
        configure(self.j,asset="5")
        with self.assertRaisesRegex(Fault,"Asset exposure"):
            Desk(self.j,Venue()).submit(self.preview())
        configure(self.j,asset="30")
        configure(self.j,total="50")
        self.j.db.execute("UPDATE balances SET free='1' WHERE asset='ETH'")
        with self.assertRaisesRegex(Fault,"Fresh valuation"):
            Desk(self.j,Venue()).submit(self.preview())

    def test_reducing_trade_allowed_over_cap(self):
        desk=Desk(self.j,Venue())
        desk.submit(self.preview())
        configure(self.j,total="1",asset="1",strategy="1")
        self.assertEqual(desk.submit(self.preview("alpha","SELL"))["status"],"FILLED")

    def test_competing_submissions_share_allowance(self):
        configure(self.j,total="10")
        ids=[self.preview("alpha"),self.preview("beta")]
        barrier=threading.Barrier(2)
        def worker(ticket):
            j=Journal("paper",self.folder.name)
            with closing(j.db):
                barrier.wait(timeout=5)
                try:
                    return Desk(j,Venue()).submit(ticket)["status"]
                except Fault:
                    return "BLOCKED"
        with ThreadPoolExecutor(2) as pool:
            self.assertCountEqual(list(pool.map(worker,ids)),["FILLED","BLOCKED"])

    def test_legacy_orders_are_manual(self):
        receipt=json.dumps({"executedQty":"0.08","cummulativeQuoteQty":"8","commissionUSDT":"0.008"})
        self.j.db.execute("INSERT INTO orders VALUES('legacy','BTCUSDT','BUY','0.08','100',1,1,'FILLED','paper',?)",(receipt,))
        self.assertIn("manual",strategy_report(self.j)["strategies"])

    def test_invalid_configuration_and_name(self):
        with self.assertRaises(Fault):
            configure(self.j,total="NaN")
        with self.assertRaises(Fault):
            self.preview("../../bad")
        self.assertEqual(self.j.db.execute("SELECT count(*) FROM orders").fetchone()[0],0)


if __name__=="__main__":
    unittest.main()
