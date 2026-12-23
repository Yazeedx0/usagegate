package spool

import (
	"bytes"
	"compress/gzip"
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/Yazeedx0/usagegate/sdks/go/internal/fact"
	"github.com/Yazeedx0/usagegate/sdks/go/internal/uuid7"
)

// inbox accepts facts, or answers with a fixed response.
type inbox struct {
	mu     sync.Mutex
	facts  []map[string]any
	answer func(w http.ResponseWriter) bool // returns true if it answered
	calls  int
}

func (i *inbox) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	i.mu.Lock()
	defer i.mu.Unlock()
	i.calls++
	if i.answer != nil && i.answer(w) {
		return
	}
	reader, err := gzip.NewReader(r.Body)
	if err != nil {
		w.WriteHeader(http.StatusBadRequest)
		return
	}
	var facts []map[string]any
	if err := json.NewDecoder(reader).Decode(&facts); err != nil {
		w.WriteHeader(http.StatusBadRequest)
		return
	}
	i.facts = append(i.facts, facts...)
	last := facts[len(facts)-1]
	_ = json.NewEncoder(w).Encode(map[string]any{"instance_id": last["instance_id"], "local_seq": last["local_seq"]})
}

func (i *inbox) received() []map[string]any {
	i.mu.Lock()
	defer i.mu.Unlock()
	return i.facts
}

type reports struct {
	mu   sync.Mutex
	errs []error
}

func (r *reports) add(err error) {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.errs = append(r.errs, err)
}

func (r *reports) contain(target error) bool {
	r.mu.Lock()
	defer r.mu.Unlock()
	for _, err := range r.errs {
		if errors.Is(err, target) {
			return true
		}
	}
	return false
}

func start(t *testing.T, dir string, server *inbox) (*Spool, *reports) {
	t.Helper()
	return startWith(t, dir, server)
}

func startWith(t *testing.T, dir string, server http.Handler) (*Spool, *reports) {
	t.Helper()
	listener := httptest.NewServer(server)
	t.Cleanup(listener.Close)
	var problems reports
	s, err := Open(Options{
		Dir: dir, MaxBytes: DefaultBytes, URL: listener.URL, APIKey: "k", HTTP: http.DefaultClient, Report: problems.add, Now: time.Now,
	})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		ctx, cancel := context.WithCancel(context.Background())
		cancel()
		_ = s.Close(ctx)
	})
	return s, &problems
}

func intent(id string) fact.Fact {
	return fact.New(fact.AttemptIntent, id, 1, time.Now()).Intent(1, uuid7.New())
}

func settledFact(id string) fact.Fact {
	return fact.New(fact.ReservationSettled, id, 2, time.Now()).Settled(1, nil)
}

func flushSpool(t *testing.T, s *Spool) {
	t.Helper()
	ctx, cancel := context.WithTimeout(t.Context(), 10*time.Second)
	defer cancel()
	if err := s.Flush(ctx); err != nil {
		t.Fatal(err)
	}
}

// abandoned leaves a file as a killed process would: locked by nobody, not retired.
func abandoned(t *testing.T, dir string, work func(*store)) string {
	t.Helper()
	if err := os.MkdirAll(filepath.Join(dir, subdirectory), directoryPerms); err != nil {
		t.Fatal(err)
	}
	path := filepath.Join(dir, subdirectory, uuid7.New()+fileSuffix)
	s, _, err := open(path, "go-dead", DefaultBytes)
	if err != nil {
		t.Fatal(err)
	}
	work(s)
	if err := s.close(false); err != nil {
		t.Fatal(err)
	}
	return path
}

func must(t *testing.T, err error) {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
}

func TestPragmasOfAnOpenSpool(t *testing.T) {
	abandoned(t, t.TempDir(), func(s *store) {
		for pragma, want := range map[string]string{
			"journal_mode": "wal", "synchronous": "2", "fullfsync": "1", "checkpoint_fullfsync": "1",
		} {
			var got string
			if err := s.db.QueryRow("PRAGMA " + pragma).Scan(&got); err != nil || got != want {
				t.Errorf("%s: got %s (%v)", pragma, got, err)
			}
		}
	})
}

// TestSpoolOfAnEarlierRelease ships a file that the SDK wrote when it still interpreted the usage
// itself: complete calls with a "usage", and one that the process did not finish.
func TestSpoolOfAnEarlierRelease(t *testing.T) {
	old, err := os.ReadFile(filepath.Join("testdata", "spool-v0.1.0-usage.sqlite3"))
	must(t, err)
	dir := t.TempDir()
	must(t, os.MkdirAll(filepath.Join(dir, subdirectory), directoryPerms))
	path := filepath.Join(dir, subdirectory, uuid7.New()+fileSuffix)
	must(t, os.WriteFile(path, old, 0o600))
	s, _, err := open(path, "unused", DefaultBytes)
	must(t, err)
	written, _, err := s.batch()
	must(t, err)
	must(t, s.close(false))
	if text := string(written); strings.Count(text, `"usage":{"api"`) != 2 || strings.Contains(text, `"v":2`) {
		t.Fatalf("the file has %s", text)
	}

	var shipped []byte
	server := &inbox{}
	spool, problems := startWith(t, dir, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, err := io.ReadAll(r.Body)
		if err != nil {
			t.Error(err)
		}
		reader, err := gzip.NewReader(bytes.NewReader(body))
		if err != nil {
			t.Error(err)
			return
		}
		if shipped, err = io.ReadAll(reader); err != nil {
			t.Error(err)
		}
		r.Body = io.NopCloser(bytes.NewReader(body))
		server.ServeHTTP(w, r)
	}))
	flushSpool(t, spool)
	if !bytes.Equal(shipped, written) || len(server.received()) != 9 || len(problems.errs) != 0 {
		t.Errorf("shipped %s\nwant %s\n(%v)", shipped, written, problems.errs)
	}
	if _, err := os.Stat(path); !errors.Is(err, os.ErrNotExist) {
		t.Errorf("the empty file is still there: %v", err)
	}
}

func TestFullSpoolRefusesNewWorkButRecordsResults(t *testing.T) {
	abandoned(t, t.TempDir(), func(s *store) {
		must(t, s.append(intent("a")))
		s.maxBytes = 1
		if err := s.track("b"); !errors.Is(err, ErrFull) {
			t.Errorf("track: got %v", err)
		}
		if err := s.append(intent("b")); !errors.Is(err, ErrFull) {
			t.Errorf("intent: got %v", err)
		}
		must(t, s.append(settledFact("a")))
		if count, err := s.counts(); err != nil || count != (counts{queued: 2}) {
			t.Errorf("got %+v (%v)", count, err)
		}
	})
}

func TestAppendIsAtomic(t *testing.T) {
	abandoned(t, t.TempDir(), func(s *store) {
		must(t, s.track("a"))
		oversized := fact.New(fact.AttemptFinished, "a", 1, time.Now())
		oversized = oversized.Finished(fact.Finish{AttemptNo: 1, Outcome: "uncertain", IntentID: strings.Repeat("x", maxBatchBytes)})
		if err := s.append(intent("a"), oversized); err == nil {
			t.Fatal("expected an error")
		}
		if count, err := s.counts(); err != nil || count != (counts{waiting: 1}) {
			t.Errorf("got %+v (%v)", count, err)
		}
		must(t, s.append(intent("a")))
		body, end, err := s.batch()
		if err != nil || end != 1 || !strings.Contains(string(body), `"local_seq":1`) {
			t.Errorf("got %d %s (%v)", end, body, err)
		}
	})
}

func TestBatchesStayWithinTheServerLimits(t *testing.T) {
	abandoned(t, t.TempDir(), func(s *store) {
		facts := make([]fact.Fact, maxBatchFacts+5)
		for i := range facts {
			facts[i] = fact.New(fact.ReservationSettled, uuid7.New(), 1, time.Now()).Settled(1, map[string]string{"k": strings.Repeat("v", 2000)})
		}
		must(t, s.append(facts...))
		total := 0
		for {
			body, end, err := s.batch()
			must(t, err)
			if end == 0 {
				break
			}
			var items []json.RawMessage
			must(t, json.Unmarshal(body, &items))
			if len(body) > maxBatchBytes || len(items) > maxBatchFacts {
				t.Errorf("batch of %d facts and %d bytes", len(items), len(body))
			}
			total += len(items)
			must(t, s.acknowledge(end))
		}
		if total != len(facts) {
			t.Errorf("shipped %d facts", total)
		}
	})
}

func TestShippingSurvivesOutagesAndBadAcknowledgements(t *testing.T) {
	round := 0
	server := &inbox{}
	server.answer = func(w http.ResponseWriter) bool {
		round++
		switch round {
		case 1:
			w.WriteHeader(http.StatusServiceUnavailable)
		case 2:
			_, _ = io.WriteString(w, `{"instance_id":"someone-else","local_seq":1}`)
		default:
			return false
		}
		return true
	}
	s, problems := start(t, t.TempDir(), server)
	must(t, s.Append(intent("a")))
	flushSpool(t, s)
	if got := server.received(); len(got) != 1 || server.calls != 3 {
		t.Errorf("%d calls delivered %v", server.calls, got)
	}
	if len(problems.errs) != 2 {
		t.Errorf("reported %v", problems.errs)
	}
}

func TestFlushReportsUnacknowledgedFacts(t *testing.T) {
	server := &inbox{answer: func(w http.ResponseWriter) bool { w.WriteHeader(http.StatusInternalServerError); return true }}
	dir := t.TempDir()
	s, _ := start(t, dir, server)
	must(t, s.Append(intent("a")))
	ctx, cancel := context.WithTimeout(t.Context(), 200*time.Millisecond)
	defer cancel()
	if err := s.Close(ctx); !errors.Is(err, context.DeadlineExceeded) || !strings.Contains(err.Error(), "adopt") {
		t.Errorf("got %v", err)
	}
	server.mu.Lock()
	server.answer = nil
	server.mu.Unlock()
	next, _ := start(t, dir, server)
	flushSpool(t, next)
	if got := server.received(); len(got) != 1 {
		t.Errorf("the successor delivered %v", got)
	}
}

func TestAdoptionReleasesOnlyUndispatchedReservations(t *testing.T) {
	dir := t.TempDir()
	path := abandoned(t, dir, func(s *store) {
		must(t, s.track("waiting"))
		must(t, s.track("dispatched"))
		must(t, s.append(intent("dispatched")))
	})
	server := &inbox{}
	s, problems := start(t, dir, server)
	flushSpool(t, s)
	got := server.received()
	if len(got) != 2 || got[1]["kind"] != "reservation_released" || got[1]["reservation_id"] != "waiting" {
		t.Fatalf("got %v", got)
	}
	evidence := got[1]["evidence"].(map[string]any)
	if evidence["spool_instance_id"] != "go-dead" || evidence["highest_local_seq"] != 2.0 {
		t.Errorf("evidence: got %v", evidence)
	}
	if _, err := os.Stat(path); !errors.Is(err, os.ErrNotExist) || len(problems.errs) != 0 {
		t.Errorf("the adopted file was not retired: %v, %v", err, problems.errs)
	}
}

func TestDamagedSpoolsAreReportedAndKept(t *testing.T) {
	for name, damage := range map[string]func(*testing.T, string){
		"missing fact": func(t *testing.T, path string) {
			s, _, err := open(path, "", DefaultBytes)
			must(t, err)
			_, err = s.db.Exec("DELETE FROM queue WHERE seq = 2")
			must(t, err)
			must(t, s.close(false))
		},
		"overwritten file": func(t *testing.T, path string) {
			content, err := os.ReadFile(path)
			must(t, err)
			for i := 100; i < len(content); i++ {
				content[i] = 0x5a
			}
			must(t, os.WriteFile(path, content, 0o600))
		},
	} {
		t.Run(name, func(t *testing.T) {
			dir := t.TempDir()
			path := abandoned(t, dir, func(s *store) {
				must(t, s.track("waiting"))
				must(t, s.append(intent("a"), intent("b"), intent("c")))
			})
			damage(t, path)
			server := &inbox{}
			s, problems := start(t, dir, server)
			must(t, s.Append(intent("d"))) // the damage of another file does not stop this process
			flushSpool(t, s)
			if got := server.received(); len(got) != 1 {
				t.Errorf("shipped %v", got)
			}
			if !problems.contain(ErrDamaged) {
				t.Errorf("reported %v", problems.errs)
			}
			if _, err := os.Stat(path); err != nil {
				t.Errorf("the evidence is gone: %v", err)
			}
		})
	}
}

func TestForeignSpoolsAreIgnored(t *testing.T) {
	dir := t.TempDir()
	must(t, os.MkdirAll(filepath.Join(dir, subdirectory), directoryPerms))
	foreign := []string{filepath.Join(dir, "a.spool.sqlite3"), filepath.Join(dir, subdirectory, "b.spool.sqlite3")}
	for _, path := range foreign {
		must(t, os.WriteFile(path, []byte("python"), 0o600))
	}
	s, problems := start(t, dir, &inbox{})
	flushSpool(t, s)
	must(t, s.Close(t.Context()))
	for _, path := range foreign {
		if content, err := os.ReadFile(path); err != nil || string(content) != "python" {
			t.Errorf("%s: %q (%v)", path, content, err)
		}
	}
	if len(problems.errs) != 0 {
		t.Errorf("reported %v", problems.errs)
	}
	if left, _ := filepath.Glob(filepath.Join(dir, subdirectory, "*"+fileSuffix+"*")); len(left) != 0 {
		t.Errorf("a clean spool was not retired: %v", left)
	}
	if ownGlobbedByPython, _ := filepath.Match("*.spool.sqlite3", "x"+fileSuffix); ownGlobbedByPython {
		t.Error("other SDKs would adopt the files of this one")
	}
}

func TestConcurrentAppendsAreGapFree(t *testing.T) {
	server := &inbox{}
	s, _ := start(t, t.TempDir(), server)
	var group sync.WaitGroup
	for range 50 {
		group.Go(func() {
			id := uuid7.New()
			if err := errors.Join(s.Track(id), s.Append(intent(id)), s.Append(settledFact(id))); err != nil {
				t.Error(err)
			}
		})
	}
	group.Wait()
	flushSpool(t, s)
	got := server.received()
	for i, item := range got {
		if item["local_seq"] != float64(i+1) {
			t.Fatalf("fact %d has number %v", i, item["local_seq"])
		}
	}
	if len(got) != 100 {
		t.Errorf("delivered %d facts", len(got))
	}
}
