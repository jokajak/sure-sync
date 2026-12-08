import os
import uuid
from datetime import datetime, timedelta
from importlib import import_module

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, make_url, text
from sqlmodel import Session

from core import config
from core.db import get_engine
from core.models.transaction_db import Transaction

NOW = datetime(2026, 12, 6, 8)
EXACT = "9007199254740993.0100000001"
AUTH = ("invented-viewer", "only-for-paging-tests")


class StubSure:
    def get_accounts(self):
        return []


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'pagination.db'}")
    monkeypatch.setenv("DASHBOARD_USERNAME", AUTH[0])
    monkeypatch.setenv("DASHBOARD_PASSWORD", AUTH[1])
    # web.app constructs an API client during import; even its placeholder
    # config must be present when run without the ingestion fixture.
    monkeypatch.setattr(config, "API_URL", "https://sure.invalid/api/v1")
    monkeypatch.setattr(config, "API_KEY", "synthetic-pagination-fixture")
    web = import_module("web.app")
    monkeypatch.setattr(web, "api_client", StubSure())
    with TestClient(web.app) as test_client:
        yield test_client
    get_engine().dispose()


def add_row(name, *, created_at=NOW, success=True, duplicate=False):
    with Session(get_engine()) as session:
        row = Transaction(
            account_id=111,
            date="2026-12-06",
            description=name,
            currency="USD",
            nature="expense",
            amount=EXACT,
            created_at=created_at,
            is_successful=success,
            is_duplicate=duplicate,
        )
        session.add(row)
        session.commit()
        return row.id


def test_api_keyset_stable_for_legacy_ties_and_new_arrivals(client):
    first = add_row("oldest")
    second = add_row("legacy representation")
    third = add_row("one microsecond later", created_at=NOW + timedelta(microseconds=1))
    with get_engine().begin() as connection:
        connection.exec_driver_sql(
            'UPDATE "transaction" SET created_at = ? WHERE id = ?',
            ("2026-12-06 08:00:00", second),
        )

    params = {"limit": 1, "order": "newest"}
    first_page = client.get("/api/transactions", params=params, auth=AUTH)
    assert first_page.headers["cache-control"] == "no-store"
    assert [row["id"] for row in first_page.json()] == [third]
    cursor = first_page.headers["x-next-cursor"]
    add_row("new arrival", created_at=NOW + timedelta(seconds=1))
    current = client.get(
        "/api/transactions", params={**params, "cursor": cursor}, auth=AUTH
    )
    assert [row["id"] for row in current.json()] == [second]
    assert current.json()[0]["amount"] == EXACT
    last = client.get(
        "/api/transactions",
        params={**params, "cursor": current.headers["x-next-cursor"]},
        auth=AUTH,
    )
    assert [row["id"] for row in last.json()] == [first]
    assert "x-next-cursor" not in last.headers
    ascending = client.get("/api/transactions", params={"limit": 2}, auth=AUTH)
    assert [row["id"] for row in ascending.json()] == [first, second]


def test_api_applies_dates_and_status_before_limit_and_binds_cursor(client):
    add_row("exclusive start", created_at=NOW - timedelta(seconds=1), success=False)
    older = add_row("failure one", success=False)
    newer = add_row("failure two", success=False)
    add_row("duplicate", success=False, duplicate=True)
    add_row("success")
    add_row("past end", created_at=NOW + timedelta(seconds=1), success=False)
    params = {
        "start_date": "2026-12-06T02:59:59-05:00",
        "end_date": "2026-12-06T08:00:00Z",
        "status": "failed",
        "limit": 1,
    }
    result = client.get("/api/transactions", params=params, auth=AUTH)
    assert [row["id"] for row in result.json()] == [older]
    cursor = result.headers["x-next-cursor"]
    last = client.get(
        "/api/transactions", params={**params, "cursor": cursor}, auth=AUTH
    )
    assert [row["id"] for row in last.json()] == [newer]
    switched = client.get(
        "/api/transactions",
        params={**params, "cursor": cursor, "status": "duplicate"},
        auth=AUTH,
    )
    assert switched.status_code == 422


@pytest.mark.parametrize(
    "params",
    [
        {"limit": 0},
        {"limit": 201},
        {"limit": "not-an-integer"},
        {"cursor": "not a cursor"},
        {"cursor": "a" * 513},
        {"start_date": "bad-date"},
        {"start_date": "2026-12-07", "end_date": "2026-12-06"},
        {"status": "invalid"},
    ],
)
def test_invalid_api_queries_return_422(client, params):
    assert client.get("/api/transactions", params=params, auth=AUTH).status_code == 422


def test_default_api_page_is_bounded(client):
    with Session(get_engine()) as session:
        session.add_all(
            [
                Transaction(
                    account_id=111,
                    date="2026-12-06",
                    description=f"synthetic {i}",
                    currency="USD",
                    nature="expense",
                    amount="1.25",
                    created_at=NOW,
                )
                for i in range(52)
            ]
        )
        session.commit()
    page = client.get("/api/transactions", auth=AUTH)
    assert len(page.json()) == 50
    assert page.headers["x-next-cursor"]


def test_dashboard_paginates_server_side_preserves_exact_text_and_auth(client):
    add_row("older success")
    add_row("<synthetic newest success>")
    add_row("failure", success=False)
    assert client.get("/?status=success&limit=1").status_code == 401
    assert client.get("/api/transactions?limit=1").status_code == 401

    result = client.get("/?status=success&limit=1", auth=AUTH)
    assert result.status_code == 200
    assert result.headers["cache-control"] == "no-store"
    assert "&lt;synthetic newest success&gt;" in result.text
    assert EXACT in result.text
    dom = BeautifulSoup(result.text, "html.parser")
    assert len(dom.select("#uploads-tbody tr[data-status]")) == 1
    assert not dom.select("#uploads-tbody tr[data-status=failed]")
    older = client.get(dom.select_one("#uploads-older")["href"], auth=AUTH)
    assert "older success" in older.text
    assert "&lt;synthetic newest success&gt;" not in older.text
    older_dom = BeautifulSoup(older.text, "html.parser")
    assert older_dom.select_one("#uploads-older") is None
    reset = client.get(older_dom.select_one("#uploads-newest")["href"], auth=AUTH)
    assert "&lt;synthetic newest success&gt;" in reset.text


def test_postgres_keysets_ties_in_both_directions_and_offset_bounds(monkeypatch):
    postgres_url = os.getenv("SURE_SYNC_TEST_POSTGRES_URL")
    if not postgres_url:
        pytest.skip("requires a disposable PostgreSQL test database")

    schema = f"pag_{uuid.uuid4().hex[:12]}"
    admin = create_engine(postgres_url)
    with admin.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    url = make_url(postgres_url).update_query_dict(
        {"options": f"-csearch_path={schema}"}
    )
    monkeypatch.setenv("DATABASE_URL", url.render_as_string(hide_password=False))
    monkeypatch.setenv("PGTZ", "America/New_York")
    monkeypatch.setenv("DASHBOARD_USERNAME", AUTH[0])
    monkeypatch.setenv("DASHBOARD_PASSWORD", AUTH[1])
    # web.app constructs an API client during import; even its placeholder
    # config must be present when run without the ingestion fixture.
    monkeypatch.setattr(config, "API_URL", "https://sure.invalid/api/v1")
    monkeypatch.setattr(config, "API_KEY", "synthetic-pagination-fixture")
    web = import_module("web.app")
    monkeypatch.setattr(web, "api_client", StubSure())

    try:
        with TestClient(web.app) as pg_client:
            with get_engine().connect() as connection:
                assert connection.scalar(text("SELECT current_schema()")) == schema
                assert connection.scalar(text("SHOW TimeZone")) == "America/New_York"
            add_row("excluded lower", created_at=NOW - timedelta(seconds=1))
            first = add_row("same time one")
            second = add_row("same time two")
            last = add_row("included upper", created_at=NOW + timedelta(microseconds=1))
            add_row("excluded upper", created_at=NOW + timedelta(microseconds=2))
            for order, expected in (
                ("oldest", [first, second, last]),
                ("newest", [last, second, first]),
            ):
                params = {
                    "limit": 1,
                    "order": order,
                    "start_date": "2026-12-06T02:59:59-05:00",
                    "end_date": "2026-12-06T03:00:00.000001-05:00",
                }
                for i, row_id in enumerate(expected):
                    result = pg_client.get(
                        "/api/transactions", params=params, auth=AUTH
                    )
                    assert result.status_code == 200
                    assert [row["id"] for row in result.json()] == [row_id]
                    assert result.json()[0]["amount"] == EXACT
                    if i < len(expected) - 1:
                        params["cursor"] = result.headers["x-next-cursor"]
                    else:
                        assert "x-next-cursor" not in result.headers
            with get_engine().begin() as connection:
                connection.execute(text('DELETE FROM "transaction"'))
            assert_dashboard_delivery_history(pg_client)
    finally:
        get_engine().dispose()
        with admin.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


def add_delivery(
    description,
    *,
    state="succeeded",
    current_target="current-sure",
    event=NOW,
    local_id=None,
):
    from core.models.account import Account
    from core.models.provenance import CanonicalTransaction, Delivery

    with Session(get_engine(), expire_on_commit=False) as session:
        if local_id is None:
            mapping = Account(
                account_id="test-account",
                account_name="Test mapping",
                bank_name="Test bank",
                sure_account_id="current-sure",
            )
            session.add(mapping)
            session.flush()
            local_id = mapping.id
        identity = str(uuid.uuid4())
        session.add(
            CanonicalTransaction(
                canonical_id=identity,
                account_id=local_id,
                posted_on=NOW.date(),
                amount=EXACT,
                currency="USD",
                description_key=description,
            )
        )
        session.flush()
        session.add(
            Delivery(
                canonical_id=identity,
                external_id=identity,
                sure_account_id=current_target,
                state=state,
                remote_id="synthetic-remote" if state == "succeeded" else None,
                updated_at=event,
                delivered_at=event if state == "succeeded" else None,
            )
        )
        session.commit()
    return local_id


def assert_dashboard_delivery_history(client):
    from core.models.account_sync import AccountSync

    add_row("legacy at same time")
    add_row("legacy duplicate", created_at=NOW - timedelta(seconds=1), duplicate=True)
    account_id = add_delivery("<browser-import>")
    add_delivery(
        "unconfirmed delivery",
        state="ambiguous",
        event=NOW + timedelta(seconds=3),
        local_id=account_id,
    )
    add_delivery(
        "failed delivery",
        state="failed",
        event=NOW + timedelta(seconds=2),
        local_id=account_id,
    )
    remapped_id = add_delivery(
        "prior Sure destination",
        current_target="former-sure",
        event=NOW + timedelta(seconds=1),
    )
    with Session(get_engine()) as session:
        session.add(
            AccountSync(account_id=account_id, last_synced_at=NOW - timedelta(days=1))
        )
        session.commit()

    sync = client.get("/api/accounts-sync", auth=AUTH)
    assert sync.status_code == 200
    assert sync.headers["cache-control"] == "no-store"
    by_account = {row["account_id"]: row["last_synced_at"] for row in sync.json()}
    assert by_account[account_id] == NOW.isoformat()
    assert remapped_id not in by_account

    for outcome, description in (
        ("unconfirmed", "unconfirmed delivery"),
        ("failed", "failed delivery"),
        ("duplicate", "legacy duplicate"),
    ):
        page = client.get("/", params={"status": outcome}, auth=AUTH)
        dom = BeautifulSoup(page.text, "html.parser")
        rows = dom.select(f"#uploads-tbody tr[data-status={outcome}]")
        assert len(rows) == 1 and description in rows[0].get_text()

    path = "/?status=success&limit=1"
    for description in (
        "prior Sure destination",
        "legacy at same time",
        "<browser-import>",
    ):
        page = client.get(path, auth=AUTH)
        assert page.status_code == 200
        dom = BeautifulSoup(page.text, "html.parser")
        rows = dom.select("#uploads-tbody tr[data-status=success]")
        assert len(rows) == 1 and description in rows[0].get_text()
        if description == "<browser-import>":
            assert "&lt;browser-import&gt;" in page.text
            assert dom.select_one("#uploads-older") is None
        else:
            path = dom.select_one("#uploads-older")["href"]

    # The existing transaction log API retains its legacy response and filters.
    api = client.get("/api/transactions", auth=AUTH)
    assert len(api.json()) == 2
    assert {row["description"] for row in api.json()} == {
        "legacy duplicate",
        "legacy at same time",
    }


def test_dashboard_shows_existing_browser_delivery_and_last_sync(client):
    assert_dashboard_delivery_history(client)


def test_dashboard_last_sync_can_be_derived_without_a_legacy_row(client):
    account_id = add_delivery("prior browser delivery")
    response = client.get("/api/accounts-sync", auth=AUTH)
    assert response.status_code == 200
    assert response.json()[0]["account_id"] == account_id
    assert response.json()[0]["last_synced_at"] == NOW.isoformat()
