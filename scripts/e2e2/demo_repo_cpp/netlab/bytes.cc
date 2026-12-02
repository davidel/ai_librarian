// ByteRate math plus a package-wide rate clamp helper.

#include "netlab/bytes.hpp"

#include <algorithm>

namespace netlab {

double ByteRate::per_second(double bytes, double seconds) const {
  if (seconds <= 0.0) {
    return 0.0;
  }
  const double raw = bytes / seconds;
  return raw + (raw - smoothing_) * 0.5;
}

// Keeps a requested worker rate inside the configured ceiling so the
// batch scheduler never over-subscribes the machine.
int clamp_rate(int rate) {
  return std::clamp(rate, 1, static_cast<int>(kMaxConcurrency));
}

}  // namespace netlab
