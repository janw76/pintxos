"""Configuration: env vars > settings table > built-in defaults."""

from __future__ import annotations

import os
from pathlib import Path

# Keys are the env var names; values are the built-in defaults (None = optional).
DEFAULTS: dict[str, str | None] = {
    "PINTXOS_DATA_DIR": "./data",
    "ANTHROPIC_API_KEY": None,
    "OPENROUTER_API_KEY": None,
    # Optional Linkding bookmark manager: base address and API access token.
    "LINKDING_URL": None,
    "LINKDING_API_TOKEN": None,
    "PINTXOS_MODEL": "z-ai/glm-5.3-flash",
    "PINTXOS_POLL_MINUTES": "30",
    "PINTXOS_ITEMS_PER_FEED": "50",
    # Rows kept in the DB per feed; the oldest-inserted are pruned first. No UI field.
    "PINTXOS_KEEP_PER_FEED": "1000",
    # Default max summaries per feed per day for feeds without a budget of their own;
    # a per-feed value always wins; set it very high to effectively remove the cap.
    "PINTXOS_DAILY_BUDGET": "200",
    "PINTXOS_BASE_URL": None,
    # Model to retry with when the primary PINTXOS_MODEL summarize attempt fails.
    "PINTXOS_FALLBACK_MODEL": "deepseek/deepseek-v4-flash",
    # Any OpenAI-compatible server (Ollama, llama.cpp, vLLM, ...), used by "local:" models.
    "PINTXOS_LOCAL_LLM_URL": "http://127.0.0.1:11434/v1",
    # Optional bearer token for that server; most local servers need none.
    "PINTXOS_LOCAL_LLM_KEY": None,
    # Seconds; CPU inference is slow. Environment/DB only, no UI field.
    "PINTXOS_LOCAL_LLM_TIMEOUT": "300",
    # Set (by the app) when summarization is paused after repeated failures; None = not paused.
    "PINTXOS_PAUSED_UNTIL": None,
    "PINTXOS_PAUSED_SINCE": None,
    "PINTXOS_PAUSED_ERROR": None,
    "PINTXOS_FILTER_ADS": "0",
    "PINTXOS_AD_TITLE_PATTERNS": "",
    "PINTXOS_AD_KEEP_PATTERNS": "",
    # Append the extracted article text after each summary in the output feed.
    "PINTXOS_FULL_TEXT": "1",
    # Force the summarizer to keep the article's own language instead of English.
    "PINTXOS_RESPECT_LANGUAGE": "1",
    # Output-feed volume warning threshold, summaries per feed per day.
    "PINTXOS_WARN_AT": "100",
    # Stronger wording from here.
    "PINTXOS_WARN_HARD_AT": "180",
    # These two are environment-only (like PINTXOS_DATA_DIR): read directly by
    # pintxos/cli.py before the app/DB is touched, never via get_setting().
    "PINTXOS_HOST": "127.0.0.1",
    "PINTXOS_PORT": "8000",
    # Environment-only: curl_cffi browser profile used for all fetches; empty disables
    # impersonation. May be a comma-separated list of profiles, tried in order when a
    # request is challenged. The default names are curl_cffi aliases, each meaning the
    # newest profile of that browser it knows.
    "PINTXOS_IMPERSONATE": "chrome,safari,firefox",
}


def is_truthy(value: str | None) -> bool:
    """True if `value` looks like an enabled boolean flag ("1", "true", "yes", "on")."""
    return (value or "").strip().lower() in {"1", "true", "yes", "on"}


def get_setting(key: str, conn=None) -> str | None:
    """Resolve a setting: env var wins, then the settings table, then the default."""
    env = os.environ.get(key)
    if env:
        return env
    if conn is None and key != "PINTXOS_DATA_DIR":
        from pintxos.db import db  # lazy: db imports this module

        with db() as own:
            return get_setting(key, own)
    if conn is not None:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        if row is not None and row["value"]:
            return row["value"]
    return DEFAULTS.get(key)


# ponytail: data_dir()/db_path() are functions, not module constants, so PINTXOS_DATA_DIR
# stays overridable after import (tests monkeypatch it per-case). Ceiling: callers must
# call them each time instead of importing a DATA_DIR constant.
def data_dir() -> Path:
    """Data directory, created if missing."""
    path = Path(get_setting("PINTXOS_DATA_DIR"))
    path.mkdir(parents=True, exist_ok=True)
    return path


def db_path() -> Path:
    return data_dir() / "pintxos.db"
