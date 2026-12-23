package main

import (
	"context"
	"errors"
	"fmt"
	"log"
	"os"

	"github.com/anthropics/anthropic-sdk-go"

	usagegate "github.com/Yazeedx0/usagegate/sdks/go"  // +
	"github.com/Yazeedx0/usagegate/sdks/go/uganthropic" // +
)

func main() {
	ctx := context.Background()
	ug, err := usagegate.New(usagegate.Config{ // +
		ServerURL: "http://127.0.0.1:8491",         // +
		APIKey:    os.Getenv("USAGEGATE_API_KEY"), // +
		SpoolDir:  "./spool",                       // +
	}) // +
	if err != nil { // +
		log.Fatal(err) // +
	} // +
	defer ug.Close(ctx) // +

	options := uganthropic.Options(ug, usagegate.GuardOptions{}) // +
	client := anthropic.NewClient(options...)                     // +
	ctx = usagegate.WithCall(ctx, usagegate.Call{               // +
		ReserveOptions: usagegate.ReserveOptions{ // +
			Tags: map[string]string{"project": "ai-tutor"}, // +
		}, // +
	}) // +

	reply, err := client.Messages.New(ctx, anthropic.MessageNewParams{
		Model:     "claude-haiku-4-5",
		MaxTokens: 256,
		Messages: []anthropic.MessageParam{
			anthropic.NewUserMessage(anthropic.NewTextBlock("Explain compound interest.")),
		},
	})
	var denied *usagegate.BudgetExceededError // +
	if errors.As(err, &denied) {               // +
		log.Fatal("the budget is used up, and nothing was sent") // +
	} // +
	if err != nil {
		log.Fatal(err)
	}
	fmt.Println(reply.Content[0].Text)
}
