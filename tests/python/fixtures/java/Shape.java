package com.acme.demo;

import java.util.List;

/**
 * Geometric shape hierarchy: one interface, one record, one enum.
 */
public interface Shape {
  double area();

  /**
   * Perimeter of the shape.
   */
  double perimeter();
}
