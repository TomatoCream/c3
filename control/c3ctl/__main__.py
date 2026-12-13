"""c3ctl command line.

  python -m c3ctl agent     [--port 7000] [--cpu 31] [--bin-dir build]
  python -m c3ctl run       SWEEP.toml [--results results] [--force] [--only RUN_ID,...] [--output rich|classic]
  python -m c3ctl inventory [--out results/inventory] [--no-self-test]
  python -m c3ctl mem       [--quick] [--out results/mem]
"""

from __future__ import annotations

import argparse
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

from . import inventory
from .placement import PlacementError, scaling_cpus
from .report import DEFAULT as DEFAULT_OUTPUT, REPORTERS

REPO = Path(__file__).resolve().parents[2]


def cmd_agent(a: argparse.Namespace) -> None:
    from .agent import serve

    serve(Path(a.bin_dir), Path(a.work_dir), a.port, a.cpu, a.bind)


def cmd_run(a: argparse.Namespace) -> None:
    from .controller import run_sweep

    only = set(a.only.split(",")) if a.only else None
    run_sweep(Path(a.sweep), Path(a.results), Path(a.bin_dir), a.force, not a.no_spawn, only, a.output)


def cmd_inventory(a: argparse.Namespace) -> None:
    inv = inventory.collect(Path(a.bin_dir), None if a.no_self_test else a.cpu)
    path = inventory.save(inv, Path(a.out))
    print(f"{path}  hash {inv['hash']}")
    st = inv["volatile"].get("self_test")
    if st:
        print(f"self-test: {st}")


def cmd_mem(a: argparse.Namespace) -> None:
    """Plan phases 1 and 2 on this host: working-set sweep, latency, thread
    scaling and ways to write into shm. One CSV per test plus all.csv."""
    bench = str(Path(a.bin_dir) / "c3_membench")
    out = Path(a.out) / time.strftime("%Y%m%d-%H%M%S")
    out.mkdir(parents=True)
    topo = inventory.cpu_topology()
    cpu = a.cpu if a.cpu is not None else topo["physical_cores_by_l3"][0][1]
    inv = inventory.collect(Path(a.bin_dir), None)
    inventory.save(inv, out / "hosts")

    sizes = "4K,32K,256K,1M,4M,16M,32M,64M,256M,1G" if a.quick else ""
    reps = "3" if a.quick else "5"
    jobs: list[tuple[str, list[str]]] = []
    common = ["--reps", reps] + (["--sizes", sizes] if sizes else [])
    jobs.append(("bw", [bench, "bw", "--cpu", str(cpu), *common]))
    for order, pages in (("random", "thp"), ("random", "4k"), ("seq", "thp")):
        jobs.append(
            (f"lat_{order}_{pages}", [bench, "lat", "--cpu", str(cpu), "--order", order, "--pages", pages, *common])
        )
    threads = [1, 2, 4, 8] if a.quick else [1, 2, 4, 6, 8, 12, 16, 24, 30]
    for kernel in ("read", "write", "nt_write"):
        for placement in ("packed", "spread", "packed_smt"):
            for t in threads:
                try:
                    cpus = scaling_cpus(placement, t, topo, a.agent_cpu)
                except PlacementError:
                    continue
                jobs.append(
                    (
                        f"scale_{kernel}_{placement}_{t}",
                        [bench, "scale", "--cpus", ",".join(map(str, cpus)), "--kernel", kernel,
                         "--size", "1G", "--placement", placement, "--reps", reps],
                    )
                )
    jobs.append(("chunk", [bench, "chunk", "--cpu", str(cpu), "--size", "64M" if a.quick else "256M", "--reps", reps]))
    jobs.append(("shmwrite", [bench, "shmwrite", "--cpu", str(cpu), "--size", "64M" if a.quick else "256M", "--reps", reps]))

    header = None
    with (out / "all.csv").open("w") as all_csv:
        for i, (name, argv) in enumerate(jobs, 1):
            print(f"[{i}/{len(jobs)}] {name}", flush=True)
            p = subprocess.run(argv, capture_output=True, text=True)
            if p.returncode != 0:
                print(f"  failed: {p.stderr.strip()}", file=sys.stderr)
                continue
            (out / f"{name}.csv").write_text(p.stdout)
            lines = p.stdout.splitlines()
            if header is None:
                header = lines[0]
                all_csv.write(header + "\n")
            all_csv.writelines(line + "\n" for line in lines[1:])
            all_csv.flush()
    print(f"results: {out}")


def main() -> None:
    ap = argparse.ArgumentParser(prog="c3ctl")
    sub = ap.add_subparsers(dest="cmd", required=True)
    bin_default = str(REPO / "build")

    s = sub.add_parser("agent", help="run a node agent")
    s.add_argument("--port", type=int, default=7000)
    s.add_argument("--cpu", type=int, default=None, help="pin the agent to this CPU")
    s.add_argument("--bind", default="0.0.0.0")
    s.add_argument("--bin-dir", default=bin_default)
    s.add_argument("--work-dir", default=f"/tmp/c3-agent-{socket.gethostname()}")
    s.set_defaults(fn=cmd_agent)

    s = sub.add_parser("run", help="run a sweep")
    s.add_argument("sweep")
    s.add_argument("--results", default=str(REPO / "results"))
    s.add_argument("--bin-dir", default=bin_default)
    s.add_argument("--force", action="store_true", help="re-run runs that already finished")
    s.add_argument("--only", help="comma-separated run ids")
    s.add_argument("--no-spawn", action="store_true", help="never start a local agent")
    s.add_argument("--output", choices=sorted(REPORTERS), default=os.environ.get("C3_OUTPUT", DEFAULT_OUTPUT),
                   help="progress output: rich table or classic one-line log (default %(default)s; env C3_OUTPUT)")
    s.set_defaults(fn=cmd_run)

    s = sub.add_parser("inventory", help="collect this machine's inventory")
    s.add_argument("--out", default=str(REPO / "results" / "inventory"))
    s.add_argument("--bin-dir", default=bin_default)
    s.add_argument("--cpu", type=int, default=31, help="CPU for the self-test")
    s.add_argument("--no-self-test", action="store_true")
    s.set_defaults(fn=cmd_inventory)

    s = sub.add_parser("mem", help="memory hierarchy + shm write benchmarks (phases 1-2)")
    s.add_argument("--out", default=str(REPO / "results" / "mem"))
    s.add_argument("--bin-dir", default=bin_default)
    s.add_argument("--cpu", type=int, default=None)
    s.add_argument("--agent-cpu", type=int, default=31, help="CPU to keep free")
    s.add_argument("--quick", action="store_true")
    s.set_defaults(fn=cmd_mem)

    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
