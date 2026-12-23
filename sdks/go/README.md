# UsageGate for Go

Enforces UsageGate budgets in Go programs without a gateway. Requests go directly to the provider. Before each one, the SDK reserves its worst-case cost on your UsageGate server and writes a durable dispatch record; afterwards it reports the usage counters of the provider, and the server settles the cost.

It works with the official [openai-go](https://github.com/openai/openai-go) and [anthropic-sdk-go](https://github.com/anthropics/anthropic-sdk-go) SDKs, with any `http.Client`, and with calls you describe yourself.

This SDK has not been released yet. Its module path is `github.com/Yazeedx0/usagegate/sdks/go`; it needs Go 1.26.

## Quick start

```go
ug, err := usagegate.New(usagegate.Config{
	ServerURL: "https://usagegate.internal",
	APIKey:    os.Getenv("USAGEGATE_API_KEY"),
	SpoolDir:  "/var/lib/myapp/usagegate", // local disk, kept across restarts
})
if err != nil {
	return err
}
defer ug.Close(ctx)

client := openai.NewClient(ugopenai.Options(ug, usagegate.GuardOptions{})...)

ctx = usagegate.WithCall(ctx, usagegate.Call{ReserveOptions: usagegate.ReserveOptions{
	Tags:     map[string]string{"team": "search"}, // selects the budgets that apply
	Customer: new("cust-A"),
}})
completion, err := client.Chat.Completions.New(ctx, params)

var denied *usagegate.BudgetExceededError
if errors.As(err, &denied) {
	// The budget is used up. The request was not sent.
}
```

For Anthropic, use `anthropic.NewClient(uganthropic.Options(ug, usagegate.GuardOptions{})...)`.

For an `http.Client`, use `&http.Client{Transport: ug.Transport(nil, usagegate.GuardOptions{})}`. For a call the guard does not know, use `ug.Reserve`, `Reservation.Run` and `Reservation.Settle`. [examples/](examples) has a program for each case.

**Upgrade the server before the SDK.** A new server works with older SDKs. A server that is too old for this SDK causes an `IncompatibleServerError`, and nothing is sent to the provider.

| Module | Content |
|---|---|
| `sdks/go` | Client, guard, reservations. One direct dependency: `modernc.org/sqlite` (no cgo). |
| `sdks/go/ugopenai` | Options for `openai-go/v4` (tested with 4.15.0) |
| `sdks/go/uganthropic` | Options for `anthropic-sdk-go` (tested with 1.84.0) |

## What runs where

| In your process | On the server |
|---|---|
| Measures each request: text sizes, counts, limits and price-relevant parameters | Computes the bound of the request from these sizes and its prices |
| Writes the dispatch record, sends the request and retries it | Checks the budgets and holds the bound |
| Copies the usage counters from the answer, without interpreting them | Interprets the counters, prices them and settles the hold |

The SDK contains no prices. To use your own prices, set organization prices on the server.

`ug.Quote(provider, api, body)` returns the bound of a request without reserving anything. It is a request to the server, limited by `Config.AdmissionTimeout`; use `QuoteContext` to cancel it. You do not need it before a call: the server computes the bound again when it admits the call.

## What is metered

| Provider | `POST` endpoints | Streaming |
|---|---|---|
| OpenAI | `/chat/completions`, `/responses`, `/embeddings` | yes, except embeddings |
| Anthropic | `/messages` | yes |

- **Everything else is refused.** Other endpoints, such as batches, files and token counting, return an `UnguardedRequestError` and are not sent. `GuardOptions.Unmetered` allows chosen requests; UsageGate does not see their cost. `GET`, `HEAD`, `DELETE` and `OPTIONS` pass through.
- **Other hosts** need an entry in `GuardOptions.Hosts`, which says whose API and prices they use.
- **Requests without a computable bound** are refused, for example if the server has no price for the model. Set `Call.Bound` to a bound of your own. Image inputs and server-side tools are sent with a bound of quality `partial`, because their tokens cannot be bounded; the actual cost may exceed the hold.

## What to expect in your code

- **Always close streams.** A stream is settled when it ends or is closed. If it is neither, the hold stays until it expires, and then counts as uncertain.
- **Chat streams have one more chunk.** OpenAI reports usage in a stream only on request, so the guard sets `stream_options.include_usage`. The last chunk then has no `choices`: check the length before you index it. If you set `include_usage` to false, the cost of the stream is uncertain.
- **UsageGate does the retries.** Each attempt may be billed, so each has its own record, and the hold grows if an earlier attempt may have been billed. The rules follow the official SDKs, with 2 retries by default (`GuardOptions.MaxRetries`). `Retry-After: 0` waits for the normal backoff. A stream is never retried once its response has started.
- **`option.WithRequestTimeout` covers the whole call**, including all retries.
- **Redirects** that would resend a request body are returned to you and not followed.

## When something fails

The SDK fails closed: if it cannot enforce the budget, it does not send the request.

| Error | Meaning |
|---|---|
| `BudgetExceededError` | A budget denied the call. |
| `IncompatibleServerError` | The server is too old for this SDK. Upgrade it. |
| `EnforcementUnavailableError` | The server did not decide within `AdmissionTimeout`. |
| `AdmissionRejectedError` | The server refused the request, for example because of a bad API key. |
| `SpoolError` | The dispatch record could not be written, for example because the spool is full. |
| `pricing.UnboundedError` | The cost cannot be bounded, or not well enough for `Strict` or a strict budget. If the server refused the request, `errors.As` also finds the `AdmissionRejectedError`. |

When a guarded call returns one of these, that attempt was not sent. An earlier attempt of the same call may have been.

If the cost of a sent request is unknown (timeout, cancellation, broken stream, crash), it is recorded as uncertain. It is never recorded as zero. If the provider has answered but the result cannot be stored, you still get the answer, and `Config.OnError` gets the error.

### The spool

Facts are stored in SQLite files under `SpoolDir/go`, with a full disk flush per commit (`F_FULLFSYNC` on macOS), and shipped in the background. A dispatch record is on disk before the request is sent. They contain ids, tags, usage counters and error types, but no prompts, completions or keys. Files that an earlier version of this SDK left are shipped unchanged.

Several processes can share a directory. When a process dies, the next one that uses the directory ships what it left, and releases the reservations that provably were not sent. Damaged files are reported to `Config.OnError` and kept. Files of the Python and TypeScript SDKs have another format and are left alone.

`Client.Close` ships what remains until its context ends. An error means that facts are still on disk for the next process.

## Limits

- **No client leases and no `fail_open`.** Every call needs a decision from the server, also for budgets whose policy would allow more during an outage.
- **No ephemeral spool.** `SpoolDir` must survive restarts. Locks and flushes are only reliable on local disks; on Linux, a network mount is reported to `Config.OnError`.
- **macOS, Linux and BSD only.** On Windows the module compiles, but `New` returns an error, because the spool needs `flock`.
- **Strict budgets need verified prices.** The builtin prices of the server are not provider-verified, and neither are its rules for counting tokens. `Config.Strict`, `Call.Strict` and strict budgets therefore refuse every call at present, even with organization prices.
- **No Gemini guard.** `RequestBound` and `usage.FromResponse` read Gemini requests and answers, but calls need `Reserve`.
- **No builtin prices for OpenAI-compatible providers** such as Groq or Mistral. Set organization prices on the server, or use `Call.Bound`.
- **No Realtime API, WebSockets or batches.**
- **Responses that are not streamed are read into memory** before you get them, to settle them first.
- **No management API.** Use the Python or TypeScript SDK, or HTTP.

## Development

You need Docker, but no Go installation:

```sh
sdks/go/scripts/go.sh scripts/check.sh           # format, vet, race tests, packaging, all platforms
sdks/go/scripts/go.sh go test ./money -fuzz FuzzRounding -fuzztime 30s
sdks/go/scripts/sync_data.sh                     # refresh the list of errors that are not billed
uv run pytest testing/cross_language/go          # with the real server and PostgreSQL
```

The tests run every fixture in `contracts/conformance` that is about an SDK; the server's tests run those about bounds and prices. A release needs one tag per module: `sdks/go/vX.Y.Z`, `sdks/go/ugopenai/vX.Y.Z` and `sdks/go/uganthropic/vX.Y.Z`.

License: Apache-2.0.
