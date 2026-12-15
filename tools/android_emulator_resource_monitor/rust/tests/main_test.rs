use super::*;
use crate::host::EmulatorProcess;
use crate::test_support::{
    RecordingGuestProvider, ScriptedGuestProvider, ScriptedHostProvider, scripted_emulator,
    scripted_guest_stats,
};
use std::time::Duration;

#[tokio::test(start_paused = true)]
async fn test_short_duration_completes_tick1_and_reports_missing_device() {
    let host = ScriptedHostProvider::default();
    let guest = RecordingGuestProvider { delay: Duration::from_millis(60), ..Default::default() };
    guest.devices.lock().unwrap().insert("emulator-5554".to_string(), "device".to_string());
    *host.emulators.lock().unwrap() = vec![EmulatorProcess {
        avd_name: Some("Pixel_8".to_string()),
        ..scripted_emulator(101, 5554)
    }];

    // Short --duration (0.02s) must still let Tick 1 finish cleanly without starving guest resolution.
    let args = Args {
        duration: Some(0.02),
        device: Some("Pixel_8".to_string()),
        no_summary: true,
        headless: true,
        no_netsim_log: true,
        auto_save_interval: 0,
        ..Args::default()
    };
    let cfg = cli::ValidatedCliConfig {
        adb_path: None,
        device_filter: Some(cli::DeviceTarget::parse("Pixel_8").unwrap()),
        duration: Some(Duration::from_millis(20)),
        output_plan: cli::OutputWritePlan::from_args(&args, None),
    };
    let outcome =
        run_with_config(host.clone(), guest.clone(), args, "Specs".to_string(), cfg).await;
    assert_eq!(outcome.summary.exit_reason, cli::ExitReason::DurationElapsed);
    assert_eq!(outcome.summary.iterations, 1);
    assert!(outcome.target_device_seen);

    // Unknown --device on completed bounded run sets target_device_seen = false and must not
    // persist orphan .txt/.csv summary files into --out-dir.
    let missing_dir = tempfile::tempdir().unwrap();
    let args_missing = Args {
        duration: Some(0.02),
        device: Some("Nonexistent_AVD".to_string()),
        out_dir: Some(missing_dir.path().to_path_buf()),
        csv: true,
        no_summary: false,
        headless: true,
        no_netsim_log: true,
        auto_save_interval: 0,
        ..Args::default()
    };
    let cfg_missing = cli::ValidatedCliConfig {
        adb_path: None,
        device_filter: Some(cli::DeviceTarget::parse("Nonexistent_AVD").unwrap()),
        duration: Some(Duration::from_millis(20)),
        output_plan: cli::OutputWritePlan::from_args(&args_missing, None),
    };
    let missing_out =
        run_with_config(host, guest, args_missing, "Specs".to_string(), cfg_missing).await;
    assert_eq!(missing_out.summary.exit_reason, cli::ExitReason::DurationElapsed);
    assert!(!missing_out.target_device_seen);
    assert!(missing_out.save_outcome.txt_path.is_none());
    assert!(missing_out.save_outcome.csv_path.is_none());
    assert_eq!(
        std::fs::read_dir(missing_dir.path()).unwrap().count(),
        0,
        "bounded missing-device run must not leave orphan summary or CSV files"
    );
}

#[tokio::test]
async fn test_json_mode_single_tick_once_quiet_cwd_and_no_alt_screen() {
    let tmp = tempfile::tempdir().unwrap();
    let host = ScriptedHostProvider::default();
    let guest = ScriptedGuestProvider::default();
    *host.emulators.lock().unwrap() = vec![EmulatorProcess {
        avd_name: Some("Pixel_8".to_string()),
        ..scripted_emulator(101, 5554)
    }];
    guest.devices.lock().unwrap().insert("emulator-5554".to_string(), "device".to_string());
    guest
        .results
        .lock()
        .unwrap()
        .insert("emulator-5554".to_string(), scripted_guest_stats("Pixel 8", false));

    let args = Args {
        once: true,
        format: cli::OutputFormat::Json,
        no_netsim_log: true,
        auto_save_interval: 0,
        ..Args::default()
    };
    assert!(
        !monitor::should_use_alternate_screen_with_tty(&args, true),
        "--once -f json must suppress alternate screen on a TTY"
    );
    let json_continuous = Args { format: cli::OutputFormat::Json, ..Args::default() };
    assert!(
        !monitor::should_use_alternate_screen_with_tty(&json_continuous, true),
        "-f json must suppress alternate screen even on a TTY"
    );
    let text_once = Args { once: true, ..Args::default() };
    assert!(
        !monitor::should_use_alternate_screen_with_tty(&text_once, true),
        "--once must suppress alternate screen even on a TTY"
    );
    let mut plan = cli::OutputWritePlan::from_args(&args, None);
    plan.target_dir = tmp.path().to_path_buf();
    assert!(!plan.save_txt);
    assert!(!plan.save_csv);

    let cfg = cli::ValidatedCliConfig {
        adb_path: None,
        device_filter: None,
        duration: None,
        output_plan: plan,
    };
    let outcome = run_with_config(host, guest, args, "Specs".to_string(), cfg).await;
    assert_eq!(outcome.summary.iterations, 1, "--once -f json must complete in a single tick");
    assert_eq!(outcome.summary.exit_reason, cli::ExitReason::OnceCompleted);
    assert!(outcome.panic_message.is_none());
    assert!(outcome.save_outcome.txt_path.is_none());
    assert!(outcome.save_outcome.csv_path.is_none());
    assert_eq!(std::fs::read_dir(tmp.path()).unwrap().count(), 0, "cwd must stay untouched");
}

#[tokio::test]
async fn test_json_mode_missing_device_writes_no_orphan_artifacts() {
    let tmp = tempfile::tempdir().unwrap();
    let host = ScriptedHostProvider::default();
    let guest = ScriptedGuestProvider::default();
    let args = Args {
        once: true,
        format: cli::OutputFormat::Json,
        device: Some("MissingAVD".to_string()),
        out_dir: Some(tmp.path().to_path_buf()),
        csv: true,
        no_netsim_log: true,
        auto_save_interval: 0,
        ..Args::default()
    };
    let cfg = cli::ValidatedCliConfig {
        adb_path: None,
        device_filter: Some(cli::DeviceTarget::parse("MissingAVD").unwrap()),
        duration: None,
        output_plan: cli::OutputWritePlan::from_args(&args, None),
    };
    let outcome = run_with_config(host, guest, args, "Specs".to_string(), cfg).await;
    assert_eq!(outcome.summary.exit_reason, cli::ExitReason::OnceCompleted);
    assert!(!outcome.target_device_seen);
    assert!(outcome.save_outcome.txt_path.is_none());
    assert!(outcome.save_outcome.csv_path.is_none());
    assert_eq!(
        std::fs::read_dir(tmp.path()).unwrap().count(),
        0,
        "JSON device_not_found must not persist orphan summary or CSV files"
    );
}

#[test]
fn test_emit_json_with_serializer_returns_false_and_emits_internal_error_on_failure() {
    let mut ok_buf = Vec::new();
    let ok = emit_json_with_serializer(|| Ok("{\"status\":\"ok\"}".to_string()), &mut ok_buf);
    assert!(ok);
    assert_eq!(String::from_utf8(ok_buf).unwrap().trim(), "{\"status\":\"ok\"}");

    let mut err_buf = Vec::new();
    let failed = emit_json_with_serializer(
        || Err(<serde_json::Error as serde::ser::Error>::custom("boom")),
        &mut err_buf,
    );
    assert!(!failed, "serialization fallback must signal failure so caller exits non-zero");
    let parsed: serde_json::Value =
        serde_json::from_str(&String::from_utf8(err_buf).unwrap()).unwrap();
    assert_eq!(parsed["schema_version"], 1);
    assert_eq!(parsed["status"], "error");
    assert_eq!(parsed["error"]["code"], "internal_error");
    assert!(parsed["error"]["message"].as_str().unwrap().contains("boom"));
}

#[test]
fn test_emit_json_returns_false_on_write_or_flush_io_error_without_retry() {
    struct FailingWriter {
        fail_on_write: bool,
        fail_on_flush: bool,
        write_calls: usize,
    }
    impl std::io::Write for FailingWriter {
        fn write(&mut self, buf: &[u8]) -> std::io::Result<usize> {
            self.write_calls += 1;
            if self.fail_on_write {
                return Err(std::io::Error::new(std::io::ErrorKind::BrokenPipe, "broken pipe"));
            }
            Ok(buf.len())
        }
        fn flush(&mut self) -> std::io::Result<()> {
            if self.fail_on_flush {
                return Err(std::io::Error::new(std::io::ErrorKind::WriteZero, "disk full"));
            }
            Ok(())
        }
    }

    let mut broken_pipe =
        FailingWriter { fail_on_write: true, fail_on_flush: false, write_calls: 0 };
    assert!(!emit_json_with_serializer(|| Ok("{\"ok\":true}".to_string()), &mut broken_pipe));
    assert_eq!(broken_pipe.write_calls, 1, "must not retry writing JSON after broken pipe");

    let mut flush_fail =
        FailingWriter { fail_on_write: false, fail_on_flush: true, write_calls: 0 };
    assert!(!emit_json_with_serializer(|| Ok("{\"ok\":true}".to_string()), &mut flush_fail));
}

#[test]
fn test_select_json_cli_output_covers_panic_missing_device_write_error_and_ok() {
    let stub_env = || summary::HostEnvironmentInfo {
        host_os: "Linux".to_string(),
        host_specs: "Mock CPU".to_string(),
        host_cores: 4,
        host_virtualization: true,
        adb_version: "1.0.41".to_string(),
    };
    let end = std::time::UNIX_EPOCH + Duration::from_secs(1_700_000_010);

    // 1. Monitoring-loop panic -> internal_error report with actionable remediation & exit 1.
    let panic_outcome = RunOutcome {
        summary: summary::SessionSummary::new(),
        target_device_seen: false,
        save_outcome: summary::SaveOutcome::default(),
        panic_message: Some("index out of bounds".to_string()),
    };
    let (out, code) = select_json_cli_output(&panic_outcome, None, None, 2.0, end, || {
        panic!("panic branch must not collect host environment")
    });
    assert_eq!(code, agent_summary::EXIT_CODE_ERROR);
    let v: serde_json::Value = serde_json::from_str(&out.to_pretty_json().unwrap()).unwrap();
    assert_eq!(v["status"], "error");
    assert_eq!(v["error"]["code"], "internal_error");
    let err_msg = v["error"]["message"].as_str().unwrap();
    assert!(
        err_msg.contains("index out of bounds")
            && err_msg.contains("No summary was produced")
            && err_msg.contains("RUST_BACKTRACE=1"),
        "unexpected internal_error message: {err_msg}"
    );

    // 2. Bounded missing device -> device_not_found report & exit 1.
    let miss_outcome = RunOutcome {
        summary: summary::SessionSummary::new(),
        target_device_seen: false,
        save_outcome: summary::SaveOutcome::default(),
        panic_message: None,
    };
    let (out, code) = select_json_cli_output(
        &miss_outcome,
        Some("Device 'Pixel_8' was not found".to_string()),
        Some("Pixel_8"),
        2.0,
        end,
        || panic!("missing-device branch must not collect host environment"),
    );
    assert_eq!(code, agent_summary::EXIT_CODE_ERROR);
    let v: serde_json::Value = serde_json::from_str(&out.to_pretty_json().unwrap()).unwrap();
    assert_eq!(v["status"], "error");
    assert_eq!(v["error"]["code"], "device_not_found");
    assert!(v["error"]["message"].as_str().unwrap().contains("Pixel_8"));

    // 3. Summary with artifact write errors -> summary payload & exit 1.
    let write_err_outcome = RunOutcome {
        summary: summary::SessionSummary::new(),
        target_device_seen: true,
        save_outcome: summary::SaveOutcome {
            txt_path: None,
            csv_path: None,
            errors: vec!["disk full".to_string()],
        },
        panic_message: None,
    };
    let (out, code) = select_json_cli_output(&write_err_outcome, None, None, 2.0, end, stub_env);
    assert_eq!(code, agent_summary::EXIT_CODE_ERROR);
    let v: serde_json::Value = serde_json::from_str(&out.to_pretty_json().unwrap()).unwrap();
    assert_eq!(v["status"], "ok");
    assert_eq!(v["artifacts"]["write_errors"], serde_json::json!(["disk full"]));

    // 4. Clean completion -> summary payload & exit 0.
    let ok_outcome = RunOutcome {
        summary: summary::SessionSummary::new(),
        target_device_seen: true,
        save_outcome: summary::SaveOutcome::default(),
        panic_message: None,
    };
    let (out, code) = select_json_cli_output(&ok_outcome, None, None, 2.0, end, stub_env);
    assert_eq!(code, agent_summary::EXIT_CODE_OK);
    let v: serde_json::Value = serde_json::from_str(&out.to_pretty_json().unwrap()).unwrap();
    assert_eq!(v["status"], "ok");
    assert_eq!(v["artifacts"]["write_errors"], serde_json::json!([]));
}
