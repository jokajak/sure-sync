# Declarative CSV profiles

This is a local, read-only normalization API for the future CLI and worker.
It reads UTF-8 exports (optionally with a BOM) and returns one observation per
record. It does not open a database, deduplicate records, infer the account, or
send anything to Sure. CLI/account mapping and shared reconciliation/delivery
are separate work.

Use one TOML file per institution/layout:

- `name` is a stable lowercase ID; `version` is an integer starting at 1.
  Increment it when changing the mapping or amount semantics.
- Map `date_column`, `description_column`, and optional `reference_column`.
  Use an explicit `date_format` (Python strptime notation) that includes the
  complete date. Numeric formats avoid locale-dependent month or weekday names.
- Set a fixed uppercase `currency`, or map a `currency_column`, not both.
- Map either signed `amount_column` or both `debit_column` and `credit_column`.
  Normalized outflows are negative; inflows are positive. Set
  `invert_amount = true` only for signed exports that use the opposite convention.
  Split columns hold unsigned magnitudes; blank means unused. Both cannot be
  nonzero. A literal zero is allowed.
- `delimiter` defaults to comma; `skip_lines` skips physical preamble lines.
  `decimal_separator` defaults to dot; use comma if explicitly required.
  The parser rejects thousands separators, currency symbols, and exponents.
- Automatic selection succeeds only when exactly one active profile matches
  the entire header after case folding and trimming. Column order does not
  matter, but extra/unmapped columns prevent automatic selection. If an
  export contains extra columns or profiles overlap, verify the institution
  and sign convention, then use `profile_name=` explicitly. Matching headers
  alone cannot distinguish two exports with the same layout but different
  sign conventions; use explicit selection when that is possible.
- Malformed rows reject the whole file. Errors identify source lines without
  quoting raw records. Observations carry the basename, first physical line
  (including the preamble), profile ID/version, and optional source reference.
  They do not imply complete statement coverage, unique bank IDs, or canonical IDs.

The example profiles [signed.toml](signed.toml) and [split.toml](split.toml)
describe synthetic layouts. Try the API at the repository root with Python
3.11 or newer:

```python
from core.csv_profiles import load_csv_profile, parse_csv

profile = load_csv_profile("docs/csv-profiles/signed.toml")
rows = parse_csv("tests/fixtures/csv_profiles/signed.csv", [profile])
assert len(rows) == 4   # both identical purchases survive
```

Run the offline regression tests with:

```sh
python -m unittest discover -s tests -p test_csv_profiles.py -v
```
