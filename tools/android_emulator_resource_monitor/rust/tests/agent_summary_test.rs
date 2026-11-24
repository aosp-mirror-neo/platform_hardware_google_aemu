use super::*;
use crate::netsim::{
    ChipAttachSummary, DaemonStatus, DaemonSummaryRecord, EmulatorNetsimSummaryRecord,
    NetsimSummarySnapshot, PcapFileSummary, PcapSummaryRecord,
};
use crate::summary::{DeviceSummaryMeta, HostEnvironmentInfo, SaveOutcome, SessionSummary};
use std::collections::HashMap;
use std::path::PathBuf;
use std::time::{Duration, UNIX_EPOCH};

fn sample_env() -> HostEnvironmentInfo {
    HostEnvironmentInfo {
        host_os: "Linux 6.12 (kernel 6.12.0)".to_string(),
        host_specs: "Mock CPU (8 cores)".to_string(),
        host_cores: 8,
        host_virtualization: true,
        adb_version: "Android Debug Bridge version 1.0.41".to_string(),
    }
}

fn rich_session_fixture() -> (SessionSummary, SystemTime, SaveOutcome) {
    let start = UNIX_EPOCH + Duration::from_secs(1_700_000_000);
    let end = start + Duration::from_secs(12);
    let mut summary = SessionSummary::new();
    summary.start_time = start;
    summary.iterations = 2;
    summary.host_cpu_max = 96.25;
    summary.host_ram_max = 91.0;
    summary.host_ram_total_gb = 64.0;
    summary.host_timeout_ticks = 1;
    summary.exit_reason = ExitReason::DurationElapsed;
    summary
        .device_names
        .insert("Pixel_8_emulator-5554".to_string(), "Pixel_8 | Pixel 8".to_string());
    summary.device_names.insert("USB123".to_string(), "USB123 | Pixel 9 Pro".to_string());

    summary.device_metadata.insert(
        "Pixel_8_emulator-5554".to_string(),
        DeviceSummaryMeta {
            serial: "emulator-5554".to_string(),
            avd_name: Some("Pixel_8".to_string()),
            avd_display_name: Some("Pixel 8 API 35".to_string()),
            model: Some("Pixel 8".to_string()),
            pid: Some(4242),
            boot_state_known: true,
            boot_observed_booting: true,
            boot_completed: false,
            boot_duration_secs: None,
        },
    );
    // Physical USB device: no avd_name, no pid, boot state unknown -> must NOT emit boot_incomplete.
    summary.device_metadata.insert(
        "USB123".to_string(),
        DeviceSummaryMeta {
            serial: "USB123".to_string(),
            avd_name: None,
            avd_display_name: None,
            model: Some("Pixel 9 Pro".to_string()),
            pid: None,
            boot_state_known: false,
            boot_observed_booting: false,
            boot_completed: false,
            boot_duration_secs: None,
        },
    );
    summary.guest_timeout_ticks.insert("Pixel_8_emulator-5554".to_string(), 2);

    summary.time_series.push(HashMap::from([
        ("time".to_string(), 0.0),
        ("host_cpu".to_string(), 80.0),
        ("host_ram".to_string(), 85.0),
        ("host_gpu".to_string(), 20.0),
        ("host_gpu_mem".to_string(), 2048.0),
        ("host_disk_read_mbs".to_string(), 10.5),
        ("host_disk_write_mbs".to_string(), 5.25),
        ("host_unmapped_qemu_cpu".to_string(), 12.0),
        ("host_unmapped_qemu_ram".to_string(), 512.0),
        ("qemu_cpu_Pixel_8_emulator-5554".to_string(), 120.0),
        ("qemu_ram_Pixel_8_emulator-5554".to_string(), 3072.0),
        ("qemu_cs_Pixel_8_emulator-5554".to_string(), 500.0),
        ("qemu_gpu_Pixel_8_emulator-5554".to_string(), 0.0),
        ("emu_cpu_adj_Pixel_8_emulator-5554".to_string(), 92.0),
        ("emu_ram_Pixel_8_emulator-5554".to_string(), 91.5),
        ("emu_swap_Pixel_8_emulator-5554".to_string(), 10.0),
        ("emu_disk_pct_Pixel_8_emulator-5554".to_string(), 96.0),
        ("emu_errs_Pixel_8_emulator-5554".to_string(), 3.0),
        ("emu_cpu_adj_USB123".to_string(), 15.0),
        ("emu_ram_USB123".to_string(), 40.0),
    ]));
    summary.extra_series.push(HashMap::from([
        ("host_ram_used_gb".to_string(), 54.4),
        ("host_gpu_mem_gb".to_string(), 2.0),
        ("host_swap_in_mbs".to_string(), 1.25),
        ("host_swap_out_mbs".to_string(), 0.75),
        ("qemu_threads_Pixel_8_emulator-5554".to_string(), 64.0),
        ("qemu_gpu_opt_Pixel_8_emulator-5554".to_string(), f32::NAN),
    ]));

    summary.netsim_summary = Some(NetsimSummarySnapshot {
        daemons: vec![DaemonSummaryRecord {
            pid: 999,
            spawner: "EXTERNAL".to_string(),
            version: Some("1.0.31".to_string()),
            grpc_port: Some(43929),
            ready_s: Some(0.2),
            status: DaemonStatus::Orphaned,
            exit_reason: None,
        }],
        emulators: vec![EmulatorNetsimSummaryRecord {
            key: "Pixel_8_emulator-5554".to_string(),
            serial: "emulator-5554".to_string(),
            device_label: "Pixel_8".to_string(),
            ambiguous: false,
            state: "CONNECTED".to_string(),
            ready_s: Some(0.2),
            connect_s: Some(0.5),
            chips: vec![ChipAttachSummary {
                kind: "BT".to_string(),
                attach_s: 0.1,
                approximate: false,
            }],
            unknown_chip_count: 0,
            wifi_associated_s: None,
            disconnect_count: 0,
            connected_time_s: 12.0,
        }],
        restart_count: 1,
        stale_inis: vec!["netsim_stale.ini".to_string()],
        pcap: PcapSummaryRecord {
            enabled: true,
            files: vec![
                PcapFileSummary { path: "b.pcap".to_string(), bytes: 200 },
                PcapFileSummary { path: "a.pcap".to_string(), bytes: 100 },
            ],
            notes: vec![],
        },
    });

    let save_outcome = SaveOutcome {
        txt_path: Some(PathBuf::from("/tmp/summary.txt")),
        csv_path: Some(PathBuf::from("/tmp/summary.csv")),
        errors: vec!["disk full".to_string()],
    };
    (summary, end, save_outcome)
}

fn build_fixture_json(
    summary: &SessionSummary,
    end: SystemTime,
    save_outcome: &SaveOutcome,
    device_filter: Option<&str>,
) -> serde_json::Value {
    let agent = build_agent_summary(AgentSummaryInput {
        summary,
        end_time: end,
        interval_secs: 2.0,
        device_filter,
        env: sample_env(),
        save_outcome,
    });
    let json_text = JsonCliOutput::Summary(Box::new(agent)).to_pretty_json().unwrap();
    serde_json::from_str(&json_text).unwrap()
}

#[test]
fn test_round_half_away_from_zero_and_neg_zero_normalization() {
    assert_eq!(round_half_away_from_zero(1.15, 1), Some(1.2));
    assert_eq!(round_half_away_from_zero(-1.15, 1), Some(-1.2));
    assert_eq!(round_half_away_from_zero((2.3_f64 + 2.4_f64) / 2.0, 1), Some(2.4));
    assert_eq!(round_half_away_from_zero(2.25, 1), Some(2.3));
    assert_eq!(round_half_away_from_zero(2.35, 1), Some(2.4));
    assert_eq!(round_half_away_from_zero(-2.25, 1), Some(-2.3));
    assert_eq!(round_half_away_from_zero(9.95, 1), Some(10.0));
    assert_eq!(round_half_away_from_zero(0.05, 1), Some(0.1));
    assert_eq!(round_half_away_from_zero(0.005, 2), Some(0.01));
    assert_eq!(round_half_away_from_zero(0.5, 0), Some(1.0));
    let zero_from_neg = round_half_away_from_zero(-0.04, 1).unwrap();
    assert_eq!(zero_from_neg, 0.0);
    assert!(zero_from_neg.is_sign_positive(), "-0.04 must normalize to +0.0");
    let zero_from_neg_zero = round_half_away_from_zero(-0.0, 1).unwrap();
    assert!(zero_from_neg_zero.is_sign_positive(), "-0.0 must normalize to +0.0");
    assert_eq!(round_half_away_from_zero(f64::NAN, 1), None);
    assert_eq!(round_half_away_from_zero(f64::INFINITY, 1), None);
    assert_eq!(round_half_away_from_zero(f64::NEG_INFINITY, 1), None);
}

#[test]
fn test_metric_summary_chronological_latest_skips_trailing_nan_and_matches_midpoint() {
    let series = vec![
        HashMap::from([("k".to_string(), 2.3_f32)]),
        HashMap::from([("k".to_string(), 2.4_f32)]),
        HashMap::from([("k".to_string(), f32::NAN)]),
    ];
    let m = metric_summary_from_series(&series, "k", 1.0, None).unwrap();
    assert_eq!(m.samples, 2);
    assert_eq!(m.avg, 2.4, "(2.3 + 2.4) / 2 = 2.35 rounds half-away-from-zero to 2.4");
    assert_eq!(m.peak, 2.4);
    assert_eq!(m.p95, 2.4);
    assert_eq!(m.latest, 2.4, "chronological latest skips trailing NaN");

    // Peak floor reconciliation (e.g., host_cpu_max exceeding time_series peak).
    let floored = metric_summary_from_series(&series, "k", 1.0, Some(91.25)).unwrap();
    assert_eq!(floored.peak, 91.3);

    // All NaN -> None.
    let nan_only = vec![HashMap::from([("k".to_string(), f32::NAN)])];
    assert_eq!(metric_summary_from_series(&nan_only, "k", 1.0, None), None);
}

#[test]
fn test_metric_summary_f32_decimal_widening_matches_python_midpoints() {
    // Direct `v as f64` widens 2.1_f32 + 2.2_f32 to 4.2999999523 -> avg 2.149999976 (rounds to 2.1).
    // Reconstructing shortest-decimal f64 matches Python's 2.2 and 10.4.
    let s1 = vec![
        HashMap::from([("k".to_string(), 2.1_f32)]),
        HashMap::from([("k".to_string(), 2.2_f32)]),
    ];
    assert_eq!(metric_summary_from_series(&s1, "k", 1.0, None).unwrap().avg, 2.2);

    let s2 = vec![
        HashMap::from([("k".to_string(), 10.3_f32)]),
        HashMap::from([("k".to_string(), 10.4_f32)]),
    ];
    assert_eq!(metric_summary_from_series(&s2, "k", 1.0, None).unwrap().avg, 10.4);

    // Host peak floor stored as f32 (90.15_f32 as f64 = 90.149993896...) must also round to 90.2.
    let mut summary = SessionSummary::new();
    summary.iterations = 1;
    summary.host_cpu_max = 90.15_f32;
    summary.time_series.push(HashMap::from([("host_cpu".to_string(), 80.0_f32)]));
    let host = build_host_summary(&summary);
    assert_eq!(host.cpu_pct.unwrap().peak, 90.2);
}

#[test]
fn test_clean_optional_string_strips_unknown_placeholders() {
    for placeholder in [
        "",
        "   ",
        "Unknown",
        "unknown",
        "Unknown (offline)",
        "Unknown Device",
        "  UNKNOWN(booting) ",
    ] {
        assert_eq!(
            clean_optional_string(Some(placeholder)),
            None,
            "placeholder '{placeholder}' must normalize to None"
        );
    }
    assert_eq!(clean_optional_string(Some("  Pixel 8  ")), Some("Pixel 8".to_string()));

    // Display-name fallback must not leak "Unknown (offline)" or "Unknown Device" into model.
    let mut summary = SessionSummary::new();
    summary.iterations = 1;
    summary
        .device_names
        .insert("emulator-5554".to_string(), "emulator-5554 | Unknown (offline)".to_string());
    summary
        .device_names
        .insert("emulator-5556".to_string(), "emulator-5556 | Unknown Device".to_string());
    let agent = build_agent_summary(AgentSummaryInput {
        summary: &summary,
        end_time: summary.start_time,
        interval_secs: 2.0,
        device_filter: None,
        env: sample_env(),
        save_outcome: &SaveOutcome::default(),
    });
    assert_eq!(agent.emulators.len(), 2);
    assert!(agent.emulators[0].model.is_none());
    assert!(agent.emulators[1].model.is_none());
}

#[test]
fn test_non_ascii_utf8_keys_paths_and_dummy_avd_normalization() {
    let utf8_key = "测试_🚀_é_emulator-5554";
    assert_eq!(
        infer_serial_and_avd(utf8_key),
        ("emulator-5554".to_string(), Some("测试_🚀_é".to_string()))
    );

    let mut summary = SessionSummary::new();
    summary.iterations = 1;
    summary.device_names.insert(utf8_key.to_string(), format!("{utf8_key} | Pixel 8"));
    summary.device_metadata.insert(
        utf8_key.to_string(),
        DeviceSummaryMeta {
            serial: "emulator-5554".to_string(),
            avd_name: Some("测试_🚀_é".to_string()),
            avd_display_name: Some("测试 🚀 é".to_string()),
            pid: Some(1234),
            ..Default::default()
        },
    );
    summary
        .device_names
        .insert("dummy_emulator-5556".to_string(), "dummy_emulator-5556".to_string());
    summary.device_metadata.insert(
        "dummy_emulator-5556".to_string(),
        DeviceSummaryMeta {
            serial: "emulator-5556".to_string(),
            avd_name: Some("dummy".to_string()),
            pid: Some(5678),
            ..Default::default()
        },
    );
    summary
        .device_names
        .insert("DUMMY_emulator-5558".to_string(), "DUMMY_emulator-5558".to_string());
    summary.time_series.push(HashMap::from([
        ("qemu_cs_dummy_emulator-5556".to_string(), 0.0),
        (format!("qemu_cs_{utf8_key}"), 500.0),
    ]));
    summary.extra_series.push(HashMap::from([
        ("qemu_cs_opt_dummy_emulator-5556".to_string(), f32::NAN),
        (format!("qemu_cs_opt_{utf8_key}"), 500.0),
    ]));

    let save_outcome = SaveOutcome {
        txt_path: Some(std::path::PathBuf::from("/tmp/测试_🚀_é/summary.txt")),
        csv_path: Some(std::path::PathBuf::from("/tmp/测试_🚀_é/metrics.csv")),
        errors: vec![],
    };
    let agent = build_agent_summary(AgentSummaryInput {
        summary: &summary,
        end_time: summary.start_time,
        interval_secs: 2.0,
        device_filter: Some("测试 🚀 é"),
        env: sample_env(),
        save_outcome: &save_outcome,
    });
    let json = serde_json::to_value(&agent).unwrap();
    assert_eq!(json["meta"]["device_filter"], "测试 🚀 é");
    assert_eq!(json["artifacts"]["summary_txt"], "/tmp/测试_🚀_é/summary.txt");
    assert_eq!(json["artifacts"]["csv"], "/tmp/测试_🚀_é/metrics.csv");

    let by_key: HashMap<&str, &serde_json::Value> = json["emulators"]
        .as_array()
        .unwrap()
        .iter()
        .map(|e| (e["key"].as_str().unwrap(), e))
        .collect();
    assert_eq!(by_key[utf8_key]["avd_name"], "测试_🚀_é");
    assert_eq!(by_key[utf8_key]["avd_display_name"], "测试 🚀 é");
    assert_eq!(by_key[utf8_key]["serial"], "emulator-5554");
    assert_eq!(by_key[utf8_key]["host_qemu"]["context_switches"]["avg"], 500.0);
    assert!(
        by_key["dummy_emulator-5556"]["avd_name"].is_null(),
        "placeholder meta avd_name 'dummy' must normalize to null"
    );
    assert!(
        by_key["dummy_emulator-5556"]["host_qemu"]["context_switches"].is_null(),
        "NaN qemu_cs_opt_ must emit null rather than falling back to 0.0"
    );
    assert!(
        by_key["DUMMY_emulator-5558"]["avd_name"].is_null(),
        "placeholder inferred avd_name 'DUMMY' must normalize to null"
    );
}

#[test]
fn test_agent_summary_meta_and_host_metrics() {
    let (summary, end, save_outcome) = rich_session_fixture();
    let v = build_fixture_json(&summary, end, &save_outcome, Some("Pixel_8"));

    assert_eq!(v["schema_version"], AGENT_SUMMARY_SCHEMA_VERSION);
    assert_eq!(v["status"], "ok");
    for key in
        ["schema_version", "status", "meta", "host", "emulators", "netsim", "warnings", "artifacts"]
    {
        assert!(v.get(key).is_some(), "missing top-level key {key}");
    }
    assert_eq!(v["meta"]["tool"], "android_emulator_resource_monitor");
    assert_eq!(v["meta"]["implementation"], "rust");
    assert_eq!(v["meta"]["exit_reason"], "duration_elapsed");
    assert_eq!(v["meta"]["device_filter"], "Pixel_8");
    assert_eq!(v["meta"]["duration_secs"], 12.0);
    assert_eq!(v["host"]["cpu_pct"]["peak"], 96.3);
    assert_eq!(v["host"]["ram_pct"]["peak"], 91.0);
    assert_eq!(v["host"]["ram_total_gb"], 64.0);
    assert_eq!(v["host"]["swap_in_mb_s"]["avg"], 1.3);
    assert_eq!(v["host"]["swap_out_mb_s"]["avg"], 0.8);
    assert!(v["host"]["page_faults_per_s"].is_null());
}

#[test]
fn test_agent_summary_emulator_and_physical_device_schema() {
    let (summary, end, save_outcome) = rich_session_fixture();
    let v = build_fixture_json(&summary, end, &save_outcome, Some("Pixel_8"));

    let emus = v["emulators"].as_array().unwrap();
    assert_eq!(emus.len(), 2);
    assert_eq!(emus[0]["key"], "Pixel_8_emulator-5554");
    assert_eq!(emus[0]["avd_display_name"], "Pixel 8 API 35");
    assert_eq!(emus[0]["boot_completed"], false);
    assert!(emus[0]["host_qemu"]["gpu_pct"].is_null(), "None gpu_load must serialize as null");
    assert_eq!(emus[0]["host_qemu"]["threads"]["avg"], 64.0);
    assert!(emus[0]["guest"].get("swap_mb").is_some(), "guest swap field must be swap_mb");
    assert!(emus[0]["guest"].get("swap_pct").is_none());
    assert_eq!(emus[0]["guest"]["emu_errors_peak"], 3);
    assert_eq!(emus[0]["netsim"]["state"], "CONNECTED");

    assert_eq!(emus[1]["key"], "USB123");
    assert!(emus[1]["avd_name"].is_null());
    assert!(emus[1]["pid"].is_null());
    assert!(emus[1]["host_qemu"].is_null());
    assert!(emus[1]["netsim"].is_null());
    assert!(emus[1]["boot_completed"].is_null());
}

#[test]
fn test_agent_summary_warnings_and_deterministic_sorting() {
    let (summary, end, save_outcome) = rich_session_fixture();
    let v = build_fixture_json(&summary, end, &save_outcome, Some("Pixel_8"));

    let warnings = v["warnings"].as_array().unwrap();
    let ordered: Vec<(&str, &str, &str)> = warnings
        .iter()
        .map(|w| {
            (
                w["severity"].as_str().unwrap(),
                w["code"].as_str().unwrap(),
                w["scope"].as_str().unwrap(),
            )
        })
        .collect();
    assert_eq!(
        ordered,
        vec![
            ("critical", "high_host_cpu", "host"),
            ("critical", "high_disk_usage", "Pixel_8_emulator-5554"),
            ("warning", "high_host_ram", "host"),
            ("warning", "high_guest_cpu", "Pixel_8_emulator-5554"),
            ("warning", "high_guest_ram", "Pixel_8_emulator-5554"),
            ("warning", "boot_incomplete", "Pixel_8_emulator-5554"),
            ("warning", "host_sample_timeout", "host"),
            ("warning", "guest_shell_timeout", "Pixel_8_emulator-5554"),
            ("warning", "netsim_daemon_orphaned", "netsim"),
            ("warning", "netsim_daemon_restarted", "netsim"),
            ("info", "netsim_stale_ini", "netsim"),
            ("info", "unmapped_qemu_processes", "host"),
            ("info", "logcat_errors_detected", "Pixel_8_emulator-5554"),
        ]
    );
    let msg_for = |code: &str| {
        warnings
            .iter()
            .find(|w| w["code"] == code)
            .and_then(|w| w["message"].as_str())
            .unwrap()
            .to_string()
    };
    assert_eq!(msg_for("high_host_cpu"), "Host CPU peaked at 96.3% (critical threshold 95%)");
    assert_eq!(msg_for("high_host_ram"), "Host RAM peaked at 91.0% (warning threshold 90%)");
    assert!(msg_for("guest_shell_timeout").contains("timed out or failed on 2 tick(s)"));
}

#[test]
fn test_warning_threshold_boundaries_and_tie_break_sorting() {
    let make_for_cpu = |peak: f32| {
        let mut s = SessionSummary::new();
        s.iterations = 1;
        s.time_series.push(HashMap::from([("host_cpu".to_string(), peak)]));
        let agent = build_agent_summary(AgentSummaryInput {
            summary: &s,
            end_time: s.start_time,
            interval_secs: 2.0,
            device_filter: None,
            env: sample_env(),
            save_outcome: &SaveOutcome::default(),
        });
        agent.warnings
    };
    assert!(make_for_cpu(89.9).is_empty(), "89.9% must remain below warning threshold");

    let warn_90 = make_for_cpu(90.0);
    assert_eq!(warn_90.len(), 1);
    assert_eq!(warn_90[0].severity, AgentWarningSeverity::Warning);
    assert_eq!(warn_90[0].code, AgentWarningCode::HighHostCpu);
    assert_eq!(warn_90[0].message, "Host CPU peaked at 90.0% (warning threshold 90%)");

    let crit_95 = make_for_cpu(95.0);
    assert_eq!(crit_95.len(), 1);
    assert_eq!(crit_95[0].severity, AgentWarningSeverity::Critical);
    assert_eq!(crit_95[0].code, AgentWarningCode::HighHostCpu);
    assert_eq!(crit_95[0].message, "Host CPU peaked at 95.0% (critical threshold 95%)");

    // Verify tie-breaking by (code, scope, message) across two emulators hitting the same code.
    let mut s = SessionSummary::new();
    s.iterations = 1;
    s.device_names.insert("Zed_emulator-5556".to_string(), "Zed".to_string());
    s.device_names.insert("Alpha_emulator-5554".to_string(), "Alpha".to_string());
    s.time_series.push(HashMap::from([
        ("emu_cpu_adj_Zed_emulator-5556".to_string(), 90.0),
        ("emu_cpu_adj_Alpha_emulator-5554".to_string(), 91.0),
        ("emu_ram_Zed_emulator-5556".to_string(), 90.0),
    ]));
    let agent = build_agent_summary(AgentSummaryInput {
        summary: &s,
        end_time: s.start_time,
        interval_secs: 2.0,
        device_filter: None,
        env: sample_env(),
        save_outcome: &SaveOutcome::default(),
    });
    let keys: Vec<(AgentWarningSeverity, AgentWarningCode, &str)> =
        agent.warnings.iter().map(|w| (w.severity, w.code, w.scope.as_str())).collect();
    assert_eq!(
        keys,
        vec![
            (AgentWarningSeverity::Warning, AgentWarningCode::HighGuestCpu, "Alpha_emulator-5554"),
            (AgentWarningSeverity::Warning, AgentWarningCode::HighGuestCpu, "Zed_emulator-5556"),
            (AgentWarningSeverity::Warning, AgentWarningCode::HighGuestRam, "Zed_emulator-5556"),
        ]
    );
}

#[test]
fn test_agent_summary_artifacts_sorted_with_write_errors() {
    let (summary, end, save_outcome) = rich_session_fixture();
    let v = build_fixture_json(&summary, end, &save_outcome, None);
    assert_eq!(v["artifacts"]["summary_txt"], "/tmp/summary.txt");
    assert_eq!(v["artifacts"]["csv"], "/tmp/summary.csv");
    assert_eq!(v["artifacts"]["pcap_files"], serde_json::json!(["a.pcap", "b.pcap"]));
    assert_eq!(v["artifacts"]["write_errors"], serde_json::json!(["disk full"]));
}

#[test]
fn test_netsim_serial_fallback_prevents_cross_avd_attribution() {
    let make_netsim_rec = |key: &str, serial: &str, label: &str| EmulatorNetsimSummaryRecord {
        key: key.to_string(),
        serial: serial.to_string(),
        device_label: label.to_string(),
        ambiguous: false,
        state: "CONNECTED".to_string(),
        ready_s: Some(0.1),
        connect_s: Some(0.2),
        chips: vec![],
        unknown_chip_count: 0,
        wifi_associated_s: None,
        disconnect_count: 0,
        connected_time_s: 5.0,
    };

    // Case 1: Port reuse where AVD_B has a qualified netsim record; AVD_A must NOT inherit it.
    let mut summary = SessionSummary::new();
    summary.iterations = 2;
    summary.device_names.insert("AVD_A_emulator-5554".to_string(), "AVD_A".to_string());
    summary.device_names.insert("AVD_B_emulator-5554".to_string(), "AVD_B".to_string());
    summary.netsim_summary = Some(NetsimSummarySnapshot {
        emulators: vec![make_netsim_rec("AVD_B_emulator-5554", "emulator-5554", "AVD_B")],
        ..Default::default()
    });
    let agent = build_agent_summary(AgentSummaryInput {
        summary: &summary,
        end_time: summary.start_time,
        interval_secs: 2.0,
        device_filter: None,
        env: sample_env(),
        save_outcome: &SaveOutcome::default(),
    });
    let avd_a = agent.emulators.iter().find(|e| e.key == "AVD_A_emulator-5554").unwrap();
    let avd_b = agent.emulators.iter().find(|e| e.key == "AVD_B_emulator-5554").unwrap();
    assert!(avd_a.netsim.is_none(), "AVD_A must not steal AVD_B's netsim record on port reuse");
    assert_eq!(avd_b.netsim.as_ref().unwrap().device_label, "AVD_B");

    // Case 2: Port reuse with only a bare-serial netsim record; ambiguous across 2 AVDs -> None.
    summary.netsim_summary = Some(NetsimSummarySnapshot {
        emulators: vec![make_netsim_rec("emulator-5554", "emulator-5554", "emulator-5554")],
        ..Default::default()
    });
    let agent_ambig = build_agent_summary(AgentSummaryInput {
        summary: &summary,
        end_time: summary.start_time,
        interval_secs: 2.0,
        device_filter: None,
        env: sample_env(),
        save_outcome: &SaveOutcome::default(),
    });
    assert!(agent_ambig.emulators.iter().all(|e| e.netsim.is_none()));

    // Case 3: Sole qualified emulator on a serial still attaches an unambiguous bare-serial record.
    let mut sole_summary = SessionSummary::new();
    sole_summary.iterations = 1;
    sole_summary.device_names.insert("Pixel_8_emulator-5554".to_string(), "Pixel_8".to_string());
    sole_summary.netsim_summary = Some(NetsimSummarySnapshot {
        emulators: vec![make_netsim_rec("emulator-5554", "emulator-5554", "emulator-5554")],
        ..Default::default()
    });
    let agent_sole = build_agent_summary(AgentSummaryInput {
        summary: &sole_summary,
        end_time: sole_summary.start_time,
        interval_secs: 2.0,
        device_filter: None,
        env: sample_env(),
        save_outcome: &SaveOutcome::default(),
    });
    assert_eq!(agent_sole.emulators[0].netsim.as_ref().unwrap().serial, "emulator-5554");
}

#[test]
fn test_zero_iteration_interrupt_summary() {
    let mut summary = SessionSummary::new();
    summary.iterations = 0;
    summary.exit_reason = ExitReason::Interrupted;
    let v = build_fixture_json(&summary, summary.start_time, &SaveOutcome::default(), None);
    assert_eq!(v["meta"]["iterations"], 0);
    assert_eq!(v["meta"]["exit_reason"], "interrupted");
    assert!(v["host"]["cpu_pct"].is_null());
    assert!(v["host"]["ram_total_gb"].is_null());
    assert_eq!(v["emulators"].as_array().unwrap().len(), 0);
    assert_eq!(v["warnings"].as_array().unwrap().len(), 0);
}

#[test]
fn test_agent_error_report_all_codes() {
    for (err, expected_code) in [
        (
            AgentErrorReport::from_validation_error(&CliValidationError::InvalidArgument(
                "bad".into(),
            )),
            "invalid_argument",
        ),
        (
            AgentErrorReport::from_validation_error(&CliValidationError::AdbNotFound(
                "no adb".into(),
            )),
            "adb_not_found",
        ),
        (
            AgentErrorReport::from_validation_error(&CliValidationError::OutputDirUnwritable(
                "ro".into(),
            )),
            "output_write_failed",
        ),
        (AgentErrorReport::new(AgentErrorCode::DeviceNotFound, "missing"), "device_not_found"),
        (AgentErrorReport::new(AgentErrorCode::InternalError, "boom"), "internal_error"),
    ] {
        let ev: serde_json::Value =
            serde_json::from_str(&JsonCliOutput::Error(err).to_pretty_json().unwrap()).unwrap();
        assert_eq!(ev["schema_version"], 1);
        assert_eq!(ev["status"], "error");
        assert_eq!(ev["error"]["code"], expected_code);
        assert!(!ev["error"]["message"].as_str().unwrap().is_empty());
    }
}

fn sorted_json_keys(val: &serde_json::Value) -> Vec<String> {
    let mut keys: Vec<String> = val.as_object().unwrap().keys().cloned().collect();
    keys.sort();
    keys
}

fn sorted_contract_strings(val: &serde_json::Value) -> Vec<String> {
    let mut items: Vec<String> =
        val.as_array().unwrap().iter().map(|v| v.as_str().unwrap().to_string()).collect();
    items.sort();
    items
}

#[test]
fn test_schema_contract_v1_keys_enums_and_rounding_match_fixture() {
    let contract: serde_json::Value =
        serde_json::from_str(include_str!("../../schema_contract_v1.json")).unwrap();
    assert_eq!(contract["schema_version"], AGENT_SUMMARY_SCHEMA_VERSION);

    let (summary, end, save_outcome) = rich_session_fixture();
    let v = build_fixture_json(&summary, end, &save_outcome, Some("Pixel_8"));
    assert_eq!(
        sorted_json_keys(&v),
        sorted_contract_strings(&contract["summary_required_top_level_keys"])
    );
    assert_eq!(sorted_json_keys(&v["meta"]), sorted_contract_strings(&contract["meta_keys"]));
    assert_eq!(sorted_json_keys(&v["host"]), sorted_contract_strings(&contract["host_keys"]));
    assert_eq!(
        sorted_json_keys(&v["host"]["cpu_pct"]),
        sorted_contract_strings(&contract["metric_summary_keys"])
    );
    let emu0 = &v["emulators"][0];
    assert_eq!(sorted_json_keys(emu0), sorted_contract_strings(&contract["emulator_keys"]));
    assert_eq!(
        sorted_json_keys(&emu0["host_qemu"]),
        sorted_contract_strings(&contract["emulator_host_qemu_keys"])
    );
    assert_eq!(
        sorted_json_keys(&emu0["guest"]),
        sorted_contract_strings(&contract["emulator_guest_keys"])
    );
    assert_eq!(
        sorted_json_keys(&emu0["netsim"]),
        sorted_contract_strings(&contract["emulator_netsim_keys"])
    );
    assert_eq!(
        sorted_json_keys(&emu0["netsim"]["chips"][0]),
        sorted_contract_strings(&contract["netsim_chip_keys"])
    );
    assert_eq!(sorted_json_keys(&v["netsim"]), sorted_contract_strings(&contract["netsim_keys"]));
    assert_eq!(
        sorted_json_keys(&v["netsim"]["daemons"][0]),
        sorted_contract_strings(&contract["netsim_daemon_keys"])
    );
    assert_eq!(
        sorted_json_keys(&v["netsim"]["pcap"]),
        sorted_contract_strings(&contract["netsim_pcap_keys"])
    );
    assert_eq!(
        sorted_json_keys(&v["netsim"]["pcap"]["files"][0]),
        sorted_contract_strings(&contract["netsim_pcap_file_keys"])
    );
    assert_eq!(
        sorted_json_keys(&v["artifacts"]),
        sorted_contract_strings(&contract["artifacts_keys"])
    );
    assert_eq!(v["status"], contract["status_values"]["ok"]);
    assert_eq!(v["meta"]["tool"], contract["meta_tool"]);
    assert!(
        sorted_contract_strings(&contract["meta_implementations"])
            .contains(&v["meta"]["implementation"].as_str().unwrap().to_string())
    );
    {
        use clap::Parser;
        assert_eq!(
            i64::from(EXIT_CODE_OK),
            contract["exit_codes"]["normal_or_interrupted"].as_i64().unwrap(),
        );
        assert_eq!(
            i64::from(EXIT_CODE_ERROR),
            contract["exit_codes"]["error_or_missing_device_or_write_error_or_internal_error"]
                .as_i64()
                .unwrap(),
        );
        let conflict_err = crate::cli::Args::try_parse_from(["erm", "--once", "--duration", "5"])
            .expect_err("mutually exclusive flags must fail clap parsing");
        assert_eq!(
            i64::from(conflict_err.exit_code()),
            contract["exit_codes"]["cli_syntax_or_flag_conflict"].as_i64().unwrap(),
        );
    }
    let warn0 = &v["warnings"][0];
    assert_eq!(sorted_json_keys(warn0), sorted_contract_strings(&contract["warning_keys"]));

    let err_v: serde_json::Value = serde_json::from_str(
        &JsonCliOutput::Error(AgentErrorReport::new(AgentErrorCode::InternalError, "boom"))
            .to_pretty_json()
            .unwrap(),
    )
    .unwrap();
    assert_eq!(err_v["status"], contract["status_values"]["error"]);
    assert_eq!(
        sorted_json_keys(&err_v),
        sorted_contract_strings(&contract["error_required_top_level_keys"])
    );
    assert_eq!(
        sorted_json_keys(&err_v["error"]),
        sorted_contract_strings(&contract["error_object_keys"])
    );

    // Verify serialized enum variants match canonical contract lists.
    let mut exit_reasons: Vec<String> =
        [ExitReason::OnceCompleted, ExitReason::DurationElapsed, ExitReason::Interrupted]
            .iter()
            .map(|r| serde_json::to_value(r).unwrap().as_str().unwrap().to_string())
            .collect();
    exit_reasons.sort();
    assert_eq!(exit_reasons, sorted_contract_strings(&contract["enums"]["exit_reason"]));

    let mut daemon_statuses: Vec<String> =
        [DaemonStatus::Running, DaemonStatus::Orphaned, DaemonStatus::Exited]
            .iter()
            .map(|s| serde_json::to_value(s).unwrap().as_str().unwrap().to_string())
            .collect();
    daemon_statuses.sort();
    assert_eq!(daemon_statuses, sorted_contract_strings(&contract["enums"]["daemon_status"]));

    let mut error_codes: Vec<String> = [
        AgentErrorCode::InvalidArgument,
        AgentErrorCode::AdbNotFound,
        AgentErrorCode::DeviceNotFound,
        AgentErrorCode::OutputWriteFailed,
        AgentErrorCode::InternalError,
    ]
    .iter()
    .map(|c| serde_json::to_value(c).unwrap().as_str().unwrap().to_string())
    .collect();
    error_codes.sort();
    assert_eq!(error_codes, sorted_contract_strings(&contract["enums"]["error_code"]));

    let mut warning_codes: Vec<String> = [
        AgentWarningCode::HighHostCpu,
        AgentWarningCode::HighHostRam,
        AgentWarningCode::HighGuestCpu,
        AgentWarningCode::HighGuestRam,
        AgentWarningCode::HighDiskUsage,
        AgentWarningCode::BootIncomplete,
        AgentWarningCode::HostSampleTimeout,
        AgentWarningCode::GuestShellTimeout,
        AgentWarningCode::NetsimDaemonOrphaned,
        AgentWarningCode::NetsimDaemonRestarted,
        AgentWarningCode::NetsimStaleIni,
        AgentWarningCode::UnmappedQemuProcesses,
        AgentWarningCode::LogcatErrorsDetected,
    ]
    .iter()
    .map(|c| serde_json::to_value(c).unwrap().as_str().unwrap().to_string())
    .collect();
    warning_codes.sort();
    assert_eq!(warning_codes, sorted_contract_strings(&contract["enums"]["warning_code"]));

    let mut warning_severities: Vec<String> =
        [AgentWarningSeverity::Info, AgentWarningSeverity::Warning, AgentWarningSeverity::Critical]
            .iter()
            .map(|s| serde_json::to_value(s).unwrap().as_str().unwrap().to_string())
            .collect();
    warning_severities.sort();
    assert_eq!(warning_severities, sorted_contract_strings(&contract["enums"]["warning_severity"]));

    // Verify canonical warning thresholds match the shared contract fixture.
    let thresholds = &contract["warning_thresholds"];
    assert_eq!(HOST_CPU_WARN_PCT, thresholds["host_cpu_warn_pct"].as_f64().unwrap());
    assert_eq!(HOST_CPU_CRIT_PCT, thresholds["host_cpu_crit_pct"].as_f64().unwrap());
    assert_eq!(HOST_RAM_WARN_PCT, thresholds["host_ram_warn_pct"].as_f64().unwrap());
    assert_eq!(HOST_RAM_CRIT_PCT, thresholds["host_ram_crit_pct"].as_f64().unwrap());
    assert_eq!(GUEST_CPU_WARN_PCT, thresholds["guest_cpu_warn_pct"].as_f64().unwrap());
    assert_eq!(GUEST_RAM_WARN_PCT, thresholds["guest_ram_warn_pct"].as_f64().unwrap());
    assert_eq!(GUEST_DISK_WARN_PCT, thresholds["guest_disk_warn_pct"].as_f64().unwrap());
    assert_eq!(GUEST_DISK_CRIT_PCT, thresholds["guest_disk_crit_pct"].as_f64().unwrap());

    // Verify canonical rounding rules, midpoint vectors, NaN/Inf rejection, and +0.0 normalization.
    assert_eq!(contract["rounding_rules"]["mode"], "half_away_from_zero");
    assert_eq!(contract["rounding_rules"]["normalize_neg_zero"], true);
    assert_eq!(contract["rounding_rules"]["allow_nan_or_inf"], false);
    let decimals = contract["rounding_rules"]["decimals"].as_u64().unwrap() as u32;
    assert_eq!(round_half_away_from_zero(f64::NAN, decimals), None);
    assert_eq!(round_half_away_from_zero(f64::INFINITY, decimals), None);
    assert_eq!(round_half_away_from_zero(f64::NEG_INFINITY, decimals), None);
    for ex in contract["rounding_rules"]["examples"].as_array().unwrap() {
        let input = ex["input"].as_f64().unwrap();
        let expected = ex["expected"].as_f64().unwrap();
        let actual = round_half_away_from_zero(input, decimals).unwrap();
        assert_eq!(actual, expected, "rounding mismatch for input {input}");
        if expected == 0.0 {
            assert!(actual.is_sign_positive(), "expected +0.0 for input {input}");
        }
    }
}

#[test]
fn test_boot_incomplete_warning_requires_all_three_latches() {
    for (label, known, observed_booting, completed, expect_warn) in [
        ("active_boot", true, true, false, true),
        ("unknown_boot_state", false, true, false, false),
        ("never_observed_booting", true, false, false, false),
        ("already_booted", true, true, true, false),
    ] {
        let mut summary = SessionSummary::new();
        summary.iterations = 1;
        summary.device_names.insert("Pixel_8_emulator-5554".to_string(), "Pixel_8".to_string());
        summary.device_metadata.insert(
            "Pixel_8_emulator-5554".to_string(),
            DeviceSummaryMeta {
                serial: "emulator-5554".to_string(),
                avd_name: Some("Pixel_8".to_string()),
                boot_state_known: known,
                boot_observed_booting: observed_booting,
                boot_completed: completed,
                ..Default::default()
            },
        );
        let agent = build_agent_summary(AgentSummaryInput {
            summary: &summary,
            end_time: summary.start_time,
            interval_secs: 2.0,
            device_filter: None,
            env: sample_env(),
            save_outcome: &SaveOutcome::default(),
        });
        let has_warn = agent.warnings.iter().any(|w| w.code == AgentWarningCode::BootIncomplete);
        assert_eq!(has_warn, expect_warn, "boot_incomplete mismatch for case '{label}'");
    }
}
