"""Consistent journal backups and bounded, verified market-data retention."""
import json
import os
import sqlite3
import tempfile
import time
import uuid
from contextlib import closing, contextmanager
from decimal import Decimal
from pathlib import Path

from engine import Fault, journal_path


@contextmanager
def read_database(path):
    if not path.is_file():
        raise Fault(f"Journal file does not exist: {path}")
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True, timeout=5)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN")
        db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone()
        yield db


def verify_database(db):
    if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
        raise Fault("SQLite integrity check failed.")


def copy_database(source, target):
    source.backup(target, pages=256)
    target.execute("PRAGMA journal_mode=DELETE")
    target.execute("PRAGMA trusted_schema=OFF")
    verify_database(target)


def sync_directory(path):
    if hasattr(os, "O_DIRECTORY"):
        fd = os.open(path, os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def publish_file(staged, destination):
    with staged.open("rb") as file:
        os.fsync(file.fileno())
    # Publish the complete file atomically, even if another process claims the name.
    os.link(staged, destination)
    sync_directory(destination.parent)


def backup(mode, state_dir, destination):
    source = journal_path(mode, state_dir)
    destination = Path(destination).absolute()
    if any(os.path.lexists(str(destination)+suffix) for suffix in ("", "-wal", "-shm", "-journal")):
        raise Fault("Choose a new backup file path.")
    with tempfile.TemporaryDirectory(dir=destination.parent) as staging:
        staged = Path(staging)/"backup.sqlite"
        with read_database(source) as original, closing(sqlite3.connect(staged)) as db:
            copy_database(original,db)
            db.execute("DROP TABLE IF EXISTS qe_backup_manifest")
            db.execute("CREATE TABLE qe_backup_manifest(version INTEGER,mode TEXT,created REAL)")
            db.execute("INSERT INTO qe_backup_manifest VALUES(1,?,?)",(mode,time.time()))
            db.commit()
        staged.chmod(0o600)
        publish_file(staged,destination)
    return {"mode":mode,"backup":str(destination),"bytes":destination.stat().st_size}


def backup_info(db, mode):
    table = db.execute("SELECT type FROM sqlite_schema WHERE name='qe_backup_manifest'").fetchone()
    if table != ("table",):
        raise Fault("Expected a QuantEdge journal backup.")
    rows = db.execute("SELECT version,mode,created FROM qe_backup_manifest").fetchall()
    if len(rows) != 1 or rows[0][0] != 1 or rows[0][1] != mode:
        raise Fault("Backup version or journal mode does not match.")
    verify_database(db)
    return {"mode":mode,"created":rows[0][2],"integrity":"ok"}


def verify_backup(mode, path):
    with read_database(Path(path)) as db:
        return backup_info(db,mode)


def restore(mode, path, destination):
    destination = Path(destination).absolute()
    if os.path.lexists(destination):
        raise Fault("Restore requires a new state directory.")
    with tempfile.TemporaryDirectory(dir=destination.parent) as staging:
        staged = Path(staging)/(mode+".sqlite")
        with read_database(Path(path)) as original, closing(sqlite3.connect(staged)) as db:
            info = backup_info(original,mode)
            copy_database(original,db)
            previous = db.execute("SELECT v FROM config WHERE k='analytics_instance'").fetchone()
            if previous:
                db.execute("INSERT OR REPLACE INTO config VALUES('restored_from_analytics',?)",previous)
            db.executemany("INSERT OR REPLACE INTO config VALUES(?,?)",
                           [("paused","1"),("stream_state","stopped"),("analytics_instance",uuid.uuid4().hex)])
            if mode != "paper":
                db.execute("INSERT OR REPLACE INTO config VALUES('restore_review_pending','1')")
            db.execute("""UPDATE orders SET status='REJECTED',result=?
                          WHERE status='PREVIEW' AND sent IS NULL""",
                       ("Preview invalidated after journal restore.",))
            db.execute("DELETE FROM market_latest")
            db.execute("DELETE FROM depth_latest")
            db.execute("DELETE FROM collector_health")
            db.execute("DROP TABLE qe_backup_manifest")
            db.commit()
        staged.chmod(0o600)
        destination.mkdir(mode=0o700)
        publish_file(staged,destination/staged.name)
        sync_directory(destination.parent)
    return {**info,"state_directory":str(destination),"submissions_paused":True,
            "restore_review_pending":mode != "paper"}


def resume(journal, venue, confirm_restored):
    from foundation import unverified_order_count
    from loss_limits import exchange_marker
    reviewing = journal.config("restore_review_pending") == "1"
    uid = None
    if reviewing:
        if not confirm_restored:
            raise Fault("Review post-backup exchange activity before running resume --confirm-restored.")
        uid = venue.identity()
    with journal.lock():
        if journal.config("restore_review_pending") == "1":
            if uid is None:
                raise Fault("Exchange restore review is pending.")
            if journal.config("account", uid) != uid:
                raise Fault("Restored journal belongs to a different exchange account.")
            if exchange_marker(journal)[1] or unverified_order_count(journal):
                raise Fault("Resolve pending restored orders and verify their fills before resuming.")
            journal.set("account", uid)
            journal.set("restore_review_pending", "0")
        journal.set("paused", "0")
    return {"mode":journal.mode,"submissions_paused":False}


def quote_contents(row):
    return row[0], row[1], row[2], Decimal(row[3]), Decimal(row[4]), row[5]


def depth_contents(row):
    payload = json.loads(row[4]) if isinstance(row[4],str) else row[4]
    return (*row[:4],payload)


def verify_archived(pg, scope, table, local, normalize):
    if not local:
        return
    archive = pg.execute(f"""SELECT * FROM {table} WHERE scope=%s
                            AND id=ANY(%s) ORDER BY id""",
                         (scope,[row[0] for row in local])).fetchall()
    if [normalize(tuple(row)) for row in local] != [normalize(row[1:]) for row in archive]:
        raise Fault(f"Archived rows differ from the local journal in {table}. No local data was removed.")


def prune_market(journal, dsn, keep_days, batch, apply=False):
    if keep_days < 1 or not 1 <= batch <= 10_000:
        raise Fault("Keep at least one day and choose a batch size from 1 to 10,000.")
    if not dsn:
        raise Fault("Set QE_POSTGRES_DSN to the archive's PostgreSQL connection string.")
    instance = journal.config("analytics_instance")
    if not instance:
        raise Fault("Export this journal to PostgreSQL before pruning.")
    import psycopg

    cutoff = time.time()-keep_days*86400
    scope = instance+":"+journal.mode
    try:
        with psycopg.connect(dsn, connect_timeout=5) as pg:
            quote_cursor = pg.execute("SELECT event_id FROM qe_cursors WHERE scope=%s",(scope,)).fetchone()
            depth_cursor = pg.execute("SELECT event_id FROM qe_depth_cursors WHERE scope=%s",(scope,)).fetchone()
            if quote_cursor is None or depth_cursor is None:
                raise Fault("No committed export cursor found for this journal at the configured archive.")
            quotes = journal.db.execute("""SELECT * FROM market_events WHERE id<=? AND received<?
                                           ORDER BY id LIMIT ?""",(quote_cursor[0],cutoff,batch)).fetchall()
            # Diffs received during snapshot fetch precede its saved row.
            # Keep the previous snapshot and the full tail needed to bridge the newer one.
            candidates = journal.db.execute("""SELECT d.* FROM depth_events d
                JOIN (
                    SELECT symbol,id AS anchor FROM (
                        SELECT symbol,id,row_number() OVER (PARTITION BY symbol ORDER BY id DESC) AS rank
                        FROM depth_events WHERE kind='snapshot' AND id<=? AND received<?
                    ) WHERE rank=2
                ) a
                  ON a.symbol=d.symbol AND d.id<a.anchor
                WHERE d.received<? ORDER BY d.id LIMIT ?""",(depth_cursor[0],cutoff,cutoff,batch))
            depth = []
            depth_bytes = 0
            with closing(candidates):
                for row in candidates:
                    depth_bytes += len(row["payload"].encode("utf-8"))
                    if depth_bytes > 16 * 1024 * 1024:
                        if not depth:
                            raise Fault("A depth event exceeds the archive verification batch size.")
                        break
                    depth.append(row)
            verify_archived(pg,scope,"qe_market_events",quotes,quote_contents)
            verify_archived(pg,scope,"qe_depth_events",depth,depth_contents)
    except psycopg.Error as error:
        raise Fault(f"PostgreSQL archive verification failed ({type(error).__name__}). No local data was removed.") from None

    removed = {}
    if apply:
        with journal.lock():
            if journal.config("analytics_instance") != instance:
                raise Fault("Journal export identity changed. Retry archive verification.")
            for table, rows in (("market_events",quotes), ("depth_events",depth)):
                result = journal.db.executemany(f"DELETE FROM {table} WHERE id=?",((r["id"],) for r in rows))
                removed[table] = result.rowcount
    return {"mode":journal.mode,"applied":apply,"retain_since":cutoff,
            "verified_batch":{"market_events":len(quotes),"depth_events":len(depth)},
            "removed_batch":removed}
