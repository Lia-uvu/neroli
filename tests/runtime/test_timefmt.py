"""Regression tests for settings-driven timestamp rendering."""
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

import timefmt


class TimefmtTest(unittest.TestCase):
    def test_timestamp_uses_current_timezone_setting(self) -> None:
        timestamp = "2026-07-13T09:14:38.549Z"

        with patch.object(timefmt, "load_settings", return_value={"timezone": "UTC"}):
            self.assertEqual(timefmt.format_local_timestamp(timestamp), "2026-07-13 09:14")

        with patch.object(
            timefmt,
            "load_settings",
            return_value={"timezone": "Asia/Shanghai"},
        ):
            self.assertEqual(timefmt.format_local_timestamp(timestamp), "2026-07-13 17:14")
            self.assertEqual(timefmt.format_local_date_time(timestamp), ("2026-07-13", "17:14"))

    def test_parse_and_normalize_time_bounds(self) -> None:
        with patch.object(
            timefmt,
            "load_settings",
            return_value={"timezone": "Asia/Shanghai"},
        ):
            self.assertEqual(
                timefmt.parse_time_bound("2026-12-31T12:00:00+08:00"),
                "2026-12-31T04:00:00Z",
            )
            self.assertEqual(
                timefmt.parse_time_bound("2026-12-31T12:00:00z"),
                "2026-12-31T12:00:00Z",
            )
            self.assertEqual(
                timefmt.parse_time_bound("2026-12-31", end=False),
                "2026-12-30T16:00:00Z",
            )
            self.assertEqual(
                timefmt.parse_time_bound("2026-12-31", end=True),
                "2026-12-31T15:59:59.999999Z",
            )
            self.assertEqual(
                timefmt.normalize_time_bound("2026-12-31T12:00:00"),
                "2026-12-31T04:00:00Z",
            )
            with self.assertRaises(ValueError):
                timefmt.parse_time_bound("2026-12-31T12:00:00", require_tz=True)
            with self.assertRaises(ValueError):
                timefmt.parse_time_bound("2026-12-31 12:00:00+08:00", require_tz=True)
            self.assertEqual(timefmt.normalize_time_bound("not-a-date"), "not-a-date")
            self.assertIsNone(timefmt.normalize_time_bound(None))

        with patch.object(timefmt, "load_settings", return_value={"timezone": "UTC"}):
            self.assertEqual(
                timefmt.parse_time_bound("2026-12-31", end=False),
                "2026-12-31T00:00:00Z",
            )
            self.assertEqual(
                timefmt.parse_time_bound("2026-12-31", end=True),
                "2026-12-31T23:59:59.999999Z",
            )


if __name__ == "__main__":
    unittest.main()
