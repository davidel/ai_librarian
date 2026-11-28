// Smoke test wiring CTest/GoogleTest for Phase 1 (no acceleration modules yet).
#include <gtest/gtest.h>

namespace {

TEST(Phase1, ToolchainSmoke) {
  EXPECT_EQ(2 + 2, 4);
}

}  // namespace
