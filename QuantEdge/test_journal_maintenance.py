import json
import os
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from engine import Desk, Fault, Journal
from foundation import export_postgres, ingest_quote
from journal_maintenance import backup, prune_market, restore, resume, verify_backup
from test_quantedge import Venue


class JournalMaintenanceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.journal = Journal("testnet",self.root/"original")
        self.addCleanup(self.journal.db.close)

    def test_backup_includes_committed_wal_and_restore_preserves_pending(self):
        journal = self.journal
        journal.db.execute("PRAGMA wal_autocheckpoint=0")
        desk = Desk(journal,Venue())
        pending = desk.preview("BTCUSDT","BUY","0.08","100")["id"]
        unused = desk.preview("BTCUSDT","BUY","0.08","100")["id"]
        journal.db.execute("UPDATE orders SET status='SENDING',sent=1 WHERE id=?",(pending,))
        journal.set("account","42")
        journal.set("analytics_instance","old-analytics-scope")
        journal.set("stream_state","connected")
        journal.set("risk_caps",'{"asset":"5"}')
        ingest_quote(journal,{"s":"BTCUSDT","u":1,"b":"99.9","a":"100"})
        archived = self.root/"testnet-backup.sqlite"
        backup("testnet",self.root/"original",archived)
        self.assertEqual(verify_backup("testnet",archived)["integrity"],"ok")
        self.assertFalse(Path(str(archived)+"-wal").exists())

        journal.db.execute("DELETE FROM orders")
        recovered = self.root/"recovered"
        restore("testnet",archived,recovered)
        restored = Journal("testnet",recovered)
        with closing(restored.db):
            self.assertEqual(restored.row(pending)["status"],"SENDING")
            self.assertEqual(restored.row(unused)["status"],"REJECTED")
            self.assertEqual(restored.config("paused"),"1")
            self.assertEqual(restored.config("stream_state"),"stopped")
            self.assertEqual(restored.config("risk_caps"),'{"asset":"5"}')
            self.assertEqual(restored.config("account"),"42")
            self.assertNotEqual(restored.config("analytics_instance"),"old-analytics-scope")
            self.assertEqual(restored.config("restored_from_analytics"),"old-analytics-scope")
            self.assertEqual(restored.db.execute("SELECT count(*) FROM market_latest").fetchone()[0],0)
            self.assertEqual(restored.db.execute("SELECT count(*) FROM market_events").fetchone()[0],1)
            with self.assertRaisesRegex(Fault,"pending restored orders"):
                resume(restored,Venue(),True)
            with self.assertRaisesRegex(Fault,"requires review"):
                other = Desk(restored,Venue()).preview("BTCUSDT","BUY","0.08","100")["id"]
                Desk(restored,Venue()).submit(other)

    def test_restored_exchange_review_checks_identity_and_preserves_pause(self):
        self.journal.set("account","42")
        archived = self.root/"testnet-backup.sqlite"
        backup("testnet",self.root/"original",archived)
        recovered = self.root/"recovered"
        restore("testnet",archived,recovered)
        journal = Journal("testnet",recovered)
        venue = Venue()
        with closing(journal.db):
            with self.assertRaisesRegex(Fault,"confirm-restored"):
                resume(journal,venue,False)
            venue.uid = "99"
            with self.assertRaisesRegex(Fault,"different exchange account"):
                resume(journal,venue,True)
            self.assertEqual(journal.config("paused"),"1")
            venue.uid = "42"
            self.assertFalse(resume(journal,venue,True)["submissions_paused"])
            self.assertEqual(journal.config("restore_review_pending"),"0")

    def test_backup_and_restore_never_overwrite_and_enforce_mode(self):
        archived = self.root/"copy.sqlite"
        backup("testnet",self.root/"original",archived)
        contents = archived.read_bytes()
        with self.assertRaisesRegex(Fault,"new backup"):
            backup("testnet",self.root/"original",archived)
        self.assertEqual(contents,archived.read_bytes())
        with self.assertRaisesRegex(Fault,"mode does not match"):
            restore("live",archived,self.root/"other")
        with self.assertRaisesRegex(Fault,"new state directory"):
            restore("testnet",archived,self.root/"original")
        self.assertFalse((self.root/"other").exists())

    def test_backup_ignores_uncommitted_changes_and_rejects_raw_database(self):
        archived = self.root/"copy.sqlite"
        with self.journal.lock():
            self.journal.set("transient", "not committed at backup")
            backup("testnet",self.root/"original",archived)
        with closing(sqlite3.connect(archived)) as db:
            self.assertIsNone(db.execute("SELECT v FROM config WHERE k='transient'").fetchone())
        with self.assertRaisesRegex(Fault,"QuantEdge journal backup"):
            verify_backup("testnet", self.root/"original/testnet.sqlite")

    def test_pruning_requires_export_identity(self):
        with self.assertRaisesRegex(Fault,"Export this journal"):
            prune_market(self.journal,"unused",7,100,True)


@unittest.skipUnless(os.getenv("QE_TEST_POSTGRES_DSN"),"Requires local PostgreSQL")
class MarketRetentionIntegration(unittest.TestCase):
    setUp = JournalMaintenanceTests.setUp

    def test_only_matching_archived_batches_removed_and_depth_anchor_retained(self):
        import psycopg
        journal = self.journal
        dsn = os.environ["QE_TEST_POSTGRES_DSN"]
        old = time.time()-9*86400
        event = {"s":"BTCUSDT","u":1,"b":"99.9","a":"100"}
        ingest_quote(journal,event,old)
        ingest_quote(journal,dict(event,u=2),old+10)
        def depth(symbol,kind,event_id):
            journal.db.execute("INSERT INTO depth_events(symbol,kind,received,payload) VALUES(?,?,?,?)",
                               (symbol,kind,old+event_id,json.dumps({"u":event_id})))
        depth("BTCUSDT","diff",1)
        depth("BTCUSDT","snapshot",2)
        depth("BTCUSDT","diff",3)
        depth("BTCUSDT","snapshot",4)
        depth("ETHUSDT","diff",5)
        depth("ETHUSDT","snapshot",6)
        export_postgres(journal,dsn)
        ingest_quote(journal,dict(event,u=3),old+20)  # Old but still unexported.
        self.assertEqual(prune_market(journal,dsn,7,1)["verified_batch"],
                         {"market_events":1,"depth_events":1})
        self.assertEqual(journal.db.execute("SELECT count(*) FROM market_events").fetchone()[0],3)
        scope = journal.config("analytics_instance")+":testnet"
        with psycopg.connect(dsn) as pg:
            pg.execute("UPDATE qe_depth_events SET payload='{}' WHERE scope=%s AND id=1",(scope,))
        with self.assertRaisesRegex(Fault,"Archived rows differ"):
            prune_market(journal,dsn,7,10,True)
        self.assertEqual(journal.db.execute("SELECT count(*) FROM market_events").fetchone()[0],3)
        with psycopg.connect(dsn) as pg:
            pg.execute("UPDATE qe_depth_events SET payload=%s WHERE scope=%s AND id=1",
                       (json.dumps({"u":1}),scope))
        result = prune_market(journal,dsn,7,10,True)
        self.assertEqual(result["removed_batch"],{"market_events":2,"depth_events":1})
        self.assertEqual([row[0] for row in journal.db.execute("SELECT id FROM market_events")],[3])
        self.assertEqual([row[0] for row in journal.db.execute("SELECT id FROM depth_events")],[2,3,4,5,6])
        self.assertEqual(journal.db.execute("SELECT update_id FROM market_latest").fetchone()[0],"3")
        ingest_quote(journal,dict(event,u=4),time.time())
        self.assertEqual(export_postgres(journal,dsn)["market_events_through"],4)
        self.assertEqual(prune_market(journal,dsn,7,10,True)["removed_batch"],
                         {"market_events":1,"depth_events":0})
        self.assertEqual([row[0] for row in journal.db.execute("SELECT id FROM market_events")],[4])


if __name__ == "__main__":
    unittest.main()
