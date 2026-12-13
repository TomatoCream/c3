# Learnings

## Environment & Config
- n1n1 CPU: Ryzen 9 7945HX, 2 CCDs. CCD0 = cpus 0-7,16-23; CCD1 = 8-15,24-31. SMT sibling of N is N+16. TSC 2.495 GHz.
- n1n1 NIC: eth0 = Realtek RTL8125B (r8169), 2.5 GbE, PCIe 2.0 x1, MTU 9000, in bond0.
- `aeronmd` (C media driver) is installed system-wide, but from a different nixpkgs revision than the flake's `aeron-cpp`; inside `nix develop` the flake's `aeronmd` comes first on PATH, so it matches the client library.
- nixpkgs `aeron-cpp` 1.50.2 reports `aeron_version_full()` as "1.44.1 +guilty" (packaging quirk); trust the store path.
- nixpkgs builds Aeron's C++ client (`libaeron_client.a`) with libstdc++; this repo uses libc++, so use the C API (`aeron/aeronc.h`, `libaeron.so`).
- Plain `clang++` in the dev shell is the libstdc++ wrapper; the flake exports `CXX` = libcxxClang's `clang++`. A build dir configured with the wrong compiler fails to link (`std::cout` undefined): `rm -rf build`.
- The cc-wrapper drops `-march=native` unless `NIX_ENFORCE_NO_NATIVE=0` (set in the dev shell hook).
- Dev shell python is `pythonEnv` (python3 + rich) in flake.nix, prepended to PATH in shellHook because another input puts a bare python3 earlier on PATH.
- `nix develop -c` resets `PYTHONPATH`; use `nix develop -c env PYTHONPATH=control python3 -m c3ctl ...` (the justfile does this).
- The dev shell's `python3` (3.14) has no polars; the user's `python3` / `marimo` (3.13 env) has marimo, polars, plotly, pandas, pyarrow (no altair).
- `kernel.perf_event_paranoid = 2`: user-space counting of own threads works (cycles, instructions, LLC misses, dTLB misses all open). Change via `boot.kernel.sysctl` in ~/nix-config, not by hand.
- `sudo` needs a password: `dmidecode` is unavailable to the agent; `just dimms` saves `hosts/<host>.dmidecode.txt` once.
- Huge pages (since 2026-12-13, `~/nix-config/machines/n1n1/hugepages.nix`): 520 x 2 MiB via sysctl, 1 x 1 GiB via kernel param (needs reboot); writable hugetlbfs at `/mnt/hugepages-2M`, `/mnt/hugepages-1G`. THP is `always`; `/dev/shm` is `huge=advise`.

- Compare media with `window` (bytes in flight per writer; `sweeps/fair.toml`), not with each medium's default buffer: shm ring is 512 KiB..16 MiB by msg size, Aeron's default window is half a term (8 MiB at 16m).
- aeronmd rejects `AERON_RCV_INITIAL_WINDOW_LENGTH` above SO_RCVBUF even for IPC-only runs. uws (ws_batch 1, ~0.33 M msg/s) never fills its window.
- perf counters at a paced rate mostly measure the busy-wait; read them from `rate = "max"` runs.
- n1n1 placement pool: 16 physical cores, core 15 (cpu 31 + sibling) reserved for the agent -> 8 free on CCD0, 7 on CCD1. Max 1 writer -> 7 readers (aeron same_ccd: 4, driver takes 3). Placement never uses SMT siblings except `smt_sibling`.
- n1n1 GPUs: RTX 3090 (01:00.0) + Raphael iGPU.

## Business Context
- Project goal: memory + M x N messaging benchmarks over swappable media (shm, Aeron IPC, Aeron UDP, later network). Plan: `bench-plan.org`.
- "File" for a writer's stream means a shm segment in /dev/shm (RAM), never a disk file.
- The user plots results in marimo notebooks, Grafana-style (time on x).

## Codebase Conventions
- Plans and notes are Org files (`.org`).
- Workers (hot path) in C++; controller/agent/inventory in Python stdlib only. One optional exception: `rich` for `c3ctl run` table output (`control/c3ctl/report.py`); without it the run falls back to the classic line. Never make rich a hard import.
- Terminal progress goes through a `report.Reporter` (classic | rich, `--output` / `C3_OUTPUT`); `sweep.log` always gets the classic `results.log_line`.
- Controller tests: stdlib `unittest` in `control/tests/`, registered in CTest as `py_control` (so `just test` runs them). Hypothetical-CPU topologies are built in `control/tests/topos.py`; real hosts go in `control/tests/fixtures/<host>.json` (stable.topology from the inventory).
- Sweep expansion must keep run ids stable: `test_sweep.py` compares `load()` ids to the run folders committed under `results/`. Placement default stays `"same_ccd"` in `DEFAULTS` for that reason.
