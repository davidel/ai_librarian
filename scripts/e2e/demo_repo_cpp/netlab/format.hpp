// Text formatting with a switchable truncation policy.
#pragma once

#include <string>

namespace netlab {

// How a too-long string is cut: hard cut or trailing ellipsis.
enum class Truncation {
  Hard,
  Ellipsis,
};

// Renders a truncation policy as a short human label.
inline std::string to_label(Truncation policy) {
  return policy == Truncation::Ellipsis ? std::string("…") : std::string("");
}

}  // namespace netlab
