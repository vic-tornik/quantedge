import os
import tempfile
import time
import unittest
from contextlib import closing
from decimal import Decimal as D
from unittest.mock import Mock, patch

from dashboard import page
from engine import Desk, Fault, Journal
from foundation import ingest_quote, snapshot
from loss_limits import observe, reset_drawdown, state, status
from quantedge import parser, run
from risk import configure
from test_quantedge import Venue


class LossLimitTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.directory = folder.name
        self.journal = Journal("paper", self.directory)
        self.addCleanup(self.journal.db.close)
        self.venue = Venue()
        self.desk = Desk(self.journal, self.venue)
        env = patch.dict(os.environ, QE_ORDER_CAP="10", QE_DAILY_CAP="30",
                         QE_STATE_DIR=self.directory)
        env.start()
        self.addCleanup(env.stop)

    def ticket(self, side="BUY", quantity="0.08", price="100"):
        return self.desk.preview("BTCUSDT", side, quantity, price)["id"]

    def set_quote(self, bid, ask):
        self.venue.book.update(bidPrice=bid, askPrice=ask)

    def test_daily_trigger_commits_before_rejection_and_allows_sell(self):
        configure(self.journal, daily_loss="0.70")
        self.desk.submit(self.ticket())
        self.set_quote("90", "90.1")
        ticket = self.ticket(price="90.1")
        with self.assertRaisesRegex(Fault, "daily loss"):
            self.desk.submit(ticket)
        first = state(self.journal)
        self.assertEqual(D(first["daily_loss_USDT"]), D("0.808"))
        self.assertEqual(self.journal.row(ticket)["status"], "PREVIEW")
        self.set_quote("99.9", "100")
        reopened = Journal("paper",self.directory)
        with closing(reopened.db):
            desk = Desk(reopened,self.venue)
            with self.assertRaisesRegex(Fault, "daily loss"):
                desk.submit(self.ticket())
            self.assertEqual(desk.submit(self.ticket("SELL", price="99.9"))["status"], "FILLED")
            self.assertTrue(status(reopened)["buy_hold"])
        self.assertIn("New buys blocked",page(self.journal))

    def test_first_order_fees_and_spread_are_observed_atomically(self):
        configure(self.journal, daily_loss="0.016")
        self.assertEqual(self.desk.submit(self.ticket())["status"], "FILLED")
        result = state(self.journal)
        self.assertEqual(D(result["equity_USDT"]), D("99.984"))
        self.assertTrue(result["daily_tripped"])

    def test_utc_reset_and_peak_latch_have_different_lifetimes(self):
        configure(self.journal, daily_loss="8", drawdown_pct="10")
        day = int(time.time()) // 86400 * 86400
        with self.journal.lock():
            observe(self.journal, {"USDT":"100"}, now=day+1)
            observe(self.journal, {"USDT":"120"}, now=day+2)
            observe(self.journal, {"USDT":"85"}, now=day+3)
            self.assertTrue(state(self.journal)["daily_tripped"])
            self.assertTrue(state(self.journal)["drawdown_tripped"])
            observe(self.journal, {"USDT":"121"}, now=day+86401)
            result = state(self.journal)
            self.assertEqual(result["opening_USDT"], "121")
            self.assertFalse(result["daily_tripped"])
            self.assertTrue(result["drawdown_tripped"])
        reset_drawdown(self.journal)
        self.assertFalse(state(self.journal).get("drawdown_tripped"))
        self.assertEqual(state(self.journal)["opening_USDT"], "121")
        with self.journal.lock():
            observe(self.journal, {"USDT":"110"}, now=day+86402)
        self.assertEqual(state(self.journal)["peak_USDT"], "110")
        self.assertTrue(state(self.journal)["daily_tripped"])

    def test_missing_and_stale_other_asset_marks_block_buy(self):
        configure(self.journal, drawdown_pct="5")
        self.journal.db.execute("UPDATE balances SET free='1' WHERE asset='ETH'")
        order = self.ticket()
        with self.assertRaisesRegex(Fault,"Fresh valuation required for held ETH"):
            self.desk.submit(order)
        ingest_quote(self.journal, {"s":"ETHUSDT","u":1,"b":"50","a":"50.01"}, time.time()-30)
        with self.assertRaisesRegex(Fault,"Fresh valuation required for held ETH"):
            self.desk.submit(order)
        self.assertEqual(state(self.journal), {})
        ingest_quote(self.journal, {"s":"ETHUSDT","u":2,"b":"50","a":"50.01"})
        self.assertEqual(self.desk.submit(order)["status"],"FILLED")
        self.assertEqual(state(self.journal)["opening_USDT"],"150")

    def test_testnet_locked_balance_and_identity(self):
        journal = Journal("testnet",self.directory)
        with closing(journal.db):
            configure(journal,daily_loss="10")
            desk = Desk(journal,self.venue)
            ticket = desk.preview("BTCUSDT","BUY","0.08","100")["id"]
            self.venue.request = Mock(return_value={"uid":99,"canTrade":True,"accountType":"SPOT","balances":[]})
            with self.assertRaisesRegex(Fault,"identity"):
                desk.submit(ticket)
            self.assertEqual(state(journal),{})
            self.venue.request.return_value = {"uid":42,"canTrade":True,"accountType":"SPOT","balances":[
                {"asset":"BTC","free":"1","locked":"0.5"},
                {"asset":"USDT","free":"100","locked":"1"}]}
            self.assertEqual(desk.submit(ticket)["status"],"FILLED")
            self.assertEqual(D(state(journal)["opening_USDT"]), D("250.85"))

    def test_snapshot_does_not_sample_pre_dispatch_balances(self):
        journal = Journal("testnet",self.directory)
        peer = Journal("testnet",self.directory)
        with closing(journal.db), closing(peer.db):
            journal.set("account","42")
            configure(journal,daily_loss="5")
            def account(*args, **kwargs):
                peer.set("last_reserved","different-ticket")
                return {"uid":42,"balances":[{"asset":"USDT","free":"100","locked":"0"}]}
            venue = Mock()
            venue.request.side_effect = account
            snapshot(journal,venue)
            self.assertEqual(state(journal),{})
            venue.request.side_effect = None
            venue.request.return_value = {"uid":42,"balances":[{"asset":"USDT","free":"90","locked":"0"}]}
            snapshot(journal,venue)
            self.assertEqual(state(journal)["opening_USDT"],"90")

    def test_config_commands_are_atomic_and_mode_specific(self):
        cli = parser()
        with self.assertRaises(Fault):
            run(cli.parse_args(["risk-config","--total-cap","50","--drawdown-pct","101"]))
        self.assertEqual(run(cli.parse_args(["risk"])),{})
        run(cli.parse_args(["risk-config","--total-cap","50","--drawdown-pct","5"]))
        self.assertEqual(run(cli.parse_args(["risk-status"]))["limits"],{"drawdown_pct":"5"})
        self.assertEqual(run(cli.parse_args(["--mode","testnet","risk-status"]))["limits"],{})
        run(cli.parse_args(["risk-clear","--loss-controls"]))
        self.assertEqual(run(cli.parse_args(["risk-status"]))["limits"],{})
        self.assertEqual(run(cli.parse_args(["risk"])),{"total":"50"})


if __name__ == "__main__":
    unittest.main()
