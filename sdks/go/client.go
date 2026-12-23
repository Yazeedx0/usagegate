package usagegate

import (
	"context"
	"errors"
	"log/slog"
	"maps"
	"net/http"
	"net/url"
	"strings"
	"time"

	"github.com/Yazeedx0/usagegate/sdks/go/internal/spool"
	"github.com/Yazeedx0/usagegate/sdks/go/pricing"
)

const version = "0.1.0"

// sdkName tells the server which SDK read a usage report.
const sdkName = "usagegate-go " + version

const (
	defaultAdmissionTimeout = 10 * time.Second
	defaultLease            = 10 * time.Minute
	maxLease                = time.Hour
	maxConnections          = 64
)

// Config configures a [Client].
type Config struct {
	// ServerURL is the base URL of the UsageGate server.
	ServerURL string
	APIKey    string
	// SpoolDir is a directory on a local disk that survives restarts. Processes may share it. A
	// restarted process ships what its predecessor left there, so do not put it on tmpfs.
	SpoolDir string
	// SpoolMaxBytes limits the spool file of this process (default 1 GiB). When it is reached, new
	// calls are refused until the server has accepted older facts.
	SpoolMaxBytes int64
	// Tags apply to every call of the client.
	Tags map[string]string
	// Strict refuses every request whose bound the server cannot verify. That needs verified
	// prices and bound profiles, which a server does not have by default.
	Strict bool
	// AdmissionTimeout limits how long one admission is retried (default 10 s).
	AdmissionTimeout time.Duration
	// Lease is how long a reservation lives without extension (default 10 min, at most 1 h, whole
	// seconds). It should exceed the longest expected provider call.
	Lease time.Duration
	// HTTPClient talks to the UsageGate server. The default opens at most 64
	// connections.
	HTTPClient *http.Client
	// OnError receives problems that no call returns: facts that could not be shipped yet, usage
	// that could not be read, damaged spool files. The default logs them with slog. The errors
	// contain no prompts, completions or credentials. OnError must not block.
	OnError func(error)
}

// Client enforces budgets for the provider calls of one process. Create one and share it.
type Client struct {
	config      Config
	spool       *spool.Spool
	admission   *admissionClient
	nonBillable []NonBillable
	now         func() time.Time
}

// New validates the configuration, opens the spool and starts shipping facts in the background,
// including those left behind by crashed processes. It does not contact the server itself.
func New(config Config) (*Client, error) {
	base, err := url.Parse(config.ServerURL)
	if err != nil || (base.Scheme != "http" && base.Scheme != "https") || base.Host == "" {
		return nil, invalid("ServerURL must be an http or https URL")
	}
	config.ServerURL = strings.TrimRight(config.ServerURL, "/")
	if config.APIKey == "" {
		return nil, invalid("APIKey is required")
	}
	if config.SpoolDir == "" {
		return nil, invalid("SpoolDir is required: dispatch intents and usage must survive a crash")
	}
	if config.SpoolMaxBytes == 0 {
		config.SpoolMaxBytes = spool.DefaultBytes
	}
	if config.SpoolMaxBytes < spool.MinBytes {
		return nil, invalid("SpoolMaxBytes must be at least %d", spool.MinBytes)
	}
	if config.AdmissionTimeout == 0 {
		config.AdmissionTimeout = defaultAdmissionTimeout
	}
	if config.AdmissionTimeout < 0 {
		return nil, invalid("AdmissionTimeout must be positive")
	}
	if config.Lease == 0 {
		config.Lease = defaultLease
	}
	if err := validateLease(config.Lease); err != nil {
		return nil, err
	}
	config.Tags = maps.Clone(config.Tags)
	if _, err := identity(config.Tags, ReserveOptions{}); err != nil {
		return nil, err
	}
	if config.HTTPClient == nil {
		pool := http.DefaultTransport.(*http.Transport).Clone()
		pool.MaxIdleConnsPerHost, pool.MaxConnsPerHost = maxConnections, maxConnections
		config.HTTPClient = &http.Client{Transport: pool}
	}
	if config.OnError == nil {
		config.OnError = func(err error) { slog.Warn("usagegate: " + err.Error()) }
	}
	nonBillable, err := builtinNonBillable()
	if err != nil {
		return nil, err
	}
	client := &Client{
		config: config, nonBillable: nonBillable, now: time.Now,
		admission: &admissionClient{
			url: config.ServerURL, apiKey: config.APIKey, http: config.HTTPClient, timeout: config.AdmissionTimeout,
		},
	}
	client.spool, err = spool.Open(spool.Options{
		Dir: config.SpoolDir, MaxBytes: config.SpoolMaxBytes, URL: config.ServerURL, APIKey: config.APIKey,
		HTTP: config.HTTPClient, Report: config.OnError, Now: time.Now,
	})
	if err != nil {
		return nil, spoolError(err)
	}
	return client, nil
}

func validateLease(lease time.Duration) error {
	if lease < time.Second || lease > maxLease || lease%time.Second != 0 {
		return invalid("a lease must be whole seconds between 1s and %s", maxLease)
	}
	return nil
}

// Quote asks the server for the bound of one attempt of a request, given as its JSON body. It is a
// network request, which is retried for at most [Config].AdmissionTimeout, and it reserves nothing.
// No guarded call needs it. A strict client refuses a quote that is not verified.
func (c *Client) Quote(provider, api string, body []byte) (*pricing.Quote, error) {
	return c.QuoteContext(context.Background(), provider, api, body)
}

// QuoteContext is [Client.Quote] with a context.
func (c *Client) QuoteContext(ctx context.Context, provider, api string, body []byte) (*pricing.Quote, error) {
	bound, err := RequestBound(provider, api, body)
	if err != nil {
		return nil, err
	}
	result, err := c.admission.quote(ctx, bound.measurement)
	if err != nil {
		return nil, undecided(err)
	}
	if c.config.Strict && result.Quality != pricing.Verified {
		return nil, &pricing.UnboundedError{Reasons: result.Reasons}
	}
	return &pricing.Quote{
		Provider: provider, API: api, ModelRequested: bound.Model, Model: result.Model,
		InputTokens: result.InputTokens, OutputTokens: result.OutputTokens,
		HoldNano: int64(*result.Bound), Quality: result.Quality, Reasons: result.Reasons,
		Requested: bound.Requested, Measurement: bound.measurement,
	}, nil
}

// Flush waits until the server has acknowledged every fact recorded so far, or ctx ends.
func (c *Client) Flush(ctx context.Context) error {
	err := c.spool.Flush(ctx)
	if errors.Is(err, spool.ErrClosed) {
		return ErrClosed
	}
	return err
}

// Close ships the remaining facts until ctx ends and releases the spool. An error means that facts
// remain on disk; they are not lost, the next process that uses SpoolDir ships them. Finish all
// calls and close all response bodies before Close.
func (c *Client) Close(ctx context.Context) error { return c.spool.Close(ctx) }
