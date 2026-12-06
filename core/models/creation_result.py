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

LEGACY_OPPOSITE_SIGN_MESSAGE = "review needed: legacy opposite-sign candidate"


@dataclass
class CreationResult:
    is_successful: bool
    is_duplicate: bool
    message: str = ""
    status: str | None = None

    @property
    def needs_review(self) -> bool:
        return self.status == REVIEW_NEEDED
