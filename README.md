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
