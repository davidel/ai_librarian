// Retry machinery: a policy template factory and the bounded queue
// that decides what gets admitted for another attempt.
#pragma once

namespace netlab {

// Builds a retry policy of the configured kind without instantiating
// the transport itself.
template <typename PolicyT>
PolicyT make_policy() {
  return PolicyT{};
}

// Admission gate for retried work: bounded so a poisoned endpoint
// cannot flood the queue.
class RetryQueue {
 public:
  explicit RetryQueue(int capacity);

  // Admits n units, capped by the remaining queue capacity.
  int admit(int n);

 private:
  int capacity_;
};

}  // namespace netlab
