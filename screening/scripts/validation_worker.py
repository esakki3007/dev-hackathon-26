"""Run the validation worker outside the API.

  uv run python scripts/validation_worker.py --once            # one poll, dry run (no writes)
  uv run python scripts/validation_worker.py --loop            # poll until Ctrl+C, dry run
  uv run python scripts/validation_worker.py --once --write    # claim, validate and RECORD

--write needs VALIDATION_WRITE_ENABLED=true in .env as well, so a command line alone cannot
turn writes on. Output never contains secrets or document text."""

from __future__ import annotations

import argparse
import logging
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from app.core.config import get_settings  # noqa: E402
from app.core.logging import setup_logging  # noqa: E402
from app.db.repository import CaseRepository  # noqa: E402
from app.extraction.base import ExtractionLimits  # noqa: E402
from app.extraction.service import ExtractionService  # noqa: E402
from app.validation.factory import (  # noqa: E402
    build_blob_storage,
    build_database,
    build_processor,
    build_runner,
    build_worker,
)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--once", action="store_true")
    mode.add_argument("--loop", action="store_true")
    ap.add_argument("--write", action="store_true", help="record results (also needs the env flag)")
    args = ap.parse_args()

    s = get_settings()
    if args.write and not s.validation_write_enabled:
        print("Refused: --write also needs VALIDATION_WRITE_ENABLED=true in .env", file=sys.stderr)
        return 2
    s = s.model_copy(update={"validation_write_enabled": args.write})
    setup_logging(s.log_level, s.secret_values())
    logging.getLogger().setLevel(logging.INFO)

    sql, blobs = build_database(s), build_blob_storage(s)
    repo = CaseRepository(sql)
    extraction = ExtractionService(
        ExtractionLimits(
            max_pdf_pages=s.extraction_max_pdf_pages, max_sheet_cells=s.extraction_max_sheet_cells
        )
    )
    processor = build_processor(s, repo=repo, sql=sql, blobs=blobs, extraction=extraction)
    runner = build_runner(s, processor)
    worker = build_worker(s, repo=repo, runner=runner)
    print(f"mode={'WRITE' if args.write else 'DRY RUN'} llm={'on' if s.ai_enabled else 'off'}")
    try:
        if args.once:
            for f in worker.run_once():
                res = f.result()
                if res is None:
                    print("case crashed (see log)")
                else:
                    o = res.output
                    print(f"{o.case_id}: {o.status} {o.outcome or ''} {res.mode}")
        else:
            stop = threading.Event()
            try:
                worker.run_forever(stop, s.poll_interval_seconds)
            except KeyboardInterrupt:
                stop.set()
    finally:
        runner.shutdown()
        blobs.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
