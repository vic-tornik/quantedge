"""Order recovery, cross-process dispatch and fill-ledger regression tests."""
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import closing
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlparse

from collector import service
from dashboard import page
from engine import Desk, Journal
from exchange import Fault, VenueError
from foundation import sync_fills, latest_snapshot
from reconciliation import reconcile
from test_quantedge import Venue


class RecoveryEngineTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.directory = folder.name
        self.j = Journal("testnet", self.directory)
        self.addCleanup(self.j.db.close)
        self.v = Venue()
        self.d = Desk(self.j, self.v)
        with patch.dict(os.environ, QE_ORDER_CAP="10"):
            self.id = self.d.preview("BTCUSDT", "BUY", "0.08", "100")["id"]
        env = patch.dict(os.environ, QE_ORDER_CAP="10", QE_DAILY_CAP="30")
        env.start()
        self.addCleanup(env.stop)

    def uncertain(self):
        self.v.mode = "timeout"
        self.assertEqual(self.d.submit(self.id)["status"], "UNKNOWN")

    def test_bad_receipts_hold_until_consistent_lookup(self):
        self.uncertain()
        for change in ({"executedQty": "0.01"}, {"status": "SENDING"}, {"orderId": None},
                       {"cummulativeQuoteQty": "NaN"}, {"status": "NEW"}):
            with self.subTest(change=change), patch.dict(self.v.result, change), self.assertRaises((Fault,TypeError)):
                self.d.status(self.id)
            self.assertEqual(self.j.row(self.id)["status"], "UNKNOWN")
        self.assertEqual(reconcile(self.j,self.v)["outstanding_count"], 0)
        self.assertEqual(self.v.sent, 1)

    def test_conflicting_partial_receipts_do_not_replace_progress(self):
        self.uncertain()
        self.v.result.update(status="PARTIALLY_FILLED", executedQty="0.03", cummulativeQuoteQty="3")
        self.d.status(self.id)
        for change in ({"executedQty":"0.02"}, {"orderId":17}, {"cummulativeQuoteQty":"2"}):
            with patch.dict(self.v.result, change), self.assertRaises(Fault):
                self.d.status(self.id)
        self.assertEqual(json.loads(self.j.row(self.id)["result"])["executedQty"],"0.03")
        self.v.result["status"] = "EXPIRED"
        self.assertEqual(self.d.status(self.id)["status"], "EXPIRED")

    def test_late_dispatch_error_cannot_erase_lookup(self):
        place = self.v.place
        def interrupted(ticket):
            place(ticket)
            peer = Journal("testnet", self.directory)
            with closing(peer.db):
                Desk(peer, self.v).status(ticket["id"])
            raise OSError("lost response")
        self.v.place = interrupted
        self.assertEqual(self.d.submit(self.id)["status"], "FILLED")

    def test_absence_and_rate_limit_preserve_hold_across_restart(self):
        self.uncertain()
        self.v.lookup = Mock(side_effect=VenueError(-1003, 429, 120))
        before = time.time()
        item = reconcile(self.j, self.v)["outstanding"][0]
        self.assertGreaterEqual(item["retry_at"], before+120)
        fresh = Journal("testnet", self.directory)
        with closing(fresh.db):
            self.assertEqual(reconcile(fresh, self.v)["outstanding"][0]["attempts"], 1)
            self.v.lookup.assert_called_once()
        self.v.lookup.side_effect = VenueError(-2013,400)
        with self.assertRaises(VenueError):
            self.d.status(self.id)
        self.assertEqual(self.j.row(self.id)["status"], "UNKNOWN")

    def test_identity_mismatch_skips_lookup(self):
        self.uncertain()
        self.v.uid = "unrelated"
        self.v.lookup = Mock()
        self.assertEqual(reconcile(self.j,self.v)["outstanding_count"], 1)
        self.v.lookup.assert_not_called()

    def test_ambiguous_engine_rejection_stays_held(self):
        self.v.place = Mock(side_effect=VenueError(-2010,400,message="Duplicate order sent."))
        self.assertEqual(self.d.submit(self.id)["status"], "UNKNOWN")

    def test_explicit_balance_rejection_is_final(self):
        self.v.place = Mock(side_effect=VenueError(-2010,400,message="Account has insufficient balance for requested action."))
        self.assertEqual(self.d.submit(self.id)["status"], "REJECTED")

    def test_upgrade_reopens_legacy_ambiguous_rejection_once(self):
        self.j.db.execute("DELETE FROM config WHERE k='receipt_review_v1'")
        self.j.db.execute("UPDATE orders SET sent=1,status='REJECTED',result=?",
                          ("Exchange returned HTTP 400, Binance error -2010.",))
        fresh = Journal("testnet",self.directory)
        with closing(fresh.db):
            self.assertEqual(fresh.row(self.id)["status"],"UNKNOWN")
            self.assertEqual(fresh.config("receipt_review_v1"),"1")

    def test_dashboard_finds_old_hold_behind_new_previews(self):
        self.uncertain()
        for _ in range(101):
            self.d.preview("BTCUSDT","BUY","0.08","100")
        html = page(self.j)
        self.assertIn("On hold",html)
        self.assertIn("--mode testnet reconcile",html)

    def test_paginated_fills_are_atomic_and_retryable(self):
        self.d.submit(self.id)
        qty = Decimal("0.08") / 1024
        def trade(i):
            return dict(id=i, orderId=1, symbol="BTCUSDT", isBuyer=True, qty=str(qty),
                        quoteQty=str(qty*100), commission="0.000001", commissionAsset="USDT", time=1000+i)
        first, last = [trade(i) for i in range(1000)], [trade(i) for i in range(1000,1024)]
        for bad in ([last[0],last[0]], last[:-1], [dict(last[0],commission="-1")],
                    [dict(last[0],isBuyer=False)], [dict(t,quoteQty="1") for t in last]):
            self.v.request = Mock(side_effect=[first,bad])
            with self.assertRaises(Fault):
                sync_fills(self.j, self.v)
            self.assertEqual(self.j.db.execute("SELECT count(*) FROM recorded_fills").fetchone()[0],0)
        self.v.request = Mock(side_effect=[first, last])
        sync_fills(self.j, self.v)
        self.assertEqual([c.args[2]["fromId"] for c in self.v.request.call_args_list], [0,1000])
        sync_fills(self.j,self.v,incremental=True)
        self.assertEqual(self.v.request.call_count,2)
        self.assertEqual(self.j.db.execute("SELECT count(*) FROM recorded_fills").fetchone()[0],1024)

    def test_process_death_after_exchange_accepts_order(self):
        accepted, release = threading.Event(), threading.Event()
        posted, paths = [], []
        ticket = self.j.row(self.id)
        venue = Venue()
        receipt = venue.place(ticket)
        info, book = venue.market("BTCUSDT")
        class Server(BaseHTTPRequestHandler):
            def log_message(self,*args):
                pass

            def reply(self, data):
                body = json.dumps(data).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                url = urlparse(self.path)
                paths.append(url.path)
                if url.path.endswith("/order"):
                    if parse_qs(url.query)["origClientOrderId"] != [ticket["id"]]:
                        self.send_error(400)
                        return
                    data = receipt
                elif url.path.endswith("/account"):
                    data = {"uid":42, "canTrade":not accepted.is_set(), "accountType":"SPOT",
                            "balances":[{"asset":"USDT","free":"100","locked":"0"}]}
                elif url.path.endswith("/exchangeInfo"):
                    data = {"symbols":[info]}
                else:
                    data = book
                self.reply(data)

            def do_POST(self):
                data = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
                posted.append(data.get("newClientOrderId"))
                accepted.set()
                release.wait(15)

        server = ThreadingHTTPServer(("127.0.0.1",0), Server)
        thread = threading.Thread(target=server.serve_forever,daemon=True)
        thread.start()
        try:
            env = dict(os.environ, QE_STATE_DIR=self.directory, QE_TESTNET_KEY="fixture",
                       QE_TESTNET_SECRET="fixture", NO_PROXY="127.0.0.1", no_proxy="127.0.0.1")
            bootstrap = ("import exchange,runpy; exchange.HOST['testnet']='http://127.0.0.1:%d'; "
                         "runpy.run_module('quantedge',run_name='__main__')" % server.server_port)
            cli = [sys.executable,"-c",bootstrap,"--mode","testnet"]
            opts = dict(env=env, cwd=Path(__file__).resolve().parent)
            process = subprocess.Popen(cli+["submit",self.id], **opts, stdout=subprocess.DEVNULL)
            try:
                self.assertTrue(accepted.wait(10))
                self.assertEqual(self.j.row(self.id)["status"],"SENDING")
            finally:
                process.kill()
                process.wait(timeout=5)
                release.set()
            for _ in range(2):
                result = subprocess.run(cli+["reconcile"], **opts, check=True, capture_output=True, timeout=10)
                self.assertEqual(json.loads(result.stdout)["outstanding_count"], 0)
            self.assertEqual(self.j.row(self.id)["status"],"FILLED")
            self.assertEqual(posted, [[self.id]])
            self.assertEqual(paths.count("/api/v3/order"),1)
            self.v.request = Mock(side_effect=lambda _,path,*a,**k:
                [dict(id=77,symbol="BTCUSDT",orderId=1,isBuyer=True,qty="0.08",quoteQty="8",
                      commission="0.008",commissionAsset="USDT",time=3000)] if path == "myTrades"
                else {"uid":42,"balances":[{"asset":"USDT","free":"91.992","locked":"0"}]})
            with patch.dict(os.environ,QE_POSTGRES_DSN=""):
                service(self.j,self.v,lambda event: None)
                service(self.j,self.v,lambda event: None)
            snapshot = latest_snapshot(self.j)
            self.assertEqual(snapshot["fills"],1)
            self.assertEqual(snapshot["fees"],{"USDT":"0.008"})
            self.assertEqual(snapshot["positions"]["BTC"]["quantity"],"0.08")
        finally:
            release.set()
            server.shutdown()
            server.server_close()
            thread.join(3)


if __name__ == "__main__":
    unittest.main()
