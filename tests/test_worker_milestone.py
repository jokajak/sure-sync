"""Actual watcher, parsers, SQLite, planner and HTTP client with a fake Sure."""

import json
import re
from pathlib import Path

import pytest
from sqlmodel import Session, select
from test_durable_delivery import SURE_ACCOUNT, FakeSure
from watchdog.events import FileMovedEvent

from core import db
from core.clients.transactions_client import TransactionsClient
from core.models.account import Account
from core.models.provenance import CanonicalTransaction, Delivery, StatementImport
from core.models.stats import AppStats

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

    stage(inbox, watcher, "replay.qfx", original_bytes)
    assert totals(engine) == (1, 3, 3)
    assert len(remote.posts) == 6
    assert stats.metrics.success == 1


def test_unknown_remote_outcome_keeps_file_for_review(pilot):
    inbox, remote, engine, watcher, _, _, stats = pilot
    remote.faults.append("500")
    first = statement(1)
    stage(inbox, watcher, "uncertain.qfx", first)
    assert len(remote.posts) == 1
    assert list((inbox / "failed" / "needs-review").rglob("*.qfx"))
    assert stats.last_error == "import_needs_review"

    stage(inbox, watcher, "retry.qfx", first)
    assert len(remote.posts) == 1
    with Session(engine) as session:
        assert session.exec(select(Delivery)).one().state == "ambiguous"
