import os
import tempfile
import unittest
from contextlib import closing
from decimal import Decimal as D
from unittest.mock import patch

from account_audit import capture, observe, set_policy, status
from dashboard import page
from engine import Desk, Fault, Journal
from foundation import snapshot
from quantedge import parser, run
from test_quantedge import Venue


class AccountVenue(Venue):
    def __init__(self):
        super().__init__()
        self.free = {"USDT":D(100), "BTC":D(1), "BNB":D(1)}
        self.locked = {"USDT":D(2)}
        self.trades = []
        self.last_trade_asset = "BNB"
        self.last_trade_fee = D("0.001")
        self.response_hook = None

    def account(self):
        return self.uid, self.free.copy()

    def request(self, method, path, params=None, signed=False):
        if method != "GET" or not signed:
            raise AssertionError("Unexpected outbound request")
        if path == "myTrades":
            return [trade for trade in self.trades if trade["orderId"] == params["orderId"]]
        if path != "account":
            raise AssertionError(path)
        if self.response_hook:
            self.response_hook()
        return {"uid":int(self.uid), "canTrade":True, "accountType":"SPOT",
                "balances":[{"asset":asset, "free":str(self.free.get(asset,D(0))),
                             "locked":str(self.locked.get(asset,D(0)))}
                            for asset in sorted(self.free.keys() | self.locked.keys())]}

    def place(self, ticket):
        receipt = super().place(ticket)
        qty, quote = D(receipt["executedQty"]), D(receipt["cummulativeQuoteQty"])
        direction = 1 if ticket["side"] == "BUY" else -1
        fee = self.last_trade_fee
        fee_asset = self.last_trade_asset
        self.free["BTC"] += direction * qty
        self.free["USDT"] -= direction * quote
        self.free[fee_asset] -= fee
        self.trades.append({"id":self.sent,"symbol":"BTCUSDT","orderId":self.sent,
                            "qty":str(qty),"quoteQty":str(quote),"commission":str(fee),
                            "commissionAsset":fee_asset,"time":1000+self.sent,"isBuyer":direction == 1})
        return receipt


class AccountAuditTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.directory = folder.name
        self.journal = Journal("testnet",self.directory)
        self.addCleanup(self.journal.db.close)
        self.venue = AccountVenue()
        self.desk = Desk(self.journal, self.venue)
        settings = patch.dict(os.environ,QE_ORDER_CAP="10",QE_DAILY_CAP="30",QE_STATE_DIR=self.directory)
        settings.start()
        self.addCleanup(settings.stop)

    def baseline(self):
        return capture(self.journal,self.venue,False,None)

    def ticket(self,side="BUY"):
        return self.desk.preview("BTCUSDT",side,"0.08","100" if side == "BUY" else "99.9")["id"]

    def test_verified_orders_and_fees_in_base_quote_or_third_asset(self):
        self.assertEqual(self.baseline()["latest"]["state"],"matched")
        for fee_asset, side in (("BNB","BUY"),("BTC","BUY"),("USDT","SELL")):
            self.venue.last_trade_asset = fee_asset
            self.desk.submit(self.ticket(side))
            self.assertTrue(status(self.journal)["sample_predates_order"])
            # An unverified receipt is pending, rather than reported as a discrepancy.
            snapshot(self.journal,self.venue)
            self.assertEqual(status(self.journal)["latest"]["state"],"ledger_pending")
            self.assertEqual(observe(self.journal,self.venue)["latest"]["state"],"matched")

    def test_locked_cash_transfer_does_not_trigger_balance_drift(self):
        self.baseline()
        self.venue.free["USDT"] -= D(10)
        self.venue.locked["USDT"] += D(10)
        self.assertEqual(observe(self.journal,self.venue)["latest"]["state"],"matched")
        self.venue.free["USDT"] += D(5)
        difference = observe(self.journal,self.venue)["latest"]["differences"]["USDT"]
        self.assertEqual({key:D(value) for key,value in difference.items()},
                         {"expected":D(102),"actual":D(107),"delta":D(5)})
        self.assertIn("Balance differences detected",page(self.journal))

    def test_optional_buy_hold_persists_but_sale_is_eligible(self):
        self.baseline()
        set_policy(self.journal, "hold-buys")
        ticket = self.ticket()
        self.venue.free["USDT"] += D(1)
        reopened = Journal("testnet",self.directory)
        with closing(reopened.db):
            with self.assertRaisesRegex(Fault,"Account audit is unresolved"):
                Desk(reopened,self.venue).submit(ticket)
            self.assertEqual(status(reopened)["latest"]["state"],"drift")
        self.assertEqual(self.journal.row(ticket)["status"],"PREVIEW")
        self.assertEqual(self.venue.sent,0)
        self.assertEqual(self.desk.submit(self.ticket("SELL"))["status"],"FILLED")
        self.assertEqual(self.venue.sent,1)
        self.venue.free["USDT"] -= D(1)
        observe(self.journal,self.venue)
        self.assertEqual(self.desk.submit(ticket)["status"],"FILLED")

    def test_buy_hold_waits_for_verified_ledger(self):
        self.baseline()
        set_policy(self.journal,"hold-buys")
        self.desk.submit(self.ticket())
        second = self.ticket()
        with self.assertRaisesRegex(Fault,"Account audit is unresolved"):
            self.desk.submit(second)
        self.assertEqual(status(self.journal)["latest"]["state"],"ledger_pending")
        self.assertEqual(self.venue.sent,1)
        self.assertEqual(observe(self.journal,self.venue)["latest"]["state"],"matched")
        self.assertEqual(self.desk.submit(second)["status"],"FILLED")

    def test_prebaseline_fills_and_explicit_replacement(self):
        self.desk.submit(self.ticket())
        baseline = self.baseline()
        self.assertEqual(baseline["latest"]["state"],"matched")
        self.venue.free["BTC"] -= D("0.1")
        with self.assertRaisesRegex(Fault,"baseline exists"):
            self.baseline()
        with self.assertRaisesRegex(Fault,"Give a note"):
            capture(self.journal,self.venue,True,None)
        next_baseline = capture(self.journal,self.venue,True,"Reviewed BTC withdrawal")
        self.assertGreater(next_baseline["baseline"]["id"],baseline["baseline"]["id"])
        self.assertEqual(next_baseline["latest"]["state"],"matched")
        self.assertEqual(self.journal.db.execute("SELECT count(*) FROM account_checkpoints").fetchone()[0],2)

    def test_reject_wrong_account_and_concurrent_dispatch(self):
        self.baseline()
        self.venue.uid = "43"
        with self.assertRaisesRegex(Fault,"bound exchange account"):
            observe(self.journal,self.venue)
        self.venue.uid = "42"
        peer = Journal("testnet",self.directory)
        with closing(peer.db):
            self.venue.response_hook = lambda: peer.set("last_reserved","another-ticket")
            with self.assertRaisesRegex(Fault,"overlapped"):
                observe(self.journal,self.venue)
        self.assertEqual(status(self.journal)["latest"]["state"],"matched")

    def test_cli_diagnostics_and_report_only(self):
        cli = parser()
        with patch("quantedge.Binance",return_value=self.venue):
            run(cli.parse_args(["--mode","testnet","account-baseline"]))
            self.venue.free["BTC"] += D("0.01")
            values = run(cli.parse_args(["--mode","testnet","account-audit"]))
            self.assertEqual(values["policy"],"report-only")
            self.assertEqual(values["latest"]["state"],"drift")
            self.assertEqual(self.desk.submit(self.ticket())["status"],"FILLED")
        with self.assertRaisesRegex(Fault,"testnet or live"):
            run(cli.parse_args(["account-audit-status"]))


if __name__ == "__main__":
    unittest.main()
