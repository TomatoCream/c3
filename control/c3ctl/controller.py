"""Controller: expands a sweep into runs and drives the node agents through
PREPARE -> READY -> WARMUP/MEASURE/DRAIN -> COLLECT -> CLEANUP for each one.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from . import inventory, report, results
from .placement import PlacementError, place
from .proto import AgentError, Conn
from .sweep import Host, Run, Sweep, parse_size, subscriptions

LOCAL_ADDRS = {"127.0.0.1", "localhost", "::1"}


class Controller:
    def __init__(self, sweep: Sweep, results_root: Path, bin_dir: Path, force: bool, spawn_local: bool,
                 reporter: report.Reporter | None = None):
        self.sweep = sweep
        self.out = reporter or report.ClassicReporter()
        self.dir = results_root / sweep.name
        self.bin_dir = bin_dir
        self.force = force
        self.spawn_local = spawn_local
        self.conns: dict[str, Conn] = {}
        self.hello: dict[str, dict[str, Any]] = {}
        self.inv_hash: dict[str, str] = {}
        self.base_state: dict[str, dict[str, Any]] = {}
        self.local_agents: list[subprocess.Popen] = []
        self.spawned: set[str] = set()

    # ---------------------------------------------------------------- agents

    def connect(self) -> None:
        for h in self.sweep.hosts:
            try:
                conn = Conn.connect(h.addr, h.control_port, timeout=2)
            except OSError:
                if not (self.spawn_local and h.addr in LOCAL_ADDRS):
                    raise
                conn = self._spawn_local_agent(h)
                self.spawned.add(h.name)
            self.conns[h.name] = conn
            hello = conn.call("hello")
            if not hello["worker_present"]:
                raise RuntimeError(f"{h.name}: no c3_worker in {hello['bin_dir']} (build first)")
            if hello["host"] != h.name:
                print(f"warning: host {h.name!r} answers as {hello['host']!r}", file=sys.stderr)
            self.hello[h.name] = hello

    def _spawn_local_agent(self, h: Host) -> Conn:
        argv = [
            sys.executable, "-m", "c3ctl", "agent",
            "--port", str(h.control_port),
            "--bin-dir", str(self.bin_dir),
            "--bind", "127.0.0.1",
        ]
        if h.agent_cpu is not None:
            argv += ["--cpu", str(h.agent_cpu)]
        log = open(self.dir / f"agent-{h.name}.log", "a")
        p = subprocess.Popen(argv, stdout=log, stderr=subprocess.STDOUT, cwd=Path(__file__).resolve().parents[1])
        self.local_agents.append(p)
        deadline = time.monotonic() + 10
        while True:
            try:
                return Conn.connect(h.addr, h.control_port, timeout=1)
            except OSError:
                if p.poll() is not None or time.monotonic() > deadline:
                    raise RuntimeError(f"local agent did not start; see {log.name}")
                time.sleep(0.1)

    def collect_inventory(self) -> None:
        hosts_dir = self.dir / "hosts"
        for name, conn in self.conns.items():
            self.out.note(f"[{name}] collecting machine inventory ...")
            inv = conn.call("inventory", self_test=True)["inventory"]
            prev = hosts_dir / f"{inv['host']}.json"
            if prev.exists():
                old = json.loads(prev.read_text())
                if old.get("hash") != inv["hash"]:
                    self.out.note(f"[{name}] inventory changed since the last sweep ({old.get('hash')} -> {inv['hash']})")
            inventory.save(inv, hosts_dir)
            self.inv_hash[name] = inv["hash"]
            self.base_state[name] = inv["volatile"]["state"]
            st = inv["volatile"].get("self_test", {})
            self.out.note(f"[{name}] inventory {inv['hash']}  self-test: {st}")

    def close(self) -> None:
        for name, conn in self.conns.items():
            if name in self.spawned:  # only stop agents this controller started
                try:
                    conn.call("shutdown")
                except Exception:
                    pass
            conn.close()
        for p in self.local_agents:
            try:
                p.wait(timeout=10)
            except subprocess.TimeoutExpired:
                p.kill()

    # ---------------------------------------------------------------- runs

    def run_all(self, only: set[str] | None = None) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        shutil.copy(self.sweep.path, self.dir / "sweep.toml")
        self.connect()
        try:
            self.collect_inventory()
            total = len(self.sweep.runs)
            for run in self.sweep.runs:
                if only and run.run_id not in only:
                    continue
                status_file = self.dir / run.run_id / "status"
                if not self.force and status_file.exists() and status_file.read_text().startswith(("ok", "skipped")):
                    continue
                t0 = time.monotonic()
                status = self.run_one(run)
                rec = json.loads((self.dir / run.run_id / "run.json").read_text())
                secs = time.monotonic() - t0
                self.out.run(run.index, total, rec, secs)
                line = f"[{run.index + 1}/{total}] " + results.log_line(rec, secs)
                with (self.dir / "sweep.log").open("a") as fh:
                    fh.write(time.strftime("%Y-%m-%dT%H:%M:%S ") + line + "\n")
                results.write_runs_csv(self.dir)
        finally:
            self.close()

    def run_one(self, run: Run) -> str:
        p = run.params
        run_dir = self.dir / run.run_id
        if run_dir.exists():
            shutil.rmtree(run_dir)
        run_dir.mkdir(parents=True)
        host = self.sweep.hosts[0]  # local phase: everything on the first host
        conn = self.conns[host.name]
        record: dict[str, Any] = {
            "run_id": run.run_id,
            "sweep": self.sweep.name,
            "params": p,
            "host_inventory": {host.name: self.inv_hash.get(host.name)},
            "flags": [],
            "started_at": time.time(),
        }
        status = "ok"
        touched = False
        try:
            m, n = int(p["writers"]), int(p["readers"])
            is_aeron = p["medium"].startswith("aeron")
            driver_threads = (3 if p["threading"] == "dedicated" else 1) if is_aeron else 0
            topo = self.hello[host.name]["topology"]
            pl = place(p["placement"], m, n, driver_threads, topo, host.agent_cpu)
            record["placement"] = {
                "host": host.name,
                "writers": pl.writers,
                "readers": pl.readers,
                "driver": pl.driver,
                "writer_ccd": [pl.ccd_of(topo, c) for c in pl.writers],
                "reader_ccd": [pl.ccd_of(topo, c) for c in pl.readers],
            }
            subs = subscriptions(p)
            record["subscriptions"] = subs
            aeron_dir = f"/dev/shm/c3-aeron-{run.run_id}"
            common = self._worker_common(run, aeron_dir)
            writers = [
                {"role": "writer", "id": i, "args": {**common, "role": "writer", "id": i, "cpu": pl.writers[i]}}
                for i in range(m)
            ]
            readers = [
                {
                    "role": "reader",
                    "id": j,
                    "args": {
                        **common,
                        "role": "reader",
                        "id": j,
                        "cpu": pl.readers[j],
                        "streams": ",".join(map(str, subs[j])),
                        "read-mode": p["read_mode"],
                    },
                }
                for j in range(n)
            ]
            for w in writers + readers:
                w["perf_wrap"] = p["perf"]
            record["workers"] = writers + readers
            touched = True
            if is_aeron:
                driver = {"env": aeron_env(p, aeron_dir, pl.driver), "cpus": pl.driver}
                record["driver"] = driver
                conn.call("prepare", run_id=run.run_id, stage="driver", driver=driver)
            ready = {}
            ready.update(conn.call("prepare", run_id=run.run_id, stage="writers", workers=writers)["ready"])
            ready.update(conn.call("prepare", run_id=run.run_id, stage="readers", workers=readers)["ready"])
            record["ready"] = ready

            warmup_ns = int(float(p["warmup_s"]) * 1e9)
            measure_ns = int(float(p["duration_s"]) * 1e9)
            start_rt = time.time_ns() + 300_000_000
            record["start_rt_ns"] = start_rt
            timeout = (warmup_ns + measure_ns) / 1e9 + int(p["drain_timeout_ms"]) / 1e3 + 15
            res = conn.call("start", start_rt_ns=start_rt, warmup_ns=warmup_ns, measure_ns=measure_ns, timeout_s=timeout)
            record["worker_status"] = res["workers"]
            if res["errors"]:
                status = "failed: " + "; ".join(res["errors"])[:500]

            col = conn.call("collect")
            results.extract(col["tar_b64"], run_dir / "raw" / host.name)
            record["host_state"] = {host.name: col["states"]}
            record["flags"] += self._state_flags(host.name, col["states"])
        except PlacementError as e:
            status = f"skipped: {e}"
        except (AgentError, ConnectionError, OSError, KeyError, ValueError) as e:
            status = f"failed: {e}"
        finally:
            if touched:
                try:
                    left = conn.call("cleanup", run_id=run.run_id)["leftovers"]
                    if left:
                        record["flags"].append("cleanup-leftovers")
                        status = status if status != "ok" else f"failed: leftovers {left}"
                except Exception as e:  # agent gone: report, keep going
                    status = f"failed: cleanup: {e}"
        record["status"] = status
        record["finished_at"] = time.time()
        if status == "ok" or (run_dir / "raw").exists():
            results.finalize_run(run_dir, record)
        else:
            (run_dir / "run.json").write_text(json.dumps(record, indent=2, default=str))
        (run_dir / "status").write_text(status + "\n")
        return status.split(":")[0]

    def _worker_common(self, run: Run, aeron_dir: str) -> dict[str, Any]:
        p = run.params
        rate = 0 if p["rate"] == "max" else int(p["rate"])
        args: dict[str, Any] = {
            "run-id": run.run_id,
            "medium": p["medium"],
            "msg-size": int(p["msg_size"]),
            "rate": rate,
            "interval-ms": int(p["interval_ms"]),
            "drain-timeout-ms": int(p["drain_timeout_ms"]),
            # counters: inside the worker; stat / record: the agent wraps the worker in perf
            "perf": "counters" if p["perf"] == "counters" else "off",
        }
        if p["medium"] == "shm":
            args["policy"] = p["policy"]
            args["ring-slots"] = int(p["ring_slots"])
            args["commit"] = p.get("commit", "slot")
            args["batch"] = int(p.get("batch", 1))
            args["slot-align"] = int(p.get("slot_align", 64))
        elif p["medium"] == "uws":
            args["batch"] = int(p["ws_batch"])
            args["ws-max-backpressure"] = parse_size(p["ws_max_backpressure"])
            args["ws-host"] = "127.0.0.1"
            args["ws-port-base"] = int(p["ws_port_base"])
        else:
            args["aeron-dir"] = aeron_dir
            args["aeron-max-payload"] = int(p["mtu"]) - 32
            if p["medium"] == "aeron_udp":
                args["udp-host"] = "127.0.0.1"
                args["udp-port-base"] = int(p["udp_port_base"])
        return args

    def _state_flags(self, host: str, states: dict[str, Any]) -> list[str]:
        base = self.base_state.get(host, {})
        flags = []
        for when, st in states.items():
            for k in ("governor", "boost", "thp"):
                if base.get(k) != st.get(k):
                    flags.append(f"{host}:{k}-changed@{when}")
        return flags


def aeron_env(p: dict[str, Any], aeron_dir: str, cpus: list[int]) -> dict[str, str]:
    """Media driver settings: the low-latency profile from the plan."""
    term = parse_size(p["term_length"])
    sockbuf = parse_size(p["socket_buf"])
    env = {
        "AERON_DIR": aeron_dir,
        "AERON_DIR_DELETE_ON_START": "true",
        "AERON_DIR_DELETE_ON_SHUTDOWN": "true",
        "AERON_PRINT_CONFIGURATION": "true",
        "AERON_TERM_BUFFER_SPARSE_FILE": "false",
        "AERON_PERFORM_STORAGE_CHECKS": "false",
        "AERON_IPC_TERM_BUFFER_LENGTH": str(term),
        "AERON_TERM_BUFFER_LENGTH": str(term),
        "AERON_MTU_LENGTH": str(int(p["mtu"])),
        "AERON_IPC_MTU_LENGTH": str(int(p["mtu"])),
        "AERON_SOCKET_SO_RCVBUF": str(sockbuf),
        "AERON_SOCKET_SO_SNDBUF": str(sockbuf),
    }
    if "window" in p:  # else Aeron's own default: half a term
        window = str(parse_size(p["window"]))
        env |= {
            "AERON_IPC_PUBLICATION_TERM_WINDOW_LENGTH": window,
            "AERON_PUBLICATION_TERM_WINDOW_LENGTH": window,
        }
        if p["medium"] == "aeron_udp":  # the driver rejects it above SO_RCVBUF, even on IPC
            env["AERON_RCV_INITIAL_WINDOW_LENGTH"] = window
    idle = p["idle"]
    if p["threading"] == "dedicated":
        env |= {
            "AERON_THREADING_MODE": "DEDICATED",
            "AERON_CONDUCTOR_IDLE_STRATEGY": idle,
            "AERON_SENDER_IDLE_STRATEGY": idle,
            "AERON_RECEIVER_IDLE_STRATEGY": idle,
            "AERON_CONDUCTOR_CPU_AFFINITY": str(cpus[0]),
            "AERON_SENDER_CPU_AFFINITY": str(cpus[1]),
            "AERON_RECEIVER_CPU_AFFINITY": str(cpus[2]),
        }
    else:
        env |= {
            "AERON_THREADING_MODE": "SHARED",
            "AERON_SHARED_IDLE_STRATEGY": idle,
            "AERON_CONDUCTOR_CPU_AFFINITY": str(cpus[0]),
        }
    return env


def describe(p: dict[str, Any]) -> str:
    extra = ""
    if p["medium"] == "shm":
        extra = f" {p['policy']}"
        if p.get("commit", "slot") == "batch":
            extra += f" batch{p['batch']}"
        if p.get("slot_align", 64) != 64:
            extra += f" align{p['slot_align']}"
    elif p["medium"].startswith("aeron"):
        extra = f" {p['threading']}"
    elif p["medium"] == "uws" and int(p.get("ws_batch", 1)) != 1:
        extra = f" batch{p['ws_batch']}"
    return f"{p['medium']}{extra} {p['writers']}x{p['readers']} {p['msg_size']}B rate={p['rate']} {p['placement']}"


def run_sweep(path: Path, results_root: Path, bin_dir: Path, force: bool, spawn_local: bool, only: set[str] | None,
              output: str = report.DEFAULT) -> Path:
    from .sweep import load

    sw = load(path)
    out = report.make(output)
    out.start(sw.name, len(sw.runs), [h.name for h in sw.hosts])
    ctl = Controller(sw, results_root, bin_dir, force, spawn_local, out)
    ctl.dir.mkdir(parents=True, exist_ok=True)
    ctl.run_all(only)
    out.done(ctl.dir, results.write_runs_csv(ctl.dir))
    return ctl.dir
