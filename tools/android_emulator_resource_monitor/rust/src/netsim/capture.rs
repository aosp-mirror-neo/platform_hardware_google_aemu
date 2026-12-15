use super::*;
use std::collections::HashSet;

pub(crate) fn parse_netsim_capture_list(output: &str) -> Result<Vec<CaptureRow>, String> {
    if output.contains("UNIMPLEMENTED")
        || output.contains("gRPC error")
        || output.contains("Connection refused")
        || output.contains("transport error")
        || output.contains("Unable to find netsim ini file")
        || output.contains("Failed to connect")
        || output.contains("error=")
    {
        return Err(output.trim().to_string());
    }
    let mut rows = Vec::new();
    for raw_line in output.lines() {
        let line = raw_line.trim();
        if line.is_empty() || line.starts_with("---") || line.starts_with("ID") {
            continue;
        }
        if let Some(row) =
            parse_pipe_capture_row(line).or_else(|| parse_whitespace_capture_row(line))
        {
            rows.push(row);
        }
    }
    Ok(rows)
}

fn is_adb_serial_suffix(s: &str) -> bool {
    if let Some(port) = s.strip_prefix("emulator-") {
        return !port.is_empty() && port.chars().all(|c| c.is_ascii_digit());
    }
    if s.chars().any(char::is_whitespace) {
        return false;
    }
    if let Some((host, port)) = s.rsplit_once(':') {
        return !host.is_empty()
            && !host.chars().all(|c| c.is_ascii_digit())
            && !port.is_empty()
            && port.chars().all(|c| c.is_ascii_digit());
    }
    false
}

/// Splits a trailing ` (<adb_serial>)` suffix appended by `netsim capture list`
/// into `(device_name, Some(adb_serial))`, leaving bare or non-serial
/// parenthesized device names unchanged.
fn split_capture_device_label(raw: &str) -> (String, Option<String>) {
    if let Some(without_close) = raw.strip_suffix(')') {
        if let Some((prefix, inner)) = without_close.rsplit_once(" (") {
            if !prefix.is_empty() && is_adb_serial_suffix(inner) {
                return (prefix.to_string(), Some(inner.to_string()));
            }
        }
    }
    (raw.to_string(), None)
}

fn parse_pipe_capture_row(line: &str) -> Option<CaptureRow> {
    if !line.contains('|') {
        return None;
    }
    let cols: Vec<&str> = line.split('|').map(str::trim).collect();
    let [id_str, dev, raw_kind, state, ts, rec_str, size_str, ..] = cols[..] else {
        return None;
    };
    let id = id_str.parse::<u32>().ok()?;
    let (device_name, adb_serial) = split_capture_device_label(dev);
    Some(CaptureRow {
        id,
        device_name,
        adb_serial,
        chip_kind: normalize_chip_kind(raw_kind),
        raw_chip_kind: raw_kind.to_string(),
        state: state.to_lowercase(),
        timestamp: ts.to_string(),
        records: rec_str.parse().unwrap_or(0),
        size_bytes: size_str.parse().unwrap_or(0),
    })
}

fn parse_whitespace_capture_row(line: &str) -> Option<CaptureRow> {
    let parts: Vec<&str> = line.split_whitespace().collect();
    if parts.len() < 6 {
        return None;
    }
    let id = parts[0].parse::<u32>().ok()?;
    let size_bytes = parts[parts.len() - 1].parse::<u64>().ok()?;
    let records = parts[parts.len() - 2].parse::<u64>().unwrap_or(0);
    let timestamp = parts[parts.len() - 3].to_string();
    let state = parts[parts.len() - 4].to_lowercase();
    let raw_chip_kind = parts[parts.len() - 5].to_string();
    let raw_device_label = parts[1..parts.len() - 5].join(" ");
    if (state != "on" && state != "off") || raw_device_label.is_empty() {
        return None;
    }
    let (device_name, adb_serial) = split_capture_device_label(&raw_device_label);
    Some(CaptureRow {
        id,
        device_name,
        adb_serial,
        chip_kind: normalize_chip_kind(&raw_chip_kind),
        raw_chip_kind,
        state,
        timestamp,
        records,
        size_bytes,
    })
}

pub(crate) fn simulate_netsim_capture_filter(
    rows: &[CaptureRow],
    patterns: &[String],
) -> Vec<CaptureRow> {
    if patterns.is_empty() {
        return rows.to_vec();
    }
    let up_pats: Vec<String> = patterns.iter().map(|p| p.to_uppercase()).collect();
    rows.iter()
        .filter(|r| {
            let hay_id = r.id.to_string().to_uppercase();
            let hay_dev = r.device_name.to_uppercase();
            let hay_serial = r.adb_serial.as_deref().unwrap_or("").to_uppercase();
            let hay_kind = r.raw_chip_kind.to_uppercase();
            up_pats.iter().all(|p| {
                hay_id.contains(p)
                    || hay_dev.contains(p)
                    || hay_serial.contains(p)
                    || hay_kind.contains(p)
            })
        })
        .cloned()
        .collect()
}

pub(crate) fn select_safe_capture_patterns(
    rows: &[CaptureRow],
    target_device_name: &str,
    target_row: Option<&CaptureRow>,
) -> Option<Vec<String>> {
    if rows.is_empty() || target_device_name.is_empty() {
        return None;
    }
    if let Some(tr) = target_row {
        let mut pats =
            vec![tr.id.to_string(), target_device_name.to_string(), tr.raw_chip_kind.clone()];
        if let Some(serial) = tr.adb_serial.as_deref().filter(|s| !s.is_empty()) {
            pats.push(serial.to_string());
        }
        let matched = simulate_netsim_capture_filter(rows, &pats);
        if !matched.is_empty()
            && matched.iter().all(|m| m.device_name == target_device_name && m.id == tr.id)
        {
            return Some(pats);
        }
        return None;
    }
    let pats = vec![target_device_name.to_string()];
    let matched = simulate_netsim_capture_filter(rows, &pats);
    if !matched.is_empty() && matched.iter().all(|m| m.device_name == target_device_name) {
        return Some(pats);
    }
    None
}

/// Selects CLI filter patterns to disable `target_row` during monitor shutdown.
///
/// Unlike `select_safe_capture_patterns`, collateral substring matches are safe
/// when every extra matched row is already `"off"` or was also enabled by this
/// monitor (`monitor_enabled_ids`), so prefix collisions never leave a
/// monitor-enabled chip on while user-enabled captures remain untouched.
pub(crate) fn select_safe_disable_patterns(
    rows: &[CaptureRow],
    target_device_name: &str,
    target_row: &CaptureRow,
    monitor_enabled_ids: &HashSet<u32>,
) -> Option<Vec<String>> {
    if rows.is_empty() || target_device_name.is_empty() {
        return None;
    }
    let mut pats = vec![
        target_row.id.to_string(),
        target_device_name.to_string(),
        target_row.raw_chip_kind.clone(),
    ];
    if let Some(serial) = target_row.adb_serial.as_deref().filter(|s| !s.is_empty()) {
        pats.push(serial.to_string());
    }
    let matched = simulate_netsim_capture_filter(rows, &pats);
    let hits_target =
        matched.iter().any(|m| m.device_name == target_device_name && m.id == target_row.id);
    let safe_collateral = matched.iter().all(|m| {
        (m.device_name == target_device_name && m.id == target_row.id)
            || m.state == "off"
            || monitor_enabled_ids.contains(&m.id)
    });
    if hits_target && safe_collateral { Some(pats) } else { None }
}

pub(crate) fn sanitize_netsim_filename(name: &str) -> String {
    name.chars()
        .map(|c| if c.is_alphanumeric() || c == '-' || c == '_' { c } else { '_' })
        .collect()
}

#[cfg(test)]
#[path = "../../tests/netsim/capture_test.rs"]
mod tests;
