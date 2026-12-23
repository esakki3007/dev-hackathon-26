import logging

import pytest
from pydantic import ValidationError

from app.core.config import Settings
from app.core.exceptions import InvalidRequest, RateLimited, Unauthorized
from app.core.logging import RedactingJsonFormatter
from app.core.security import RateLimiter, check_api_key, validate_blob_name


def _settings(**kw):
    return Settings(_env_file=None, **kw)


def test_missing_required_env(monkeypatch):
    monkeypatch.delenv("SQL_SERVER")
    with pytest.raises(ValidationError):
        _settings()


def test_secrets_not_in_repr():
    s = _settings()
    assert "pw-secret-1" not in repr(s) and "QUFBQQ" not in repr(s)
    assert "pw-secret-1" in s.secret_values()


def test_azure_alias(monkeypatch):
    monkeypatch.delenv("SQL_SERVER")
    monkeypatch.setenv("AZURE_SQL_SERVER", "alias.invalid")
    assert _settings().sql_server == "alias.invalid"


def test_bad_numeric_config(monkeypatch):
    monkeypatch.setenv("REQUEST_TIMEOUT_SECONDS", "0")
    with pytest.raises(ValidationError):
        _settings()


@pytest.mark.parametrize("name", ["a.pdf", "a/b/c.xlsx", "ünï/文件.pdf", "x" * 1024, "a b.pdf"])
def test_blob_name_ok(name):
    assert validate_blob_name(name) == name


@pytest.mark.parametrize(
    "name",
    [
        "",
        "../etc/passwd",
        "a/../b",
        "/abs",
        "a//b",
        "a/./b",
        "x" * 1025,
        "a\\b",
        "a\x00b",
        "a?b",
        "a#b",
        "a%2e%2e/b",
        "a/",
    ],
)
def test_blob_name_rejected(name):
    with pytest.raises(InvalidRequest):
        validate_blob_name(name)


def test_api_key():
    s = _settings()
    check_api_key(s, "test-key")
    for bad in (None, "", "wrong", "test-key "):
        with pytest.raises(Unauthorized):
            check_api_key(s, bad)


def test_prod_without_key_denied(monkeypatch):
    monkeypatch.delenv("APP_API_KEY")
    monkeypatch.setenv("APP_ENV", "production")
    with pytest.raises(Unauthorized):
        check_api_key(_settings(), "anything")


def test_dev_without_key_allowed(monkeypatch):
    monkeypatch.delenv("APP_API_KEY")
    check_api_key(_settings(), None)


def test_rate_limiter():
    class R:
        class client:  # noqa: N801
            host = "1.2.3.4"

    rl = RateLimiter(2)
    rl.check(R)
    rl.check(R)
    with pytest.raises(RateLimited):
        rl.check(R)


def test_log_redaction():
    f = RedactingJsonFormatter(["hunter2"])
    rec = logging.LogRecord("x", 20, "", 0, "pw=hunter2", (), None)
    assert "hunter2" not in f.format(rec)


def test_blob_auth_is_required(monkeypatch):
    monkeypatch.delenv("AZURE_STORAGE_CONNECTION_STRING")
    with pytest.raises(ValueError, match="AZURE_STORAGE_ACCOUNT_URL"):
        _settings()


def test_bad_outcome_precedence_fails_at_startup():
    with pytest.raises(ValueError, match="OUTCOME_PRECEDENCE"):
        _settings(outcome_precedence="KICK_OUT_MANUAL")


def test_safe_defaults():
    s = _settings()
    assert s.validation_write_enabled is False and s.ai_enabled is False
    assert s.validation_worker_enabled is False and s.max_concurrent_cases >= 1


def test_ai_enabled_without_a_key_fails_at_startup(monkeypatch):
    monkeypatch.delenv("AI_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    with pytest.raises(ValueError, match="AI_API_KEY"):
        _settings(ai_enabled=True)
    assert _settings(ai_enabled=True, ai_api_key="sk-test").ai_enabled is True
