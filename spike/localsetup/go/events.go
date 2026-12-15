package main

import (
	"crypto/rand"
	"database/sql"
	"encoding/base64"
	"errors"
	"fmt"
	"os"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"
)

const (
	isOriginal = `
    e.operation = 'post' AND e.parent IS NULL
    AND NOT (e.kind = 'STATUS' AND e.thread = '-' AND e.audience = '@ALL'
             AND e.status IN ('ACK', 'DONE', 'REJECTED') AND e.reference <> '-')
`
	withOriginals = "WITH originals AS (SELECT e.message_id, e.audience, e.thread, e.sender, e.hour" +
		" FROM events AS e WHERE " + isOriginal + ")"
	eventColumns = " e.sequence, e.message_id, e.operation, e.timestamp, e.sender, e.audience, e.thread, e.kind," +
		" e.priority, e.status, e.reference, e.parent, (" + isOriginal + "), parent.audience, parent.thread, parent.sender"
	eventSource = " FROM events AS e LEFT JOIN originals AS parent ON parent.message_id = e.parent "

	selectEvent    = withOriginals + " SELECT e.body," + eventColumns + eventSource
	selectMetadata = withOriginals + " SELECT ''," + eventColumns + eventSource
)

type event struct {
	sequence                                                                              int64
	id, operation, timestamp, sender, audience, thread, kind, priority, status, reference string
	parent, parentAudience, parentThread, parentSender                                    sql.NullString
	original                                                                              bool
	body                                                                                  string
}

func scanEvent(scan func(...any) error) (*event, error) {
	e := new(event)
	return e, scan(&e.body, &e.sequence, &e.id, &e.operation, &e.timestamp, &e.sender, &e.audience, &e.thread, &e.kind,
		&e.priority, &e.status, &e.reference, &e.parent, &e.original, &e.parentAudience, &e.parentThread, &e.parentSender)
}

func utcHour(instant time.Time) string { return instant.UTC().Format("2006-01-02-15") }

func addEvent(db *store, parsed request) (string, error) {
	if stop := os.Getenv("CF_SPIKE_STOP"); stop != "" && stop != "before_commit" && stop != "after_commit" {
		return "", errors.New("CF_SPIKE_STOP must be before_commit or after_commit")
	}
	isPost := parsed.command == "post"
	sender, key := parsed.values["--from"], parsed.values["--request-id"]
	audience, thread, kind, priority := "@ALL", "-", "STATUS", "normal"
	status, reference := strings.ToUpper(parsed.command), parsed.values["ID"]
	parent := sql.NullString{String: reference, Valid: true}
	body := sender + " " + status + " on " + reference
	if isPost {
		body = parsed.values["--body"]
		if parsed.has("--body-file") {
			content, err := os.ReadFile(parsed.values["--body-file"])
			if err != nil {
				return "", err
			}
			if !utf8.Valid(content) {
				return "", errors.New("the body file is not valid UTF-8")
			}
			body = string(content)
		}
		if body == "" {
			return "", errors.New("empty body")
		}
		audience, thread, kind = parsed.values["--to"], parsed.or("--thread", "-"), parsed.or("--type", "FYI")
		priority, status = parsed.or("--prio", "normal"), parsed.or("--status", "OPEN")
		reference = parsed.or("--re", "-")
		manual := kind == "STATUS" && thread == "-" && audience == "@ALL" &&
			(status == "ACK" || status == "DONE" || status == "REJECTED")
		parent = sql.NullString{String: reference, Valid: manual}
	}

	result, written := "", false
	err := db.transaction(beginImmediate, func() error {
		if err := db.trace(); err != nil {
			return err
		}
		if key != "" {
			var id string
			var same bool
			err := db.row(`SELECT e.message_id, (e.audience, e.thread, e.kind, e.priority, e.status, e.reference, e.body)
				= (?, ?, ?, ?, ?, ?, ?)
				FROM post_requests AS request JOIN events AS e ON e.message_id = request.message_id
				WHERE request.sender = ? AND request.request_id = ?`,
				audience, thread, kind, priority, status, reference, body, sender, key).Scan(&id, &same)
			if err == nil && !same {
				return errors.New("request ID conflicts with a different post by this sender")
			}
			if err == nil {
				result = id
			}
			if !errors.Is(err, sql.ErrNoRows) {
				return err
			}
		}
		if parent.Valid {
			recorded, err := checkReceipt(db, parsed.command, sender, reference, kind, status)
			if err != nil {
				return err
			}
			if recorded {
				result = "ok"
				return nil
			}
		}
		now := time.Now()
		stamp := now.Format("2006-01-02T15:04:05-07:00")
		random := make([]byte, 16)
		rand.Read(random)
		random[6], random[8] = random[6]&0x0f|0x40, random[8]&0x3f|0x80
		id := fmt.Sprintf("MSG-%s-%s-%x", stamp, sender, random)
		if err := db.exec(`INSERT INTO events (
				message_id, operation, timestamp, hour, sender, audience, thread,
				kind, priority, status, reference, parent, body
			) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)`,
			id, parsed.command, stamp, utcHour(now), sender, audience, thread, kind, priority, status, reference, parent,
			body); err != nil {
			return err
		}
		if key != "" {
			if err := db.exec("INSERT INTO post_requests (sender, request_id, message_id) VALUES (?, ?, ?)",
				sender, key, id); err != nil {
				return err
			}
		}
		result, written = "ok", true
		if isPost {
			result = id
		}
		stopAt("before_commit")
		return nil
	})
	if err == nil && written {
		stopAt("after_commit")
	}
	return result, err
}

func checkReceipt(db *store, command, sender, target, kind, status string) (recorded bool, err error) {
	var audience string
	err = db.row(withOriginals+" SELECT audience FROM originals WHERE message_id = ?", target).Scan(&audience)
	if errors.Is(err, sql.ErrNoRows) {
		return false, errors.New("receipt target must be an existing original message ID")
	}
	if err != nil {
		return false, err
	}
	if _, addressed := addressedSender(sender, audienceNames(audience)); !addressed {
		return false, errors.New("receipt sender is not a recipient of the original message")
	}
	if command == "post" {
		return false, nil
	}
	rows, err := db.query(`SELECT sender FROM events
		WHERE parent = ? AND operation = ? AND reference = ? AND kind = ? AND status = ?`,
		target, command, target, kind, status)
	if err != nil {
		return false, err
	}
	defer rows.Close()
	for rows.Next() {
		var name string
		if err := rows.Scan(&name); err != nil {
			return false, err
		}
		recorded = recorded || storedLabel(name) == sender
	}
	return recorded, rows.Err()
}

func render(e *event, raw bool) string {
	field, body := escapeHeader, escapeBody(e.body)
	if raw {
		field, body = func(value string) string { return value }, e.body
	}
	prefix := ""
	if e.operation != "post" {
		prefix = "READ " + field(e.reference) + " BY " + field(e.sender) + " @ " + field(e.timestamp) + "\n"
		if e.operation == "seen" {
			return prefix
		}
	}
	framing := ""
	if needsLineCount(e.body) {
		framing = fmt.Sprintf("BODY-LINES: %d\n", strings.Count(e.body, "\n")+1)
	}
	return prefix + "### " + field(e.id) + "\nFROM: " + field(e.sender) + "\nTO: " + field(e.audience) +
		"\nTHREAD: " + field(e.thread) + "\nTYPE: " + field(e.kind) + "\nPRIORITY: " + field(e.priority) +
		"\nSTATUS: " + field(e.status) + "\nRE: " + field(e.reference) + "\n" + framing + "---\n" + body + "\n===\n"
}

func visibleAudience(e *event, recipient string) map[string]bool {
	text := e.audience
	if !e.original {
		if !e.parentAudience.Valid {
			return nil
		}
		text = e.parentAudience.String
	}
	audience := audienceNames(text)
	if !e.original {
		if _, addressed := addressedSender(e.sender, audience); !addressed {
			return nil
		}
	}
	if recipient != "" && !audience["@ALL"] && !audience[recipient] &&
		(e.original || recipient != storedLabel(e.parentSender.String)) {
		return nil
	}
	return audience
}

func localCutoff(now time.Time, clock string) time.Time {
	parsed, _ := time.Parse("15:04", clock)
	const wallClock = "2006-01-02 15:04:05"
	for days := 0; ; days++ {
		wall := time.Date(now.Year(), now.Month(), now.Day()-days, parsed.Hour(), parsed.Minute(), 0, 0, time.UTC)
		var latest time.Time
		for _, hours := range []time.Duration{-36, 36} {
			_, offset := wall.Add(hours * time.Hour).In(time.Local).Zone()
			instant := wall.Add(-time.Duration(offset) * time.Second)
			if !instant.After(now) && instant.In(time.Local).Format(wallClock) == wall.Format(wallClock) &&
				instant.After(latest) {
				latest = instant
			}
		}
		if !latest.IsZero() {
			return latest
		}
	}
}

func readInbox(parsed request) (string, error) {
	db, err := openStore()
	if err != nil {
		return "", err
	}
	defer db.close()
	now := time.Now()
	filter, hours := " WHERE e.hour IN (?, ?) ", []any{utcHour(now.Add(-time.Hour)), utcHour(now)}
	if parsed.has("--all-hours") {
		filter, hours = "", nil
	}
	var records []*event
	finished := map[string]map[string]bool{}
	err = db.transaction("BEGIN", func() error {
		if records, err = loadEvents(db, selectEvent+filter+"ORDER BY e.hour, e.sequence", hours); err != nil ||
			!parsed.has("--open") {
			return err
		}
		return loadFinished(db, filter, hours, finished)
	})
	if err != nil {
		return "", err
	}
	if len(records) == 0 {
		return "(no messages this hour)\n", nil
	}
	if parsed.has("--since") {
		if records, err = eventsSince(records, localCutoff(now, parsed.values["--since"])); err != nil {
			return "", err
		}
	}
	var output strings.Builder
	for _, e := range records {
		if wanted(e, parsed, finished) {
			output.WriteString(render(e, parsed.has("--raw")))
		}
	}
	return output.String(), nil
}

func loadEvents(db *store, text string, arguments []any) ([]*event, error) {
	rows, err := db.query(text, arguments...)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var records []*event
	for rows.Next() {
		e, err := scanEvent(rows.Scan)
		if err != nil {
			return nil, err
		}
		records = append(records, e)
	}
	return records, rows.Err()
}

func loadFinished(db *store, filter string, hours []any, finished map[string]map[string]bool) error {
	rows, err := db.query(withOriginals+` SELECT completion.parent, completion.sender, e.audience
		FROM originals AS e JOIN events AS completion ON completion.parent = e.message_id
			AND completion.status IN ('DONE', 'REJECTED')`+filter, hours...)
	if err != nil {
		return err
	}
	defer rows.Close()
	for rows.Next() {
		var parent, sender, audience string
		if err := rows.Scan(&parent, &sender, &audience); err != nil {
			return err
		}
		if name, addressed := addressedSender(sender, audienceNames(audience)); addressed {
			if finished[parent] == nil {
				finished[parent] = map[string]bool{}
			}
			finished[parent][name] = true
		}
	}
	return rows.Err()
}

func eventsSince(records []*event, cutoff time.Time) ([]*event, error) {
	var matching []*event
	for _, e := range records {
		instant, err := time.Parse(time.RFC3339, e.timestamp)
		if err != nil {
			return nil, errors.New("invalid offset-aware timestamp for event " + escapeHeader(e.id))
		}
		if !instant.Before(cutoff) {
			matching = append(matching, e)
		}
	}
	return matching, nil
}

func wanted(e *event, parsed request, finished map[string]map[string]bool) bool {
	recipient := parsed.values["--to"]
	audience := visibleAudience(e, recipient)
	if audience == nil {
		return false
	}
	thread := e.thread
	if !e.original {
		thread = e.parentThread.String
	}
	if parsed.has("--thread") && parsed.values["--thread"] != storedLabel(thread) ||
		parsed.has("--type") && parsed.values["--type"] != storedLabel(e.kind) {
		return false
	}
	if !parsed.has("--open") {
		return true
	}
	if !e.original || e.status != "OPEN" || finished[e.id][recipient] {
		return false
	}
	if audience["@ALL"] {
		return true
	}
	for name := range audience {
		if !finished[e.id][name] {
			return true
		}
	}
	return false
}

func inboxAnchor(db *store, recipient, position string) (int64, error) {
	invalid := errors.New("invalid inbox position for this recipient and store")
	payload, err := base64.RawURLEncoding.DecodeString(position)
	if err != nil || db == nil {
		return 0, invalid
	}
	for _, char := range payload {
		if char < ' ' || char > '~' {
			return 0, invalid
		}
	}
	var id sql.NullString
	if db.row("SELECT json_extract(?, '$[2]')", string(payload)).Scan(&id) != nil || !id.Valid ||
		encodePosition(recipient, id.String) != position {
		return 0, invalid
	}
	e, err := scanEvent(db.row(selectMetadata+"WHERE e.message_id = ?", id.String).Scan)
	if errors.Is(err, sql.ErrNoRows) || err == nil && visibleAudience(e, recipient) == nil {
		return 0, invalid
	}
	return e.sequence, err
}

func inboxPage(db *store, parsed request) (string, error) {
	recipient, anchor := parsed.values["--to"], int64(0)
	if parsed.has("--after") {
		var err error
		if anchor, err = inboxAnchor(db, recipient, parsed.values["--after"]); err != nil {
			return "", err
		}
	}
	if db == nil {
		return "", nil
	}
	limit, _ := strconv.Atoi(parsed.or("--limit", "50"))
	rows, err := db.query(selectMetadata+"WHERE e.sequence > ? ORDER BY e.sequence", anchor)
	if err != nil {
		return "", err
	}
	defer rows.Close()
	var items []string
	last := ""
	for len(items) < limit && rows.Next() {
		e, err := scanEvent(rows.Scan)
		if err != nil {
			return "", err
		}
		if visibleAudience(e, recipient) == nil {
			continue
		}
		item := `{"id":` + jsonString(e.id) + `,"op":` + jsonString(e.operation) + `,"from":` + jsonString(e.sender) +
			`,"thread":` + jsonString(e.thread) + `,"type":` + jsonString(e.kind) + `,"status":` + jsonString(e.status)
		if !e.original {
			item += `,"parent":` + jsonString(e.parent.String)
		}
		items, last = append(items, item+"}"), e.id
	}
	if err := rows.Err(); err != nil || len(items) == 0 {
		return "", err
	}
	return `{"events":[` + strings.Join(items, ",") + `],"position":` + jsonString(encodePosition(recipient, last)) + "}\n", nil
}

func fetchEvent(db *store, parsed request) (string, error) {
	unavailable := errors.New("message unavailable for this recipient")
	if db == nil {
		return "", unavailable
	}
	e, err := scanEvent(db.row(selectEvent+"WHERE e.message_id = ?", parsed.values["ID"]).Scan)
	if errors.Is(err, sql.ErrNoRows) || err == nil && visibleAudience(e, parsed.values["--to"]) == nil {
		return "", unavailable
	}
	if err != nil {
		return "", err
	}
	return render(e, parsed.has("--raw")), nil
}
