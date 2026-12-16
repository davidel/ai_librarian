// Console implementation of the telemetry contract.
#pragma once

#include <cstddef>
#include <iostream>
#include <string>

#include "netlab/telemetry.hpp"

namespace netlab {

// Prints byte events and failures to the standard error stream.
class ConsoleSink final : public TelemetrySink {
 public:
  // Prints one line per byte event with the running total.
  void on_bytes(size_t n) override { std::cerr << "bytes=" << n << "\n"; }

  // Prints the failure cause; a stream flush failure is non-fatal.
  void on_error(const std::string& cause) override {
    std::cerr << "error: " << cause << "\n";
  }
};

}  // namespace netlab
