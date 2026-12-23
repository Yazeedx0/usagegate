// Package spool keeps financial facts durable between a provider call and the UsageGate server.
//
// A spool is one SQLite file per client process. Facts get gap-free sequence numbers inside the
// transaction that stores them. Reservations that were requested but not yet dispatched are listed
// in "waiting"; a successor that adopts the file of a dead process turns each of them into a
// release with evidence, because no intent for them was ever committed.
package spool

import (
	"context"
	"database/sql"
	"errors"
	"fmt"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"

	_ "modernc.org/sqlite" // the "sqlite" database/sql driver

	"github.com/Yazeedx0/usagegate/sdks/go/internal/fact"
)

const (
	fileSuffix = ".gospool.sqlite3"
	lockSuffix = ".lock"

	maxBatchFacts = 1000
	maxBatchBytes = 1 << 20

	// MinBytes is the smallest usable capacity.
	MinBytes = 64 << 10
	// DefaultBytes is the default capacity.
	DefaultBytes = 1 << 30
)

// Errors of a spool. All of them mean that a call must not be dispatched.
var (
	ErrFull    = errors.New("the spool is full")
	ErrDamaged = errors.New("the spool is damaged")
	ErrClosed  = errors.New("the spool is closed")
)

const schema = `
CREATE TABLE IF NOT EXISTS state (instance TEXT PRIMARY KEY, high INTEGER NOT NULL, ack INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS queue (seq INTEGER PRIMARY KEY, body BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS waiting (rid TEXT PRIMARY KEY) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS dispatched (rid TEXT PRIMARY KEY) WITHOUT ROWID;
`

// store is one spool file, locked by this process. Its methods are safe for concurrent use.
type store struct {
	path     string
	instance string
	maxBytes int64

	mu     sync.Mutex
	lock   *os.File
	db     *sql.DB
	closed bool
}

// open locks and opens a spool file. A missing file is created only for a new instance.
func open(path, newInstance string, maxBytes int64) (_ *store, busy bool, err error) {
	held, busy, err := lock(path + lockSuffix)
	if err != nil {
		return nil, busy, err
	}
	s := &store{path: path, maxBytes: maxBytes, lock: held}
	defer func() {
		if err != nil {
			s.release()
		}
	}()
	if newInstance == "" {
		if _, err = os.Stat(path); err != nil {
			return nil, false, err // retired between the directory scan and the lock
		}
	}
	// Every commit reaches stable storage (F_FULLFSYNC on macOS) before it returns.
	query := url.Values{"_pragma": {
		"busy_timeout(5000)", "journal_mode(WAL)", "synchronous(FULL)", "fullfsync(1)", "checkpoint_fullfsync(1)",
	}, "_txlock": {"immediate"}}
	dsn := (&url.URL{Scheme: "file", Path: path, RawQuery: query.Encode()}).String()
	if s.db, err = sql.Open("sqlite", dsn); err != nil {
		return nil, false, err
	}
	s.db.SetMaxOpenConns(1)
	if err = s.prepare(newInstance); err != nil {
		return nil, false, err
	}
	if newInstance != "" {
		err = syncDir(filepath.Dir(path))
	}
	return s, false, err
}

func (s *store) prepare(newInstance string) error {
	for pragma, want := range map[string]string{"journal_mode": "wal", "synchronous": "2", "fullfsync": "1"} {
		var got string
		if err := s.db.QueryRow("PRAGMA " + pragma).Scan(&got); err != nil {
			return fmt.Errorf("%w: %w", ErrDamaged, err)
		}
		if got != want {
			return fmt.Errorf("the file system does not support a durable spool: %s is %s", pragma, got)
		}
	}
	if newInstance != "" {
		s.instance = newInstance
		if _, err := s.db.Exec(schema); err != nil {
			return err
		}
		_, err := s.db.Exec("INSERT INTO state VALUES (?, 0, 0)", newInstance)
		return err
	}
	return s.check()
}

// check verifies the file and that no fact is missing between acknowledged and stored ones.
func (s *store) check() error {
	var result string
	if err := s.db.QueryRow("PRAGMA integrity_check(1)").Scan(&result); err != nil {
		return fmt.Errorf("%w: %w", ErrDamaged, err)
	}
	if result != "ok" {
		return fmt.Errorf("%w: %s", ErrDamaged, result)
	}
	if err := s.db.QueryRow("SELECT instance FROM state").Scan(&s.instance); err != nil {
		if errors.Is(err, sql.ErrNoRows) || strings.Contains(err.Error(), "no such table") {
			return errUnborn
		}
		return fmt.Errorf("%w: %w", ErrDamaged, err)
	}
	var high, ack, count, first, last int64
	err := s.db.QueryRow(`SELECT high, ack, (SELECT count(*) FROM queue),
		(SELECT coalesce(min(seq), ack + 1) FROM queue), (SELECT coalesce(max(seq), high) FROM queue) FROM state`,
	).Scan(&high, &ack, &count, &first, &last)
	if err != nil {
		return fmt.Errorf("%w: %w", ErrDamaged, err)
	}
	if ack < 0 || count != high-ack || first != ack+1 || last != high {
		return fmt.Errorf("%w: facts %d..%d expected, found %d in %d..%d", ErrDamaged, ack+1, high, count, first, last)
	}
	return nil
}

// errUnborn marks a file whose process died before it stored anything.
var errUnborn = errors.New("the spool was never initialized")

func (s *store) release() {
	if s.db != nil {
		_ = s.db.Close()
	}
	_ = s.lock.Close()
}

// transact runs one durable transaction. It ignores the caller's cancellation on purpose: a fact
// either commits or fails, it is never left undecided.
func (s *store) transact(work func(*sql.Tx) error) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.closed {
		return ErrClosed
	}
	tx, err := s.db.BeginTx(context.Background(), nil)
	if err != nil {
		return err
	}
	if err := work(tx); err != nil {
		_ = tx.Rollback()
		return err
	}
	return tx.Commit()
}

func (s *store) checkCapacity(tx *sql.Tx) error {
	var used int64
	err := tx.QueryRow(`SELECT (page_count - freelist_count) * page_size
		FROM pragma_page_count, pragma_freelist_count, pragma_page_size`).Scan(&used)
	if err != nil {
		return err
	}
	if used >= s.maxBytes {
		return fmt.Errorf("%w (%d of %d bytes)", ErrFull, used, s.maxBytes)
	}
	return nil
}

// track records, before admission, that a reservation may exist on the server.
func (s *store) track(reservationID string) error {
	return s.transact(func(tx *sql.Tx) error {
		if err := s.checkCapacity(tx); err != nil {
			return err
		}
		_, err := tx.Exec("INSERT INTO waiting VALUES (?)", reservationID)
		return err
	})
}

// append stores facts in one transaction. Only new dispatches are refused by a full spool: the
// outcome of money that was already spent is always recorded.
func (s *store) append(facts ...fact.Fact) error {
	return s.transact(func(tx *sql.Tx) error { return s.insert(tx, facts) })
}

func (s *store) insert(tx *sql.Tx, facts []fact.Fact) error {
	var high int64
	if err := tx.QueryRow("SELECT high FROM state").Scan(&high); err != nil {
		return err
	}
	for _, item := range facts {
		if item.Kind == fact.AttemptIntent {
			if err := s.checkCapacity(tx); err != nil {
				return err
			}
		}
		high++
		body, err := item.Encode(s.instance, high)
		if err != nil {
			return err
		}
		if len(body) > maxBatchBytes-2 {
			return fmt.Errorf("a fact of %d bytes cannot be shipped", len(body))
		}
		if _, err := tx.Exec("INSERT INTO queue VALUES (?, ?)", high, body); err != nil {
			return err
		}
		switch item.Kind {
		case fact.AttemptIntent, fact.AttemptFinished:
			_, err = tx.Exec("INSERT OR IGNORE INTO dispatched VALUES (?)", item.ReservationID)
		case fact.ReservationSettled:
			_, err = tx.Exec("DELETE FROM dispatched WHERE rid = ?", item.ReservationID)
		}
		if err != nil {
			return err
		}
		if _, err := tx.Exec("DELETE FROM waiting WHERE rid = ?", item.ReservationID); err != nil {
			return err
		}
	}
	_, err := tx.Exec("UPDATE state SET high = ?", high)
	return err
}

// releaseWaiting turns every tracked but undispatched reservation into a release with evidence.
// It is called only on an adopted file, whose process is known to be dead.
func (s *store) releaseWaiting(at time.Time) error {
	return s.transact(func(tx *sql.Tx) error {
		var waiting []string
		rows, err := tx.Query("SELECT rid FROM waiting ORDER BY rid")
		if err != nil {
			return err
		}
		defer rows.Close()
		for rows.Next() {
			var id string
			if err := rows.Scan(&id); err != nil {
				return err
			}
			waiting = append(waiting, id)
		}
		if err := rows.Err(); err != nil || len(waiting) == 0 {
			return err
		}
		var high int64
		if err := tx.QueryRow("SELECT high FROM state").Scan(&high); err != nil {
			return err
		}
		facts := make([]fact.Fact, len(waiting))
		for i, id := range waiting {
			facts[i] = fact.New(fact.ReservationReleased, id, 1, at).Released(s.instance, high+int64(len(waiting)))
		}
		return s.insert(tx, facts)
	})
}

// batch returns the oldest unacknowledged facts as a JSON array, and the last sequence number in
// it. end is 0 if there are none.
func (s *store) batch() (body []byte, end int64, err error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.closed {
		return nil, 0, ErrClosed
	}
	rows, err := s.db.Query("SELECT seq, body FROM queue ORDER BY seq LIMIT ?", maxBatchFacts)
	if err != nil {
		return nil, 0, err
	}
	defer rows.Close()
	body = append(body, '[')
	for rows.Next() {
		var seq int64
		var item sql.RawBytes
		if err := rows.Scan(&seq, &item); err != nil {
			return nil, 0, err
		}
		if end > 0 {
			if len(body)+len(item)+2 > maxBatchBytes {
				break
			}
			body = append(body, ',')
		}
		body, end = append(body, item...), seq
	}
	return append(body, ']'), end, rows.Err()
}

func (s *store) acknowledge(end int64) error {
	return s.transact(func(tx *sql.Tx) error {
		if _, err := tx.Exec("DELETE FROM queue WHERE seq <= ?", end); err != nil {
			return err
		}
		_, err := tx.Exec("UPDATE state SET ack = max(ack, ?)", end)
		return err
	})
}

type counts struct{ queued, waiting, dispatched int64 }

func (s *store) counts() (counts, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	var result counts
	if s.closed {
		return result, ErrClosed
	}
	err := s.db.QueryRow(`SELECT (SELECT count(*) FROM queue), (SELECT count(*) FROM waiting),
		(SELECT count(*) FROM dispatched)`).Scan(&result.queued, &result.waiting, &result.dispatched)
	return result, err
}

// close releases the file. If retire is set, the file is deleted first, under its lock.
func (s *store) close(retire bool) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.closed {
		return nil
	}
	s.closed = true
	err := s.db.Close()
	if retire && err == nil {
		err = remove(s.path)
	}
	return errors.Join(err, s.lock.Close())
}

func remove(path string) error {
	var failed error
	for _, suffix := range []string{"", "-wal", "-shm", lockSuffix} {
		if err := os.Remove(path + suffix); err != nil && !errors.Is(err, os.ErrNotExist) {
			failed = errors.Join(failed, err)
		}
	}
	return failed
}
