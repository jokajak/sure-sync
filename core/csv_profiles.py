"""Read-only CSV normalization; no account matching, persistence, or network I/O."""

from __future__ import annotations

import csv
import re
import tomllib
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Iterable, TextIO


class CsvImportError(ValueError):
    """A safe diagnostic: never includes raw fields or header text."""


@dataclass(frozen=True)
class CsvProfile:
    name: str
    version: int
    date_format: str
    date_column: str
    description_column: str
    currency: str | None = None
    currency_column: str | None = None
    amount_column: str | None = None
    debit_column: str | None = None
    credit_column: str | None = None
    reference_column: str | None = None
    delimiter: str = ","
    skip_lines: int = 0
    decimal_separator: str = "."
    invert_amount: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not re.fullmatch(
            r"[a-z0-9][a-z0-9_-]{0,63}", self.name
        ):
            raise CsvImportError("Profile name must be a lowercase ID.")
        if type(self.version) is not int or self.version < 1:
            raise CsvImportError("Profile version must be a positive integer.")
        if not isinstance(self.date_format, str) or not self.date_format.strip():
            raise CsvImportError("Profile date_format must be a nonempty string.")
        # strptime otherwise silently fills omitted calendar fields (e.g. year 1900).
        examples = (date(2001, 2, 13), date(2037, 11, 25))
        try:
            complete = all(
                datetime.strptime(
                    example.strftime(self.date_format), self.date_format
                ).date()
                == example
                for example in examples
            )
        except (ValueError, OverflowError):
            complete = False
        if not complete:
            raise CsvImportError(
                "Profile date_format must parse a complete calendar date."
            )
        if self.currency is not None and (
            not isinstance(self.currency, str)
            or not re.fullmatch("[A-Z]{3}", self.currency)
        ):
            raise CsvImportError(
                "Profile currency must be a three-letter uppercase code."
            )
        if (self.currency is None) == (self.currency_column is None):
            raise CsvImportError(
                "Configure exactly one of currency or currency_column."
            )
        if self.amount_column is None:
            if self.debit_column is None or self.credit_column is None:
                raise CsvImportError(
                    "Configure amount_column or both debit and credit columns."
                )
        elif self.debit_column is not None or self.credit_column is not None:
            raise CsvImportError("Signed and split amount mappings cannot be combined.")
        if type(self.invert_amount) is not bool or (
            self.invert_amount and self.amount_column is None
        ):
            raise CsvImportError(
                "invert_amount must be boolean and only applies to signed amounts."
            )
        if not isinstance(self.delimiter, str) or (
            len(self.delimiter) != 1 or self.delimiter in '"\r\n\0'
        ):
            raise CsvImportError(
                "Profile delimiter must be a single non-quote character."
            )
        if type(self.skip_lines) is not int or not 0 <= self.skip_lines <= 1000:
            raise CsvImportError(
                "Profile skip_lines must be an integer from 0 through 1000."
            )
        if self.decimal_separator not in (".", ","):
            raise CsvImportError("Profile decimal_separator must be '.' or ','.")
        if self.date_column is None or self.description_column is None:
            raise CsvImportError("Date and description columns are required.")
        if any(not isinstance(col, str) or not col.strip() for col in self.columns):
            raise CsvImportError("Each column mapping must be a nonempty string.")
        if len(set(map(_header_key, self.columns))) != len(self.columns):
            raise CsvImportError("Each field must map to a distinct column.")

    @property
    def columns(self) -> tuple[str, ...]:
        cols = (
            self.date_column,
            self.description_column,
            self.currency_column,
            self.amount_column,
            self.debit_column,
            self.credit_column,
            self.reference_column,
        )
        return tuple(col for col in cols if col is not None)


@dataclass(frozen=True)
class CsvObservation:
    posting_date: date
    amount: Decimal
    currency: str
    description: str
    reference: str | None
    source_name: str
    source_line: int
    profile_name: str
    profile_version: int


def load_csv_profile(path: str | Path) -> CsvProfile:
    """Load one declarative TOML profile. Unknown keys fail rather than being ignored."""
    try:
        with Path(path).open("rb") as f:
            data = tomllib.load(f)
    except (OSError, UnicodeError, tomllib.TOMLDecodeError):
        raise CsvImportError("Cannot read profile as UTF-8 TOML.") from None
    try:
        return CsvProfile(**data)
    except TypeError:
        raise CsvImportError(
            "Profile has missing required keys or unknown keys."
        ) from None


def _header_key(text: str) -> str:
    return text.strip().casefold()


def _reader(f: TextIO, profile: CsvProfile):
    for _ in range(profile.skip_lines):
        next(f, None)
    return csv.reader(f, delimiter=profile.delimiter, strict=True)


def _header(reader, profile: CsvProfile, *, exact: bool = False) -> dict[str, int]:
    line = profile.skip_lines + 1
    try:
        keys = list(map(_header_key, next(reader, [])))
    except csv.Error:
        raise CsvImportError(f"Line {line}: malformed header.") from None
    if not keys or not all(keys) or len(keys) != len(set(keys)):
        raise CsvImportError(f"Line {line}: missing, blank, or duplicate header.")
    mapped = set(map(_header_key, profile.columns))
    actual = set(keys)
    if not mapped.issubset(actual):
        raise CsvImportError(
            f"Line {line}: header does not contain all mapped columns."
        )
    if exact and mapped != actual:
        raise CsvImportError(f"Line {line}: header contains unmapped columns.")
    return {key: i for i, key in enumerate(keys)}


def _amount(value: str, separator: str, line: int, field: str) -> Decimal:
    character = re.escape(separator)
    if not re.fullmatch(rf"[+-]?[0-9]+(?:{character}[0-9]+)?", value):
        raise CsvImportError(
            f"Line {line}: invalid {field}; expected an ungrouped decimal."
        )
    return Decimal(value.replace(separator, "."))


def _observation(
    tab: list[str],
    header: dict[str, int],
    profile: CsvProfile,
    source_name: str,
    line: int,
) -> CsvObservation:
    def value(column: str | None) -> str:
        return tab[header[_header_key(column)]].strip() if column is not None else ""

    try:
        posted = datetime.strptime(
            value(profile.date_column), profile.date_format
        ).date()
    except ValueError:
        raise CsvImportError(
            f"Line {line}: date does not match profile date_format."
        ) from None
    currency = profile.currency or value(profile.currency_column).upper()
    if not re.fullmatch("[A-Z]{3}", currency):
        raise CsvImportError(
            f"Line {line}: missing or invalid three-letter currency code."
        )
    if profile.amount_column is not None:
        amount = _amount(
            value(profile.amount_column), profile.decimal_separator, line, "amount"
        )
        if profile.invert_amount:
            amount = amount.copy_negate()
    else:
        values = [value(profile.debit_column), value(profile.credit_column)]
        if not any(values):
            raise CsvImportError(f"Line {line}: debit and credit are both missing.")
        debit, credit = (
            _amount(text, profile.decimal_separator, line, field)
            if text
            else Decimal(0)
            for text, field in zip(values, ("debit", "credit"), strict=True)
        )
        if debit < 0 or credit < 0 or (debit and credit):
            raise CsvImportError(
                f"Line {line}: debit and credit must be nonnegative and not both nonzero."
            )
        amount = debit.copy_negate() if debit else credit if values[1] else debit
    return CsvObservation(
        posting_date=posted,
        amount=amount,
        currency=currency,
        description=tab[header[_header_key(profile.description_column)]],
        reference=value(profile.reference_column) or None,
        source_name=source_name,
        source_line=line,
        profile_name=profile.name,
        profile_version=profile.version,
    )


def parse_csv(
    path: str | Path, profiles: Iterable[CsvProfile], *, profile_name: str | None = None
) -> list[CsvObservation]:
    """Normalize an entire UTF-8 export or reject it; never deduplicate observations."""
    path = Path(path)
    by_name: dict[str, CsvProfile] = {}
    for profile in profiles:
        if profile.name in by_name:
            raise CsvImportError(
                "Profile names must be unique within the active profile set."
            )
        by_name[profile.name] = profile
    if not by_name:
        raise CsvImportError("No CSV profiles are configured.")
    if profile_name is not None and profile_name not in by_name:
        raise CsvImportError("Requested CSV profile is not configured.")
    try:
        with path.open(encoding="utf-8-sig", newline="") as f:
            if profile_name is None:
                matching = []
                for candidate in by_name.values():
                    f.seek(0)
                    try:
                        _header(_reader(f, candidate), candidate, exact=True)
                    except CsvImportError:
                        continue
                    matching.append(candidate)
                if len(matching) != 1:
                    raise CsvImportError(
                        "No CSV profile matches the header exactly; verify the source and select the intended profile explicitly."
                        if not matching
                        else "Multiple CSV profiles match the header; select one explicitly."
                    )
                profile = matching[0]
            else:
                profile = by_name[profile_name]
            f.seek(0)
            reader = _reader(f, profile)
            header = _header(reader, profile)
            rows = []
            while True:
                line = profile.skip_lines + reader.line_num + 1
                try:
                    row = next(reader)
                except StopIteration:
                    return rows
                except csv.Error:
                    raise CsvImportError(
                        f"Line {line}: malformed CSV record."
                    ) from None
                if not row:
                    continue
                if len(row) != len(header):
                    raise CsvImportError(
                        f"Line {line}: column count differs from the header."
                    )
                rows.append(_observation(row, header, profile, path.name, line))
    except (OSError, UnicodeError):
        raise CsvImportError("Cannot read statement as UTF-8 CSV.") from None
