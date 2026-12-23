/**
 * Lossless JSON decoding.
 *
 * The UsageGate wire format stores monetary integers as JSON numbers (for compatibility
 * with existing clients) and certain summary APIs as decimal strings. `JSON.parse` silently
 * rounds integers above 2^53-1, which is inside the valid nano-USD range ($9.22e18). This
 * parser preserves every integer token in `bigint` when it is not a safe integer; consumers
 * then convert monetary fields with `toBigIntLossless`. Safe integers remain `number` so
 * ordinary JSON payloads keep their idiomatic shape.
 */

export class JsonDecodeError extends Error {
  override name = 'JsonDecodeError';
}

export interface LosslessParseOptions {
  /** Preserve every integer token as bigint, even safe ones. Default: false. */
  readonly allIntegersAsBigInt?: boolean;
}

export function parseJsonLossless(text: string, options: LosslessParseOptions = {}): unknown {
  let index = 0;
  const length = text.length;

  const fail = (message: string): never => {
    throw new JsonDecodeError(`${message} at offset ${index}`);
  };

  const skipWhitespace = (): void => {
    while (index < length) {
      const ch = text.charCodeAt(index);
      if (ch === 0x20 || ch === 0x0a || ch === 0x0d || ch === 0x09) {
        index += 1;
      } else {
        break;
      }
    }
  };

  const parseString = (): string => {
    if (text[index] !== '"') {
      fail('expected string');
    }
    const start = index;
    index += 1;
    let escaped = false;
    while (index < length) {
      const ch = text[index];
      if (escaped) {
        escaped = false;
        index += 1;
        continue;
      }
      if (ch === '\\') {
        escaped = true;
        index += 1;
        continue;
      }
      if (ch === '"') {
        index += 1;
        try {
          return JSON.parse(text.slice(start, index)) as string;
        } catch {
          return fail('invalid string escape');
        }
      }
      index += 1;
    }
    return fail('unterminated string');
  };

  const parseNumber = (): number | bigint => {
    const start = index;
    if (text[index] === '-') {
      index += 1;
    }
    if (text[index] === '0') {
      index += 1;
    } else if (text[index] !== undefined && text[index]! >= '1' && text[index]! <= '9') {
      while (index < length && text[index]! >= '0' && text[index]! <= '9') {
        index += 1;
      }
    } else {
      fail('invalid number');
    }
    let integral = true;
    if (text[index] === '.') {
      integral = false;
      index += 1;
      while (index < length && text[index]! >= '0' && text[index]! <= '9') {
        index += 1;
      }
    }
    if (text[index] === 'e' || text[index] === 'E') {
      integral = false;
      index += 1;
      if (text[index] === '+' || text[index] === '-') {
        index += 1;
      }
      while (index < length && text[index]! >= '0' && text[index]! <= '9') {
        index += 1;
      }
    }
    const token = text.slice(start, index);
    if (integral) {
      const asBig = BigInt(token);
      if (options.allIntegersAsBigInt === true) {
        return asBig;
      }
      if (asBig >= BigInt(Number.MIN_SAFE_INTEGER) && asBig <= BigInt(Number.MAX_SAFE_INTEGER)) {
        return Number(asBig);
      }
      return asBig;
    }
    const value = Number(token);
    if (!Number.isFinite(value)) {
      fail('non-finite number');
    }
    return value;
  };

  const parseValue = (depth: number): unknown => {
    if (depth > 256) {
      fail('JSON nesting too deep');
    }
    skipWhitespace();
    const ch = text[index];
    if (ch === '"') {
      return parseString();
    }
    if (ch === '{') {
      index += 1;
      const result: Record<string, unknown> = {};
      skipWhitespace();
      if (text[index] === '}') {
        index += 1;
        return result;
      }
      for (;;) {
        skipWhitespace();
        const key = parseString();
        if (Object.prototype.hasOwnProperty.call(result, key)) {
          fail(`duplicate key ${JSON.stringify(key)}`);
        }
        skipWhitespace();
        if (text[index] !== ':') {
          fail('expected colon');
        }
        index += 1;
        result[key] = parseValue(depth + 1);
        skipWhitespace();
        if (text[index] === ',') {
          index += 1;
          continue;
        }
        if (text[index] === '}') {
          index += 1;
          return result;
        }
        fail('expected comma or closing brace');
      }
    }
    if (ch === '[') {
      index += 1;
      const result: unknown[] = [];
      skipWhitespace();
      if (text[index] === ']') {
        index += 1;
        return result;
      }
      for (;;) {
        result.push(parseValue(depth + 1));
        skipWhitespace();
        if (text[index] === ',') {
          index += 1;
          continue;
        }
        if (text[index] === ']') {
          index += 1;
          return result;
        }
        fail('expected comma or closing bracket');
      }
    }
    if (text.startsWith('true', index)) {
      index += 4;
      return true;
    }
    if (text.startsWith('false', index)) {
      index += 5;
      return false;
    }
    if (text.startsWith('null', index)) {
      index += 4;
      return null;
    }
    if (ch === '-' || (ch !== undefined && ch >= '0' && ch <= '9')) {
      return parseNumber();
    }
    return fail('unexpected token');
  };

  const value = parseValue(0);
  skipWhitespace();
  if (index !== length) {
    fail('trailing data');
  }
  return value;
}

export function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

export function requireRecord(value: unknown, label: string): Record<string, unknown> {
  if (!isRecord(value)) {
    throw new JsonDecodeError(`${label} must be a JSON object`);
  }
  return value;
}

export function requireString(value: unknown, label: string): string {
  if (typeof value !== 'string') {
    throw new JsonDecodeError(`${label} must be a string`);
  }
  return value;
}

export function optionalString(value: unknown, label: string): string | null {
  if (value === null || value === undefined) {
    return null;
  }
  if (typeof value !== 'string') {
    throw new JsonDecodeError(`${label} must be a string or null`);
  }
  return value;
}

/** Plain JSON of an object of a provider SDK, which may be a class instance. */
export function plainValue(value: unknown, depth = 0): unknown {
  if (depth > 128) throw new JsonDecodeError('nesting too deep');
  if (value === null || typeof value !== 'object' || ArrayBuffer.isView(value)) return value;
  if (Array.isArray(value)) return value.map((item) => plainValue(item, depth + 1));
  const { toJSON } = value as { toJSON?: unknown };
  if (typeof toJSON === 'function') {
    const json: unknown = (toJSON as () => unknown).call(value);
    if (json !== value) return plainValue(json, depth + 1);
  }
  return Object.fromEntries(
    Object.entries(value)
      .filter(([, item]) => item !== undefined)
      .map(([key, item]) => [key, plainValue(item, depth + 1)]),
  );
}
