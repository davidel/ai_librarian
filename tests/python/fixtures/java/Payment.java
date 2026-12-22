package com.acme.demo;

import java.util.ArrayList;
import java.util.List;

/**
 * A payment record with a small query surface.
 */
public record Payment(String id, long cents, List<String> tags) {
  /**
   * Look up the first tag starting with the given prefix.
   *
   * @param prefix the prefix to search for
   * @return the matching tag, or null
   */
  public String firstTag(String prefix) {
    for (String tag : tags) {
      if (tag.startsWith(prefix)) {
        return tag;
      }
    }
    return null;
  }

  /**
   * All tags as a fresh list.
   */
  public List<String> allTags() {
    return new ArrayList<>(tags);
  }
}
