// The truncation entry point used by every reporting surface.

#include "netlab/format.hpp"

#include <string_view>

namespace netlab {

// Cuts text to at most width characters, honoring the requested
// truncation style (hard cut or trailing ellipsis).
std::string truncate(std::string_view text, size_t width,
                     Truncation policy) {
  if (text.size() <= width) {
    return std::string(text);
  }
  const size_t keep = policy == Truncation::Ellipsis && width > 1 ? width - 1
                                                                  : width;
  return to_label(policy) + std::string(text.substr(0, keep));
}

}  // namespace netlab
