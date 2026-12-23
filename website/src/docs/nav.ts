export interface DocLink { href: string; title: string; summary: string }

/** Reading order of the documentation site. Markdown pages in src/docs are listed here by file name. */
export const NAV: DocLink[] = [
  { href: '/docs', title: 'Start here', summary: 'What UsageGate does and your first guarded call.' },
  { href: '/docs/concepts', title: 'How a call is metered', summary: 'Reserve, send, settle. The money states and the rules behind them.' },
  { href: '/docs/failure-policies', title: 'Failure policies', summary: 'What happens in an outage, and the most you can lose.' },
  { href: '/docs/sdks', title: 'SDKs', summary: 'Python, TypeScript, Go and Java/Kotlin: support, install and errors.' },
  { href: '/docs/examples', title: 'Examples', summary: 'Code for every provider, checked against the SDKs.' },
  { href: '/docs/architecture', title: 'Architecture', summary: 'The pieces and why there is one database.' },
  { href: '/docs/deployment', title: 'Deployment', summary: 'Run, back up and upgrade it.' },
  { href: '/docs/api', title: 'API reference', summary: 'Every HTTP operation, generated from the OpenAPI document.' },
  { href: '/docs/troubleshooting', title: 'Troubleshooting', summary: 'Errors and odd numbers, and what to do.' },
];
