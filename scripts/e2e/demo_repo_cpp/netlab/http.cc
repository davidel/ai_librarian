// Out-of-line bodies for the HttpClient transport.

#include "netlab/http.hpp"

#include <utility>

namespace netlab {

Response HttpClient::post(std::string_view path, const std::string& payload) {
  const std::string wire = serialize(payload);
  const int delay = this->retry_backoff(attempts_);
  attempts_ = netlab::clamp_rate(attempts_ + 1);
  failed_ = wire.empty() || delay < 0;
  Response reply;
  reply.status = failed_ ? 503 : 200;
  reply.body = path.empty() ? wire : std::string(path);
  return reply;
}

std::string HttpClient::serialize(const std::string& payload) {
  return payload.empty() ? std::string("{}") : payload;
}

int HttpClient::retry_backoff(int attempt) const {
  return attempt <= 0 ? 1 : 2 * attempt;
}

}  // namespace netlab
