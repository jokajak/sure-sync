import os
import stat
import tempfile

# Configure the app before importing any app module.
_TMP = tempfile.mkdtemp(prefix="sure-sync-redact-")
os.environ.setdefault("API_URL", "http://sure.invalid/api/v1/")
os.environ["API_KEY"] = "sk_live_SUPERSECRETKEY123"
os.environ.setdefault("DATA_PATH", _TMP)

from types import SimpleNamespace  # noqa: E402

import pytest  # noqa: E402

from core.helpers import logger  # noqa: E402
from core.helpers.redact import (  # noqa: E402
    MASK,
    mask_account,
    mask_account_key,
    redact_text,
    redact_url,
)
from core.models.stats import AppStats  # noqa: E402
from core.services.mapping_validation import validate_mappings  # noqa: E402

API_KEY = os.environ["API_KEY"]


def test_mask_account_keeps_last_four():
    assert mask_account("123456789") == f"{MASK}6789"
    assert mask_account(123456789) == f"{MASK}6789"


def test_mask_account_short_or_empty_fully_masked():
    assert mask_account("1234") == MASK
    assert mask_account("") == MASK
    assert mask_account(None) == MASK


def test_mask_account_key_masks_both_parts():
    assert mask_account_key("021000021:9876543210") == f"{MASK}0021:{MASK}3210"


def test_redact_url_strips_query_and_fragment():
    url = "https://sure.example/api/v1/transactions?search=ACME+Corp&amount=12.50#frag"
    assert redact_url(url) == "https://sure.example/api/v1/transactions"


def test_redact_text_masks_account_numbers():
    out = redact_text("Account 021000021:9876543210 is not mapped")
    assert "9876543210" not in out
    assert "021000021" not in out
    assert f"{MASK}3210" in out


def test_redact_text_keeps_dates_and_amounts():
    msg = "Date: 2026-01-05 | Amount: 5.00 USD | Amount: 12345.67 AUD | id 42"
    assert redact_text(msg) == msg


def test_redact_text_strips_url_query_from_http_error():
    msg = (
        "400 Client Error: Bad Request for url: "
        "http://sure.invalid/api/v1/transactions?search=Coffee+Shop&start_date=2026-01-05"
        "&account_ids[]=abc"
    )
    out = redact_text(msg)
    assert "Coffee" not in out
    assert "start_date" not in out
    assert "http://sure.invalid/api/v1/transactions?[REDACTED]" in out


def test_redact_text_scrubs_api_key():
    out = redact_text(f"headers={{'X-Api-Key': '{API_KEY}'}} key={API_KEY}")
    assert API_KEY not in out
    assert "[REDACTED]" in out


def test_redact_text_scrubs_x_api_key_header_even_if_unknown():
    out = redact_text("X-Api-Key: someotherkeyvalue")
    assert "someotherkeyvalue" not in out


def test_log_redacts_and_never_prints_api_key(capsys):
    logger.log(f"account 123456789 key {API_KEY}")
    logger.log(f"raw {API_KEY} 123456789", redact=False)
    out = capsys.readouterr().out
    assert API_KEY not in out
    assert "123456789" in out  # only the redact=False line keeps digits
    assert f"{MASK}6789" in out


def test_log_sensitive_off_by_default(monkeypatch, capsys):
    monkeypatch.delenv("LOG_SENSITIVE", raising=False)
    logger.log_sensitive("Payee: Coffee Shop")
    assert capsys.readouterr().out == ""

    monkeypatch.setenv("LOG_SENSITIVE", "true")
    logger.log_sensitive(f"Payee: Coffee Shop {API_KEY}")
    out = capsys.readouterr().out
    assert "Coffee Shop" in out
    assert API_KEY not in out


class FakeHTTPError(Exception):
    pass


def test_stats_on_failure_stores_redacted_error(tmp_path):
    path = str(tmp_path / "stats.json")
    stats = AppStats()
    err = FakeHTTPError(
        "422 Client Error: Unprocessable Entity for url: "
        "http://sure.invalid/api/v1/transactions?search=Grocery+Store&amount=45.10 "
        f"account 9876543210 key {API_KEY}"
    )
    stats.on_failure("statement_12345678.ofx", err, path)

    assert "Grocery" not in stats.last_error
    assert "9876543210" not in stats.last_error
    assert API_KEY not in stats.last_error
    assert f"{MASK}3210" in stats.last_error
    assert "12345678" not in stats.last_file

    with open(path, encoding="utf-8") as f:
        raw = f.read()
    assert "Grocery" not in raw and "9876543210" not in raw and API_KEY not in raw

    # stats.json is owner-only
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600

    loaded = AppStats.load(path)
    assert loaded.last_error == stats.last_error


def test_stats_load_redacts_legacy_unredacted_error(tmp_path):
    path = tmp_path / "stats.json"
    path.write_text(
        '{"last_error": "error for url: http://x/api?search=Payee account 1234567890"}'
    )
    loaded = AppStats.load(str(path))
    assert "Payee" not in loaded.last_error
    assert "1234567890" not in loaded.last_error


def _mapping(bank_id, account_id, sure_account_id):
    return SimpleNamespace(
        bank_id=bank_id, account_id=account_id, sure_account_id=sure_account_id
    )


def test_validate_mappings_handles_missing_sure_account(capsys):
    good = _mapping("021000021", "1111222233", "sure-uuid-good")
    bad = _mapping("021000021", "9876543210", "sure-uuid-missing-abcd")

    valid, invalid = validate_mappings([good, bad], {"sure-uuid-good"})

    assert valid == {"021000021:1111222233": good}
    assert invalid == ["021000021:9876543210"]

    out = capsys.readouterr().out
    assert "9876543210" not in out
    assert "sure-uuid-missing-abcd" not in out
    assert f"{MASK}3210" in out
    assert f"{MASK}abcd" in out


@pytest.mark.parametrize("umask_env,expected", [(None, 0o077), ("027", 0o027)])
def test_apply_umask(monkeypatch, umask_env, expected):
    from core.helpers.file import apply_umask

    if umask_env is None:
        monkeypatch.delenv("UMASK", raising=False)
    else:
        monkeypatch.setenv("UMASK", umask_env)
    previous = os.umask(0o022)
    try:
        assert apply_umask() == expected
        assert os.umask(0o022) == expected
    finally:
        os.umask(previous)
