// Command anthropic-stream streams one budgeted message with the official Anthropic SDK. It needs
// USAGEGATE_URL, USAGEGATE_API_KEY and ANTHROPIC_API_KEY, and it calls the paid Anthropic API.
package main

import (
	"context"
	"errors"
	"fmt"
	"log"
	"os"
	"time"

	"github.com/anthropics/anthropic-sdk-go"

	usagegate "github.com/Yazeedx0/usagegate/sdks/go"
	"github.com/Yazeedx0/usagegate/sdks/go/uganthropic"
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

	client := anthropic.NewClient(uganthropic.Options(ug, usagegate.GuardOptions{})...)
	stream := client.Messages.NewStreaming(ctx, anthropic.MessageNewParams{
		Model: "claude-haiku-4-5", MaxTokens: 100,
		Messages: []anthropic.MessageParam{anthropic.NewUserMessage(anthropic.NewTextBlock("Say hello."))},
	})
	defer stream.Close() // settles the call, also if the loop ends early
	for stream.Next() {
		if text := stream.Current().Delta.Text; text != "" {
			fmt.Print(text)
		}
	}
	fmt.Println()
	return stream.Err()
}
