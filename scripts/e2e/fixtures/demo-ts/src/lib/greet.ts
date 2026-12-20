/**
 * Greeting formatting helpers (alias-imported via @app/lib/greet).
 */
export function formatGreeting(name: string, count: number): string {
  return `Hello ${name}, you are visitor #${count}`;
}

export function pad(label: string): string {
  return label.padEnd(10, ".");
}
