// Minimal HTTP client surface: the response payload and the client
// that produces it.
#pragma once

#include <string>
#include <string_view>

namespace netlab {

// Wire response reduced to the fields the librarian actually stores.
struct Response {
  int status = 0;
  std::string body;
};

// Synchronous JSON-over-HTTP client with retry-aware transport.
class HttpClient {
 public:
  // Health probe: true once the transport has been initialized and no
  // hard failure was recorded.
  inline bool healthy() const { return !failed_; }

  // Sends a JSON payload to the endpoint path and decodes the reply.
  Response post(std::string_view path, const std::string& payload);

 private:
  // Encodes the payload map into the wire form the server expects.
  static std::string serialize(const std::string& payload);

  // Exponential delay before the next transport attempt.
  int retry_backoff(int attempt) const;

  std::string base_url_ = "http://localhost:0";
  bool failed_ = false;
  int attempts_ = 0;
};

}  // namespace netlab
