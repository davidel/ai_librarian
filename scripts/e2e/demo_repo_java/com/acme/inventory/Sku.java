package com.acme.inventory;

import java.util.List;

/** Stock-keeping unit: an item plus its on-hand count. */
public class Sku {
  private final Item item;
  private final int onHand;

  public Sku(Item item, int onHand) {
    this.item = item;
    this.onHand = onHand;
  }

  /** The stocked item. */
  public Item item() {
    return item;
  }

  /** Units currently on hand. */
  public int onHand() {
    return onHand;
  }

  /** Value of the on-hand stock, in cents. */
  public long valueCents() {
    return item.cents() * onHand;
  }
}
