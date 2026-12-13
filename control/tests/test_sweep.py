"""Sweep expansion: existing sweeps keep their run ids, and [[block]] files are
the union of their blocks."""

from __future__ import annotations

import json
import tempfile
import textwrap
import unittest
from pathlib import Path

from c3ctl.results import sizes
from c3ctl.sweep import load, resolve

REPO = Path(__file__).resolve().parents[2]
SWEEPS = REPO / "sweeps"
RESULTS = REPO / "results"
SINGLE = ["local-2x2", "uws-2x2", "shm-chunking", "shm-1k", "perf-cross-ccd", "smoke"]

HEAD = """
name = "t"
[topology.hosts.h]
addr = "127.0.0.1"
"""


def load_text(body: str):
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "t.toml"
        p.write_text(HEAD + textwrap.dedent(body))
        return load(p)


def params_set(sweep) -> set[str]:
    """Run parameters without the per-file run index, as comparable strings."""
    return {json.dumps(r.params, sort_keys=True) for r in sweep.runs}


class ExistingSweeps(unittest.TestCase):
    def test_run_ids_match_committed_results(self) -> None:
        # A change to expansion must not rename runs that already have results.
        for name in SINGLE:
            d = RESULTS / name
            if not d.exists():
                continue
            with self.subTest(sweep=name):
                ids = [r.run_id for r in load(SWEEPS / f"{name}.toml").runs]
                self.assertEqual(ids, sorted(p.name for p in d.glob("r*-*") if p.is_dir()))

    def test_run_counts(self) -> None:
        want = {"local-2x2": 128, "uws-2x2": 64, "shm-chunking": 40, "shm-1k": 28,
                "perf-cross-ccd": 8, "smoke": 4}
        for name, n in want.items():
            with self.subTest(sweep=name):
                self.assertEqual(len(load(SWEEPS / f"{name}.toml").runs), n)


class Relevance(unittest.TestCase):
    def test_medium_knobs_stay_on_their_medium(self) -> None:
        s = load_text("""
            [matrix]
            medium = ["shm", "aeron_ipc", "uws"]
            [medium.shm]
            commit = ["slot", "batch"]
            batch = [8]
            [medium.uws]
            ws_batch = [1, 64]
        """)
        for r in s.runs:
            p = r.params
            if p["medium"] != "uws":
                self.assertNotIn("ws_batch", p)
            if p["medium"] != "shm":
                self.assertNotIn("policy", p)
            if not p["medium"].startswith("aeron"):
                self.assertNotIn("term_length", p)
            if p["medium"] == "shm" and p.get("commit", "slot") == "slot":
                self.assertNotIn("batch", p)
        self.assertEqual(len(s.runs), 2 + 1 + 2)


class Window(unittest.TestCase):
    def test_window_sizes_every_medium_alike(self) -> None:
        s = load_text("""
            [matrix]
            medium = ["shm", "aeron_ipc", "aeron_udp", "uws"]
            window = ["8m"]
            msg_size = [64, 4096]
        """)
        got = {(r.params["medium"], r.params["msg_size"]): r.params for r in s.runs}
        self.assertEqual(got["shm", 64]["ring_slots"], 65536)   # x 128 B = 8 MiB
        self.assertEqual(got["shm", 4096]["ring_slots"], 2048)  # x 4160 B = 8.1 MiB
        self.assertEqual(got["aeron_ipc", 64]["term_length"], 16 << 20)
        self.assertEqual(got["aeron_udp", 64]["socket_buf"], 8 << 20)
        self.assertEqual(got["uws", 64]["ws_max_backpressure"], 8 << 20)
        self.assertEqual({sizes(resolve(p))["buffer_bytes"] for k, p in got.items() if k[0] != "shm"},
                         {8 << 20})


class Blocks(unittest.TestCase):
    def test_all_is_union_of_singles(self) -> None:
        union: set[str] = set()
        for name in SINGLE:
            union |= params_set(load(SWEEPS / f"{name}.toml"))
        everything = load(SWEEPS / "all.toml")
        self.assertEqual(params_set(everything), union)
        self.assertEqual(len(everything.runs), len(union), "duplicate runs")

    def test_block_defaults_override_top_level(self) -> None:
        s = load_text("""
            [defaults]
            duration_s = 3
            [[block]]
            matrix = { medium = ["shm"] }
            [[block]]
            defaults = { duration_s = 1 }
            matrix = { medium = ["aeron_ipc"] }
        """)
        got = {r.params["medium"]: r.params["duration_s"] for r in s.runs}
        self.assertEqual(got, {"shm": 3, "aeron_ipc": 1})

    def test_duplicates_across_blocks_run_once(self) -> None:
        s = load_text("""
            [[block]]
            matrix = { medium = ["shm"], readers = [1, 2] }
            [[block]]
            matrix = { medium = ["shm"], readers = [2, 4] }
        """)
        self.assertEqual(sorted(r.params["readers"] for r in s.runs), [1, 2, 4])
        self.assertEqual([r.index for r in s.runs], [0, 1, 2])

    def test_no_blocks_equals_one_block(self) -> None:
        flat = load_text("""
            [matrix]
            medium = ["shm", "uws"]
            [medium.uws]
            ws_batch = [1, 64]
        """)
        block = load_text("""
            [[block]]
            matrix = { medium = ["shm", "uws"] }
            medium = { uws = { ws_batch = [1, 64] } }
        """)
        self.assertEqual([r.run_id for r in flat.runs], [r.run_id for r in block.runs])

    def test_rejects_mixing_and_typos(self) -> None:
        with self.assertRaises(ValueError):
            load_text("""
                [matrix]
                medium = ["shm"]
                [[block]]
                matrix = { medium = ["uws"] }
            """)
        with self.assertRaises(ValueError):
            load_text("""
                [[block]]
                matrx = { medium = ["uws"] }
            """)


if __name__ == "__main__":
    unittest.main()
