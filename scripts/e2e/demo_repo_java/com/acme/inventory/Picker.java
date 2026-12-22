package com.acme.inventory;

/** Picking contract: where items are stored and how they are found. */
public interface Picker {
  /** Zone this picker works in. */
  Zone zone();

  /** Units available for the given item id, or 0 when unknown. */
  int available(String itemId);
}
