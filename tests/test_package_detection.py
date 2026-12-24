"""Run: python -m unittest discover -s tests -p 'test_package*.py' -v."""
import unittest

from bull_project.bull_bot.core.google_sheets.client import extract_packages_from_rows
from bull_project.bull_bot.core.google_sheets.allocator import get_package_block

HEADER = ["№", "TRAIN", "VISA", "Train 15:50", "Avia", "Type of room",
          "Meal a day", "Last Name", "First Name", "Gender"]


def block(title_row, n=10, guide="Guide NIYET:"):
    rows = [title_row, ["Manager:"], [guide], HEADER]
    for i in range(1, n + 1):
        rows.append([str(i), "", "", "", "", "Double" if i % 2 else "", "HB", "", "", ""])
    rows += [[""], ["", "", "", "", "", "5"], [""], [""], [""]]
    return rows


class PackageDetectionTests(unittest.TestCase):
    def test_screenshot_layout_guide_row_is_not_a_package(self):
        rows = block(["06.01-13.01 ADDRESS"]) + block(["06.01-13.01 SWISS"])
        pkgs = extract_packages_from_rows(rows)
        self.assertEqual(list(pkgs.values()), ["06.01-13.01 ADDRESS", "06.01-13.01 SWISS"])
        self.assertEqual(list(pkgs.keys()), [1, 20])
        self.assertFalse(any("guide" in n.lower() for n in pkgs.values()))

    def test_allocator_finds_correct_block_for_each_package(self):
        rows = block(["06.01-13.01 ADDRESS"]) + block(["06.01-13.01 SWISS"])
        h1, _, _ = get_package_block(rows, "06.01-13.01 ADDRESS")
        h2, _, _ = get_package_block(rows, "06.01-13.01 SWISS")
        self.assertEqual((h1, h2), (3, 22))

    def test_keyword_names_still_work(self):
        rows = block(["16.12-23.12 NIYET/7d"]) + block(["16.12-23.12 SWISS/7d"])
        self.assertEqual(list(extract_packages_from_rows(rows).values()),
                         ["16.12-23.12 NIYET/7d", "16.12-23.12 SWISS/7d"])

    def test_date_only_in_column_a_takes_type_from_next_cell(self):
        rows = block(["06.01-13.01", "", "NIYET econom/ 7 days"])
        self.assertEqual(list(extract_packages_from_rows(rows).values()),
                         ["06.01-13.01 NIYET econom/ 7 days"])

    def test_title_with_year_and_merged_cell_offset(self):
        rows = block(["", "", "", "10.10-17.10.2026 SCAT/ALA-MED/7d"])
        self.assertEqual(list(extract_packages_from_rows(rows).values()),
                         ["10.10-17.10.2026 SCAT/ALA-MED/7d"])

    def test_fallback_without_headers_ignores_label_rows(self):
        rows = [["29.11-06.12 HIKMA/7d"], ["Guide HIKMA:"], ["Hotel Park Regis"],
                ["1", "Double", "HB", "IVANOV", "IVAN", "M"]]
        self.assertEqual(extract_packages_from_rows(rows), {1: "29.11-06.12 HIKMA/7d"})

    def test_titles_not_starting_with_dates(self):
        for title in ("MILLENIUM 7d", "MILLENIUM 20.12-27.12 7d", "SWISS"):
            rows = block([title])
            self.assertEqual(extract_packages_from_rows(rows), {1: title})
            self.assertEqual(get_package_block(rows, title)[0], 3)

    def test_undated_block_next_to_dated_one(self):
        rows = block(["30.12-06.01 NIYET/7d"]) + block(["MILLENIUM 7d"])
        self.assertEqual(extract_packages_from_rows(rows),
                         {1: "30.12-06.01 NIYET/7d", 20: "MILLENIUM 7d"})
        self.assertEqual(get_package_block(rows, "MILLENIUM 7d")[0], 22)

    def test_cancelled_and_unrelated_rows_are_not_undated_titles(self):
        for title in ("CANCLE 31.12-07.01 HIKMA/7d", "VISA", "PASSPORT", "BUS", ""):
            self.assertEqual(extract_packages_from_rows(block([title])), {})

    def test_empty_sheet(self):
        self.assertEqual(extract_packages_from_rows([]), {})


class DateSearchTests(unittest.TestCase):
    def test_january_search_does_not_match_december_sheets(self):
        import re
        from bull_project.bull_bot.core.smart_search import _date_variants
        sheets = ["06.12-13.12 SCO-JED", "06.12-13.12 NQZ-JED/SCAT",
                  "06.01-13.01 SCAT/ALA-MED", "20.12-27.12 SCO-JED"]
        found = [s for s in sheets
                 if any(re.match(rf"{re.escape(v)}(?!\d)", s) for v in _date_variants("06.01"))]
        self.assertEqual(found, ["06.01-13.01 SCAT/ALA-MED"])

    def test_past_tables_are_skipped(self):
        from datetime import datetime
        from bull_project.bull_bot.core.smart_search import _table_is_past
        now = datetime(2026, 11, 24)
        self.assertTrue(_table_is_past("JANUARY 2026", now))
        self.assertTrue(_table_is_past("JUNE-JULY-AUGUST 2026/27", now))
        self.assertFalse(_table_is_past("NOVEMBER 2026-27", now))
        self.assertFalse(_table_is_past("JANUARY 2027", now))
        self.assertFalse(_table_is_past("RAMADAN/SHAWWAL-2026", now))

    def _search(self, load):
        import asyncio
        from unittest.mock import patch
        from bull_project.bull_bot.core import smart_search as s
        names = ["30.12-06.01 NQZ-JED/TURKISH", "30.12-06.01 SCAT/ALA-JED"]
        s.DATE_CACHE.clear(); s.SHEETS_CACHE.clear()
        with patch.object(s, "RETRY_DELAYS", (0, 0)), \
                patch.object(s, "get_accessible_tables", lambda use_cache=True: {"DECEMBER 2099": "t"}), \
                patch.object(s, "_table_is_past", lambda *a: False), \
                patch.object(s, "datetime") as dt, \
                patch.object(s, "get_sheet_names", lambda t: names), \
                patch.object(s, "load_packages_from_sheet", load):
            dt.now.return_value.year = 2099
            result = asyncio.run(s.get_packages_by_date("30.12"))
        return [i["n"] for i in result.get("data", [])], "30.12" in s.DATE_CACHE

    def test_google_error_is_retried(self):
        calls = []

        def load(table, sheet):
            calls.append(sheet)
            if len(calls) == 1:
                raise RuntimeError("429")
            return {1: "MILLENIUM 7d" if "TURKISH" in sheet else "30.12-06.01 IZI/7d"}

        self.assertEqual(self._search(load), (["MILLENIUM 7d", "30.12-06.01 IZI/7d"], True))

    def test_incomplete_result_is_not_cached(self):
        def load(table, sheet):
            if "TURKISH" in sheet:
                raise RuntimeError("429")
            return {1: "30.12-06.01 IZI/7d"}

        self.assertEqual(self._search(load), (["30.12-06.01 IZI/7d"], False))


if __name__ == "__main__":
    unittest.main()
