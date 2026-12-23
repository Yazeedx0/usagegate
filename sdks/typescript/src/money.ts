/**
 * Amounts in nano-USD (10^-9 USD).
 *
 * JavaScript `number` is never used for money: every amount is a `bigint`. Prices are applied by
 * the server, so this module only converts amounts that a person writes or reads.
 */

export const NANOS_PER_USD = 1_000_000_000n;
export const INT64_MIN = -(1n << 63n);
export const INT64_MAX = (1n << 63n) - 1n;
export const MAX_BOUND_NANO = 10n ** 18n;
export const MAX_BUDGET_LIMIT = 10n ** 18n;
export const NANO_DECIMAL_PLACES = 9;

export class MoneyError extends Error {
  override name = 'MoneyError';
}

export class MoneyOverflowError extends MoneyError {
  override name = 'MoneyOverflowError';
}

export class InvalidAmountError extends MoneyError {
  override name = 'InvalidAmountError';
}

export function assertInt64(nanos: bigint, label = 'nano-USD'): bigint {
  if (nanos < INT64_MIN || nanos > INT64_MAX) {
    throw new MoneyOverflowError(`${nanos.toString()} ${label} is outside the int64 range`);
  }
  return nanos;
}

export function sumNano(values: readonly bigint[]): bigint {
  let total = 0n;
  for (const value of values) {
    total += value;
    assertInt64(total);
  }
  return total;
}

/** `numerator / denominator` to the nearest integer, ties to even. `denominator` is positive. */
function roundHalfEven(numerator: bigint, denominator: bigint): bigint {
  const quotient = numerator / denominator; // truncated toward zero
  const remainder = numerator % denominator;
  const twice = (remainder < 0n ? -remainder : remainder) * 2n;
  if (twice < denominator || (twice === denominator && quotient % 2n === 0n)) return quotient;
  return numerator < 0n ? quotient - 1n : quotient + 1n;
}

export interface RoundedAmount {
  readonly rounded: bigint;
  /** False if the amount had more than nine decimals, so that it had to be rounded. */
  readonly lossless: boolean;
}

/** Nano-USD of a decimal amount in USD, such as `'0.05'`. More than nine decimals round half-even. */
export function nanoFromUsd(amount: string): RoundedAmount {
  const match = /^([+-]?)(?:(\d+)(?:\.(\d*))?|\.(\d+))(?:[eE]([+-]?\d+))?$/.exec(String(amount).trim());
  const exponent = Number(match?.[5] ?? '0');
  if (typeof amount !== 'string' || match === null || Math.abs(exponent) > 10_000) {
    throw new InvalidAmountError(`not a decimal amount: ${String(amount)}`);
  }
  const fraction = match[3] ?? match[4] ?? '';
  const digits = BigInt((match[2] ?? '') + fraction) * (match[1] === '-' ? -1n : 1n);
  const excess = fraction.length - exponent - NANO_DECIMAL_PLACES;
  if (excess <= 0) return { rounded: assertInt64(digits * 10n ** BigInt(-excess)), lossless: true };
  const scale = 10n ** BigInt(excess);
  return { rounded: assertInt64(roundHalfEven(digits, scale)), lossless: digits % scale === 0n };
}

/** For people to read. Never parse or store it. */
export function formatUsd(amount: bigint, places = 2): string {
  if (!Number.isInteger(places) || places < 0 || places > NANO_DECIMAL_PLACES) {
    throw new RangeError(`places must be between 0 and ${NANO_DECIMAL_PLACES}`);
  }
  const shown = roundHalfEven(amount, 10n ** BigInt(NANO_DECIMAL_PLACES - places));
  const digits = (shown < 0n ? -shown : shown).toString().padStart(places + 1, '0');
  const whole = digits.slice(0, digits.length - places);
  const sign = shown < 0n ? '-' : '';
  return places === 0 ? `${sign}$${whole}` : `${sign}$${whole}.${digits.slice(-places)}`;
}

/**
 * Lossless conversion of a JSON monetary value into bigint.
 *
 * Accepts bigint, decimal integer strings, and safe-integer numbers. An unsafe JavaScript
 * number is rejected instead of silently rounded: callers must decode the JSON with the
 * lossless parser in `json.ts`.
 */
export function toBigIntLossless(value: unknown, field = 'value'): bigint {
  if (typeof value === 'bigint') {
    return value;
  }
  if (typeof value === 'string') {
    if (!/^-?\d+$/.test(value.trim())) {
      throw new InvalidAmountError(`${field} is not a decimal integer string`);
    }
    return BigInt(value.trim());
  }
  if (typeof value === 'number') {
    if (!Number.isSafeInteger(value)) {
      throw new InvalidAmountError(
        `${field} cannot be decoded without precision loss from a JavaScript number; ` +
          'use the lossless JSON parser or a decimal string',
      );
    }
    return BigInt(value);
  }
  throw new InvalidAmountError(`${field} must be an integer or decimal integer string`);
}

/** BigInt-aware JSON serialization: integer values become exact JSON numeric tokens. */
export function stringifyJsonLossless(value: unknown, space?: number): string {
  const indent = space && space > 0 ? ' '.repeat(space) : '';
  const nextIndent = (depth: number): string => (indent ? '\n' + indent.repeat(depth) : '');
  const colon = indent ? ': ' : ':';
  const encode = (input: unknown, depth: number): string => {
    if (input === null) {
      return 'null';
    }
    if (typeof input === 'bigint') {
      return input.toString();
    }
    if (typeof input === 'number') {
      if (!Number.isFinite(input)) {
        throw new TypeError('cannot serialize a non-finite number');
      }
      return JSON.stringify(input);
    }
    if (typeof input === 'string' || typeof input === 'boolean') {
      return JSON.stringify(input);
    }
    if (Array.isArray(input)) {
      if (input.length === 0) {
        return '[]';
      }
      const items = input.map((item) => `${nextIndent(depth + 1)}${encode(item, depth + 1)}`);
      return `[${items.join(',')}${nextIndent(depth)}]`;
    }
    if (typeof input === 'object') {
      const record = input as Record<string, unknown>;
      const keys = Object.keys(record).filter((key) => record[key] !== undefined);
      if (keys.length === 0) {
        return '{}';
      }
      const entries = keys.map(
        (key) =>
          `${nextIndent(depth + 1)}${JSON.stringify(key)}${colon}${encode(record[key], depth + 1)}`,
      );
      return `{${entries.join(',')}${nextIndent(depth)}}`;
    }
    throw new TypeError(`cannot serialize value of type ${typeof input}`);
  };
  return encode(value, 0);
}
