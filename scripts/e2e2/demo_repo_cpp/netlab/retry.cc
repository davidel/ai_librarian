// Bodies for the admission gate.

#include "netlab/retry.hpp"

namespace netlab {

RetryQueue::RetryQueue(int capacity) : capacity_(capacity) {}

int RetryQueue::admit(int n) {
  if (n <= 0) {
    return 0;
  }
  const int granted = n < capacity_ ? n : capacity_;
  capacity_ -= granted;
  return granted;
}

}  // namespace netlab
