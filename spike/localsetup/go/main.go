package main

import (
	"errors"
	"fmt"
	"os"
	"os/signal"
	"path/filepath"
	"regexp"
	"runtime"
	"strings"
	"syscall"
	"unicode/utf8"

	"modernc.org/sqlite"
)

const help = `usage: currierforge COMMAND [OPTIONS]

  setup     create or check the private store for this account
  post      --from NAME --to NAMES (--body TEXT | --body-file FILE) [--thread T] [--type T]
            [--prio P] [--status S] [--re ID] [--request-id KEY]
  read      [--to NAME] [--thread T] [--type T] [--since HH:MM] [--open] [--all-hours] [--raw]
  inbox     --to NAME [--after POSITION] [--limit 1..200]
  fetch     MESSAGE_ID --to NAME [--raw]
  ack       MESSAGE_ID --from NAME
  done      MESSAGE_ID --from NAME
  version   show the bundled SQLite
  help      show this help
`

type usageError struct{ error }

type option struct {
	name  string
	check func(string) (string, error)
}

type request struct {
	command string
	values  map[string]string
}

func (r request) has(name string) bool { _, ok := r.values[name]; return ok }

func (r request) or(name, fallback string) string {
	if value, ok := r.values[name]; ok {
		return value
	}
	return fallback
}

func anyValue(value string) (string, error) { return value, nil }

var commands = map[string][]option{
	"setup":   {},
	"version": {},
	"post": {{"--from", senderValue}, {"--to", audienceValue}, {"--thread", headerValue}, {"--type", headerValue},
		{"--prio", headerValue}, {"--status", headerValue}, {"--re", headerValue}, {"--request-id", headerValue},
		{"--body", anyValue}, {"--body-file", anyValue}},
	"read": {{"--to", routingLabel}, {"--thread", headerValue}, {"--type", headerValue}, {"--since", sinceValue},
		{"--open", nil}, {"--all-hours", nil}, {"--raw", nil}},
	"inbox": {{"--to", senderValue}, {"--after", anyValue}, {"--limit", limitValue}},
	"fetch": {{"ID", anyValue}, {"--to", senderValue}, {"--raw", nil}},
	"ack":   {{"ID", headerValue}, {"--from", senderValue}},
	"done":  {{"ID", headerValue}, {"--from", senderValue}},
}

var required = map[string][]string{
	"post": {"--from", "--to"}, "inbox": {"--to"}, "fetch": {"ID", "--to"}, "ack": {"ID", "--from"}, "done": {"ID", "--from"},
}

var negativeNumber = regexp.MustCompile(`^-(\d+|\d*\.\d+)$`)

func findOption(options []option, name string) *option {
	for index := range options {
		if options[index].name == name {
			return &options[index]
		}
	}
	return nil
}

func looksLikeOption(options []option, text string) bool {
	if !strings.HasPrefix(text, "-") || text == "-" {
		return false
	}
	name, _, _ := strings.Cut(text, "=")
	if strings.HasPrefix(text, "-h") || findOption(options, name) != nil {
		return true
	}
	return !negativeNumber.MatchString(text) && !strings.Contains(text, " ")
}

func parse(arguments []string) (request, error) {
	if len(arguments) == 0 || arguments[0] == "help" || arguments[0] == "-h" || arguments[0] == "--help" {
		return request{command: "help"}, nil
	}
	parsed := request{arguments[0], map[string]string{}}
	options, known := commands[parsed.command]
	if !known {
		return parsed, usageError{fmt.Errorf("unknown command: %s", escapeHeader(parsed.command))}
	}
	for index := 1; index < len(arguments); index++ {
		text := arguments[index]
		if text == "-h" || text == "--help" {
			return request{command: "help"}, nil
		}
		name, value, attached := strings.Cut(text, "=")
		if !looksLikeOption(options, text) {
			name, value, attached = "ID", text, true
			if parsed.has("ID") {
				return parsed, usageError{fmt.Errorf("unexpected argument: %s", escapeHeader(text))}
			}
		}
		found := findOption(options, name)
		if found == nil {
			return parsed, usageError{fmt.Errorf("unexpected argument: %s", escapeHeader(text))}
		}
		if found.check == nil {
			if attached {
				return parsed, usageError{fmt.Errorf("%s takes no value", name)}
			}
			parsed.values[name] = ""
			continue
		}
		if !attached {
			index++
			if index == len(arguments) || looksLikeOption(options, arguments[index]) {
				return parsed, usageError{fmt.Errorf("%s needs a value", name)}
			}
			value = arguments[index]
		}
		checked, err := found.check(value)
		if err != nil {
			return parsed, usageError{fmt.Errorf("%s: %w", name, err)}
		}
		parsed.values[name] = checked
	}
	for _, name := range required[parsed.command] {
		if !parsed.has(name) {
			return parsed, usageError{fmt.Errorf("%s is required", name)}
		}
	}
	if parsed.command == "post" && parsed.has("--body") == parsed.has("--body-file") {
		return parsed, usageError{errors.New("use one of --body or --body-file")}
	}
	return parsed, nil
}

func setup() (string, error) {
	path, err := storePath()
	if err != nil {
		return "", err
	}
	directory := filepath.Dir(path)
	if err := createPrivate(path); err != nil {
		return "", err
	}
	if err := errors.Join(checkPrivate(directory, true), checkPrivate(path, false)); err != nil {
		return "", errors.New("the store is not private to this account; restrict it or set BUS_DIR to a new directory: " +
			escapeHeader(directory))
	}
	db, err := openStore()
	if err != nil {
		return "", err
	}
	defer db.close()
	executable, err := os.Executable()
	if err != nil {
		return "", err
	}
	return fmt.Sprintf("store ready: %s\nnext: \"%s\" post --from ALICE --to BOB --body \"Hello\"\n",
		escapeHeader(directory), escapeHeader(executable)), nil
}

func version() (string, error) {
	db, err := connect(":memory:")
	if err != nil {
		return "", err
	}
	defer db.close()
	var number, source string
	if err := db.row("SELECT sqlite_version(), sqlite_source_id()").Scan(&number, &source); err != nil {
		return "", err
	}
	rows, err := db.query("PRAGMA compile_options")
	if err != nil {
		return "", err
	}
	defer rows.Close()
	var options []string
	for rows.Next() {
		var text string
		if err := rows.Scan(&text); err != nil {
			return "", err
		}
		options = append(options, jsonString(text))
	}
	return fmt.Sprintf(`{"candidate":"go","toolchain":%s,"sqlite_version":%s,"sqlite_source_id":%s,"compile_options":[%s]}`+"\n",
		jsonString(runtime.Version()), jsonString(number), jsonString(source), strings.Join(options, ",")), rows.Err()
}

func query(parsed request) (string, error) {
	db, err := openQueryStore()
	if err != nil {
		return "", err
	}
	if db != nil {
		defer db.close()
	}
	if parsed.command == "inbox" {
		return inboxPage(db, parsed)
	}
	return fetchEvent(db, parsed)
}

func write(parsed request) (string, error) {
	operation := "receipt"
	if parsed.command == "post" {
		operation = "post"
	}
	if !stdoutIsOpen() {
		return "", fmt.Errorf("stdout is unavailable; %s was not attempted", operation)
	}
	db, err := openStore()
	if err != nil {
		return "", err
	}
	defer db.close()
	result, err := addEvent(db, parsed)
	return result + "\n", err
}

func run(arguments []string) error {
	for _, argument := range arguments {
		if !utf8.ValidString(argument) {
			return errors.New("arguments must be valid UTF-8")
		}
	}
	parsed, err := parse(arguments)
	if err != nil {
		return err
	}
	var output string
	switch parsed.command {
	case "help":
		output = help
	case "setup":
		output, err = setup()
	case "version":
		output, err = version()
	case "read":
		output, err = readInbox(parsed)
	case "inbox", "fetch":
		output, err = query(parsed)
	default:
		output, err = write(parsed)
	}
	if err != nil || output == "" {
		return err
	}
	if !stdoutIsOpen() {
		return errors.New("stdout is unavailable; output was not attempted")
	}
	if _, err = os.Stdout.WriteString(output); err == nil {
		return nil
	}
	switch parsed.command {
	case "post":
		return fmt.Errorf("post committed as %s; could not write ID to stdout: %w", strings.TrimSpace(output), err)
	case "ack", "done":
		return fmt.Errorf("%s receipt committed; could not write confirmation to stdout: %w", parsed.command, err)
	}
	return fmt.Errorf("could not write output to stdout: %w", err)
}

func main() {
	signal.Ignore(syscall.SIGPIPE)
	err := run(os.Args[1:])
	if err == nil {
		return
	}
	detail := err.Error()
	var failure *sqlite.Error
	if errors.As(err, &failure) && (failure.Code()&0xff == 5 || failure.Code()&0xff == 6) {
		detail = "store busy; retry"
	}
	fmt.Fprintf(os.Stderr, "currierforge: %s\n", strings.ReplaceAll(detail, "\n", " "))
	var usage usageError
	if errors.As(err, &usage) {
		os.Exit(2)
	}
	os.Exit(1)
}
