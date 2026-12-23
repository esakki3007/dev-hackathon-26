"""Worker and runner: concurrency limit, two pollers racing, dry run, stale claims."""

import threading
import time
from datetime import datetime
from types import SimpleNamespace as NS

from app.core.exceptions import Conflict
from app.db.repository import CaseRepository
from app.db.validation_writer import ValidationWriter
from app.db.write_guard import assert_write_allowed
from app.validation.worker import CaseRunner, ValidationWorker
from tests.unit.test_repository import col
from tests.unit.validation.test_writer import WriteDb

MODIFIED = [col("Case", "ModifiedAt", "datetime2", 9, "YES")]
PRODUCT = [col("Case", "Product", "nvarchar", 8, "YES", 20)]


class StatefulDb(WriteDb):
    """Applies Case status compare-and-set updates for real, under a lock."""

    def __init__(self, cases, case_extra=(), product=True, **kw):
        extra = [*case_extra, *(PRODUCT if product else [])]
        super().__init__(cases=cases, case_extra=extra, **kw)
        self.lock = threading.Lock()

    def write_transaction(self, statements, allow, must_change_one=()):
        for sql, _ in statements:
            assert_write_allowed(sql, allow)
        with self.lock:
            counts = []
            for i, (sql, params) in enumerate(statements):
                n = 1
                if sql.startswith("UPDATE [dbo].[Case]"):
                    new, key, expected = params[0], params[-2], params[-1]
                    n = int(self.cases.get(key) == expected)
                    if n:
                        self.cases[key] = new
                if i in must_change_one and n != 1:
                    raise Conflict("Case status changed during validation; nothing was written")
                counts.append(n)
            self.writes.extend(statements)
            return counts


class StubProc:
    def __init__(self, db, write=True, delay=0.01):
        self.repo = CaseRepository(db)
        self.writer = ValidationWriter(self.repo, db)
        self.write, self.delay = write, delay
        self.processed: list[str] = []
        self.running = self.peak = 0
        self.lock = threading.Lock()

    def claim(self, case_id, expected=None):
        return self.writer.start(case_id, expected)

    def process(self, case_id, handle):
        with self.lock:
            self.processed.append(case_id)
            self.running += 1
            self.peak = max(self.peak, self.running)
        time.sleep(self.delay)
        with self.lock:
            self.running -= 1
        return NS(output=NS(status="COMPLETED"), mode="WRITTEN" if self.write else "DRY_RUN")


def drain(*workers, rounds=30):
    futures = []
    for _ in range(rounds):
        batch: list = []
        threads = [
            threading.Thread(target=lambda w=w, out=batch: out.extend(w.run_once()))
            for w in workers
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        futures += batch
        if not batch and all(not w.runner._active for w in workers):  # noqa: SLF001
            break
        time.sleep(0.005)
    for f in futures:
        f.result(timeout=5)


def test_two_pollers_never_validate_the_same_case():
    db = StatefulDb({f"C{i}": "UPLOADED" for i in range(12)})
    a, b = StubProc(db), StubProc(db)
    wa = ValidationWorker(repo=a.repo, runner=CaseRunner(a, 3))
    wb = ValidationWorker(repo=b.repo, runner=CaseRunner(b, 3))
    drain(wa, wb)
    done = a.processed + b.processed
    assert sorted(done) == sorted(f"C{i}" for i in range(12))  # each exactly once
    assert all(s == "VALIDATING" for s in db.cases.values())  # stub never finishes the run


def test_runner_respects_max_concurrent_cases():
    db = StatefulDb({f"C{i}": "UPLOADED" for i in range(8)})
    proc = StubProc(db, delay=0.05)
    worker = ValidationWorker(repo=proc.repo, runner=CaseRunner(proc, 2))
    first = worker.run_once()
    assert len(first) == 2
    drain(worker)
    assert proc.peak <= 2 and len(proc.processed) == 8


def test_dry_run_claims_nothing_and_handles_each_case_once():
    db = StatefulDb({"C1": "UPLOADED", "C2": "UPLOADED"})
    proc = StubProc(db, write=False)
    worker = ValidationWorker(repo=proc.repo, runner=CaseRunner(proc, 4))
    drain(worker)
    drain(worker)
    assert sorted(proc.processed) == ["C1", "C2"] and not db.writes


def test_stale_claims_are_reset_when_case_has_a_modified_column():
    db = StatefulDb({"C1": "VALIDATING"}, case_extra=MODIFIED)
    proc = StubProc(db)
    worker = ValidationWorker(repo=proc.repo, runner=CaseRunner(proc, 1), stale_minutes=30)
    assert worker.reclaim_stale() == 1 and db.cases["C1"] == "UPLOADED"


def test_no_modified_column_means_no_stale_reclaim():
    db = StatefulDb({"C1": "VALIDATING"})
    proc = StubProc(db)
    worker = ValidationWorker(repo=proc.repo, runner=CaseRunner(proc, 1))
    assert worker.reclaim_stale() == 0 and worker.repo_has_no_modified_column()
    assert proc.writer.stale_case_keys(datetime(2030, 1, 1), 5) == []


def test_a_crashing_case_does_not_stop_the_runner():
    db = StatefulDb({"C1": "UPLOADED"})
    proc = StubProc(db)
    proc.process = lambda *_: (_ for _ in ()).throw(RuntimeError("boom"))
    runner = CaseRunner(proc, 1)
    assert runner.submit("C1", None).result(timeout=5) is None
    assert runner.free_slots() == 1 and not runner.busy("C1")


def test_run_forever_stops_on_the_event():
    db = StatefulDb({})
    proc = StubProc(db)
    worker = ValidationWorker(repo=proc.repo, runner=CaseRunner(proc, 1))
    stop = threading.Event()
    t = threading.Thread(target=worker.run_forever, args=(stop, 0.01))
    t.start()
    time.sleep(0.05)
    stop.set()
    t.join(timeout=2)
    assert not t.is_alive()


def test_no_product_column_means_no_polling():
    db = StatefulDb({"C1": "UPLOADED"}, product=False)
    proc = StubProc(db)
    worker = ValidationWorker(repo=proc.repo, runner=CaseRunner(proc, 2))
    assert worker.run_once() == [] and worker.run_once() == []
    assert db.cases["C1"] == "UPLOADED"


def test_dry_run_pages_past_cases_already_seen():
    db = StatefulDb({f"C{i:02d}": "UPLOADED" for i in range(10)})
    proc = StubProc(db, write=False, delay=0)
    worker = ValidationWorker(repo=proc.repo, runner=CaseRunner(proc, 1))
    drain(worker, rounds=40)
    assert sorted(proc.processed) == [f"C{i:02d}" for i in range(10)]


def test_submit_never_blocks_when_the_pool_is_full():
    db = StatefulDb({})
    proc = StubProc(db, delay=0.2)
    runner = CaseRunner(proc, 1)
    start = time.time()
    futures = [runner.submit(f"C{i}", None) for i in range(3)]
    assert time.time() - start < 0.1 and runner.free_slots() == 0
    for f in futures:
        f.result(timeout=5)
    assert proc.peak == 1 and runner.free_slots() == 1


def test_shutdown_records_an_error_for_queued_claimed_cases():
    db = StatefulDb({"C1": "UPLOADED", "C2": "UPLOADED"})
    proc = StubProc(db, delay=0.3)
    runner = CaseRunner(proc, 1)
    runner.submit("C1", proc.claim("C1"))
    runner.submit("C2", proc.claim("C2"))  # queued behind C1
    time.sleep(0.05)
    runner.shutdown(wait=True)
    assert db.cases["C2"] == "VALIDATION_ERROR"
    assert proc.processed == ["C1"]
