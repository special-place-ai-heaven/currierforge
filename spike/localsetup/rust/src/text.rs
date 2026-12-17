use std::collections::HashSet;
use std::fmt::Write;

use base64::Engine;
use base64::engine::general_purpose::URL_SAFE_NO_PAD;
use unicode_properties::{GeneralCategory, UnicodeGeneralCategory};

pub type Checked = Result<String, String>;

fn is_boundary(char: char) -> bool {
    matches!(
        char,
        '\n' | '\r' | '\u{b}' | '\u{c}' | '\u{1c}'..='\u{1e}' | '\u{85}' | '\u{2028}' | '\u{2029}'
    )
}

fn is_control(char: char) -> bool {
    char.is_control() && char != '\n' && char != '\r'
}

fn is_format(char: char) -> bool {
    char.general_category() == GeneralCategory::Format
}

fn strip(value: &str) -> &str {
    value.trim_matches(|char: char| char.is_whitespace() || matches!(char, '\u{1c}'..='\u{1f}'))
}

pub fn header_value(value: &str) -> Checked {
    let label = strip(value);
    if label.is_empty() || value.contains(is_boundary) || label.contains(is_control) {
        return Err("expected a nonempty single-line value without control characters".into());
    }
    if label.contains(is_format) {
        return Err("Unicode format controls are not allowed in headers".into());
    }
    Ok(label.into())
}

pub fn routing_label(value: &str) -> Checked {
    let label = header_value(value)?;
    if label.contains(',') {
        return Err("expected a single name without commas".into());
    }
    Ok(label)
}

pub fn sender_value(value: &str) -> Checked {
    let label = routing_label(value)?;
    if label == "@ALL" {
        return Err("@ALL is reserved for the audience".into());
    }
    Ok(label)
}

pub fn audience_value(value: &str) -> Checked {
    let names = value
        .split(',')
        .map(routing_label)
        .collect::<Result<Vec<_>, _>>()?;
    if names.len() != 1 && names.iter().any(|name| name == "@ALL") {
        return Err("@ALL must be the entire audience".into());
    }
    Ok(names.join(","))
}

pub fn since_value(value: &str) -> Checked {
    let digit = |index: usize| value.as_bytes()[index].is_ascii_digit();
    let shaped =
        value.len() == 5 && value.as_bytes()[2] == b':' && [0, 1, 3, 4].into_iter().all(digit);
    if !shaped || &value[..2] > "23" || &value[3..] > "59" {
        return Err("expected HH:MM (00:00 through 23:59)".into());
    }
    Ok(value.into())
}

pub fn limit_value(value: &str) -> Checked {
    let digits = value.bytes().all(|byte| byte.is_ascii_digit());
    match value.parse::<u16>() {
        Ok(1..=200) if digits => Ok(value.into()),
        _ => Err("expected an integer from 1 through 200".into()),
    }
}

pub fn any_value(value: &str) -> Checked {
    Ok(value.into())
}

pub fn stored_label(value: &str) -> &str {
    if value.contains(is_boundary) {
        value
    } else {
        strip(value)
    }
}

pub fn audience_names(audience: &str) -> HashSet<String> {
    audience
        .split(',')
        .map(|name| stored_label(name).to_owned())
        .collect()
}

pub fn addressed_sender(sender: &str, audience: &HashSet<String>) -> Option<String> {
    sender_value(sender)
        .ok()
        .filter(|name| audience.contains("@ALL") || audience.contains(name))
}

pub fn escape_header(value: &str) -> String {
    let mut result = String::new();
    for char in value.chars() {
        let code = char as u32;
        let _ = match code {
            _ if !is_boundary(char) && !is_control(char) && !is_format(char) => {
                result.write_char(char)
            }
            0..=0xff => write!(result, "\\x{code:02x}"),
            0x100..=0xffff => write!(result, "\\u{code:04x}"),
            _ => write!(result, "\\U{code:08x}"),
        };
    }
    result
}

pub fn escape_body(value: &str) -> String {
    let mut result = String::new();
    for (index, char) in value.char_indices() {
        let _ = if is_control(char) || char == '\r' && !value[index + 1..].starts_with('\n') {
            write!(result, "\\x{:02x}", char as u32)
        } else {
            result.write_char(char)
        };
    }
    result
}

pub fn needs_line_count(body: &str) -> bool {
    body.contains("### MSG-") || body.split(is_boundary).any(|line| line == "===")
}

pub fn json_string(value: &str) -> String {
    let mut result = String::from("\"");
    for char in value.chars() {
        match char {
            '"' | '\\' => result.extend(['\\', char]),
            ' '..='~' => result.push(char),
            '\u{8}' => result.push_str("\\b"),
            '\t' => result.push_str("\\t"),
            '\n' => result.push_str("\\n"),
            '\u{c}' => result.push_str("\\f"),
            '\r' => result.push_str("\\r"),
            _ => {
                for unit in char.encode_utf16(&mut [0; 2]) {
                    let _ = write!(result, "\\u{unit:04x}");
                }
            }
        }
    }
    result.push('"');
    result
}

pub fn encode_position(recipient: &str, message_id: &str) -> String {
    URL_SAFE_NO_PAD.encode(format!(
        "[1,{},{}]",
        json_string(recipient),
        json_string(message_id)
    ))
}

pub fn decode_position(position: &str) -> Option<String> {
    let payload = String::from_utf8(URL_SAFE_NO_PAD.decode(position).ok()?).ok()?;
    payload
        .bytes()
        .all(|byte| matches!(byte, b' '..=b'~'))
        .then_some(payload)
}
