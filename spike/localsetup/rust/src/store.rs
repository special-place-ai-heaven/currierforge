use std::env;
use std::fs;
use std::io::{ErrorKind, Write};
use std::path::{Path, PathBuf};
use std::time::Duration;

use rusqlite::{Connection, ErrorCode, OpenFlags};

use crate::private;
use crate::text::json_string;

const STORE_NAME: &str = "currierforge.sqlite3";
const APP_ID: i64 = 0x43524647;
const SCHEMA_VERSION: i64 = 3;
const BEGIN_IMMEDIATE: &str = "BEGIN IMMEDIATE";
const CREATE_STORE: &str = "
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
        );
        CREATE INDEX events_hour ON events(hour, sequence);
        CREATE INDEX events_parent ON events(parent, status);
            CREATE TABLE IF NOT EXISTS post_requests (
                sender TEXT NOT NULL,
                request_id TEXT NOT NULL,
                message_id TEXT NOT NULL REFERENCES events(message_id),
                PRIMARY KEY (sender, request_id)
            );
";

pub enum Failure {
    Usage(String),
    Refused(String),
}

pub type Outcome<T> = Result<T, Failure>;

pub fn refuse<T>(reason: impl Into<String>) -> Outcome<T> {
    Err(Failure::Refused(reason.into()))
}

impl From<rusqlite::Error> for Failure {
    fn from(error: rusqlite::Error) -> Self {
        Failure::Refused(match error.sqlite_error_code() {
            Some(ErrorCode::DatabaseBusy | ErrorCode::DatabaseLocked) => "store busy; retry".into(),
            _ => error.to_string(),
        })
    }
}

impl From<std::io::Error> for Failure {
    fn from(error: std::io::Error) -> Self {
        Failure::Refused(error.to_string())
    }
}

pub fn transaction<T>(
    db: &Connection,
    begin: &str,
    work: impl FnOnce() -> Outcome<T>,
) -> Outcome<T> {
    db.execute_batch(begin)?;
    let result = work().and_then(|value| Ok(db.execute_batch("COMMIT").map(|()| value)?));
    if result.is_err() {
        let _ = db.execute_batch("ROLLBACK");
    }
    result
}

pub fn write_transaction<T>(db: &Connection, work: impl FnOnce() -> Outcome<T>) -> Outcome<T> {
    transaction(db, BEGIN_IMMEDIATE, work)
}

fn store_directory() -> Outcome<PathBuf> {
    let home =
        || env::home_dir().ok_or_else(|| Failure::Refused("the home directory is unknown".into()));
    if let Some(explicit) = env::var_os("BUS_DIR") {
        if explicit.is_empty() {
            return refuse("BUS_DIR is empty");
        }
        let path = PathBuf::from(explicit);
        return Ok(std::path::absolute(match path.strip_prefix("~") {
            Ok(rest) => home()?.join(rest),
            Err(_) => path,
        })?);
    }
    if cfg!(windows) {
        return Ok(
            match env::var_os("LOCALAPPDATA").filter(|local| !local.is_empty()) {
                Some(local) => std::path::absolute(PathBuf::from(local).join("CurrierForge"))?,
                None => home()?.join("AppData").join("Local").join("CurrierForge"),
            },
        );
    }
    let state = env::var_os("XDG_STATE_HOME")
        .map(PathBuf::from)
        .filter(|state| state.is_absolute());
    Ok(match state {
        Some(state) => state,
        None => home()?.join(".local").join("state"),
    }
    .join("currierforge"))
}

fn has_legacy_file(directory: &Path) -> bool {
    fs::read_dir(directory)
        .into_iter()
        .flatten()
        .flatten()
        .any(|entry| {
            let name = entry.file_name();
            let name = name.as_encoded_bytes();
            name.starts_with(b"BUS-")
                && name.get(4).is_some_and(u8::is_ascii_digit)
                && name.ends_with(b".md")
        })
}

pub fn store_path() -> Outcome<PathBuf> {
    let root = store_directory()?;
    let archive = root.join("archive");
    if root.join(".lock").exists()
        || root.join("queue").is_dir() && archive.is_dir()
        || has_legacy_file(&root)
        || has_legacy_file(&archive)
    {
        return refuse("BUS_DIR is a legacy Bash store; choose a separate CurrierForge directory");
    }
    Ok(root.join(STORE_NAME))
}

pub fn create_private(path: &Path) -> Outcome<()> {
    let directory = path.parent().unwrap_or(path);
    if let Some(above) = directory.parent() {
        private::make_parents(above)?;
    }
    for made in [private::make_directory(directory), private::make_file(path)] {
        match made {
            Err(error) if error.kind() != ErrorKind::AlreadyExists => return Err(error.into()),
            _ => {}
        }
    }
    Ok(())
}

pub fn pragma<T: rusqlite::types::FromSql>(db: &Connection, name: &str) -> Outcome<T> {
    Ok(db.query_row(&format!("PRAGMA {name}"), [], |row| row.get(0))?)
}

fn connect(path: &Path, flags: OpenFlags) -> Outcome<Connection> {
    let db = Connection::open_with_flags(path, flags | OpenFlags::SQLITE_OPEN_NO_MUTEX)?;
    db.busy_timeout(Duration::from_secs(2))?;
    Ok(db)
}

fn require_delete_journal(db: &Connection) -> Outcome<()> {
    if pragma::<String>(db, "journal_mode")? != "delete" {
        return refuse("store must use SQLite DELETE journal mode");
    }
    Ok(())
}

fn store_version(db: &Connection) -> Outcome<i64> {
    let application: i64 = pragma(db, "application_id")?;
    let version: i64 = pragma(db, "user_version")?;
    if application == APP_ID && (1..=SCHEMA_VERSION).contains(&version) {
        return Ok(version);
    }
    let objects: bool = db.query_row("SELECT EXISTS (SELECT 1 FROM sqlite_schema)", [], |row| {
        row.get(0)
    })?;
    if application != 0 || version != 0 || objects {
        return refuse("store is not an empty or supported CurrierForge database");
    }
    Ok(0)
}

fn needs_schema(db: &Connection) -> Outcome<bool> {
    match store_version(db)? {
        0 => Ok(true),
        SCHEMA_VERSION => Ok(false),
        older => refuse(format!(
            "store version {older} needs an upgrade that this prototype does not include"
        )),
    }
}

pub fn open_store() -> Outcome<Connection> {
    let path = store_path()?;
    create_private(&path)?;
    let db = connect(
        &path,
        OpenFlags::SQLITE_OPEN_READ_WRITE | OpenFlags::SQLITE_OPEN_CREATE,
    )?;
    require_delete_journal(&db)?;
    db.execute_batch("PRAGMA synchronous = FULL; PRAGMA foreign_keys = ON")?;
    if transaction(&db, "BEGIN", || needs_schema(&db))? {
        write_transaction(&db, || {
            if needs_schema(&db)? {
                db.execute_batch(CREATE_STORE)?;
                db.execute_batch(&format!(
                    "PRAGMA application_id = {APP_ID}; PRAGMA user_version = {SCHEMA_VERSION}"
                ))?;
            }
            Ok(())
        })?;
    }
    Ok(db)
}

pub fn open_query_store() -> Outcome<Option<Connection>> {
    let path = store_path()?;
    match fs::metadata(&path) {
        Err(error) if error.kind() == ErrorKind::NotFound => return Ok(None),
        other => other?,
    };
    let db = connect(&path, OpenFlags::SQLITE_OPEN_READ_ONLY)?;
    db.execute_batch("BEGIN")?;
    require_delete_journal(&db)?;
    Ok(if store_version(&db)? == 0 {
        None
    } else {
        Some(db)
    })
}

pub fn trace(db: &Connection) -> Outcome<()> {
    let Some(path) = env::var_os("CF_SPIKE_TRACE").filter(|path| !path.is_empty()) else {
        return Ok(());
    };
    let number = |name| pragma::<i64>(db, name);
    let line = format!(
        "{{\"application_id\":{},\"user_version\":{},\"journal_mode\":{},\"synchronous\":{},\"foreign_keys\":{},\
         \"busy_timeout_ms\":{},\"begin\":{}}}\n",
        number("application_id")?,
        number("user_version")?,
        json_string(&pragma::<String>(db, "journal_mode")?),
        number("synchronous")?,
        number("foreign_keys")?,
        number("busy_timeout")?,
        json_string(BEGIN_IMMEDIATE),
    );
    fs::OpenOptions::new()
        .append(true)
        .create(true)
        .open(path)?
        .write_all(line.as_bytes())?;
    Ok(())
}

pub fn stop_at(point: &str) {
    if env::var_os("CF_SPIKE_STOP").is_some_and(|chosen| chosen == point) {
        std::process::exit(70);
    }
}
