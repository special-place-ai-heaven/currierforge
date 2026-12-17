package main

import (
	"encoding/base64"
	"errors"
	"fmt"
	"regexp"
	"strconv"
	"strings"
	"unicode"
	"unicode/utf16"
)

var clock = regexp.MustCompile(`^(?:[01][0-9]|2[0-3]):[0-5][0-9]$`)

func isBoundary(char rune) bool {
	switch char {
	case '\n', '\r', '\v', '\f', 0x1c, 0x1d, 0x1e, 0x85, 0x2028, 0x2029:
		return true
	}
	return false
}

func isControl(char rune) bool {
	return char < 0x20 && char != '\n' && char != '\r' || char >= 0x7f && char <= 0x9f
}

func isFormat(char rune) bool { return unicode.Is(unicode.Cf, char) }

func strip(value string) string {
	return strings.TrimFunc(value, func(char rune) bool {
		return unicode.IsSpace(char) || char >= 0x1c && char <= 0x1f
	})
}

func headerValue(value string) (string, error) {
	label := strip(value)
	if label == "" || strings.ContainsFunc(value, isBoundary) || strings.ContainsFunc(label, isControl) {
		return "", errors.New("expected a nonempty single-line value without control characters")
	}
	if strings.ContainsFunc(label, isFormat) {
		return "", errors.New("Unicode format controls are not allowed in headers")
	}
	return label, nil
}

func routingLabel(value string) (string, error) {
	label, err := headerValue(value)
	if err == nil && strings.Contains(label, ",") {
		return "", errors.New("expected a single name without commas")
	}
	return label, err
}

func senderValue(value string) (string, error) {
	label, err := routingLabel(value)
	if err == nil && label == "@ALL" {
		return "", errors.New("@ALL is reserved for the audience")
	}
	return label, err
}

func audienceValue(value string) (string, error) {
	var names []string
	everyone := false
	for _, part := range strings.Split(value, ",") {
		name, err := routingLabel(part)
		if err != nil {
			return "", err
		}
		names = append(names, name)
		everyone = everyone || name == "@ALL"
	}
	if everyone && len(names) != 1 {
		return "", errors.New("@ALL must be the entire audience")
	}
	return strings.Join(names, ","), nil
}

func sinceValue(value string) (string, error) {
	if !clock.MatchString(value) {
		return "", errors.New("expected HH:MM (00:00 through 23:59)")
	}
	return value, nil
}

func limitValue(value string) (string, error) {
	limit, err := strconv.ParseUint(value, 10, 16)
	if err != nil || limit < 1 || limit > 200 {
		return "", errors.New("expected an integer from 1 through 200")
	}
	return value, nil
}

func storedLabel(value string) string {
	if strings.ContainsFunc(value, isBoundary) {
		return value
	}
	return strip(value)
}

func audienceNames(audience string) map[string]bool {
	names := map[string]bool{}
	for _, name := range strings.Split(audience, ",") {
		names[storedLabel(name)] = true
	}
	return names
}

func addressedSender(sender string, audience map[string]bool) (string, bool) {
	name, err := senderValue(sender)
	return name, err == nil && (audience["@ALL"] || audience[name])
}

func escapeHeader(value string) string {
	var result strings.Builder
	for _, char := range value {
		switch {
		case !isBoundary(char) && !isControl(char) && !isFormat(char):
			result.WriteRune(char)
		case char <= 0xff:
			fmt.Fprintf(&result, `\x%02x`, char)
		case char <= 0xffff:
			fmt.Fprintf(&result, `\u%04x`, char)
		default:
			fmt.Fprintf(&result, `\U%08x`, char)
		}
	}
	return result.String()
}

func escapeBody(value string) string {
	var result strings.Builder
	for index, char := range value {
		if isControl(char) || char == '\r' && !strings.HasPrefix(value[index+1:], "\n") {
			fmt.Fprintf(&result, `\x%02x`, char)
		} else {
			result.WriteRune(char)
		}
	}
	return result.String()
}

func needsLineCount(body string) bool {
	if strings.Contains(body, "### MSG-") {
		return true
	}
	for _, line := range strings.FieldsFunc(body, isBoundary) {
		if line == "===" {
			return true
		}
	}
	return false
}

func jsonString(value string) string {
	result := []byte{'"'}
	for _, char := range value {
		switch {
		case char == '"' || char == '\\':
			result = append(result, '\\', byte(char))
		case char >= ' ' && char <= '~':
			result = append(result, byte(char))
		case strings.ContainsRune("\b\t\n\f\r", char):
			result = append(result, '\\', "btn?fr"[char-'\b'])
		default:
			for _, unit := range utf16.Encode([]rune{char}) {
				result = fmt.Appendf(result, `\u%04x`, unit)
			}
		}
	}
	return string(append(result, '"'))
}

func encodePosition(recipient, messageID string) string {
	return base64.RawURLEncoding.EncodeToString([]byte("[1," + jsonString(recipient) + "," + jsonString(messageID) + "]"))
}
