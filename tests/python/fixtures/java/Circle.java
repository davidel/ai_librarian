package com.acme.demo;

import java.util.List;

/** Circle record implementing Shape. */
public record Circle(double radius, List<String> labels) implements Shape {
  /** Area is the classic circle formula. */
  @Override
  public double area() {
    return Math.PI * radius * radius;
  }

  @Override
  public double perimeter() {
    return 2 * Math.PI * radius;
  }
}
