"""Unit tests for environment secret literal redaction helpers."""

from workflow_platform.platform.secrets_redact import (
    collect_secret_values,
    redact_secret_text,
    redact_secret_values,
)


def test_collect_and_redact_secret_values(monkeypatch) -> None:
    monkeypatch.setenv("MY_API_KEY", "abcdef123456789")
    monkeypatch.setenv("SHORT_TOKEN", "short")
    monkeypatch.setenv("CUSTOM_REF_VALUE", "customsecret99")
    secrets = collect_secret_values(["env:CUSTOM_REF_VALUE", "literal-value", "env:MISSING_VAR"])
    assert "abcdef123456789" in secrets
    assert "short" not in secrets
    assert "customsecret99" in secrets
    assert "literal-value" not in secrets
    assert secrets == sorted(secrets, key=len, reverse=True)

    text = redact_secret_text("a abcdef123456789 b customsecret99", ["env:CUSTOM_REF_VALUE"])
    assert text == "a *** b ***"
    nested = redact_secret_values({"items": ["abcdef123456789", ("customsecret99",)]}, ["env:CUSTOM_REF_VALUE"])
    assert nested == {"items": ["***", ["***"]]}
