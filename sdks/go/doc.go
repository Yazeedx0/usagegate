// Package usagegate enforces AI spending limits without a gateway.
//
// Provider requests travel directly from the application to the provider. Before each request the
// SDK measures it and reserves its worst-case cost on a UsageGate server, records the dispatch in
// a durable local spool, and afterwards reports the usage counters of the provider.
//
// The server computes every bound and every cost, with its own prices. It receives sizes, usage
// counters and tags, but never prompts, completions or keys.
//
//	ug, err := usagegate.New(usagegate.Config{
//		ServerURL: "https://usagegate.internal",
//		APIKey:    os.Getenv("USAGEGATE_API_KEY"),
//		SpoolDir:  "/var/lib/myapp/usagegate",
//	})
//	if err != nil { ... }
//	defer ug.Close(context.Background())
//
// # Guarding provider calls
//
// [Client.Middleware] fits the middleware option of the official OpenAI and Anthropic SDKs, and
// [Client.Transport] fits any http.Client. Both guard OpenAI chat completions, responses and
// embeddings, and Anthropic messages, streaming or not. The sub-modules ugopenai and uganthropic
// return ready-made options that also turn off the retries of those SDKs: UsageGate owns the
// retries, because each attempt may be billed and needs its own dispatch record.
//
// # Other calls
//
// [Client.Reserve] admits any other call, with a bound that the server computes ([RequestBound]) or
// that you vouch for ([ManualBound]). [Reservation.Run] retries it with one durable intent per
// attempt, and [Reservation.Settle] records its usage: what a known API answered, read by
// [github.com/Yazeedx0/usagegate/sdks/go/usage.FromResponse], or your own count.
//
// # Failure behavior
//
// The SDK fails closed. If the server cannot decide or is too old for this SDK, the spool cannot be
// written, or the cost has no bound, then the provider is not called and the error says why. Client leases and fail_open
// are not supported: budgets that allow them are enforced by direct admission here.
//
// A dispatched attempt whose cost is unknown is reported as uncertain, never as free. That holds
// for timeouts, cancelled calls, interrupted streams and crashed processes.
//
// Amounts are integer nano-USD (1 USD = 1_000_000_000). No amount ever passes through a float.
package usagegate
