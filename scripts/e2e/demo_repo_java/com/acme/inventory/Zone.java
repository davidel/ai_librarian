package com.acme.inventory;

/** Warehouse zones known to the inventory. */
public enum Zone {
  NORTH,
  SOUTH,
  EAST,
  WEST;

  /** Whether this zone is climate-controlled. */
  public boolean climateControlled() {
    return this == NORTH || this == SOUTH;
  }
}
