// Command custom-provider budgets a call that the guard does not know, with a bound chosen by the
// caller. It needs USAGEGATE_URL and USAGEGATE_API_KEY. The "provider" runs in this process.
package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"net/http"
	"net/http/httptest"
	"os"
	"time"

	usagegate "github.com/Yazeedx0/usagegate/sdks/go"
	"github.com/Yazeedx0/usagegate/sdks/go/money"
	"github.com/Yazeedx0/usagegate/sdks/go/usage"
)

func main() {
	provider := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		fmt.Fprint(w, `{"input":12,"output":5}`)
	}))
	defer provider.Close()
	if err := run(context.Background(), provider.URL); err != nil {
		log.Fatal(err)
	}
}

func run(ctx context.Context, provider string) (err error) {
	ug, err := usagegate.New(usagegate.Config{
		ServerURL: os.Getenv("USAGEGATE_URL"), APIKey: os.Getenv("USAGEGATE_API_KEY"),
		SpoolDir: "usagegate-spool", // use a persistent directory in production
	})
	if err != nil {
		return err
	}
	defer func() {
		closing, cancel := context.WithTimeout(context.Background(), 10*time.Second)
		defer cancel()
		err = errors.Join(err, ug.Close(closing))
	}()

	limit, err := money.FromUSD("0.01") // the most one attempt can cost
	if err != nil {
		return err
	}
	// Provider, API and model name the prices that the server settles with.
	bound := usagegate.ManualBound(limit, usage.OpenAI, usage.ChatCompletions, "gpt-4o-mini")
	reservation, err := ug.Reserve(ctx, bound, usagegate.ReserveOptions{Tags: map[string]string{"team": "search"}})
	if err != nil {
		return err // nothing was sent
	}
	defer func() { err = errors.Join(err, reservation.Close()) }()

	var reported struct{ Input, Output int64 }
	var status int
	retries := usagegate.RetryOptions{Profile: usagegate.OpenAIRetry, MaxRetries: 2}
	err = reservation.Run(ctx, retries, func(ctx context.Context, _ *usagegate.Attempt) error {
		request, err := http.NewRequestWithContext(ctx, http.MethodPost, provider, nil)
		if err != nil {
			return err
		}
		response, err := http.DefaultClient.Do(request)
		if err != nil {
			return err
		}
		defer response.Body.Close()
		status = response.StatusCode
		if status != http.StatusOK {
			return &usagegate.ProviderError{Failure: usagegate.Failure{Status: status, Header: response.Header}}
		}
		return json.NewDecoder(response.Body).Decode(&reported)
	})
	if err != nil {
		return err
	}
	outcome, err := reservation.Settle(usagegate.Settlement{HTTPStatus: status, Usage: &usage.Record{
		Provider: usage.OpenAI, API: usage.ChatCompletions, Model: "gpt-4o-mini", Status: usage.Complete, Source: "response",
		Confirmed:  usage.Quantities{"input.text": reported.Input, "output.text": reported.Output},
		Attributes: map[string]string{"service_tier": "default"},
	}})
	if err != nil {
		return err
	}
	fmt.Println("settled:", outcome)
	return nil
}
