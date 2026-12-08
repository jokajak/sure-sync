"""Actual watcher, parsers, SQLite, planner and HTTP client with a fake Sure."""

import json
import re
import stat
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlmodel import Session, select
from test_durable_delivery import SURE_ACCOUNT, FakeSure
from watchdog.events import FileMovedEvent

from core import db
from core.clients.transactions_client import TransactionsClient
from core.models.account import Account
from core.models.provenance import CanonicalTransaction, Delivery, StatementImport
from core.models.stats import AppStats
from core.services.import_history import recent_imports
from web.auth import BasicAuthMiddleware
from web.routes import uploads
from worker.milestone_route import browser_route_prefix

FIXTURES = Path(__file__).parent / "fixtures" / "qfx"


@pytest.fixture
def pilot(tmp_path, monkeypatch, request):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("DATA_PATH", str(tmp_path / "data"))
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "worker"))
    from handlers.ofx_handler import OFXHandler
    from milestone_route import load_route
    from preview_import import main
    from processors.milestone_processor import MilestoneProcessor

    from worker.handlers.intake_readiness import StabilityPolicy

    db.init_db()
    engine = db.get_engine()
    with Session(engine, expire_on_commit=False) as session:
        account = Account(
            account_id="000001234",
            bank_id="123456780",
            bank_name="Test",
            account_name="Test",
            sure_account_id=SURE_ACCOUNT,
        )
        session.add(account)
        session.commit()
    profile_path = tmp_path / "profile.toml"
    profile_path.write_text(
        'name = "pilot"\nversion = 1\ndate_format = "%Y-%m-%d"\n'
        'date_column = "Date"\ndescription_column = "Memo"\n'
        'currency = "USD"\namount_column = "Amount"\ninvert_amount = true\n'
    )
    route_path = tmp_path / "route.toml"
    ofx_config = (
        "complete_ofx = true\n"
        '[ofx]\naccount_kind = "bank"\naccount_type = "CHECKING"\n'
        'bank_id = "123456780"\naccount_id = "000001234"\n'
    )
    csv = getattr(request, "param", None) == "csv"
    route_path.write_text(
        f'local_account_id = {account.id}\nsure_account_id = "{SURE_ACCOUNT}"\n'
        + ('csv_profile = "profile.toml"\n' if csv else ofx_config)
    )
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    remote = FakeSure()
    stats = AppStats()
    processor = MilestoneProcessor(
        engine,
        TransactionsClient(remote),
        load_route(route_path),
        processed_dir=inbox / "processed",
        failed_dir=inbox / "failed",
        stats=stats,
        stats_path=str(tmp_path / "stats.json"),
    )
    watcher = OFXHandler(
        processor.process,
        inbox=inbox,
        allowed_suffixes={".csv"} if csv else {".ofx", ".qfx"},
        browser_prefix=browser_route_prefix(load_route(route_path)),
        policy=StabilityPolicy(2, 0.002, 0.08),
    )
    try:
        yield inbox, remote, engine, watcher, main, route_path, stats
    finally:
        engine.dispose()
        db._engine_for.cache_clear()


def statement(count, salt=b"base"):
    raw = (FIXTURES / "legacy-bank.qfx").read_bytes()
    raw = raw.replace(b"-90071992547409.1234", b"-5.00")
    item = re.search(rb"<STMTTRN>.*?</STMTTRN>", raw, re.DOTALL).group()
    entries = b"\n".join(
        item.replace(b"synthetic-bank-001", f"synthetic-bank-{n:03d}".encode())
        for n in range(count)
    )
    return raw.replace(item, entries).replace(b"NEWFILEUID:NONE", b"NEWFILEUID:" + salt)


def stage(inbox, watcher, name, content):
    pending = inbox / (name + ".part")
    pending.write_bytes(content)
    ready = pending.rename(inbox / name)
    watcher.on_moved(FileMovedEvent(str(pending), str(ready)))
    assert not ready.exists()


def totals(engine):
    with Session(engine) as session:
        return tuple(
            len(session.exec(select(model)).all())
            for model in (StatementImport, CanonicalTransaction, Delivery)
        )


def test_preview_replay_overlap_and_lost_response(pilot, capsys):
    inbox, remote, engine, watcher, preview, route, stats = pilot
    first = statement(2).replace(b"20260315120000", b"20260315000000[+9:JST]")
    pending = inbox / "start.qfx"
    pending.write_bytes(first)
    assert preview(["--route", str(route), str(pending)]) == 0
    result = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert result == {
        "new": 2,
        "matched": 0,
        "needs_review": 0,
        "exact_replay": False,
    }
    assert totals(engine) == (0, 0, 0)
    assert not remote.posts and pending.read_bytes() == first

    remote.faults.append("timeout_after_write")
    watcher.process_existing_files(inbox)
    assert not pending.exists()
    assert totals(engine) == (1, 2, 2)
    assert len(remote.posts) == 2
    assert {post["amount"] for post in remote.posts} == {"5.00"}
    assert {post["date"] for post in remote.posts} == {"2026-03-15"}
    assert len({post["external_id"] for post in remote.posts}) == 2
    with Session(engine) as session:
        assert {row.state for row in session.exec(select(Delivery)).all()} == {
            "succeeded"
        }

    stage(inbox, watcher, "replay.ofx", first)
    assert totals(engine) == (1, 2, 2)
    assert len(remote.posts) == 2
    stage(inbox, watcher, "overlap.ofx", statement(2, b"second"))
    assert totals(engine) == (2, 2, 2)
    assert len(remote.posts) == 2
    stage(inbox, watcher, "three.qfx", statement(3, b"third"))
    assert totals(engine) == (3, 3, 3)
    assert len(remote.posts) == 3
    assert len(list((inbox / "processed").rglob("*.qfx"))) == 2
    assert stats.metrics.success == 4


def test_unknown_ofx_account_is_not_imported(pilot):
    inbox, remote, engine, watcher, _, _, stats = pilot
    unknown = statement(1).replace(b"000001234", b"999999999")
    stage(inbox, watcher, "wrong.qfx", unknown)
    assert totals(engine) == (0, 0, 0) and not remote.posts
    assert stats.metrics.failed == 1


@pytest.mark.parametrize("pilot", ["csv"], indirect=True)
def test_csv_sign_and_precision_guard(pilot):
    inbox, remote, engine, watcher, _, _, stats = pilot
    stage(
        inbox, watcher, "bad.csv", b"Date,Memo,Amount\n2026-04-01,Deposit,0.123456789\n"
    )
    assert totals(engine) == (0, 0, 0) and not remote.posts
    stage(inbox, watcher, "owned.csv", b"Date,Memo,Amount\n2026-04-01,Deposit,-3.25\n")
    assert totals(engine) == (1, 1, 1)
    assert len(remote.posts) == 1 and remote.posts[0]["nature"] == "income"
    assert stats.metrics.failed == 1 and stats.metrics.success == 1


def test_overprecise_ofx_rejected_before_any_provenance_or_post(pilot):
    inbox, remote, engine, watcher, _, _, _ = pilot
    bad = statement(3).replace(b"-5.00", b"-5.00001", 1)
    stage(inbox, watcher, "invalid.qfx", bad)
    assert totals(engine) == (0, 0, 0)
    assert not remote.posts


def test_connection_failure_stops_file_then_exact_replay_resumes(pilot, monkeypatch):
    from processors import milestone_processor

    original = milestone_processor.deliver_canonical

    def without_wait(*args, **kwargs):
        return original(*args, **kwargs, sleep=lambda _: None)

    monkeypatch.setattr(milestone_processor, "deliver_canonical", without_wait)
    inbox, remote, engine, watcher, _, _, stats = pilot
    original_bytes = statement(3)
    remote.faults = ["connect"] * 3
    stage(inbox, watcher, "outage.qfx", original_bytes)
    assert len(remote.posts) == 3  # retry budget for just the first canonical
    assert len({post["external_id"] for post in remote.posts}) == 1
    assert totals(engine) == (1, 3, 1)
    assert stats.last_error == "sure_api_error:connection"
    (summary,) = recent_imports(engine)
    assert summary.outcome == "succeeded"  # local reconciliation is unchanged
    assert summary.error_code == "sure_api_error:connection"
    assert (summary.rows, summary.delivered, summary.not_sent) == (3, 0, 2)
    assert summary.needs_review == 1

    stage(inbox, watcher, "replay.qfx", original_bytes)
    assert totals(engine) == (1, 3, 3)
    (summary,) = recent_imports(engine)
    assert summary.error_code is None
    assert (summary.rows, summary.delivered, summary.not_sent) == (3, 3, 0)
    assert len(remote.posts) == 6
    assert stats.metrics.success == 1


def test_unconfirmed_idempotency_stops_after_first_row_then_replay_delivers(
    pilot, monkeypatch, caplog
):
    from processors import milestone_processor

    inbox, remote, engine, watcher, _, _, stats = pilot
    calls = []
    original = milestone_processor.deliver_canonical

    def counting(*args, **kwargs):
        calls.append(args[2])
        return original(*args, **kwargs)

    monkeypatch.setattr(milestone_processor, "deliver_canonical", counting)
    # An old server: the probe inspects a row without the idempotency keys.
    remote.old_server = True
    content = statement(5)
    stage(inbox, watcher, "blocked.qfx", content)

    assert len(calls) == 1  # one refusal, not one per row
    assert not remote.posts
    assert totals(engine) == (1, 5, 0)  # canonicals kept, no delivery rows
    assert list((inbox / "failed" / "needs-review").rglob("*.qfx"))
    assert stats.last_error == "sure_idempotency_unsupported:probe"
    assert stats.metrics.failed == 1
    (summary,) = recent_imports(engine)
    assert summary.outcome == "succeeded"
    assert summary.error_code == "sure_idempotency_unsupported:probe"
    assert (summary.rows, summary.delivered, summary.not_sent) == (5, 0, 5)
    assert summary.needs_review == 0

    # Support is now confirmed; re-dropping the same statement delivers all.
    remote.old_server = False
    processor_client = milestone_processor_client(watcher)
    processor_client._idempotency_supported = None
    calls.clear()
    stage(inbox, watcher, "again.qfx", content)
    assert len(remote.posts) == 5
    assert len(calls) == 5
    assert totals(engine) == (1, 5, 5)
    assert stats.metrics.success == 1
    (summary,) = recent_imports(engine)
    assert summary.error_code is None
    assert (summary.rows, summary.delivered, summary.not_sent) == (5, 5, 0)


def milestone_processor_client(watcher):
    return watcher.process_file.__self__.client


def test_unknown_remote_outcome_keeps_file_for_review(pilot):
    inbox, remote, engine, watcher, _, _, stats = pilot
    remote.faults.append("500")
    first = statement(1)
    stage(inbox, watcher, "uncertain.qfx", first)
    assert len(remote.posts) == 1
    assert list((inbox / "failed" / "needs-review").rglob("*.qfx"))
    assert stats.last_error == "import_needs_review"
    (summary,) = recent_imports(engine)
    assert summary.error_code == "import_needs_review"
    assert (summary.rows, summary.delivered, summary.needs_review) == (1, 0, 1)

    stage(inbox, watcher, "retry.qfx", first)
    assert len(remote.posts) == 1
    with Session(engine) as session:
        assert session.exec(select(Delivery)).one().state == "ambiguous"


@pytest.fixture
def browser(pilot, monkeypatch):
    inbox, _, _, _, _, route, _ = pilot
    monkeypatch.setenv("CONSUME_PATH", str(inbox))
    monkeypatch.setenv("SURE_SYNC_IMPORT_ROUTE", str(route))
    monkeypatch.setenv("SURE_SYNC_BROWSER_UPLOADS", "true")
    monkeypatch.setenv("DASHBOARD_USERNAME", "test-user")
    monkeypatch.setenv("DASHBOARD_PASSWORD", "test-placeholder")
    app = FastAPI()
    app.include_router(uploads.router)
    app.add_middleware(BasicAuthMiddleware)
    with TestClient(app) as client:
        yield client


def preview_upload(
    browser, data, kind="qfx", *, auth=("test-user", "test-placeholder"), **extra
):
    return browser.post(
        "/api/statement-upload/preview",
        headers={
            "Content-Type": "application/octet-stream",
            "X-Sure-Sync-Upload": "preview",
            "X-Statement-Format": kind,
            **extra,
        },
        auth=auth,
        content=data,
    )


def confirm_upload(browser, preview, *, auth=("test-user", "test-placeholder")):
    return browser.post(
        "/api/statement-upload/confirm",
        headers={
            "X-Sure-Sync-Upload": "confirm",
            "X-Statement-Token": preview["token"],
            "X-Statement-Proof": preview["proof"],
        },
        auth=auth,
    )


@pytest.mark.parametrize("pilot", ["qfx", "csv"], indirect=True)
def test_browser_uses_existing_worker_after_confirm(browser, pilot):
    inbox, remote, engine, watcher, _, _, stats = pilot
    is_csv = watcher.allowed_suffixes == {".csv"}
    data = b"Date,Memo,Amount\n2026-04-01,Deposit,-3.25\n" if is_csv else statement(1)
    suffix = "csv" if is_csv else "qfx"
    result = preview_upload(browser, data, kind=suffix)
    assert result.status_code == 200
    assert result.headers["Cache-Control"] == "no-store"
    preview = result.json()
    assert preview["account"] == "Test"
    assert (preview["new"], preview["matched"], preview["needs_review"]) == (1, 0, 0)
    staged = inbox / ".browser-uploads" / preview["token"]
    assert stat.S_IMODE(staged.stat().st_mode) == 0o600
    watcher.process_existing_files(inbox)
    assert not remote.posts and totals(engine) == (0, 0, 0)
    assert confirm_upload(browser, preview).status_code == 202
    assert confirm_upload(browser, preview).status_code == 409
    (file,) = inbox.glob(f"*.{suffix}")
    assert file.read_bytes() == data
    assert not staged.exists()
    assert not remote.posts
    # A legacy worker or a worker configured for another account must not pick it up.
    prefix = watcher.browser_prefix
    for mismatched in (None, "browser-upload-wrong-route-"):
        watcher.browser_prefix = mismatched
        watcher.process_existing_files(inbox)
        assert file.exists() and not remote.posts
    watcher.browser_prefix = prefix
    watcher.process_existing_files(inbox)
    assert stats.metrics.success == 1 and len(remote.posts) == 1
    assert totals(engine) == (1, 1, 1)
    [archived] = list((inbox / "processed").rglob(f"*.{suffix}"))
    assert archived.read_bytes() == data

    result = preview_upload(browser, data, kind=suffix)
    assert result.json()["exact_replay"] and result.json()["new"] == 0
    assert confirm_upload(browser, result.json()).status_code == 202
    watcher.process_existing_files(inbox)
    assert len(remote.posts) == 1 and totals(engine) == (1, 1, 1)


def test_browser_auth_size_format_and_csrf(browser, pilot, monkeypatch):
    inbox, _, engine, _, _, _, _ = pilot
    endpoint = "/api/statement-upload/preview"
    assert browser.post(endpoint).status_code == 401
    assert (
        browser.post(endpoint, auth=("test-user", "test-placeholder")).status_code
        == 403
    )
    assert (
        preview_upload(
            browser, statement(1), **{"Sec-Fetch-Site": "cross-site"}
        ).status_code
        == 403
    )
    assert preview_upload(browser, b"not a statement").status_code == 422
    assert preview_upload(browser, statement(1), kind="../../qfx").status_code == 415
    monkeypatch.setattr(uploads, "MAX_STATEMENT_BYTES", 10)
    assert preview_upload(browser, iter([b"x" * 6, b"x" * 6])).status_code == 413
    assert list((inbox / ".browser-uploads").iterdir()) == []
    monkeypatch.delenv("DASHBOARD_USERNAME")
    monkeypatch.delenv("DASHBOARD_PASSWORD")
    assert browser.post(endpoint).status_code == 404
    assert totals(engine) == (0, 0, 0)


def test_private_network_upload_keeps_preview_and_confirm_checks(
    browser, pilot, monkeypatch
):
    inbox, remote, _, watcher, _, _, _ = pilot
    monkeypatch.delenv("DASHBOARD_USERNAME")
    monkeypatch.delenv("DASHBOARD_PASSWORD")
    monkeypatch.setenv("SURE_SYNC_ALLOW_UNAUTHENTICATED_UPLOADS", "true")
    endpoint = "/api/statement-upload/preview"
    assert browser.post(endpoint).status_code == 403
    assert (
        preview_upload(
            browser, statement(1), auth=None, **{"Sec-Fetch-Site": "cross-site"}
        ).status_code
        == 403
    )
    response = preview_upload(browser, statement(1), kind="ofx", auth=None)
    assert response.status_code == 200
    preview = response.json()
    watcher.process_existing_files(inbox)
    assert not remote.posts
    assert (
        confirm_upload(browser, {**preview, "proof": "0" * 64}, auth=None).status_code
        == 409
    )
    assert confirm_upload(browser, preview, auth=None).status_code == 202
    assert confirm_upload(browser, preview, auth=None).status_code == 409
    watcher.process_existing_files(inbox)
    assert len(remote.posts) == 1


def test_browser_refuses_changed_file_or_plan(browser, pilot):
    inbox, remote, engine, watcher, _, _, _ = pilot
    data = statement(1)
    preview = preview_upload(browser, data).json()
    path = inbox / ".browser-uploads" / preview["token"]
    path.write_bytes(statement(2))
    assert confirm_upload(browser, preview).status_code == 409
    assert (
        confirm_upload(browser, {**preview, "token": "../unsafe.qfx"}).status_code
        == 400
    )
    assert not remote.posts and totals(engine) == (0, 0, 0)

    preview = preview_upload(browser, data).json()
    stage(inbox, watcher, "existing.qfx", data)
    assert confirm_upload(browser, preview).status_code == 409
    assert len(remote.posts) == 1 and totals(engine) == (1, 1, 1)


@pytest.fixture
def mapped_browser(browser, pilot, monkeypatch):
    from handlers.ofx_handler import OFXHandler

    from worker.handlers.intake_readiness import StabilityPolicy
    from worker.mapped_upload import MAPPED_UPLOAD_PREFIX, process_mapped_upload

    inbox, remote, engine, _, _, route_path, stats = pilot
    monkeypatch.delenv("SURE_SYNC_IMPORT_ROUTE")
    route_path.unlink()
    monkeypatch.delenv("DASHBOARD_USERNAME")
    monkeypatch.delenv("DASHBOARD_PASSWORD")
    monkeypatch.setenv("SURE_SYNC_ALLOW_UNAUTHENTICATED_UPLOADS", "true")

    def process(path):
        process_mapped_upload(
            path,
            engine,
            TransactionsClient(remote),
            processed_dir=inbox / "processed",
            failed_dir=inbox / "failed",
            stats=stats,
            stats_path=str(inbox / "stats.json"),
        )

    return OFXHandler(
        process,
        inbox=inbox,
        browser_prefix=MAPPED_UPLOAD_PREFIX,
        policy=StabilityPolicy(2, 0.002, 0.08),
    )


def mapped_headers(engine):
    from worker.mapped_upload import mapped_route, mapping_tag

    route, _ = mapped_route(engine, 1)
    return {"X-Statement-Account": "1", "X-Statement-Binding": mapping_tag(route)}


def confirm_mapped(browser, headers, preview):
    return browser.post(
        "/api/statement-upload/confirm",
        headers={
            "X-Sure-Sync-Upload": "confirm",
            "X-Statement-Token": preview["token"],
            "X-Statement-Proof": preview["proof"],
            **headers,
        },
    )


@pytest.mark.parametrize("kind", ["ofx", "qfx"])
def test_mapped_card_upload_without_route_or_bank_id(
    browser, mapped_browser, pilot, kind
):
    inbox, remote, engine, _, _, _, _ = pilot
    with Session(engine) as session:
        account = session.get(Account, 1)
        account.account_id = "000004321"
        account.bank_id = ""
        session.add(account)
        session.commit()
    headers = mapped_headers(engine)
    data = (FIXTURES / "xml-card.qfx").read_bytes()
    wrong = data.replace(b"000004321", b"999999999")
    assert preview_upload(browser, data, kind, auth=None).status_code == 400
    assert preview_upload(browser, wrong, kind, auth=None, **headers).status_code == 422
    response = preview_upload(browser, data, kind, auth=None, **headers)
    assert response.status_code == 200, response.text
    preview = response.json()
    assert preview["new"] == 1
    mapped_browser.process_existing_files(inbox)
    assert not remote.posts and totals(engine) == (0, 0, 0)
    assert confirm_mapped(browser, headers, preview).status_code == 202
    assert confirm_mapped(browser, headers, preview).status_code == 409
    mapped_browser.process_existing_files(inbox)
    assert len(remote.posts) == 1 and remote.posts[0]["account_id"] == SURE_ACCOUNT
    response = preview_upload(browser, data, kind, auth=None, **headers)
    assert response.json()["exact_replay"]
    assert confirm_mapped(browser, headers, response.json()).status_code == 202
    mapped_browser.process_existing_files(inbox)
    assert len(remote.posts) == 1 and totals(engine) == (1, 1, 1)


@pytest.mark.parametrize("when", ["after_preview", "after_confirm", "bytes_changed"])
def test_mapped_upload_does_not_send_after_a_change(
    browser, mapped_browser, pilot, when
):
    from worker.mapped_upload import MAPPED_UPLOAD_PREFIX

    inbox, remote, engine, _, _, _, _ = pilot
    headers = mapped_headers(engine)
    result = preview_upload(browser, statement(1), auth=None, **headers)
    assert result.status_code == 200, result.text
    preview = result.json()
    if when != "after_preview":
        assert confirm_mapped(browser, headers, preview).status_code == 202
    if when == "bytes_changed":
        (queued,) = inbox.glob(f"{MAPPED_UPLOAD_PREFIX}*")
        queued.write_bytes(statement(2))
    else:
        with Session(engine) as session:
            account = session.get(Account, 1)
            account.sure_account_id = "reassigned-account"
            session.add(account)
            session.commit()
    if when == "after_preview":
        assert confirm_mapped(browser, headers, preview).status_code == 409
    mapped_browser.process_existing_files(inbox)
    assert not remote.posts and totals(engine) == (0, 0, 0)


def test_mapped_upload_rejects_legacy_history_and_wrong_bank(
    browser, mapped_browser, pilot
):
    from core.models.account_sync import AccountSync

    _, remote, engine, _, _, _, _ = pilot
    headers = mapped_headers(engine)
    wrong_bank = statement(1).replace(b"123456780", b"987654321")
    assert preview_upload(browser, wrong_bank, auth=None, **headers).status_code == 422
    with Session(engine) as session:
        session.add(AccountSync(account_id=1))
        session.commit()
    response = preview_upload(browser, statement(1), auth=None, **headers)
    assert response.status_code == 422
    assert "legacy file-drop imports" in response.json()["detail"]
    assert not remote.posts
