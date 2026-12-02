// Umbrella header: local includes plus a using-declaration re-export.
// Declaring truncate here lets callers use it unqualified after
// including only the umbrella.
#pragma once

#include "netlab/console_sink.hpp"
#include "netlab/format.hpp"
#include "netlab/bytes.hpp"
#include "netlab/http.hpp"
#include "netlab/retry.hpp"
#include "netlab/telemetry.hpp"

namespace netlab {

// Re-export the string truncation entry point for umbrella users.
using netlab::truncate;

}  // namespace netlab
