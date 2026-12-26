"""Background thread that runs scheduled transaction processing.

Single-process by design (the database is SQLite). It runs once at startup, which catches up on
anything missed while the server was down, then every FM_SCHEDULER_INTERVAL seconds.
Health is exposed through /healthz.
"""
import logging
import threading
import time
from datetime import timedelta

from sqlalchemy import delete

from . import config
from .db import AppliedOp, WriteSession, utcnow
from .services.recurrence import process_due

log = logging.getLogger("fm.scheduler")


class Scheduler(threading.Thread):
    def __init__(self, interval: int):
        super().__init__(name="fm-scheduler", daemon=True)
        self.interval = interval
        self._stop_evt = threading.Event()
        self.last_success: float | None = None
        self.last_error: str | None = None
        self.last_result: dict | None = None
        self.runs = 0

    def run_once(self) -> dict | None:
        started = time.monotonic()
        try:
            result = process_due(config.today())
            with WriteSession() as s:  # keep the idempotency table small
                s.execute(delete(AppliedOp).where(AppliedOp.created_at < utcnow() - timedelta(days=30)))
                s.commit()
            self.last_result, self.last_success, self.last_error = result, time.time(), None
            log.info("scheduled processing done", extra={
                "txs_created": result["created"], "rules_due": result["rules_due"],
                "failed": len(result["failed"]), "duration_ms": int((time.monotonic() - started) * 1000)})
            return result
        except Exception as e:
            self.last_error = repr(e)
            log.exception("scheduled processing crashed")
            return None
        finally:
            self.runs += 1

    def run(self):
        while True:
            self.run_once()
            if self._stop_evt.wait(self.interval):
                return

    def stop(self):
        self._stop_evt.set()

    def health(self) -> dict:
        age = None if self.last_success is None else int(time.time() - self.last_success)
        return {"runs": self.runs, "last_success_age_seconds": age, "last_error": self.last_error,
                "last_result": self.last_result,
                "stale": age is None or age > self.interval * 3}
