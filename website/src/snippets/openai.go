package main

import (
	"context"
	"errors"
	"fmt"
	"log"
	"os"

	"github.com/openai/openai-go/v4"

	usagegate "github.com/Yazeedx0/usagegate/sdks/go" // +
	"github.com/Yazeedx0/usagegate/sdks/go/ugopenai"   // +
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

	options := ugopenai.Options(ug, usagegate.GuardOptions{}) // +
	client := openai.NewClient(options...)                     // +
	ctx = usagegate.WithCall(ctx, usagegate.Call{            // +
		ReserveOptions: usagegate.ReserveOptions{ // +
			Tags: map[string]string{"project": "ai-tutor"}, // +
		}, // +
	}) // +

	reply, err := client.Chat.Completions.New(ctx, openai.ChatCompletionNewParams{
		Model:               openai.ChatModelGPT4oMini,
		MaxCompletionTokens: openai.Int(256),
		Messages: []openai.ChatCompletionMessageParamUnion{
			openai.UserMessage("Explain compound interest."),
		},
	})
	var denied *usagegate.BudgetExceededError // +
	if errors.As(err, &denied) {               // +
		log.Fatal("the budget is used up, and nothing was sent") // +
	} // +
	if err != nil {
		log.Fatal(err)
	}
	fmt.Println(reply.Choices[0].Message.Content)
}
