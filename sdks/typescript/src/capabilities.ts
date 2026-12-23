import { readFileSync } from 'node:fs';

import { dataPath } from './data.js';
import { UsageError } from './errors.js';
import { DIMENSIONS } from './contracts.js';

export type CapabilityLevel =
  | 'unsupported'
  | 'provisional'
  | 'documented'
  | 'experimentally_verified';

export interface Capability {
  readonly provider: string;
  readonly api: string;
  readonly name: string;
  readonly kind: string;
  readonly protocol: string;
  readonly usage: CapabilityLevel;
  readonly streaming: CapabilityLevel;
  readonly dimensions: readonly string[];
  readonly pricing: CapabilityLevel;
  readonly upperBound: CapabilityLevel;
  readonly strictEligible: boolean;
  readonly evidence: readonly string[];
  readonly limitations: readonly string[];
  readonly verifiedOn: string;
  readonly sdk: string | null;
  readonly sdkIntegration: CapabilityLevel;
  readonly retry: CapabilityLevel;
  readonly baseUrl: string | null;
  readonly ignoredUsageCounters: readonly string[];
}

const PROTOCOLS = new Set([
  'openai/chat.completions',
  'openai/responses',
  'openai/embeddings',
  'anthropic/messages',
  'google/generate_content',
]);

let registryCache: Map<string, Capability> | null = null;

function level(value: unknown): CapabilityLevel {
  if (
    value === 'unsupported' ||
    value === 'provisional' ||
    value === 'documented' ||
    value === 'experimentally_verified'
  ) {
    return value;
  }
  throw new Error(`invalid capability level ${String(value)}`);
}

function loadRegistry(): Map<string, Capability> {
  if (registryCache !== null) return registryCache;
  const path = dataPath('provider_capabilities.json');
  const raw = JSON.parse(readFileSync(path, 'utf8')) as {
    capabilities: Array<Record<string, unknown>>;
  };
  const map = new Map<string, Capability>();
  for (const entry of raw.capabilities) {
    const provider = String(entry['provider']);
    const api = String(entry['api']);
    const protocol = typeof entry['protocol'] === 'string' ? entry['protocol'] : '';
    const protocolProvider = protocol || provider;
    if (!PROTOCOLS.has(`${protocolProvider}/${api}`)) {
      throw new Error(`${provider}/${api}: no adapter for protocol ${protocolProvider}`);
    }
    const dims = Array.isArray(entry['dimensions']) ? entry['dimensions'].map(String) : [];
    for (const dim of dims) {
      if (!DIMENSIONS.has(dim)) throw new Error(`unknown dimension ${dim}`);
    }
    const capability: Capability = {
      provider,
      api,
      name: String(entry['name'] ?? provider),
      kind: String(entry['kind'] ?? 'native'),
      protocol,
      usage: level(entry['usage']),
      streaming: level(entry['streaming']),
      dimensions: dims,
      pricing: level(entry['pricing']),
      upperBound: level(entry['upper_bound']),
      strictEligible: Boolean(entry['strict_eligible']),
      evidence: Array.isArray(entry['evidence']) ? entry['evidence'].map(String) : [],
      limitations: Array.isArray(entry['limitations']) ? entry['limitations'].map(String) : [],
      verifiedOn: String(entry['verified_on']),
      sdk: typeof entry['sdk'] === 'string' ? entry['sdk'] : null,
      sdkIntegration: level(entry['sdk_integration'] ?? 'unsupported'),
      retry: level(entry['retry'] ?? 'unsupported'),
      baseUrl: typeof entry['base_url'] === 'string' ? entry['base_url'] : null,
      ignoredUsageCounters: Array.isArray(entry['ignored_usage_counters'])
        ? entry['ignored_usage_counters'].map(String)
        : [],
    };
    map.set(`${provider}/${api}`, capability);
  }
  registryCache = map;
  return map;
}

export function builtinCapabilities(): Map<string, Capability> {
  return new Map(loadRegistry());
}

export function activeCapabilities(
  custom: ReadonlyMap<string, Capability>,
  provider: string,
  api: string,
): Capability | null {
  const key = `${provider}/${api}`;
  return custom.get(key) ?? loadRegistry().get(key) ?? null;
}

export function requireCapability(
  custom: ReadonlyMap<string, Capability>,
  provider: string,
  api: string,
): Capability {
  const found = activeCapabilities(custom, provider, api);
  if (found === null) {
    throw new UsageError(
      `${JSON.stringify(provider)}/${api} is not a registered provider endpoint; see the ` +
        'provider matrix or call register_provider()',
    );
  }
  return found;
}

export function capabilitiesForProvider(
  custom: ReadonlyMap<string, Capability>,
  provider: string,
): Capability[] {
  const result = new Map<string, Capability>();
  for (const [key, cap] of loadRegistry()) {
    if (cap.provider === provider) result.set(key, cap);
  }
  for (const [key, cap] of custom) {
    if (cap.provider === provider) result.set(key, cap);
  }
  return [...result.values()];
}

export function makeCustomCapability(params: {
  readonly provider: string;
  readonly api: string;
  readonly protocol: string;
  readonly name?: string;
  readonly baseUrl?: string | null;
  readonly selfHosted?: boolean;
  readonly ignoredUsageCounters?: readonly string[];
}): Capability {
  if (!PROTOCOLS.has(`${params.protocol}/${params.api}`)) {
    throw new UsageError(`no guarded binding for protocol ${params.protocol}/${params.api}`);
  }
  return {
    provider: params.provider,
    api: params.api,
    name: params.name ?? params.provider,
    kind: params.selfHosted ? 'self_hosted' : 'compatible',
    protocol: params.protocol,
    usage: 'provisional',
    streaming: 'provisional',
    dimensions: [...DIMENSIONS].filter(
      (dimension) => dimension.startsWith('input.') || dimension.startsWith('output.'),
    ),
    pricing: 'unsupported',
    upperBound: 'provisional',
    strictEligible: false,
    evidence: ['registered at runtime'],
    limitations: ['custom registration: no UsageGate verification'],
    verifiedOn: new Date().toISOString().slice(0, 10),
    sdk: params.protocol === 'openai' ? 'openai' : params.protocol === 'anthropic' ? 'anthropic' : 'google-genai',
    sdkIntegration: 'provisional',
    retry: 'provisional',
    baseUrl: params.baseUrl ?? null,
    ignoredUsageCounters: params.ignoredUsageCounters ?? [],
  };
}
