// Package wire holds the rules for text that leaves the process. Text that is not an identifier
// could be content of a prompt or an answer.
package wire

import (
	"regexp"
	"strings"
	"unicode/utf8"
)

// Unrecognized stands for text that is not an identifier. It matches no price.
const Unrecognized = "unrecognized"

// NameLimit is the longest provider, API or model name in characters.
const NameLimit = 256

var identifier = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$`)

// IsIdentifier reports whether text is a short identifier.
func IsIdentifier(text string) bool { return identifier.MatchString(text) }

// Label returns an identifier unchanged, and [Unrecognized] for any other text. "" stays "".
func Label(text string) string {
	if text == "" || IsIdentifier(text) {
		return text
	}
	return Unrecognized
}

// Clip makes provider-supplied text storable: valid UTF-8 without NUL, at most 256 characters.
func Clip(text string) string {
	text = strings.ReplaceAll(strings.ToValidUTF8(text, "\uFFFD"), "\x00", "")
	if utf8.RuneCountInString(text) <= NameLimit {
		return text
	}
	return string([]rune(text)[:NameLimit])
}
