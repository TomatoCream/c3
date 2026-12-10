"""Node agent: one per host. Starts the media driver and workers for each run,
steps them through the run states, and hands back their result files.

It serves one controller connection at a time and handles commands in order.
"""

from __future__ import annotations

import base64
import glob
import io
import os
import queue
import shutil
import signal
import socket
import subprocess
import tarfile
import threading
import time
import traceback
from pathlib import Path
from typing import Any

from . import inventory
from .proto import Conn


# Counted per worker in perf mode "stat". The AMD Zen 4 fill-source events say
# where each cache-line fill came from: another CCD's cache (near_cache) or DRAM.
STAT_EVENTS = [
    "cycles:u",
    "instructions:u",
    "cache-misses:u",
    "L1-dcache-load-misses:u",
    "dTLB-load-misses:u",
    "ls_any_fills_from_sys.local_l2:u",
    "ls_any_fills_from_sys.local_ccx:u",
    "ls_any_fills_from_sys.near_cache:u",
    "ls_any_fills_from_sys.dram_io_all:u",
]


class Proc:
    """A child process whose stdout lines are read by a background thread."""

    def __init__(
        self,
        name: str,
        argv: list[str],
        log: Path,
        env: dict[str, str] | None = None,
        protocol: bool = True,
    ):
        """protocol=False sends stdout to the log too (e.g. the media driver)."""
        self.name = name
        self.argv = argv
        self.log_path = log
        self._log = open(log, "w")
        self.p = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE if protocol else subprocess.DEVNULL,
            stdout=subprocess.PIPE if protocol else self._log,
            stderr=self._log if protocol else subprocess.STDOUT,
            text=True,
            bufsize=1,
            env={**os.environ, **(env or {})},
        )
        self.lines: queue.Queue[str | None] = queue.Queue()
        if protocol:
            threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self) -> None:
        assert self.p.stdout is not None
        for line in self.p.stdout:
            self.lines.put(line.rstrip("\n"))
        self.lines.put(None)

    def wait_for(self, prefix: str, deadline: float) -> str:
        """Returns the first stdout line starting with prefix (or 'DONE error ...')."""
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError(f"{self.name}: no {prefix} line in time")
            try:
                line = self.lines.get(timeout=min(left, 0.5))
            except queue.Empty:
                continue
            if line is None:
                raise RuntimeError(
                    f"{self.name} exited (code {self.p.wait()}) before {prefix}: {self.log_tail()}"
                )
            if line.startswith(prefix):
                return line
            if line.startswith("DONE error"):
                raise RuntimeError(f"{self.name}: {line[len('DONE error '):]}")

    def send(self, line: str) -> None:
        assert self.p.stdin is not None
        self.p.stdin.write(line + "\n")
        self.p.stdin.flush()

    def log_tail(self, n: int = 600) -> str:
        try:
            return self.log_path.read_text()[-n:]
        except OSError:
            return ""

    def stop(self, sig: int = signal.SIGTERM, grace: float = 5.0) -> None:
        if self.p.poll() is None:
            self.p.send_signal(sig)
            try:
                self.p.wait(timeout=grace)
            except subprocess.TimeoutExpired:
                self.p.kill()
                self.p.wait()
        self._log.close()


class Agent:
    def __init__(self, bin_dir: Path, work_dir: Path, agent_cpu: int | None):
        self.bin_dir = bin_dir.resolve()
        self.work_dir = work_dir
        self.agent_cpu = agent_cpu
        self.workers: list[Proc] = []
        self.driver: Proc | None = None
        self.run_id: str | None = None
        self.run_dir: Path | None = None
        self.aeron_dir: str | None = None
        self.states: dict[str, Any] = {}

    # ---------------------------------------------------------------- commands

    def cmd_hello(self, **_: Any) -> dict[str, Any]:
        return {
            "host": socket.gethostname(),
            "topology": inventory.cpu_topology(),
            "agent_cpu": self.agent_cpu,
            "bin_dir": str(self.bin_dir),
            "worker_present": (self.bin_dir / "c3_worker").exists(),
            "aeronmd": shutil.which("aeronmd"),
        }

    def cmd_inventory(self, self_test: bool = True, **_: Any) -> dict[str, Any]:
        cpu = self.agent_cpu if self.agent_cpu is not None else 0
        return {"inventory": inventory.collect(self.bin_dir, cpu if self_test else None)}

    def cmd_state(self, **_: Any) -> dict[str, Any]:
        return {"state": inventory.host_state()}

    def cmd_prepare(
        self,
        run_id: str,
        stage: str,
        workers: list[dict[str, Any]] | None = None,
        driver: dict[str, Any] | None = None,
        timeout_s: float = 20.0,
        **_: Any,
    ) -> dict[str, Any]:
        if self.run_id not in (None, run_id):
            raise RuntimeError(f"agent still holds run {self.run_id}; clean it up first")
        if self.run_id is None:
            self.run_id = run_id
            self.run_dir = self.work_dir / run_id
            if self.run_dir.exists():
                shutil.rmtree(self.run_dir)
            (self.run_dir / "logs").mkdir(parents=True)
            self.states = {"prepare": inventory.host_state()}
        assert self.run_dir is not None
        deadline = time.monotonic() + timeout_s

        if stage == "driver":
            assert driver is not None
            self.aeron_dir = driver["env"]["AERON_DIR"]
            argv = ["aeronmd"]
            if driver.get("cpus") and shutil.which("taskset"):
                argv = ["taskset", "-c", ",".join(map(str, driver["cpus"]))] + argv
            self.driver = Proc(
                "aeronmd", argv, self.run_dir / "logs" / "aeronmd.log", driver["env"], protocol=False
            )
            cnc = Path(self.aeron_dir) / "cnc.dat"
            while not cnc.exists():
                if self.driver.p.poll() is not None:
                    raise RuntimeError(f"aeronmd exited: {self.driver.log_tail()}")
                if time.monotonic() > deadline:
                    raise TimeoutError("aeronmd did not create cnc.dat")
                time.sleep(0.02)
            time.sleep(0.2)  # let the conductor come up
            return {"stage": stage}

        ready = {}
        started: list[Proc] = []
        for w in workers or []:
            name = f"{w['role']}{w['id']}"
            argv = [str(self.bin_dir / "c3_worker"), "--out", str(self.run_dir)]
            for k, v in w["args"].items():
                argv += [f"--{k}", str(v)]
            argv = self._perf_wrap(w.get("perf_wrap", "off"), name) + argv
            p = Proc(name, argv, self.run_dir / "logs" / f"{name}.stderr")
            self.workers.append(p)
            started.append(p)
        for p in started:
            line = p.wait_for("READY", deadline)
            ready[p.name] = line[len("READY "):]
        return {"stage": stage, "ready": ready}

    def _perf_wrap(self, mode: str, name: str) -> list[str]:
        """Prefix that runs a worker under perf (user space only, so it works
        with kernel.perf_event_paranoid = 2)."""
        if mode not in ("stat", "record"):
            return []
        assert self.run_dir is not None
        out = self.run_dir / "perf"
        out.mkdir(exist_ok=True)
        if mode == "stat":
            return ["perf", "stat", "-x,", "-o", str(out / f"{name}.stat.csv"), "-e", ",".join(STAT_EVENTS), "--"]
        return [
            # -m 16: small buffers, so several workers fit in kernel.perf_event_mlock_kb (516 KB)
            "perf", "record", "-m", "16", "-e", "cycles:u", "-F", "4999", "-g", "--user-callchains",
            "-o", str(out / f"{name}.perf.data"), "--",
        ]

    def _perf_reports(self) -> None:
        """Turns perf.data files into text reports that travel with the results."""
        assert self.run_dir is not None
        for data in sorted((self.run_dir / "perf").glob("*.perf.data")):
            txt = data.with_suffix("").with_suffix(".report.txt")
            with open(txt, "w") as fh:
                subprocess.run(
                    ["perf", "report", "--stdio", "--no-children", "--percent-limit", "0.5", "-i", str(data)],
                    stdout=fh, stderr=subprocess.DEVNULL, timeout=120,
                )

    def cmd_start(
        self, start_rt_ns: int, warmup_ns: int, measure_ns: int, timeout_s: float, **_: Any
    ) -> dict[str, Any]:
        for p in self.workers:
            p.send(f"START {start_rt_ns} {warmup_ns} {measure_ns}")
        deadline = time.monotonic() + timeout_s
        status: dict[str, str] = {}
        errors = []
        for p in self.workers:
            try:
                status[p.name] = p.wait_for("DONE", deadline)
            except (RuntimeError, TimeoutError) as e:
                status[p.name] = f"DONE error {e}"
                errors.append(str(e))
        self.states["end"] = inventory.host_state()
        return {"workers": status, "errors": errors}

    def cmd_collect(self, **_: Any) -> dict[str, Any]:
        assert self.run_dir is not None
        for p in self.workers:  # workers exit after DONE; wait so logs are complete
            if p.p.poll() is None:
                try:
                    p.p.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    pass
        if (self.run_dir / "perf").exists():
            self._perf_reports()
        if self.driver:  # stop the driver now so its log is complete in the bundle
            self.driver.stop(signal.SIGINT, 5.0)
            self.driver = None
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            tar.add(self.run_dir, arcname=".")
        return {
            "host": socket.gethostname(),
            "tar_b64": base64.b64encode(buf.getvalue()).decode(),
            "states": self.states,
        }

    def cmd_cleanup(self, run_id: str | None = None, **_: Any) -> dict[str, Any]:
        rid = run_id or self.run_id
        for p in self.workers:
            p.stop(signal.SIGTERM, 3.0)
        self.workers = []
        if self.driver:
            self.driver.stop(signal.SIGINT, 5.0)
            self.driver = None
        leftovers = []
        if rid:
            for f in glob.glob(f"/dev/shm/c3-{rid}-*"):
                os.unlink(f)
            aeron = self.aeron_dir or f"/dev/shm/c3-aeron-{rid}"
            if os.path.exists(aeron):
                shutil.rmtree(aeron, ignore_errors=True)
            leftovers = glob.glob(f"/dev/shm/c3-{rid}-*") + glob.glob(f"/dev/shm/c3-aeron-{rid}")
            if self.run_dir and self.run_dir.exists():
                shutil.rmtree(self.run_dir, ignore_errors=True)
        self.run_id = None
        self.run_dir = None
        self.aeron_dir = None
        return {"leftovers": leftovers}

    # ---------------------------------------------------------------- serving

    def handle(self, conn: Conn) -> None:
        while True:
            req = conn.recv()
            if req is None:
                return
            cmd = req.pop("cmd", "")
            fn = getattr(self, f"cmd_{cmd}", None)
            try:
                if cmd == "shutdown":
                    conn.send({"ok": True})
                    raise SystemExit(0)
                if fn is None:
                    raise ValueError(f"unknown command {cmd!r}")
                conn.send({"ok": True, **fn(**req)})
            except SystemExit:
                raise
            except Exception as e:  # report every failure to the controller
                conn.send({"ok": False, "error": f"{type(e).__name__}: {e}", "trace": traceback.format_exc()[-2000:]})


def serve(bin_dir: Path, work_dir: Path, port: int, agent_cpu: int | None, bind: str = "0.0.0.0") -> None:
    if agent_cpu is not None:
        os.sched_setaffinity(0, {agent_cpu})
    work_dir.mkdir(parents=True, exist_ok=True)
    agent = Agent(bin_dir, work_dir, agent_cpu)
    srv = socket.create_server((bind, port), reuse_port=False)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    print(f"c3 agent on {socket.gethostname()}:{port} (cpu {agent_cpu}, bin {bin_dir})", flush=True)
    try:
        while True:
            sock, addr = srv.accept()
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            conn = Conn(sock)
            try:
                agent.handle(conn)
            except SystemExit:
                agent.cmd_cleanup()
                return
            except (ConnectionError, OSError) as e:
                print(f"connection from {addr} ended: {e}", flush=True)
            finally:
                conn.close()
                if agent.run_id:  # controller vanished mid-run
                    agent.cmd_cleanup()
    finally:
        srv.close()
