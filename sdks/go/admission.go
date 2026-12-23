package usagegate

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math/rand/v2"
	"net/http"
	"strconv"
	"strings"
	"time"

	"github.com/Yazeedx0/usagegate/sdks/go/internal/canonical"
	"github.com/Yazeedx0/usagegate/sdks/go/internal/measure"
	"github.com/Yazeedx0/usagegate/sdks/go/money"
	"github.com/Yazeedx0/usagegate/sdks/go/pricing"
)

const (
	admissionRequestTimeout = 5 * time.Second
	firstAdmissionDelay     = 50 * time.Millisecond
	maxAdmissionDelay       = time.Second
	maxAdmissionResponse    = 1 << 20
)

// The contracts between SDK and server that have versions of their own. A server lists the newest
// version it reads in the header of every answer, and reads older ones too.
const (
	contractsHeader     = "UsageGate-Contracts"
	measurementContract = "measurement"
	reportContract      = "report"
	contractVersion     = 1 // of both, as this SDK writes them
)

// errUndecided reports that the server gave no decision in time. The request may have committed.
var errUndecided = errors.New("no admission decision")

// nanoNumber decodes an int64 sent as a JSON number or as a decimal string, never through a float.
type nanoNumber int64

func (n *nanoNumber) UnmarshalJSON(raw []byte) error {
	text := string(raw)
	if len(raw) > 0 && raw[0] == '"' {
		if err := json.Unmarshal(raw, &text); err != nil {
			return err
		}
	}
	value, err := strconv.ParseInt(text, 10, 64)
	if err != nil {
		return fmt.Errorf("amount %s is not an int64", raw)
	}
	*n = nanoNumber(value)
	return nil
}

type admissionRequest struct {
	reservationID string
	logicalCallID string
	tags          map[string]string
	bound         Bound
	strict        bool
	lease         time.Duration
	customer      *string
}

func (r admissionRequest) body() map[string]any {
	body := map[string]any{
		"reservation_id": r.reservationID, "logical_call_id": r.logicalCallID, "tags": r.tags,
		"provider": r.bound.Provider, "api": r.bound.API, "model": r.bound.Model, "lease_seconds": int64(r.lease / time.Second),
	}
	if r.bound.manual() {
		body["bound_nano"], body["bound_quality"] = r.bound.Nano, string(r.bound.Quality())
	} else {
		body["measurements"] = []map[string]any{r.bound.measurement.Document()}
		if r.strict {
			body["require_verified"] = true
		}
	}
	if r.customer != nil {
		body["customer"] = *r.customer
	}
	return body
}

type admissionResult struct {
	ReservationID string      `json:"reservation_id"`
	Decision      string      `json:"decision"`
	State         string      `json:"state"`
	Hold          *nanoNumber `json:"hold_nano"`
	Deadline      *time.Time  `json:"deadline"`
	DeniedNode    *string     `json:"denied_node"`
	DeniedReason  *string     `json:"denied_reason"`
	Replay        bool        `json:"replay"`
	computedBound
}

// computedBound is the bound that the server computed from a measurement.
type computedBound struct {
	Bound   *nanoNumber     `json:"bound_nano"`
	Quality pricing.Quality `json:"bound_quality"`
	Reasons []string        `json:"reasons"`
}

func (b *computedBound) validate() error {
	if *b.Bound < 1 || int64(*b.Bound) > money.MaxBoundNano || b.Quality == "" {
		return malformed(fmt.Errorf("the bound %d of quality %q is not valid", *b.Bound, b.Quality))
	}
	return nil
}

func (r *admissionResult) denied() bool { return r.Decision == "denied" }

func (r *admissionResult) refusal(reservationID string, requested int64) error {
	refused := &BudgetExceededError{ReservationID: reservationID, RequestedNano: requested}
	if r.DeniedNode != nil {
		refused.Node = *r.DeniedNode
	}
	if r.DeniedReason != nil {
		refused.Reason = *r.DeniedReason
	}
	return refused
}

type admissionClient struct {
	url, apiKey string
	http        *http.Client
	timeout     time.Duration
}

func (c *admissionClient) admit(ctx context.Context, request admissionRequest) (*admissionResult, error) {
	answer, err := c.post(ctx, "/v1/admissions", request.body())
	if err != nil {
		return nil, err
	}
	measured := !request.bound.manual()
	if answer.status != http.StatusOK {
		return nil, answer.refusal(measured)
	}
	result, err := answer.decision(request.reservationID)
	switch {
	case err != nil:
		return nil, err
	case measured && result.Bound == nil: // it ignored the measurements
		return nil, &IncompatibleServerError{Contract: measurementContract}
	case answer.reads(reportContract) < contractVersion: // it could not settle the call
		return nil, &IncompatibleServerError{Contract: reportContract}
	case measured:
		err = result.validate()
	}
	return result, err
}

type quoteResult struct {
	computedBound
	Model        string `json:"model"`
	InputTokens  int64  `json:"input_tokens"`
	OutputTokens int64  `json:"output_tokens"`
}

// quote asks for the bound of a measurement. It reserves nothing.
func (c *admissionClient) quote(ctx context.Context, m *measure.Measurement) (*quoteResult, error) {
	answer, err := c.post(ctx, "/v1/quotes", map[string]any{
		"provider": m.Provider, "api": m.API, "model": m.Model, "measurement": m.Document(),
	})
	if err != nil {
		return nil, err
	}
	if answer.status != http.StatusOK {
		return nil, answer.refusal(true)
	}
	var result quoteResult
	if err := json.Unmarshal(answer.body, &result); err != nil {
		return nil, malformed(err)
	}
	if result.Bound == nil {
		return nil, &IncompatibleServerError{Contract: measurementContract}
	}
	return &result, result.validate()
}

func (c *admissionClient) topUp(ctx context.Context, reservationID, topUpID string, nano int64) (*admissionResult, error) {
	return c.change(ctx, "/v1/admissions/"+reservationID+"/topups", reservationID,
		map[string]any{"topup_id": topUpID, "amount_nano": nano})
}

func (c *admissionClient) extend(ctx context.Context, reservationID string, lease time.Duration) (*admissionResult, error) {
	return c.change(ctx, "/v1/admissions/"+reservationID+"/extend", reservationID,
		map[string]any{"seconds": int64(lease / time.Second)})
}

func (c *admissionClient) change(ctx context.Context, path, reservationID string, document map[string]any) (*admissionResult, error) {
	answer, err := c.post(ctx, path, document)
	if err != nil {
		return nil, err
	}
	if answer.status != http.StatusOK {
		return nil, answer.refusal(false)
	}
	return answer.decision(reservationID)
}

// post repeats one idempotent request, byte for byte, until the server answers for good or time
// runs out.
func (c *admissionClient) post(ctx context.Context, path string, document map[string]any) (*serverAnswer, error) {
	body, err := canonical.Encode(document)
	if err != nil {
		return nil, err
	}
	giveUp := time.Now().Add(c.timeout)
	for attempt := 0; ; attempt++ {
		answer, failure := c.send(ctx, path, body)
		if err := ctx.Err(); err != nil {
			return nil, err
		}
		if failure == nil {
			switch answer.status {
			case http.StatusTooManyRequests, http.StatusBadGateway, http.StatusServiceUnavailable, http.StatusGatewayTimeout:
				failure = fmt.Errorf("HTTP %d", answer.status)
			default:
				return &answer, nil
			}
		}
		delay := admissionDelay(attempt, answer.header)
		if time.Now().Add(delay).After(giveUp) {
			return nil, fmt.Errorf("%w for %s within %s: %w", errUndecided, path, c.timeout, failure)
		}
		if err := sleep(ctx, delay); err != nil {
			return nil, err
		}
	}
}

func (c *admissionClient) send(ctx context.Context, path string, body []byte) (serverAnswer, error) {
	ctx, cancel := context.WithTimeout(ctx, min(c.timeout, admissionRequestTimeout))
	defer cancel()
	request, err := http.NewRequestWithContext(ctx, http.MethodPost, c.url+path, bytes.NewReader(body))
	if err != nil {
		return serverAnswer{}, err
	}
	request.Header.Set("Authorization", "Bearer "+c.apiKey)
	request.Header.Set("Content-Type", "application/json")
	response, err := c.http.Do(request)
	if err != nil {
		return serverAnswer{}, err
	}
	defer response.Body.Close()
	reply, err := io.ReadAll(io.LimitReader(response.Body, maxAdmissionResponse))
	return serverAnswer{response.StatusCode, response.Header, reply}, err
}

// admissionDelay follows a Retry-After of whole seconds up to one second. Jitter keeps the callers
// of one hot budget from retrying in lockstep.
func admissionDelay(attempt int, header http.Header) time.Duration {
	if seconds, err := strconv.ParseUint(header.Get("Retry-After"), 10, 31); err == nil {
		delay := min(time.Duration(seconds)*time.Second, maxAdmissionDelay)
		return time.Duration(float64(delay) * (1 + rand.Float64()*0.25))
	}
	delay := min(firstAdmissionDelay<<min(attempt, 10), maxAdmissionDelay)
	return time.Duration(float64(delay) * (0.5 + rand.Float64()*0.5))
}

// serverAnswer is the final answer to one request.
type serverAnswer struct {
	status int
	header http.Header
	body   []byte
}

// reads returns the newest version of a contract that the server reads, or 0.
func (a *serverAnswer) reads(contract string) int {
	for item := range strings.SplitSeq(strings.Join(a.header.Values(contractsHeader), ","), ",") {
		if name, version, _ := strings.Cut(strings.TrimSpace(item), "="); name == contract {
			if number, err := strconv.Atoi(version); err == nil {
				return number
			}
		}
	}
	return 0
}

func malformed(err error) error {
	return &AdmissionRejectedError{
		Status: http.StatusOK, Code: "invalid_response", Message: "malformed admission response: " + err.Error(),
	}
}

func (a *serverAnswer) decision(reservationID string) (*admissionResult, error) {
	var result admissionResult
	err := json.Unmarshal(a.body, &result)
	switch {
	case err != nil:
	case result.ReservationID != reservationID:
		err = errors.New("it is about another reservation")
	case result.Decision != "admitted" && result.Decision != "denied":
		err = fmt.Errorf("unknown decision %q", result.Decision)
	case result.Hold == nil || *result.Hold < 0:
		err = errors.New("it has no hold")
	}
	if err != nil {
		return nil, malformed(err)
	}
	return &result, nil
}

// refusal explains an error answer. A server that is too old for measurements answers them with
// 404 or 422, and names no contract.
func (a *serverAnswer) refusal(measured bool) error {
	var body struct {
		Error struct {
			Code, Message string
			Reasons       []string
		}
	}
	_ = json.Unmarshal(a.body, &body) // anything else than the documented form has no code
	rejected := &AdmissionRejectedError{Status: a.status, Code: "error", Message: http.StatusText(a.status)}
	if body.Error.Code != "" {
		rejected.Code = body.Error.Code
	}
	if body.Error.Message != "" {
		rejected.Message = body.Error.Message
	}
	if !measured || (a.status != http.StatusNotFound && a.status != http.StatusUnprocessableEntity) {
		return rejected
	}
	switch {
	case a.reads(measurementContract) < contractVersion || rejected.Code == "unsupported_contract":
		return &IncompatibleServerError{Contract: measurementContract}
	case rejected.Code == "unbounded_request":
		reasons := body.Error.Reasons
		if len(reasons) == 0 {
			reasons = []string{rejected.Message}
		}
		return &pricing.UnboundedError{Reasons: reasons, Err: rejected}
	}
	return rejected
}
