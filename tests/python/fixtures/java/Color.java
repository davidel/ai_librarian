package com.acme.demo;

/** Color enum exercising the enum->class mapping. */
public enum Color {
  RED,
  GREEN,
  BLUE;

  /** Is this a warm color? */
  public boolean isWarm() {
    return this == RED || this == GREEN;
  }
}
