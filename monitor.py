"""Register baselines, recheck due pages and persist each comparison atomically."""

import logging
import os
import time
from datetime import timedelta
from threading import Event, Thread

from comparison import compare_result
from fetch import FetchStopped, Snapshot, fetch_page
from storage import Page, PageCheck, Revision, database, initialize, page_status, utcnow


CHECK_INTERVAL_SECONDS = int(os.getenv("CHECK_INTERVAL_SECONDS", "3600"))
QUEUE_LIMIT = int(os.getenv("QUEUE_LIMIT", "200"))
if min(CHECK_INTERVAL_SECONDS, QUEUE_LIMIT) < 1:
    raise ValueError("CHECK_INTERVAL_SECONDS и QUEUE_LIMIT должны быть положительными")

WORKER_LOCK = 64135211
log = logging.getLogger(__name__)


class Monitor:
    def __init__(self, fetch=None, clock=utcnow):
        self.fetch = fetch
        self.clock = clock
        self.stopping = Event()
        self.thread = None

    def register(self, url):
        with database.connection_context():
            existing = page_status(Page.url == url)
            if existing:
                return existing
        snapshot = self.fetch(url) if self.fetch else fetch_page(url, registering=True)
        recorded = self.clock()
        with database.connection_context():
            # Concurrent registrations converge on the same baseline.
            (Page.insert(url=url, base_url=snapshot.base_url, dom=snapshot.html, source_html=snapshot.source,
                         created_at=recorded, last_written_at=recorded,
                         next_check_at=recorded + timedelta(seconds=CHECK_INTERVAL_SECONDS))
             .on_conflict_ignore().as_rowcount().execute())
            return page_status(Page.url == url)

    def check(self, page_id, interval):
        page = Page.get_by_id(page_id)
        started = time.monotonic()
        try:
            current = self.fetch(page.url) if self.fetch else fetch_page(page.url, stopping=self.stopping)
            result = compare_result(Snapshot(page.dom, page.base_url), current)
        except FetchStopped:
            return  # Leave the check due for the next startup.
        except Exception as error:
            log.warning("Ошибка проверки страницы %s (%s) за %.2f с: %s",
                        page_id, page.url, time.monotonic() - started, error)
            result = None
            updates = {"last_error": str(error).replace("\0", "")[:2000]}
        else:
            updates = {"dom": current.html, "base_url": current.base_url,
                       "source_html": current.source, "last_error": None}
        finished = self.clock()
        if updates["last_error"] is None:
            updates["last_written_at"] = finished
        with database.atomic():
            revision = None
            if result is not None and result.changed:
                revision = Revision.create(page=page.id, previous_at=page.last_written_at, captured_at=finished,
                                           before_source=page.source_html, after_source=current.source,
                                           report=result.html)
                updates["report"] = None  # The latest changed report is now in the history.
            PageCheck.create(page=page.id, checked_at=finished, changed=result.changed if result else None,
                             error=updates["last_error"], revision=revision)
            Page.update(**updates, last_attempt_at=finished, next_check_at=finished + interval
                        ).where(Page.id == page_id).execute()

    def run_batch(self):
        with database.connection_context():
            # Session-scoped ownership. A crash releases the lock and leaves all
            # uncommitted checks due. No per-page locks span a network request.
            owner, = database.execute_sql("SELECT pg_try_advisory_lock(%s)", (WORKER_LOCK,)).fetchone()
            if not owner:
                return 0
            try:
                due = list(Page.select(Page.id).where(Page.next_check_at <= self.clock())
                           .order_by(Page.next_check_at, Page.id).limit(QUEUE_LIMIT).scalars())
                factor = 2 if len(due) == QUEUE_LIMIT else 1
                interval = timedelta(seconds=CHECK_INTERVAL_SECONDS * factor)
                for page_id in due:
                    if self.stopping.is_set():
                        break
                    self.check(page_id, interval)
                return len(due)
            finally:
                database.execute_sql("SELECT pg_advisory_unlock(%s)", (WORKER_LOCK,))

    def loop(self):
        while not self.stopping.is_set():
            try:
                if self.run_batch():
                    continue
            except Exception:
                log.exception("Ошибка фоновой проверки")
            self.stopping.wait(1)

    def start(self):
        initialize()
        self.stopping.clear()
        self.thread = Thread(target=self.loop, name="pagewatch-checks")
        self.thread.start()

    def stop(self):
        self.stopping.set()
        self.thread.join()
