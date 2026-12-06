"""Every inline event handler in the dashboard templates must exist (#78)."""

import re
from pathlib import Path

import pytest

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
