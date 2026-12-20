import _ from "lodash";
import { readFileSync } from "node:fs";
import { formatGreeting } from "@app/lib/greet";
import { STATS } from "./lib/stats";

/** Shape of one stats record (interface coverage). */
export interface StatsRecord {
  population: number;
  label: string;
}

/** Rendering knobs (enum coverage). */
export enum Mode {
  Compact,
  Verbose = 5,
}

const KNOWN_DEBOUNCE_MS = 100;

/** Normalize a name before greeting (intra-module call anchor). */
function normalizeName(name: string): string {
  return _.trim(name);
}

export function buildGreeting(name: string): string {
  return formatGreeting(normalizeName(name), STATS.population);
}

export function loadConfig(path: string): StatsRecord {
  const raw = readFileSync(path, "utf8");
  return JSON.parse(raw) as StatsRecord;
}

export function debounceCall(fn: () => void): () => void {
  return _.debounce(fn, KNOWN_DEBOUNCE_MS);
}

export function modeLabel(mode: Mode): string {
  return mode === Mode.Verbose ? "verbose" : "compact";
}
