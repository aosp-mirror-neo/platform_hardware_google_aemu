#![warn(unreachable_pub)]

mod agent_summary;
mod chart;
mod cli;
mod guest;
mod host;
mod monitor;
mod netsim;
mod provider;
mod summary;
mod ui;

use clap::Parser;
use monitor::{RunOutcome, run_with_config, sanitize_interval, should_use_alternate_screen};
use provider::HostProvider;
use std::process::ExitCode;

pub(crate) use cli::Args;

fn write_json_line(out: &mut dyn std::io::Write, text: &str, kind: &str) -> bool {
    use std::io::Write as _;
    if let Err(err) = writeln!(out, "{text}").and_then(|()| out.flush()) {
        let _ = writeln!(std::io::stderr(), "Failed to write {kind}: {err}");
        return false;
    }
    true
}

fn emit_json_with_serializer<F>(serialize: F, out: &mut dyn std::io::Write) -> bool
where
    F: FnOnce() -> Result<String, serde_json::Error>,
{
    use std::io::Write as _;
    match serialize() {
        Ok(json) => write_json_line(out, &json, "JSON output"),
        Err(err) => {
            let _ = writeln!(std::io::stderr(), "Failed to serialize JSON output: {err}");
            let fallback =
                agent_summary::JsonCliOutput::Error(agent_summary::AgentErrorReport::new(
                    agent_summary::AgentErrorCode::InternalError,
                    format!("JSON serialization failed: {err}"),
                ));
            if let Ok(text) = fallback.to_pretty_json() {
                write_json_line(out, &text, "JSON error output");
            }
            false
        }
    }
}

fn emit_json_output(output: &agent_summary::JsonCliOutput) -> bool {
    let mut stdout = std::io::stdout().lock();
    emit_json_with_serializer(|| output.to_pretty_json(), &mut stdout)
}

fn format_loop_panic_message(payload: &str) -> String {
    format!(
        "Internal error in the monitoring loop: {payload}. No summary was produced; re-run with RUST_BACKTRACE=1 and report the stderr output."
    )
}

fn select_json_cli_output(
    outcome: &RunOutcome,
    missing_device_msg: Option<String>,
    device_filter: Option<&str>,
    interval_secs: f64,
    end_time: std::time::SystemTime,
    collect_env: impl FnOnce() -> summary::HostEnvironmentInfo,
) -> (agent_summary::JsonCliOutput, u8) {
    if let Some(ref msg) = outcome.panic_message {
        let report = agent_summary::AgentErrorReport::new(
            agent_summary::AgentErrorCode::InternalError,
            format_loop_panic_message(msg),
        );
        return (agent_summary::JsonCliOutput::Error(report), agent_summary::EXIT_CODE_ERROR);
    }
    if let Some(msg) = missing_device_msg {
        let report = agent_summary::AgentErrorReport::new(
            agent_summary::AgentErrorCode::DeviceNotFound,
            msg,
        );
        return (agent_summary::JsonCliOutput::Error(report), agent_summary::EXIT_CODE_ERROR);
    }
    let agent = agent_summary::build_agent_summary(agent_summary::AgentSummaryInput {
        summary: &outcome.summary,
        end_time,
        interval_secs,
        device_filter,
        env: collect_env(),
        save_outcome: &outcome.save_outcome,
    });
    let code = if outcome.save_outcome.errors.is_empty() {
        agent_summary::EXIT_CODE_OK
    } else {
        agent_summary::EXIT_CODE_ERROR
    };
    (agent_summary::JsonCliOutput::Summary(Box::new(agent)), code)
}

pub async fn run_cli() -> ExitCode {
    use std::io::Write as _;
    let exit_ok = ExitCode::from(agent_summary::EXIT_CODE_OK);
    let exit_err = ExitCode::from(agent_summary::EXIT_CODE_ERROR);

    let args = Args::parse();
    let format = args.format;
    let interval_secs = sanitize_interval(args.interval);
    let config = match cli::validate_cli_args(&args) {
        Ok(cfg) => cfg,
        Err(err) => {
            if format == cli::OutputFormat::Json {
                let report = agent_summary::AgentErrorReport::from_validation_error(&err);
                emit_json_output(&agent_summary::JsonCliOutput::Error(report));
            } else {
                let _ = writeln!(std::io::stderr(), "Error: {err}");
            }
            return exit_err;
        }
    };
    if should_use_alternate_screen(&args) {
        let default_hook = std::panic::take_hook();
        std::panic::set_hook(Box::new(move |panic_info| {
            let _ = crossterm::execute!(
                std::io::stdout(),
                crossterm::terminal::LeaveAlternateScreen,
                crossterm::cursor::Show
            );
            default_hook(panic_info);
        }));
    }

    let device_filter = config.device_filter.clone();
    let adb_path_for_env = config.adb_path.as_ref().map(|p| p.as_path().to_path_buf());
    let host_prov = host::RealHostProvider::default();
    let cpu_cores = host_prov.get_cpu_cores();
    let guest_prov = guest::RealGuestProvider::with_adb_path(adb_path_for_env.clone());

    let hardware_specs = host::get_static_hardware_info();
    let outcome =
        run_with_config(host_prov, guest_prov, args, hardware_specs.clone(), config).await;

    let bounded_complete = matches!(
        outcome.summary.exit_reason,
        cli::ExitReason::OnceCompleted | cli::ExitReason::DurationElapsed
    );
    let missing_device_msg = bounded_complete
        .then_some(device_filter.as_ref())
        .flatten()
        .filter(|_| !outcome.target_device_seen)
        .map(|target| {
            format!(
                "Device '{}' was not found in 'adb devices' or running host emulators before the run completed. Check 'adb devices' or verify the AVD name.",
                target.as_str()
            )
        });

    if format == cli::OutputFormat::Json {
        if let Some(ref msg) = outcome.panic_message {
            let _ = writeln!(std::io::stderr(), "Internal error: {msg}");
        }
        let (output, code) = select_json_cli_output(
            &outcome,
            missing_device_msg,
            device_filter.as_ref().map(cli::DeviceTarget::as_str),
            interval_secs,
            std::time::SystemTime::now(),
            || {
                summary::collect_host_environment(
                    &hardware_specs,
                    cpu_cores,
                    adb_path_for_env.as_deref(),
                )
            },
        );
        return if emit_json_output(&output) { ExitCode::from(code) } else { exit_err };
    }

    if let Some(msg) = missing_device_msg {
        let _ = writeln!(std::io::stderr(), "Error: {msg}");
        return exit_err;
    }
    if !outcome.save_outcome.errors.is_empty() {
        return exit_err;
    }
    exit_ok
}

#[cfg(test)]
#[path = "../tests/test_support.rs"]
mod test_support;

#[cfg(test)]
#[path = "../tests/main_test.rs"]
mod tests;
