// Command openai-chat makes one budgeted chat completion with the official OpenAI SDK. It needs
// USAGEGATE_URL, USAGEGATE_API_KEY and OPENAI_API_KEY, and it calls the paid OpenAI API.
package main

import (
	"context"
	"errors"
	"fmt"
	"log"
	"os"
	"time"

	"github.com/openai/openai-go/v4"

	usagegate "github.com/Yazeedx0/usagegate/sdks/go"
	"github.com/Yazeedx0/usagegate/sdks/go/ugopenai"
)

func main() {
	if err := run(context.Background()); err != nil {
		log.Fatal(err)
	}
}

func run(ctx context.Context) (err error) {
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

	client := openai.NewClient(ugopenai.Options(ug, usagegate.GuardOptions{})...)
	ctx = usagegate.WithCall(ctx, usagegate.Call{
		ReserveOptions: usagegate.ReserveOptions{Tags: map[string]string{"team": "search"}, Customer: new("cust-A")},
		OnSettled:      func(settled usagegate.Settled) { log.Printf("cost evidence: %s", settled.Outcome) },
	})
	completion, err := client.Chat.Completions.New(ctx, openai.ChatCompletionNewParams{
		Model: openai.ChatModelGPT4oMini, MaxCompletionTokens: openai.Int(100),
		Messages: []openai.ChatCompletionMessageParamUnion{openai.UserMessage("Say hello.")},
	})
	var denied *usagegate.BudgetExceededError
	if errors.As(err, &denied) {
		return fmt.Errorf("the budget is used up, and the request was not sent: %w", err)
	}
	if err != nil {
		return err
	}
	fmt.Println(completion.Choices[0].Message.Content)
	return nil
}
