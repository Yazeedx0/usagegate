package money

import (
	"errors"
	"math"
	"math/big"
	"testing"
)

func FuzzRounding(f *testing.F) {
	for _, seed := range [][2]int64{{0, 1}, {1, 2}, {3, 2}, {5, 2}, {-1, 2}, {-3, 2}, {math.MaxInt64, 1}, {math.MinInt64, 1}, {math.MaxInt64, 3}, {9007199254740993, 2}} {
		f.Add(seed[0], seed[1])
	}
	f.Fuzz(func(t *testing.T, numerator, denominator int64) {
		if denominator <= 0 {
			t.Skip()
		}
		rounded := halfEven(big.NewInt(numerator), big.NewInt(denominator))
		distance := new(big.Rat).Sub(new(big.Rat).SetInt(rounded), big.NewRat(numerator, denominator))
		half := distance.Abs(distance).Cmp(big.NewRat(1, 2))
		if half > 0 || (half == 0 && rounded.Bit(0) == 1) {
			t.Errorf("halfEven(%d/%d) = %s", numerator, denominator, rounded)
		}
	})
}

// FuzzRoundTrip: an amount shown with all its digits can be stated again.
func FuzzRoundTrip(f *testing.F) {
	for _, seed := range []int64{0, 1, -1, 999_999_999, 1_000_000_000, math.MaxInt64, math.MinInt64} {
		f.Add(seed)
	}
	f.Fuzz(func(t *testing.T, nano int64) {
		text := Format(nano, maxPlaces)
		sign := ""
		if text[0] == '-' {
			sign, text = "-", text[1:]
		}
		if again, err := FromUSD(sign + text[1:]); err != nil || again != nano {
			t.Errorf("%d became %s and then %d (%v)", nano, text, again, err)
		}
	})
}

func TestFromUSDRejectsOverflow(t *testing.T) {
	if _, err := FromUSD("9223372036.854775808"); !errors.Is(err, ErrOverflow) {
		t.Errorf("got %v", err)
	}
	if nano, err := FromUSD("9223372036.854775807"); err != nil || nano != math.MaxInt64 {
		t.Errorf("got %d (%v)", nano, err)
	}
}

func TestFromUSDRejectsOtherNotations(t *testing.T) {
	for _, text := range []string{"", "1/2", "0x10", "1_000", "1 0", "inf", "NaN", "1e400000000", "--1", "1.2.3", ".", "٣"} {
		if value, err := FromUSD(text); !errors.Is(err, ErrInvalidAmount) {
			t.Errorf("FromUSD(%q) = %d (%v)", text, value, err)
		}
	}
}
