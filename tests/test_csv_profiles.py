import codecs
import tempfile
import unittest
from dataclasses import replace
from datetime import date
from decimal import Decimal, localcontext
from pathlib import Path

from core.csv_profiles import CsvImportError, load_csv_profile, parse_csv

ROOT = Path(__file__).resolve().parents[1]
PROFILES = ROOT / "docs/csv-profiles"
FIXTURES = ROOT / "tests/fixtures/csv_profiles"


class CsvProfilesTests(unittest.TestCase):
    def setUp(self):
        self.signed = load_csv_profile(PROFILES / "signed.toml")
        self.split = load_csv_profile(PROFILES / "split.toml")
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "test.csv"

    def write(self, content):
        self.path.write_bytes(content.encode("utf-8"))
        return self.path

    def test_autodetect_signed_preserves_duplicate_rows_and_multiline_provenance(self):
        rows = parse_csv(FIXTURES / "signed.csv", [self.split, self.signed])
        self.assertEqual([row.source_line for row in rows], [2, 3, 4, 6])
        self.assertEqual([row.amount for row in rows[:2]], [Decimal("-5.00")] * 2)
        self.assertEqual(rows[0].description, "Tea, plain")
        self.assertEqual(rows[1].description, rows[0].description)
        self.assertIsNone(rows[0].reference)
        self.assertEqual(rows[2].description, "First line\nSecond line")
        self.assertEqual(rows[2].reference, "TST-1")
        self.assertEqual(rows[2].posting_date, date(2026, 12, 4))
        self.assertEqual(str(rows[2].amount), "345.1200")
        self.assertEqual(str(rows[3].amount), "0.00")
        self.assertTrue(all(row.currency == "USD" for row in rows))
        self.assertTrue(all(row.source_name == "signed.csv" for row in rows))
        self.assertTrue(
            all(
                (row.profile_name, row.profile_version) == ("synthetic-signed", 1)
                for row in rows
            )
        )

    def test_autodetect_split_uses_delimiter_preamble_currency_and_decimal_comma(self):
        rows = parse_csv(FIXTURES / "split.csv", [self.signed, self.split])
        self.assertEqual(
            [str(row.amount) for row in rows], ["-8.500", "8.500", "0.000"]
        )
        self.assertEqual([row.currency for row in rows], ["EUR"] * 3)
        self.assertEqual([row.source_line for row in rows], [3, 4, 5])

    def test_ambiguous_no_match_and_explicit_selection(self):
        similarly_mapped = replace(self.signed, name="overlap", version=2)
        path = FIXTURES / "signed.csv"
        with self.assertRaisesRegex(CsvImportError, "Multiple CSV profiles"):
            parse_csv(path, [self.signed, similarly_mapped])
        selected = parse_csv(
            path, [self.signed, similarly_mapped], profile_name="overlap"
        )
        self.assertTrue(all(row.profile_version == 2 for row in selected))
        with self.assertRaisesRegex(CsvImportError, "No CSV profile matches"):
            parse_csv(path, [self.split])
        with self.assertRaisesRegex(CsvImportError, "not configured"):
            parse_csv(path, [self.signed], profile_name="unknown")
        with self.assertRaisesRegex(CsvImportError, "mapped columns"):
            parse_csv(path, [self.split], profile_name=self.split.name)
        with self.assertRaisesRegex(CsvImportError, "must be unique"):
            parse_csv(path, [self.signed, self.signed])

    def test_bom_case_insensitive_exact_headers_and_big_amount(self):
        value = "98765432101234567890123456789.120000"
        self.path.write_bytes(
            codecs.BOM_UTF8
            + (
                "reference, AMOUNT ,memo,POSTING DATE\r\n"
                f'00014,{value}," coffee ",12/01/2026\r\n'
            ).encode("utf-8")
        )
        with localcontext() as ctx:
            ctx.prec = 3
            row = parse_csv(self.path, [replace(self.signed, invert_amount=True)])[0]
        self.assertEqual(str(row.amount), "-" + value)
        self.assertEqual(row.reference, "00014")
        self.assertEqual(row.description, " coffee ")

    def test_autodetect_rejects_header_superset_even_with_one_profile(self):
        path = self.write(
            "Card,Posting Date,Memo,Amount,Reference,Type\n"
            "TEST,12/01/2026,Coffee,5.00,,PURCHASE\n"
            "TEST,12/02/2026,Payment,-500.00,,PAYMENT\n"
        )
        with self.assertRaisesRegex(CsvImportError, "No CSV profile matches"):
            parse_csv(path, [self.signed])

        # An explicit selection can use a bank profile with ignored columns,
        # but only the caller can verify which sign convention the bank uses.
        card = replace(self.signed, name="synthetic-card", invert_amount=True)
        rows = parse_csv(path, [self.signed, card], profile_name=card.name)
        self.assertEqual([str(row.amount) for row in rows], ["-5.00", "500.00"])

    def test_bad_row_fails_without_echoing_sensitive_data(self):
        header = "Posting Date,Memo,Amount,Reference\n"
        good_row = "12/01/2026,Good,-2.00,\n"
        cases = [
            ("12/01/2026,Private memo,private-amount,\n", "ungrouped decimal"),
            ("12/01/2026,Memo,NaN,\n", "ungrouped decimal"),
            ("12/01/2026,Memo,1e9,\n", "ungrouped decimal"),
            ("02/31/2026,Memo,1.00,\n", "date_format"),
            ("12/01/2026,Memo,1.00\n", "column count"),
            ('12/01/2026,"Memo,1.00,\n', "malformed CSV"),
        ]
        for bad_row, reason in cases:
            with self.subTest(reason=reason):
                with self.assertRaisesRegex(
                    CsvImportError, f"Line 3: .*{reason}"
                ) as failure:
                    parse_csv(self.write(header + good_row + bad_row), [self.signed])
                self.assertNotIn("Private memo", str(failure.exception))
                self.assertNotIn("private-amount", str(failure.exception))

    def test_invalid_split_rows_are_rejected(self):
        header = "Report\nDate;Details;Paid Out;Paid In;CCY\n"
        for amounts, reason in [
            (";;EUR", "both missing"),
            ("-1;;EUR", "nonnegative"),
            ("1;2;EUR", "both nonzero"),
            ("1;;123", "currency"),
            ("1;;", "currency"),
        ]:
            with self.subTest(reason=reason):
                with self.assertRaisesRegex(CsvImportError, f"Line 3: .*{reason}"):
                    parse_csv(
                        self.write(header + f"2026-12-01;Memo;{amounts}\n"),
                        [self.split],
                    )

    def test_duplicate_headers_and_invalid_utf8_fail(self):
        with self.assertRaisesRegex(CsvImportError, "duplicate header"):
            parse_csv(
                self.write("Posting Date,Memo,Amount,Reference,memo\n"),
                [self.signed],
                profile_name=self.signed.name,
            )
        self.path.write_bytes(b"\xff")
        with self.assertRaisesRegex(CsvImportError, "UTF-8 CSV"):
            parse_csv(self.path, [self.signed])

    def test_profile_validation_rejects_unknown_and_wrong_types(self):
        valid_toml = (PROFILES / "signed.toml").read_text()
        with self.assertRaisesRegex(CsvImportError, "unknown keys"):
            load_csv_profile(self.write(valid_toml + '\nscript = "nope"\n'))
        with self.assertRaisesRegex(CsvImportError, "complete calendar date"):
            replace(self.signed, date_format="%m/%d")
        with self.assertRaisesRegex(CsvImportError, "exactly one"):
            replace(self.signed, currency_column="CCY")
        with self.assertRaisesRegex(CsvImportError, "cannot be combined"):
            replace(self.signed, debit_column="Debit", credit_column="Credit")
        with self.assertRaisesRegex(CsvImportError, "distinct"):
            replace(self.signed, amount_column=" memo ")
        with self.assertRaisesRegex(CsvImportError, "integer"):
            replace(self.signed, skip_lines=True)


if __name__ == "__main__":
    unittest.main()
