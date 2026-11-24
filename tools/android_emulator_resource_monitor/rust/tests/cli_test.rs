use super::*;
use clap::Parser;

#[test]
fn test_clap_parsing_and_once_duration_conflict() {
    let parsed = Args::try_parse_from([
        "rust",
        "--duration",
        "10.5",
        "--device",
        "Pixel_8",
        "--adb-path",
        "/sdk/adb",
        "--out-dir",
        "/tmp/out",
    ])
    .unwrap();
    assert_eq!(parsed.duration, Some(10.5));
    assert_eq!(parsed.device.as_deref(), Some("Pixel_8"));
    assert_eq!(parsed.adb_path.as_deref(), Some(Path::new("/sdk/adb")));
    assert_eq!(parsed.out_dir.as_deref(), Some(Path::new("/tmp/out")));

    // --once and --duration are mutually exclusive (clap exits with code 2).
    let conflict = Args::try_parse_from(["rust", "--once", "--duration", "5"]);
    assert!(conflict.is_err());

    let defaults = Args::try_parse_from(["rust"]).unwrap();
    assert!(!defaults.once);
    assert!(defaults.out_dir.is_none());
    assert!(defaults.adb_path.is_none());
    assert!(defaults.device.is_none());
    assert!(defaults.duration.is_none());
}

#[test]
fn test_validate_duration_rejects_invalid_and_overflow_values() {
    for bad in [0.0, -0.0, -1.0, f64::NAN, f64::INFINITY, f64::NEG_INFINITY, 1e18, 1e300] {
        let err = validate_duration(bad).unwrap_err();
        assert!(
            matches!(err, CliValidationError::InvalidArgument(_)),
            "expected InvalidArgument for {bad}, got {err:?}"
        );
        let msg = err.to_string();
        assert!(
            msg.contains("--duration") && msg.contains(&format!("'{bad}'")) && msg.contains("> 0"),
            "unexpected --duration error message: {msg}"
        );
    }
    let ok = validate_duration(0.25).unwrap();
    assert_eq!(ok, Duration::from_millis(250));
    assert_eq!(validate_duration(120.0).unwrap(), Duration::from_secs(120));
}

#[test]
fn test_device_target_parsing_and_identity_matching() {
    let empty_err = DeviceTarget::parse("").unwrap_err();
    assert!(matches!(empty_err, CliValidationError::InvalidArgument(_)));
    let empty_msg = empty_err.to_string();
    assert!(
        empty_msg.contains("--device")
            && empty_msg.contains("''")
            && empty_msg.contains("emulator-5554"),
        "unexpected empty --device message: {empty_msg}"
    );
    let ws_err = DeviceTarget::parse("   \t").unwrap_err();
    assert!(matches!(ws_err, CliValidationError::InvalidArgument(_)));
    assert!(ws_err.to_string().contains("'   \t'"));

    let by_serial = DeviceTarget::parse(" emulator-5554 ").unwrap();
    assert_eq!(by_serial.as_str(), "emulator-5554");
    assert!(by_serial.matches_serial("emulator-5554"));
    assert!(!by_serial.matches_serial("emulator-5556"));
    assert!(by_serial.matches_identity("emulator-5554", None, None));

    let by_avd = DeviceTarget::parse("Pixel_8").unwrap();
    assert!(!by_avd.matches_serial("emulator-5554"));
    assert!(by_avd.matches_identity("emulator-5554", Some("Pixel_8"), Some("Pixel 8")));
    assert!(!by_avd.matches_identity("emulator-5554", Some("Pixel_9"), Some("Pixel 9")));

    let by_display = DeviceTarget::parse("Pixel 8").unwrap();
    assert!(by_display.matches_identity("emulator-5554", Some("Pixel_8"), Some("Pixel 8")));

    let by_unicode_display = DeviceTarget::parse("Pixel 8 — 日本語 🚀").unwrap();
    assert_eq!(by_unicode_display.as_str(), "Pixel 8 — 日本語 🚀");
    assert!(by_unicode_display.matches_identity(
        "emulator-5554",
        Some("Pixel_8"),
        Some("Pixel 8 — 日本語 🚀"),
    ));
    assert!(!by_unicode_display.matches_identity(
        "emulator-5554",
        Some("Pixel_8"),
        Some("Pixel 8")
    ));
}

#[test]
fn test_expand_tilde_and_resolve_output_dir() {
    let home = Path::new("/home/tester");
    assert_eq!(expand_tilde_path(Path::new("~"), Some(home)), PathBuf::from("/home/tester"));
    assert_eq!(
        expand_tilde_path(Path::new("~/logs/run"), Some(home)),
        PathBuf::from("/home/tester/logs/run")
    );
    assert_eq!(
        expand_tilde_path(Path::new("~\\logs\\run"), Some(home)),
        PathBuf::from("/home/tester/logs\\run")
    );
    assert_eq!(expand_tilde_path(Path::new("~/"), Some(home)), PathBuf::from("/home/tester"));
    assert_eq!(expand_tilde_path(Path::new("~///"), Some(home)), PathBuf::from("/home/tester"));
    assert_eq!(
        expand_tilde_path(Path::new("~//logs/run"), Some(home)),
        PathBuf::from("/home/tester/logs/run")
    );
    assert_eq!(
        expand_tilde_path(Path::new(r"~\\logs"), Some(home)),
        PathBuf::from("/home/tester/logs")
    );
    assert_eq!(
        expand_tilde_path(Path::new(r"~/\logs"), Some(home)),
        PathBuf::from("/home/tester/logs")
    );
    assert_eq!(expand_tilde_path(Path::new("/abs/dir"), Some(home)), PathBuf::from("/abs/dir"));

    assert_eq!(resolve_output_dir(None, Some(home)), PathBuf::from("."));
    assert_eq!(resolve_output_dir(Some(Path::new("")), Some(home)), PathBuf::from("."));
    assert_eq!(resolve_output_dir(Some(Path::new("   \t")), Some(home)), PathBuf::from("."));
    assert_eq!(
        resolve_output_dir(Some(Path::new("~/out")), Some(home)),
        PathBuf::from("/home/tester/out")
    );
}

#[test]
fn test_resolve_adb_path_for_os_unix_and_windows_seams() {
    let unix_cwd = Path::new("/work/project");
    let unix_home = Path::new("/home/dev");

    let empty_adb_err =
        resolve_adb_path_for_os(Path::new(""), unix_cwd, Some(unix_home), false).unwrap_err();
    assert!(matches!(empty_adb_err, CliValidationError::InvalidArgument(_)));
    let empty_adb_msg = empty_adb_err.to_string();
    assert!(
        empty_adb_msg.contains("--adb-path")
            && empty_adb_msg.contains("''")
            && empty_adb_msg.contains("omit --adb-path"),
        "unexpected empty --adb-path message: {empty_adb_msg}"
    );
    let ws_adb_err =
        resolve_adb_path_for_os(Path::new("   "), unix_cwd, Some(unix_home), false).unwrap_err();
    assert!(matches!(ws_adb_err, CliValidationError::InvalidArgument(_)));
    assert!(ws_adb_err.to_string().contains("'   '"));

    // Bare relative filename resolves against cwd with a separator (bypasses $PATH).
    let rel_unix =
        resolve_adb_path_for_os(Path::new("adb"), unix_cwd, Some(unix_home), false).unwrap();
    assert_eq!(rel_unix, PathBuf::from("/work/project/adb"));
    let tilde_unix = resolve_adb_path_for_os(
        Path::new("~/Sdk/platform-tools/adb"),
        unix_cwd,
        Some(unix_home),
        false,
    )
    .unwrap();
    assert_eq!(tilde_unix, PathBuf::from("/home/dev/Sdk/platform-tools/adb"));
    let tilde_unicode =
        resolve_adb_path_for_os(Path::new("~/täst_中文_🚀/adb"), unix_cwd, Some(unix_home), false)
            .unwrap();
    assert_eq!(tilde_unicode, PathBuf::from("/home/dev/täst_中文_🚀/adb"));

    // Simulated Windows paths on Linux/macOS preserve drive letters, spaces, Unicode, and no \\?\ prefix.
    let win_cwd = Path::new(r"C:\Users\dev\work");
    let win_home = Path::new(r"C:\Users\dev");
    let win_abs = resolve_adb_path_for_os(
        Path::new(r"C:\Program Files\Android\Sdk\platform-tools\adb.exe"),
        win_cwd,
        Some(win_home),
        true,
    )
    .unwrap();
    assert_eq!(win_abs, PathBuf::from(r"C:\Program Files\Android\Sdk\platform-tools\adb.exe"));
    assert!(!win_abs.to_string_lossy().starts_with(r"\\?\"));
    let win_unicode = resolve_adb_path_for_os(
        Path::new(r"C:\Users\José\Sdk\platform-tools\adb.exe"),
        win_cwd,
        Some(win_home),
        true,
    )
    .unwrap();
    assert_eq!(win_unicode, PathBuf::from(r"C:\Users\José\Sdk\platform-tools\adb.exe"));

    let win_rel =
        resolve_adb_path_for_os(Path::new("adb.exe"), win_cwd, Some(win_home), true).unwrap();
    assert_eq!(win_rel, PathBuf::from(r"C:\Users\dev\work\adb.exe"));

    let win_rooted =
        resolve_adb_path_for_os(Path::new(r"\Android\Sdk\adb.exe"), win_cwd, Some(win_home), true)
            .unwrap();
    assert_eq!(win_rooted, PathBuf::from(r"\Android\Sdk\adb.exe"));

    // Drive-relative Windows paths must pass through without prepending cwd\.
    let win_drive_rel = resolve_adb_path_for_os(
        Path::new(r"C:platform-tools\adb.exe"),
        win_cwd,
        Some(win_home),
        true,
    )
    .unwrap();
    assert_eq!(win_drive_rel, PathBuf::from(r"C:platform-tools\adb.exe"));
    let win_other_drive =
        resolve_adb_path_for_os(Path::new(r"D:adb.exe"), win_cwd, Some(win_home), true).unwrap();
    assert_eq!(win_other_drive, PathBuf::from(r"D:adb.exe"));
}

#[cfg(unix)]
#[test]
fn test_validate_adb_binary_accepts_exec_symlink_and_non_utf8_paths() {
    use std::os::unix::fs::PermissionsExt;

    let tmp = tempfile::tempdir().unwrap();
    let exec_adb = tmp.path().join("adb");
    std::fs::write(&exec_adb, "#!/bin/sh\necho Android Debug Bridge\n").unwrap();
    std::fs::set_permissions(&exec_adb, std::fs::Permissions::from_mode(0o755)).unwrap();

    let non_exec = tmp.path().join("adb_noexec");
    std::fs::write(&non_exec, "#!/bin/sh\n").unwrap();
    std::fs::set_permissions(&non_exec, std::fs::Permissions::from_mode(0o644)).unwrap();

    let symlink_adb = tmp.path().join("adb_link");
    std::os::unix::fs::symlink(&exec_adb, &symlink_adb).unwrap();

    assert_eq!(validate_adb_binary(&exec_adb).unwrap().as_path(), exec_adb.as_path());
    assert_eq!(validate_adb_binary(&symlink_adb).unwrap().as_path(), symlink_adb.as_path());

    let unicode_dir = tmp.path().join("täst_中文_🚀");
    std::fs::create_dir_all(&unicode_dir).unwrap();
    let unicode_adb = unicode_dir.join("adb");
    std::fs::write(&unicode_adb, "#!/bin/sh\n").unwrap();
    std::fs::set_permissions(&unicode_adb, std::fs::Permissions::from_mode(0o755)).unwrap();
    assert_eq!(validate_adb_binary(&unicode_adb).unwrap().as_path(), unicode_adb.as_path());

    // Non-UTF-8 Unix path preserved end-to-end (macOS APFS rejects non-UTF-8 filenames with EILSEQ).
    #[cfg(not(target_os = "macos"))]
    {
        use std::os::unix::ffi::OsStrExt;
        let non_utf8_name = std::ffi::OsStr::from_bytes(b"adb_\xff_bin");
        let non_utf8_adb = tmp.path().join(non_utf8_name);
        std::fs::write(&non_utf8_adb, "#!/bin/sh\n").unwrap();
        std::fs::set_permissions(&non_utf8_adb, std::fs::Permissions::from_mode(0o755)).unwrap();
        assert_eq!(validate_adb_binary(&non_utf8_adb).unwrap().as_path(), non_utf8_adb.as_path());
    }
    let non_exec_err = validate_adb_binary(&non_exec).unwrap_err();
    assert!(matches!(non_exec_err, CliValidationError::AdbNotFound(_)));
    let non_exec_msg = non_exec_err.to_string();
    assert!(
        non_exec_msg.contains(&non_exec.display().to_string())
            && non_exec_msg.contains("not executable")
            && non_exec_msg.contains("PATH/ANDROID_HOME"),
        "unexpected non-executable --adb-path message: {non_exec_msg}"
    );
    let dir_err = validate_adb_binary(tmp.path()).unwrap_err();
    assert!(matches!(dir_err, CliValidationError::AdbNotFound(_)));
    assert!(
        dir_err.to_string().contains("not a regular file")
            && dir_err.to_string().contains("omit --adb-path")
    );
    let missing_path = tmp.path().join("missing");
    let missing_err = validate_adb_binary(&missing_path).unwrap_err();
    assert!(matches!(missing_err, CliValidationError::AdbNotFound(_)));
    assert!(
        missing_err.to_string().contains(&missing_path.display().to_string())
            && missing_err.to_string().contains("omit --adb-path")
    );
}

#[cfg(unix)]
#[test]
fn test_validate_cli_args_preflight_order_and_missing_adb_rules() {
    let tmp = tempfile::tempdir().unwrap();
    let missing_discover = || None;

    // Missing auto-discovered adb fails pre-flight when --device is set,
    // but host-only runs without --device still pass.
    let out_dir = tmp.path().join("ok_out");
    let host_only = Args { out_dir: Some(out_dir), ..Args::default() };
    let cfg = validate_cli_args_with(&host_only, tmp.path(), None, false, &missing_discover)
        .expect("host-only run without adb should succeed");
    assert!(cfg.adb_path.is_none());

    let scoped_missing_adb =
        Args { device: Some("Pixel_8".to_string()), no_summary: true, ..Args::default() };
    assert!(matches!(
        validate_cli_args_with(&scoped_missing_adb, tmp.path(), None, false, &missing_discover),
        Err(CliValidationError::AdbNotFound(_))
    ));

    // Pure arg validation runs BEFORE output directory creation (no side-effect dir created).
    let never_created = tmp.path().join("should_not_exist");
    let bad_dur =
        Args { duration: Some(-5.0), out_dir: Some(never_created.clone()), ..Args::default() };
    assert!(matches!(
        validate_cli_args_with(&bad_dur, tmp.path(), None, false, &missing_discover),
        Err(CliValidationError::InvalidArgument(_))
    ));
    assert!(!never_created.exists(), "failed arg validation must not create --out-dir");
}

#[cfg(unix)]
#[test]
fn test_validate_cli_args_output_write_plan_and_pcap_probing() {
    use std::os::unix::fs::PermissionsExt;

    let tmp = tempfile::tempdir().unwrap();
    let missing_discover = || None;

    // Existing regular file as --out-dir fails when artifacts will be written,
    // but --no-summary (writes_target_dir == false) skips writability probing.
    let regular_file = tmp.path().join("not_a_dir");
    std::fs::write(&regular_file, "x").unwrap();
    let wants_txt = Args { out_dir: Some(regular_file.clone()), ..Args::default() };
    let not_dir_err =
        validate_cli_args_with(&wants_txt, tmp.path(), None, false, &missing_discover).unwrap_err();
    assert!(matches!(not_dir_err, CliValidationError::OutputDirUnwritable(_)));
    let not_dir_msg = not_dir_err.to_string();
    assert!(
        not_dir_msg.contains(&regular_file.display().to_string())
            && not_dir_msg.contains("not a directory")
            && not_dir_msg.contains("--no-summary"),
        "unexpected OutputDirUnwritable message: {not_dir_msg}"
    );
    let no_files =
        Args { out_dir: Some(regular_file.clone()), no_summary: true, ..Args::default() };
    let cfg_no_files =
        validate_cli_args_with(&no_files, tmp.path(), None, false, &missing_discover)
            .expect("--no-summary without csv/pcap must skip writability check");
    assert!(!cfg_no_files.output_plan.writes_target_dir());
    assert_eq!(cfg_no_files.output_plan.pcap, PcapOutputTarget::Disabled);
    assert!(cfg_no_files.output_plan.custom_pcap_dir().is_none());

    // Custom --netsim-pcap dir (including non-ASCII UTF-8 paths) resolves via CustomDir and probes directly.
    let unicode_plan_args = Args {
        out_dir: Some(PathBuf::from("~/täst_中文_🚀")),
        netsim_pcap: Some("~/täst_中文_🚀/pcaps".to_string()),
        ..Args::default()
    };
    let home_dir = tmp.path().join("fake_home");
    let unicode_plan = OutputWritePlan::from_args(&unicode_plan_args, Some(&home_dir));
    assert_eq!(unicode_plan.target_dir, home_dir.join("täst_中文_🚀"));
    assert_eq!(unicode_plan.pcap, PcapOutputTarget::CustomDir(home_dir.join("täst_中文_🚀/pcaps")));

    let custom_pcap = Args {
        out_dir: Some(regular_file),
        no_summary: true,
        netsim_pcap: Some("~/pcaps".to_string()),
        ..Args::default()
    };
    let cfg_pcap =
        validate_cli_args_with(&custom_pcap, tmp.path(), Some(&home_dir), false, &missing_discover)
            .expect("custom --netsim-pcap with --no-summary should probe custom dir only");
    assert!(!cfg_pcap.output_plan.writes_target_dir());
    assert_eq!(cfg_pcap.output_plan.pcap, PcapOutputTarget::CustomDir(home_dir.join("pcaps")));
    assert_eq!(cfg_pcap.output_plan.custom_pcap_dir(), Some(home_dir.join("pcaps").as_path()));

    // Bare --netsim-pcap writes into target_dir.
    let bare_pcap_args =
        Args { no_summary: true, netsim_pcap: Some(String::new()), ..Args::default() };
    let bare_plan = OutputWritePlan::from_args(&bare_pcap_args, None);
    assert_eq!(bare_plan.pcap, PcapOutputTarget::InTargetDir);
    assert!(bare_plan.writes_target_dir());
    assert_eq!(bare_plan.netsim_pcap_arg().as_deref(), Some(""));

    // Read-only cwd fails pre-flight when --csv is requested even if --out-dir is omitted.
    let ro_dir = tmp.path().join("readonly");
    std::fs::create_dir_all(&ro_dir).unwrap();
    std::fs::set_permissions(&ro_dir, std::fs::Permissions::from_mode(0o555)).unwrap();
    let csv_in_ro =
        Args { csv: true, no_summary: true, out_dir: Some(ro_dir.clone()), ..Args::default() };
    let ro_res = validate_cli_args_with(&csv_in_ro, &ro_dir, None, false, &missing_discover);
    std::fs::set_permissions(&ro_dir, std::fs::Permissions::from_mode(0o755)).unwrap();
    // Root bypasses 0555 mode bits, so only assert failure for non-root test runs.
    if crate::guest::effective_uid() != Some(0) {
        let ro_err = ro_res.unwrap_err();
        assert!(matches!(ro_err, CliValidationError::OutputDirUnwritable(_)));
        let ro_msg = ro_err.to_string();
        assert!(
            ro_msg.contains(&ro_dir.display().to_string())
                && ro_msg.contains("not writable")
                && ro_msg.contains("--out-dir"),
            "unexpected read-only OutputDirUnwritable message: {ro_msg}"
        );
    }
}

#[test]
fn test_output_format_parsing_and_quiet_cwd_write_plan() {
    let parsed_default = Args::try_parse_from(["rust"]).unwrap();
    assert_eq!(parsed_default.format, OutputFormat::Text);
    let plan_default = OutputWritePlan::from_args(&parsed_default, None);
    assert!(plan_default.save_txt);
    assert!(!plan_default.save_csv);
    assert_eq!(plan_default.pcap, PcapOutputTarget::Disabled);

    let parsed_json = Args::try_parse_from(["rust", "--once", "-f", "json"]).unwrap();
    assert_eq!(parsed_json.format, OutputFormat::Json);
    let plan_json_quiet = OutputWritePlan::from_args(&parsed_json, None);
    assert!(!plan_json_quiet.save_txt, "JSON mode without --out-dir must keep cwd quiet");
    assert!(!plan_json_quiet.writes_target_dir());
    assert!(plan_json_quiet.custom_pcap_dir().is_none());

    let parsed_json_out =
        Args::try_parse_from(["rust", "--format", "json", "-o", "/tmp/out"]).unwrap();
    let plan_json_out = OutputWritePlan::from_args(&parsed_json_out, None);
    assert!(plan_json_out.save_txt, "explicit --out-dir enables txt saving under JSON");

    // Non-ASCII UTF-8 -o path enables save_txt and expands `~/` consistently.
    let home = Path::new("/home/dev");
    let parsed_unicode_out =
        Args::try_parse_from(["rust", "--format", "json", "-o", "~/täst_中文_🚀/out"]).unwrap();
    let plan_unicode = OutputWritePlan::from_args(&parsed_unicode_out, Some(home));
    assert!(plan_unicode.save_txt);
    assert_eq!(plan_unicode.target_dir, home.join("täst_中文_🚀/out"));

    // Non-UTF-8 Unix path must be treated as a non-empty explicit --out-dir under JSON.
    #[cfg(unix)]
    {
        use std::os::unix::ffi::OsStrExt;
        let raw_os = PathBuf::from(std::ffi::OsStr::from_bytes(b"out_\xff_dir"));
        let non_utf8_args =
            Args { format: OutputFormat::Json, out_dir: Some(raw_os.clone()), ..Args::default() };
        let plan_non_utf8 = OutputWritePlan::from_args(&non_utf8_args, Some(home));
        assert!(plan_non_utf8.save_txt);
        assert_eq!(plan_non_utf8.target_dir, raw_os);
    }

    // Whitespace-only --out-dir (and programmatically empty PathBuf) under JSON must preserve
    // quiet-cwd semantics; clap itself rejects `--out-dir ""` at parse time.
    assert!(Args::try_parse_from(["rust", "--format", "json", "--out-dir", ""]).is_err());
    let parsed_ws = Args::try_parse_from(["rust", "--format", "json", "--out-dir", "   "]).unwrap();
    let plan_ws = OutputWritePlan::from_args(&parsed_ws, None);
    assert!(!plan_ws.save_txt, "whitespace --out-dir must not enable save_txt under JSON");
    assert!(!plan_ws.writes_target_dir());
    let empty_args =
        Args { format: OutputFormat::Json, out_dir: Some(PathBuf::from("")), ..Args::default() };
    let plan_empty = OutputWritePlan::from_args(&empty_args, None);
    assert!(!plan_empty.save_txt, "empty --out-dir must not enable save_txt under JSON");
    assert!(!plan_empty.writes_target_dir());

    let parsed_json_out_nosum = Args::try_parse_from([
        "rust",
        "--format",
        "json",
        "-o",
        "/tmp/out",
        "--no-summary",
        "--csv",
    ])
    .unwrap();
    let plan_nosum = OutputWritePlan::from_args(&parsed_json_out_nosum, None);
    assert!(!plan_nosum.save_txt);
    assert!(plan_nosum.save_csv);

    // Invalid format value is rejected by clap (exit code 2).
    assert!(Args::try_parse_from(["rust", "--format", "yaml"]).is_err());
}
