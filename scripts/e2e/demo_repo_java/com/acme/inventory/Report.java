package com.acme.inventory;

import java.util.List;

/** Report builder: shapes inventory rows into a printable report. */
public class Report {
  private final Inventory inventory;

  public Report(Inventory inventory) {
    this.inventory = inventory;
  }

  /** One line per SKU: id, name, on-hand count, value. */
  public String render(List<Sku> skus) {
    StringBuilder sb = new StringBuilder();
    for (Sku sku : skus) {
      Item item = sku.item();
      sb.append(item.id()).append('\t')
          .append(item.name()).append('\t')
          .append(sku.onHand()).append('\t')
          .append(sku.valueCents()).append('\n');
    }
    sb.append("total\t\t\t").append(inventory.totalCents());
    return sb.toString();
  }
}
