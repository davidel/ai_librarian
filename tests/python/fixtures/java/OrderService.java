package com.acme.demo;

import java.util.HashMap;
import java.util.Map;
import java.util.Optional;

/** Service holding payments by id, exposing lookup helpers. */
public class OrderService {
  private final Map<String, Payment> byId = new HashMap<>();

  /** Register a new payment. */
  public Payment register(String id, long cents) {
    Payment p = new Payment(id, cents, List.of("card", "usd"));
    byId.put(id, p);
    return p;
  }

  /** Find the first tag matching a prefix for the given payment id. */
  public Optional<String> firstTagFor(String id, String prefix) {
    Payment p = byId.get(id);
    if (p == null) {
      return Optional.empty();
    }
    String tag = p.firstTag(prefix);
    return Optional.ofNullable(tag);
  }

  /** Total cents across all known payments. */
  public long totalCents() {
    long total = 0;
    for (Payment p : byId.values()) {
      total += p.cents();
    }
    return total;
  }
}
