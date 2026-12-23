"""The JSON that POST /cases/{caseId}/validate returns: three fields.

  validationRunId  the ValidationRuns row of this run (null in dry-run mode: nothing is saved)
  status           the Cases status word the run ends with (STATUS_* in .env): review when the
                   run completed, blocked when a pre-check failed, validating while it still runs
  executionMode    VALIDATION_EXECUTION_MODE (DEMO_STUB by default), also written to
                   ValidationRuns.ExecutionMode

The full result (rules, field values, pre-checks) is in SQL and in the output JSON in Blob.
A technical error is an HTTP error with the usual {error:{code,message}} body.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class ValidateResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    validation_run_id: str | None = Field(None, alias="validationRunId")
    status: str
    execution_mode: str = Field(alias="executionMode")


def build_response(run_key: Any, status: str, execution_mode: str) -> ValidateResponse:
    return ValidateResponse(
        validation_run_id=None if run_key is None else str(run_key),
        status=status,
        execution_mode=execution_mode,
    )
