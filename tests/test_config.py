"""Settings must read the same values however they arrive: from a .env file (python-dotenv) or from Docker's env_file, which keeps `# text` as part of the value."""
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.config import Settings

ROOT = Path(__file__).resolve().parent.parent


def test_inline_comments_are_not_part_of_a_value(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@db/x")
    monkeypatch.setenv("PUBLIC_BASE_URL", "# https://your-domain, reachable by Safaricom")
    monkeypatch.setenv("MPESA_ENV", "sandbox   # sandbox | production")
    monkeypatch.setenv("TELEGRAM_MODE", "auto  # auto | poll | webhook")
    monkeypatch.setenv("ASR_URL", "https://x.modal.run/transcribe")
    s = Settings(_env_file=None)
    assert (s.public_base_url, s.mpesa_env, s.telegram_mode, s.asr_url) == ("", "sandbox", "auto", "https://x.modal.run/transcribe")


def test_a_hash_inside_a_value_is_kept(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:pa#ss@db/x")
    monkeypatch.setenv("LLM_API_KEY", "abc#def")
    s = Settings(_env_file=None)
    assert s.database_url == "postgresql://u:pa#ss@db/x" and s.llm_api_key == "abc#def"


def test_a_comment_only_value_falls_back_to_the_default(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@db/x")
    monkeypatch.setenv("HOLD_MINUTES", "  # hold window in minutes")
    monkeypatch.setenv("LOG_LEVEL", "")
    s = Settings(_env_file=None)
    assert s.hold_minutes == 10
    assert s.log_level == "INFO"


def test_the_example_env_file_has_no_value_lines_with_trailing_comments():
    for line in (ROOT / ".env.example").read_text().splitlines():
        if line and not line.startswith("#") and "=" in line:
            assert " #" not in line, f"move this comment to its own line: {line}"


DB = "postgresql://example.invalid/db"


def make(**kw):
    return Settings(_env_file=None, database_url=DB, **kw)


def test_inline_comment_is_stripped_from_values():
    s = make(llm_model="abc # one # two", llm_daily_limit="3000 # per day", llm_timeout_s="8 # seconds")
    assert s.llm_model == "abc"
    assert s.llm_daily_limit == 3000
    assert s.llm_timeout_s == 8.0


def test_inline_comment_is_stripped_from_bool_values():
    assert make(reminder_enabled="false # off").reminder_enabled is False


def test_comment_only_value_falls_back_to_the_field_default():
    s = make(llm_daily_limit="  # raised later", llm_timeout_s="# note")
    assert s.llm_daily_limit == 3000
    assert s.llm_timeout_s == 8.0


def test_empty_value_falls_back_to_the_field_default():
    assert make(llm_model="").llm_model == "muse-spark-1.3"


def test_comment_only_required_value_is_a_validation_error():
    with pytest.raises(ValidationError):
        Settings(_env_file=None, database_url="  # note")


def test_hash_without_preceding_whitespace_is_part_of_the_value():
    with pytest.raises(ValidationError):
        make(llm_timeout_s="8#seconds")


def test_surrounding_whitespace_is_trimmed():
    assert Settings(_env_file=None, database_url="  postgresql://example.invalid/db  ").database_url == DB


def test_environment_values_get_the_same_treatment(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", DB)
    monkeypatch.setenv("LLM_DAILY_LIMIT", "4000 # raised for launch")
    monkeypatch.setenv("LLM_MODEL", "  spaced-model  ")
    s = Settings(_env_file=None)
    assert s.llm_daily_limit == 4000
    assert s.llm_model == "spaced-model"
