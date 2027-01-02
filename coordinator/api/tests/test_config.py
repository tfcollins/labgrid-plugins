from app.config import Settings


def test_defaults():
    s = Settings()
    assert s.session_ttl_hours == 24
    assert s.session_cookie_secure is False
    assert s.session_cookie_name == "lg_session"
    assert s.oidc_issuer_url is None
    assert s.oidc_client_id is None
    assert s.oidc_client_secret is None
    assert s.oidc_auto_provision is False


def test_env_overrides(monkeypatch):
    monkeypatch.setenv("LG_SESSION_TTL_HOURS", "12")
    monkeypatch.setenv("LG_SESSION_COOKIE_SECURE", "true")
    monkeypatch.setenv("LG_OIDC_ISSUER_URL", "https://idp.example/")
    monkeypatch.setenv("LG_OIDC_CLIENT_ID", "abc")
    monkeypatch.setenv("LG_OIDC_CLIENT_SECRET", "xyz")
    monkeypatch.setenv("LG_OIDC_AUTO_PROVISION", "true")
    s = Settings()
    assert s.session_ttl_hours == 12
    assert s.session_cookie_secure is True
    assert s.oidc_issuer_url == "https://idp.example/"
    assert s.oidc_client_id == "abc"
    assert s.oidc_client_secret == "xyz"
    assert s.oidc_auto_provision is True


def test_recording_defaults():
    s = Settings()
    assert s.recordings_dir == "/data/recordings"
    assert s.recording_retention_days == 30
    assert s.recording_max_bytes_per_place == 1024 * 1024 * 1024


def test_agent_is_off_by_default():
    s = Settings()
    assert s.agent_llm_url is None
    assert s.agent_llm_model is None
    assert s.agent_run_retention_days == 30
    # Nothing is pruned unless an operator asks for it.
    assert s.event_retention_days == 0
    assert s.health_run_retention_days == 0


def test_agent_env_overrides(monkeypatch):
    monkeypatch.setenv("LG_AGENT_LLM_URL", "http://llm.example.lan:8000/v1")
    monkeypatch.setenv("LG_AGENT_LLM_MODEL", "qwen3-coder-next")
    monkeypatch.setenv("LG_AGENT_LLM_API_KEY", "s3cret")
    monkeypatch.setenv("LG_EVENT_RETENTION_DAYS", "90")
    s = Settings()
    assert s.agent_llm_url == "http://llm.example.lan:8000/v1"
    assert s.agent_llm_model == "qwen3-coder-next"
    assert s.agent_llm_api_key.get_secret_value() == "s3cret"
    assert "s3cret" not in repr(s)
    assert s.event_retention_days == 90


def test_negative_retention_and_silly_step_limits_are_rejected(monkeypatch):
    import pytest
    from pydantic import ValidationError

    monkeypatch.setenv("LG_EVENT_RETENTION_DAYS", "-1")
    with pytest.raises(ValidationError):
        Settings()
    monkeypatch.delenv("LG_EVENT_RETENTION_DAYS")
    monkeypatch.setenv("LG_AGENT_MAX_STEPS", "0")
    with pytest.raises(ValidationError):
        Settings()
