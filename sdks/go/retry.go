package usagegate

import (
	"context"
	"math"
	"net/http"
	"strconv"
	"strings"
	"time"
)

const (
	defaultMaxRetries = 2
	maxAttempts       = 1000
	initialRetryDelay = 500 * time.Millisecond
	maxRetryDelay     = 8 * time.Second
)

// RetryProfile decides which failed attempts are repeated, and when. The profiles follow the
// official Go SDK of each provider.
type RetryProfile struct {
	name    string
	retries bool
	// maxServerDelay is the longest Retry-After that is waited for; a longer one ends the call.
	// 0 means no limit.
	maxServerDelay time.Duration
	// droppedBody also retries a success response whose body broke off.
	droppedBody bool
	now         func() time.Time
}

var (
	// OpenAIRetry behaves like openai-go v4.
	OpenAIRetry = RetryProfile{name: "openai", retries: true, maxServerDelay: 2 * time.Minute, now: time.Now}
	// AnthropicRetry behaves like anthropic-sdk-go v1.
	AnthropicRetry = RetryProfile{name: "anthropic", retries: true, droppedBody: true, now: time.Now}
	// NoRetry never repeats an attempt. It is also the zero value.
	NoRetry = RetryProfile{name: "no_retry"}
)

func (p RetryProfile) shouldRetry(failure Failure) bool {
	if !p.retries {
		return false
	}
	directive := failure.Header.Get("X-Should-Retry")
	if directive == "false" {
		return false
	}
	if delay, given := p.serverDelay(failure.Header); given && p.maxServerDelay > 0 && delay > p.maxServerDelay {
		return false
	}
	switch status := failure.Status; {
	case status == 0:
		return failure.Transport
	case directive == "true":
		return true
	default:
		return status == http.StatusRequestTimeout || status == http.StatusConflict ||
			status == http.StatusTooManyRequests || status >= http.StatusInternalServerError
	}
}

// serverDelay reads Retry-After-Ms, then Retry-After in seconds or as a date.
func (p RetryProfile) serverDelay(header http.Header) (time.Duration, bool) {
	if millis, ok := delayValue(header.Get("Retry-After-Ms"), time.Millisecond); ok {
		return millis, true
	}
	value := header.Get("Retry-After")
	if seconds, ok := delayValue(value, time.Second); ok {
		return seconds, true
	}
	if date, err := http.ParseTime(value); err == nil {
		return date.Sub(p.now()), true
	}
	return 0, false
}

func delayValue(text string, unit time.Duration) (time.Duration, bool) {
	value, err := strconv.ParseFloat(strings.TrimSpace(text), 64)
	if err != nil || math.IsNaN(value) || value < 0 {
		return 0, false
	}
	return time.Duration(min(value*float64(unit), float64(math.MaxInt64/2))), true
}

// delay returns the pause before the next attempt. sample is uniform in [0, 1).
func (p RetryProfile) delay(retriesTaken int, failure Failure, sample float64) time.Duration {
	if delay, given := p.serverDelay(failure.Header); given && delay > 0 {
		return delay
	}
	backoff := maxRetryDelay
	if retriesTaken < 4 {
		backoff = min(initialRetryDelay<<retriesTaken, maxRetryDelay)
	}
	return time.Duration(float64(backoff) * (1 - 0.25*sample))
}

func sleep(ctx context.Context, delay time.Duration) error {
	timer := time.NewTimer(delay)
	defer timer.Stop()
	select {
	case <-ctx.Done():
		return ctx.Err()
	case <-timer.C:
		return ctx.Err()
	}
}
