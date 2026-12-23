// Package canonical reads JSON without losing integers and writes the canonical form that
// UsageGate hashes: sorted keys, no whitespace, UTF-8 without unnecessary escapes.
package canonical

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"maps"
	"slices"
	"strconv"
	"unicode/utf8"
)

const maxDepth = 128

// Decode parses one JSON document, keeping numbers as [json.Number].
func Decode(data []byte) (any, error) {
	decoder := json.NewDecoder(bytes.NewReader(data))
	decoder.UseNumber()
	var value any
	if err := decoder.Decode(&value); err != nil {
		return nil, err
	}
	if _, err := decoder.Token(); !errors.Is(err, io.EOF) {
		return nil, errors.New("unexpected data after the JSON document")
	}
	return value, nil
}

// DecodeObject parses one JSON object, keeping numbers as [json.Number].
func DecodeObject(data []byte) (map[string]any, error) {
	value, err := Decode(data)
	if err != nil {
		return nil, err
	}
	object, ok := value.(map[string]any)
	if !ok {
		return nil, errors.New("expected a JSON object")
	}
	return object, nil
}

// Encode writes value canonically. Floats are refused: no UsageGate document contains one.
func Encode(value any) ([]byte, error) { return appendValue(nil, value, 0) }

func appendValue(out []byte, value any, depth int) ([]byte, error) {
	if depth > maxDepth {
		return nil, errors.New("canonical: nesting too deep")
	}
	switch v := value.(type) {
	case nil:
		return append(out, "null"...), nil
	case bool:
		return strconv.AppendBool(out, v), nil
	case string:
		return appendString(out, v), nil
	case int:
		return strconv.AppendInt(out, int64(v), 10), nil
	case int64:
		return strconv.AppendInt(out, v, 10), nil
	case json.Number:
		if _, err := strconv.ParseInt(v.String(), 10, 64); err != nil {
			return nil, fmt.Errorf("canonical: %s is not an int64", v)
		}
		return append(out, v.String()...), nil
	case []string:
		return appendList(out, v, depth)
	case []any:
		return appendList(out, v, depth)
	case []map[string]any:
		return appendList(out, v, depth)
	case map[string]any:
		return appendMap(out, v, depth)
	case map[string]string:
		return appendMap(out, v, depth)
	case map[string]int64:
		return appendMap(out, v, depth)
	default:
		return nil, fmt.Errorf("canonical: unsupported type %T", value)
	}
}

func appendList[T any](out []byte, items []T, depth int) ([]byte, error) {
	out = append(out, '[')
	for i, item := range items {
		if i > 0 {
			out = append(out, ',')
		}
		var err error
		if out, err = appendValue(out, item, depth+1); err != nil {
			return nil, err
		}
	}
	return append(out, ']'), nil
}

func appendMap[T any](out []byte, object map[string]T, depth int) ([]byte, error) {
	out = append(out, '{')
	// UTF-8 byte order equals code point order, which is what the other SDKs sort by.
	for i, key := range slices.Sorted(maps.Keys(object)) {
		if i > 0 {
			out = append(out, ',')
		}
		out = append(appendString(out, key), ':')
		var err error
		if out, err = appendValue(out, object[key], depth+1); err != nil {
			return nil, err
		}
	}
	return append(out, '}'), nil
}

const hexDigits = "0123456789abcdef"

func appendString(out []byte, text string) []byte {
	out = append(out, '"')
	for _, r := range text { // invalid UTF-8 becomes U+FFFD
		switch {
		case r == '"' || r == '\\':
			out = append(out, '\\', byte(r))
		case r == '\n':
			out = append(out, '\\', 'n')
		case r == '\r':
			out = append(out, '\\', 'r')
		case r == '\t':
			out = append(out, '\\', 't')
		case r == '\b':
			out = append(out, '\\', 'b')
		case r == '\f':
			out = append(out, '\\', 'f')
		case r < 0x20:
			out = append(out, '\\', 'u', '0', '0', hexDigits[r>>4], hexDigits[r&0xf])
		default:
			out = utf8.AppendRune(out, r)
		}
	}
	return append(out, '"')
}
