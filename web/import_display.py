"""Plain-language display of statement imports on the dashboard (#96).

The single Python home of the explanations for the fixed failure codes. The
same wording is mirrored in ``web/static/app.js`` for the top bar; a test
keeps the two in sync. Only fixed codes and counters are handled here.
"""

from core.services.import_history import ImportSummary

CODE_EXPLANATIONS = {
    "sure_idempotency_unsupported:probe": (
        "Sure could not confirm duplicate-safe imports, so nothing was sent. "
        "The file was moved to needs-review; upload it again once resolved."
    ),
    "sure_api_error:connection": (
        "Sure could not be reached. Nothing was lost; upload the file again later."
    ),
    "import_needs_review": "Some rows need review before they can be sent.",
}


def explain_code(code: str | None) -> str:
    """Explanation for a code; unknown codes are shown as the code itself."""
    if not code:
        return ""
    return CODE_EXPLANATIONS.get(code, code)


def import_status(item: ImportSummary) -> tuple[str, str]:
    """``(label, css_class)`` summarizing how far an import got."""
    code = item.error_code
    if item.outcome == "failed":
        return "Failed", "failed"
    if item.not_sent > 0 and code:
        return "Not sent", "blocked"
    if item.needs_review > 0 or code == "import_needs_review":
        return "Needs review", "review"
    if item.outcome == "pending" and not code:
        return "In progress", "pending"
    if code:
        return "Needs attention", "review"
    if item.delivered == item.rows:
        return "Delivered", "delivered"
    return "Needs attention", "review"
