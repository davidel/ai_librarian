import _ from "lodash";
import { readFileSync } from "node:fs";
import { formatGreeting } from "./lib/greet.js";
import { STATS } from "./lib/stats.js";

const KNOWN_DEBOUNCE_MS = 100;

/** Normalize a name before greeting (intra-module call anchor). */
function normalizeName(name) {
  return _.trim(name);
}

export function buildGreeting(name) {
  return formatGreeting(normalizeName(name), STATS.population);
}

export function loadConfig(path) {
  const raw = readFileSync(path, "utf8");
  return JSON.parse(raw);
}

export function debounceCall(fn) {
  return _.debounce(fn, KNOWN_DEBOUNCE_MS);
}
