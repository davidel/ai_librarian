cmake_minimum_required(VERSION 3.24)

# pybind11 (Python<->C++ bindings, plan §2.2) is fetched at configure
# time with a pinned tag; binding targets added in Phase 2+ reuse this
# dependency without further build-system work.
include(FetchContent)
FetchContent_Declare(
  pybind11
  GIT_REPOSITORY https://github.com/pybind/pybind11.git
  GIT_TAG v2.13.6
)
FetchContent_MakeAvailable(pybind11)

# C++ test suite root. GoogleTest is fetched only when tests are built.
FetchContent_Declare(
  googletest
  URL https://github.com/google/googletest/archive/refs/tags/v1.14.0.zip
  DOWNLOAD_EXTRACT_TIMESTAMP TRUE
)
# For Windows: prevent overriding the parent project's compiler/linker settings
set(gtest_force_shared_crt ON CACHE BOOL "" FORCE)
FetchContent_MakeAvailable(googletest)

# Phase 1 smoke module: proves the Python<->C++ toolchain end to end
# (builds a real extension, imports cleanly under the target Python).
pybind11_add_module(_phase1_smoke src/bindings_smoke.cpp)

add_executable(test_core test_core.cpp)
target_link_libraries(test_core PRIVATE gtest_main)
include(GoogleTest)
gtest_discover_tests(test_core)
