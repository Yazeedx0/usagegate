// Command go is the Go side of test_go.py. It runs one scenario against a real UsageGate server
// and prints JSON lines.
package main

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/url"
	"os"
	"strings"
	"sync"
	"time"

	"github.com/anthropics/anthropic-sdk-go"
	"github.com/anthropics/anthropic-sdk-go/option"

	usagegate "github.com/Yazeedx0/usagegate/sdks/go"
	"github.com/Yazeedx0/usagegate/sdks/go/uganthropic"
	"github.com/Yazeedx0/usagegate/sdks/go/usage"
)

type arguments struct {
	Mode     string            `json:"mode"`
	Server   string            `json:"server_url"`
	Key      string            `json:"api_key"`
	Spool    string            `json:"spool_dir"`
	Provider string            `json:"provider_url"`
	Tags     map[string]string `json:"tags"`
	Customer *string           `json:"customer"`
	Count    int               `json:"count"`
	Nano     int64             `json:"nano,string"`
	Timeout  int               `json:"timeout_seconds"`
	Requests []struct {
		Provider string          `json:"provider"`
		API      string          `json:"api"`
		Body     json.RawMessage `json:"body"`
		Response json.RawMessage `json:"response"`
	} `json:"requests"`
}

func main() {
	var args arguments
	check(json.Unmarshal([]byte(os.Args[1]), &args))
	config := usagegate.Config{
		ServerURL: args.Server, APIKey: args.Key, SpoolDir: args.Spool, Tags: args.Tags,
		AdmissionTimeout: time.Duration(args.Timeout) * time.Second,
		OnError:          func(err error) { fmt.Fprintln(os.Stderr, err) },
	}
	if args.Mode == "crash" {
		config.HTTPClient = &http.Client{Transport: withoutIngest{}}
	}
	client, err := usagegate.New(config)
	check(err)
	switch args.Mode {
	case "burst":
		burst(client, args)
	case "crash":
		crash(client)
	case "stream":
		stream(client, args)
	case "settle":
		settle(client, args)
	case "extend":
		r, err := client.Reserve(context.Background(), bound(args.Nano), usagegate.ReserveOptions{})
		check(err)
		check(r.Extend(context.Background(), time.Hour))
		emit(map[string]any{"id": r.ID()})
		check(r.Close())
	case "quote":
		quote(client, args)
	case "recover": // opening the client adopts what crashed processes left
	default:
		check(fmt.Errorf("unknown mode %q", args.Mode))
	}
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	check(client.Flush(ctx))
	check(client.Close(ctx))
	emit(map[string]any{"closed": true})
}

func check(err error) {
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}

func emit(value any) { check(json.NewEncoder(os.Stdout).Encode(value)) }

func bound(nano int64) usagegate.Bound {
	return usagegate.ManualBound(nano, usage.OpenAI, usage.ChatCompletions, "gpt-4o-mini")
}

// burst requests many reservations at once, reports them, and releases them on command.
func burst(client *usagegate.Client, args arguments) {
	lines := bufio.NewScanner(os.Stdin)
	expect := func(command string) {
		if !lines.Scan() || lines.Text() != command {
			check(fmt.Errorf("expected %q, got %q (%v)", command, lines.Text(), lines.Err()))
		}
	}
	emit(map[string]any{"waiting": true})
	expect("start")
	var mu sync.Mutex
	var group sync.WaitGroup
	var admitted []*usagegate.Reservation
	reasons, failures := map[string]int{}, []string{}
	for index := range args.Count {
		group.Go(func() {
			r, err := client.Reserve(context.Background(), bound(args.Nano), usagegate.ReserveOptions{
				Tags: map[string]string{"worker": "go", "index": fmt.Sprint(index)}, Customer: args.Customer,
			})
			mu.Lock()
			defer mu.Unlock()
			var exceeded *usagegate.BudgetExceededError
			switch {
			case err == nil:
				admitted = append(admitted, r)
			case errors.As(err, &exceeded):
				reasons[exceeded.Reason]++
			default:
				failures = append(failures, err.Error())
			}
		})
	}
	group.Wait()
	ids := []string{}
	for _, r := range admitted {
		ids = append(ids, r.ID())
	}
	emit(map[string]any{"ids": ids, "denied": reasons, "errors": failures})
	expect("release")
	for _, r := range admitted {
		check(r.Close())
	}
}

// crash leaves one reservation in each state, with every fact only in the spool, and waits for
// SIGKILL.
func crash(client *usagegate.Client) {
	ctx := context.Background()
	ids := map[string]string{}
	reserve := func(name string) *usagegate.Reservation {
		r, err := client.Reserve(ctx, bound(1_000_000), usagegate.ReserveOptions{})
		check(err)
		ids[name] = r.ID()
		return r
	}
	reserve("admitted")
	_, err := reserve("dispatched").Begin(ctx)
	check(err)
	settled := reserve("settled")
	check(settled.Run(ctx, usagegate.RetryOptions{}, func(context.Context, *usagegate.Attempt) error { return nil }))
	_, err = settled.Settle(usagegate.Settlement{HTTPStatus: 200, Usage: &usage.Record{
		Provider: usage.OpenAI, API: usage.ChatCompletions, Model: "gpt-4o-mini", Status: usage.Complete, Source: "response",
		Confirmed: usage.Quantities{"input.text": 400, "output.text": 200}, Attributes: map[string]string{"service_tier": "default"},
	}})
	check(err)
	emit(ids)
	select {}
}

// withoutIngest is a network on which only admissions reach the server.
type withoutIngest struct{}

func (withoutIngest) RoundTrip(request *http.Request) (*http.Response, error) {
	if strings.HasSuffix(request.URL.Path, "/v1/ingest") {
		return nil, errors.New("partitioned")
	}
	return http.DefaultTransport.RoundTrip(request)
}

// stream makes one streamed call with the official Anthropic SDK. The server computes its bound,
// unless the arguments have one.
func stream(client *usagegate.Client, args arguments) {
	target, err := url.Parse(args.Provider)
	check(err)
	sdk := anthropic.NewClient(append(
		uganthropic.Options(client, usagegate.GuardOptions{Hosts: map[string]string{target.Host: usage.Anthropic}}),
		option.WithAPIKey("fake"), option.WithBaseURL(args.Provider))...)
	result := map[string]any{}
	call := usagegate.Call{OnSettled: func(settled usagegate.Settled) {
		result["outcome"], result["id"] = settled.Outcome, settled.ReservationID
	}}
	if args.Nano > 0 {
		estimate := usagegate.ManualBound(args.Nano, usage.Anthropic, usage.Messages, "claude-3-5-haiku-latest")
		call.Bound = &estimate
	}
	events := sdk.Messages.NewStreaming(usagegate.WithCall(context.Background(), call), anthropic.MessageNewParams{
		Model: "claude-3-5-haiku-latest", MaxTokens: 64,
		Messages: []anthropic.MessageParam{anthropic.NewUserMessage(anthropic.NewTextBlock("hello"))},
	})
	message := anthropic.Message{}
	for events.Next() {
		check(message.Accumulate(events.Current()))
	}
	if err := events.Err(); err != nil {
		result["error"] = err.Error()
	}
	check(events.Close())
	if len(message.Content) > 0 {
		result["text"] = message.Content[0].Text
	}
	emit(result)
}

// settle reserves each request with the bound of the server, and settles it with the response.
func settle(client *usagegate.Client, args arguments) {
	ctx := context.Background()
	calls := []map[string]any{}
	for _, request := range args.Requests {
		measured, err := usagegate.RequestBound(request.Provider, request.API, request.Body)
		check(err)
		r, err := client.Reserve(ctx, measured, usagegate.ReserveOptions{})
		check(err)
		check(r.Run(ctx, usagegate.RetryOptions{}, func(context.Context, *usagegate.Attempt) error { return nil }))
		report, err := usage.FromResponse(request.Provider, request.API, request.Response)
		check(err)
		outcome, err := r.Settle(usagegate.Settlement{HTTPStatus: 200, Report: report})
		check(err)
		calls = append(calls, map[string]any{"id": r.ID(), "bound": fmt.Sprint(r.Bound().Nano), "quality": r.Bound().Quality(), "outcome": outcome})
	}
	emit(calls)
}

func quote(client *usagegate.Client, args arguments) {
	quotes := []map[string]any{}
	for _, request := range args.Requests {
		q, err := client.Quote(request.Provider, request.API, request.Body)
		if err != nil {
			quotes = append(quotes, map[string]any{"error": err.Error()})
			continue
		}
		quotes = append(quotes, map[string]any{
			"hold": fmt.Sprint(q.HoldNano), "quality": q.Quality, "model": q.Model, "reasons": q.Reasons,
		})
	}
	emit(quotes)
}
