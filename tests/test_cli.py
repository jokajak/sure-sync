"""Tests for the local ``sure-sync`` CLI.

Each test gets its own ``DATA_PATH`` and no ``DATABASE_URL``; ``core.db``
resolves the database from the environment at call time, so these tests do
not depend on import order relative to other test modules.
"""

import json

import pytest
import requests
from sqlalchemy import create_engine, inspect
from sqlalchemy.engine import make_url

from core import paths
from sure_sync_cli import main as cli
from sure_sync_cli.main import main

SURE_ACCOUNTS = [
    {"id": "sure-111", "name": "Everyday Checking"},
    {"id": "sure-222", "name": "Savings"},
]


@pytest.fixture(autouse=True)
def data_dir(monkeypatch, tmp_path):
    path = tmp_path / "data"
    monkeypatch.setenv("DATA_PATH", str(path))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("API_URL", "https://sure.example.test/api/v1/")
    monkeypatch.setenv("API_KEY", "secret-key-value")
    return path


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
            "accounts",
            "map",
            "--bank-id",
            "021000021",
            "--account-id",
            account_id,
            "--sure-account-id",
            sure_id,
            "--bank-name",
            "Test Bank",
            "--account-name",
            "Checking",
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


def test_status(capsys, data_dir):
    data_dir.mkdir()
    stats = {"metrics": {"processed": 3, "success": 2, "failed": 1}}
    (data_dir / "stats.json").write_text(json.dumps(stats))

    assert main(["status"]) == 0
    out = capsys.readouterr().out
    assert str(data_dir) in out
    assert "sure-sync.db" in out
    assert "sure.example.test" in out
    assert "secret-key-value" not in out
    assert "processed=3 success=2 failed=1" in out

    assert main(["status", "--json"]) == 0
    info = json.loads(capsys.readouterr().out)
    assert info["api_host"] == "sure.example.test"
    assert info["metrics"] == stats["metrics"]
    assert info["database_backend"] == "sqlite"
    assert info["database"] == str((data_dir / "sure-sync.db").resolve())
    assert isinstance(info["mappings"], int)
    assert "secret-key-value" not in json.dumps(info)


def _tables(db_file):
    engine = create_engine(f"sqlite:///{db_file}")
    try:
        return set(inspect(engine).get_table_names())
    finally:
        engine.dispose()


def test_default_sqlite_is_migrated(capsys, data_dir):
    assert _map("--no-verify") == 0
    tables = _tables(data_dir / "sure-sync.db")
    assert {"alembic_version", "account"} <= tables


def test_database_url_wins_over_data_path(capsys, data_dir, tmp_path, monkeypatch):
    db_file = tmp_path / "elsewhere" / "explicit.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_file}")
    assert _map("--no-verify") == 0
    capsys.readouterr()
    assert main(["status", "--json"]) == 0
    info = json.loads(capsys.readouterr().out)
    assert info["database"] == str(db_file)
    assert info["mappings"] == 1
    assert "alembic_version" in _tables(db_file)
    assert not (data_dir / "sure-sync.db").exists()


def test_status_redacts_api_url_credentials(capsys, monkeypatch):
    monkeypatch.setenv(
        "API_URL", "https://alice:hunter2@sure.example.test:8443/api/v1/?token=t0p"
    )
    assert main(["status"]) == 0
    out = capsys.readouterr().out
    assert "sure.example.test:8443" in out
    for secret in ("alice", "hunter2", "t0p", "/api/v1"):
        assert secret not in out


def test_invalid_database_url_is_not_echoed(capsys, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "mysql://bob:pa55word@db.example.test/x")
    assert main(["status"]) == 1
    err = capsys.readouterr().err
    assert "DATABASE_URL must specify" in err
    assert "pa55word" not in err and "bob" not in err


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("sqlite:////tmp/x/sure-sync.db", "/tmp/x/sure-sync.db"),
        (
            "postgresql+psycopg://u:s3cret@db.example.test:5433/sure?sslmode=require",
            "postgresql+psycopg://db.example.test:5433/sure",
        ),
        (
            "postgresql+psycopg://u:s3cret@db.example.test/sure",
            "postgresql+psycopg://db.example.test/sure",
        ),
    ],
)
def test_describe_database_hides_credentials(raw, expected):
    assert cli._describe_database(make_url(raw)) == expected


@pytest.mark.parametrize(
    "url, expected",
    [
        ("https://u:p@h.example.test/api?k=v", "h.example.test"),
        ("http://h.example.test:8080/", "h.example.test:8080"),
        ("http://[::1]:3000/api", "[::1]:3000"),
        ("http://h.example.test:notaport/", "(invalid URL)"),
        ("not a url", "(invalid URL)"),
        (None, None),
    ],
)
def test_safe_host(url, expected):
    assert cli._safe_host(url) == expected


def test_request_errors_are_redacted(capsys, monkeypatch):
    from core.clients.api_client import ApiClient

    monkeypatch.setenv("API_URL", "https://user:pw@sure.example.test/api/v1/")
    leaky = "https://user:pw@sure.example.test/api/v1/accounts?api_key=leak123"

    def http_error(self, params=None):
        response = requests.Response()
        response.status_code = 401
        response.url = leaky
        raise requests.HTTPError(
            f"401 Client Error: Unauthorized for url: {leaky}", response=response
        )

    monkeypatch.setattr(ApiClient, "get_accounts", http_error)
    assert main(["accounts", "sure"]) == 1
    err = capsys.readouterr().err
    assert "HTTP 401 from sure.example.test" in err
    for secret in ("leak123", "pw", "user", "api_key"):
        assert secret not in err

    def conn_error(self, params=None):
        raise requests.ConnectionError(f"Max retries exceeded with url: {leaky}")

    monkeypatch.setattr(ApiClient, "get_accounts", conn_error)
    assert _map(account_id="77778888") == 1
    err = capsys.readouterr().err
    assert "ConnectionError from sure.example.test" in err
    assert "leak123" not in err and "pw" not in err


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
    assert (
        paths.default_data_dir("linux", {}, tmp_path)
        == tmp_path / ".local/share/sure-sync"
    )


def test_default_data_dir_linux_xdg(tmp_path):
    env = {"XDG_DATA_HOME": str(tmp_path / "xdg")}
    assert (
        paths.default_data_dir("linux", env, tmp_path) == tmp_path / "xdg" / "sure-sync"
    )


def test_default_data_dir_linux_ignores_relative_xdg(tmp_path):
    env = {"XDG_DATA_HOME": "relative/dir"}
    assert (
        paths.default_data_dir("linux", env, tmp_path)
        == tmp_path / ".local/share/sure-sync"
    )


def test_default_data_dir_macos(tmp_path):
    env = {"XDG_DATA_HOME": str(tmp_path / "xdg")}  # ignored on macOS
    assert (
        paths.default_data_dir("darwin", env, tmp_path)
        == tmp_path / "Library" / "Application Support" / "sure-sync"
    )


def test_default_data_dir_uses_sys_platform(monkeypatch, tmp_path):
    monkeypatch.setattr(paths.sys, "platform", "darwin")
    monkeypatch.setattr(paths.Path, "home", classmethod(lambda cls: tmp_path))
    assert (
        paths.default_data_dir(env={})
        == tmp_path / "Library/Application Support/sure-sync"
    )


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


def test_accounts_sure_json_never_prints_url_secrets(monkeypatch, capsys):
    """The real HTTP path (no ApiClient stub) must not echo userinfo/query."""
    monkeypatch.setenv(
        "API_URL", "https://cli-user:cli-pass@sure.example.test/api/v1?token=qs-secret"
    )

    def fake_get(url, **_kwargs):
        response = requests.Response()
        response.status_code = 200
        response._content = json.dumps(
            {"accounts": [{"id": "sure-1", "name": "Example"}]}
        ).encode()
        return response

    monkeypatch.setattr(requests, "get", fake_get)
    assert main(["accounts", "sure", "--json"]) == 0
    out, err = capsys.readouterr()
    assert json.loads(out) == [{"id": "sure-1", "name": "Example"}]
    for secret in ("cli-user", "cli-pass", "qs-secret", "secret-key-value"):
        assert secret not in out
        assert secret not in err
