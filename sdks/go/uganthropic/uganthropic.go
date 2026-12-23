// Package uganthropic connects the official Anthropic SDK (anthropic-sdk-go v1) to UsageGate.
//
//	client := anthropic.NewClient(uganthropic.Options(ug, usagegate.GuardOptions{})...)
//
// Messages are metered, streaming or not. Always close streams: a stream is settled when it ends
// or is closed. Token counting and batches are refused unless GuardOptions.Unmetered allows them.
package uganthropic

import (
	"github.com/anthropics/anthropic-sdk-go/option"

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
