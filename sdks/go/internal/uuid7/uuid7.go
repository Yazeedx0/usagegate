// Package uuid7 generates and checks the RFC 9562 UUIDs used as UsageGate identities.
package uuid7

import (
	"crypto/rand"
	"encoding/binary"
	"encoding/hex"
	"regexp"
	"time"
)

var (
	anyPattern = regexp.MustCompile(`^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$`)
	v7Pattern  = regexp.MustCompile(`^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$`)
)

// New returns a UUIDv7: 48-bit Unix milliseconds, version, variant and 74 random bits.
func New() string {
	var raw [16]byte
	_, _ = rand.Read(raw[:]) // crypto/rand.Read never returns an error (it aborts the process)
	var clock [8]byte
	binary.BigEndian.PutUint64(clock[:], uint64(time.Now().UnixMilli()))
	copy(raw[:6], clock[2:])
	raw[6] = 0x70 | raw[6]&0x0f
	raw[8] = 0x80 | raw[8]&0x3f
	text := hex.EncodeToString(raw[:])
	return text[:8] + "-" + text[8:12] + "-" + text[12:16] + "-" + text[16:20] + "-" + text[20:]
}

// Valid reports whether text is a lower-case UUID of any version.
func Valid(text string) bool { return anyPattern.MatchString(text) }

// ValidV7 reports whether text is a lower-case UUIDv7.
func ValidV7(text string) bool { return v7Pattern.MatchString(text) }
