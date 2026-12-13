# c3: memory, IPC and network benchmarks

The plan lives in `bench-plan.org`. In short: measure the memory hierarchy, then
M writers x N readers over swappable media (`shm`, `aeron_ipc`, `aeron_udp`, `uws`).

```sh
just test                        # unit tests: histogram, shm ring, placement, sweep expansion
just sweep sweeps/smoke.toml     # 1x1 on every medium, ~10 s
just sweep sweeps/local-2x2.toml # up to 2x2, ~10 min
just sweep sweeps/all.toml       # every sweep above as one: 264 runs, ~25 min
just sweep sweeps/fair.toml      # same bytes in flight on every medium: 264 runs, ~25 min
just mem QUICK=--quick           # memory hierarchy + shm write methods
just notebook                    # marimo: plots of everything in results/
just dimms                       # once per host, needs sudo: DIMM speeds for the inventory
```

| Path | What |
|---|---|
| `src/worker/worker.cpp` | `c3_worker`: one writer or reader, any medium |
| `src/media/` | `shm_ring.hpp` (our ring), `aeron_media.hpp` (Aeron C client), `uws_media.hpp` (uWebSockets server + minimal client) |
| `src/mem/membench.cpp` | `c3_membench`: bandwidth, latency, thread scaling, shm write methods |
| `control/c3ctl/` | controller, node agent, machine inventory (Python, stdlib only) |
| `sweeps/` | sweep files (`all.toml`: one `[[block]]` per sweep) |
| `control/tests/` | controller tests (stdlib `unittest`); `topos.py` builds Intel, Xeon, EPYC, Graviton topologies |
| `notebooks/results.py` | marimo notebook |
| `results/` | output, committed: one folder per sweep (`runs.csv`, `hosts/`, one folder per run) |

Sweeps run one at a time per host; keep the machine otherwise idle while they run.

# C++ Nix Project Template

A best-in-class C++ development environment: LLVM 21 + libc++, CMake + Ninja,
mold linker (Linux), clangd LSP support, and treefmt formatting.

## Quick start

```sh
nix develop   # enter the shell (direnv does this automatically)
just run      # configure, build, and run
```

## Common recipes

| Recipe              | What it does                                            |
| ------------------- | ------------------------------------------------------- |
| `just` / `just build` | Configure and build                                   |
| `just run`          | Build and run `main`                                    |
| `just setup`        | Install a pre-commit hook that runs `nix fmt`           |
| `just lsp`          | Regenerate `.clangd` and the `compile_commands.json` link |
| `just sanitize`     | Debug build with ASan + UBSan, then run tests via CTest |
| `just clean`        | Remove build artifacts and generated LSP files          |

## Tests

Tests live in `tests/` and are registered with CTest. Run them with:

```sh
ctest --test-dir build --output-on-failure
```

or the sanitizing variant: `just sanitize`.

## Notes

- Formatting is pinned by `.clang-format`; run `nix fmt` to format everything.
- The dev shell auto-generates `.clangd` so LSPs find Nix store include paths.
