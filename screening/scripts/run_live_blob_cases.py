"""Live Blob + live model dry run, for when Azure SQL is unreachable.

Reads the documents the dashboard uploaded to the real Azure Blob container, runs the real Python
extraction and the real Azure AI Foundry model, applies the rules and prints the BuildOutput
summary. SQL is replaced by an in-memory stand-in built from the blob names (the case row is not
read from Azure SQL), so this proves Blob -> extraction -> model -> rules -> JSON, not the SQL part.

Nothing is written anywhere in Azure: write=False, and the Blob client is wrapped so any upload
raises. Output JSON goes to local/live_blob_run/<case>/output.json.

    uv run python scripts/run_live_blob_cases.py            # every case folder in the container
    uv run python scripts/run_live_blob_cases.py --case <CaseId>
"""

from __future__ import annotations

import argparse
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

from run_mock_cases import fake_db  # noqa: E402
from tests.unit.validation.test_writer import CASE  # noqa: E402

from app.core.config import Settings  # noqa: E402
from app.db.repository import CaseRepository  # noqa: E402
from app.db.validation_writer import ValidationWriter  # noqa: E402
from app.extraction.service import ExtractionService  # noqa: E402
from app.storage.blob_client import BlobStorage  # noqa: E402
from app.validation.factory import default_llm  # noqa: E402
from app.validation.pipeline import CaseProcessor, OutputCache  # noqa: E402
from app.validation.rules_store import get_rules  # noqa: E402

OUT = ROOT / "local" / "live_blob_run"


class ReadOnlyBlobs:
    """The real BlobStorage, with every write refused."""

    def __init__(self, inner: BlobStorage, case_prefix: str):
        self._inner, self._prefix = inner, case_prefix

    def __getattr__(self, name):
        if name.startswith("upload"):
            raise RuntimeError("read-only run: Blob writes are disabled")
        return getattr(self._inner, name)

    def _real(self, name: str) -> str:
        # The stand-in case id is CASE; the real blobs live under the real case id.
        return name.replace(CASE, self._prefix, 1) if name.startswith(CASE) else name

    def download_bytes(self, name: str):
        return self._inner.download_bytes(self._real(name))

    def get_properties(self, name: str):
        return self._inner.get_properties(self._real(name))

    def open_stream(self, name: str):
        return self._inner.open_stream(self._real(name))


def list_cases(blobs: BlobStorage) -> dict[str, list[str]]:
    cases: dict[str, list[str]] = defaultdict(list)
    token = None
    while True:
        items, token = blobs.list_page(None, 500, token)
        for it in items:
            parts = it["name"].split("/")
            if len(parts) >= 3 and parts[1] != "outputs":
                cases[parts[0]].append(it["name"])
        if not token:
            return dict(cases)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--case", help="one real CaseId (blob folder)")
    args = ap.parse_args()

    s = Settings(_env_file=ROOT / ".env")
    if not s.ai_enabled:
        print("FAIL  AI_ENABLED is false in .env: no model would be called")
        return 1
    llm = default_llm(s)
    blobs = BlobStorage(s)
    print(f"Model: provider={s.ai_provider} deployment={s.model_name} (real call)")
    print(f"Blob container: {s.storage_container} (read only)")
    cases = list_cases(blobs)
    if args.case:
        cases = {args.case: cases.get(args.case, [])}
    if not cases:
        print("No case folders found in the container.")
        return 1

    failed = 0
    for real_id, names in sorted(cases.items()):
        print(f"\n=== case {real_id}: {len(names)} blob(s)")
        for n in names:
            print(f"   {n.split('/', 1)[1]}")
        stand_in = [n.replace(real_id, CASE, 1) for n in names]
        db = fake_db(stand_in, "")
        repo = CaseRepository(db)
        proc = CaseProcessor(
            repo=repo,
            blobs=ReadOnlyBlobs(blobs, real_id),
            extraction=ExtractionService(),
            store=get_rules(),
            writer=ValidationWriter(repo, db),
            llm=llm,
            write=False,
            cache=OutputCache(),
            products=("VISION",),
        )
        out = proc.process(CASE).output
        case_dir = OUT / real_id
        case_dir.mkdir(parents=True, exist_ok=True)
        (case_dir / "output.json").write_text(out.model_dump_json(indent=2), encoding="utf-8")
        ex = out.extraction
        print(f"   status {out.status}, outcome {out.outcome}")
        if ex:
            print(
                f"   model {ex.model_deployment}, tokens in {ex.input_tokens} / out "
                f"{ex.output_tokens}, error {ex.error}"
            )
            for note in ex.cleared:
                print(f"   evidence check: {note}")
        for p in out.prechecks:
            if p.result != "PASS":
                print(f"   {p.rule_id} {p.result}: {p.message[:200]}")
        vs = out.validation_summary
        print(
            f"   rules {vs['total_rules']}: pass {vs['passed_rules']}, fail {vs['failed_rules']}, "
            f"review {vs['review_required']} | field changes {len(out.field_changes)}"
        )
        print(f"   output: {case_dir / 'output.json'}")
        failed += out.status == "ERROR"
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
