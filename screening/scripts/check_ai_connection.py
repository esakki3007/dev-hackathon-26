"""Check the AI model connection from the values in .env (one tiny request, no documents).

    uv run python scripts/check_ai_connection.py

Prints PASS/FAIL for: the settings, the call, and structured JSON output. Shows the
provider, the deployment and the model name the service answered with. Secrets are never
printed. Exit code 0 only when every check passes. Sends no case data."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from app.core.config import Settings  # noqa: E402
from app.validation.factory import default_llm  # noqa: E402

SCHEMA = {
    "type": "object",
    "properties": {"status": {"type": "string"}},
    "required": ["status"],
    "additionalProperties": False,
}


def line(ok: bool, text: str) -> bool:
    print(f"{'PASS' if ok else 'FAIL'}  {text}")
    return ok


def main() -> int:
    try:
        s = Settings(_env_file=ROOT / ".env")
    except Exception as e:  # noqa: BLE001
        line(False, f"settings: {str(e).splitlines()[-1]}")
        return 1
    if not s.ai_enabled:
        line(False, "AI_ENABLED is false: no model is called")
        return 1
    line(True, f"provider={s.ai_provider} deployment/model={s.model_name}")
    llm = default_llm(s)
    t0 = time.monotonic()
    try:
        resp = llm.complete(  # type: ignore[union-attr]
            system="Answer with one JSON object.",
            messages=[{"role": "user", "content": 'Return {"status": "ok"} as JSON.'}],
            schema=SCHEMA,
        )
    except Exception as e:  # noqa: BLE001  never print the message: it may echo the request
        line(False, f"call failed: {type(e).__name__} (status {getattr(e, 'status_code', '-')})")
        return 1
    get = resp.get if isinstance(resp, dict) else lambda k, d=None: getattr(resp, k, d)
    text = "".join(
        (b.get("text", "") if isinstance(b, dict) else getattr(b, "text", ""))
        for b in get("content", []) or []
    )
    line(True, f"call answered in {time.monotonic() - t0:.1f}s by model {get('model')}")
    try:
        ok = json.loads(text).get("status") == "ok"
    except (json.JSONDecodeError, AttributeError):
        ok = False
    return 0 if line(ok, "structured JSON output") else 1


if __name__ == "__main__":
    raise SystemExit(main())
