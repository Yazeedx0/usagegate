package usagegate

import (
	"bufio"
	"context"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"testing"
)

const crashEnv = "USAGEGATE_CRASH_TEST"

func TestMain(m *testing.M) {
	if url := os.Getenv(crashEnv); url != "" {
		crashWorker(url, os.Getenv(crashEnv+"_DIR"))
		return
	}
	os.Exit(m.Run())
}

// crashWorker leaves one reservation in each state and waits to be killed.
func crashWorker(url, dir string) {
	check := func(err error) {
		if err != nil {
			fmt.Println("error", err)
			os.Exit(1)
		}
	}
	client, err := New(Config{ServerURL: url, APIKey: "test-key", SpoolDir: dir, OnError: func(error) {}})
	check(err)
	reserve := func(name string) *Reservation {
		r, err := client.Reserve(context.Background(), chatBound(1000), ReserveOptions{})
		check(err)
		fmt.Println(name, r.ID())
		return r
	}
	reserve("admitted")
	_, err = reserve("dispatched").Begin(context.Background())
	check(err)
	settled := reserve("settled")
	check(settled.Run(context.Background(), RetryOptions{}, func(context.Context, *Attempt) error { return nil }))
	_, err = settled.Settle(Settlement{Usage: chatUsage(3, 4)})
	check(err)
	fmt.Println("ready -")
	select {}
}

func TestSuccessorRecoversAKilledProcess(t *testing.T) {
	server := newMeterServer(t)
	server.set(func(s *meterServer) { s.down = true }) // the worker cannot ship anything itself
	dir := t.TempDir()
	worker := exec.Command(os.Args[0])
	worker.Env = append(os.Environ(), crashEnv+"="+server.URL, crashEnv+"_DIR="+dir)
	output, err := worker.StdoutPipe()
	if err != nil {
		t.Fatal(err)
	}
	if err := worker.Start(); err != nil {
		t.Fatal(err)
	}
	ids := map[string]string{}
	for lines := bufio.NewScanner(output); ids["ready"] == "" && lines.Scan(); {
		var name, id string
		if _, err := fmt.Sscan(lines.Text(), &name, &id); err != nil || name == "error" {
			t.Fatalf("worker: %s", lines.Text())
		}
		ids[name] = id
	}

	server.set(func(s *meterServer) { s.down = false })
	early := newClient(t, server, func(c *Config) { c.SpoolDir = dir })
	flush(t, early)
	// The worker may ship its own facts by now, but nobody may release its reservations.
	if got := server.of("reservation_released"); len(got) != 0 {
		t.Fatalf("a live process was adopted: %v", got)
	}
	server.set(func(s *meterServer) { s.down = true })

	if err := worker.Process.Kill(); err != nil {
		t.Fatal(err)
	}
	_ = worker.Wait()
	server.set(func(s *meterServer) { s.down = false })
	successor := newClient(t, server, func(c *Config) { c.SpoolDir = dir })
	flush(t, successor)

	facts := map[string][]string{}
	for _, item := range server.of("") {
		id := item["reservation_id"].(string)
		facts[id] = append(facts[id], item["kind"].(string))
	}
	for name, want := range map[string][]string{
		"admitted":   {"reservation_released"},
		"dispatched": {"attempt_intent"},
		"settled":    {"attempt_intent", "attempt_finished", "reservation_settled"},
	} {
		if got := facts[ids[name]]; !slices.Equal(got, want) {
			t.Errorf("%s: got %v, want %v", name, got, want)
		}
	}
	evidence := server.of("reservation_released")[0]["evidence"].(map[string]any)
	if evidence["integrity_ok"] != true || evidence["gap_free"] != true || number(evidence["highest_local_seq"]) != 5 {
		t.Errorf("evidence: got %v", evidence)
	}
	if err := successor.Close(t.Context()); err != nil {
		t.Error(err)
	}
	if err := early.Close(t.Context()); err != nil {
		t.Error(err)
	}
	if left, _ := filepath.Glob(filepath.Join(dir, "go", "*")); len(left) != 0 {
		t.Errorf("files left behind: %v", left)
	}
}
