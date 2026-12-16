// Byte-counting primitives: package constants, the byte unit scale,
// and the concurrency ceiling used across the package.
#pragma once

#include <cstddef>

#define NETLAB_VERSION 1

namespace netlab {

// Recognized byte magnitudes for human-friendly reporting.
enum class ByteUnit {
  Byte,
  Kib,
  Mib,
  Gib,
};

// Highest number of concurrent fetch workers the package ever spawns.
inline constexpr std::size_t kMaxConcurrency = 64;

// Converts a raw byte rate into a per-second measurement for the
// telemetry pipeline.
class ByteRate {
 public:
  ByteRate() = default;

  // Rate for one measured interval, normalized to bytes per second.
  double per_second(double bytes, double seconds) const;

 private:
  double smoothing_ = 0.0;
};

}  // namespace netlab
