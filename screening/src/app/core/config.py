from functools import lru_cache
from typing import Literal

from pydantic import AliasChoices, Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", extra="ignore", populate_by_name=True, env_ignore_empty=True
    )

    app_env: str = "development"
    app_api_key: SecretStr | None = None
    log_level: str = "INFO"
    request_timeout_seconds: int = Field(30, ge=1, le=300)
    rate_limit_per_minute: int = Field(120, ge=1)
    max_download_bytes: int = Field(100 * 1024 * 1024, ge=1)
    sql_max_concurrency: int = Field(10, ge=1, le=100)
    cors_origins: str = ""

    # Azure SQL (required).
    sql_server: str | None = Field(
        None, validation_alias=AliasChoices("SQL_SERVER", "AZURE_SQL_SERVER")
    )
    sql_database: str | None = Field(
        None, validation_alias=AliasChoices("SQL_DATABASE", "AZURE_SQL_DATABASE")
    )
    sql_user: str | None = Field(
        None, validation_alias=AliasChoices("SQL_USER", "AZURE_SQL_USERNAME")
    )
    sql_password: SecretStr | None = Field(
        None, validation_alias=AliasChoices("SQL_PASSWORD", "AZURE_SQL_PASSWORD")
    )
    # Documented for the spec only: mssql-python ships its own driver and does not read it.
    sql_driver: str = "ODBC Driver 18 for SQL Server"
    # Blob auth: the connection string when set, else the account URL + DefaultAzureCredential.
    storage_connection_string: SecretStr | None = Field(
        None, validation_alias="AZURE_STORAGE_CONNECTION_STRING"
    )
    storage_account_url: str | None = Field(None, validation_alias="AZURE_STORAGE_ACCOUNT_URL")
    storage_container: str | None = Field(
        None,
        validation_alias=AliasChoices("AZURE_STORAGE_CONTAINER", "AZURE_STORAGE_CONTAINER_NAME"),
    )

    # Extraction limits (optional; defaults keep behaviour bounded).
    extraction_max_pdf_pages: int = Field(500, ge=1, le=5000)
    extraction_max_sheet_cells: int = Field(50_000, ge=1, le=1_000_000)
    extraction_result_cache_size: int = Field(50, ge=1, le=1000)

    # LLM extraction (the only LLM step). The repo's Anthropic client is reused.
    # Off by default: case documents are sent to the model provider only when this is true.
    ai_enabled: bool = False
    # anthropic: the Anthropic SDK. azure_openai: an Azure AI Foundry chat deployment.
    ai_provider: Literal["anthropic", "azure_openai"] = "anthropic"
    azure_openai_endpoint: str | None = None
    azure_openai_api_key: SecretStr | None = None
    # Blank = the Foundry v1 API ({endpoint}/openai/v1/); set it for a dated API version.
    azure_openai_api_version: str | None = None
    azure_openai_deployment: str | None = Field(
        None,
        validation_alias=AliasChoices(
            "AZURE_OPENAI_EXTRACTION_DEPLOYMENT", "AZURE_OPENAI_DEPLOYMENT"
        ),
    )
    ai_model: str = "claude-opus-5-5"
    ai_effort: str = Field("high", pattern="^(low|medium|high|xhigh|max)$")
    ai_max_tokens: int = Field(32000, ge=1024, le=128000)
    ai_server_fallbacks: bool = True  # server-side refusal fallback (beta header)
    ai_api_key: SecretStr | None = Field(
        None, validation_alias=AliasChoices("AI_API_KEY", "ANTHROPIC_API_KEY")
    )
    llm_timeout_seconds: int = Field(120, ge=10, le=900)
    llm_max_retries: int = Field(2, ge=0, le=5)

    # Worker. The poller and the SQL / blob writes are OFF by default (dry run).
    validation_write_enabled: bool = False
    validation_worker_enabled: bool = False
    validation_audit_enabled: bool = True  # AuditLogs rows for each run
    output_blob_enabled: bool = True  # save BuildOutput JSON to {CaseId}/outputs/ when writing
    poll_interval_seconds: int = Field(
        30,
        ge=5,
        le=3600,
        validation_alias=AliasChoices("POLL_INTERVAL_SECONDS", "VALIDATION_POLL_SECONDS"),
    )
    max_concurrent_cases: int = Field(2, ge=1, le=16)
    stale_claim_minutes: int = Field(30, ge=5, le=1440)
    max_document_mb: int = Field(20, ge=1, le=500)
    # POST /case/{id}/validate waits this long for the run, then answers 202 and lets it finish.
    validate_wait_seconds: int = Field(120, ge=5, le=600)
    # Products processed, comma-separated. VISION -> Vision rules, DENTAL -> Dental rules, ALL ->
    # both. The reference documents define no Dental rules, so Dental is recorded NOT_EVALUATED.
    case_products: str = "VISION,ALL,DENTAL"
    outcome_precedence: str = ""  # blank = KICK_OUT > UW > ONBOARDER > COMPLETE (Q30)
    # Status words. ASSUMPTIONS until the table owner confirms them.
    status_uploaded: str = "UPLOADED"
    status_validating: str = "VALIDATING"
    status_review_pending: str = "REVIEW_PENDING"
    status_validation_failed: str = "VALIDATION_FAILED"
    status_error: str = "VALIDATION_ERROR"
    run_status_running: str = "RUNNING"
    run_status_completed: str = "COMPLETED"
    run_status_failed: str = "FAILED"

    @model_validator(mode="after")
    def _check(self) -> "Settings":
        missing = [
            n
            for n, v in (
                ("SQL_SERVER", self.sql_server),
                ("SQL_DATABASE", self.sql_database),
                ("SQL_USER", self.sql_user),
                ("SQL_PASSWORD", self.sql_password),
                ("AZURE_STORAGE_CONTAINER", self.storage_container),
            )
            if not v
        ]
        if missing:
            raise ValueError(f"Missing required settings: {', '.join(missing)}")
        if not self.storage_connection_string and not self.storage_account_url:
            raise ValueError(
                "Set AZURE_STORAGE_CONNECTION_STRING, or AZURE_STORAGE_ACCOUNT_URL "
                "(DefaultAzureCredential)"
            )
        if self.ai_enabled and self.ai_provider == "azure_openai":
            missing = [
                n
                for n, v in (
                    ("AZURE_OPENAI_ENDPOINT", self.azure_openai_endpoint),
                    ("AZURE_OPENAI_API_KEY", self.azure_openai_api_key),
                    ("AZURE_OPENAI_EXTRACTION_DEPLOYMENT", self.azure_openai_deployment),
                )
                if not v
            ]
            if missing:
                raise ValueError(f"AI_PROVIDER=azure_openai needs {', '.join(missing)}")
        elif self.ai_enabled and not self.ai_api_key:
            # Without a key every case would end in the error status; fail at startup instead.
            raise ValueError("AI_ENABLED=true needs AI_API_KEY (or ANTHROPIC_API_KEY)")
        from app.validation.constants import parse_precedence  # noqa: PLC0415

        parse_precedence(self.outcome_precedence)
        return self

    @property
    def is_production(self) -> bool:
        return self.app_env.lower() == "production"

    @property
    def llm_mode(self) -> str:
        """The provider when AI_ENABLED=true (anthropic | azure_openai). off: no model (cases end
        on the ERROR path with llm_not_configured)."""
        return self.ai_provider if self.ai_enabled else "off"

    @property
    def model_name(self) -> str | None:
        """The model or deployment that answers, for status output (never a secret)."""
        if not self.ai_enabled:
            return None
        return self.azure_openai_deployment if self.ai_provider == "azure_openai" else self.ai_model

    @property
    def products(self) -> tuple[str, ...]:
        return tuple(p.strip().upper() for p in self.case_products.split(",") if p.strip())

    @property
    def cors_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    def secret_values(self) -> list[str]:
        conn = (
            self.storage_connection_string.get_secret_value()
            if self.storage_connection_string
            else ""
        )
        vals = [self.sql_password.get_secret_value() if self.sql_password else "", conn]
        for part in conn.split(";"):
            if part.startswith("AccountKey="):
                vals.append(part.removeprefix("AccountKey="))
        if self.app_api_key:
            vals.append(self.app_api_key.get_secret_value())
        for key in (self.ai_api_key, self.azure_openai_api_key):
            if key:
                vals.append(key.get_secret_value())
        return [v for v in vals if v]


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
