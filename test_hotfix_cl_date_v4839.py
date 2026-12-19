"""Regression for KCR-HF-20261219-01; no live data or network."""
import unittest
from wave_pivots import cl_date_iso, date_iso, wave_row, WavePivotError
from google_sheets_master import public_failure_code, SheetDataError


class CLDateRegression(unittest.TestCase):
    def test_valid_days_and_legacy_timestamps(self):
        cases = [
            ("2026-12-16", "2026-12-16"),
            ("2026-12-16T16:00:00Z", "2026-12-16"),
            ("2026-12-16T15:00:00Z", "2026-12-16"),
            ("2026-12-16T23:45:00-05:00", "2026-12-17"),
            ("2026-12-16T00:15:00+05:00", "2026-12-15"),
            ("2026-12-16T16:00:00.123456+00:00", "2026-12-16"),
            (None, None), ("", None),
        ]
        for value, expected in cases:
            with self.subTest(value=value):
                self.assertEqual(cl_date_iso(value), expected)

    def test_invalid_values_fail_closed(self):
        for value in ("2026-02-30", "2026-12-16T16:00:00",
                      "2026-12-16T25:00:00Z", "2026-12-16T16:00:00+00:99",
                      "2026-12-16T16:00:00+24:00", "20261216", 46372, True):
            with self.subTest(value=value):
                with self.assertRaises(WavePivotError):
                    cl_date_iso(value)

    def test_other_pivot_dates_remain_strict(self):
        with self.assertRaises(WavePivotError):
            date_iso("2026-12-16T16:00:00Z")

    def test_live_row_shape(self):
        for symbol, price, stamp in (("LINK", 6.71, "2026-12-16T16:00:00Z"),
                                     ("ONDO", .1947, "2026-12-16T15:00:00Z")):
            row = [None] * 27
            row[:3] = [symbol, price, stamp]
            row[26] = "PROPUESTO"
            result = wave_row(row)
            self.assertEqual(result["cl_date"], "2026-12-16")
            self.assertEqual(result["cycle_low"], price)
            self.assertEqual(result["cl_status"], "PROPUESTO")
            self.assertEqual(row[2], stamp)

    def test_safe_error_category(self):
        with self.assertRaisesRegex(WavePivotError, "07_PIVOTES: LINK Fecha CL inválida"):
            wave_row(["LINK", 6.71, "invalid"])
        self.assertEqual(public_failure_code(SheetDataError("07_PIVOTES: LINK Fecha CL inválida")),
                         "PIVOT_CL_DATE_INVALID_LINK")
        self.assertEqual(public_failure_code(SheetDataError("07_PIVOTES: SECRET Fecha CL inválida")),
                         "GOOGLE_SHEETS_CONTRACT_INVALID")


if __name__ == "__main__":
    unittest.main()
