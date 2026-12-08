# ruff: noqa: F811
"""The dashboard's Recent imports card (#96)."""

from bs4 import BeautifulSoup
from sqlmodel import Session
from test_import_history import add_import
from test_transaction_pagination import AUTH, client  # noqa: F401

from core.db import get_engine
from core.models.provenance import StatementImport
from core.services import provenance
from web.import_display import CODE_EXPLANATIONS


def card(client):
    response = client.get("/", auth=AUTH)
    assert response.status_code == 200
    return BeautifulSoup(response.text, "html.parser"), response.text


def test_empty_state(client):
    dom, _ = card(client)
    assert "No statement imports yet." in dom.select_one("#recent-imports").text
    assert "Recent Transaction Uploads" not in dom.text
    assert "Legacy transaction log" in dom.text


def test_refused_import_shows_status_explanation_and_counts(client):
    engine = get_engine()
    import_id = add_import(engine, "Everyday", states=[None, None, None])
    provenance.record_delivery_result(
        engine, import_id, "sure_idempotency_unsupported:probe"
    )
    dom, _ = card(client)
    (row,) = dom.select("#recent-imports .import-row")
    assert row.select_one(".import-status").text == "Not sent"
    assert "Everyday" in row.text
    assert "OFX" in row.text
    assert "2026-01-01 to 2026-01-31" in row.text
    assert "0 delivered" in row.text
    assert "3 not sent" in row.text
    assert "0 needs review" in row.text
    assert (
        CODE_EXPLANATIONS["sure_idempotency_unsupported:probe"]
        in row.select_one(".import-explanation").text
    )


def test_delivered_import_has_no_explanation(client):
    add_import(get_engine(), "Savings", states=["succeeded", "succeeded"])
    dom, _ = card(client)
    (row,) = dom.select("#recent-imports .import-row")
    assert row.select_one(".import-status").text == "Delivered"
    assert "2 delivered" in row.text
    assert row.select_one(".import-explanation") is None


def test_failed_and_pending_statuses(client):
    engine = get_engine()
    failed = add_import(engine, "A", age=2, error_code="parse_error")
    pending = add_import(engine, "B", age=1, states=[])
    with Session(engine) as session:
        for import_id, outcome in ((failed, "failed"), (pending, "pending")):
            session.get(StatementImport, import_id).outcome = outcome
        session.commit()
    dom, _ = card(client)
    labels = {
        row.select_one(".import-account").text: row.select_one(".import-status").text
        for row in dom.select("#recent-imports .import-row")
    }
    assert labels == {"A": "Failed", "B": "In progress"}
    # Unknown codes are shown as the code itself.
    assert "parse_error" in dom.select_one("#recent-imports").text


def test_account_name_is_autoescaped(client):
    add_import(get_engine(), "<script>alert(1)</script>", states=["succeeded"])
    dom, raw = card(client)
    assert "<script>alert(1)</script>" not in raw
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in raw
    assert dom.select_one(".import-account").text == "<script>alert(1)</script>"


def test_card_is_limited_to_twenty_most_recent(client):
    for age in range(22):
        add_import(get_engine(), f"acct{age}", age=age, states=["succeeded"])
    dom, _ = card(client)
    assert len(dom.select("#recent-imports .import-row")) == 20


def test_sure_failure_does_not_hide_imports(client, monkeypatch):
    import web.app

    class Broken:
        def get_accounts(self):
            raise RuntimeError("sure down")

    monkeypatch.setattr(web.app, "api_client", Broken())
    add_import(get_engine(), "Everyday", states=["succeeded"])
    dom, _ = card(client)
    assert dom.select_one("#recent-imports .import-row")
    assert "Sure could not be reached" in dom.select_one("#recent-imports").text
