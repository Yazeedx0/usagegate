// Package money converts amounts between US dollars and nano-USD (1 USD = 10^9 nano-USD), the
// integer unit of every UsageGate amount. Binary floating point is never used, and every
// conversion to int64 is range-checked.
package money

import (
	"errors"
	"fmt"
	"math/big"
	"regexp"
	"strconv"
	"strings"
)

// NanosPerUSD is the number of nano-USD in one US dollar.
const NanosPerUSD int64 = 1_000_000_000

// MaxBoundNano is the largest admissible bound ($1e9), as enforced by the server.
const MaxBoundNano int64 = 1_000_000_000_000_000_000

const (
	maxDecimalLength = 256
	maxExponent      = 400
	maxPlaces        = 9
)

var (
	// ErrOverflow reports an amount outside the int64 nano-USD range.
	ErrOverflow = errors.New("money: amount outside the int64 nano-USD range")
	// ErrInvalidAmount reports text that is not a finite decimal literal.
	ErrInvalidAmount = errors.New("money: not a finite decimal literal")
)

var decimalPattern = regexp.MustCompile(`^[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE]([+-]?[0-9]{1,4}))?$`)

// FromUSD converts a decimal USD literal, such as "0.25", to nano-USD, rounding half to even.
func FromUSD(usd string) (int64, error) {
	usd = strings.TrimSpace(usd)
	if len(usd) > maxDecimalLength {
		return 0, fmt.Errorf("%w: %d characters", ErrInvalidAmount, len(usd))
	}
	match := decimalPattern.FindStringSubmatch(usd)
	if match == nil {
		return 0, fmt.Errorf("%w: %q", ErrInvalidAmount, usd)
	}
	if match[1] != "" {
		exponent, err := strconv.Atoi(match[1])
		if err != nil || exponent > maxExponent || exponent < -maxExponent {
			return 0, fmt.Errorf("%w: exponent out of range in %q", ErrInvalidAmount, usd)
		}
	}
	value, ok := new(big.Rat).SetString(usd)
	if !ok {
		return 0, fmt.Errorf("%w: %q", ErrInvalidAmount, usd)
	}
	nano := halfEven(new(big.Int).Mul(value.Num(), big.NewInt(NanosPerUSD)), value.Denom())
	if !nano.IsInt64() {
		return 0, fmt.Errorf("%w: %s", ErrOverflow, nano)
	}
	return nano.Int64(), nil
}

// Format renders nano-USD for display with the given number of decimal places (0 to 9), rounding
// half to even. It is not for calculations: use the integer amount.
func Format(nano int64, places int) string {
	places = min(max(places, 0), maxPlaces)
	dropped := new(big.Int).Exp(big.NewInt(10), big.NewInt(int64(maxPlaces-places)), nil)
	sign := ""
	digits := halfEven(big.NewInt(nano), dropped).String()
	if digits[0] == '-' {
		sign, digits = "-", digits[1:]
	}
	if places == 0 {
		return sign + "$" + digits
	}
	if missing := places + 1 - len(digits); missing > 0 {
		digits = strings.Repeat("0", missing) + digits
	}
	cut := len(digits) - places
	return sign + "$" + digits[:cut] + "." + digits[cut:]
}

// halfEven divides and rounds to the nearest integer, ties to even. The denominator is positive.
func halfEven(numerator, denominator *big.Int) *big.Int {
	quotient, remainder := new(big.Int).DivMod(numerator, denominator, new(big.Int))
	half := new(big.Int).Lsh(remainder, 1).Cmp(denominator)
	if half > 0 || (half == 0 && quotient.Bit(0) == 1) {
		quotient.Add(quotient, big.NewInt(1))
	}
	return quotient
}
