"""Environment-only configuration for the Juus Companion server."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote

_PLACEHOLDER_MARKERS = ("example.invalid", "replace-with", "placeholder", "changeme")
_DEFAULT_CORS_ORIGINS = (
    "http://127.0.0.1:5173",
    "http://localhost:5173",
    "http://127.0.0.1:8000",
    "http://localhost:8000",
)


class ConfigurationError(ValueError):
    """Raised when required server configuration is absent."""


def _usable_value(raw: str) -> str:
    value = raw.strip()
    if not value:
        return ""
    lowered = value.lower()
    if any(marker in lowered for marker in _PLACEHOLDER_MARKERS):
        return ""
    return value


def _parse_int(values: Mapping[str, str], name: str, default: int, *, minimum: int = 0) -> int:
    raw = values.get(name, "").strip()
    if not raw:
        return default
    try:
        parsed = int(raw)
    except ValueError as exc:
        raise ConfigurationError(f"{name} must be an integer, got {raw!r}") from exc
    if parsed < minimum:
        raise ConfigurationError(f"{name} must be >= {minimum}, got {parsed}")
    return parsed


def _parse_float(
    values: Mapping[str, str], name: str, default: float, *, minimum: float = 0.0
) -> float:
    raw = values.get(name, "").strip()
    if not raw:
        return default
    try:
        parsed = float(raw)
    except ValueError as exc:
        raise ConfigurationError(f"{name} must be a number, got {raw!r}") from exc
    if parsed < minimum:
        raise ConfigurationError(f"{name} must be >= {minimum}, got {parsed}")
    return parsed


def _parse_cors_origins(values: Mapping[str, str]) -> tuple[str, ...]:
    raw = values.get("JUUS_CORS_ORIGINS", "").strip()
    if not raw:
        return _DEFAULT_CORS_ORIGINS
    origins = tuple(item.strip() for item in raw.split(",") if item.strip())
    return origins or _DEFAULT_CORS_ORIGINS


def sqlite_path_from_url(database_url: str) -> str:
    """Resolve a ``sqlite:///...`` URL or raw path into a SQLite connection target."""
    raw = database_url.strip()
    if not raw or raw in {":memory:", "sqlite:///:memory:", "sqlite://"}:
        return ":memory:"
    if raw.startswith("sqlite:///"):
        path_part = unquote(raw.removeprefix("sqlite:///"))
        return path_part or ":memory:"
    if raw.startswith("sqlite://"):
        path_part = unquote(raw.removeprefix("sqlite://"))
        return path_part or ":memory:"
    return raw


@dataclass(frozen=True, slots=True)
class Settings:
    """Runtime settings loaded from environment variables.

    Secrets are deliberately accepted only from the environment. The example
    values live in ``.env.example`` and are not used as runtime fallbacks.
    """

    environment: str
    model_base_url: str
    model_api_key: str
    model_name: str
    database_url: str
    avatars_dir: str = "data/avatars"
    debounce_ms: int = 1200
    typing_ms_per_char: float = 35.0
    max_bubbles: int = 4
    max_bubble_chars: int = 40
    model_timeout_seconds: float = 45.0
    host: str = "127.0.0.1"
    port: int = 8000
    cors_origins: tuple[str, ...] = _DEFAULT_CORS_ORIGINS
    timezone: str = "UTC"
    schedule_seed: str = "juus-v0.5"
    ntfy_base_url: str = ""
    ntfy_topic: str = ""
    ntfy_token: str = ""
    ntfy_timeout_seconds: float = 10.0
    azurpilot_mcp_url: str = ""
    azurpilot_mcp_token: str = ""
    azurpilot_instance: str = "alas"
    azurpilot_timeout_seconds: float = 8.0
    azurpilot_inspect_interval_seconds: float = 0.0
    azurpilot_oil_low_threshold: int = 1000
    azurpilot_coin_low_threshold: int = 5000
    chronicle_api_url: str = ""
    chronicle_api_token: str = ""
    chronicle_summary_file: str = ""
    chronicle_timeout_seconds: float = 5.0

    @property
    def gateway_configured(self) -> bool:
        return bool(_usable_value(self.model_base_url))

    @property
    def ntfy_configured(self) -> bool:
        return bool(_usable_value(self.ntfy_base_url) and _usable_value(self.ntfy_topic))

    @property
    def azurpilot_configured(self) -> bool:
        return bool(_usable_value(self.azurpilot_mcp_url))

    @property
    def chronicle_configured(self) -> bool:
        return bool(
            _usable_value(self.chronicle_api_url) or _usable_value(self.chronicle_summary_file)
        )

    @property
    def sqlite_path(self) -> str:
        return sqlite_path_from_url(self.database_url)

    @property
    def avatars_path(self) -> Path:
        return Path(self.avatars_dir)

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> Settings:
        """Build strict settings from ``environ`` or the process environment."""
        values = os.environ if environ is None else environ
        required = {
            "JUUS_MODEL_BASE_URL": values.get("JUUS_MODEL_BASE_URL", "").strip(),
            "JUUS_MODEL_API_KEY": values.get("JUUS_MODEL_API_KEY", "").strip(),
        }
        missing = [name for name, value in required.items() if not value]
        if missing:
            missing_text = ", ".join(missing)
            raise ConfigurationError(f"Missing required environment variables: {missing_text}")

        return cls._build(
            values,
            model_base_url=required["JUUS_MODEL_BASE_URL"],
            model_api_key=required["JUUS_MODEL_API_KEY"],
        )

    @classmethod
    def from_env_lenient(cls, environ: Mapping[str, str] | None = None) -> Settings:
        """Build settings allowing optional or Magpie/OpenAI-compatible gateway variables.

        The server can still boot for browsing characters, history, groups, and settings
        even before a model gateway is configured. URL and API key stay paired to the
        same source prefix so one gateway's credential is never sent to another endpoint.
        """
        values = os.environ if environ is None else environ
        model_base_url = ""
        model_api_key = ""
        for url_var, key_var in (
            ("JUUS_MODEL_BASE_URL", "JUUS_MODEL_API_KEY"),
            ("MAGPIE_BASE_URL", "MAGPIE_API_KEY"),
            ("OPENAI_BASE_URL", "OPENAI_API_KEY"),
        ):
            candidate_url = _usable_value(values.get(url_var, ""))
            if candidate_url:
                model_base_url = candidate_url
                model_api_key = _usable_value(values.get(key_var, ""))
                break

        return cls._build(
            values,
            model_base_url=model_base_url,
            model_api_key=model_api_key,
        )

    @classmethod
    def _build(
        cls,
        values: Mapping[str, str],
        *,
        model_base_url: str,
        model_api_key: str,
    ) -> Settings:
        model_name = (
            values.get("JUUS_MODEL_NAME", "").strip()
            or values.get("MAGPIE_MODEL", "").strip()
            or values.get("OPENAI_MODEL", "").strip()
            or "replace-me"
        )
        max_bubbles = _parse_int(values, "JUUS_MAX_BUBBLES", 4, minimum=1)
        if max_bubbles > 4:
            raise ConfigurationError(f"JUUS_MAX_BUBBLES must be <= 4, got {max_bubbles}")
        return cls(
            environment=values.get("JUUS_ENV", "development").strip() or "development",
            model_base_url=model_base_url,
            model_api_key=model_api_key,
            model_name=model_name,
            database_url=values.get("JUUS_DATABASE_URL", "sqlite:///data/juus.sqlite3").strip()
            or "sqlite:///data/juus.sqlite3",
            avatars_dir=values.get("JUUS_AVATARS_DIR", "data/avatars").strip() or "data/avatars",
            debounce_ms=_parse_int(values, "JUUS_DEBOUNCE_MS", 1200, minimum=0),
            typing_ms_per_char=_parse_float(values, "JUUS_TYPING_MS_PER_CHAR", 35.0, minimum=0.0),
            max_bubbles=max_bubbles,
            max_bubble_chars=_parse_int(values, "JUUS_MAX_BUBBLE_CHARS", 40, minimum=1),
            model_timeout_seconds=_parse_float(
                values, "JUUS_MODEL_TIMEOUT_SECONDS", 45.0, minimum=0.1
            ),
            host=values.get("JUUS_HOST", "127.0.0.1").strip() or "127.0.0.1",
            port=_parse_int(values, "JUUS_PORT", 8000, minimum=1),
            cors_origins=_parse_cors_origins(values),
            timezone=values.get("JUUS_TIMEZONE", "UTC").strip() or "UTC",
            schedule_seed=values.get("JUUS_SCHEDULE_SEED", "juus-v0.5").strip() or "juus-v0.5",
            ntfy_base_url=_usable_value(values.get("JUUS_NTFY_BASE_URL", "")),
            ntfy_topic=_usable_value(values.get("JUUS_NTFY_TOPIC", "")),
            ntfy_token=_usable_value(values.get("JUUS_NTFY_TOKEN", "")),
            ntfy_timeout_seconds=_parse_float(
                values, "JUUS_NTFY_TIMEOUT_SECONDS", 10.0, minimum=0.1
            ),
            azurpilot_mcp_url=_usable_value(values.get("JUUS_AZURPILOT_MCP_URL", "")),
            azurpilot_mcp_token=_usable_value(values.get("JUUS_AZURPILOT_MCP_TOKEN", "")),
            azurpilot_instance=values.get("JUUS_AZURPILOT_INSTANCE", "").strip() or "alas",
            azurpilot_timeout_seconds=_parse_float(
                values, "JUUS_AZURPILOT_TIMEOUT_SECONDS", 8.0, minimum=0.1
            ),
            azurpilot_inspect_interval_seconds=_parse_float(
                values, "JUUS_AZURPILOT_INSPECT_INTERVAL_SECONDS", 0.0, minimum=0.0
            ),
            azurpilot_oil_low_threshold=_parse_int(
                values, "JUUS_AZURPILOT_OIL_LOW_THRESHOLD", 1000, minimum=0
            ),
            azurpilot_coin_low_threshold=_parse_int(
                values, "JUUS_AZURPILOT_COIN_LOW_THRESHOLD", 5000, minimum=0
            ),
            chronicle_api_url=_usable_value(values.get("JUUS_CHRONICLE_API_URL", "")),
            chronicle_api_token=_usable_value(values.get("JUUS_CHRONICLE_API_TOKEN", "")),
            chronicle_summary_file=_usable_value(values.get("JUUS_CHRONICLE_SUMMARY_FILE", "")),
            chronicle_timeout_seconds=_parse_float(
                values, "JUUS_CHRONICLE_TIMEOUT_SECONDS", 5.0, minimum=0.1
            ),
        )
