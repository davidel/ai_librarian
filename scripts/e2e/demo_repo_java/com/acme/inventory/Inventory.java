package com.acme.inventory;

import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.Optional;

/** In-memory inventory: register items, query by tag, price totals. */
public class Inventory {
  private final Map<String, Item> byId = new HashMap<>();

  /** Register an item, replacing any prior entry with the same id. */
  public Item register(Item item) {
    byId.put(item.id(), item);
    return item;
  }

  /** Look up one item by id. */
  public Optional<Item> get(String id) {
    return Optional.ofNullable(byId.get(id));
  }

  /** All items carrying a tag, in id order. */
  public List<Item> byTag(String tag) {
    List<Item> out = new ArrayList<>();
    for (Item item : byId.values()) {
      if (item.hasTag(tag)) {
        out.add(item);
      }
    }
    out.sort((a, b) -> a.id().compareTo(b.id()));
    return out;
  }

  /** Total cents across all items, in id order. */
  public long totalCents() {
    long total = 0;
    for (Item item : byId.values()) {
      total += item.cents();
    }
    return total;
  }
}
