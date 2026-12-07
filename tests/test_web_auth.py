import base64
import os
import tempfile

# Configure the app before importing it: web/app.py builds an ApiClient from
# API_URL at import time and core/db.py derives the sqlite path from DATA_PATH.
_TMP = tempfile.mkdtemp(prefix="sure-sync-web-")
os.environ.setdefault("API_URL", "http://sure.invalid/api/v1/")
os.environ.setdefault("API_KEY", "test-api-key")
os.environ.setdefault("DATA_PATH", _TMP)
os.environ.pop("DASHBOARD_USERNAME", None)
os.environ.pop("DASHBOARD_PASSWORD", None)

# core.config may already have been imported by an earlier test module with
# these unset; it captures env at import, so patch its attributes as well.
import core.config  # noqa: E402

for _name in ("API_URL", "API_KEY"):
    if not getattr(core.config, _name):
        setattr(core.config, _name, os.environ[_name])

_saved_umask = os.umask(0o022)

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import web.app as web_app  # noqa: E402

os.umask(_saved_umask)  # web.app applies a 077 umask; don't leak it to other tests


def _basic(user, password):
    token = base64.b64encode(f"{user}:{password}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Never reach the Sure API from tests."""
    monkeypatch.setattr(web_app.api_client, "get_accounts", lambda params=None: [])
    monkeypatch.setattr(
        web_app.api_client, "get_transactions", lambda params=None: {"transactions": []}
    )

    def _blocked(*args, **kwargs):  # pragma: no cover - safety net
        raise AssertionError("network access attempted in tests")

    monkeypatch.setattr("requests.get", _blocked)
    monkeypatch.setattr("requests.post", _blocked)


@pytest.fixture
def client():
    return TestClient(web_app.app)


@pytest.fixture
def creds(monkeypatch):
    monkeypatch.setenv("DASHBOARD_USERNAME", "admin")
    monkeypatch.setenv("DASHBOARD_PASSWORD", "s3cret-pass")
    return ("admin", "s3cret-pass")


def test_no_credentials_keeps_dashboard_open(monkeypatch, client):
    monkeypatch.delenv("DASHBOARD_USERNAME", raising=False)
    monkeypatch.delenv("DASHBOARD_PASSWORD", raising=False)
    assert client.get("/api/stats").status_code == 200


def test_unauthenticated_request_rejected(creds, client):
    res = client.get("/api/stats")
    assert res.status_code == 401
    assert res.headers["WWW-Authenticate"].startswith("Basic")


def test_wrong_credentials_rejected(creds, client):
    assert client.get("/api/stats", headers=_basic("admin", "nope")).status_code == 401
    assert client.get("/api/stats", headers=_basic("nope", creds[1])).status_code == 401
    assert (
        client.get("/api/stats", headers={"Authorization": "Basic !!!"}).status_code
        == 401
    )


def test_authenticated_request_allowed(creds, client):
    assert client.get("/api/stats", headers=_basic(*creds)).status_code == 200


def test_auth_covers_pages_static_and_mutations(creds, client):
    assert client.get("/").status_code == 401
    assert client.get("/static/style.css").status_code == 401
    assert client.delete("/api/accounts/1").status_code == 401
    assert client.get("/static/style.css", headers=_basic(*creds)).status_code == 200


def test_partial_configuration_fails_closed(monkeypatch, client):
    monkeypatch.setenv("DASHBOARD_USERNAME", "admin")
    monkeypatch.delenv("DASHBOARD_PASSWORD", raising=False)
    assert client.get("/api/stats").status_code == 503


def test_startup_warning_when_unauthenticated(monkeypatch, capsys):
    from web.auth import log_auth_status

    monkeypatch.delenv("DASHBOARD_USERNAME", raising=False)
    monkeypatch.delenv("DASHBOARD_PASSWORD", raising=False)
    log_auth_status()
    assert "authentication is disabled" in capsys.readouterr().out


def test_upload_page_requires_opt_in_and_auth(client, creds, monkeypatch):
    assert client.get("/upload", headers=_basic(*creds)).status_code == 404
    monkeypatch.setenv("SURE_SYNC_BROWSER_UPLOADS", "true")
    monkeypatch.setenv("SURE_SYNC_IMPORT_ROUTE", "/app/data/route.toml")
    assert client.get("/upload").status_code == 401
    result = client.get("/upload", headers=_basic(*creds))
    assert result.status_code == 200
    assert result.headers["Cache-Control"] == "no-store"
    assert 'accept=".csv,.ofx,.qfx"' in result.text
    assert 'src="/static/upload.js"' in result.text
    assert "https://" not in result.text


def test_private_network_uploads_require_explicit_opt_out(client, monkeypatch):
    monkeypatch.setenv("SURE_SYNC_BROWSER_UPLOADS", "true")
    monkeypatch.setenv("SURE_SYNC_IMPORT_ROUTE", "/app/data/route.toml")
    monkeypatch.delenv("DASHBOARD_USERNAME", raising=False)
    monkeypatch.delenv("DASHBOARD_PASSWORD", raising=False)
    monkeypatch.delenv("SURE_SYNC_ALLOW_UNAUTHENTICATED_UPLOADS", raising=False)
    assert client.get("/upload").status_code == 404
    monkeypatch.setenv("SURE_SYNC_ALLOW_UNAUTHENTICATED_UPLOADS", "false")
    assert client.get("/upload").status_code == 404
    monkeypatch.setenv("SURE_SYNC_ALLOW_UNAUTHENTICATED_UPLOADS", "true")
    assert client.get("/upload").status_code == 200
    monkeypatch.delenv("SURE_SYNC_BROWSER_UPLOADS")
    assert client.get("/upload").status_code == 404
    monkeypatch.setenv("SURE_SYNC_BROWSER_UPLOADS", "true")
    monkeypatch.delenv("SURE_SYNC_IMPORT_ROUTE")
    response = client.get("/upload", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/settings/accounts"


def test_private_network_opt_out_does_not_override_dashboard_auth(
    client, creds, monkeypatch
):
    monkeypatch.setenv("SURE_SYNC_BROWSER_UPLOADS", "true")
    monkeypatch.setenv("SURE_SYNC_IMPORT_ROUTE", "/app/data/route.toml")
    monkeypatch.setenv("SURE_SYNC_ALLOW_UNAUTHENTICATED_UPLOADS", "true")
    assert client.get("/upload").status_code == 401
    assert client.get("/upload", headers=_basic(*creds)).status_code == 200
    monkeypatch.delenv("DASHBOARD_PASSWORD")
    assert client.get("/upload").status_code == 503


def test_account_picker_labels_include_sure_institution(client, creds, monkeypatch):
    import json
    import re

    common = {
        "name": "Checking",
        "currency": "USD",
        "classification": "asset",
        "account_type": "depository",
        "balance": "9999.12",
    }
    monkeypatch.setattr(
        web_app.api_client,
        "get_accounts",
        lambda: [
            {"id": "bank-a", "institution_name": "First Bank", **common},
            {"id": "bank-b", "institution_name": "Second Bank", **common},
            {"id": "no-bank", "institution_name": None, **common},
        ],
    )
    monkeypatch.setattr(web_app, "get_accounts", lambda: [])
    response = client.get("/settings/accounts", headers=_basic(*creds))
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    assert "Checking (First Bank) (USD)" in response.text
    assert "Checking (Second Bank) (USD)" in response.text
    assert "Checking (USD)" in response.text
    options = json.loads(
        re.search(r"const allSureAccounts = (.+);", response.text).group(1)
    )
    assert options == [
        {"id": "bank-a", "label": "Checking (First Bank) (USD) [Asset/Depository]"},
        {"id": "bank-b", "label": "Checking (Second Bank) (USD) [Asset/Depository]"},
        {"id": "no-bank", "label": "Checking (USD) [Asset/Depository]"},
    ]
    assert "9999.12" not in response.text


def test_upload_button_on_the_saved_account(client, creds, monkeypatch):
    from core.models.account import Account
    from core.services.account_resolver import AccountBinding, SourceAccount
    from worker.milestone_route import ImportRoute

    monkeypatch.setenv("SURE_SYNC_BROWSER_UPLOADS", "true")
    monkeypatch.delenv("SURE_SYNC_IMPORT_ROUTE", raising=False)
    mapping = Account(
        id=7,
        account_name="Card mapping",
        bank_name="Test bank",
        account_id="000123456",
        sure_account_id="target-account",
    )
    target = {
        "id": "target-account",
        "name": "My credit card",
        "institution_name": "Test bank",
        "currency": "USD",
    }
    monkeypatch.setattr(web_app, "get_accounts", lambda: [mapping])
    monkeypatch.setattr(web_app.api_client, "get_accounts", lambda: [target])
    monkeypatch.setattr(web_app, "get_engine", lambda: None)
    route = ImportRoute(
        7, AccountBinding(SourceAccount(account_id="000123456"), "target-account")
    )
    monkeypatch.setattr(
        web_app,
        "mapped_route",
        lambda engine, account_id: (route, mapping.account_name),
    )
    account_page = client.get("/settings/accounts", headers=_basic(*creds))
    assert account_page.status_code == 200
    assert 'href="/settings/accounts/7/upload">Upload<' in account_page.text
    upload_page = client.get("/settings/accounts/7/upload", headers=_basic(*creds))
    assert upload_page.status_code == 200
    assert 'data-account-id="7"' in upload_page.text
    assert "My credit card (Test bank)" in upload_page.text
    assert ".ofx,.qfx" in upload_page.text
    assert "000123456" not in upload_page.text
