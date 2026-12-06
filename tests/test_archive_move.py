import errno
import stat
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from core.helpers import file
from core.helpers.labels import file_label
from core.models.stats import AppStats

STATEMENT_ONE = b"<OFX><STMTTRN><DTPOSTED>20260102<TRNAMT>-4.50</STMTTRN></OFX>"
STATEMENT_TWO = b"<OFX><STMTTRN><DTPOSTED>20260102<TRNAMT>-16.25</STMTTRN></OFX>"
POSTED = date(2026, 1, 2)


def target_for(tmp_path, name):
    return Path(
        file.archive_file(
            tmp_path / "processed",
            "Example Bank",
            "Example Account",
            name,
            POSTED,
            POSTED,
        )
    )


def test_preserves_both_same_range_archives_privately(tmp_path):
    first = tmp_path / "first.ofx"
    second = tmp_path / "second.ofx"
    first.write_bytes(STATEMENT_ONE)
    second.write_bytes(STATEMENT_TWO)
    first.chmod(0o600)
    second.chmod(0o644)
    target = target_for(tmp_path, first.name)
    assert target == target_for(tmp_path, second.name)
    assert not target.parent.exists()

    saved_one = file.move(first, target)
    saved_two = file.move(second, target)

    assert saved_one == target
    assert saved_two != saved_one and saved_two.suffix == ".ofx"
    assert saved_one.read_bytes() == STATEMENT_ONE
    assert saved_two.read_bytes() == STATEMENT_TWO
    assert not first.exists() and not second.exists()
    assert stat.S_IMODE(saved_two.stat().st_mode) == 0o600
    assert stat.S_IMODE(saved_two.parent.stat().st_mode) == 0o700
    assert sorted(saved_one.parent.iterdir()) == sorted([saved_one, saved_two])


def test_concurrent_publishers_never_overwrite_another_archive(tmp_path):
    target = target_for(tmp_path, "statement.ofx")
    incoming = []
    for number in range(16):
        source = tmp_path / f"incoming-{number}.ofx"
        content = STATEMENT_ONE + str(number).encode()
        source.write_bytes(content)
        incoming.append((source, content))

    with ThreadPoolExecutor(max_workers=8) as pool:
        saved = list(pool.map(lambda item: file.move(item[0], target), incoming))

    assert len(set(saved)) == len(incoming)
    assert target in saved
    assert [path.read_bytes() for path in saved] == [item[1] for item in incoming]
    assert not any(source.exists() for source, _ in incoming)


def test_publication_failure_retains_source_and_existing_archive(tmp_path, monkeypatch):
    source = tmp_path / "incoming-private-name.ofx"
    source.write_bytes(STATEMENT_TWO)
    target = target_for(tmp_path, source.name)
    target.parent.mkdir(parents=True)
    target.write_bytes(STATEMENT_ONE)

    def hardlink_unsupported(_source, _target):
        raise OSError(errno.EOPNOTSUPP, "private underlying filesystem path")

    monkeypatch.setattr(file.os, "link", hardlink_unsupported)
    with pytest.raises(file.ArchiveError, match="did not remove the input") as failure:
        file.move(source, target)

    assert "private" not in str(failure.value)
    assert source.read_bytes() == STATEMENT_TWO
    assert target.read_bytes() == STATEMENT_ONE
    assert list(target.parent.iterdir()) == [target]


def test_copy_failure_cleans_stage_and_keeps_source(tmp_path, monkeypatch):
    source = tmp_path / "statement.ofx"
    source.write_bytes(STATEMENT_ONE)
    target = target_for(tmp_path, source.name)

    def short_copy(_source, stage):
        stage.write(b"partial")
        raise OSError(errno.ENOSPC, "short write")

    monkeypatch.setattr(file.shutil, "copyfileobj", short_copy)
    with pytest.raises(file.ArchiveError, match="did not remove the input"):
        file.move(source, target)

    assert source.read_bytes() == STATEMENT_ONE
    assert not list(target.parent.iterdir())


def test_source_removal_error_retains_both_copies(tmp_path, monkeypatch):
    source = tmp_path / "statement.ofx"
    source.write_bytes(STATEMENT_ONE)
    target = target_for(tmp_path, source.name)
    original_unlink = Path.unlink

    def restricted_unlink(path, **kwargs):
        if path == source:
            raise PermissionError("incoming directory removal forbidden")
        return original_unlink(path, **kwargs)

    monkeypatch.setattr(Path, "unlink", restricted_unlink)
    with pytest.raises(file.ArchiveError, match="did not remove the input"):
        file.move(source, target)

    assert source.read_bytes() == target.read_bytes() == STATEMENT_ONE


def test_failure_to_archive_failed_input_returns_and_records_safe_status(
    tmp_path, monkeypatch
):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "worker"))
    processor_module = import_module("processors.ofx_processor")
    monkeypatch.setattr(processor_module, "DATA_PATH", str(tmp_path))
    monkeypatch.setattr(processor_module, "FAILED_DIR", str(tmp_path / "failed"))

    source = tmp_path / "synthetic.ofx"
    source.write_bytes(STATEMENT_ONE)
    parser = Mock()
    parser.parse.side_effect = ValueError("Synthetic unsupported statement")
    stats = AppStats()
    processor = processor_module.OFXProcessor(parser, Mock(), {}, stats)

    def unavailable(_source, _target):
        raise PermissionError("private archive location")

    monkeypatch.setattr(file.os, "link", unavailable)
    processor.process(source)

    assert source.read_bytes() == STATEMENT_ONE
    saved = AppStats.load(str(tmp_path / "stats.json"))
    assert saved.metrics.failed == 1
    # Only the opaque label and a fixed code reach stats.json (#44).
    assert saved.last_file == file_label("synthetic.ofx")
    assert saved.last_error == "archive_error:not_removed"


@pytest.mark.parametrize("unsupported_operation", ["link", "directory_sync"])
def test_unsupported_processed_archive_blocks_all_sure_requests(
    tmp_path, monkeypatch, unsupported_operation
):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "worker"))
    processor_module = import_module("processors.ofx_processor")
    monkeypatch.setattr(processor_module, "DATA_PATH", str(tmp_path))
    monkeypatch.setattr(processor_module, "PROCESSED_DIR", str(tmp_path / "processed"))

    source = tmp_path / "synthetic.ofx"
    source.write_bytes(STATEMENT_ONE)
    parser = Mock()
    parser.parse.return_value = [
        {"bank_id": "bank-1", "account_id": "acct-1", "date": POSTED}
    ]
    mapping = SimpleNamespace(
        bank_name="Example Bank",
        account_name="Example Account",
        sure_account_id="fake-remote-account",
    )
    sure = Mock()
    stats = AppStats()
    processor = processor_module.OFXProcessor(
        parser, sure, {"bank-1:acct-1": mapping}, stats
    )

    def unsupported(*_args):
        raise OSError(errno.EOPNOTSUPP, "private unavailable archive location")

    if unsupported_operation == "link":
        monkeypatch.setattr(file.os, "link", unsupported)
    else:
        monkeypatch.setattr(file, "_sync_archive_directory", unsupported)

    processor.process(source)

    assert not sure.mock_calls
    assert source.read_bytes() == STATEMENT_ONE
    assert not any(path.is_file() for path in (tmp_path / "processed").rglob("*"))
    saved = AppStats.load(str(tmp_path / "stats.json"))
    assert saved.metrics.failed == 1
    # Only the opaque label and a fixed code reach stats.json (#44).
    assert saved.last_file == file_label("synthetic.ofx")
    assert saved.last_error == "archive_error:unavailable"
