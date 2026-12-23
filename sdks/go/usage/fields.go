package usage

import (
	"bytes"
	"encoding/json"
	"errors"
	"math"
	"regexp"
	"slices"
	"strconv"
	"strings"

	"github.com/Yazeedx0/usagegate/sdks/go/internal/canonical"
	"github.com/Yazeedx0/usagegate/sdks/go/internal/wire"
)

// Answers and events are decoded into structs that name the few fields needed, so generated
// content is skipped and never copied. A field of an unexpected type counts as absent.

// decode reads the fields of a JSON object and reports whether data was one.
func decode(data []byte, into any) bool {
	data = bytes.TrimLeft(data, " \t\r\n")
	if len(data) == 0 || data[0] != '{' {
		return false
	}
	err := json.Unmarshal(data, into)
	var mismatch *json.UnmarshalTypeError
	return err == nil || errors.As(err, &mismatch) // after a mismatch, the other fields are set
}

type text string

func (t *text) UnmarshalJSON(data []byte) error {
	if data[0] != '"' {
		return nil
	}
	return json.Unmarshal(data, (*string)(t))
}

// nested is an object inside an object.
type nested[T any] struct {
	fields  T
	present bool
}

func (n *nested[T]) UnmarshalJSON(data []byte) error {
	n.present = decode(data, &n.fields)
	return nil
}

// flag tells that a field has a value, without keeping it.
type flag bool

func (f *flag) UnmarshalJSON(data []byte) error {
	*f = string(data) != "null"
	return nil
}

func absent(raw json.RawMessage) bool { return len(raw) == 0 || string(raw) == "null" }

// A projection keeps the structure of a usage object and drops everything that could be content:
// names must look like identifiers, and text survives only as a short identifier in the few fields
// that decide a price. The server refuses a report that is not projected.
type projection struct{ left int }

const (
	maxDepth   = 4
	maxEntries = 128
)

var (
	// labels are the fields whose text decides a price, or which price a counter beside it has.
	labels = []string{
		"service_tier", "serviceTier", "traffic_type", "trafficType", "speed", "inference_geo", "modality", "type",
	}
	fieldName   = regexp.MustCompile(`^[A-Za-z][A-Za-z0-9_]{0,63}$`)
	decimal     = regexp.MustCompile(`^-?[0-9]{1,64}(\.[0-9]{1,64})?([eE][+-]?[0-9]{1,3})?$`)
	errTooLarge = errors.New("usage is too large")
)

func project(raw json.RawMessage) (map[string]any, error) {
	usage, err := canonical.DecodeObject(raw)
	if err != nil {
		return nil, err
	}
	p := projection{left: maxEntries - 1} // the object itself is an entry
	return p.object(usage, 0)
}

func (p *projection) object(source map[string]any, depth int) (map[string]any, error) {
	kept := map[string]any{}
	unnamed := false
	for name, item := range source {
		projected, err := p.value(item, name, depth+1)
		switch {
		case err != nil:
			return nil, err
		case projected == nil:
		case fieldName.MatchString(name):
			kept[name] = projected
		case positive(projected):
			unnamed = true
		}
	}
	if unnamed {
		kept[wire.Unrecognized] = int64(1) // a quantity that nobody can interpret is not dropped silently
	}
	return kept, nil
}

func (p *projection) value(value any, name string, depth int) (any, error) {
	if p.left--; p.left < 0 || depth > maxDepth {
		return nil, errTooLarge
	}
	switch v := value.(type) {
	case map[string]any:
		return p.object(v, depth)
	case []any:
		kept := make([]any, len(v))
		for i, item := range v {
			var err error
			if kept[i], err = p.value(item, name, depth+1); err != nil {
				return nil, err
			}
		}
		return kept, nil
	case json.Number:
		projected := number(v.String())
		if text, isText := projected.(string); isText && slices.Contains(labels, name) {
			return wire.Label(text), nil // the server accepts only identifiers here
		}
		return projected, nil
	case string:
		if slices.Contains(labels, name) {
			return wire.Label(v), nil
		}
		return "", nil
	default: // a boolean or null
		return v, nil
	}
}

// number keeps integers. Other numbers become decimal strings, so that no language rounds them.
func number(literal string) any {
	if value, err := strconv.ParseInt(literal, 10, 64); err == nil && value != math.MinInt64 {
		return value
	}
	if decimal.MatchString(literal) {
		return literal
	}
	return ""
}

// positive reports whether a projected value contains a number above zero.
func positive(value any) bool {
	switch v := value.(type) {
	case int64:
		return v > 0
	case string:
		digits, _, _ := strings.Cut(strings.ToLower(v), "e")
		return decimal.MatchString(v) && v[0] != '-' && strings.ContainsAny(digits, "123456789")
	case map[string]any:
		for _, item := range v {
			if positive(item) {
				return true
			}
		}
	}
	return false
}

// entries counts a projected value as the projection does.
func entries(value any) int {
	total := 1
	switch v := value.(type) {
	case map[string]any:
		for _, item := range v {
			total += entries(item)
		}
	case []any:
		for _, item := range v {
			total += entries(item)
		}
	}
	return total
}
