mod events;
mod private;
mod store;
mod text;

use std::collections::HashMap;
use std::env;
use std::io::{self, Write};
use std::process::ExitCode;

use rusqlite::Connection;

use store::{Failure, Outcome, create_private, open_query_store, open_store, refuse, store_path};
use text::{
    Checked, any_value, audience_value, escape_header, header_value, json_string, limit_value,
    routing_label, sender_value, since_value,
};

const HELP: &str = "usage: currierforge COMMAND [OPTIONS]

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
";

type Check = Option<fn(&str) -> Checked>;
type Options = &'static [(&'static str, Check)];

pub struct Request {
    pub command: String,
    values: HashMap<&'static str, String>,
}

impl Request {
    pub fn has(&self, name: &str) -> bool {
        self.values.contains_key(name)
    }

    pub fn get(&self, name: &str) -> Option<&str> {
        self.values.get(name).map(String::as_str)
    }

    pub fn or(&self, name: &str, fallback: &str) -> String {
        self.get(name).unwrap_or(fallback).to_owned()
    }
}

fn command_options(command: &str) -> Option<(Options, &'static [&'static str])> {
    Some(match command {
        "setup" | "version" => (&[], &[]),
        "post" => (
            &[
                ("--from", Some(sender_value)),
                ("--to", Some(audience_value)),
                ("--thread", Some(header_value)),
                ("--type", Some(header_value)),
                ("--prio", Some(header_value)),
                ("--status", Some(header_value)),
                ("--re", Some(header_value)),
                ("--request-id", Some(header_value)),
                ("--body", Some(any_value)),
                ("--body-file", Some(any_value)),
            ],
            &["--from", "--to"],
        ),
        "read" => (
            &[
                ("--to", Some(routing_label)),
                ("--thread", Some(header_value)),
                ("--type", Some(header_value)),
                ("--since", Some(since_value)),
                ("--open", None),
                ("--all-hours", None),
                ("--raw", None),
            ],
            &[],
        ),
        "inbox" => (
            &[
                ("--to", Some(sender_value)),
                ("--after", Some(any_value)),
                ("--limit", Some(limit_value)),
            ],
            &["--to"],
        ),
        "fetch" => (
            &[
                ("ID", Some(any_value)),
                ("--to", Some(sender_value)),
                ("--raw", None),
            ],
            &["ID", "--to"],
        ),
        "ack" | "done" => (
            &[("ID", Some(header_value)), ("--from", Some(sender_value))],
            &["ID", "--from"],
        ),
        _ => return None,
    })
}

fn is_negative_number(text: &str) -> bool {
    let digits = |part: &str| part.bytes().all(|byte| byte.is_ascii_digit());
    let number = &text[1..];
    let (whole, last) = number.rsplit_once('.').unwrap_or(("", number));
    digits(whole) && digits(last) && !last.is_empty()
}

fn looks_like_option(options: Options, text: &str) -> bool {
    if !text.starts_with('-') || text == "-" {
        return false;
    }
    let name = text.split_once('=').map_or(text, |(name, _)| name);
    text.starts_with("-h")
        || options.iter().any(|(known, _)| *known == name)
        || !is_negative_number(text) && !text.contains(' ')
}

fn usage<T>(reason: String) -> Outcome<T> {
    Err(Failure::Usage(reason))
}

fn parse(arguments: &[String]) -> Outcome<Request> {
    let is_help = |text: &String| text == "-h" || text == "--help";
    let help = || Request {
        command: "help".into(),
        values: HashMap::new(),
    };
    let Some(command) = arguments
        .first()
        .filter(|first| *first != "help" && !is_help(first))
    else {
        return Ok(help());
    };
    let Some((options, required)) = command_options(command) else {
        return usage(format!("unknown command: {}", escape_header(command)));
    };
    let mut request = Request {
        command: command.clone(),
        values: HashMap::new(),
    };
    let mut rest = arguments[1..].iter();
    while let Some(text) = rest.next() {
        if is_help(text) {
            return Ok(help());
        }
        let (name, attached) = if !looks_like_option(options, text) {
            ("ID", Some(text.as_str()))
        } else {
            text.split_once('=')
                .map_or((text.as_str(), None), |(name, value)| (name, Some(value)))
        };
        let found = options.iter().find(|(known, _)| *known == name);
        let Some((name, check)) = found.filter(|_| name != "ID" || !request.has("ID")) else {
            return usage(format!("unexpected argument: {}", escape_header(text)));
        };
        let Some(check) = check else {
            if attached.is_some() {
                return usage(format!("{name} takes no value"));
            }
            request.values.insert(name, String::new());
            continue;
        };
        let value = match attached {
            Some(value) => value,
            None => match rest.next().filter(|next| !looks_like_option(options, next)) {
                Some(next) => next,
                None => return usage(format!("{name} needs a value")),
            },
        };
        match check(value) {
            Ok(checked) => request.values.insert(name, checked),
            Err(reason) => return usage(format!("{name}: {reason}")),
        };
    }
    if let Some(missing) = required.iter().find(|name| !request.has(name)) {
        return usage(format!("{missing} is required"));
    }
    if command == "post" && request.has("--body") == request.has("--body-file") {
        return usage("use one of --body or --body-file".into());
    }
    Ok(request)
}

fn setup() -> Outcome<String> {
    let path = store_path()?;
    let directory = path.parent().unwrap_or(&path);
    create_private(&path)?;
    let shown = escape_header(&directory.display().to_string());
    if !private::is_private(directory, true)? || !private::is_private(&path, false)? {
        return refuse(format!(
            "the store is not private to this account; restrict it or set BUS_DIR to a new directory: {shown}"
        ));
    }
    open_store()?;
    let executable = escape_header(&env::current_exe()?.display().to_string());
    Ok(format!(
        "store ready: {shown}\nnext: \"{executable}\" post --from ALICE --to BOB --body \"Hello\"\n"
    ))
}

fn version() -> Outcome<String> {
    let db = Connection::open_in_memory()?;
    let (number, source): (String, String) =
        db.query_row("SELECT sqlite_version(), sqlite_source_id()", [], |row| {
            Ok((row.get(0)?, row.get(1)?))
        })?;
    let options = db
        .prepare("PRAGMA compile_options")?
        .query_map([], |row| Ok(json_string(&row.get::<_, String>(0)?)))?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    Ok(format!(
        "{{\"candidate\":\"rust\",\"toolchain\":{},\"sqlite_version\":{},\"sqlite_source_id\":{},\
         \"compile_options\":[{}]}}\n",
        json_string(env!("CF_RUSTC_VERSION")),
        json_string(&number),
        json_string(&source),
        options.join(",")
    ))
}

#[cfg(windows)]
fn stdout_is_open() -> bool {
    use std::os::windows::io::AsRawHandle;
    let handle = io::stdout().as_raw_handle();
    !handle.is_null() && handle as isize != -1
}

#[cfg(unix)]
fn stdout_is_open() -> bool {
    use std::sync::atomic::{AtomicBool, Ordering};

    const F_GETFD: i32 = 1;
    static OPEN: AtomicBool = AtomicBool::new(false);

    unsafe extern "C" {
        fn fcntl(descriptor: i32, command: i32, ...) -> i32;
    }

    extern "C" fn record() {
        OPEN.store(unsafe { fcntl(1, F_GETFD) } >= 0, Ordering::Relaxed);
    }

    #[used]
    #[unsafe(link_section = ".init_array")]
    static BEFORE_MAIN: extern "C" fn() = record;

    OPEN.load(Ordering::Relaxed)
}

fn write_event(request: &Request) -> Outcome<String> {
    if !stdout_is_open() {
        let operation = if request.command == "post" {
            "post"
        } else {
            "receipt"
        };
        return refuse(format!(
            "stdout is unavailable; {operation} was not attempted"
        ));
    }
    Ok(events::add_event(&open_store()?, request)? + "\n")
}

fn run() -> Outcome<()> {
    let Ok(arguments) = env::args_os()
        .skip(1)
        .map(|text| text.into_string())
        .collect::<Result<Vec<_>, _>>()
    else {
        return refuse("arguments must be valid UTF-8");
    };
    let request = parse(&arguments)?;
    let output = match request.command.as_str() {
        "help" => HELP.into(),
        "setup" => setup()?,
        "version" => version()?,
        "read" => events::read_inbox(&request)?,
        "inbox" => events::inbox_page(open_query_store()?.as_ref(), &request)?,
        "fetch" => events::fetch_event(open_query_store()?.as_ref(), &request)?,
        _ => write_event(&request)?,
    };
    if !output.is_empty() && !stdout_is_open() {
        return refuse("stdout is unavailable; output was not attempted");
    }
    let mut stdout = io::stdout().lock();
    if let Err(error) = stdout
        .write_all(output.as_bytes())
        .and_then(|()| stdout.flush())
    {
        return refuse(match request.command.as_str() {
            "post" => format!(
                "post committed as {}; could not write ID to stdout: {error}",
                output.trim_end()
            ),
            "ack" | "done" => {
                format!(
                    "{} receipt committed; could not write confirmation to stdout: {error}",
                    request.command
                )
            }
            _ => format!("could not write output to stdout: {error}"),
        });
    }
    Ok(())
}

fn main() -> ExitCode {
    let (detail, code) = match run() {
        Ok(()) => return ExitCode::SUCCESS,
        Err(Failure::Refused(detail)) => (detail, 1),
        Err(Failure::Usage(detail)) => (detail, 2),
    };
    let _ = writeln!(io::stderr(), "currierforge: {}", detail.replace('\n', " "));
    ExitCode::from(code)
}
