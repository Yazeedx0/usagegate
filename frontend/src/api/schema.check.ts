// Compile-time conformance between hand-written wire types and the generated OpenAPI schema.
//
// The generated file types every integer as `number`; money is written as `bigint` here so that
// values above 2^53 stay exact. `Wire<T>` therefore widens bigint to number before comparing.
// For each pair the property names and their required/optional status must be identical, so a
// field added to the server contract breaks `npm run typecheck` until the console handles it.
// This file has no runtime output and is excluded from the bundle by tree shaking.
import type { components } from "./schema.gen";
import type * as T from "./types";

type S = components["schemas"];
type Wire<X> = X extends bigint ? number : X extends (infer U)[] ? Wire<U>[] : X extends object ? { [K in keyof X]: Wire<X[K]> } : X;
type Required_<X> = { [K in keyof X as Record<never, never> extends Pick<X, K> ? never : K]: true };
/** Drops the index signature that `additionalProperties: true` adds, keeping the named fields. */
type Known<G> = { [K in keyof G as string extends K ? never : number extends K ? never : symbol extends K ? never : K]: G[K] };
type Equal<A, B> = (<G>() => G extends A ? 1 : 2) extends (<G>() => G extends B ? 1 : 2) ? true : false;

/**
 * For commands: `Mine` has exactly the fields of `Gen`, and sends every field the server requires.
 * Fields the server defaults may be required locally: the console always sends them.
 */
type SameShape<Mine, Gen> =
  Equal<keyof Wire<Mine>, keyof Gen> extends true
    ? Exclude<keyof Required_<Gen>, keyof Required_<Wire<Mine>>> extends never
      ? true
      : { error: "server requires fields the console may omit"; fields: Exclude<keyof Required_<Gen>, keyof Required_<Wire<Mine>>> }
    : { error: "fields differ"; extra: Exclude<keyof Wire<Mine>, keyof Gen>; missing: Exclude<keyof Gen, keyof Wire<Mine>> };

/** For responses: every named generated field exists locally. Extra local fields (projection columns) are allowed. */
type CoversAll<Mine, Gen> = Exclude<keyof Known<Gen>, keyof Mine> extends never ? true : { error: "generated fields missing locally"; missing: Exclude<keyof Known<Gen>, keyof Mine> };

type Assert<X extends true> = X;

// Commands the console sends.
export type Checks = [
  Assert<SameShape<T.BudgetCreate, S["Create"]>>,
  Assert<SameShape<T.BudgetUpdate, S["Budget"]>>,
  Assert<SameShape<T.PolicyInput, S["Policy"]>>,
  Assert<SameShape<T.FailurePolicyInput, S["NodePolicy"]>>,
  Assert<SameShape<T.LeaseTermsInput, S["LeaseTerms"]>>,
  Assert<SameShape<T.WindowInput, S["Window"]>>,
  Assert<SameShape<T.PlanInput, S["Plan"]>>,
  Assert<SameShape<T.CustomerInput, S["CustomerChange"]>>,
  Assert<SameShape<T.CustomerSeedInput, S["CustomerSeed"]>>,
  Assert<SameShape<T.BulkCustomersInput, S["BulkCustomers"]>>,
  Assert<SameShape<T.AccountInput, S["Account"]>>,
  Assert<SameShape<T.CredentialInput, S["Credential"]>>,
  Assert<SameShape<T.EstimateInput, S["Estimate-Input"]>>,
  Assert<SameShape<T.RedriveInput, S["Redrive"]>>,
  Assert<SameShape<T.ChannelInput, S["Channel"]>>,
  Assert<SameShape<T.WriteOffInput, S["WriteOff"]>>,
  Assert<SameShape<T.RecoveryInput, S["Recovery"]>>,
  // Responses: every generated field must exist in the local type.
  Assert<CoversAll<T.Capabilities, S["Capabilities"]>>,
  Assert<CoversAll<T.ProviderCapability, S["Capability"]>>,
  Assert<CoversAll<T.Totals, S["Totals"]>>,
  Assert<CoversAll<T.CapacityRow, S["Capacity"]>>,
  Assert<CoversAll<T.RequestDetail, S["Detail"]>>,
  Assert<CoversAll<T.SavedView, S["SavedView"]>>,
  Assert<CoversAll<T.FailureRuleRow, S["FailureRule"]>>,
];
