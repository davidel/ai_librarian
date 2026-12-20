/**
 * Greeting formatting helpers.
 */
export function formatGreeting(name, count) {
  return `Hello ${name}, you are visitor #${count}`;
}

function pad(label) {
  return label.padEnd(10, ".");
}

export { pad };
