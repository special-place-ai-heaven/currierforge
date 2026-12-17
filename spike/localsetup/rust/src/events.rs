use std::collections::{HashMap, HashSet};
use std::env;
use std::fs;

use chrono::{DateTime, Days, Local, NaiveTime, Offset, TimeDelta, TimeZone, Utc};
use rusqlite::{Connection, OptionalExtension, Row, params, params_from_iter};

use crate::Request;
use crate::store::{Outcome, open_store, refuse, stop_at, trace, transaction, write_transaction};
use crate::text::{
    addressed_sender, audience_names, decode_position, encode_position, escape_body, escape_header,
    json_string, needs_line_count, stored_label,
};

const IS_ORIGINAL: &str = "
    e.operation = 'post' AND e.parent IS NULL
    AND NOT (e.kind = 'STATUS' AND e.thread = '-' AND e.audience = '@ALL'
             AND e.status IN ('ACK', 'DONE', 'REJECTED') AND e.reference <> '-')
";

fn with_originals(query: &str) -> String {
    format!(
        "WITH originals AS (SELECT e.message_id, e.audience, e.thread, e.sender, e.hour
         FROM events AS e WHERE {IS_ORIGINAL}) {query}"
    )
}

fn select_events(body: &str, tail: &str) -> String {
    with_originals(&format!(
        "SELECT {body}, e.sequence, e.message_id, e.operation, e.timestamp, e.sender, e.audience, e.thread, e.kind,
         e.priority, e.status, e.reference, e.parent, ({IS_ORIGINAL}), parent.audience, parent.thread, parent.sender
         FROM events AS e LEFT JOIN originals AS parent ON parent.message_id = e.parent {tail}"
    ))
}

struct Event {
    body: String,
    sequence: i64,
    id: String,
    operation: String,
    timestamp: String,
    sender: String,
    audience: String,
    thread: String,
    kind: String,
    priority: String,
    status: String,
    reference: String,
    parent: Option<String>,
    original: bool,
    parent_audience: Option<String>,
    parent_thread: Option<String>,
    parent_sender: Option<String>,
}

impl Event {
    fn read(row: &Row) -> rusqlite::Result<Event> {
        Ok(Event {
            body: row.get(0)?,
            sequence: row.get(1)?,
            id: row.get(2)?,
            operation: row.get(3)?,
            timestamp: row.get(4)?,
            sender: row.get(5)?,
            audience: row.get(6)?,
            thread: row.get(7)?,
            kind: row.get(8)?,
            priority: row.get(9)?,
            status: row.get(10)?,
            reference: row.get(11)?,
            parent: row.get(12)?,
            original: row.get(13)?,
            parent_audience: row.get(14)?,
            parent_thread: row.get(15)?,
            parent_sender: row.get(16)?,
        })
    }
}

fn utc_hour(instant: DateTime<Utc>) -> String {
    instant.format("%Y-%m-%d-%H").to_string()
}

struct Post {
    audience: String,
    thread: String,
    kind: String,
    priority: String,
    status: String,
    reference: String,
    parent: Option<String>,
    body: String,
}

fn new_post(request: &Request, sender: &str) -> Outcome<Post> {
    if request.command != "post" {
        let (status, reference) = (request.command.to_uppercase(), request.or("ID", ""));
        return Ok(Post {
            audience: "@ALL".into(),
            thread: "-".into(),
            kind: "STATUS".into(),
            priority: "normal".into(),
            body: format!("{sender} {status} on {reference}"),
            parent: Some(reference.clone()),
            status,
            reference,
        });
    }
    let body = match request.get("--body-file") {
        Some(path) => match String::from_utf8(fs::read(path)?) {
            Ok(body) => body,
            Err(_) => return refuse("the body file is not valid UTF-8"),
        },
        None => request.or("--body", ""),
    };
    if body.is_empty() {
        return refuse("empty body");
    }
    let (audience, thread, kind) = (
        request.or("--to", ""),
        request.or("--thread", "-"),
        request.or("--type", "FYI"),
    );
    let (status, reference) = (request.or("--status", "OPEN"), request.or("--re", "-"));
    let manual = kind == "STATUS"
        && thread == "-"
        && audience == "@ALL"
        && matches!(status.as_str(), "ACK" | "DONE" | "REJECTED");
    let parent = manual.then(|| reference.clone());
    Ok(Post {
        audience,
        thread,
        kind,
        priority: request.or("--prio", "normal"),
        status,
        reference,
        parent,
        body,
    })
}

pub fn add_event(db: &Connection, request: &Request) -> Outcome<String> {
    if env::var_os("CF_SPIKE_STOP")
        .is_some_and(|stop| !stop.is_empty() && stop != "before_commit" && stop != "after_commit")
    {
        return refuse("CF_SPIKE_STOP must be before_commit or after_commit");
    }
    let (command, sender, key) = (
        &request.command,
        request.or("--from", ""),
        request.get("--request-id"),
    );
    let post = new_post(request, &sender)?;
    let (result, written) = write_transaction(db, || {
        trace(db)?;
        if let Some(key) = key {
            let existing: Option<(String, bool)> = db
                .query_row(
                    "SELECT e.message_id, (e.audience, e.thread, e.kind, e.priority, e.status, e.reference, e.body)
                     = (?, ?, ?, ?, ?, ?, ?)
                     FROM post_requests AS request JOIN events AS e ON e.message_id = request.message_id
                     WHERE request.sender = ? AND request.request_id = ?",
                    params![
                        post.audience, post.thread, post.kind, post.priority, post.status, post.reference, post.body,
                        sender, key
                    ],
                    |row| Ok((row.get(0)?, row.get(1)?)),
                )
                .optional()?;
            match existing {
                Some((id, true)) => return Ok((id, false)),
                Some(_) => {
                    return refuse("request ID conflicts with a different post by this sender");
                }
                None => {}
            }
        }
        if post.parent.is_some() && receipt_recorded(db, command, &sender, &post)? {
            return Ok(("ok".into(), false));
        }
        let now = Local::now();
        let stamp = now.format("%Y-%m-%dT%H:%M:%S%:z").to_string();
        let mut random = [0; 16];
        if let Err(error) = getrandom::fill(&mut random) {
            return refuse(error.to_string());
        }
        let random = u128::from_be_bytes(random) & !(0xf << 76) & !(3 << 62) | 4 << 76 | 2 << 62;
        let id = format!("MSG-{stamp}-{sender}-{random:032x}");
        db.execute(
            "INSERT INTO events (
                message_id, operation, timestamp, hour, sender, audience, thread,
                kind, priority, status, reference, parent, body
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            params![
                id,
                command,
                stamp,
                utc_hour(now.to_utc()),
                sender,
                post.audience,
                post.thread,
                post.kind,
                post.priority,
                post.status,
                post.reference,
                post.parent,
                post.body
            ],
        )?;
        if let Some(key) = key {
            db.execute(
                "INSERT INTO post_requests (sender, request_id, message_id) VALUES (?, ?, ?)",
                params![sender, key, id],
            )?;
        }
        stop_at("before_commit");
        Ok((if command == "post" { id } else { "ok".into() }, true))
    })?;
    if written {
        stop_at("after_commit");
    }
    Ok(result)
}

fn receipt_recorded(db: &Connection, command: &str, sender: &str, post: &Post) -> Outcome<bool> {
    let audience: Option<String> = db
        .query_row(
            &with_originals("SELECT audience FROM originals WHERE message_id = ?"),
            [&post.parent],
            |row| row.get(0),
        )
        .optional()?;
    let Some(audience) = audience else {
        return refuse("receipt target must be an existing original message ID");
    };
    if addressed_sender(sender, &audience_names(&audience)).is_none() {
        return refuse("receipt sender is not a recipient of the original message");
    }
    if command == "post" {
        return Ok(false);
    }
    let mut statement = db.prepare(
        "SELECT sender FROM events WHERE parent = ? AND operation = ? AND reference = ? AND kind = ? AND status = ?",
    )?;
    let names = statement
        .query_map(
            params![post.parent, command, post.reference, post.kind, post.status],
            |row| row.get::<_, String>(0),
        )?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    Ok(names.iter().any(|name| stored_label(name) == sender))
}

fn render(event: &Event, raw: bool) -> String {
    let field = |value: &str| {
        if raw {
            value.to_owned()
        } else {
            escape_header(value)
        }
    };
    let mut result = String::new();
    if event.operation != "post" {
        result = format!(
            "READ {} BY {} @ {}\n",
            field(&event.reference),
            field(&event.sender),
            field(&event.timestamp)
        );
        if event.operation == "seen" {
            return result;
        }
    }
    for (label, value) in [
        ("### ", &event.id),
        ("FROM: ", &event.sender),
        ("TO: ", &event.audience),
        ("THREAD: ", &event.thread),
        ("TYPE: ", &event.kind),
        ("PRIORITY: ", &event.priority),
        ("STATUS: ", &event.status),
        ("RE: ", &event.reference),
    ] {
        result += &format!("{label}{}\n", field(value));
    }
    if needs_line_count(&event.body) {
        result += &format!("BODY-LINES: {}\n", event.body.matches('\n').count() + 1);
    }
    let body = if raw {
        event.body.clone()
    } else {
        escape_body(&event.body)
    };
    result + "---\n" + &body + "\n===\n"
}

fn visible_audience(event: &Event, recipient: Option<&str>) -> Option<HashSet<String>> {
    let audience = audience_names(if event.original {
        &event.audience
    } else {
        event.parent_audience.as_ref()?
    });
    if !event.original {
        addressed_sender(&event.sender, &audience)?;
    }
    if let Some(recipient) = recipient
        && !audience.contains("@ALL")
        && !audience.contains(recipient)
        && (event.original || event.parent_sender.as_deref().map(stored_label) != Some(recipient))
    {
        return None;
    }
    Some(audience)
}

fn local_cutoff(now: DateTime<Utc>, clock: NaiveTime) -> DateTime<Utc> {
    let mut wall = now.with_timezone(&Local).date_naive().and_time(clock);
    loop {
        let latest = [-36, 36]
            .into_iter()
            .map(|hours| {
                let offset = Local
                    .offset_from_utc_datetime(&(wall + TimeDelta::hours(hours)))
                    .fix();
                (wall - TimeDelta::seconds(offset.local_minus_utc().into())).and_utc()
            })
            .filter(|instant| {
                *instant <= now && instant.with_timezone(&Local).naive_local() == wall
            })
            .max();
        if let Some(latest) = latest {
            return latest;
        }
        wall = wall - Days::new(1);
    }
}

pub fn read_inbox(request: &Request) -> Outcome<String> {
    let db = open_store()?;
    let now = Utc::now();
    let (filter, hours) = if request.has("--all-hours") {
        ("", vec![])
    } else {
        (
            "WHERE e.hour IN (?, ?)",
            vec![utc_hour(now - TimeDelta::hours(1)), utc_hour(now)],
        )
    };
    let mut finished: HashMap<String, HashSet<String>> = HashMap::new();
    let mut records = transaction(&db, "BEGIN", || {
        let tail = format!("{filter} ORDER BY e.hour, e.sequence");
        let records = db
            .prepare(&select_events("e.body", &tail))?
            .query_map(params_from_iter(&hours), Event::read)?
            .collect::<rusqlite::Result<Vec<_>>>()?;
        if request.has("--open") {
            load_finished(&db, filter, &hours, &mut finished)?;
        }
        Ok(records)
    })?;
    if records.is_empty() {
        return Ok("(no messages this hour)\n".into());
    }
    if let Some(clock) = request.get("--since") {
        let Ok(clock) = NaiveTime::parse_from_str(clock, "%H:%M") else {
            return refuse("expected HH:MM (00:00 through 23:59)");
        };
        records = events_since(records, local_cutoff(now, clock))?;
    }
    Ok(records
        .iter()
        .filter(|event| wanted(event, request, &finished))
        .map(|event| render(event, request.has("--raw")))
        .collect())
}

fn load_finished(
    db: &Connection,
    filter: &str,
    hours: &[String],
    finished: &mut HashMap<String, HashSet<String>>,
) -> Outcome<()> {
    let mut statement = db.prepare(&with_originals(&format!(
        "SELECT completion.parent, completion.sender, e.audience
         FROM originals AS e JOIN events AS completion ON completion.parent = e.message_id
             AND completion.status IN ('DONE', 'REJECTED') {filter}"
    )))?;
    let mut rows = statement.query(params_from_iter(hours))?;
    while let Some(row) = rows.next()? {
        let (parent, sender, audience): (String, String, String) =
            (row.get(0)?, row.get(1)?, row.get(2)?);
        if let Some(name) = addressed_sender(&sender, &audience_names(&audience)) {
            finished.entry(parent).or_default().insert(name);
        }
    }
    Ok(())
}

fn events_since(records: Vec<Event>, cutoff: DateTime<Utc>) -> Outcome<Vec<Event>> {
    let mut matching = vec![];
    for event in records {
        match DateTime::parse_from_rfc3339(&event.timestamp) {
            Ok(instant) if instant >= cutoff => matching.push(event),
            Ok(_) => {}
            Err(_) => {
                return refuse(format!(
                    "invalid offset-aware timestamp for event {}",
                    escape_header(&event.id)
                ));
            }
        }
    }
    Ok(matching)
}

fn wanted(event: &Event, request: &Request, finished: &HashMap<String, HashSet<String>>) -> bool {
    let recipient = request.get("--to");
    let Some(audience) = visible_audience(event, recipient) else {
        return false;
    };
    let thread = if event.original {
        &event.thread
    } else {
        event.parent_thread.as_ref().unwrap_or(&event.thread)
    };
    if request
        .get("--thread")
        .is_some_and(|wanted| wanted != stored_label(thread))
        || request
            .get("--type")
            .is_some_and(|wanted| wanted != stored_label(&event.kind))
    {
        return false;
    }
    if !request.has("--open") {
        return true;
    }
    if !event.original || event.status != "OPEN" {
        return false;
    }
    let Some(done) = finished.get(&event.id) else {
        return true;
    };
    !recipient.is_some_and(|name| done.contains(name))
        && (audience.contains("@ALL") || !audience.is_subset(done))
}

fn inbox_anchor(db: Option<&Connection>, recipient: &str, position: &str) -> Outcome<i64> {
    let invalid = "invalid inbox position for this recipient and store";
    let (Some(db), Some(payload)) = (db, decode_position(position)) else {
        return refuse(invalid);
    };
    let id: Option<String> = db
        .query_row("SELECT json_extract(?, '$[2]')", [payload], |row| {
            row.get(0)
        })
        .unwrap_or(None);
    let Some(id) = id.filter(|id| encode_position(recipient, id) == position) else {
        return refuse(invalid);
    };
    let anchor = db
        .query_row(
            &select_events("''", "WHERE e.message_id = ?"),
            [id],
            Event::read,
        )
        .optional()?;
    match anchor.filter(|event| visible_audience(event, Some(recipient)).is_some()) {
        Some(event) => Ok(event.sequence),
        None => refuse(invalid),
    }
}

pub fn inbox_page(db: Option<&Connection>, request: &Request) -> Outcome<String> {
    let recipient = request.or("--to", "");
    let anchor = match request.get("--after") {
        Some(position) => inbox_anchor(db, &recipient, position)?,
        None => 0,
    };
    let Some(db) = db else {
        return Ok(String::new());
    };
    let limit: usize = request.or("--limit", "50").parse().unwrap_or(50);
    let mut statement = db.prepare(&select_events(
        "''",
        "WHERE e.sequence > ? ORDER BY e.sequence",
    ))?;
    let mut rows = statement.query([anchor])?;
    let (mut items, mut last) = (vec![], String::new());
    while items.len() < limit
        && let Some(row) = rows.next()?
    {
        let event = Event::read(row)?;
        if visible_audience(&event, Some(&recipient)).is_none() {
            continue;
        }
        let mut fields = vec![
            ("id", &event.id),
            ("op", &event.operation),
            ("from", &event.sender),
            ("thread", &event.thread),
            ("type", &event.kind),
            ("status", &event.status),
        ];
        if let (false, Some(parent)) = (event.original, &event.parent) {
            fields.push(("parent", parent));
        }
        let fields: Vec<_> = fields
            .iter()
            .map(|(name, value)| format!("\"{name}\":{}", json_string(value)))
            .collect();
        items.push(format!("{{{}}}", fields.join(",")));
        last = event.id;
    }
    if items.is_empty() {
        return Ok(String::new());
    }
    let position = json_string(&encode_position(&recipient, &last));
    Ok(format!(
        "{{\"events\":[{}],\"position\":{position}}}\n",
        items.join(",")
    ))
}

pub fn fetch_event(db: Option<&Connection>, request: &Request) -> Outcome<String> {
    let found = match db {
        Some(db) => db
            .query_row(
                &select_events("e.body", "WHERE e.message_id = ?"),
                [request.or("ID", "")],
                Event::read,
            )
            .optional()?,
        None => None,
    };
    match found.filter(|event| visible_audience(event, request.get("--to")).is_some()) {
        Some(event) => Ok(render(&event, request.has("--raw"))),
        None => refuse("message unavailable for this recipient"),
    }
}
