# usagegate

The UsageGate Python SDK. It admits each LLM call against your hierarchical budgets before the
call is dispatched, records every attempt durably, and ships provider-reported usage to your
self-hosted UsageGate server for exact settlement. Requests go directly from your application to
the provider; UsageGate never proxies them.

Documentation: https://usagegate.pages.dev/docs/
