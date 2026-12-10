# Justfile for C++ Nix Project

# Default recipe: build the project
default: build

# Install git hooks (pre-commit runs nix fmt)
setup:
    @mkdir -p .git/hooks
    @cat <<'EOF' > .git/hooks/pre-commit
    #!/bin/sh
    nix fmt
    EOF
    @chmod +x .git/hooks/pre-commit
    @echo "Installed pre-commit hook (runs nix fmt)."

# Configure CMake and generate compile_commands.json
configure:
    cmake -B build -DCMAKE_EXPORT_COMPILE_COMMANDS=ON -GNinja

# Build the project
build: configure
    cmake --build build

# Run the application
run: build
    ./build/main

# Explicitly regenerate LSP files (.clangd and symlink)
# Note: This is also handled automatically by entering the nix shell
lsp: configure
    @if [ -f build/compile_commands.json ]; then \
        ln -sf build/compile_commands.json compile_commands.json; \
    fi
    @./generate_clangd.sh

# Clean build artifacts and generated LSP files
clean:
    rm -rf build src/main.o src/main.s
    rm -f compile_commands.json .clangd

# Generate unoptimized, commented assembly for inspection
asm:
    clang++ -S -O0 -fno-asynchronous-unwind-tables -fverbose-asm -std=c++20 src/main.cpp -o src/main.s
    @echo "Assembly generated at src/main.s"

# Compile to a standalone object file
obj:
    clang++ -c -O0 -std=c++20 src/main.cpp -o src/main.o
    @echo "Object file generated at src/main.o"

# Disassemble the object file with demangled C++ names
disasm: obj
    objdump -d -C -M intel src/main.o

# List all symbols (functions/variables) in the object file
symbols: obj
    nm -C src/main.o

# Build with AddressSanitizer + UBSan and run tests
sanitize:
    cmake -B build-sanitize -GNinja \
      -DCMAKE_BUILD_TYPE=Debug \
      -DCMAKE_CXX_FLAGS="-fsanitize=address,undefined -fno-sanitize-recover=all" \
      -DCMAKE_EXE_LINKER_FLAGS="-fsanitize=address"
    cmake --build build-sanitize
    ctest --test-dir build-sanitize --output-on-failure

# ---------------------------------------------------------------- c3 benchmarks
# Controller / agent are plain Python (stdlib only); notebooks use marimo.

c3 := "env PYTHONPATH=control python3 -m c3ctl"

# Run the unit tests (histogram, shm ring)
test: build
    ctest --test-dir build --output-on-failure

# Run a sweep; starts a local agent if none is listening (e.g. just sweep sweeps/local-2x2.toml)
sweep FILE *ARGS: build
    {{c3}} run {{FILE}} {{ARGS}}

# Run a node agent on this host (for multi-host sweeps)
agent PORT="7000" CPU="31": build
    {{c3}} agent --port {{PORT}} --cpu {{CPU}}

# Collect this machine's inventory into results/inventory
inventory: build
    {{c3}} inventory

# Save DIMM details once (needs root); the inventory reads this file afterwards
dimms:
    mkdir -p hosts
    sudo dmidecode -t memory > hosts/$(hostname).dmidecode.txt

# Memory hierarchy + shm write benchmarks (plan phases 1-2); QUICK=--quick for a short run
mem QUICK="": build
    {{c3}} mem {{QUICK}}

# Open the results notebook
notebook:
    marimo edit notebooks/results.py
