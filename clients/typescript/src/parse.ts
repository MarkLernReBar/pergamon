import { PergamonResponseError } from "./errors.js";
import type { JsonValue } from "./types.js";

/** Safe narrowing for JSON objects (arrays and null are excluded). */
export function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

export function isJsonValue(value: unknown): value is JsonValue {
  if (value === null || typeof value === "string" || typeof value === "boolean") {
    return true;
  }
  if (typeof value === "number") {
    return Number.isFinite(value);
  }
  if (Array.isArray(value)) {
    return value.every(isJsonValue);
  }
  if (isRecord(value)) {
    return Object.values(value).every(isJsonValue);
  }
  return false;
}

export function objectAt(value: unknown, path: string): Record<string, unknown> {
  if (!isRecord(value)) {
    throw new PergamonResponseError(`Invalid response at ${path}: expected an object`);
  }
  return value;
}

export function listAt<T>(
  value: unknown,
  path: string,
  parse: (item: unknown, path: string) => T,
): T[] {
  if (!Array.isArray(value)) {
    throw new PergamonResponseError(`Invalid response at ${path}: expected an array`);
  }
  return value.map((item, index) => parse(item, `${path}[${index}]`));
}

export function mapAt<T>(
  value: unknown,
  path: string,
  parse: (item: unknown, path: string) => T,
): Record<string, T> {
  const object = objectAt(value, path);
  return Object.fromEntries(
    Object.entries(object).map(([key, item]) => [key, parse(item, `${path}.${key}`)]),
  );
}

export function stringAt(
  value: unknown,
  path: string,
  bounds: { min?: number; max?: number } = {},
): string {
  if (typeof value !== "string") {
    throw new PergamonResponseError(`Invalid response at ${path}: expected a string`);
  }
  const min = bounds.min ?? 0;
  const max = bounds.max ?? Number.POSITIVE_INFINITY;
  if (value.length < min || value.length > max) {
    throw new PergamonResponseError(
      `Invalid response at ${path}: expected a string of length ${min}..${max}`,
    );
  }
  return value;
}

export function intAt(
  value: unknown,
  path: string,
  bounds: { min?: number; max?: number } = {},
): number {
  if (typeof value !== "number" || !Number.isInteger(value)) {
    throw new PergamonResponseError(`Invalid response at ${path}: expected an integer`);
  }
  const min = bounds.min ?? Number.NEGATIVE_INFINITY;
  const max = bounds.max ?? Number.POSITIVE_INFINITY;
  if (value < min || value > max) {
    throw new PergamonResponseError(
      `Invalid response at ${path}: expected an integer in ${min}..${max}`,
    );
  }
  return value;
}

export function floatAt(
  value: unknown,
  path: string,
  bounds: { min?: number; max?: number } = {},
): number {
  if (typeof value !== "number" || !Number.isFinite(value)) {
    throw new PergamonResponseError(`Invalid response at ${path}: expected a number`);
  }
  const min = bounds.min ?? Number.NEGATIVE_INFINITY;
  const max = bounds.max ?? Number.POSITIVE_INFINITY;
  if (value < min || value > max) {
    throw new PergamonResponseError(
      `Invalid response at ${path}: expected a number in ${min}..${max}`,
    );
  }
  return value;
}

export function boolAt(value: unknown, path: string): boolean {
  if (typeof value !== "boolean") {
    throw new PergamonResponseError(`Invalid response at ${path}: expected a boolean`);
  }
  return value;
}

export function boolOrDefault(value: unknown, path: string, fallback: boolean): boolean {
  return value === undefined || value === null ? fallback : boolAt(value, path);
}

export function literalAt<T extends string>(
  value: unknown,
  path: string,
  allowed: readonly T[],
): T {
  if (typeof value === "string") {
    for (const candidate of allowed) {
      if (candidate === value) {
        return candidate;
      }
    }
  }
  throw new PergamonResponseError(
    `Invalid response at ${path}: expected one of ${allowed.join(", ")}`,
  );
}

export function maybeAt<T>(
  value: unknown,
  path: string,
  parse: (item: unknown, path: string) => T,
): T | undefined {
  return value === undefined || value === null ? undefined : parse(value, path);
}

export function jsonValueAt(value: unknown, path: string): JsonValue {
  if (value === null || typeof value === "string" || typeof value === "boolean") {
    return value;
  }
  if (typeof value === "number") {
    if (!Number.isFinite(value)) {
      throw new PergamonResponseError(`Invalid response at ${path}: expected a finite number`);
    }
    return value;
  }
  if (Array.isArray(value)) {
    return value.map((item, index) => jsonValueAt(item, `${path}[${index}]`));
  }
  if (isRecord(value)) {
    return mapAt(value, path, jsonValueAt);
  }
  throw new PergamonResponseError(`Invalid response at ${path}: expected a JSON value`);
}

export function parseJsonText(text: string, path: string): unknown {
  try {
    const parsed: unknown = JSON.parse(text);
    return parsed;
  } catch {
    throw new PergamonResponseError(`Invalid response at ${path}: body was not valid JSON`);
  }
}

/** Best-effort JSON parse for error bodies. Returns undefined when unreadable. */
export function tryParseJson(text: string): unknown {
  try {
    const parsed: unknown = JSON.parse(text);
    return parsed;
  } catch {
    return undefined;
  }
}
