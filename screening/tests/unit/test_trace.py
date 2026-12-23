import pytest

from app.api.trace import traced
from app.core.exceptions import NotFound


def test_traced_prints_status_and_reraises(capsys):
    @traced
    def ok(case_id: str):
        return {"id": case_id}

    @traced
    def missing(case_id: str):
        raise NotFound("no")

    assert ok(case_id="C1") == {"id": "C1"}
    with pytest.raises(NotFound):
        missing(case_id="C2")
    out = capsys.readouterr().out
    assert "[route] ok case=C1 start" in out and "-> ok" in out
    assert "[route] missing case=C2 -> 404 NotFound" in out
