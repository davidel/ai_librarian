// The abstract telemetry contract every sink must satisfy.
#pragma once

#include <cstddef>
#include <string>

namespace netlab {

// Destination for byte-count events and failure reports.
class TelemetrySink {
 public:
  virtual ~TelemetrySink() = default;

  // Records that n bytes crossed the transport.
  virtual void on_bytes(size_t n) = 0;

  // Records a transport-level failure with its human-readable cause.
  virtual void on_error(const std::string& cause) = 0;
};

}  // namespace netlab
