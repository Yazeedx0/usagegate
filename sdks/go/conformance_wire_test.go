package usagegate

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"maps"
	"net"
	"net/http"
	"net/url"
	"os"
	"slices"
	"strings"
	"syscall"
	"testing"
	"time"

	"github.com/Yazeedx0/usagegate/sdks/go/internal/canonical"
	"github.com/Yazeedx0/usagegate/sdks/go/internal/fact"
	"github.com/Yazeedx0/usagegate/sdks/go/pricing"
	"github.com/Yazeedx0/usagegate/sdks/go/usage"
)

func TestConformanceFacts(t *testing.T) {
	type settled struct {
		EventID       string    `json:"event_id"`
		InstanceID    string    `json:"instance_id"`
		LocalSeq      int64     `json:"local_seq"`
		Sequence      int64     `json:"sequence"`
		ReservationID string    `json:"reservation_id"`
		OccurredAt    time.Time `json:"occurred_at"`
		Attempts      int
		Tags          map[string]string
	}
	var data struct {
		Finished struct {
			settled
			AttemptNo         int    `json:"attempt_no"`
			IntentID          string `json:"intent_id"`
			Outcome           string
			HTTPStatus        int    `json:"http_status"`
			ProviderRequestID string `json:"provider_request_id"`
			Usage             struct {
				Provider, API, Source string
				Model                 string
				ModelRequested        string `json:"model_requested"`
				Status                usage.Status
				Confirmed             usage.Quantities
				Attributes, Requested map[string]string
				OccurredAt            time.Time `json:"occurred_at"`
			}
		} `json:"attempt_finished"`
		Canonical string `json:"expected_canonical_json"`
		Hash      string `json:"expected_payload_hash"`
		Duplicate struct {
			EventID string `json:"event_id"`
			Hash    string `json:"second_delivery_payload_hash"`
		} `json:"duplicate_delivery"`
		Reported struct {
			Fact struct {
				settled
				AttemptNo         int    `json:"attempt_no"`
				IntentID          string `json:"intent_id"`
				Outcome           string
				HTTPStatus        int    `json:"http_status"`
				ProviderRequestID string `json:"provider_request_id"`
				Report            struct {
					Provider, API, SDK string
					Model              string
					ModelRequested     string `json:"model_requested"`
					ServiceTier        string `json:"service_tier"`
					Requested          map[string]string
					OccurredAt         time.Time `json:"occurred_at"`
					Usage              json.RawMessage
				}
			}
			Canonical string `json:"expected_canonical_json"`
			Hash      string `json:"expected_payload_hash"`
		} `json:"attempt_reported"`
		Settled struct {
			Fact      settled
			Canonical string `json:"expected_canonical_json"`
			Hash      string `json:"expected_payload_hash"`
		} `json:"reservation_settled"`
	}
	fixture(t, "facts.json", &data)
	base := func(raw settled, kind fact.Kind) fact.Fact {
		item := fact.New(kind, raw.ReservationID, raw.Sequence, raw.OccurredAt)
		item.EventID = raw.EventID
		return item
	}
	check := func(item fact.Fact, raw settled, wantJSON, wantHash string) {
		t.Helper()
		encoded, err := item.Encode(raw.InstanceID, raw.LocalSeq)
		if err != nil {
			t.Fatal(err)
		}
		digest := sha256.Sum256(encoded)
		if string(encoded) != wantJSON || hex.EncodeToString(digest[:]) != wantHash {
			t.Errorf("got %s", encoded)
		}
	}
	raw := data.Finished
	finished := base(raw.settled, fact.AttemptFinished).Finished(fact.Finish{
		AttemptNo: raw.AttemptNo, IntentID: raw.IntentID, Outcome: raw.Outcome, HTTPStatus: raw.HTTPStatus,
		ProviderRequestID: raw.ProviderRequestID,
		Usage: &fact.Usage{
			Record: usage.Record{
				Provider: raw.Usage.Provider, API: raw.Usage.API, Model: raw.Usage.Model, Status: raw.Usage.Status,
				Confirmed: raw.Usage.Confirmed, Attributes: raw.Usage.Attributes, Source: raw.Usage.Source,
			},
			ModelRequested: raw.Usage.ModelRequested, Requested: raw.Usage.Requested, OccurredAt: raw.Usage.OccurredAt,
		},
	})
	check(finished, raw.settled, data.Canonical, data.Hash)
	check(finished, raw.settled, data.Canonical, data.Duplicate.Hash)
	if data.Duplicate.EventID != finished.EventID {
		t.Errorf("duplicate delivery changes the event id")
	}

	reported := data.Reported.Fact
	answer, err := json.Marshal(map[string]any{
		"model": reported.Report.Model, "service_tier": reported.Report.ServiceTier, "usage": reported.Report.Usage,
	})
	if err != nil {
		t.Fatal(err)
	}
	report, err := usage.FromResponse(reported.Report.Provider, reported.Report.API, answer)
	if err != nil {
		t.Fatal(err)
	}
	check(base(reported.settled, fact.AttemptFinished).Finished(fact.Finish{
		AttemptNo: reported.AttemptNo, IntentID: reported.IntentID, Outcome: reported.Outcome, HTTPStatus: reported.HTTPStatus,
		ProviderRequestID: reported.ProviderRequestID,
		Report: &fact.Report{
			Report: report, ModelRequested: reported.Report.ModelRequested, Requested: reported.Report.Requested,
			OccurredAt: reported.Report.OccurredAt, SDK: reported.Report.SDK,
		},
	}), reported.settled, data.Reported.Canonical, data.Reported.Hash)

	check(base(data.Settled.Fact, fact.ReservationSettled).Settled(data.Settled.Fact.Attempts, data.Settled.Fact.Tags),
		data.Settled.Fact, data.Settled.Canonical, data.Settled.Hash)
}

func TestConformanceRetry(t *testing.T) {
	type retryCase struct {
		Profile      string
		Status       int
		Headers      map[string]string
		Transport    bool
		RetriesTaken int `json:"retries_taken"`
		Sample       float64
		Expected     json.RawMessage
	}
	var data struct {
		ShouldRetry []retryCase `json:"should_retry"`
		Delays      []retryCase
	}
	fixture(t, "retry.json", &data)
	nonEmpty(t, len(data.ShouldRetry), len(data.Delays))
	parse := func(item retryCase) (RetryProfile, Failure) {
		header := http.Header{}
		for name, value := range item.Headers {
			header.Set(name, value)
		}
		profile, known := map[string]RetryProfile{"openai": OpenAIRetry, "anthropic": AnthropicRetry, "no_retry": NoRetry}[item.Profile]
		if !known {
			t.Fatalf("unknown profile %s", item.Profile)
		}
		return profile, Failure{Status: item.Status, Header: header, Transport: item.Transport}
	}
	for _, item := range data.ShouldRetry {
		profile, failure := parse(item)
		if got := profile.shouldRetry(failure); got != (string(item.Expected) == "true") {
			t.Errorf("%+v: got %v", item, got)
		}
	}
	for _, item := range data.Delays {
		profile, failure := parse(item)
		want, err := time.ParseDuration(string(item.Expected) + "s")
		if err != nil {
			t.Fatal(err)
		}
		if got := profile.delay(item.RetriesTaken, failure, item.Sample); got != want {
			t.Errorf("%+v: got %s, want %s", item, got, want)
		}
	}
}

type roundTrip func(*http.Request) (*http.Response, error)

func (f roundTrip) RoundTrip(request *http.Request) (*http.Response, error) { return f(request) }

// current is the header of a server that reads every contract of this SDK.
var current = map[string]string{contractsHeader: "measurement=1, report=1"}

func reply(status int, header map[string]string, body any) *http.Response {
	content, err := json.Marshal(body)
	if err != nil {
		panic(err)
	}
	response := &http.Response{StatusCode: status, Header: http.Header{}, Body: io.NopCloser(strings.NewReader(string(content)))}
	for name, value := range header {
		response.Header.Set(name, value)
	}
	return response
}

func TestConformanceErrors(t *testing.T) {
	var data struct {
		HTTPErrors []struct {
			ID       string
			Status   int
			Body     any
			Expected struct {
				Name, Code, Message string
				Status              int
			}
		} `json:"admission_http_errors"`
		Retry struct {
			Count        int               `json:"expected_request_count"`
			FirstHeaders map[string]string `json:"first_headers"`
			FirstStatus  int               `json:"first_status"`
			Response     map[string]any
			SecondStatus int `json:"second_status"`
		} `json:"admission_retry_sequence"`
		Denied struct {
			Body     map[string]any
			Expected struct {
				Name, Node, Reason string
				Requested          string `json:"requested_nano"`
			}
		} `json:"admission_denied"`
		Contracts []struct {
			ID       string
			Status   int
			Headers  map[string]string
			Body     map[string]any
			Expected *string
		}
		Classification []struct {
			ID    string
			Error struct {
				Name   string
				Cause  string `json:"cause_code"`
				Status int
				Type   string `json:"error_type"`
			}
			Expected Outcome
		} `json:"outcome_classification"`
		Registry struct {
			Entry           NonBillable
			AtInside        time.Time `json:"at_inside"`
			AtExpired       time.Time `json:"at_expired"`
			ExpectedInside  Outcome   `json:"expected_inside"`
			ExpectedExpired Outcome   `json:"expected_expired"`
		} `json:"non_billable_registry"`
	}
	fixture(t, "errors.json", &data)
	nonEmpty(t, len(data.HTTPErrors), len(data.Classification), len(data.Contracts))
	admissions := func(answer roundTrip) *admissionClient {
		return &admissionClient{url: "http://usagegate.invalid", apiKey: "k", http: &http.Client{Transport: answer}, timeout: 2 * time.Second}
	}
	request := admissionRequest{
		reservationID: data.Retry.Response["reservation_id"].(string), logicalCallID: "0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5d",
		tags: map[string]string{}, bound: ManualBound(1_000_000_000, usage.OpenAI, usage.ChatCompletions, "gpt-4o-mini"), lease: 10 * time.Minute,
	}
	for _, item := range data.HTTPErrors {
		_, err := admissions(func(*http.Request) (*http.Response, error) { return reply(item.Status, nil, item.Body), nil }).admit(t.Context(), request)
		var rejected *AdmissionRejectedError
		want := AdmissionRejectedError{Status: item.Expected.Status, Code: item.Expected.Code, Message: item.Expected.Message}
		if item.Expected.Name != "AdmissionRejected" || !errors.As(err, &rejected) || *rejected != want {
			t.Errorf("%s: got %v", item.ID, err)
		}
	}

	var bodies []string
	result, err := admissions(func(sent *http.Request) (*http.Response, error) {
		body, _ := io.ReadAll(sent.Body)
		if bodies = append(bodies, string(body)); len(bodies) == 1 {
			return reply(data.Retry.FirstStatus, data.Retry.FirstHeaders, nil), nil
		}
		return reply(data.Retry.SecondStatus, current, data.Retry.Response), nil
	}).admit(t.Context(), request)
	if err != nil || len(bodies) != data.Retry.Count || bodies[0] != bodies[1] || !result.Replay || result.denied() {
		t.Errorf("retry sequence: %d requests, %+v (%v)", len(bodies), result, err)
	}

	measured := request
	if measured.bound, err = RequestBound(usage.OpenAI, usage.ChatCompletions, []byte(chatRequest)); err != nil {
		t.Fatal(err)
	}
	for _, item := range data.Contracts {
		if item.Status == http.StatusOK {
			item.Body["reservation_id"] = request.reservationID
		}
		_, err := admissions(func(*http.Request) (*http.Response, error) {
			return reply(item.Status, item.Headers, item.Body), nil
		}).admit(t.Context(), measured)
		got := ""
		var unbounded *pricing.UnboundedError
		var incompatible *IncompatibleServerError
		var rejected *AdmissionRejectedError
		switch {
		case errors.As(err, &unbounded):
			// It is also the refusal of the server, with its status and code.
			if got = "UnboundedRequest"; !errors.As(err, &rejected) || rejected.Status != item.Status || len(unbounded.Reasons) == 0 {
				t.Errorf("%s: got %+v", item.ID, unbounded)
			}
		case errors.As(err, &incompatible):
			got = "IncompatibleServer"
		case errors.As(err, &rejected):
			got = "AdmissionRejected"
		case err != nil:
			got = err.Error()
		}
		want := ""
		if item.Expected != nil {
			want = *item.Expected
		}
		if got != want {
			t.Errorf("%s: got %q (%v), want %q", item.ID, got, err, want)
		}
	}

	denials := 0
	client, err := New(Config{
		ServerURL: "http://usagegate.invalid", APIKey: "k", SpoolDir: t.TempDir(), OnError: func(error) {},
		HTTPClient: &http.Client{Transport: roundTrip(func(sent *http.Request) (*http.Response, error) {
			if sent.URL.Path != "/v1/admissions" {
				return nil, errors.New("offline")
			}
			denials++
			body, _ := io.ReadAll(sent.Body)
			document, _ := canonical.DecodeObject(body)
			answer := maps.Clone(data.Denied.Body)
			answer["reservation_id"] = document["reservation_id"]
			return reply(http.StatusOK, current, answer), nil
		})},
	})
	if err != nil {
		t.Fatal(err)
	}
	_, err = client.Reserve(t.Context(), request.bound, ReserveOptions{})
	var exceeded *BudgetExceededError
	want := data.Denied.Expected
	if want.Name != "BudgetExceeded" || !errors.As(err, &exceeded) || exceeded.Node != want.Node || exceeded.Reason != want.Reason ||
		exceeded.RequestedNano != nano(t, want.Requested) || denials != 1 {
		t.Errorf("denial: got %v after %d requests", err, denials)
	}
	expired, cancel := context.WithCancel(context.Background())
	cancel()
	_ = client.Close(expired)

	for _, item := range data.Classification {
		var err error
		switch {
		case item.Error.Cause == "ECONNREFUSED":
			err = &url.Error{Op: "Post", Err: &net.OpError{Op: "dial", Err: os.NewSyscallError("connect", syscall.ECONNREFUSED)}}
		case item.Error.Cause == "UND_ERR_CONNECT_TIMEOUT":
			err = &url.Error{Op: "Post", Err: &net.OpError{Op: "dial", Err: os.ErrDeadlineExceeded}}
		case item.Error.Cause != "":
			t.Errorf("%s: unhandled cause %s", item.ID, item.Error.Cause)
		case item.Error.Status != 0:
			err = &ProviderError{Failure: Failure{Status: item.Error.Status, Type: item.Error.Type}}
		case item.Error.Name == "APITimeoutError":
			err = &url.Error{Op: "Post", Err: context.DeadlineExceeded}
		default:
			err = errors.New(item.Error.Name)
		}
		if got := classify(inspect(err), usage.OpenAI, usage.ChatCompletions, nil, time.Now()); got != item.Expected {
			t.Errorf("%s: got %s", item.ID, got)
		}
	}
	entry := data.Registry.Entry
	failure := Failure{Status: entry.HTTPStatus, Type: entry.ErrorType}
	for at, want := range map[time.Time]Outcome{data.Registry.AtInside: data.Registry.ExpectedInside, data.Registry.AtExpired: data.Registry.ExpectedExpired} {
		if got := classify(failure, entry.Provider, entry.API, []NonBillable{entry}, at); got != want {
			t.Errorf("registry at %s: got %s, want %s", at, got, want)
		}
	}
}

func TestConformanceLifecycle(t *testing.T) {
	type customerCase struct {
		Customer *string
		Tags     map[string]string
		Expected map[string]string `json:"expected_tags"`
	}
	type admissionCase struct {
		API, Model, Provider, Customer string
		Bound                          string `json:"bound_nano"`
		Measurements                   json.RawMessage
		ReservationID                  string `json:"reservation_id"`
		LogicalCallID                  string `json:"logical_call_id"`
		Lease                          int    `json:"lease_seconds"`
		Tags                           map[string]string
		Keys                           []string          `json:"expected_body_keys"`
		Contains                       string            `json:"expected_json_contains"`
		ExpectedTags                   map[string]string `json:"expected_tags"`
	}
	var data struct {
		Identity struct {
			Valid, Conflicting customerCase
			Invalid            customerCase `json:"invalid_customer"`
			Untouched          customerCase `json:"untouched_tags"`
		} `json:"customer_identity"`
		Admission admissionCase `json:"admission_request"`
		Measured  admissionCase `json:"measured_admission_request"`
	}
	fixture(t, "lifecycle.json", &data)
	nonEmpty(t, len(data.Admission.Keys), len(data.Identity.Valid.Expected), len(data.Identity.Untouched.Expected))
	for name, item := range map[string]customerCase{"valid": data.Identity.Valid, "untouched": data.Identity.Untouched} {
		tags, err := identity(nil, ReserveOptions{Tags: item.Tags, Customer: item.Customer})
		if err != nil || !maps.Equal(tags, item.Expected) {
			t.Errorf("%s: got %v (%v)", name, tags, err)
		}
	}
	for name, item := range map[string]customerCase{"conflicting": data.Identity.Conflicting, "invalid": data.Identity.Invalid} {
		if _, err := identity(nil, ReserveOptions{Tags: item.Tags, Customer: item.Customer}); !errors.Is(err, ErrInvalid) {
			t.Errorf("%s: got %v", name, err)
		}
	}
	check := func(spec admissionCase, bound Bound) map[string]any {
		t.Helper()
		tags, err := identity(nil, ReserveOptions{Tags: spec.Tags, Customer: &spec.Customer})
		if err != nil || !maps.Equal(tags, spec.ExpectedTags) {
			t.Errorf("admission tags: got %v (%v)", tags, err)
		}
		body := admissionRequest{
			reservationID: spec.ReservationID, logicalCallID: spec.LogicalCallID, tags: tags, customer: &spec.Customer,
			bound: bound, lease: time.Duration(spec.Lease) * time.Second,
		}.body()
		slices.Sort(spec.Keys)
		if keys := slices.Sorted(maps.Keys(body)); !slices.Equal(keys, spec.Keys) {
			t.Errorf("admission keys: got %v, want %v", keys, spec.Keys)
		}
		if encoded, err := canonical.Encode(body); err != nil || !strings.Contains(string(encoded), spec.Contains) {
			t.Errorf("admission body: got %s (%v)", encoded, err)
		}
		return body
	}
	spec := data.Admission
	nonEmpty(t, len(spec.Contains), len(data.Measured.Keys))
	check(spec, ManualBound(nano(t, spec.Bound), spec.Provider, spec.API, spec.Model))
	spec = data.Measured
	bound, err := RequestBound(spec.Provider, spec.API, []byte(`{"model":"`+spec.Model+`","max_tokens":64,"messages":[{"role":"user","content":"hello"}]}`))
	if err != nil {
		t.Fatal(err)
	}
	if body := check(spec, bound); !same(asJSON(t, body["measurements"]), decoded(t, spec.Measurements)) {
		t.Errorf("measurements: got %v", body["measurements"])
	}
}
