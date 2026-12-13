"""runs.csv rows are complete: every setting of the medium, sizes, totals."""

from __future__ import annotations

import csv
import re
import shutil
import tempfile
import unittest
from pathlib import Path

from c3ctl.results import MSG_HEADER_BYTES, SHM_SLOT_HEADER, log_line, sizes, write_runs_csv
from c3ctl.sweep import resolve

REPO = Path(__file__).resolve().parents[2]


class Sizes(unittest.TestCase):
    def test_header_sizes_match_cpp(self) -> None:
        msg = (REPO / "src/media/message.hpp").read_text()
        ring = (REPO / "src/media/shm_ring.hpp").read_text()
        self.assertIn(f"sizeof(MsgHeader) == {MSG_HEADER_BYTES}", msg)
        self.assertIn(f"sizeof(SlotHeader) == {SHM_SLOT_HEADER}", ring)
        self.assertRegex(ring, re.escape("(sizeof(SlotHeader) + msg_size + align - 1) & ~(align - 1)"))

    def test_shm(self) -> None:
        p = resolve({"medium": "shm", "msg_size": 64})
        self.assertEqual(sizes(p), {"header_bytes": 24, "payload_bytes": 40, "slot_bytes": 128,
                                    "ring_bytes": 128 * 4096, "buffer_bytes": 128 * 4096})
        p = resolve({"medium": "shm", "msg_size": 64, "slot_align": 32})
        self.assertEqual(sizes(p)["slot_bytes"], 96)
        p = resolve({"medium": "shm", "msg_size": 4096})
        self.assertEqual(sizes(p)["ring_bytes"], 4160 * 4096)  # ~16 MiB: past L2, half an L3

    def test_aeron_and_uws(self) -> None:
        self.assertEqual(sizes(resolve({"medium": "aeron_ipc", "msg_size": 64}))["buffer_bytes"], 3 * (16 << 20))
        self.assertEqual(sizes(resolve({"medium": "uws", "msg_size": 64}))["buffer_bytes"], 4 << 20)


class Resolve(unittest.TestCase):
    def test_fills_medium_settings_only(self) -> None:
        shm = resolve({"medium": "shm", "msg_size": 64, "repeat": 0})
        for k in ("policy", "commit", "batch", "slot_align", "ring_slots"):
            self.assertIn(k, shm)
        self.assertEqual(shm["batch"], 1)  # commit = slot: one message per hand-off
        self.assertNotIn("term_length", shm)
        self.assertNotIn("repeats", shm)
        ipc = resolve({"medium": "aeron_ipc", "msg_size": 64, "mtu": 1408, "socket_buf": "2m"})
        self.assertIn("term_length", ipc)
        self.assertNotIn("mtu", ipc)
        self.assertNotIn("udp_port_base", resolve({"medium": "aeron_udp", "msg_size": 64}))


class RunsCsv(unittest.TestCase):
    def test_every_sweep_has_the_same_columns_and_full_rows(self) -> None:
        headers = {}
        for sweep in sorted(p.parent for p in (REPO / "results").glob("*/runs.csv")):
            with tempfile.TemporaryDirectory() as d:
                tmp = Path(d) / sweep.name
                tmp.mkdir()
                for run in sweep.glob("r*/"):
                    (tmp / run.name).mkdir()
                    for f in ("run.json", "workers.json"):
                        if (run / f).exists():
                            shutil.copy(run / f, tmp / run.name / f)
                shutil.copytree(sweep / "hosts", tmp / "hosts", ignore=shutil.ignore_patterns("*.raw"))
                with write_runs_csv(tmp).open() as fh:
                    rows = list(csv.DictReader(fh))
            headers[sweep.name] = list(rows[0])
            with self.subTest(sweep=sweep.name):
                for r in rows:
                    self.assertTrue(r["buffer_bytes"], r["run_id"])
                    self.assertTrue(r["cpu_model"].startswith("AMD Ryzen 9 7945HX"))
                    if r["status"] == "ok":
                        self.assertTrue(r["rx_bytes"], r["run_id"])
                    if r["medium"] == "shm":
                        for k in ("policy", "commit", "batch", "slot_align", "slot_bytes", "ring_bytes"):
                            self.assertTrue(r[k], f"{r['run_id']} {k}")
        first = next(iter(headers.values()))
        base = first[: first.index("lat_max") + 1]
        for name, h in headers.items():
            with self.subTest(sweep=name):
                self.assertEqual(h[: len(base)], base)


class LogLine(unittest.TestCase):
    def test_line_has_every_setting_size_and_result(self) -> None:
        rec = {
            "run_id": "r0005-5ea4f2", "status": "ok",
            "params": {"medium": "shm", "writers": 1, "readers": 1, "msg_size": 64, "rate": "max",
                       "placement": "same_ccd", "policy": "overwrite", "repeat": 0},
            "placement": {"writers": [0], "readers": [1], "driver": []},
            "headline": {"tx_msgs_per_s": 114.65e6, "rx_msgs_per_s": 65.85e6, "lost": 146404353, "lat_p50": 34303},
        }
        line = log_line(rec, 4.6)
        for part in ("r0005-5ea4f2 ok", "shm 1x1", "hdr 24 + payload 40", "slot=128B x 4096 = ring 512KiB",
                     "policy=overwrite", "commit=slot", "batch=1", "slot_align=64", "perf=counters",
                     "cpus w=0 r=1", "rx 65.85 M/s", "lost 146404353", "p50 34303"):
            self.assertIn(part, line)
        self.assertNotIn("\n", line)


if __name__ == "__main__":
    unittest.main()
