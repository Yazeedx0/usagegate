// Package ugopenai connects the official OpenAI SDK (openai-go v4) to UsageGate.
//
//	client := openai.NewClient(ugopenai.Options(ug, usagegate.GuardOptions{})...)
//
// Chat completions, responses and embeddings are metered, streaming or not. Always close streams:
// a stream is settled when it ends or is closed.
//
// Chat streams get stream_options.include_usage unless the request sets it, because OpenAI does
// not report usage otherwise. The last chunk of such a stream has usage and no choices.
package ugopenai

import (
	"github.com/openai/openai-go/v4/option"

	usagegate "github.com/Yazeedx0/usagegate/sdks/go"
)

// Options returns the client options that route every request through the guard of ug and leave the
// retries to it. Do not add option.WithMaxRetries: use GuardOptions.MaxRetries or
// usagegate.WithCall. With option.WithBaseURL, map the host in GuardOptions.Hosts.
//
// option.WithRequestTimeout limits the whole call including retries, not a single attempt.
func Options(ug *usagegate.Client, guard usagegate.GuardOptions) []option.RequestOption {
	return []option.RequestOption{option.WithMaxRetries(0), option.WithMiddleware(ug.Middleware(guard))}
}
