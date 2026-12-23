import OpenAI from 'openai';
import {
  AdmissionRejected,
  BudgetExceeded,
  EnforcementUnavailable,
  UsageGateClient,
  SpoolUnavailable,
  UnboundedRequest,
} from 'usagegate-sdk';
import { openai } from 'usagegate-sdk/openai';

const ug = new UsageGateClient({
  serverUrl: process.env.USAGEGATE_URL!,
  apiKey: process.env.USAGEGATE_API_KEY!,
  spoolDir: process.env.USAGEGATE_SPOOL_DIR ?? '/var/lib/usagegate/spool',
});
const provider = new OpenAI({ apiKey: process.env.OPENAI_API_KEY });

try {
  await openai(ug).chat(provider, {
    model: 'gpt-4o-mini',
    messages: [{ role: 'user', content: 'hello' }],
    max_tokens: 64,
  });
} catch (error) {
  if (error instanceof BudgetExceeded) {
    // Nothing was dispatched. Surface node/reason to operators; do not retry blindly.
    console.error('budget denied at', error.node, error.reason, error.requestedNano);
  } else if (error instanceof UnboundedRequest) {
    console.error('cannot bound request:', error.reasons);
  } else if (error instanceof EnforcementUnavailable) {
    // Fail-closed: admission API unavailable or its outcome unknown.
    console.error('enforcement unavailable:', error.policy, error.detail);
  } else if (error instanceof SpoolUnavailable) {
    console.error('durable spool unavailable; refusing to dispatch:', error.message);
  } else if (error instanceof AdmissionRejected) {
    console.error('admission rejected:', error.status, error.errorCode, error.serverMessage);
  } else {
    // Provider SDK exceptions propagate unchanged from the final attempt.
    throw error;
  }
}
await ug.close();
