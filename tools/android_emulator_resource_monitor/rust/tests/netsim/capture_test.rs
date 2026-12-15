use super::*;

#[test]
fn test_parse_pipe_and_whitespace_capture_rows() {
    let pipe = " 4 | Pixel 8 Pro | BLUETOOTH_LOW_ENERGY | ON | 12:00:00 | 15 | 1024 ";
    let row = parse_pipe_capture_row(pipe).unwrap();
    assert_eq!(row.id, 4);
    assert_eq!(row.device_name, "Pixel 8 Pro");
    assert_eq!(row.chip_kind, "BT");
    assert_eq!(row.state, "on");
    assert_eq!(row.records, 15);
    assert_eq!(row.size_bytes, 1024);

    let ws = "7 Pixel 8 Pro WIFI off 12:00:01 0 512";
    let ws_row = parse_whitespace_capture_row(ws).unwrap();
    assert_eq!(ws_row.id, 7);
    assert_eq!(ws_row.device_name, "Pixel 8 Pro");
    assert_eq!(ws_row.adb_serial, None);
    assert_eq!(ws_row.chip_kind, "WIFI");
    assert_eq!(ws_row.state, "off");
    assert_eq!(ws_row.size_bytes, 512);
}

#[test]
fn test_parse_capture_rows_strips_adb_serial_suffix() {
    let pipe = " 4 | Pixel 8 Pro (emulator-5554) | BLUETOOTH | off | 12:00:00 | 0 | 0 |";
    let row = parse_pipe_capture_row(pipe).unwrap();
    assert_eq!(row.device_name, "Pixel 8 Pro");
    assert_eq!(row.adb_serial.as_deref(), Some("emulator-5554"));

    let nested = " 5 | Pixel 8 (API 35) (127.0.0.1:6520) | WIFI | on | 12:00:01 | 2 | 128 |";
    let nested_row = parse_pipe_capture_row(nested).unwrap();
    assert_eq!(nested_row.device_name, "Pixel 8 (API 35)");
    assert_eq!(nested_row.adb_serial.as_deref(), Some("127.0.0.1:6520"));

    // Non-serial parenthesized AVD names (including aspect ratios) stay intact.
    let no_serial = " 6 | Pixel 8 (API 35) | WIFI | off | 12:00:02 | 0 | 0 |";
    let no_serial_row = parse_pipe_capture_row(no_serial).unwrap();
    assert_eq!(no_serial_row.device_name, "Pixel 8 (API 35)");
    assert_eq!(no_serial_row.adb_serial, None);

    let ratio = " 8 | Pixel Tablet (16:10) | WIFI | off | 12:00:02 | 0 | 0 |";
    let ratio_row = parse_pipe_capture_row(ratio).unwrap();
    assert_eq!(ratio_row.device_name, "Pixel Tablet (16:10)");
    assert_eq!(ratio_row.adb_serial, None);

    let ws = "7 Pixel 8 Pro (emulator-5556) WIFI off 12:00:03 0 512";
    let ws_row = parse_whitespace_capture_row(ws).unwrap();
    assert_eq!(ws_row.device_name, "Pixel 8 Pro");
    assert_eq!(ws_row.adb_serial.as_deref(), Some("emulator-5556"));
}

#[test]
fn test_simulate_capture_filter_matches_adb_serial() {
    let rows = parse_netsim_capture_list(
        "ID | Device Name | Chip Kind | State | Timestamp | Records | Bytes |\n\
         1 | Pixel_8 (emulator-5554) | WIFI | off | 12:00:00 | 0 | 0 |\n\
         2 | Pixel_8 (emulator-5556) | WIFI | off | 12:00:00 | 0 | 0 |\n",
    )
    .unwrap();
    let matched = simulate_netsim_capture_filter(&rows, &["emulator-5556".to_string()]);
    assert_eq!(matched.len(), 1);
    assert_eq!(matched[0].id, 2);
}

#[test]
fn test_select_safe_patterns_disambiguate_same_name_emulators_via_adb_serial() {
    let rows = parse_netsim_capture_list(
        "ID | Device Name | Chip Kind | State | Timestamp | Records | Bytes |\n\
         5 | Pixel_8 (emulator-5554) | WIFI | on  | 12:00:00 | 0 | 0 |\n\
         6 | Pixel_8 (emulator-5556) | WIFI | on  | 12:00:00 | 0 | 0 |\n",
    )
    .unwrap();
    // Chip id "5" is a substring of "emulator-5556"; appending adb_serial
    // disambiguates the target row for both enable and disable selectors.
    let enable_pats = select_safe_capture_patterns(&rows, "Pixel_8", Some(&rows[0])).unwrap();
    assert_eq!(enable_pats, vec!["5", "Pixel_8", "WIFI", "emulator-5554"]);
    assert_eq!(simulate_netsim_capture_filter(&rows, &enable_pats).len(), 1);

    let disable_pats =
        select_safe_disable_patterns(&rows, "Pixel_8", &rows[0], &HashSet::from([5])).unwrap();
    assert_eq!(disable_pats, vec!["5", "Pixel_8", "WIFI", "emulator-5554"]);
    assert_eq!(simulate_netsim_capture_filter(&rows, &disable_pats).len(), 1);
}
