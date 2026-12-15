use std::collections::{HashMap, HashSet};
use std::time::SystemTime;

use chrono::{DateTime, Local, SecondsFormat};
use serde::Serialize;

use crate::cli::{CliValidationError, ExitReason};
use crate::netsim::{
    DaemonStatus, DaemonSummaryRecord, EmulatorNetsimSummaryRecord, NetsimSummarySnapshot,
    PcapSummaryRecord,
};
use crate::summary::{
    DeviceSummaryMeta, HostEnvironmentInfo, SaveOutcome, SessionSummary, compute_series_stats,
    deduplicated_emulators, system_time_to_local_datetime,
};

pub(crate) const AGENT_SUMMARY_SCHEMA_VERSION: u32 = 1;
pub(crate) const EXIT_CODE_OK: u8 = 0;
pub(crate) const EXIT_CODE_ERROR: u8 = 1;

const TOOL_NAME: &str = "android_emulator_resource_monitor";
const IMPLEMENTATION_NAME: &str = "rust";

const HOST_CPU_WARN_PCT: f64 = 90.0;
const HOST_CPU_CRIT_PCT: f64 = 95.0;
const HOST_RAM_WARN_PCT: f64 = 90.0;
const HOST_RAM_CRIT_PCT: f64 = 95.0;
const GUEST_CPU_WARN_PCT: f64 = 90.0;
const GUEST_RAM_WARN_PCT: f64 = 90.0;
const GUEST_DISK_WARN_PCT: f64 = 90.0;
const GUEST_DISK_CRIT_PCT: f64 = 95.0;

#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum AgentWarningSeverity {
    Critical,
    Warning,
    Info,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum AgentWarningCode {
    HighHostCpu,
    HighHostRam,
    HighGuestCpu,
    HighGuestRam,
    HighDiskUsage,
    BootIncomplete,
    HostSampleTimeout,
    GuestShellTimeout,
    NetsimDaemonOrphaned,
    NetsimDaemonRestarted,
    NetsimStaleIni,
    UnmappedQemuProcesses,
    LogcatErrorsDetected,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum AgentErrorCode {
    InvalidArgument,
    AdbNotFound,
    DeviceNotFound,
    OutputWriteFailed,
    InternalError,
}

#[derive(Debug, Clone, PartialEq, Serialize)]
pub(crate) struct MetricSummary {
    pub(crate) avg: f64,
    pub(crate) p95: f64,
    pub(crate) peak: f64,
    pub(crate) latest: f64,
    pub(crate) samples: usize,
}

#[derive(Debug, Clone, PartialEq, Serialize)]
pub(crate) struct AgentMeta {
    pub(crate) tool: &'static str,
    pub(crate) implementation: &'static str,
    pub(crate) started_at: String,
    pub(crate) ended_at: String,
    pub(crate) duration_secs: f64,
    pub(crate) interval_secs: f64,
    pub(crate) iterations: u64,
    pub(crate) exit_reason: ExitReason,
    pub(crate) device_filter: Option<String>,
    pub(crate) host_os: String,
    pub(crate) host_specs: String,
    pub(crate) host_cores: usize,
    pub(crate) host_virtualization: bool,
    pub(crate) adb_version: String,
}

#[derive(Debug, Clone, PartialEq, Serialize)]
pub(crate) struct AgentHostSummary {
    pub(crate) cpu_pct: Option<MetricSummary>,
    pub(crate) ram_pct: Option<MetricSummary>,
    pub(crate) ram_used_gb: Option<MetricSummary>,
    pub(crate) ram_total_gb: Option<f64>,
    pub(crate) gpu_pct: Option<MetricSummary>,
    pub(crate) gpu_mem_gb: Option<MetricSummary>,
    pub(crate) disk_read_mb_s: Option<MetricSummary>,
    pub(crate) disk_write_mb_s: Option<MetricSummary>,
    pub(crate) swap_in_mb_s: Option<MetricSummary>,
    pub(crate) swap_out_mb_s: Option<MetricSummary>,
    pub(crate) page_faults_per_s: Option<MetricSummary>,
    pub(crate) unmapped_qemu_cpu_pct: Option<MetricSummary>,
    pub(crate) unmapped_qemu_ram_mb: Option<MetricSummary>,
    pub(crate) host_timeout_ticks: u64,
}

#[derive(Debug, Clone, PartialEq, Serialize)]
pub(crate) struct AgentEmulatorHostQemu {
    pub(crate) cpu_pct: Option<MetricSummary>,
    pub(crate) ram_mb: Option<MetricSummary>,
    pub(crate) threads: Option<MetricSummary>,
    /// Cumulative context-switch count reported by the host OS (`null` when unavailable).
    pub(crate) context_switches: Option<MetricSummary>,
    pub(crate) gpu_pct: Option<MetricSummary>,
    pub(crate) gpu_mem_mb: Option<MetricSummary>,
}

#[derive(Debug, Clone, PartialEq, Serialize)]
pub(crate) struct AgentEmulatorGuest {
    pub(crate) cpu_pct: Option<MetricSummary>,
    pub(crate) ram_pct: Option<MetricSummary>,
    pub(crate) swap_mb: Option<MetricSummary>,
    pub(crate) data_disk_pct: Option<MetricSummary>,
    pub(crate) emu_errors_peak: Option<u64>,
}

#[derive(Debug, Clone, PartialEq, Serialize)]
pub(crate) struct AgentEmulatorSummary {
    pub(crate) key: String,
    pub(crate) serial: String,
    pub(crate) avd_name: Option<String>,
    pub(crate) avd_display_name: Option<String>,
    pub(crate) model: Option<String>,
    pub(crate) pid: Option<u32>,
    pub(crate) boot_completed: Option<bool>,
    pub(crate) boot_duration_secs: Option<f64>,
    pub(crate) guest_timeout_ticks: u64,
    pub(crate) host_qemu: Option<AgentEmulatorHostQemu>,
    pub(crate) guest: AgentEmulatorGuest,
    pub(crate) netsim: Option<EmulatorNetsimSummaryRecord>,
}

#[derive(Debug, Clone, PartialEq, Serialize)]
pub(crate) struct AgentNetsimSummary {
    pub(crate) daemons: Vec<DaemonSummaryRecord>,
    pub(crate) restart_count: u32,
    pub(crate) stale_inis: Vec<String>,
    pub(crate) pcap: PcapSummaryRecord,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub(crate) struct AgentWarning {
    pub(crate) code: AgentWarningCode,
    pub(crate) severity: AgentWarningSeverity,
    pub(crate) scope: String,
    pub(crate) message: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub(crate) struct AgentArtifacts {
    pub(crate) summary_txt: Option<String>,
    pub(crate) csv: Option<String>,
    pub(crate) pcap_files: Vec<String>,
    pub(crate) write_errors: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Serialize)]
pub(crate) struct AgentSummary {
    pub(crate) schema_version: u32,
    pub(crate) status: &'static str,
    pub(crate) meta: AgentMeta,
    pub(crate) host: AgentHostSummary,
    pub(crate) emulators: Vec<AgentEmulatorSummary>,
    pub(crate) netsim: AgentNetsimSummary,
    pub(crate) warnings: Vec<AgentWarning>,
    pub(crate) artifacts: AgentArtifacts,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub(crate) struct AgentErrorDetail {
    pub(crate) code: AgentErrorCode,
    pub(crate) message: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub(crate) struct AgentErrorReport {
    pub(crate) schema_version: u32,
    pub(crate) status: &'static str,
    pub(crate) error: AgentErrorDetail,
}

impl AgentErrorReport {
    pub(crate) fn new(code: AgentErrorCode, message: impl Into<String>) -> Self {
        Self {
            schema_version: AGENT_SUMMARY_SCHEMA_VERSION,
            status: "error",
            error: AgentErrorDetail { code, message: message.into() },
        }
    }

    pub(crate) fn from_validation_error(err: &CliValidationError) -> Self {
        let code = match err {
            CliValidationError::InvalidArgument(_) => AgentErrorCode::InvalidArgument,
            CliValidationError::AdbNotFound(_) => AgentErrorCode::AdbNotFound,
            CliValidationError::OutputDirUnwritable(_) => AgentErrorCode::OutputWriteFailed,
        };
        Self::new(code, err.to_string())
    }
}

#[derive(Debug, Clone, PartialEq, Serialize)]
#[serde(untagged)]
pub(crate) enum JsonCliOutput {
    Summary(Box<AgentSummary>),
    Error(AgentErrorReport),
}

impl JsonCliOutput {
    pub(crate) fn to_pretty_json(&self) -> Result<String, serde_json::Error> {
        serde_json::to_string_pretty(self)
    }
}

fn round_via_decimal_u128(val: f64, decimals: u32) -> Option<f64> {
    if val.abs() > 1e15 || decimals > 9 {
        return None;
    }
    let dec = decimals as usize;
    let prec = (dec + 6).max(10);
    let formatted_abs = format!("{:.prec$}", val.abs(), prec = prec);
    let (int_part, frac_part) = formatted_abs.split_once('.')?;
    let int_val = int_part.parse::<u128>().ok()?;
    let frac_val = if dec == 0 { 0_u128 } else { frac_part.get(..dec)?.parse::<u128>().ok()? };
    let scale = 10_u128.pow(decimals);
    let round_up = u128::from(frac_part.as_bytes().get(dec).is_some_and(|&b| b >= b'5'));
    let scaled = int_val.checked_mul(scale)?.checked_add(frac_val)?.checked_add(round_up)?;
    if scaled == 0 {
        return Some(0.0);
    }
    let sign = if val.is_sign_negative() { "-" } else { "" };
    let rounded_str = if dec == 0 {
        format!("{sign}{scaled}")
    } else {
        format!("{sign}{}.{:0dec$}", scaled / scale, scaled % scale, dec = dec)
    };
    let parsed = rounded_str.parse::<f64>().ok()?;
    parsed.is_finite().then_some(parsed)
}

/// Rounds `val` half-away-from-zero to `decimals` decimal places, normalizing `-0.0` to `0.0`
/// and rejecting non-finite floats so JSON output never emits `NaN` or `Infinity`.
///
/// For `|val| <= 1e15` and `decimals <= 9`, pre-formats to `max(10, decimals + 6)` decimal
/// digits before rounding in `u128` arithmetic (at most 25 decimal digits, well below
/// `u128::MAX` ~3.4e38). This removes IEEE-754 binary representation tails (for example
/// `1.15 -> 1.1499999999999999`) so midpoint ties match Python's `Decimal` helper exactly.
pub(crate) fn round_half_away_from_zero(val: f64, decimals: u32) -> Option<f64> {
    if !val.is_finite() {
        return None;
    }
    if val == 0.0 {
        return Some(0.0);
    }
    if let Some(rounded) = round_via_decimal_u128(val, decimals) {
        return Some(rounded);
    }
    let scale = 10_f64.powi(decimals as i32);
    let scaled = val * scale;
    if !scaled.is_finite() {
        return None;
    }
    let rounded = scaled.round() / scale;
    if !rounded.is_finite() {
        return None;
    }
    Some(if rounded == 0.0 { 0.0 } else { rounded })
}

/// Reconstructs the shortest-decimal `f64` value for an `f32` sample so single-precision
/// binary error (e.g. `2.1_f32 + 2.2_f32 -> 2.149999976`) cannot tip half-away-from-zero ties
/// relative to Python's native `float` (`f64`) storage.
fn f32_to_decimal_f64(v: f32) -> f64 {
    if !v.is_finite() {
        return v as f64;
    }
    v.to_string().parse::<f64>().unwrap_or(v as f64)
}

fn format_rfc3339(st: SystemTime) -> String {
    let dt = system_time_to_local_datetime(st)
        .unwrap_or_else(|| DateTime::UNIX_EPOCH.with_timezone(&Local));
    dt.to_rfc3339_opts(SecondsFormat::Secs, false)
}

fn metric_summary_from_values(
    mut vals: Vec<f64>,
    peak_floor: Option<f64>,
) -> Option<MetricSummary> {
    vals.retain(|v| v.is_finite());
    if vals.is_empty() {
        return None;
    }
    let samples = vals.len();
    let latest_raw = *vals.last()?;
    let avg_raw = vals.iter().sum::<f64>() / samples as f64;
    vals.sort_by(f64::total_cmp);
    let p95_idx = (95 * samples).div_ceil(100) - 1;
    let p95_raw = vals[p95_idx];
    let mut peak_raw = vals[samples - 1];
    if let Some(floor) = peak_floor.filter(|f| f.is_finite()) {
        peak_raw = peak_raw.max(floor);
    }

    Some(MetricSummary {
        avg: round_half_away_from_zero(avg_raw, 1)?,
        p95: round_half_away_from_zero(p95_raw, 1)?,
        peak: round_half_away_from_zero(peak_raw, 1)?,
        latest: round_half_away_from_zero(latest_raw, 1)?,
        samples,
    })
}

fn metric_summary_from_series(
    series: &[HashMap<String, f32>],
    key: &str,
    scale: f64,
    peak_floor: Option<f64>,
) -> Option<MetricSummary> {
    let vals: Vec<f64> = series
        .iter()
        .filter_map(|entry| entry.get(key).copied())
        .filter(|v| v.is_finite())
        .map(|v| f32_to_decimal_f64(v) * scale)
        .collect();
    metric_summary_from_values(vals, peak_floor)
}

fn has_any_key_entry(series: &[HashMap<String, f32>], key: &str) -> bool {
    series.iter().any(|entry| entry.contains_key(key))
}

fn infer_serial_and_avd(key: &str) -> (String, Option<String>) {
    if let Some(pos) = key.rfind("_emulator-") {
        let avd = &key[..pos];
        let serial = &key[pos + 1..];
        if !avd.is_empty() && !serial.is_empty() {
            return (serial.to_string(), Some(avd.to_string()));
        }
    }
    (key.to_string(), None)
}

fn resolve_emulator_serial(summary: &SessionSummary, key: &str) -> String {
    summary
        .device_metadata
        .get(key)
        .map(|m| m.serial.as_str())
        .filter(|s| !s.is_empty())
        .map(ToOwned::to_owned)
        .unwrap_or_else(|| infer_serial_and_avd(key).0)
}

fn clean_optional_string(raw: Option<&str>) -> Option<String> {
    raw.map(str::trim)
        .filter(|s| {
            let lower = s.to_ascii_lowercase();
            !lower.is_empty()
                && lower != "unknown"
                && !lower.starts_with("unknown ")
                && !lower.starts_with("unknown(")
        })
        .map(ToOwned::to_owned)
}

fn infer_model_from_device_name(device_name: Option<&str>) -> Option<String> {
    let raw = device_name?;
    let (_, model) = raw.split_once(" | ")?;
    clean_optional_string(Some(model))
}

pub(crate) struct AgentSummaryInput<'a> {
    pub(crate) summary: &'a SessionSummary,
    pub(crate) end_time: SystemTime,
    pub(crate) interval_secs: f64,
    pub(crate) device_filter: Option<&'a str>,
    pub(crate) env: HostEnvironmentInfo,
    pub(crate) save_outcome: &'a SaveOutcome,
}

fn sanitize_netsim_snapshot(snapshot: &mut NetsimSummarySnapshot) {
    for daemon in &mut snapshot.daemons {
        daemon.ready_s = daemon.ready_s.and_then(|v| round_half_away_from_zero(v, 1));
    }
    for emu in &mut snapshot.emulators {
        emu.ready_s = emu.ready_s.and_then(|v| round_half_away_from_zero(v, 1));
        emu.connect_s = emu.connect_s.and_then(|v| round_half_away_from_zero(v, 1));
        emu.wifi_associated_s = emu.wifi_associated_s.and_then(|v| round_half_away_from_zero(v, 1));
        emu.connected_time_s = round_half_away_from_zero(emu.connected_time_s, 1).unwrap_or(0.0);
        for chip in &mut emu.chips {
            chip.attach_s = round_half_away_from_zero(chip.attach_s, 1).unwrap_or(0.0);
        }
    }
}

fn build_host_summary(summary: &SessionSummary) -> AgentHostSummary {
    let ts = &summary.time_series;
    let extra = &summary.extra_series;

    let cpu_pct = metric_summary_from_series(
        ts,
        "host_cpu",
        1.0,
        Some(f32_to_decimal_f64(summary.host_cpu_max)),
    );
    let ram_pct = metric_summary_from_series(
        ts,
        "host_ram",
        1.0,
        Some(f32_to_decimal_f64(summary.host_ram_max)),
    );
    let ram_used_gb = metric_summary_from_series(extra, "host_ram_used_gb", 1.0, None);
    let ram_total_gb = (summary.host_ram_total_gb > 0.0)
        .then(|| round_half_away_from_zero(summary.host_ram_total_gb, 1))
        .flatten();
    let gpu_pct = metric_summary_from_series(ts, "host_gpu", 1.0, None);
    let gpu_mem_gb = if has_any_key_entry(extra, "host_gpu_mem_gb") {
        metric_summary_from_series(extra, "host_gpu_mem_gb", 1.0, None)
    } else {
        metric_summary_from_series(ts, "host_gpu_mem", 1.0 / 1024.0, None)
    };
    let disk_read_mb_s = metric_summary_from_series(ts, "host_disk_read_mbs", 1.0, None);
    let disk_write_mb_s = metric_summary_from_series(ts, "host_disk_write_mbs", 1.0, None);

    let (swap_in_mb_s, swap_out_mb_s, page_faults_per_s) =
        if has_any_key_entry(extra, "host_swap_in_mbs")
            || has_any_key_entry(extra, "host_swap_out_mbs")
            || has_any_key_entry(extra, "host_page_faults")
        {
            (
                metric_summary_from_series(extra, "host_swap_in_mbs", 1.0, None),
                metric_summary_from_series(extra, "host_swap_out_mbs", 1.0, None),
                metric_summary_from_series(extra, "host_page_faults", 1.0, None),
            )
        } else if cfg!(target_os = "macos") {
            let vals: Vec<f64> = ts
                .iter()
                .filter_map(|row| {
                    let a = row.get("host_paging_in").copied()?;
                    let b = row.get("host_paging_out").copied()?;
                    (a.is_finite() && b.is_finite())
                        .then(|| f32_to_decimal_f64(a) + f32_to_decimal_f64(b))
                })
                .collect();
            (None, None, metric_summary_from_values(vals, None))
        } else {
            (
                metric_summary_from_series(ts, "host_paging_in", 1.0 / 1024.0, None),
                metric_summary_from_series(ts, "host_paging_out", 1.0 / 1024.0, None),
                None,
            )
        };

    AgentHostSummary {
        cpu_pct,
        ram_pct,
        ram_used_gb,
        ram_total_gb,
        gpu_pct,
        gpu_mem_gb,
        disk_read_mb_s,
        disk_write_mb_s,
        swap_in_mb_s,
        swap_out_mb_s,
        page_faults_per_s,
        unmapped_qemu_cpu_pct: metric_summary_from_series(ts, "host_unmapped_qemu_cpu", 1.0, None),
        unmapped_qemu_ram_mb: metric_summary_from_series(ts, "host_unmapped_qemu_ram", 1.0, None),
        host_timeout_ticks: summary.host_timeout_ticks,
    }
}

fn build_emulator_summary(
    summary: &SessionSummary,
    key: String,
    serial: String,
    netsim: Option<EmulatorNetsimSummaryRecord>,
) -> AgentEmulatorSummary {
    let ts = &summary.time_series;
    let extra = &summary.extra_series;
    let meta_rec = summary.device_metadata.get(&key);
    let (_, inferred_avd) = infer_serial_and_avd(&key);

    let avd_name = meta_rec
        .and_then(|m| clean_optional_string(m.avd_name.as_deref()))
        .filter(|s| !crate::host::is_placeholder_avd(s))
        .or_else(|| inferred_avd.filter(|s| !crate::host::is_placeholder_avd(s)));
    let avd_display_name =
        meta_rec.and_then(|m| clean_optional_string(m.avd_display_name.as_deref()));
    let model = meta_rec.and_then(|m| clean_optional_string(m.model.as_deref())).or_else(|| {
        infer_model_from_device_name(summary.device_names.get(&key).map(String::as_str))
    });
    let pid = meta_rec.and_then(|m| m.pid);

    let boot_completed = meta_rec.and_then(|m| {
        if m.boot_completed {
            Some(true)
        } else if m.boot_state_known {
            Some(false)
        } else {
            None
        }
    });
    let boot_duration_secs =
        meta_rec.and_then(|m| m.boot_duration_secs).and_then(|d| round_half_away_from_zero(d, 1));
    let guest_timeout_ticks = summary.guest_timeout_ticks.get(&key).copied().unwrap_or(0);

    let q_cpu = metric_summary_from_series(ts, &format!("qemu_cpu_{key}"), 1.0, None);
    let q_ram = metric_summary_from_series(ts, &format!("qemu_ram_{key}"), 1.0, None);
    let q_thr = metric_summary_from_series(extra, &format!("qemu_threads_{key}"), 1.0, None);
    let q_cs_opt_key = format!("qemu_cs_opt_{key}");
    let q_cs = if has_any_key_entry(extra, &q_cs_opt_key) {
        metric_summary_from_series(extra, &q_cs_opt_key, 1.0, None)
    } else {
        metric_summary_from_series(ts, &format!("qemu_cs_{key}"), 1.0, None)
    };
    let q_gpu_opt_key = format!("qemu_gpu_opt_{key}");
    let q_gpu = if has_any_key_entry(extra, &q_gpu_opt_key) {
        metric_summary_from_series(extra, &q_gpu_opt_key, 1.0, None)
    } else {
        metric_summary_from_series(ts, &format!("qemu_gpu_{key}"), 1.0, None)
    };
    let q_gpu_mem = metric_summary_from_series(extra, &format!("qemu_gpu_mem_{key}"), 1.0, None);

    let has_host_qemu = pid.is_some()
        || q_cpu.is_some()
        || q_ram.is_some()
        || q_thr.is_some()
        || q_cs.is_some()
        || q_gpu.is_some()
        || q_gpu_mem.is_some();
    let host_qemu = has_host_qemu.then_some(AgentEmulatorHostQemu {
        cpu_pct: q_cpu,
        ram_mb: q_ram,
        threads: q_thr,
        context_switches: q_cs,
        gpu_pct: q_gpu,
        gpu_mem_mb: q_gpu_mem,
    });

    let g_errs_stats = compute_series_stats(ts, &format!("emu_errs_{key}"));
    let emu_errors_peak =
        (g_errs_stats.count > 0 && g_errs_stats.peak.is_finite() && g_errs_stats.peak >= 0.0)
            .then(|| g_errs_stats.peak.round() as u64);

    let guest = AgentEmulatorGuest {
        cpu_pct: metric_summary_from_series(ts, &format!("emu_cpu_adj_{key}"), 1.0, None),
        ram_pct: metric_summary_from_series(ts, &format!("emu_ram_{key}"), 1.0, None),
        swap_mb: metric_summary_from_series(ts, &format!("emu_swap_{key}"), 1.0, None),
        data_disk_pct: metric_summary_from_series(ts, &format!("emu_disk_pct_{key}"), 1.0, None),
        emu_errors_peak,
    };

    AgentEmulatorSummary {
        key,
        serial,
        avd_name,
        avd_display_name,
        model,
        pid,
        boot_completed,
        boot_duration_secs,
        guest_timeout_ticks,
        host_qemu,
        guest,
        netsim,
    }
}

fn push_peak_threshold_warning(
    warnings: &mut Vec<AgentWarning>,
    metric: Option<&MetricSummary>,
    warn_pct: f64,
    crit_pct: Option<f64>,
    code: AgentWarningCode,
    scope: &str,
    label: &str,
) {
    if let Some(m) = metric.filter(|m| m.peak >= warn_pct) {
        let (severity, threshold_note) = match crit_pct {
            Some(c) if m.peak >= c => {
                (AgentWarningSeverity::Critical, format!("critical threshold {c:.0}%"))
            }
            _ => (AgentWarningSeverity::Warning, format!("warning threshold {warn_pct:.0}%")),
        };
        warnings.push(AgentWarning {
            code,
            severity,
            scope: scope.to_string(),
            message: format!("{label} peaked at {:.1}% ({threshold_note})", m.peak),
        });
    }
}

fn collect_emulator_warnings(
    warnings: &mut Vec<AgentWarning>,
    emu: &AgentEmulatorSummary,
    meta_rec: Option<&DeviceSummaryMeta>,
) {
    push_peak_threshold_warning(
        warnings,
        emu.guest.cpu_pct.as_ref(),
        GUEST_CPU_WARN_PCT,
        None,
        AgentWarningCode::HighGuestCpu,
        &emu.key,
        "Guest CPU",
    );
    push_peak_threshold_warning(
        warnings,
        emu.guest.ram_pct.as_ref(),
        GUEST_RAM_WARN_PCT,
        None,
        AgentWarningCode::HighGuestRam,
        &emu.key,
        "Guest RAM",
    );
    push_peak_threshold_warning(
        warnings,
        emu.guest.data_disk_pct.as_ref(),
        GUEST_DISK_WARN_PCT,
        Some(GUEST_DISK_CRIT_PCT),
        AgentWarningCode::HighDiskUsage,
        &emu.key,
        "Guest /data disk usage",
    );
    if meta_rec.is_some_and(|m| m.boot_state_known && m.boot_observed_booting && !m.boot_completed)
    {
        warnings.push(AgentWarning {
            code: AgentWarningCode::BootIncomplete,
            severity: AgentWarningSeverity::Warning,
            scope: emu.key.clone(),
            message: "Device was still booting when monitoring ended".to_string(),
        });
    }
    if emu.guest_timeout_ticks > 0 {
        warnings.push(AgentWarning {
            code: AgentWarningCode::GuestShellTimeout,
            severity: AgentWarningSeverity::Warning,
            scope: emu.key.clone(),
            message: format!(
                "Guest ADB shell timed out or failed on {} tick(s)",
                emu.guest_timeout_ticks
            ),
        });
    }
    if let Some(errs) = emu.guest.emu_errors_peak.filter(|&e| e > 0) {
        warnings.push(AgentWarning {
            code: AgentWarningCode::LogcatErrorsDetected,
            severity: AgentWarningSeverity::Info,
            scope: emu.key.clone(),
            message: format!("Guest logcat reported up to {errs} error(s)"),
        });
    }
}

fn collect_host_warnings(warnings: &mut Vec<AgentWarning>, host: &AgentHostSummary) {
    push_peak_threshold_warning(
        warnings,
        host.cpu_pct.as_ref(),
        HOST_CPU_WARN_PCT,
        Some(HOST_CPU_CRIT_PCT),
        AgentWarningCode::HighHostCpu,
        "host",
        "Host CPU",
    );
    push_peak_threshold_warning(
        warnings,
        host.ram_pct.as_ref(),
        HOST_RAM_WARN_PCT,
        Some(HOST_RAM_CRIT_PCT),
        AgentWarningCode::HighHostRam,
        "host",
        "Host RAM",
    );
    if host.host_timeout_ticks > 0 {
        warnings.push(AgentWarning {
            code: AgentWarningCode::HostSampleTimeout,
            severity: AgentWarningSeverity::Warning,
            scope: "host".to_string(),
            message: format!("Host sampler timed out on {} tick(s)", host.host_timeout_ticks),
        });
    }
    if host.unmapped_qemu_cpu_pct.as_ref().is_some_and(|m| m.peak > 0.0)
        || host.unmapped_qemu_ram_mb.as_ref().is_some_and(|m| m.peak > 0.0)
    {
        warnings.push(AgentWarning {
            code: AgentWarningCode::UnmappedQemuProcesses,
            severity: AgentWarningSeverity::Info,
            scope: "host".to_string(),
            message: "Detected QEMU emulator process(es) without an assigned ADB console port"
                .to_string(),
        });
    }
}

fn collect_netsim_warnings(warnings: &mut Vec<AgentWarning>, snapshot: &NetsimSummarySnapshot) {
    let orphaned_count =
        snapshot.daemons.iter().filter(|d| d.status == DaemonStatus::Orphaned).count();
    if orphaned_count > 0 {
        warnings.push(AgentWarning {
            code: AgentWarningCode::NetsimDaemonOrphaned,
            severity: AgentWarningSeverity::Warning,
            scope: "netsim".to_string(),
            message: format!("Detected {orphaned_count} orphaned netsimd daemon(s)"),
        });
    }
    if snapshot.restart_count > 0 {
        warnings.push(AgentWarning {
            code: AgentWarningCode::NetsimDaemonRestarted,
            severity: AgentWarningSeverity::Warning,
            scope: "netsim".to_string(),
            message: format!("netsimd restarted {} time(s) during session", snapshot.restart_count),
        });
    }
    if !snapshot.stale_inis.is_empty() {
        warnings.push(AgentWarning {
            code: AgentWarningCode::NetsimStaleIni,
            severity: AgentWarningSeverity::Info,
            scope: "netsim".to_string(),
            message: format!("Detected {} stale netsim .ini file(s)", snapshot.stale_inis.len()),
        });
    }
}

pub(crate) fn build_agent_summary(input: AgentSummaryInput<'_>) -> AgentSummary {
    let summary = input.summary;
    let duration_raw =
        input.end_time.duration_since(summary.start_time).unwrap_or_default().as_secs_f64();

    let meta = AgentMeta {
        tool: TOOL_NAME,
        implementation: IMPLEMENTATION_NAME,
        started_at: format_rfc3339(summary.start_time),
        ended_at: format_rfc3339(input.end_time),
        duration_secs: round_half_away_from_zero(duration_raw, 1).unwrap_or(0.0),
        interval_secs: round_half_away_from_zero(input.interval_secs, 1).unwrap_or(2.0),
        iterations: summary.iterations,
        exit_reason: summary.exit_reason,
        device_filter: input.device_filter.map(ToOwned::to_owned),
        host_os: input.env.host_os,
        host_specs: input.env.host_specs,
        host_cores: input.env.host_cores,
        host_virtualization: input.env.host_virtualization,
        adb_version: input.env.adb_version,
    };

    let host = build_host_summary(summary);

    let mut snapshot = summary.netsim_summary.clone().unwrap_or_default();
    sanitize_netsim_snapshot(&mut snapshot);
    let netsim_by_key: HashMap<&str, &EmulatorNetsimSummaryRecord> =
        snapshot.emulators.iter().map(|rec| (rec.key.as_str(), rec)).collect();
    // Only bare-serial netsim records may participate in serial fallback, and only when
    // the serial belongs to a single tracked emulator with no qualified netsim record.
    let netsim_by_bare_serial: HashMap<&str, &EmulatorNetsimSummaryRecord> = snapshot
        .emulators
        .iter()
        .filter(|rec| rec.key == rec.serial)
        .map(|rec| (rec.serial.as_str(), rec))
        .collect();
    let qualified_netsim_serials: HashSet<&str> = snapshot
        .emulators
        .iter()
        .filter(|rec| rec.key != rec.serial)
        .map(|rec| rec.serial.as_str())
        .collect();

    let mut emu_keys = deduplicated_emulators(summary);
    emu_keys.sort();
    let mut emu_count_per_serial: HashMap<String, usize> = HashMap::new();
    let key_serial_pairs: Vec<(String, String)> = emu_keys
        .into_iter()
        .map(|key| {
            let serial = resolve_emulator_serial(summary, &key);
            *emu_count_per_serial.entry(serial.clone()).or_insert(0) += 1;
            (key, serial)
        })
        .collect();

    let mut emulators = Vec::with_capacity(key_serial_pairs.len());
    let mut warnings = Vec::new();

    for (key, serial) in key_serial_pairs {
        let netsim = netsim_by_key
            .get(key.as_str())
            .or_else(|| {
                let sole_on_serial = emu_count_per_serial.get(&serial).copied().unwrap_or(0) == 1;
                let has_qualified_netsim = qualified_netsim_serials.contains(serial.as_str());
                (sole_on_serial && !has_qualified_netsim)
                    .then(|| netsim_by_bare_serial.get(serial.as_str()))
                    .flatten()
            })
            .map(|rec| (*rec).clone());
        let meta_rec = summary.device_metadata.get(&key);
        let emu = build_emulator_summary(summary, key, serial, netsim);
        collect_emulator_warnings(&mut warnings, &emu, meta_rec);
        emulators.push(emu);
    }

    collect_host_warnings(&mut warnings, &host);
    collect_netsim_warnings(&mut warnings, &snapshot);
    warnings.sort_by(|a, b| {
        (a.severity, a.code, &a.scope, &a.message).cmp(&(b.severity, b.code, &b.scope, &b.message))
    });

    let mut pcap_files: Vec<String> = snapshot.pcap.files.iter().map(|f| f.path.clone()).collect();
    pcap_files.sort();
    let artifacts = AgentArtifacts {
        summary_txt: input.save_outcome.txt_path.as_ref().map(|p| p.display().to_string()),
        csv: input.save_outcome.csv_path.as_ref().map(|p| p.display().to_string()),
        pcap_files,
        write_errors: input.save_outcome.errors.clone(),
    };

    let netsim = AgentNetsimSummary {
        daemons: snapshot.daemons,
        restart_count: snapshot.restart_count,
        stale_inis: snapshot.stale_inis,
        pcap: snapshot.pcap,
    };

    AgentSummary {
        schema_version: AGENT_SUMMARY_SCHEMA_VERSION,
        status: "ok",
        meta,
        host,
        emulators,
        netsim,
        warnings,
        artifacts,
    }
}

#[cfg(test)]
#[path = "../tests/agent_summary_test.rs"]
mod tests;
