package spool

import (
	"bytes"
	"compress/gzip"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/Yazeedx0/usagegate/sdks/go/internal/fact"
	"github.com/Yazeedx0/usagegate/sdks/go/internal/uuid7"
)

const (
	idleInterval   = 500 * time.Millisecond
	minBackoff     = 500 * time.Millisecond
	maxBackoff     = time.Minute
	shipTimeout    = 30 * time.Second
	adoptInterval  = time.Minute
	maxResponse    = 64 << 10
	subdirectory   = "go"
	directoryPerms = 0o700
)

// Options configures a spool.
type Options struct {
	// Dir is the spool directory. Files go into its "go" subdirectory, because the file formats of
	// the SDKs differ and each SDK must adopt only its own.
	Dir      string
	MaxBytes int64
	URL      string // the server's base URL
	APIKey   string
	HTTP     *http.Client
	// Report receives problems that no call can return: shipping failures and damaged files.
	Report func(error)
	Now    func() time.Time
}

// Spool is the durable outbox of one client process.
type Spool struct {
	options Options
	dir     string
	own     *store

	wake chan struct{}
	stop context.CancelFunc
	done chan struct{}

	mu       sync.Mutex
	adopted  []*store
	reported map[string]bool
	progress *sync.Cond // signals the end of a shipping round
	rounds   uint64
	pending  int64 // unacknowledged facts after the last round
	lastErr  error
	closing  bool
}

// Open creates this process's spool, adopts the spools of dead predecessors and starts shipping.
func Open(options Options) (*Spool, error) {
	if options.MaxBytes < MinBytes {
		return nil, fmt.Errorf("the spool needs at least %d bytes", MinBytes)
	}
	dir, err := filepath.Abs(filepath.Join(options.Dir, subdirectory))
	if err != nil {
		return nil, err
	}
	if err := os.MkdirAll(dir, directoryPerms); err != nil {
		return nil, err
	}
	if err := syncDir(filepath.Dir(dir)); err != nil {
		return nil, err
	}
	instance := "go-" + uuid7.New()
	own, _, err := open(filepath.Join(dir, instance+fileSuffix), instance, options.MaxBytes)
	if err != nil {
		return nil, err
	}
	ctx, stop := context.WithCancel(context.Background())
	s := &Spool{
		options: options, dir: dir, own: own, reported: map[string]bool{},
		wake: make(chan struct{}, 1), stop: stop, done: make(chan struct{}),
	}
	s.progress = sync.NewCond(&s.mu)
	if warning := networkFileSystem(dir); warning != "" {
		s.report(errors.New(warning))
	}
	s.adopt()
	go s.ship(ctx)
	return s, nil
}

// Track durably records a reservation id before the server may admit it.
func (s *Spool) Track(reservationID string) error { return s.own.track(reservationID) }

// Append durably stores facts, in order, in one transaction.
func (s *Spool) Append(facts ...fact.Fact) error {
	if err := s.own.append(facts...); err != nil {
		return err
	}
	select {
	case s.wake <- struct{}{}:
	default:
	}
	return nil
}

func (s *Spool) report(err error) {
	if s.options.Report != nil {
		s.options.Report(err)
	}
}

// adopt takes over the spool files of processes that no longer hold their lock.
func (s *Spool) adopt() {
	paths, err := filepath.Glob(filepath.Join(escapeGlob(s.dir), "*"+fileSuffix))
	if err != nil {
		s.report(err)
		return
	}
	for _, path := range paths {
		if path == s.own.path || s.holds(path) {
			continue
		}
		if err := s.adoptFile(path); err != nil && !s.reported[path] {
			s.reported[path] = true
			s.report(fmt.Errorf("spool %s was not adopted: %w", path, err))
		}
	}
}

func (s *Spool) holds(path string) bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	for _, item := range s.adopted {
		if item.path == path {
			return true
		}
	}
	return false
}

func (s *Spool) adoptFile(path string) error {
	adopted, busy, err := open(path, "", s.options.MaxBytes)
	switch {
	case busy:
		return nil // its process is alive
	case errors.Is(err, os.ErrNotExist):
		_ = os.Remove(path + lockSuffix)
		return nil
	case errors.Is(err, errUnborn):
		return remove(path)
	case err != nil:
		return err
	}
	if err := adopted.releaseWaiting(s.options.Now()); err != nil {
		return errors.Join(err, adopted.close(false))
	}
	s.mu.Lock()
	s.adopted = append(s.adopted, adopted)
	s.mu.Unlock()
	return nil
}

func escapeGlob(path string) string {
	return strings.NewReplacer(`\`, `\\`, `*`, `\*`, `?`, `\?`, `[`, `\[`).Replace(path)
}

// ------------------------------------------------------------------ shipping

func (s *Spool) ship(ctx context.Context) {
	defer close(s.done)
	backoff := time.Duration(0)
	nextAdoption := time.Now().Add(adoptInterval)
	for {
		retryAfter, err := s.round(ctx)
		if ctx.Err() != nil {
			return
		}
		wait := idleInterval
		if err != nil {
			backoff = min(max(2*backoff, minBackoff), maxBackoff)
			wait = max(backoff, retryAfter)
		} else {
			backoff = 0
		}
		timer := time.NewTimer(wait)
		wake := s.wake
		if err != nil {
			wake = nil // new facts must not shorten the backoff
		}
		select {
		case <-ctx.Done():
			timer.Stop()
			return
		case <-wake:
			timer.Stop()
		case <-timer.C:
		}
		if time.Now().After(nextAdoption) {
			s.adopt()
			nextAdoption = time.Now().Add(adoptInterval)
		}
	}
}

// round ships everything that is queued, and retires adopted files that are empty.
func (s *Spool) round(ctx context.Context) (retryAfter time.Duration, failed error) {
	s.mu.Lock()
	stores := append([]*store{s.own}, s.adopted...)
	previous := s.lastErr
	s.mu.Unlock()
	var kept []*store
	var pending int64
	for i, item := range stores {
		if failed == nil {
			retryAfter, failed = s.drain(ctx, item)
		}
		count, err := item.counts()
		if err != nil {
			failed = errors.Join(failed, err)
		}
		pending += count.queued
		if i == 0 {
			continue
		}
		// The reservations of a dead process that were dispatched but not settled stay on the
		// server, which resolves them; nothing in the file can add to that.
		if err == nil && count.queued == 0 {
			if err := item.close(true); err != nil {
				s.report(fmt.Errorf("spool %s was not removed: %w", item.path, err))
			}
			continue
		}
		kept = append(kept, item)
	}
	if failed != nil && ctx.Err() == nil && (previous == nil || previous.Error() != failed.Error()) {
		s.report(fmt.Errorf("facts are kept in the spool until the server accepts them: %w", failed))
	}
	s.mu.Lock()
	s.adopted, s.pending, s.lastErr = kept, pending, failed
	s.rounds++
	s.progress.Broadcast()
	s.mu.Unlock()
	return retryAfter, failed
}

func (s *Spool) drain(ctx context.Context, from *store) (time.Duration, error) {
	for {
		body, end, err := from.batch()
		if err != nil || end == 0 {
			return 0, err
		}
		if retryAfter, err := s.post(ctx, from.instance, body, end); err != nil {
			return retryAfter, err
		}
		if err := from.acknowledge(end); err != nil {
			return 0, err
		}
	}
}

func (s *Spool) post(ctx context.Context, instance string, body []byte, end int64) (time.Duration, error) {
	var compressed bytes.Buffer
	writer := gzip.NewWriter(&compressed)
	if _, err := writer.Write(body); err != nil {
		return 0, err
	}
	if err := writer.Close(); err != nil {
		return 0, err
	}
	ctx, cancel := context.WithTimeout(ctx, shipTimeout)
	defer cancel()
	request, err := http.NewRequestWithContext(ctx, http.MethodPost, s.options.URL+"/v1/ingest", &compressed)
	if err != nil {
		return 0, err
	}
	request.Header.Set("Authorization", "Bearer "+s.options.APIKey)
	request.Header.Set("Content-Type", "application/json")
	request.Header.Set("Content-Encoding", "gzip")
	response, err := s.options.HTTP.Do(request)
	if err != nil {
		return 0, err
	}
	defer response.Body.Close()
	reply, err := io.ReadAll(io.LimitReader(response.Body, maxResponse))
	if err != nil {
		return 0, err
	}
	if response.StatusCode != http.StatusOK {
		seconds, _ := strconv.Atoi(response.Header.Get("Retry-After"))
		return min(time.Duration(max(seconds, 0))*time.Second, maxBackoff),
			fmt.Errorf("ingest answered HTTP %d", response.StatusCode)
	}
	var ack struct {
		InstanceID string `json:"instance_id"`
		LocalSeq   int64  `json:"local_seq"`
	}
	if err := json.Unmarshal(reply, &ack); err != nil || ack.InstanceID != instance || ack.LocalSeq != end {
		return 0, errors.New("ingest sent an acknowledgement that does not match the batch")
	}
	return 0, nil
}

// Flush waits until every fact stored so far is acknowledged by the server.
func (s *Spool) Flush(ctx context.Context) error {
	defer context.AfterFunc(ctx, func() {
		s.mu.Lock()
		s.progress.Broadcast()
		s.mu.Unlock()
	})()
	s.mu.Lock()
	defer s.mu.Unlock()
	start := s.rounds
	for {
		// The round in progress may have read the queue before the caller's last fact, so only
		// a round that started later counts.
		if s.rounds >= start+2 && s.pending == 0 && s.lastErr == nil {
			return nil
		}
		if s.closing {
			return ErrClosed
		}
		if err := ctx.Err(); err != nil {
			return errors.Join(fmt.Errorf("%d facts are not acknowledged", s.pending), err, s.lastErr)
		}
		select {
		case s.wake <- struct{}{}:
		default:
		}
		s.progress.Wait()
	}
}

// Close ships what it can until ctx ends and releases the files. Facts that remain are safe: the
// next process that uses the directory adopts them.
func (s *Spool) Close(ctx context.Context) error {
	flushed := s.Flush(ctx)
	s.mu.Lock()
	if s.closing {
		s.mu.Unlock()
		<-s.done
		return nil
	}
	s.closing = true
	s.progress.Broadcast()
	s.mu.Unlock()
	s.stop()
	<-s.done
	count, err := s.own.counts()
	clean := err == nil && count == counts{}
	unshipped := count.queued
	failed := errors.Join(err, s.own.close(clean))
	for _, item := range s.adopted {
		count, err := item.counts()
		unshipped += count.queued
		failed = errors.Join(failed, err, item.close(false))
	}
	if unshipped > 0 {
		failed = errors.Join(failed, fmt.Errorf("closed with %d unshipped facts, a successor process will adopt them: %w", unshipped, flushed))
	}
	return failed
}
