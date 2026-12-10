cmake_minimum_required(VERSION 3.20)
project(
  c3
  VERSION 0.1.0
  LANGUAGES C CXX)

set(CMAKE_CXX_STANDARD 20)
set(CMAKE_CXX_STANDARD_REQUIRED ON)

if(NOT CMAKE_BUILD_TYPE)
  set(CMAKE_BUILD_TYPE
      Release
      CACHE STRING "Build type" FORCE)
endif()

# Use LLVM's libc++ instead of GNU's libstdc++
add_compile_options($<$<COMPILE_LANGUAGE:CXX>:-stdlib=libc++>)
add_link_options(-stdlib=libc++)

# Export compile commands for LSP support by default
set(CMAKE_EXPORT_COMPILE_COMMANDS ON)

# Benchmarks are tuned for the machine they run on. C3_NATIVE=OFF builds a
# portable control binary (plan: -O3 with and without -march=native).
option(C3_NATIVE "Build with -march=native" ON)
set(C3_OPT_FLAGS -O3)
if(C3_NATIVE)
  list(APPEND C3_OPT_FLAGS -march=native)
endif()

# Git commit baked into binaries (refreshed at configure time).
execute_process(
  COMMAND git describe --always --dirty
  WORKING_DIRECTORY ${CMAKE_SOURCE_DIR}
  OUTPUT_VARIABLE C3_GIT_COMMIT
  OUTPUT_STRIP_TRAILING_WHITESPACE ERROR_QUIET)
if(NOT C3_GIT_COMMIT)
  set(C3_GIT_COMMIT unknown)
endif()
string(JOIN " " C3_FLAGS_STR ${C3_OPT_FLAGS})

# Aeron C client (from nixpkgs aeron-cpp). The C API is used, not the C++
# client library, because nixpkgs builds that with libstdc++.
find_path(AERON_INCLUDE_DIR aeron/aeronc.h REQUIRED)
find_library(AERON_C_LIB NAMES aeron REQUIRED)

add_library(c3_common INTERFACE)
target_include_directories(c3_common INTERFACE src ${AERON_INCLUDE_DIR}/aeron)
target_compile_options(c3_common INTERFACE ${C3_OPT_FLAGS})
target_compile_definitions(
  c3_common INTERFACE C3_GIT_COMMIT="${C3_GIT_COMMIT}"
                      C3_CXX_FLAGS="${C3_FLAGS_STR}")

add_executable(c3_worker src/worker/worker.cpp)
target_link_libraries(c3_worker PRIVATE c3_common ${AERON_C_LIB})

add_executable(c3_membench src/mem/membench.cpp)
target_link_libraries(c3_membench PRIVATE c3_common)

# Template sources kept from the project skeleton
add_library(app_lib STATIC src/app.cpp)
add_executable(main src/main.cpp)
target_link_libraries(main PRIVATE app_lib)

# Tests
enable_testing()
add_executable(test_main tests/test_main.cpp)
target_link_libraries(test_main PRIVATE app_lib)
add_test(NAME test_main COMMAND test_main)

add_executable(test_core tests/test_core.cpp)
target_link_libraries(test_core PRIVATE c3_common ${AERON_C_LIB})
add_test(NAME test_core COMMAND test_core)

install(TARGETS c3_worker c3_membench DESTINATION bin)
