"""How a sweep reports progress on the terminal.

Two interchangeable reporters, picked with `c3ctl run --output`:

  classic - one long line per run (results.log_line), the same text as sweep.log.
  rich    - a table that grows one row per run (needs the `rich` package; falls
            back to classic when it is missing).

sweep.log always gets the classic line, whichever reporter prints. A new
reporter implements the Reporter protocol and registers in REPORTERS.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Callable, Protocol

from . import results
from .sweep import DEFAULTS, resolve


class Reporter(Protocol):
    def start(self, sweep: str, total: int, hosts: list[str]) -> None: ...
    def note(self, msg: str) -> None: ...
    def run(self, index: int, total: int, rec: dict[str, Any], secs: float) -> None: ...
    def done(self, sweep_dir: Path, runs_csv: Path) -> None: ...


class ClassicReporter:
    def start(self, sweep: str, total: int, hosts: list[str]) -> None:
        print(f"sweep {sweep}: {total} runs on {', '.join(hosts)}", flush=True)

    def note(self, msg: str) -> None:
        print(msg, flush=True)

    def run(self, index: int, total: int, rec: dict[str, Any], secs: float) -> None:
        print(f"[{index + 1}/{total}] " + results.log_line(rec, secs), flush=True)

    def done(self, sweep_dir: Path, runs_csv: Path) -> None:
        print(f"results: {sweep_dir}  (runs.csv: {runs_csv})", flush=True)


# ------------------------------------------------------------------ rich

# Shown on every shm / aeron row even at their defaults: they tell runs apart.
ALWAYS = {"shm": ("policy",), "aeron_ipc": ("threading",), "aeron_udp": ("threading",)}
# Own columns, or the same for every run of a sweep: never in "variant".
NOT_VARIANT = {"medium", "writers", "readers", "msg_size", "rate", "placement", "repeat",
               "duration_s", "warmup_s", "interval_ms", "drain_timeout_ms", "ring_slots",
               "commit",  # commit=batch shows as batch=N (batch is 1 with commit=slot)
               "window"}  # shows in the buffer column
# Set by `window`, so only noise next to it.
FROM_WINDOW = {"term_length", "socket_buf", "ws_max_backpressure"}


SHORT = {"slot_align": "align", "term_length": "term", "ws_max_backpressure": "ws_bp"}


def variant(p: dict[str, Any]) -> str:
    """The medium's settings that tell this run apart: its ALWAYS keys, plus
    every other setting that is not at its default."""
    out = [str(p[k]) for k in ALWAYS.get(p["medium"], ()) if k in p]
    for k in results.PARAM_ORDER:
        if k in p and k not in NOT_VARIANT and not ("window" in p and k in FROM_WINDOW) and k not in ALWAYS.get(p["medium"], ()) and p[k] != DEFAULTS.get(k):
            out.append(f"{SHORT.get(k, k)}={p[k]}")
    return " ".join(out)


def si(v: float | None, unit: str = "") -> str:
    """1234567 -> 1.23M. Empty for missing values."""
    if v is None:
        return ""
    for div, pre in ((1e9, "G"), (1e6, "M"), (1e3, "k")):
        if abs(v) >= div:
            return f"{v / div:.3g}{pre}{unit}"
    return f"{v:.3g}{unit}"


def ns(v: float | None) -> str:
    """Latency in ns -> 271ns, 1.94us, 1.16ms."""
    if v is None:
        return ""
    for div, u in ((1e9, "s"), (1e6, "ms"), (1e3, "us")):
        if v >= div:
            return f"{v / div:.3g}{u}"
    return f"{v:.0f}ns"


def row(index: int, total: int, rec: dict[str, Any], secs: float) -> dict[str, str]:
    """One table row as text, keyed by column name (see COLUMNS)."""
    p = resolve(rec["params"])
    sz = results.sizes(p)
    h = (rec.get("headline") or {}) if rec["status"] == "ok" else {}
    rate = p["rate"] if p["rate"] == "max" else si(float(p["rate"]))
    return {
        "#": f"{index + 1}/{total}",
        "run": rec["run_id"],
        "status": rec["status"].split(":")[0],
        "secs": f"{secs:.1f}",
        "medium": p["medium"],
        "variant": variant(p),
        "WxR": f"{p['writers']}x{p['readers']}",
        "msg": results._si(int(p["msg_size"]), "B"),
        "buffer": results._si(sz["buffer_bytes"], "B") if "buffer_bytes" in sz else "",
        "rate": rate,
        "placement": p["placement"],
        "tx M/s": f"{h['tx_msgs_per_s'] / 1e6:.2f}" if "tx_msgs_per_s" in h else "",
        "tx GB/s": f"{h['tx_gb_per_s']:.2f}" if "tx_gb_per_s" in h else "",
        "rx M/s": f"{h['rx_msgs_per_s'] / 1e6:.2f}" if "rx_msgs_per_s" in h else "",
        "rx GB/s": f"{h['rx_gb_per_s']:.2f}" if "rx_gb_per_s" in h else "",
        "lost": si(h.get("lost")),
        "bp": si(h.get("backpressure")),
        "p50": ns(h.get("lat_p50")),
        "p99": ns(h.get("lat_p99")),
        "p999": ns(h.get("lat_p999")),
        "max": ns(h.get("lat_max")),
    }


# name, width, justify, drop: fixed widths keep the one-row tables lined up.
# Columns are GAP characters apart.
# When the terminal is too narrow, columns go in `drop` order (1 first; 0 stays).
COLUMNS: list[tuple[str, int, str, int]] = [
    ("#", 7, "right", 0), ("run", 12, "left", 6), ("status", 7, "left", 0), ("secs", 4, "right", 2),
    ("medium", 9, "left", 0), ("variant", 24, "left", 0), ("WxR", 3, "left", 0), ("msg", 6, "right", 0),
    ("buffer", 7, "right", 5), ("rate", 4, "right", 0), ("placement", 9, "left", 0),
    ("tx M/s", 6, "right", 7), ("tx GB/s", 7, "right", 4), ("rx M/s", 6, "right", 0), ("rx GB/s", 7, "right", 4),
    ("lost", 6, "right", 0), ("bp", 6, "right", 3),
    ("p50", 6, "right", 0), ("p99", 6, "right", 0), ("p999", 6, "right", 8), ("max", 6, "right", 1),
]
GAP = 2           # padding=(0, 1): a space each side of a cell
PIPE_WIDTH = 250  # not a terminal (a pipe, a file): no width limit to fit


def fit(width: int) -> list[tuple[str, int, str, int]]:
    """The columns that fit in `width` characters."""
    cols = list(COLUMNS)
    for d in sorted({c[3] for c in COLUMNS if c[3]}):
        if sum(c[1] for c in cols) + GAP * (len(cols) - 1) <= width:
            break
        cols = [c for c in cols if c[3] != d]
    return cols


STATUS_STYLE = {"ok": "green", "failed": "bold red", "skipped": "yellow"}


class RichReporter:
    """Prints the header once, then each run as a one-row table with the same
    fixed column widths, so rows stream out as they finish and still line up."""

    def __init__(self) -> None:
        from rich.console import Console

        self.console = Console(highlight=False)
        if not self.console.is_terminal:
            self.console.width = PIPE_WIDTH
        self._header_done = False
        self.columns = fit(self.console.width)

    def _table(self, header: bool):
        from rich.table import Table

        t = Table(box=None, show_header=header, header_style="bold", padding=(0, 1),
                  pad_edge=False, show_edge=False)
        for name, width, justify, _ in self.columns:
            t.add_column(name, width=width, justify=justify, no_wrap=True, overflow="ellipsis")
        return t

    def start(self, sweep: str, total: int, hosts: list[str]) -> None:
        self.console.print(f"[bold]sweep {sweep}[/]: {total} runs on {', '.join(hosts)}")

    def note(self, msg: str) -> None:
        self.console.print(msg, style="dim", markup=False)

    def run(self, index: int, total: int, rec: dict[str, Any], secs: float) -> None:
        if not self._header_done:
            self.console.print(self._table(header=True))
            self._header_done = True
        r = row(index, total, rec, secs)
        t = self._table(header=False)
        style = STATUS_STYLE.get(r["status"], "")
        r["status"] = f"[{style}]{r['status']}[/]" if style else r["status"]
        t.add_row(*(r[c[0]] for c in self.columns))
        self.console.print(t)
        if ":" in rec["status"]:  # the reason of a failed / skipped run
            self.console.print(f"  {rec['status']}", style=style or None, markup=False)

    def done(self, sweep_dir: Path, runs_csv: Path) -> None:
        self.console.print(f"results: {sweep_dir}  (runs.csv: {runs_csv})", markup=False)


REPORTERS: dict[str, Callable[[], Reporter]] = {"rich": RichReporter, "classic": ClassicReporter}
DEFAULT = "rich"


def make(kind: str = DEFAULT) -> Reporter:
    """The reporter named `kind`; classic when it cannot be built (e.g. rich is
    not installed)."""
    try:
        return REPORTERS[kind]()
    except ImportError as e:
        print(f"note: {kind} output unavailable ({e}); using classic", file=sys.stderr)
        return ClassicReporter()
