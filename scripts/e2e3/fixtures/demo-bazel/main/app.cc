#include "main/greet.h"

#include <cstdlib>

int main() {
  if (greet() == 42) {
    return EXIT_SUCCESS;
  }
  return EXIT_FAILURE;
}
