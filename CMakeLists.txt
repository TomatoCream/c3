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

# uWebSockets (header-only) + uSockets (C), for the "uws" medium. Sources come
# from flake inputs (UWS_SRC / USOCKETS_SRC); no TLS, no compression.
set(UWS_SRC "$ENV{UWS_SRC}" CACHE PATH "uWebSockets source tree")
set(USOCKETS_SRC "$ENV{USOCKETS_SRC}" CACHE PATH "uSockets source tree")
if(NOT EXISTS "${UWS_SRC}/src/App.h" OR NOT EXISTS "${USOCKETS_SRC}/src/libusockets.h")
  message(FATAL_ERROR "set UWS_SRC and USOCKETS_SRC (the nix dev shell does)")
endif()
file(GLOB USOCKETS_C ${USOCKETS_SRC}/src/*.c ${USOCKETS_SRC}/src/eventing/epoll_kqueue.c)
add_library(usockets STATIC ${USOCKETS_C} src/media/us_pump.c)
target_include_directories(usockets PUBLIC ${USOCKETS_SRC}/src)
target_compile_definitions(usockets PUBLIC LIBUS_NO_SSL)
target_compile_options(usockets PRIVATE -O3 -w)
add_library(uws INTERFACE)
target_include_directories(uws SYSTEM INTERFACE ${UWS_SRC}/src)
target_compile_definitions(uws INTERFACE UWS_NO_ZLIB)
target_link_libraries(uws INTERFACE usockets)

add_executable(c3_worker src/worker/worker.cpp)
target_link_libraries(c3_worker PRIVATE c3_common ${AERON_C_LIB} uws)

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

# Controller (Python, stdlib unittest): placement, sweep expansion
find_package(Python3 COMPONENTS Interpreter REQUIRED)
add_test(NAME py_control
         COMMAND ${Python3_EXECUTABLE} -m unittest discover -s control/tests -t control/tests
         WORKING_DIRECTORY ${CMAKE_SOURCE_DIR})
set_tests_properties(py_control PROPERTIES
         ENVIRONMENT "PYTHONPATH=${CMAKE_SOURCE_DIR}/control:${CMAKE_SOURCE_DIR}/control/tests")

install(TARGETS c3_worker c3_membench DESTINATION bin)
