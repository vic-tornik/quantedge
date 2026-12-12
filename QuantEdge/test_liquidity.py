import json
import time
import unittest
from decimal import Decimal as D
from contextlib import closing

from engine import Desk, Journal, Fault
from liquidity import walk, estimate
from dashboard import page
from foundation import sync_fills, snapshot
import test_foundation as fixtures
from test_quantedge import Venue


class LiquidityTests(unittest.TestCase):
    setUp=fixtures.FoundationTests.setUp

    def book(self, age=0):
        self.j.set("stream_state","connected")
        book={"symbol":"BTCUSDT","lastUpdateId":10,"bids":[["99.9","0.03"],["99.5","0.05"]],
              "asks":[["100","0.03"],["100.5","0.05"]]}
        self.j.db.execute("INSERT OR REPLACE INTO depth_latest VALUES(?,?,?)",
                          ("BTCUSDT",time.time()-age,json.dumps(book)))

    def test_buy_multiple_levels_vwap_and_fee(self):
        result=walk("BUY","0.08","100.5",[["100",".03"],["100.5",".05"]])
        self.assertEqual(result["executedQty"],"0.08")
        self.assertEqual(D(result["cummulativeQuoteQty"]),D("8.025"))
        self.assertEqual(D(result["commissionUSDT"]),D(".008025"))
        self.assertEqual(D(result["average_price"]),D("100.3125"))
        self.assertEqual(D(result["slippage_bps"]),D("31.25"))

    def test_sell_limit_and_unfilled_quantity(self):
        result=walk("SELL","0.08","100",[["100",".03"],["99.5",".05"]])
        self.assertEqual(result["status"],"EXPIRED")
        self.assertEqual(D(result["unfilledQty"]),D(".05"))
        self.assertEqual(D(result["average_price"]),D("100"))

    def test_no_fill_has_no_average(self):
        result=walk("BUY","0.08","99",[["100",".03"]])
        self.assertEqual(D(result["commissionUSDT"]),D(0))
        self.assertIsNone(result["average_price"])

    def test_stale_or_disconnected_depth_rejected(self):
        self.book(age=3)
        with self.assertRaises(Fault):
            estimate(self.j,"BTCUSDT","BUY","0.08","100.5")
        self.book()
        self.j.set("stream_state","disconnected")
        with self.assertRaises(Fault):
            estimate(self.j,"BTCUSDT","BUY","0.08","100.5")

    def test_duplicate_levels_rejected(self):
        with self.assertRaises(Fault):
            walk("BUY","0.08","101",[["100",".03"],["100",".02"]])

    def test_order_path_restart_and_consumption(self):
        self.book()
        desk=Desk(self.j,Venue())
        ticket=desk.preview("BTCUSDT","BUY","0.08","100.5",liquidity="depth")
        reopened=Journal("paper",self.folder.name)
        with closing(reopened.db):
            result=Desk(reopened,Venue()).submit(ticket["id"])
            self.assertEqual(result["status"],"FILLED")
        self.assertEqual(D(self.j.wallet()["BTC"]),D("0.08"))
        self.assertEqual(D(self.j.wallet()["USDT"]),D("91.966975"))
        sync_fills(self.j,None)
        sync_fills(self.j,None)
        self.assertEqual(self.j.db.execute("SELECT count(*) FROM recorded_fills").fetchone()[0],2)
        self.assertEqual(D(snapshot(self.j)["positions"]["BTC"]["quantity"]),D("0.08"))
        ticket2=desk.preview("BTCUSDT","BUY","0.08","100.5",liquidity="depth")
        result2=desk.submit(ticket2["id"])
        self.assertEqual(D(json.loads(result2["result"])["executedQty"]),D(0))
        self.assertEqual(result2["status"],"EXPIRED")
        self.assertIn("Simulated slip",page(self.j))

    def test_submit_rechecks_freshness(self):
        self.book()
        desk=Desk(self.j,Venue())
        ticket=desk.preview("BTCUSDT","BUY","0.08","100.5",liquidity="depth")
        self.book(age=3)
        with self.assertRaises(Fault):
            desk.submit(ticket["id"])
        self.assertEqual(self.j.row(ticket["id"])["status"],"PREVIEW")
        self.assertEqual(D(self.j.wallet()["USDT"]),D(100))
        self.assertEqual(self.j.db.execute("SELECT count(*) FROM paper_depth_usage").fetchone()[0],0)

    def test_transaction_failure_rolls_back_simulated_liquidity(self):
        self.book()
        desk=Desk(self.j,Venue())
        ticket=desk.preview("BTCUSDT","BUY","0.08","100.5",liquidity="depth")
        self.j.db.execute("CREATE TRIGGER fail_wallet BEFORE UPDATE ON balances BEGIN SELECT RAISE(ABORT,'forced'); END")
        import sqlite3
        with self.assertRaises(sqlite3.Error):
            desk.submit(ticket["id"])
        self.assertEqual(self.j.db.execute("SELECT count(*) FROM paper_depth_usage").fetchone()[0],0)
        self.assertEqual(self.j.row(ticket["id"])["status"],"PREVIEW")

    def test_exchange_mode_cannot_choose_simulated_execution(self):
        j=Journal("testnet",self.folder.name)
        with closing(j.db), self.assertRaises(Fault):
            Desk(j,Venue()).preview("BTCUSDT","BUY","0.08","100.5",liquidity="depth")


if __name__=="__main__":
    unittest.main()
