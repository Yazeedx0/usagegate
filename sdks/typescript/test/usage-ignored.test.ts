import { describe, expect, it } from 'vitest';

import { usageReporter } from '../src/index.js';

describe('ignored counters of a capability', () => {
  it('travel with the report, which the server interprets', () => {
    const usage = { prompt_tokens: 10, completion_tokens: 5, cost: { total_cost: 0.5 } };
    const reporter = usageReporter('openai', 'chat.completions', { provider: 'x', ignored: ['cost'] });
    const report = reporter.respond({ model: 'm', usage });
    expect(report).toMatchObject({ provider: 'x', protocol: 'openai', ignored: ['cost'] });
    expect(report.usage).toMatchObject({ prompt_tokens: 10, completion_tokens: 5 });
  });

  it('must be names of fields', () => {
    const options = { provider: 'x', ignored: ['not a field'] };
    expect(() => usageReporter('openai', 'chat.completions', options)).toThrow();
  });
});
