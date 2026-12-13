"""Progress reporters: classic prints log_line; rich lines rows up; fallback."""

from __future__ import annotations

import contextlib
import io
import unittest
from unittest import mock

from c3ctl import report
from c3ctl.results import log_line

OK = {
    "run_id": "r0001-abcdef",
    "status": "ok",
    "params": {"medium": "shm", "writers": 1, "readers": 2, "msg_size": 64, "rate": 100000,
               "placement": "cross_ccd", "commit": "batch", "batch": 8},
    "placement": {"writers": [0], "readers": [8, 9]},
    "headline": {"tx_msgs_per_s": 1e5, "rx_msgs_per_s": 2e5, "rx_gb_per_s": 0.0128, "lost": 0,
                 "backpressure": 75120279, "lat_p50": 271, "lat_p99": 1935, "lat_p999": 3455, "lat_max": 1163263},
}
FAILED = {"run_id": "r0002-123456", "status": "failed: worker died",
          "params": {"medium": "aeron_ipc", "writers": 1, "readers": 1, "msg_size": 4096, "rate": "max"}}


def capture(fn) -> str:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        fn()
    return buf.getvalue()


class Classic(unittest.TestCase):
    def test_prints_log_line(self) -> None:
        out = capture(lambda: report.ClassicReporter().run(0, 2, OK, 1.5))
        self.assertEqual(out, "[1/2] " + log_line(OK, 1.5) + "\n")


class Row(unittest.TestCase):
    def test_ok(self) -> None:
        r = report.row(0, 2, OK, 1.5)
        self.assertEqual([c[0] for c in report.COLUMNS], list(r))
        self.assertEqual(r["variant"], "block batch=8")
        self.assertEqual((r["rate"], r["buffer"], r["WxR"]), ("100k", "512KiB", "1x2"))
        self.assertEqual((r["bp"], r["p50"], r["p99"], r["max"]), ("75.1M", "271ns", "1.94us", "1.16ms"))

    def test_failed_has_no_results(self) -> None:
        r = report.row(1, 2, FAILED, 0.2)
        self.assertEqual(r["status"], "failed")
        self.assertEqual(r["variant"], "dedicated")
        self.assertEqual((r["tx M/s"], r["p50"]), ("", ""))


class Fit(unittest.TestCase):
    def test_wide_keeps_all_narrow_drops_in_order(self) -> None:
        self.assertEqual(report.fit(1000), report.COLUMNS)
        names = [c[0] for c in report.fit(120)]
        self.assertNotIn("max", names)
        self.assertIn("p50", names)
        kept = [c[0] for c in report.COLUMNS if c[3] == 0]
        self.assertEqual([c[0] for c in report.fit(10)], kept)  # never below the essentials


class Factory(unittest.TestCase):
    def test_falls_back_to_classic_without_rich(self) -> None:
        def no_rich():
            raise ImportError("No module named 'rich'")

        with mock.patch.dict(report.REPORTERS, {"rich": no_rich}), contextlib.redirect_stderr(io.StringIO()):
            self.assertIsInstance(report.make("rich"), report.ClassicReporter)

    def test_classic(self) -> None:
        self.assertIsInstance(report.make("classic"), report.ClassicReporter)


try:
    import rich  # noqa: F401
    HAVE_RICH = True
except ImportError:
    HAVE_RICH = False


@unittest.skipUnless(HAVE_RICH, "rich not installed")
class Rich(unittest.TestCase):
    def test_rows_line_up_with_header(self) -> None:
        from rich.console import Console

        r = report.RichReporter()
        buf = io.StringIO()
        r.console = Console(file=buf, width=300, color_system=None)
        r.columns = report.fit(300)
        r.run(0, 2, OK, 1.5)
        r.run(1, 2, FAILED, 0.2)
        header, ok, failed, reason = buf.getvalue().splitlines()
        # left-justified columns start, right-justified ones end, at the same offset
        self.assertEqual(header.index("run"), ok.index("r0001"))
        self.assertEqual(header.index("p50") + 3, ok.index("271ns") + 5)
        self.assertEqual(ok.index("r0001"), failed.index("r0002"))
        self.assertEqual(reason.strip(), "failed: worker died")
