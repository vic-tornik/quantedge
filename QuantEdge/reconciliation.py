"""Read-only recovery for dispatched exchange orders, with durable retry timing."""
import time

from engine import ACTIVE, TERMINAL, Desk
from exchange import VenueError
from foundation import set_health


def pending(journal):
    states = sorted(ACTIVE)
    params = ",".join("?" for _ in states)
    return [dict(row) for row in journal.db.execute(f"""
        SELECT o.id, o.status, COALESCE(r.attempts,0) AS attempts,
               COALESCE(r.retry_at,0) AS retry_at, r.detail
        FROM orders o LEFT JOIN order_recovery r ON r.ticket=o.id
        WHERE o.status IN ({params}) ORDER BY o.sent,o.rowid""", states)]


def reconcile(journal, venue):
    desk = Desk(journal, venue)
    if journal.mode != "paper":
        for item in pending(journal):
            now = time.time()
            if now < max(item["retry_at"], float(journal.config("recovery_throttle", "0"))):
                continue
            # Reserve one attempt across collectors. After a crash the lease expires.
            with journal.lock():
                if journal.row(item["id"])["status"] not in ACTIVE:
                    continue
                changed = journal.db.execute("""
                    INSERT INTO order_recovery VALUES(?,?,?,?)
                    ON CONFLICT(ticket) DO UPDATE SET attempts=excluded.attempts,
                    retry_at=excluded.retry_at,detail=excluded.detail
                    WHERE order_recovery.retry_at<=?""",
                    (item["id"], item["attempts"]+1, now+30, "Checking exchange", now))
                if not changed.rowcount:
                    continue
            delay = min(300, 2 ** min(item["attempts"]+1, 9))
            try:
                result = desk.status(item["id"])
                detail = result["status"]
                delay = 2
            except (ValueError, OSError, KeyError, TypeError, ArithmeticError) as err:
                detail = str(err) if isinstance(err, VenueError) else type(err).__name__
                if isinstance(err, VenueError) and err.status in (418, 429):
                    delay = max(delay, err.retry_after or 60)
                    journal.set("recovery_throttle", str(time.time()+delay))
            with journal.lock():
                if journal.row(item["id"])["status"] in TERMINAL:
                    journal.db.execute("DELETE FROM order_recovery WHERE ticket=?", (item["id"],))
                else:
                    journal.db.execute("UPDATE order_recovery SET detail=?,retry_at=? WHERE ticket=?",
                                       (detail, time.time()+delay, item["id"]))
    remaining = pending(journal)
    set_health(journal, "order recovery", "pending" if remaining else "clear",
               f"{len(remaining)} outstanding")
    return {"mode": journal.mode, "outstanding": remaining, "outstanding_count": len(remaining)}
