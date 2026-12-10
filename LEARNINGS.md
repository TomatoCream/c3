# Learnings

## Environment & Config
- n1n1 CPU: Ryzen 9 7945HX, 2 CCDs. CCD0 = cpus 0-7,16-23; CCD1 = 8-15,24-31. SMT sibling of N is N+16. TSC 2.495 GHz.
- n1n1 NIC: eth0 = Realtek RTL8125B (r8169), 2.5 GbE, PCIe 2.0 x1, MTU 9000, in bond0.
- `aeronmd` (C media driver) is installed system-wide, but from a different nixpkgs revision than the flake's `aeron-cpp`; inside `nix develop` the flake's `aeronmd` comes first on PATH, so it matches the client library.
- nixpkgs `aeron-cpp` 1.50.2 reports `aeron_version_full()` as "1.44.1 +guilty" (packaging quirk); trust the store path.
- nixpkgs builds Aeron's C++ client (`libaeron_client.a`) with libstdc++; this repo uses libc++, so use the C API (`aeron/aeronc.h`, `libaeron.so`).
- Plain `clang++` in the dev shell is the libstdc++ wrapper; the flake exports `CXX` = libcxxClang's `clang++`. A build dir configured with the wrong compiler fails to link (`std::cout` undefined): `rm -rf build`.
- The cc-wrapper drops `-march=native` unless `NIX_ENFORCE_NO_NATIVE=0` (set in the dev shell hook).
- `nix develop -c` resets `PYTHONPATH`; use `nix develop -c env PYTHONPATH=control python3 -m c3ctl ...` (the justfile does this).
- The dev shell's `python3` (3.14) has no polars; the user's `python3` / `marimo` (3.13 env) has marimo, polars, plotly, pandas, pyarrow (no altair).
- `kernel.perf_event_paranoid = 2`: user-space counting of own threads works (cycles, instructions, LLC misses, dTLB misses all open). Change via `boot.kernel.sysctl` in ~/nix-config, not by hand.
- `sudo` needs a password: `dmidecode` is unavailable to the agent; `just dimms` saves `hosts/<host>.dmidecode.txt` once.
- No reserved huge pages (`MAP_HUGETLB` fails); THP is `always`.

## Business Context
- Project goal: memory + M x N messaging benchmarks over swappable media (shm, Aeron IPC, Aeron UDP, later network). Plan: `bench-plan.org`.
- "File" for a writer's stream means a shm segment in /dev/shm (RAM), never a disk file.
- The user plots results in marimo notebooks, Grafana-style (time on x).

## Codebase Conventions
- Plans and notes are Org files (`.org`).
- Workers (hot path) in C++; controller/agent/inventory in Python stdlib only.
