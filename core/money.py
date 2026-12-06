"""Exact monetary amount handling.

Amounts are carried as ``decimal.Decimal`` from the OFX parser through to the
Sure API and the local database. Floats are never accepted, because a float
cannot represent most decimal amounts exactly (0.1 + 0.2 != 0.3).

Sure stores entry amounts as ``decimal(19,4)`` and, on create, converts the
submitted amount with Ruby's ``String#to_f`` (an IEEE double). An amount only
round-trips exactly when it has at most 4 fractional digits and at most 15
significant digits (a double preserves any 15 significant decimal digits), so
anything beyond that is rejected locally rather than silently rounded by Sure.

Sign conventions:
  * OFX ``TRNAMT``: positive = money into the account, negative = money out.
  * Sure entries:   positive = outflow (expense), negative = inflow (income).

Context independence: Decimal arithmetic (``abs()``, unary ``-``,
``normalize()``, ``scaleb()``, ``quantize()``) rounds to the *ambient*
``decimal`` context precision (28 digits by default, and whatever a caller
set with ``localcontext()``). Nothing here may depend on it, so digit counts
are read from ``as_tuple()`` of the original value, signs are changed with
``copy_abs()`` / ``copy_negate()``, and the one deliberate rounding
(``amounts_match``) runs in an explicit local context that is wide enough
to be exact apart from the requested quantization.
"""

import re
from decimal import ROUND_HALF_UP, Context, Decimal, InvalidOperation

# decimal(19,4) on Sure's side.
MAX_FRACTION_DIGITS = 4
MAX_INTEGER_DIGITS = 15
# Ruby's String#to_f is a double: only 15 significant digits are guaranteed
# to survive the decimal -> double -> decimal round trip.
MAX_SIGNIFICANT_DIGITS = 15

INCOME = "income"
EXPENSE = "expense"

_DECIMAL_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)$")


class AmountError(ValueError):
    """Raised when a value is not an exact, Sure-representable amount."""


def parse_decimal(value) -> Decimal:
    """Parse ``value`` into a finite ``Decimal`` without any precision loss.

    Accepts ``Decimal``, ``int`` and plain fixed-point strings (optional sign,
    digits, optional ``.`` fraction; surrounding whitespace is stripped).
    Rejects floats, bools, NaN/Infinity, exponents, empty strings and
    localized strings such as ``"$1,234.56"``.
    """
    if isinstance(value, bool):
        raise AmountError(f"Invalid amount type: {type(value).__name__}")
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, int):
        result = Decimal(value)
    elif isinstance(value, str):
        text = value.strip()
        if not _DECIMAL_RE.match(text):
            raise AmountError("Invalid amount: not a plain finite decimal")
        try:
            result = Decimal(text)
        except InvalidOperation as e:  # pragma: no cover - regex guards this
            raise AmountError("Invalid amount: not a plain finite decimal") from e
    else:
        # float included: it is already inexact, refuse to guess.
        raise AmountError(f"Invalid amount type: {type(value).__name__}")

    if not result.is_finite():
        raise AmountError("Invalid amount: not a plain finite decimal")
    return result


def _significant_tuple(amount: Decimal):
    """``as_tuple()`` with trailing zeros stripped, without any rounding.

    Equivalent to ``amount.normalize().as_tuple()`` for a finite non-zero
    amount, but independent of the ambient decimal context (``normalize``
    rounds to the context precision first).
    """
    sign, digits, exponent = amount.as_tuple()
    digits = list(digits)
    while len(digits) > 1 and digits[-1] == 0:
        digits.pop()
        exponent += 1
    return sign, tuple(digits), exponent


def validate_sure_amount(amount: Decimal) -> Decimal:
    """Ensure ``amount`` can be stored by Sure exactly; return it unchanged.

    Trailing fractional zeros do not count (``1.23000`` is fine).
    """
    amount = parse_decimal(amount)
    if amount.is_zero():
        return amount

    _sign, digits, exponent = _significant_tuple(amount)
    fraction_digits = max(0, -exponent)
    integer_digits = max(0, len(digits) + exponent)
    significant_digits = len(digits)

    if fraction_digits > MAX_FRACTION_DIGITS:
        raise AmountError(
            f"Amount has {fraction_digits} fractional digits; "
            f"Sure stores at most {MAX_FRACTION_DIGITS}"
        )
    if integer_digits > MAX_INTEGER_DIGITS:
        raise AmountError(
            f"Amount has {integer_digits} integer digits; "
            f"Sure stores at most {MAX_INTEGER_DIGITS}"
        )
    if significant_digits > MAX_SIGNIFICANT_DIGITS:
        raise AmountError(
            f"Amount has {significant_digits} significant digits; "
            f"at most {MAX_SIGNIFICANT_DIGITS} survive Sure's API without rounding"
        )
    return amount


def to_api_string(amount) -> str:
    """Fixed-point string for an amount (never exponent notation).

    Trailing zeros are kept as given (``Decimal("5.10")`` -> ``"5.10"``);
    negative zero is rendered without its sign.
    """
    amount = parse_decimal(amount)
    if amount.is_zero():
        amount = amount.copy_abs()
    # format(..., "f") without a precision never rounds.
    return format(amount, "f")


def ofx_amount_to_nature(amount) -> tuple[Decimal, str]:
    """Map a signed OFX ``TRNAMT`` to ``(absolute amount, nature)``.

    The sign is authoritative (TRNTYPE is only a hint and is ignored):
    positive -> ``"income"``, negative -> ``"expense"``. A zero amount is
    reported as ``"expense"``; it has no direction, and Sure stores
    ``0`` identically for either nature.
    """
    amount = parse_decimal(amount)
    nature = INCOME if amount > 0 else EXPENSE
    return amount.copy_abs(), nature


def to_sure_entry_amount(amount, nature: str) -> Decimal:
    """Signed amount in Sure's entry convention (positive = outflow)."""
    amount = parse_decimal(amount).copy_abs()
    return amount.copy_negate() if nature == INCOME else amount


# Minor units per currency for interpreting Sure's ``*_amount_cents`` fields
# (Money::Currency#minor_unit_conversion). Anything not listed uses 2 digits.
_ZERO_DECIMAL_CURRENCIES = {
    "BIF",
    "CLP",
    "DJF",
    "GNF",
    "ISK",
    "JPY",
    "KMF",
    "KRW",
    "PYG",
    "RWF",
    "UGX",
    "UYI",
    "VND",
    "VUV",
    "XAF",
    "XOF",
    "XPF",
}
_THREE_DECIMAL_CURRENCIES = {"BHD", "IQD", "JOD", "KWD", "LYD", "OMR", "TND"}


def minor_unit_digits(currency) -> int:
    code = (currency or "").upper()
    if code in _ZERO_DECIMAL_CURRENCIES:
        return 0
    if code in _THREE_DECIMAL_CURRENCIES:
        return 3
    return 2


# Read-back precision levels, see sure_entry_amount_from_payload().
EXACT = "exact"  # unrounded stored value, signed
MINOR_UNIT = "minor_unit"  # rounded to the currency's minor unit, signed
UNSIGNED_MINOR_UNIT = "unsigned"  # rounded and sign unreliable (localized string)


def sure_entry_amount_from_payload(payload: dict):
    """Read the entry amount (positive = outflow) from a Sure transaction JSON.

    Returns ``(amount, precision)``: ``amount_decimal`` gives an ``EXACT``
    value, ``signed_amount_cents`` a ``MINOR_UNIT`` one and, as a last resort,
    the localized ``amount`` string an ``UNSIGNED_MINOR_UNIT`` one.
    Returns ``(None, None)`` when no usable amount is present.
    """
    raw = payload.get("amount_decimal")
    if raw is not None:
        try:
            return parse_decimal(str(raw)), EXACT
        except AmountError:
            pass

    cents = payload.get("signed_amount_cents")
    if isinstance(cents, int) and not isinstance(cents, bool):
        # signed_amount_cents is positive for income, i.e. the opposite of the
        # entry convention.
        digits = minor_unit_digits(payload.get("currency"))
        # Built from a string so no context rounding can apply.
        return Decimal(f"{-cents}E-{digits}"), MINOR_UNIT

    localized = payload.get("amount")
    if isinstance(localized, str):
        parsed = parse_localized_amount(localized)
        if parsed is not None:
            return parsed, UNSIGNED_MINOR_UNIT

    return None, None


def parse_localized_amount(amount_str: str):
    """Best-effort parse of Sure's localized ``amount`` string into a Decimal.

    Last resort only: the localized format may use either separator and an
    accounting sign convention. ``"$1,234.56"`` -> ``Decimal("1234.56")``,
    ``"1.234,56 €"`` -> ``Decimal("1234.56")``.
    """
    cleaned = re.sub(r"[^\d,.\-]", "", amount_str or "")
    if "," in cleaned and "." in cleaned:
        if cleaned.find(",") < cleaned.find("."):
            cleaned = cleaned.replace(",", "")
        else:
            cleaned = cleaned.replace(".", "").replace(",", ".")
    elif "," in cleaned:
        cleaned = cleaned.replace(",", ".")
    try:
        return parse_decimal(cleaned)
    except AmountError:
        return None


def amounts_match(expected, actual, precision, currency=None) -> bool:
    """Compare a signed entry amount with one read back from Sure.

    ``EXACT`` read-backs are compared exactly (trailing zeros are irrelevant).
    Rounded read-backs are compared against ``expected`` rounded half-up to
    the currency's minor unit, as Sure rounds them; for ``UNSIGNED_MINOR_UNIT``
    only magnitudes are compared.
    """
    if expected is None or actual is None:
        return False
    if precision == EXACT:
        return expected == actual
    minor = minor_unit_digits(currency)
    quantum = Decimal(f"1E-{minor}")
    exp_q = _quantize_half_up(expected, quantum, minor)
    act_q = _quantize_half_up(actual, quantum, minor)
    if precision == UNSIGNED_MINOR_UNIT:
        return exp_q.copy_abs() == act_q.copy_abs()
    return exp_q == act_q


def _quantize_half_up(value: Decimal, quantum: Decimal, minor: int) -> Decimal:
    """Round to ``quantum`` half-up in a private context with enough digits.

    The result has at most ``integer digits + minor`` digits, so a precision
    of ``len(digits) + |exponent| + minor + 1`` can never overflow, whatever
    the ambient context says.
    """
    _sign, digits, exponent = value.as_tuple()
    context = Context(
        prec=len(digits) + abs(exponent) + minor + 1,
        rounding=ROUND_HALF_UP,
        traps=[InvalidOperation],
    )
    return value.quantize(quantum, context=context)
