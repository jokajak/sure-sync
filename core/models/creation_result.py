from dataclasses import dataclass

# Machine-readable outcome of TransactionsClient.create(). ``status`` is
# optional so existing CreationResult(...) calls keep working.
CREATED = "created"
DUPLICATE = "duplicate"
INVALID = "invalid"
# A remote transaction with the same account, date, name and magnitude but
# the opposite sign exists. Releases before #3 derived the direction from
# TRNTYPE, so it may be this transaction posted with the wrong sign. Nothing
# is sent or changed remotely; a person has to reconcile it.
REVIEW_NEEDED = "review_needed"

# Statuses of TransactionsClient.create_idempotent() (#7). EXISTING: Sure
# already held an entry with this (account, source, external_id) and returned
# it (HTTP 200) instead of creating one. AMBIGUOUS: the request may or may
# not have been applied (timeout, connection error, 5xx); only a retry with
# the same external_id resolves it. FAILED: definitely not applied, or the
# server broke the idempotency contract; ``code`` says which.
EXISTING = "existing"
AMBIGUOUS = "ambiguous"
FAILED = "failed"
# REVIEW: Sure answered for this external_id, but the entry it returned does
# not match the request (echo, account, date, currency or amount). It is not
# delivered and is never retried; ``code`` says which check failed and
# ``mismatched_fields`` which fields differ.
REVIEW = "review"

LEGACY_OPPOSITE_SIGN_MESSAGE = "review needed: legacy opposite-sign candidate"


@dataclass
class CreationResult:
    is_successful: bool
    is_duplicate: bool
    message: str = ""
    status: str | None = None
    # Sure's transaction id, when the server returned one (idempotent path).
    remote_id: str | None = None
    # Safe error code (core.helpers.errors grammar) for FAILED / AMBIGUOUS.
    code: str | None = None
    # Field names (fixed words) that differed, for REVIEW.
    mismatched_fields: tuple[str, ...] = ()
    # Parsed Retry-After of a 429 (seconds; inf if too large to represent),
    # None if absent or malformed. Only for a later read-only check.
    retry_after_seconds: float | None = None

    @property
    def needs_review(self) -> bool:
        return self.status in (REVIEW_NEEDED, REVIEW)
