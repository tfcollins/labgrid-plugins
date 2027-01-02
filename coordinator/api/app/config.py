from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    coordinator_address: str = "coordinator:20408"
    api_name: str = "web-dashboard"
    database_path: str = "/data/coordinator_history.db"
    board_catalog_path: str = "/app/board_catalog.yaml"
    deployment_token: str | None = None

    session_ttl_hours: int = 24
    session_cookie_name: str = "lg_session"
    session_cookie_secure: bool = False

    oidc_issuer_url: str | None = None
    oidc_client_id: str | None = None
    oidc_client_secret: str | None = None
    oidc_auto_provision: bool = False
    ldap_url: str | None = None
    ldap_base_dn: str | None = None
    ldap_user_attribute: str = "uid"
    ldap_bind_dn: str | None = None
    ldap_bind_password: SecretStr | None = None
    ldap_ca_bundle: str | None = None
    # Allow a plain ldap:// bind with no StartTLS. Only for a directory on a trusted
    # network (for example lldap inside the cluster); the default requires TLS.
    ldap_allow_plaintext: bool = False

    # Default for how long a place may stay acquired before it is released for
    # its holder; 0 turns the limit off. The dashboard can change it later, and
    # a value saved there wins over this one.
    place_max_hold_seconds: int = 8 * 3600

    recordings_dir: str = "/data/recordings"
    recording_retention_days: int = 30
    recording_max_bytes_per_place: int = 1024 * 1024 * 1024

    # NetBox lookup for the place detail page; off unless url and token are set.
    netbox_url: str | None = None
    netbox_token: str | None = None
    netbox_public_url: str | None = None  # base for links shown to browsers; defaults to url
    netbox_verify: bool = True  # False skips TLS certificate checks
    netbox_ca_bundle: str | None = None  # CA file for a NetBox behind an internal CA
    netbox_cache_ttl_seconds: int = 60

    # Lab agent: predefined check and cleanup tasks run by a model behind an
    # OpenAI-compatible endpoint (for example a local vLLM). Off unless the URL
    # and the model name are set.
    agent_llm_url: str | None = None  # e.g. http://llm.example.lan:8000/v1
    agent_llm_model: str | None = None
    agent_llm_api_key: SecretStr | None = None
    agent_llm_timeout_seconds: float = 120.0  # one model call
    agent_max_steps: int = 30  # model turns per run
    agent_run_timeout_seconds: float = 900.0  # a whole run
    agent_run_retention_days: int = 30
    # Retention the agent's cleanup task applies; 0 keeps everything.
    event_retention_days: int = 0
    health_run_retention_days: int = 0

    recovery_upload_dir: str = "/data/recovery-uploads"
    recovery_upload_max_bytes: int = 16 * 1024 * 1024 * 1024
    recovery_release_cache_dir: str = "/data/kuiper-releases"

    model_config = {"env_prefix": "LG_"}

    @field_validator(
        "agent_run_retention_days", "event_retention_days", "health_run_retention_days"
    )
    @classmethod
    def _check_retention_days(cls, value: int) -> int:
        if value < 0:
            raise ValueError("retention must be 0 (keep everything) or a number of days")
        return value

    @field_validator("agent_max_steps")
    @classmethod
    def _check_agent_max_steps(cls, value: int) -> int:
        if not 1 <= value <= 200:
            raise ValueError("agent_max_steps must be between 1 and 200")
        return value

    @field_validator("place_max_hold_seconds")
    @classmethod
    def _check_place_max_hold_seconds(cls, value: int) -> int:
        # Same bounds as a limit set through the API: a typo such as 8 (meaning
        # hours) would otherwise release every place after eight seconds.
        from .places.hold_limits import validate_hold_seconds

        return validate_hold_seconds(value)


settings = Settings()
