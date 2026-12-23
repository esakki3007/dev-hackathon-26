"""Find new Vision cases and validate them, at most MAX_CONCURRENT_CASES at a time.

There is no database trigger (no schema change is allowed), so "run when a case is inserted"
is a poll: cases with Status = UPLOADED and Product = VISION, oldest first. Each one is claimed
with a compare-and-set status update before any work starts, so two pollers (or two service
instances) never validate the same case: the loser's claim changes no row and it moves on.

Stale claims: a case left in VALIDATING longer than STALE_CLAIM_MINUTES (a crashed run) is put
back to UPLOADED, but only when [Case] has a last-modified time column to tell how old the
claim is. Without one, stale cases need a person (reported at startup).

With writes disabled the worker is a dry run: it claims nothing, changes nothing and handles
each case once per process."""

from __future__ import annotations

import logging
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

from app.core.exceptions import AppError, Conflict
from app.db.repository import CaseRepository
from app.db.validation_writer import RunHandle
from app.validation.pipeline import CaseProcessor, RunResult

log = logging.getLogger(__name__)


def _code(e: Exception) -> str:
    return e.code if isinstance(e, AppError) else type(e).__name__


class CaseRunner:
    """A bounded pool shared by the poller and POST /cases/{id}/validate. At most
    `max_concurrent` cases run at once; extra submissions wait in the pool's queue, so submit()
    never blocks the caller."""
 
    def __init__(self, processor: CaseProcessor, max_concurrent: int):
        self.processor = processor
        self._max = max_concurrent
        self._pool = ThreadPoolExecutor(max_workers=max_concurrent, thread_name_prefix="case")
        self._active: dict[str, tuple[Future, RunHandle | None]] = {}  # queued or running
        self._lock = threading.Lock()
 
    def busy(self, case_id: str) -> bool:
        with self._lock:
            return case_id in self._active
 
    def current(self, case_id: str) -> tuple[Future, RunHandle | None] | None:
        """The run of this case that is queued or running in this process, if any."""
        with self._lock:
            return self._active.get(case_id)
 
    def free_slots(self) -> int:
        with self._lock:
            return max(self._max - len(self._active), 0)
 
    def submit(self, case_id: str, handle: RunHandle | None) -> Future[RunResult | None]:
        """Queue the case. The caller has already claimed it in write mode."""
        with self._lock:
            future = self._pool.submit(self._run, case_id, handle)
            self._active[case_id] = (future, handle)
        return future
 
    def _run(self, case_id: str, handle: RunHandle | None) -> RunResult | None:
        try:
            res = self.processor.process(case_id, handle)
            log.info("case done: status=%s mode=%s", res.output.status, res.mode)
            return res
        except Exception as e:  # noqa: BLE001 - one case must never stop the pool
            log.error("case crashed: %s", _code(e))
            return None
        finally:
            with self._lock:
                self._active.pop(case_id, None)
 
    def shutdown(self, wait: bool = True) -> None:
        """Stop the pool. Claimed cases that never started are recorded as errors, so they are
        not left in VALIDATING."""
        with self._lock:
            pending = list(self._active.items())
        self._pool.shutdown(wait=wait, cancel_futures=True)
        for case_id, (future, handle) in pending:
            if future.cancelled() and handle is not None:
                try:
                    self.processor.writer.error(handle, "service stopped before the run started")
                except Exception as e:  # noqa: BLE001
                    log.error("could not release a queued case: %s", _code(e))
                with self._lock:
                    self._active.pop(case_id, None)


class ValidationWorker:
    def __init__(
        self,
        *,
        repo: CaseRepository,
        runner: CaseRunner,
        products: tuple[str, ...] = ("VISION",),
        stale_minutes: int = 30,
    ):
        self.repo, self.runner, self.products = repo, runner, products
        self.stale_minutes = stale_minutes
        self._seen: set[str] = set()  # dry run: each case once per process
        self._warned_no_product = False

    @property
    def _proc(self) -> CaseProcessor:
        return self.runner.processor

    def reclaim_stale(self) -> int:
        """Put stale VALIDATING cases back to UPLOADED. Returns how many were reset."""
        if not self._proc.write:
            return 0
        older = datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=self.stale_minutes)
        reset = 0
        for key in self._proc.writer.stale_case_keys(older, limit=20):
            if self.runner.busy(str(key)):
                continue
            if self._proc.writer.reset_stale(key):
                reset += 1
                log.warning("stale claim reset to the pickup status")
        return reset

    def run_once(self) -> list[Future]:
        """One poll: claim and submit as many new cases as there are free slots."""
        self.reclaim_stale()
        free = self.runner.free_slots()
        if free <= 0:
            return []
        if self.repo.case_product_column() is None:
            if not self._warned_no_product:
                log.error("[Case] has no Product column: VISION cannot be confirmed, not polling")
                self._warned_no_product = True
            return []
        status = self._proc.writer.statuses.uploaded
        # A dry run changes no status, so page past the cases this process has already seen.
        limit = min(free * 2 + (0 if self._proc.write else len(self._seen)), 1000)
        ids = self.repo.list_case_ids_with_status(status, limit, products=self.products)
        started: list[Future] = []
        for case_id in ids:
            if len(started) >= free:
                break
            if self.runner.busy(case_id) or (not self._proc.write and case_id in self._seen):
                continue
            handle = None
            if self._proc.write:
                try:
                    handle = self._proc.claim(case_id)
                except Conflict:
                    continue  # another worker claimed it first
                except Exception as e:  # noqa: BLE001
                    log.error("claim failed: %s", _code(e))
                    continue
            self._seen.add(case_id)
            started.append(self.runner.submit(case_id, handle))
        return started

    def run_forever(self, stop: threading.Event, interval: float) -> None:
        if self._proc.write and self.repo_has_no_modified_column():
            log.warning(
                "[Case] has no last-modified column: stale VALIDATING claims are not reclaimed"
            )
        while not stop.is_set():
            try:
                self.run_once()
            except Exception as e:  # noqa: BLE001 - keep polling after any failure
                log.error("poll failed: %s", _code(e))
            stop.wait(interval)

    def repo_has_no_modified_column(self) -> bool:
        try:
            return self.repo.case_modified_column() is None
        except AppError:
            return True
