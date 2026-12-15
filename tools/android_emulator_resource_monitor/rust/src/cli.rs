use std::fmt;
use std::fs::OpenOptions;
use std::path::{Path, PathBuf};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use clap::Parser;
use serde::Serialize;

const MAX_DURATION_SECS: f64 = 365.0 * 86_400.0;
const ADB_PATH_REMEDIATION_HINT: &str = "Pass a path to an executable 'adb' binary or omit --adb-path to use PATH/ANDROID_HOME discovery.";
const OUTPUT_DIR_REMEDIATION_HINT: &str =
    "Pass a writable directory via --out-dir/--netsim-pcap or pass --no-summary.";

#[derive(Parser, Debug, Clone)]
#[command(
    author,
    version,
    about = "Cross-platform Android Emulator & Device Resource Monitor",
    long_about = None
)]
pub(crate) struct Args {
    #[arg(short = '1', long)]
    pub(crate) once: bool,

    #[arg(long)]
    pub(crate) no_summary: bool,

    #[arg(long)]
    pub(crate) csv: bool,

    #[arg(short, long)]
    pub(crate) out_dir: Option<PathBuf>,

    #[arg(short, long, default_value_t = 2.0)]
    pub(crate) interval: f64,

    #[arg(long)]
    pub(crate) headless: bool,

    #[arg(long, default_value_t = 5)]
    pub(crate) auto_save_interval: u32,

    #[arg(long, num_args = 0..=1, default_missing_value = "")]
    pub(crate) netsim_pcap: Option<String>,

    #[arg(long, default_value_t = 500)]
    pub(crate) netsim_pcap_max_mb: u64,

    #[arg(long)]
    pub(crate) no_netsim_log: bool,

    /// Explicit path to the `adb` executable, bypassing PATH and SDK discovery.
    #[arg(long)]
    pub(crate) adb_path: Option<PathBuf>,

    /// Scope guest queries, dashboard cards, and summary output to one device serial or AVD name.
    #[arg(long)]
    pub(crate) device: Option<String>,

    /// Stop automatically after monitoring for the specified number of seconds.
    #[arg(long, conflicts_with = "once")]
    pub(crate) duration: Option<f64>,

    /// Output format: interactive `text` (default) or machine-readable `json` on stdout.
    #[arg(short = 'f', long, value_enum, default_value_t = OutputFormat::Text)]
    pub(crate) format: OutputFormat,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, clap::ValueEnum)]
pub(crate) enum OutputFormat {
    #[default]
    Text,
    Json,
}

impl Default for Args {
    fn default() -> Self {
        Self {
            once: false,
            no_summary: false,
            csv: false,
            out_dir: None,
            interval: 2.0,
            headless: false,
            auto_save_interval: 5,
            netsim_pcap: None,
            netsim_pcap_max_mb: 500,
            no_netsim_log: false,
            adb_path: None,
            device: None,
            duration: None,
            format: OutputFormat::Text,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum ExitReason {
    OnceCompleted,
    DurationElapsed,
    #[default]
    Interrupted,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) struct DeviceTarget {
    raw: String,
}

impl DeviceTarget {
    pub(crate) fn parse(raw: &str) -> Result<Self, CliValidationError> {
        let trimmed = raw.trim();
        if trimmed.is_empty() {
            return Err(CliValidationError::InvalidArgument(format!(
                "Invalid --device '{raw}': must not be empty (pass a serial such as 'emulator-5554' or an AVD name such as 'Pixel_8')"
            )));
        }
        Ok(Self { raw: trimmed.to_string() })
    }

    pub(crate) fn as_str(&self) -> &str {
        &self.raw
    }

    pub(crate) fn matches_serial(&self, serial: &str) -> bool {
        serial == self.raw
    }

    pub(crate) fn matches_identity(
        &self,
        serial: &str,
        avd_id: Option<&str>,
        display_name: Option<&str>,
    ) -> bool {
        self.matches_serial(serial)
            || avd_id.is_some_and(|id| id == self.raw)
            || display_name.is_some_and(|name| name == self.raw)
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) struct ResolvedAdbPath(PathBuf);

impl ResolvedAdbPath {
    pub(crate) fn as_path(&self) -> &Path {
        &self.0
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) enum PcapOutputTarget {
    Disabled,
    InTargetDir,
    CustomDir(PathBuf),
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) struct OutputWritePlan {
    pub(crate) target_dir: PathBuf,
    pub(crate) save_txt: bool,
    pub(crate) save_csv: bool,
    pub(crate) pcap: PcapOutputTarget,
}

impl OutputWritePlan {
    pub(crate) fn from_args(args: &Args, home: Option<&Path>) -> Self {
        let has_explicit_out_dir = args.out_dir.as_deref().is_some_and(is_non_empty_path);
        let save_txt = match args.format {
            OutputFormat::Text => !args.no_summary,
            OutputFormat::Json => has_explicit_out_dir && !args.no_summary,
        };
        let pcap = match args.netsim_pcap.as_deref().map(str::trim) {
            None => PcapOutputTarget::Disabled,
            Some("") => PcapOutputTarget::InTargetDir,
            Some(raw) => PcapOutputTarget::CustomDir(expand_tilde_path(Path::new(raw), home)),
        };
        Self {
            target_dir: resolve_output_dir(args.out_dir.as_deref(), home),
            save_txt,
            save_csv: args.csv,
            pcap,
        }
    }

    pub(crate) fn writes_target_dir(&self) -> bool {
        self.save_txt || self.save_csv || matches!(self.pcap, PcapOutputTarget::InTargetDir)
    }

    pub(crate) fn custom_pcap_dir(&self) -> Option<&Path> {
        match &self.pcap {
            PcapOutputTarget::CustomDir(dir) => Some(dir.as_path()),
            PcapOutputTarget::Disabled | PcapOutputTarget::InTargetDir => None,
        }
    }

    /// Narrow adapter for `NetsimTracker::new`, which represents default-dir capture as `Some("")`.
    pub(crate) fn netsim_pcap_arg(&self) -> Option<String> {
        match &self.pcap {
            PcapOutputTarget::Disabled => None,
            PcapOutputTarget::InTargetDir => Some(String::new()),
            PcapOutputTarget::CustomDir(dir) => Some(dir.to_string_lossy().into_owned()),
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) enum CliValidationError {
    InvalidArgument(String),
    AdbNotFound(String),
    OutputDirUnwritable(String),
}

impl fmt::Display for CliValidationError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::InvalidArgument(msg)
            | Self::AdbNotFound(msg)
            | Self::OutputDirUnwritable(msg) => f.write_str(msg),
        }
    }
}

#[derive(Debug, Clone)]
pub(crate) struct ValidatedCliConfig {
    pub(crate) adb_path: Option<ResolvedAdbPath>,
    pub(crate) device_filter: Option<DeviceTarget>,
    pub(crate) duration: Option<Duration>,
    pub(crate) output_plan: OutputWritePlan,
}

#[cfg(test)]
impl ValidatedCliConfig {
    pub(crate) fn for_test(args: &Args) -> Self {
        let home = crate::summary::resolve_home_dir();
        Self {
            adb_path: None,
            device_filter: args.device.as_deref().and_then(|d| DeviceTarget::parse(d).ok()),
            duration: args.duration.and_then(|d| validate_duration(d).ok()),
            output_plan: OutputWritePlan::from_args(args, home.as_deref()),
        }
    }
}

pub(crate) fn expand_tilde_path(raw: &Path, home: Option<&Path>) -> PathBuf {
    let Some(raw_str) = raw.to_str() else {
        return raw.to_path_buf();
    };
    if raw_str == "~" {
        if let Some(h) = home {
            return h.to_path_buf();
        }
    } else if let Some(rest) = raw_str.strip_prefix("~/").or_else(|| raw_str.strip_prefix("~\\")) {
        if let Some(h) = home {
            let rest = rest.trim_start_matches(['/', '\\']);
            return if rest.is_empty() { h.to_path_buf() } else { h.join(rest) };
        }
    }
    raw.to_path_buf()
}

fn is_non_empty_path(path: &Path) -> bool {
    !path.as_os_str().is_empty() && path.to_str().is_none_or(|s| !s.trim().is_empty())
}

pub(crate) fn resolve_output_dir(raw: Option<&Path>, home: Option<&Path>) -> PathBuf {
    match raw {
        Some(path) if is_non_empty_path(path) => expand_tilde_path(path, home),
        _ => PathBuf::from("."),
    }
}

fn is_windows_abs_or_drive_prefixed(raw: &str) -> bool {
    if raw.starts_with('/') || raw.starts_with('\\') {
        return true;
    }
    let bytes = raw.as_bytes();
    bytes.len() >= 2 && bytes[0].is_ascii_alphabetic() && bytes[1] == b':'
}

/// Resolves `--adb-path` against `cwd` and `home` using explicit OS semantics so
/// Windows path handling is unit-testable on Linux/macOS without `\\?\` prefixes.
pub(crate) fn resolve_adb_path_for_os(
    raw: &Path,
    cwd: &Path,
    home: Option<&Path>,
    target_is_windows: bool,
) -> Result<PathBuf, CliValidationError> {
    if raw.as_os_str().is_empty() || raw.to_str().is_some_and(|s| s.trim().is_empty()) {
        return Err(CliValidationError::InvalidArgument(format!(
            "Invalid --adb-path '{}': must not be empty (pass a path such as '/path/to/adb' or omit --adb-path)",
            raw.display()
        )));
    }
    let expanded = expand_tilde_path(raw, home);
    if target_is_windows {
        if let Some(s) = expanded.to_str() {
            if is_windows_abs_or_drive_prefixed(s) {
                return Ok(expanded);
            }
            if let Some(cwd_str) = cwd.to_str() {
                if cwd_str.contains('\\') {
                    let base = cwd_str.trim_end_matches(['\\', '/']);
                    let rel = s.trim_start_matches(".\\").trim_start_matches("./");
                    return Ok(PathBuf::from(format!("{base}\\{rel}")));
                }
            }
        }
        Ok(cwd.join(&expanded))
    } else if expanded.is_absolute() {
        Ok(expanded)
    } else {
        Ok(cwd.join(&expanded))
    }
}

pub(crate) fn validate_adb_binary(path: &Path) -> Result<ResolvedAdbPath, CliValidationError> {
    let meta = std::fs::metadata(path).map_err(|err| {
        CliValidationError::AdbNotFound(format!(
            "Invalid --adb-path '{}': {err}. {ADB_PATH_REMEDIATION_HINT}",
            path.display()
        ))
    })?;
    if !meta.is_file() {
        return Err(CliValidationError::AdbNotFound(format!(
            "Invalid --adb-path '{}': path is not a regular file. {ADB_PATH_REMEDIATION_HINT}",
            path.display()
        )));
    }
    if !crate::guest::is_executable_metadata(&meta) {
        return Err(CliValidationError::AdbNotFound(format!(
            "Invalid --adb-path '{}': file is not executable. {ADB_PATH_REMEDIATION_HINT}",
            path.display()
        )));
    }
    Ok(ResolvedAdbPath(path.to_path_buf()))
}

pub(crate) fn validate_duration(raw: f64) -> Result<Duration, CliValidationError> {
    if !raw.is_finite() || raw <= 0.0 || raw > MAX_DURATION_SECS {
        return Err(CliValidationError::InvalidArgument(format!(
            "Invalid --duration '{raw}': must be a finite number > 0 and <= {MAX_DURATION_SECS}"
        )));
    }
    let dur = Duration::try_from_secs_f64(raw).map_err(|err| {
        CliValidationError::InvalidArgument(format!("Invalid --duration '{raw}': {err}"))
    })?;
    if tokio::time::Instant::now().checked_add(dur).is_none()
        || std::time::Instant::now().checked_add(dur).is_none()
    {
        return Err(CliValidationError::InvalidArgument(format!(
            "Invalid --duration '{raw}': exceeds timer range"
        )));
    }
    Ok(dur)
}

pub(crate) fn probe_output_dir_writable(target_dir: &Path) -> Result<(), CliValidationError> {
    if target_dir.exists() && !target_dir.is_dir() {
        return Err(CliValidationError::OutputDirUnwritable(format!(
            "Output path '{}' exists and is not a directory. {OUTPUT_DIR_REMEDIATION_HINT}",
            target_dir.display()
        )));
    }
    std::fs::create_dir_all(target_dir).map_err(|err| {
        CliValidationError::OutputDirUnwritable(format!(
            "Cannot create output directory '{}': {err}. {OUTPUT_DIR_REMEDIATION_HINT}",
            target_dir.display()
        ))
    })?;
    let nanos = SystemTime::now().duration_since(UNIX_EPOCH).unwrap_or_default().as_nanos();
    let probe_path = target_dir.join(format!(".erm_write_probe_{}_{}", std::process::id(), nanos));
    OpenOptions::new().write(true).create_new(true).open(&probe_path).map_err(|err| {
        CliValidationError::OutputDirUnwritable(format!(
            "Output directory '{}' is not writable: {err}. {OUTPUT_DIR_REMEDIATION_HINT}",
            target_dir.display()
        ))
    })?;
    let _ = std::fs::remove_file(&probe_path);
    Ok(())
}

pub(crate) fn validate_cli_args_with(
    args: &Args,
    cwd: &Path,
    home: Option<&Path>,
    target_is_windows: bool,
    discover_adb: &dyn Fn() -> Option<PathBuf>,
) -> Result<ValidatedCliConfig, CliValidationError> {
    let duration = args.duration.map(validate_duration).transpose()?;
    let device_filter = args.device.as_deref().map(DeviceTarget::parse).transpose()?;

    let adb_path = if let Some(ref raw_adb) = args.adb_path {
        let resolved = resolve_adb_path_for_os(raw_adb, cwd, home, target_is_windows)?;
        Some(validate_adb_binary(&resolved)?)
    } else {
        let discovered = discover_adb();
        if discovered.is_none() && device_filter.is_some() {
            return Err(CliValidationError::AdbNotFound(
                "adb executable not found on PATH or in Android SDK; pass --adb-path <path>"
                    .to_string(),
            ));
        }
        discovered.map(ResolvedAdbPath)
    };

    let output_plan = OutputWritePlan::from_args(args, home);
    if output_plan.writes_target_dir() {
        probe_output_dir_writable(&output_plan.target_dir)?;
    }
    if let Some(custom_pcap) = output_plan.custom_pcap_dir() {
        if !output_plan.writes_target_dir() || custom_pcap != output_plan.target_dir.as_path() {
            probe_output_dir_writable(custom_pcap)?;
        }
    }

    Ok(ValidatedCliConfig { adb_path, device_filter, duration, output_plan })
}

pub(crate) fn validate_cli_args(args: &Args) -> Result<ValidatedCliConfig, CliValidationError> {
    let cwd = std::env::current_dir().unwrap_or_else(|_| PathBuf::from("."));
    let home = crate::summary::resolve_home_dir();
    validate_cli_args_with(
        args,
        &cwd,
        home.as_deref(),
        cfg!(windows),
        &crate::guest::discover_adb_path,
    )
}

#[cfg(test)]
#[path = "../tests/cli_test.rs"]
mod tests;
