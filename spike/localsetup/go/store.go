package main

import (
	"context"
	"database/sql"
	"errors"
	"fmt"
	"io/fs"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"runtime"
	"strings"
)

const (
	storeName      = "currierforge.sqlite3"
	appID          = 0x43524647
	schemaVersion  = 3
	beginImmediate = "BEGIN IMMEDIATE"
)

var (
	legacyFile  = regexp.MustCompile(`^BUS-[0-9].*\.md$`)
	createStore = []string{`
        CREATE TABLE events (
            sequence INTEGER PRIMARY KEY,
            message_id TEXT NOT NULL UNIQUE,
            operation TEXT NOT NULL,
            timestamp TEXT NOT NULL,
            hour TEXT NOT NULL,
            sender TEXT NOT NULL,
            audience TEXT NOT NULL,
            thread TEXT NOT NULL,
            kind TEXT NOT NULL,
            priority TEXT NOT NULL,
            status TEXT NOT NULL,
            reference TEXT NOT NULL,
            parent TEXT,
            body TEXT NOT NULL
        )
    `,
		"CREATE INDEX events_hour ON events(hour, sequence)",
		"CREATE INDEX events_parent ON events(parent, status)",
		fmt.Sprintf("PRAGMA application_id = %d", appID), `
            CREATE TABLE IF NOT EXISTS post_requests (
                sender TEXT NOT NULL,
                request_id TEXT NOT NULL,
                message_id TEXT NOT NULL REFERENCES events(message_id),
                PRIMARY KEY (sender, request_id)
            )
        `,
		fmt.Sprintf("PRAGMA user_version = %d", schemaVersion),
	}
)

type store struct {
	pool *sql.DB
	conn *sql.Conn
}

func (s *store) exec(text string, arguments ...any) error {
	_, err := s.conn.ExecContext(context.Background(), text, arguments...)
	return err
}

func (s *store) row(text string, arguments ...any) *sql.Row {
	return s.conn.QueryRowContext(context.Background(), text, arguments...)
}

func (s *store) query(text string, arguments ...any) (*sql.Rows, error) {
	return s.conn.QueryContext(context.Background(), text, arguments...)
}

func (s *store) close() {
	s.conn.Close()
	s.pool.Close()
}

func (s *store) transaction(begin string, work func() error) error {
	if err := s.exec(begin); err != nil {
		return err
	}
	err := work()
	if err == nil {
		err = s.exec("COMMIT")
	}
	if err != nil {
		s.exec("ROLLBACK")
	}
	return err
}

func storeDirectory() (string, error) {
	home, homeError := os.UserHomeDir()
	if explicit, set := os.LookupEnv("BUS_DIR"); set {
		if explicit == "" {
			return "", errors.New("BUS_DIR is empty")
		}
		if explicit == "~" || strings.HasPrefix(explicit, "~/") || runtime.GOOS == "windows" && strings.HasPrefix(explicit, `~\`) {
			if homeError != nil {
				return "", homeError
			}
			explicit = filepath.Join(home, explicit[1:])
		}
		return filepath.Abs(explicit)
	}
	if runtime.GOOS == "windows" {
		if local := os.Getenv("LOCALAPPDATA"); local != "" {
			return filepath.Abs(filepath.Join(local, "CurrierForge"))
		}
		return filepath.Join(home, "AppData", "Local", "CurrierForge"), homeError
	}
	if state := os.Getenv("XDG_STATE_HOME"); filepath.IsAbs(state) {
		return filepath.Join(state, "currierforge"), nil
	}
	return filepath.Join(home, ".local", "state", "currierforge"), homeError
}

func isDirectory(path string) bool {
	info, err := os.Stat(path)
	return err == nil && info.IsDir()
}

func storePath() (string, error) {
	root, err := storeDirectory()
	if err != nil {
		return "", err
	}
	archive := filepath.Join(root, "archive")
	_, err = os.Stat(filepath.Join(root, ".lock"))
	legacy := err == nil || isDirectory(filepath.Join(root, "queue")) && isDirectory(archive)
	for _, directory := range []string{root, archive} {
		entries, _ := os.ReadDir(directory)
		for _, entry := range entries {
			legacy = legacy || legacyFile.MatchString(entry.Name())
		}
	}
	if legacy {
		return "", errors.New("BUS_DIR is a legacy Bash store; choose a separate CurrierForge directory")
	}
	return filepath.Join(root, storeName), nil
}

func createPrivate(path string) error {
	directory := filepath.Dir(path)
	if err := os.MkdirAll(filepath.Dir(directory), 0o700); err != nil {
		return err
	}
	if err := makePrivateDirectory(directory); err != nil && !errors.Is(err, fs.ErrExist) {
		return err
	}
	if err := makePrivateFile(path); err != nil && !errors.Is(err, fs.ErrExist) {
		return err
	}
	return nil
}

func connect(name string) (*store, error) {
	pool, err := sql.Open("sqlite", name)
	if err != nil {
		return nil, err
	}
	conn, err := pool.Conn(context.Background())
	if err != nil {
		pool.Close()
		return nil, err
	}
	db := &store{pool, conn}
	if err := db.exec("PRAGMA busy_timeout = 2000"); err != nil {
		db.close()
		return nil, err
	}
	return db, nil
}

func fileURI(path string) string {
	path = filepath.ToSlash(path)
	if !strings.HasPrefix(path, "/") {
		path = "/" + path
	}
	return (&url.URL{Scheme: "file", Path: path}).String()
}

func (s *store) requireDeleteJournal() error {
	var mode string
	if err := s.row("PRAGMA journal_mode").Scan(&mode); err != nil {
		return err
	}
	if mode != "delete" {
		return errors.New("store must use SQLite DELETE journal mode")
	}
	return nil
}

func (s *store) version() (int, error) {
	var application, version int
	var objects bool
	if err := errors.Join(s.row("PRAGMA application_id").Scan(&application), s.row("PRAGMA user_version").Scan(&version),
		s.row("SELECT EXISTS (SELECT 1 FROM sqlite_schema)").Scan(&objects)); err != nil {
		return 0, err
	}
	if application == appID && version >= 1 && version <= schemaVersion {
		return version, nil
	}
	if application != 0 || version != 0 || objects {
		return 0, errors.New("store is not an empty or supported CurrierForge database")
	}
	return 0, nil
}

func (s *store) initialize() error {
	var version int
	inspect := func() (err error) {
		version, err = s.version()
		if err == nil && version != 0 && version != schemaVersion {
			err = fmt.Errorf("store version %d needs an upgrade that this prototype does not include", version)
		}
		return err
	}
	if err := s.transaction("BEGIN", inspect); err != nil || version == schemaVersion {
		return err
	}
	return s.transaction(beginImmediate, func() error {
		if err := inspect(); err != nil || version == schemaVersion {
			return err
		}
		for _, statement := range createStore {
			if err := s.exec(statement); err != nil {
				return err
			}
		}
		return nil
	})
}

func openStore() (*store, error) {
	path, err := storePath()
	if err != nil {
		return nil, err
	}
	if err := createPrivate(path); err != nil {
		return nil, err
	}
	db, err := connect(fileURI(path))
	if err != nil {
		return nil, err
	}
	for _, step := range []func() error{
		db.requireDeleteJournal,
		func() error { return db.exec("PRAGMA synchronous = FULL") },
		func() error { return db.exec("PRAGMA foreign_keys = ON") },
		db.initialize,
	} {
		if err := step(); err != nil {
			db.close()
			return nil, err
		}
	}
	return db, nil
}

func openQueryStore() (*store, error) {
	path, err := storePath()
	if err != nil {
		return nil, err
	}
	if _, err := os.Stat(path); errors.Is(err, fs.ErrNotExist) {
		return nil, nil
	} else if err != nil {
		return nil, err
	}
	db, err := connect(fileURI(path) + "?mode=ro")
	if err != nil {
		return nil, err
	}
	var version int
	if err = db.exec("BEGIN"); err == nil {
		if err = db.requireDeleteJournal(); err == nil {
			version, err = db.version()
		}
	}
	if err != nil || version == 0 {
		db.close()
		return nil, err
	}
	return db, nil
}

func (s *store) trace() error {
	path := os.Getenv("CF_SPIKE_TRACE")
	if path == "" {
		return nil
	}
	var application, version, synchronous, foreign, busy int
	var journal string
	if err := errors.Join(s.row("PRAGMA application_id").Scan(&application), s.row("PRAGMA user_version").Scan(&version),
		s.row("PRAGMA journal_mode").Scan(&journal), s.row("PRAGMA synchronous").Scan(&synchronous),
		s.row("PRAGMA foreign_keys").Scan(&foreign), s.row("PRAGMA busy_timeout").Scan(&busy)); err != nil {
		return err
	}
	file, err := os.OpenFile(path, os.O_APPEND|os.O_CREATE|os.O_WRONLY, 0o600)
	if err != nil {
		return err
	}
	_, err = fmt.Fprintf(file, `{"application_id":%d,"user_version":%d,"journal_mode":%s,"synchronous":%d,`+
		`"foreign_keys":%d,"busy_timeout_ms":%d,"begin":%s}`+"\n",
		application, version, jsonString(journal), synchronous, foreign, busy, jsonString(beginImmediate))
	return errors.Join(err, file.Close())
}

func stopAt(point string) {
	if os.Getenv("CF_SPIKE_STOP") == point {
		os.Exit(70)
	}
}
