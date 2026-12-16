import pytest

from pintxos.config import data_dir

# Well into the future so cookies are never seen as expired.
FUTURE_EXPIRY = 4102444800  # 2100-01-01T00:00:00Z


@pytest.fixture(autouse=True)
def _isolated_data_dir(tmp_path, monkeypatch):
    """Every test gets its own PINTXOS_DATA_DIR so nothing touches ./data."""
    monkeypatch.setenv("PINTXOS_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("LINKDING_URL", raising=False)
    monkeypatch.delenv("LINKDING_API_TOKEN", raising=False)
    monkeypatch.setenv("PINTXOS_NO_SCHEDULER", "1")  # never start a real poller in tests
    # A developer's shell env can pin these; strip them so default-behavior tests
    # (filter off, no extra patterns) aren't at the mercy of the ambient environment.
    # Also strip the full-text/respect-language toggles for the same reason.
    monkeypatch.delenv("PINTXOS_FILTER_ADS", raising=False)
    monkeypatch.delenv("PINTXOS_AD_TITLE_PATTERNS", raising=False)
    monkeypatch.delenv("PINTXOS_FULL_TEXT", raising=False)
    monkeypatch.delenv("PINTXOS_RESPECT_LANGUAGE", raising=False)
    # Cost/retention knobs added by pintxos-dg1: an ambient value would change how
    # many entries a poll summarizes or keeps.
    monkeypatch.delenv("PINTXOS_DAILY_BUDGET", raising=False)
    monkeypatch.delenv("PINTXOS_KEEP_PER_FEED", raising=False)
    # Volume-warning thresholds added by pintxos-af1: an ambient value would change
    # the default-vs-env-pinned assertions in the settings tests.
    monkeypatch.delenv("PINTXOS_WARN_AT", raising=False)
    monkeypatch.delenv("PINTXOS_WARN_HARD_AT", raising=False)
    # Fallback model and pause state (pintxos-6en): the settings and pause tests
    # assert on defaults and stored values, so a developer shell must not pin them.
    monkeypatch.delenv("PINTXOS_FALLBACK_MODEL", raising=False)
    monkeypatch.delenv("PINTXOS_PAUSED_UNTIL", raising=False)
    monkeypatch.delenv("PINTXOS_PAUSED_SINCE", raising=False)
    monkeypatch.delenv("PINTXOS_PAUSED_ERROR", raising=False)


def write_cookies(text: str) -> None:
    """Write `text` to data_dir()/cookies.txt, prepending the Netscape header if missing."""
    if "# Netscape HTTP Cookie File" not in text:
        text = "# Netscape HTTP Cookie File\n" + text
    (data_dir() / "cookies.txt").write_text(text)
