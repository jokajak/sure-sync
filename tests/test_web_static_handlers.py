"""Every inline event handler in the dashboard templates must exist (#78)."""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from web.import_display import CODE_EXPLANATIONS

WEB = Path(__file__).resolve().parent.parent / "web"
TEMPLATES = sorted((WEB / "templates").glob("*.html"))
APP_JS = (WEB / "static" / "app.js").read_text(encoding="utf-8")

# Inline handlers such as onclick="openModal()" or onsubmit="...; saveAccount();"
HANDLER = re.compile(r'\bon[a-z]+="([^"]*)"')
CALL = re.compile(r"\b([A-Za-z_$][\w$]*)\s*\(")
# Names that are not ours: built-ins and methods called on built-in objects.
BUILTINS = {"preventDefault", "stopPropagation", "alert", "confirm"}


def _defined(name: str) -> bool:
    return (
        re.search(rf"(?:^|\n)\s*(?:async\s+)?function\s+{re.escape(name)}\s*\(", APP_JS)
        is not None
        or re.search(rf"(?:^|\n)\s*(?:const|let|var)\s+{re.escape(name)}\s*=", APP_JS)
        is not None
    )


def _handler_calls():
    for template in TEMPLATES:
        text = template.read_text(encoding="utf-8")
        for body in HANDLER.findall(text):
            for name in CALL.findall(body):
                if name not in BUILTINS:
                    yield template.name, name


def test_templates_have_inline_handlers():
    assert list(_handler_calls()), "expected at least one inline handler"


@pytest.mark.parametrize(("template", "name"), sorted(set(_handler_calls())))
def test_inline_handler_is_defined_in_app_js(template, name):
    assert _defined(name), f"{template} calls {name}() but app.js does not define it"


def test_delete_row_waits_for_server_confirmation():
    # The row's button opens the confirmation modal; it must not remove the
    # row (or send the DELETE) before the user confirms.
    accounts = (WEB / "templates" / "accounts.html").read_text(encoding="utf-8")
    assert "deleteRow(this)" not in accounts
    assert "openDeleteModal(" in accounts
    assert re.search(r"if \(await deleteAccount\(id\)\) deleteRow\(btn\);", APP_JS)


# Executable check of the delete flow (#81): run app.js in Node against a fake
# DOM and fetch. Cancel sends nothing; only {"success": true} removes the row.
HARNESS = Path(__file__).resolve().parent / "js" / "delete_account_harness.js"
EXPECTED_DELETE = {
    "cancel_button": (0, False),
    "cancel_overlay": (0, False),
    "success_true": (1, True),
    "success_false": (1, False),
    "success_truthy_string": (1, False),
    "body_null": (1, False),
    "body_malformed": (1, False),
    "http_500": (1, False),
    "redirect_manual": (1, False),
    "redirect_followed": (1, False),
    "network_failure": (1, False),
}


@pytest.fixture(scope="module")
def delete_flow():
    node = shutil.which("node")
    if node is None:
        if os.environ.get("CI"):
            pytest.fail("node is required in CI to run the delete-flow harness")
        pytest.skip("node is not installed")
    result = subprocess.run(
        [node, str(HARNESS), str(WEB / "static" / "app.js")],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    runs = [json.loads(line) for line in result.stdout.splitlines() if line]
    return {run["name"]: run for run in runs}


@pytest.mark.parametrize("scenario", sorted(EXPECTED_DELETE))
def test_delete_flow(delete_flow, scenario):
    requests, removed = EXPECTED_DELETE[scenario]
    run = delete_flow[scenario]
    assert len(run["requests"]) == requests
    assert run["rowRemoved"] is removed
    assert run["modal"] == "none"
    # Every outcome other than a confirmed delete tells the user it failed.
    assert run["alerts"] == (1 if requests and not removed else 0)
    for request in run["requests"]:
        assert request == {
            "url": "/api/accounts/7",
            "method": "DELETE",
            "redirect": "manual",
        }


# Executable check of the upload outcome display (#96): a 202 means queued,
# and the import's failure code is shown only once processed moved past the
# value read before confirming (last_error is global and latest-only).
UPLOAD_HARNESS = Path(__file__).resolve().parent / "js" / "upload_harness.js"
QUEUED = "Queued for import (ref-1). Queued does not mean imported yet;"


@pytest.fixture(scope="module")
def upload_flow():
    node = shutil.which("node")
    if node is None:
        if os.environ.get("CI"):
            pytest.fail("node is required in CI to run the upload harness")
        pytest.skip("node is not installed")
    result = subprocess.run(
        [node, str(UPLOAD_HARNESS), str(WEB / "static" / "upload.js")],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    runs = [json.loads(line) for line in result.stdout.splitlines() if line]
    return {run["name"]: run for run in runs}


@pytest.mark.parametrize(
    ("scenario", "expected"),
    [
        ("idempotency", "moved to needs-review; upload it again once resolved."),
        ("stale_error_ignored", "Import finished (ref-1)."),
        ("connection", "Nothing was lost; upload the file again later."),
        ("needs_review", "some rows need review."),
        ("unknown_code", "sure_api_error:500"),
        ("success", "Import finished (ref-1)."),
        ("never_finishes", "Still waiting for the import to finish"),
        ("baseline_unavailable", QUEUED),
    ],
)
def test_upload_outcome(upload_flow, scenario, expected):
    run = upload_flow[scenario]
    assert run["afterConfirm"].startswith(QUEUED)
    assert expected in run["final"]
    assert run["innerHTML"] == ""


def test_upload_js_never_renders_html():
    source = (WEB / "static" / "upload.js").read_text()
    assert "innerHTML" not in source


# Top-bar last_error rendering (#96): plain-language text, hidden when '-',
# assigned through textContent only.
LAST_ERROR_HARNESS = Path(__file__).resolve().parent / "js" / "last_error_harness.js"


@pytest.fixture(scope="module")
def last_error_flow():
    node = shutil.which("node")
    if node is None:
        if os.environ.get("CI"):
            pytest.fail("node is required in CI to run the last-error harness")
        pytest.skip("node is not installed")
    result = subprocess.run(
        [node, str(LAST_ERROR_HARNESS), str(WEB / "static" / "app.js")],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    runs = [json.loads(line) for line in result.stdout.splitlines() if line]
    return {run["name"]: run for run in runs}


@pytest.mark.parametrize(
    ("scenario", "hidden", "text", "file"),
    [
        ("none", True, "", ""),
        ("missing", True, "", ""),
        (
            "idempotency",
            False,
            CODE_EXPLANATIONS["sure_idempotency_unsupported:probe"],
            "(ofx-1)",
        ),
        ("connection", False, CODE_EXPLANATIONS["sure_api_error:connection"], ""),
        ("needs_review", False, CODE_EXPLANATIONS["import_needs_review"], ""),
        ("unknown", False, "sure_api_error:500", ""),
        ("markup", False, "<img src=x onerror=alert(1)>", "(<b>f</b>)"),
    ],
)
def test_last_error_display(last_error_flow, scenario, hidden, text, file):
    run = last_error_flow[scenario]
    assert run["hidden"] is hidden
    assert run["text"] == text
    assert run["file"] == file
    assert run["innerHTML"] == ""


def test_dashboard_js_wording_matches_python_mapping():
    for code, text in CODE_EXPLANATIONS.items():
        js_text = "".join(
            re.findall(r'"([^"]*)"', _failure_text_entry(code)),
        )
        assert text in js_text.replace('" + "', "")


def _failure_text_entry(code: str) -> str:
    start = APP_JS.index(f'"{code}":') + len(code) + 3
    return APP_JS[start : APP_JS.index(",\n", start)]
