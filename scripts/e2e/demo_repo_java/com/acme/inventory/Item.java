package com.acme.inventory;

import java.util.List;

/**
 * A stocked item: id, display name, unit price in cents, tags.
 */
public record Item(String id, String name, long cents, List<String> tags) {
  /**
   * True when the item carries the given tag.
   *
   * @param tag the tag to look for
   * @return whether the tag is present
   */
  public boolean hasTag(String tag) {
    return tags.contains(tag);
  }
}
