import os
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from decimal import Decimal as D
from unittest.mock import patch

from account_audit import capture, set_policy
from engine import Desk, Fault, Journal
from foundation import ingest_quote
from risk import configure
from test_account_audit import AccountVenue
from test_quantedge import Venue
from verification import verify_receipt


class PreflightTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = directory.name
        self.journal = Journal("testnet",self.directory)
        self.addCleanup(self.journal.db.close)
        self.venue = AccountVenue()
        self.desk = Desk(self.journal,self.venue)
        env = patch.dict(os.environ,QE_ORDER_CAP="10",QE_DAILY_CAP="30")
        env.start()
        self.addCleanup(env.stop)

    def ticket(self):
        return self.desk.preview("BTCUSDT","BUY","0.08","100")["id"]

    def test_exchange_requests_and_receipt_validation_allow_quote_writes(self):
        ticket = self.ticket()
        peer = Journal("testnet",self.directory)
        with closing(peer.db):
            peer.db.execute("PRAGMA busy_timeout=50")
            steps = []
            def record_quote(stage):
                steps.append(stage)
                ingest_quote(peer,{"s":"BTCUSDT","u":len(steps),"b":"99.9","a":"100"})
            account = self.venue.account
            market = self.venue.market
            lookup = self.venue.lookup
            def account_read():
                record_quote("account")
                return account()
            def market_read(symbol):
                record_quote("market")
                return market(symbol)
            def receipt_read(order):
                record_quote("receipt")
                return lookup(order)
            self.venue.account, self.venue.market, self.venue.lookup = account_read, market_read, receipt_read
            self.assertEqual(self.desk.submit(ticket)["status"],"FILLED")
            self.assertEqual(verify_receipt(self.desk,ticket)["status"],"FILLED")
            self.assertEqual(steps,["account","market","receipt"])

    def test_new_dispatch_invalidates_concurrent_exchange_sample(self):
        slow_ticket, other = self.ticket(), self.ticket()
        sample_taken, continue_preflight = threading.Event(), threading.Event()
        venue = Venue()
        def slow_market(symbol):
            sample_taken.set()
            if not continue_preflight.wait(5):
                raise AssertionError("Test worker was never released")
            return venue.market(symbol)
        slow_venue = Venue()
        slow_venue.market = slow_market
        def slow_submit():
            journal = Journal("testnet",self.directory)
            with closing(journal.db):
                return Desk(journal,slow_venue).submit(slow_ticket)
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(slow_submit)
            try:
                self.assertTrue(sample_taken.wait(5))
                self.assertEqual(self.desk.submit(other)["status"],"FILLED")
            finally:
                continue_preflight.set()
            with self.assertRaisesRegex(Fault,"reserved during preflight"):
                pending.result(timeout=5)
        self.assertEqual(self.journal.row(slow_ticket)["status"],"PREVIEW")
        self.assertEqual(slow_venue.sent,0)

    def test_policy_enabled_during_preflight_requires_fresh_sample(self):
        capture(self.journal,self.venue,False,None)
        ticket = self.ticket()
        peer = Journal("testnet",self.directory)
        with closing(peer.db):
            market = self.venue.market
            def market_read(symbol):
                set_policy(peer,"hold-buys")
                return market(symbol)
            self.venue.market = market_read
            with self.assertRaisesRegex(Fault,"settings changed"):
                self.desk.submit(ticket)
            self.assertEqual(self.venue.sent,0)
            self.venue.market = market
            self.assertEqual(self.desk.submit(ticket)["status"],"FILLED")

    def test_configured_risk_reuses_one_full_account_request(self):
        # Use a single known mark for exposure and loss computation.
        del self.venue.free["BNB"]
        self.venue.last_trade_asset = "USDT"
        capture(self.journal,self.venue,False,None)
        set_policy(self.journal,"hold-buys")
        configure(self.journal,total="120",daily_loss="5")
        ticket = self.ticket()
        with patch.object(self.venue,"request", wraps=self.venue.request) as request, patch.object(
                self.venue,"account",side_effect=AssertionError("extra account request")):
            self.assertEqual(self.desk.submit(ticket)["status"],"FILLED")
        request.assert_called_once_with("GET","account",signed=True)

    def test_pausing_during_preflight_blocks_dispatch(self):
        ticket = self.ticket()
        market = self.venue.market
        peer = Journal("testnet",self.directory)
        with closing(peer.db):
            def market_read(symbol):
                peer.set("paused","1")
                return market(symbol)
            self.venue.market = market_read
            with self.assertRaisesRegex(Fault,"paused"):
                self.desk.submit(ticket)
        self.assertEqual(self.journal.row(ticket)["status"],"PREVIEW")
        self.assertEqual(self.venue.sent,0)

    def test_account_data_timeout_rechecked_with_quote_latency(self):
        ticket = self.ticket()
        market = self.venue.market
        clock = [10]
        def market_read(symbol):
            clock[0] += 6
            return market(symbol)
        self.venue.market = market_read
        with patch("engine.time.monotonic",side_effect=lambda:clock[0]):
            with self.assertRaisesRegex(Fault,"Account data exceeded"):
                self.desk.submit(ticket)
        self.assertEqual(self.venue.sent,0)

    def test_paper_reloads_cash_after_market_fetch(self):
        journal = Journal("paper",self.directory)
        peer = Journal("paper",self.directory)
        with closing(journal.db), closing(peer.db):
            venue = Venue()
            desk = Desk(journal,venue)
            ticket = desk.preview("BTCUSDT","BUY","0.08","100")["id"]
            market = venue.market
            def market_read(symbol):
                from strategy_cash import transfer
                transfer(peer,"breakout","FUND","95")
                return market(symbol)
            venue.market = market_read
            with self.assertRaisesRegex(Fault,"unallocated paper cash"):
                desk.submit(ticket)
            self.assertEqual(D(journal.wallet()["USDT"]),D(100))


if __name__ == "__main__":
    unittest.main()
