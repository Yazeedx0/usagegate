import { AsyncLocalStorage } from 'node:async_hooks';

import { UsageError } from './errors.js';
import { MAX_TAG_LENGTH } from './contracts.js';

export interface GuardContext {
  readonly reservationId: string;
  readonly attemptNo: number;
  readonly provider: string;
  readonly api: string;
}

const guardedStorage = new AsyncLocalStorage<GuardContext>();
const customerStorage = new AsyncLocalStorage<string>();
const externalMeteringStorage = new AsyncLocalStorage<boolean>();

export function runWithGuardedContext<T>(context: GuardContext, fn: () => T): T {
  return guardedStorage.run(context, fn);
}

export function currentGuardContext(): GuardContext | undefined {
  return guardedStorage.getStore();
}

export function isUsageGateGuarded(): boolean {
  return guardedStorage.getStore() !== undefined;
}

export function validateCustomerId(customer: string): string {
  if (typeof customer !== 'string' || customer.length === 0 || customer.length > MAX_TAG_LENGTH) {
    throw new UsageError('customer must be a non-empty identifier of at most 128 characters');
  }
  return customer;
}

/**
 * Run a callback with a trusted customer identity bound to the current async context.
 * Concurrent requests keep independent stores, so identity never leaks across awaits.
 */
export function withCustomer<T>(customer: string, fn: () => T): T {
  return customerStorage.run(validateCustomerId(customer), fn);
}

export function currentCustomer(): string | undefined {
  return customerStorage.getStore();
}

export async function withCustomerAsync<T>(customer: string, fn: () => Promise<T>): Promise<T> {
  return withCustomer(customer, fn);
}

/** Mark a region where an outer integration (e.g. Vercel AI SDK) accounts for provider calls. */
export function runWithExternalMetering<T>(fn: () => T): T {
  return externalMeteringStorage.run(true, fn);
}

export function isExternallyMetered(): boolean {
  return externalMeteringStorage.getStore() === true;
}
