# Root CMake configuration for ai_librarian C++ acceleration modules.
# Phase 1 ships no C++ sources yet: this file only wires CTest so that
# `ctest` from the repo root is green (no tests => success) and the CI
# workflow can exercise the C++ toolchain end to end.
cmake_minimum_required(VERSION 3.24)
project(ai_librarian VERSION 0.1.0 LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)

option(AI_LIBRARIAN_BUILD_TESTS "Build C++ tests" ON)

if(AI_LIBRARIAN_BUILD_TESTS)
  enable_testing()
  add_subdirectory(cpp)
endif()
