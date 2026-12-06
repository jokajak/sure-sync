"""Tests for the local ``sure-sync`` CLI.

``core.db`` builds its engine from ``DATA_PATH`` at import time, so the
environment is prepared here, before anything from ``core`` is imported.
"""

import json
import os
import sys
import tempfile
from pathlib import Path

_DATA_DIR = tempfile.mkdtemp(prefix="sure-sync-cli-test-")
os.environ["DATA_PATH"] = _DATA_DIR
os.environ.pop("API_URL", None)
os.environ.pop("API_KEY", None)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402

from core import paths  # noqa: E402
from sure_sync_cli.main import main  # noqa: E402

SURE_ACCOUNTS = [
    {"id": "sure-111", "name": "Everyday Checking"},
    {"id": "sure-222", "name": "Savings"},
]


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("DATA_PATH", _DATA_DIR)
    monkeypatch.setenv("API_URL", "https://sure.example.test/api/v1/")
    monkeypatch.setenv("API_KEY", "secret-key-value")


@pytest.fixture
def fake_sure(monkeypatch):
    from core.clients.api_client import ApiClient

    calls = []

    def fake_get_accounts(self, params=None):
        calls.append(self.base_url)
        return list(SURE_ACCOUNTS)

    monkeypatch.setattr(ApiClient, "get_accounts", fake_get_accounts)
    return calls


def _map(*extra, account_id="123456789", sure_id="sure-111"):
    return main(
        [
            "accounts", "map",
            "--bank-id", "021000021",
            "--account-id", account_id,
            "--sure-account-id", sure_id,
            "--bank-name", "Test Bank",
            "--account-name", "Checking",
            *extra,
        ]
    )


def test_help(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    for cmd in ("accounts", "status", "import", "sync", "review"):
        assert cmd in out


def test_accounts_help(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["accounts", "--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    for cmd in ("list", "map", "sure"):
        assert cmd in out


def test_map_no_verify_then_list(capsys, monkeypatch):
    from core.clients.api_client import ApiClient

    def boom(self, params=None):  # must not be called with --no-verify
        raise AssertionError("API should not be called")

    monkeypatch.setattr(ApiClient, "get_accounts", boom)

    assert _map("--no-verify") == 0
    out = capsys.readouterr().out
    assert "Created mapping" in out
    assert "123456789" not in out
    assert "••••6789" in out

    # Re-mapping the same bank account updates rather than duplicates.
    assert _map("--no-verify", sure_id="sure-222") == 0
    assert "Updated mapping" in capsys.readouterr().out

    assert main(["accounts", "list"]) == 0
    out = capsys.readouterr().out
    assert "••••6789" in out
    assert "123456789" not in out
    assert "sure-222" in out
    assert "Checking" in out

    assert main(["accounts", "list", "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)
    matching = [r for r in rows if r["account_number"] == "••••6789"]
    assert len(matching) == 1
    row = matching[0]
    assert row["sure_account_id"] == "sure-222"
    assert row["account_name"] == "Checking"
    assert row["bank_name"] == "Test Bank"
    assert "123456789" not in json.dumps(rows)


def test_map_verified(capsys, fake_sure):
    assert _map(account_id="99990000", sure_id="sure-111") == 0
    assert fake_sure == ["https://sure.example.test/api/v1"]
    assert "Created mapping" in capsys.readouterr().out


def test_map_verify_fails_for_unknown_sure_id(capsys, fake_sure):
    assert _map(account_id="55554444", sure_id="does-not-exist") == 1
    err = capsys.readouterr().err
    assert "does-not-exist" in err
    assert "not found" in err

    main(["accounts", "list", "--json"])
    rows = json.loads(capsys.readouterr().out)
    assert all(r["account_number"] != "••••4444" for r in rows)


def test_map_verify_requires_api_url(capsys, monkeypatch):
    monkeypatch.delenv("API_URL")
    assert _map(account_id="11112222") == 1
    assert "API_URL is not set" in capsys.readouterr().err


def test_accounts_sure(capsys, fake_sure):
    assert main(["accounts", "sure"]) == 0
    out = capsys.readouterr().out
    assert "sure-111" in out and "Everyday Checking" in out

    assert main(["accounts", "sure", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == SURE_ACCOUNTS


def test_status(capsys):
    stats = {"metrics": {"processed": 3, "success": 2, "failed": 1}}
    Path(_DATA_DIR, "stats.json").write_text(json.dumps(stats))

    assert main(["status"]) == 0
    out = capsys.readouterr().out
    assert _DATA_DIR in out
    assert "sure-sync.db" in out
    assert "sure.example.test" in out
    assert "secret-key-value" not in out
    assert "processed=3 success=2 failed=1" in out

    assert main(["status", "--json"]) == 0
    info = json.loads(capsys.readouterr().out)
    assert info["api_host"] == "sure.example.test"
    assert info["metrics"] == stats["metrics"]
    assert isinstance(info["mappings"], int)
    assert "secret-key-value" not in json.dumps(info)


@pytest.mark.parametrize(
    "argv",
    [["import", "a.ofx", "b.qfx"], ["sync"], ["review"]],
)
def test_unimplemented_commands_exit_2(capsys, argv):
    assert main(argv) == 2
    assert "not implemented yet; tracked in #5/#6/#7/#13" in capsys.readouterr().err


def test_import_requires_files(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["import"])
    assert exc.value.code == 2


def test_env_file_loading(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "# comment\n"
        "export API_URL='https://from-file.test/api/v1/'\n"
        'API_KEY="abc"  \n'
        "EMPTY=\n"
        "INLINE=value # trailing comment\n"
    )
    env = {"API_KEY": "already-set"}
    parsed = paths.load_env_file(env_file, env)
    assert parsed["API_URL"] == "https://from-file.test/api/v1/"
    assert env["API_URL"] == "https://from-file.test/api/v1/"
    assert env["API_KEY"] == "already-set"  # existing env wins
    assert env["EMPTY"] == ""
    assert env["INLINE"] == "value"


def test_env_file_option(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("API_URL")
    env_file = tmp_path / "sure.env"
    env_file.write_text("API_URL=https://envfile.example.test/api/v1/\n")
    assert main(["--env-file", str(env_file), "status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["api_host"] == "envfile.example.test"


def test_env_file_missing(tmp_path, capsys):
    assert main(["--env-file", str(tmp_path / "nope.env"), "status"]) == 1
    assert "cannot read env file" in capsys.readouterr().err


# --------------------------------------------------------------------------- #
# Data-dir defaults
# --------------------------------------------------------------------------- #
def test_default_data_dir_linux(tmp_path):
    assert paths.default_data_dir("linux", {}, tmp_path) == tmp_path / ".local/share/sure-sync"


def test_default_data_dir_linux_xdg(tmp_path):
    env = {"XDG_DATA_HOME": str(tmp_path / "xdg")}
    assert paths.default_data_dir("linux", env, tmp_path) == tmp_path / "xdg" / "sure-sync"


def test_default_data_dir_linux_ignores_relative_xdg(tmp_path):
    env = {"XDG_DATA_HOME": "relative/dir"}
    assert paths.default_data_dir("linux", env, tmp_path) == tmp_path / ".local/share/sure-sync"


def test_default_data_dir_macos(tmp_path):
    env = {"XDG_DATA_HOME": str(tmp_path / "xdg")}  # ignored on macOS
    assert (
        paths.default_data_dir("darwin", env, tmp_path)
        == tmp_path / "Library" / "Application Support" / "sure-sync"
    )


def test_default_data_dir_uses_sys_platform(monkeypatch, tmp_path):
    monkeypatch.setattr(paths.sys, "platform", "darwin")
    monkeypatch.setattr(paths.Path, "home", classmethod(lambda cls: tmp_path))
    assert paths.default_data_dir(env={}) == tmp_path / "Library/Application Support/sure-sync"


def test_ensure_data_path_env_sets_default(monkeypatch, tmp_path):
    env = {"XDG_DATA_HOME": str(tmp_path / "xdg")}
    monkeypatch.setattr(paths.sys, "platform", "linux")
    result = paths.ensure_data_path_env(env)
    assert result == tmp_path / "xdg" / "sure-sync"
    assert env["DATA_PATH"] == str(result)
    assert result.is_dir()
    assert (result.stat().st_mode & 0o777) == 0o700


def test_ensure_data_path_env_respects_existing(tmp_path):
    env = {"DATA_PATH": str(tmp_path / "custom")}
    result = paths.ensure_data_path_env(env)
    assert result == tmp_path / "custom"
    assert env["DATA_PATH"] == str(tmp_path / "custom")
    assert result.is_dir()
