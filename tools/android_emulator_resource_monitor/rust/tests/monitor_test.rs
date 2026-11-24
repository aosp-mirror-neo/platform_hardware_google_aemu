use super::*;
use crate::host::{EmulatorProcess, HostStats};
use crate::provider::GuestStats;
use crate::test_support::{
    RecordingGuestProvider, ScriptedGuestProvider, ScriptedHostProvider, scripted_emulator,
    scripted_guest_stats,
};
use crate::ui::GuestUiStats;
use crate::{cli, guest, netsim, provider, summary, ui};
use std::collections::{BTreeMap, HashMap};
use std::path::PathBuf;
use std::sync::{Arc, Mutex};
use std::time::Duration;
#[test]
fn test_calculate_sleep_duration() {
    assert_eq!(calculate_sleep_duration(2.0, 0.5), 1.5);
    assert_eq!(calculate_sleep_duration(2.0, 2.5), 0.1);
    assert_eq!(calculate_sleep_duration(2.0, 5.0), 0.1);
}

struct MockHostProvider;
impl provider::HostProvider for MockHostProvider {
    fn get_cpu_cores(&self) -> usize {
        4
    }
    fn get_host_stats(&mut self, _: f64) -> HostStats {
        HostStats {
            cpu_usage: 10.0,
            ram_used_gb: 1.0,
            ram_total_gb: 4.0,
            ram_percent: 25.0,
            swap_used_gb: 0.0,
            swap_total_gb: 0.0,
            swap_percent: 0.0,
            disk_read_mbs: 0.0,
            disk_write_mbs: 0.0,
            emulators: vec![],
            netsim_cpu: 0.0,
            netsim_ram_mb: 0.0,
            netsim_count: 0,
            netsim_daemons: vec![],
            emu_groups: HashMap::new(),
            gpu_percent: None,
            gpu_memory_mb: None,
            thermal_temp: None,
            paging_str: "N/A".to_string(),
            paging_in: 0.0,
            paging_out: 0.0,
            battery_str: "N/A".to_string(),
            battery_percent: None,
        }
    }
}

struct MockGuestProvider;
impl provider::GuestProvider for MockGuestProvider {
    async fn get_devices(&self) -> HashMap<String, String> {
        let mut map = HashMap::new();
        map.insert("emulator-5554".to_string(), "device".to_string());
        map
    }
    async fn get_guest_stats(&self, _: &str, _: &str, _: bool, _: &str) -> GuestStats {
        GuestStats {
            shell_failed: false,
            model: "Mock Model".to_string(),
            is_booting: false,
            boot_state_known: true,
            cpu_total: "50%".to_string(),
            cpu_adjusted: "12.5% (over 4 cores)".to_string(),
            ram: "50%".to_string(),
            data_space: Some("20%".to_string()),
            swap: Some("0.0 MB".to_string()),
            err_count: 0,
            data_pct: Some(20.0),
        }
    }
}

#[tokio::test]
async fn test_main_run_mocked() {
    let args = Args {
        once: true,
        no_summary: true,
        interval: 1.0,
        headless: true,
        no_netsim_log: true,
        ..Args::default()
    };

    // If this finishes without hanging, dependency injection is working properly!
    let summary = run(MockHostProvider, MockGuestProvider, args, "Mock Specs".to_string()).await;
    assert_eq!(summary.iterations, 2);
    assert_eq!(summary.time_series[0].get("host_cpu"), Some(&10.0));
    assert_eq!(summary.time_series[0].get("emu_cpu_tot_emulator-5554"), Some(&50.0));
}

#[tokio::test]
async fn test_main_headless_flag() {
    let dir = tempfile::tempdir().unwrap();
    let args = Args {
        once: true,
        no_summary: true,
        out_dir: Some(dir.path().to_path_buf()),
        interval: 1.0,
        headless: true,
        no_netsim_log: true,
        ..Args::default()
    };
    let summary = run(MockHostProvider, MockGuestProvider, args, "Mock Specs".to_string()).await;
    assert_eq!(summary.iterations, 2);
    assert_eq!(summary.time_series.len(), 2);
    assert_eq!(std::fs::read_dir(dir.path()).unwrap().count(), 0);
}

#[tokio::test]
async fn test_main_no_summary_flag() {
    let dir = tempfile::tempdir().unwrap();
    let args = Args {
        once: true,
        no_summary: true,
        out_dir: Some(dir.path().to_path_buf()),
        interval: 1.0,
        headless: true,
        no_netsim_log: true,
        ..Args::default()
    };
    let summary = run(MockHostProvider, MockGuestProvider, args, "Mock Specs".to_string()).await;
    assert_eq!(summary.iterations, 2);
    assert!(
        std::fs::read_dir(dir.path()).unwrap().filter_map(Result::ok).all(|e| e
            .path()
            .extension()
            .and_then(|s| s.to_str())
            != Some("txt"))
    );
}

struct MockBootingGuestProvider;
impl provider::GuestProvider for MockBootingGuestProvider {
    async fn get_devices(&self) -> HashMap<String, String> {
        let mut map = HashMap::new();
        map.insert("emulator-5554".to_string(), "device".to_string());
        map
    }
    async fn get_guest_stats(&self, _: &str, _: &str, _: bool, _: &str) -> GuestStats {
        GuestStats {
            shell_failed: false,
            model: "Mock Model".to_string(),
            is_booting: true,
            boot_state_known: true,
            cpu_total: "50%".to_string(),
            cpu_adjusted: "12.5% (over 4 cores)".to_string(),
            ram: "50%".to_string(),
            data_space: Some("20%".to_string()),
            swap: Some("0.0 MB".to_string()),
            err_count: 0,
            data_pct: Some(20.0),
        }
    }
}

#[tokio::test]
async fn test_main_loop_booting_device() {
    let dir = tempfile::tempdir().unwrap();
    let args = Args {
        once: true,
        no_summary: true,
        out_dir: Some(dir.path().to_path_buf()),
        interval: 1.0,
        headless: true,
        no_netsim_log: true,
        ..Args::default()
    };
    let summary =
        run(MockHostProvider, MockBootingGuestProvider, args, "Mock Specs".to_string()).await;
    assert_eq!(summary.iterations, 2);
    assert!(!summary.boot_logs["emulator-5554"].is_empty());
}

struct MockOfflineGuestProvider;
impl provider::GuestProvider for MockOfflineGuestProvider {
    async fn get_devices(&self) -> HashMap<String, String> {
        let mut map = HashMap::new();
        map.insert("emulator-5554".to_string(), "offline".to_string());
        map
    }
    async fn get_guest_stats(&self, _: &str, _: &str, _: bool, _: &str) -> GuestStats {
        GuestStats {
            shell_failed: false,
            model: "Mock Model".to_string(),
            is_booting: true,
            boot_state_known: false,
            cpu_total: "N/A".to_string(),
            cpu_adjusted: "N/A".to_string(),
            ram: "N/A".to_string(),
            data_space: None,
            swap: None,
            err_count: 0,
            data_pct: None,
        }
    }
}

#[tokio::test]
async fn test_main_loop_offline_device() {
    let dir = tempfile::tempdir().unwrap();
    let args = Args {
        once: true,
        no_summary: true,
        out_dir: Some(dir.path().to_path_buf()),
        interval: 1.0,
        headless: true,
        no_netsim_log: true,
        ..Args::default()
    };
    let summary =
        run(MockHostProvider, MockOfflineGuestProvider, args, "Mock Specs".to_string()).await;
    assert_eq!(summary.iterations, 2);
    assert!(summary.time_series[0]["emu_cpu_tot_emulator-5554"].is_nan());
}

#[tokio::test]
async fn test_main_csv_flag() {
    let dir = tempfile::tempdir().unwrap();
    let args = Args {
        once: true,
        no_summary: true,
        csv: true,
        out_dir: Some(dir.path().to_path_buf()),
        interval: 1.0,
        headless: true,
        no_netsim_log: true,
        ..Args::default()
    };
    run(MockHostProvider, MockGuestProvider, args, "Mock Specs".to_string()).await;
    let files: Vec<PathBuf> =
        std::fs::read_dir(dir.path()).unwrap().filter_map(Result::ok).map(|e| e.path()).collect();
    let csv_files: Vec<&PathBuf> =
        files.iter().filter(|p| p.extension().and_then(|s| s.to_str()) == Some("csv")).collect();
    assert_eq!(csv_files.len(), 1, "expected exactly 1 CSV file, got {files:?}");
    assert!(
        files.iter().all(|p| p.extension().and_then(|s| s.to_str()) != Some("txt")),
        "unexpected .txt summary file with --no-summary: {files:?}"
    );
    let csv_text = std::fs::read_to_string(csv_files[0]).unwrap();
    assert!(csv_text.contains("host_cpu"));
    assert!(csv_text.contains("emu_cpu_tot_emulator-5554"));
}

#[tokio::test]
async fn test_main_out_dir_flag() {
    let dir = tempfile::tempdir().unwrap();
    let out_dir = dir.path().join("out_rust");
    std::fs::create_dir_all(&out_dir).unwrap();
    let args = Args {
        once: true,
        out_dir: Some(out_dir.clone()),
        interval: 1.0,
        headless: true,
        no_netsim_log: true,
        ..Args::default()
    };
    run(MockHostProvider, MockGuestProvider, args, "Mock Specs".to_string()).await;
    let txt_files: Vec<PathBuf> = std::fs::read_dir(&out_dir)
        .unwrap()
        .filter_map(Result::ok)
        .map(|e| e.path())
        .filter(|p| p.extension().and_then(|s| s.to_str()) == Some("txt"))
        .collect();
    assert_eq!(txt_files.len(), 1, "expected 1 summary .txt in out_dir, got {txt_files:?}");
    let txt = std::fs::read_to_string(&txt_files[0]).unwrap();
    assert!(txt.contains("Mock Model"));
}

#[tokio::test]
async fn test_main_loop_serial_migration() {
    let dir = tempfile::tempdir().unwrap();
    let args = Args {
        once: true,
        no_summary: true,
        out_dir: Some(dir.path().to_path_buf()),
        interval: 1.0,
        headless: true,
        no_netsim_log: true,
        ..Args::default()
    };

    struct DelayedAvdHostProvider {
        calls: usize,
    }
    impl provider::HostProvider for DelayedAvdHostProvider {
        fn get_cpu_cores(&self) -> usize {
            4
        }
        fn get_host_stats(&mut self, _: f64) -> HostStats {
            self.calls += 1;
            let emulators = if self.calls >= 2 {
                vec![EmulatorProcess {
                    pid: 4242,
                    port: Some(5556),
                    avd_name: Some("Pixel_7".to_string()),
                    cpu_usage: 25.0,
                    ram_mb: 1024.0,
                    threads: 8,
                    context_switches: 10,
                    gpu_load: None,
                }]
            } else {
                vec![]
            };
            HostStats { emulators, ..MockHostProvider.get_host_stats(0.0) }
        }
    }

    struct MigratingGuestProvider;
    impl provider::GuestProvider for MigratingGuestProvider {
        async fn get_devices(&self) -> std::collections::HashMap<String, String> {
            HashMap::from([("emulator-5556".to_string(), "device".to_string())])
        }
        async fn get_guest_stats(&self, _: &str, _: &str, _: bool, _: &str) -> GuestStats {
            GuestStats {
                shell_failed: false,
                model: "Mock Model".to_string(),
                is_booting: false,
                boot_state_known: true,
                cpu_total: "50%".to_string(),
                cpu_adjusted: "12.5% (over 4 cores)".to_string(),
                ram: "50%".to_string(),
                data_space: Some("20%".to_string()),
                swap: Some("0.0 MB".to_string()),
                err_count: 0,
                data_pct: Some(20.0),
            }
        }
    }

    let summary = run(
        DelayedAvdHostProvider { calls: 0 },
        MigratingGuestProvider,
        args,
        "Mock Specs".to_string(),
    )
    .await;
    assert_eq!(summary.iterations, 2);
    assert_eq!(summary.time_series[0].get("emu_cpu_tot_Pixel_7_emulator-5556"), Some(&50.0));
    assert_eq!(summary.time_series[1].get("emu_cpu_tot_Pixel_7_emulator-5556"), Some(&50.0));
    assert!(!summary.time_series[0].contains_key("emu_cpu_tot_emulator-5556"));
}

struct MockPhysicalDeviceGuestProvider;
impl provider::GuestProvider for MockPhysicalDeviceGuestProvider {
    async fn get_devices(&self) -> std::collections::HashMap<String, String> {
        let mut map = std::collections::HashMap::new();
        map.insert("HT4A12345678".to_string(), "device".to_string());
        map
    }
    async fn get_guest_stats(&self, _: &str, _: &str, _: bool, _: &str) -> GuestStats {
        GuestStats {
            shell_failed: false,
            model: "Pixel 6".to_string(),
            is_booting: false,
            boot_state_known: true,
            cpu_total: "10%".to_string(),
            cpu_adjusted: "2.5% (over 4 cores)".to_string(),
            ram: "20%".to_string(),
            data_space: Some("15%".to_string()),
            swap: Some("0.0 MB".to_string()),
            err_count: 0,
            data_pct: Some(15.0),
        }
    }
}

#[tokio::test]
async fn test_main_loop_physical_device() {
    let dir = tempfile::tempdir().unwrap();
    let args = Args {
        once: true,
        no_summary: true,
        out_dir: Some(dir.path().to_path_buf()),
        interval: 1.0,
        headless: true,
        no_netsim_log: true,
        ..Args::default()
    };
    let summary =
        run(MockHostProvider, MockPhysicalDeviceGuestProvider, args, "Mock Specs".to_string())
            .await;
    assert_eq!(summary.iterations, 2);
    assert_eq!(summary.time_series[0].get("emu_cpu_tot_HT4A12345678"), Some(&10.0));
}

fn seeded_cache_monitor() -> Monitor<ScriptedHostProvider, ScriptedGuestProvider> {
    let serial = "emulator-5554";
    let host = ScriptedHostProvider::default();
    let guest = ScriptedGuestProvider::default();
    guest
        .results
        .lock()
        .unwrap()
        .insert(serial.to_string(), scripted_guest_stats("Model A", false));
    let mut monitor = scripted_monitor(&host, &guest);
    monitor.stats.emulators = vec![scripted_emulator(100, 5554)];
    monitor.devices.insert(serial.to_string(), "device".to_string());
    let mut state = DeviceState {
        cached_model: Some("Model A".to_string()),
        last_status: Some("device".to_string()),
        ..Default::default()
    };
    state.record_emu_group(100, &BTreeMap::from([(100, 1000)]));
    monitor.device_states.insert(serial.to_string(), state);
    monitor
}

#[tokio::test]
async fn test_update_device_cache_normal_operation() {
    let mut monitor = seeded_cache_monitor();
    monitor.update_device_caches();
    monitor.reconcile_guest_tasks(None);

    assert_eq!(monitor.cached_model("emulator-5554"), Some("Model A"));
    assert_eq!(monitor.device_states["emulator-5554"].last_known_pid, Some(100));
    assert!(monitor.device_states["emulator-5554"].disconnect_since.is_none());
    assert!(!monitor.device_states["emulator-5554"].evicted);
}

#[tokio::test]
async fn test_update_device_cache_pid_changed() {
    let mut monitor = seeded_cache_monitor();
    monitor.stats.emulators = vec![scripted_emulator(101, 5554)];

    monitor.update_device_caches();
    monitor.reconcile_guest_tasks(None);
    for (_, task) in monitor.active_guest_tasks.drain() {
        task.abort();
    }

    assert_eq!(monitor.cached_model("emulator-5554"), None);
    assert_eq!(monitor.device_states["emulator-5554"].last_known_pid, Some(101));
}

#[tokio::test]
async fn test_update_device_cache_disconnect_starts_timer() {
    let mut monitor = seeded_cache_monitor();
    monitor.devices.clear();
    monitor.stats.emulators.clear();

    monitor.update_device_caches();

    assert_eq!(monitor.cached_model("emulator-5554"), Some("Model A"));
    assert!(monitor.device_states["emulator-5554"].disconnect_since.is_some());
    assert!(!monitor.device_states["emulator-5554"].evicted);
}

#[tokio::test]
async fn test_update_device_cache_disconnect_timeout_expires() {
    let mut monitor = seeded_cache_monitor();
    monitor.devices.clear();
    monitor.stats.emulators.clear();
    monitor.device_states.get_mut("emulator-5554").unwrap().disconnect_since =
        Some(Instant::now() - Duration::from_secs(6));

    monitor.update_device_caches();

    let state = &monitor.device_states["emulator-5554"];
    assert!(state.evicted);
    assert_eq!(monitor.cached_model("emulator-5554"), None);
    assert!(state.disconnect_since.is_none());
    assert!(state.last_known_pid.is_none());
}

#[tokio::test]
async fn test_update_device_cache_forgets_pid_without_host_process() {
    let mut monitor = seeded_cache_monitor();
    monitor.stats.emulators.clear();

    monitor.update_device_caches();
    monitor.reconcile_guest_tasks(None);

    let state = &monitor.device_states["emulator-5554"];
    assert!(!state.evicted);
    assert!(state.last_known_pid.is_none());
    assert!(state.host_process_exited);
    assert_eq!(monitor.cached_model("emulator-5554"), Some("Model A"));
}

#[tokio::test]
async fn test_update_device_cache_disconnect_waiting() {
    let mut monitor = seeded_cache_monitor();
    monitor.devices.clear();
    monitor.stats.emulators.clear();
    let past = Instant::now() - Duration::from_secs(4);
    monitor.device_states.get_mut("emulator-5554").unwrap().disconnect_since = Some(past);

    monitor.update_device_caches();

    assert_eq!(monitor.cached_model("emulator-5554"), Some("Model A"));
    assert_eq!(monitor.device_states["emulator-5554"].disconnect_since, Some(past));
    assert!(!monitor.device_states["emulator-5554"].evicted);
}

#[tokio::test]
async fn test_update_device_cache_reconnect_before_timeout() {
    let mut monitor = seeded_cache_monitor();
    let past = Instant::now() - Duration::from_secs(4);
    monitor.device_states.get_mut("emulator-5554").unwrap().disconnect_since = Some(past);

    monitor.update_device_caches();
    monitor.reconcile_guest_tasks(None);

    assert!(monitor.device_states["emulator-5554"].disconnect_since.is_none());
    assert_eq!(monitor.cached_model("emulator-5554"), Some("Model A"));
}

struct MockCollisionHostProvider;
impl provider::HostProvider for MockCollisionHostProvider {
    fn get_cpu_cores(&self) -> usize {
        4
    }
    fn get_host_stats(&mut self, _: f64) -> HostStats {
        HostStats {
            cpu_usage: 10.0,
            ram_used_gb: 1.0,
            ram_total_gb: 4.0,
            ram_percent: 25.0,
            swap_used_gb: 0.0,
            swap_total_gb: 0.0,
            swap_percent: 0.0,
            disk_read_mbs: 0.0,
            disk_write_mbs: 0.0,
            emulators: vec![
                EmulatorProcess {
                    pid: 1234,
                    port: Some(5554),
                    avd_name: Some("Pixel_6".to_string()),
                    cpu_usage: 10.0,
                    ram_mb: 100.0,
                    threads: 4,
                    context_switches: 100,
                    gpu_load: None,
                },
                EmulatorProcess {
                    pid: 5678,
                    port: Some(5556),
                    avd_name: Some("Pixel_6".to_string()),
                    cpu_usage: 20.0,
                    ram_mb: 200.0,
                    threads: 4,
                    context_switches: 100,
                    gpu_load: None,
                },
            ],
            netsim_cpu: 0.0,
            netsim_ram_mb: 0.0,
            netsim_count: 0,
            netsim_daemons: vec![],
            emu_groups: HashMap::new(),
            gpu_percent: None,
            gpu_memory_mb: None,
            thermal_temp: None,
            paging_str: "N/A".to_string(),
            paging_in: 0.0,
            paging_out: 0.0,
            battery_str: "N/A".to_string(),
            battery_percent: None,
        }
    }
}

struct MockCollisionGuestProvider;
impl provider::GuestProvider for MockCollisionGuestProvider {
    async fn get_devices(&self) -> HashMap<String, String> {
        let mut map = HashMap::new();
        map.insert("emulator-5554".to_string(), "device".to_string());
        map.insert("emulator-5556".to_string(), "device".to_string());
        map
    }
    async fn get_guest_stats(&self, serial: &str, _: &str, _: bool, _: &str) -> GuestStats {
        if serial == "emulator-5554" {
            GuestStats {
                shell_failed: false,
                model: "Pixel_6".to_string(),
                is_booting: false,
                boot_state_known: true,
                cpu_total: "50%".to_string(),
                cpu_adjusted: "25%".to_string(),
                ram: "50%".to_string(),
                data_space: None,
                swap: Some("0.0 MB".to_string()),
                err_count: 0,
                data_pct: None,
            }
        } else {
            GuestStats {
                shell_failed: false,
                model: "Pixel_6".to_string(),
                is_booting: false,
                boot_state_known: true,
                cpu_total: "60%".to_string(),
                cpu_adjusted: "30%".to_string(),
                ram: "60%".to_string(),
                data_space: None,
                swap: Some("0.0 MB".to_string()),
                err_count: 0,
                data_pct: None,
            }
        }
    }
}

#[tokio::test]
async fn test_avd_key_collision() {
    let args = Args {
        once: true,
        no_summary: true,
        interval: 1.0,
        headless: true,
        no_netsim_log: true,
        ..Args::default()
    };

    let summary =
        run(MockCollisionHostProvider, MockCollisionGuestProvider, args, "Mock Specs".to_string())
            .await;
    assert!(summary.device_names.contains_key("Pixel_6_emulator-5554"));
    assert!(summary.device_names.contains_key("Pixel_6_emulator-5556"));
    assert_eq!(summary.time_series[0].get("emu_cpu_tot_Pixel_6_emulator-5554"), Some(&50.0));
    assert_eq!(summary.time_series[0].get("emu_cpu_tot_Pixel_6_emulator-5556"), Some(&60.0));
}

struct MockDynamicHostProvider {
    iteration: std::sync::Mutex<usize>,
}

impl provider::HostProvider for MockDynamicHostProvider {
    fn get_cpu_cores(&self) -> usize {
        4
    }
    fn get_host_stats(&mut self, _: f64) -> HostStats {
        let mut iter = self.iteration.lock().unwrap();
        *iter += 1;

        let pid = if *iter == 1 { 1234 } else { 5678 };

        HostStats {
            cpu_usage: 10.0,
            ram_used_gb: 1.0,
            ram_total_gb: 4.0,
            ram_percent: 25.0,
            swap_used_gb: 0.0,
            swap_total_gb: 0.0,
            swap_percent: 0.0,
            disk_read_mbs: 0.0,
            disk_write_mbs: 0.0,
            emulators: vec![EmulatorProcess {
                pid,
                port: Some(5554),
                avd_name: Some("Pixel_6".to_string()),
                cpu_usage: 10.0,
                ram_mb: 100.0,
                threads: 4,
                context_switches: 100,
                gpu_load: None,
            }],
            netsim_cpu: 0.0,
            netsim_ram_mb: 0.0,
            netsim_count: 0,
            netsim_daemons: vec![],
            emu_groups: HashMap::new(),
            gpu_percent: None,
            gpu_memory_mb: None,
            thermal_temp: None,
            paging_str: "N/A".to_string(),
            paging_in: 0.0,
            paging_out: 0.0,
            battery_str: "N/A".to_string(),
            battery_percent: None,
        }
    }
}

struct MockDynamicGuestProvider {
    iteration: std::sync::Mutex<usize>,
}

impl provider::GuestProvider for MockDynamicGuestProvider {
    async fn get_devices(&self) -> HashMap<String, String> {
        let mut map = HashMap::new();
        map.insert("emulator-5554".to_string(), "device".to_string());
        map
    }
    async fn get_guest_stats(&self, _: &str, _: &str, _: bool, _: &str) -> GuestStats {
        let mut iter = self.iteration.lock().unwrap();
        *iter += 1;

        if *iter == 1 {
            GuestStats {
                shell_failed: false,
                model: "Pixel_6".to_string(),
                is_booting: false,
                boot_state_known: true,
                cpu_total: "50%".to_string(),
                cpu_adjusted: "25%".to_string(),
                ram: "50%".to_string(),
                data_space: None,
                swap: Some("0.0 MB".to_string()),
                err_count: 0,
                data_pct: None,
            }
        } else {
            GuestStats {
                shell_failed: false,
                model: "Pixel_6".to_string(),
                is_booting: true,
                boot_state_known: true,
                cpu_total: "60%".to_string(),
                cpu_adjusted: "30%".to_string(),
                ram: "60%".to_string(),
                data_space: None,
                swap: Some("0.0 MB".to_string()),
                err_count: 0,
                data_pct: None,
            }
        }
    }
}

#[tokio::test]
async fn test_boot_tracking_restart_detected() {
    let args = Args {
        once: true,
        no_summary: true,
        interval: 1.0,
        headless: true,
        no_netsim_log: true,
        ..Args::default()
    };

    let host_prov = MockDynamicHostProvider { iteration: std::sync::Mutex::new(0) };
    let guest_prov = MockDynamicGuestProvider { iteration: std::sync::Mutex::new(0) };

    let summary = run(host_prov, guest_prov, args, "Mock Specs".to_string()).await;
    assert!(summary.boot_logs.get("Pixel_6_emulator-5554").map(|v| !v.is_empty()).unwrap_or(false));
}

#[test]
fn test_device_state_reset_and_boot_tracking_window() {
    let now = tokio::time::Instant::now();
    let mut state = DeviceState {
        boot_completed: true,
        boot_finished_time: Some(now - std::time::Duration::from_secs(100)),
        is_booting: Some(false),
        first_seen_time: Some(now),
        last_boot_log_time: Some(now),
        current_storage_key: Some("Pixel_6_emulator-5554".to_string()),
        last_guest_res: Some(scripted_guest_stats("Pixel 6", false)),
        ..Default::default()
    };

    assert!(state.should_track_boot(false, "device", now));
    state.boot_finished_time = Some(now - std::time::Duration::from_secs(301));
    assert!(!state.should_track_boot(false, "device", now));
    assert!(state.should_track_boot(true, "device", now));
    assert!(!state.should_track_boot(false, "offline", now));

    state.reset_for_new_pid();
    assert!(!state.boot_completed);
    assert!(state.should_track_boot(false, "offline", now));
    assert!(!state.should_track_boot(false, "device", now));
    assert!(state.boot_finished_time.is_none());
    assert_eq!(state.is_booting, None);
    assert!(state.first_seen_time.is_none());
    assert!(state.last_boot_log_time.is_none());
    assert!(state.current_storage_key.is_none());
    assert!(state.last_guest_res.is_none());
}

/// Arguments for a headless, continuous monitor that writes no files.
fn scripted_args() -> Args {
    Args {
        no_summary: true,
        interval: 1.0,
        headless: true,
        auto_save_interval: 0,
        no_netsim_log: true,
        ..Args::default()
    }
}

fn scripted_monitor(
    host: &ScriptedHostProvider,
    guest: &ScriptedGuestProvider,
) -> Monitor<ScriptedHostProvider, ScriptedGuestProvider> {
    Monitor::new(host.clone(), guest.clone(), scripted_args(), "Specs".to_string())
}

/// Waits until every query the monitor has in flight has finished, so the next tick
/// sees all of their results.
async fn settle(monitor: &Monitor<ScriptedHostProvider, ScriptedGuestProvider>) {
    while monitor.active_host_task.as_ref().is_some_and(|t| !t.is_finished())
        || monitor.active_devices_task.as_ref().is_some_and(|t| !t.is_finished())
        || monitor.active_guest_tasks.values().any(|t| !t.is_finished())
    {
        tokio::time::sleep(Duration::from_millis(1)).await;
    }
}

#[tokio::test]
async fn test_restarted_emulator_does_not_inherit_old_guest_result() {
    let serial = "emulator-5554";
    let host = ScriptedHostProvider::default();
    let guest = ScriptedGuestProvider::default();
    *host.emulators.lock().unwrap() = vec![scripted_emulator(100, 5554)];
    guest.devices.lock().unwrap().insert(serial.to_string(), "device".to_string());
    guest.results.lock().unwrap().insert(serial.to_string(), scripted_guest_stats("Old", false));
    let mut monitor = scripted_monitor(&host, &guest);

    // A booted emulator is seen, then killed: adb and the host stop listing it.
    for _ in 0..2 {
        monitor.tick(Instant::now()).await;
        settle(&monitor).await;
    }
    host.emulators.lock().unwrap().clear();
    guest.devices.lock().unwrap().clear();
    for _ in 0..2 {
        monitor.tick(Instant::now()).await;
        settle(&monitor).await;
    }

    // A new emulator boots on the same serial within the eviction timeout. Once the
    // monitor sees its PID, nothing from the old emulator may carry over.
    *host.emulators.lock().unwrap() = vec![scripted_emulator(200, 5554)];
    guest.devices.lock().unwrap().insert(serial.to_string(), "device".to_string());
    guest.results.lock().unwrap().insert(serial.to_string(), scripted_guest_stats("New", true));
    for _ in 0..4 {
        monitor.tick(Instant::now()).await;
        settle(&monitor).await;
        let state = &monitor.device_states[serial];
        if state.last_known_pid == Some(200) {
            assert!(!state.boot_completed, "the new emulator is still booting");
            assert!(
                monitor.cached_model(serial).is_none_or(|name| name != "Old"),
                "{:?}",
                monitor.cached_model(serial)
            );
        }
    }
    assert_eq!(monitor.device_states[serial].last_known_pid, Some(200));
    assert_eq!(monitor.cached_model(serial), Some("New"));
    assert_eq!(monitor.device_states[serial].is_booting, Some(true));
}

#[tokio::test]
async fn test_new_emulator_process_cancels_the_old_guest_query() {
    let serial = "emulator-5554";
    let host = ScriptedHostProvider::default();
    let guest = ScriptedGuestProvider::default();
    *host.emulators.lock().unwrap() = vec![scripted_emulator(100, 5554)];
    guest.devices.lock().unwrap().insert(serial.to_string(), "device".to_string());
    guest.results.lock().unwrap().insert(serial.to_string(), scripted_guest_stats("Old", false));
    let mut monitor = scripted_monitor(&host, &guest);
    monitor.tick(Instant::now()).await;

    // The next query of the old emulator hangs past the tick.
    *guest.query_time.lock().unwrap() = Duration::from_secs(60);
    monitor.tick(Instant::now()).await;
    assert!(monitor.active_guest_tasks.contains_key(serial));

    // A new emulator process takes over the serial; its query must not wait for the old one.
    *host.emulators.lock().unwrap() = vec![scripted_emulator(200, 5554)];
    *guest.query_time.lock().unwrap() = Duration::ZERO;
    guest.results.lock().unwrap().insert(serial.to_string(), scripted_guest_stats("New", true));
    monitor.tick(Instant::now()).await;
    assert_eq!(monitor.cached_model(serial), Some("New"));
    assert!(!monitor.device_states[serial].boot_completed);
}

#[tokio::test]
async fn test_each_tick_records_its_own_samples() {
    let serial = "emulator-5554";
    let host = ScriptedHostProvider::default();
    let guest = ScriptedGuestProvider::default();
    *host.emulators.lock().unwrap() = vec![scripted_emulator(100, 5554)];
    guest.devices.lock().unwrap().insert(serial.to_string(), "device".to_string());
    let mut monitor = scripted_monitor(&host, &guest);

    for cpu in ["10%", "20%", "30%"] {
        let stats =
            GuestStats { cpu_total: cpu.to_string(), ..scripted_guest_stats("Pixel 6", false) };
        guest.results.lock().unwrap().insert(serial.to_string(), stats);
        monitor.tick(Instant::now()).await;
    }

    let rows = &monitor.summary.time_series;
    let host_cpu: Vec<f32> = rows.iter().map(|row| row["host_cpu"]).collect();
    let guest_cpu: Vec<f32> =
        rows.iter().map(|row| row["emu_cpu_tot_Pixel_6_emulator-5554"]).collect();
    assert_eq!(host_cpu, [1.0, 2.0, 3.0]);
    assert_eq!(guest_cpu, [10.0, 20.0, 30.0]);
}

/// Host provider whose sample waits up to 2 s for the `adb devices` query to start. It
/// reports 1.0 % CPU if the two ran at the same time and 0.0 % if they ran one by one.
#[derive(Clone, Default)]
struct OverlapHostProvider {
    devices_started: Arc<std::sync::atomic::AtomicBool>,
}

impl provider::HostProvider for OverlapHostProvider {
    fn get_cpu_cores(&self) -> usize {
        4
    }
    fn get_host_stats(&mut self, _: f64) -> HostStats {
        let started = || self.devices_started.load(std::sync::atomic::Ordering::SeqCst);
        let give_up = std::time::Instant::now() + Duration::from_secs(2);
        while !started() && std::time::Instant::now() < give_up {
            std::thread::sleep(Duration::from_millis(5));
        }
        HostStats { cpu_usage: if started() { 1.0 } else { 0.0 }, ..HostStats::initial() }
    }
}

#[derive(Clone, Default)]
struct OverlapGuestProvider {
    devices_started: Arc<std::sync::atomic::AtomicBool>,
}

impl provider::GuestProvider for OverlapGuestProvider {
    async fn get_devices(&self) -> HashMap<String, String> {
        self.devices_started.store(true, std::sync::atomic::Ordering::SeqCst);
        HashMap::new()
    }
    async fn get_guest_stats(&self, _: &str, _: &str, _: bool, _: &str) -> GuestStats {
        unreachable!("no devices are listed")
    }
}

#[tokio::test]
async fn test_first_tick_queries_host_and_devices_together() {
    let host = OverlapHostProvider::default();
    let guest = OverlapGuestProvider { devices_started: host.devices_started.clone() };
    let mut monitor = Monitor::new(host, guest, scripted_args(), "Specs".to_string());
    monitor.tick(Instant::now()).await;
    assert_eq!(monitor.summary.time_series[0]["host_cpu"], 1.0);
}

#[tokio::test]
async fn test_physical_device_does_not_match_unmapped_emulator() {
    let serial = "HT4A12345678";
    let host = ScriptedHostProvider::default();
    let guest = ScriptedGuestProvider::default();
    *host.emulators.lock().unwrap() = vec![EmulatorProcess {
        pid: 9999,
        port: None,
        avd_name: Some("Unmapped_AVD".to_string()),
        cpu_usage: 77.0,
        ram_mb: 2048.0,
        threads: 8,
        context_switches: 500,
        gpu_load: Some(33.0),
    }];
    guest.devices.lock().unwrap().insert(serial.to_string(), "device".to_string());
    guest
        .results
        .lock()
        .unwrap()
        .insert(serial.to_string(), scripted_guest_stats("Pixel 6", false));
    let mut monitor = scripted_monitor(&host, &guest);
    monitor.tick(Instant::now()).await;

    assert_eq!(
        monitor.summary.device_names.get(serial).map(String::as_str),
        Some("HT4A12345678 | Pixel 6")
    );
    assert!(!monitor.summary.device_names.contains_key("Unmapped_AVD_HT4A12345678"));
    assert!(!monitor.summary.time_series[0].contains_key("qemu_cpu_HT4A12345678"));
    assert!(!monitor.summary.time_series[0].contains_key("qemu_cpu_Unmapped_AVD_HT4A12345678"));

    let mut prev_stats = HashMap::new();
    let online = HashMap::new();
    let mut guest_ui = HashMap::new();
    guest_ui.insert(
        serial.to_string(),
        GuestUiStats::from_guest_stats(&scripted_guest_stats("Pixel 6", false), false),
    );
    let dashboard = ui::build_dashboard(ui::DashboardInput {
        host_stats: &monitor.stats,
        guest_results: &guest_ui,
        prev_stats: &mut prev_stats,
        iter_count: 1,
        term_width: 100,
        is_once: true,
        hardware_specs: "Specs",
        force_clear: true,
        online_indicator_until: &online,
        netsim_snapshot: None,
        host_timed_out: false,
    });
    assert!(dashboard.contains("GUEST SYSTEM (HT4A12345678 | Pixel 6)"));
    assert!(!dashboard.contains("GUEST SYSTEM (Unmapped_AVD"));
    assert!(!dashboard.contains("Host QEMU GPU Load"));
}

#[tokio::test]
async fn test_unavailable_guest_stats_record_nan_in_time_series() {
    let args = Args {
        once: true,
        no_summary: true,
        interval: 1.0,
        headless: true,
        auto_save_interval: 0,
        no_netsim_log: true,
        ..Args::default()
    };
    let summary = run(MockHostProvider, MockOfflineGuestProvider, args, "Specs".to_string()).await;
    let row = &summary.time_series[0];
    assert!(
        row["emu_cpu_tot_emulator-5554"].is_nan(),
        "emu_cpu_tot should be NaN when offline, got {}",
        row["emu_cpu_tot_emulator-5554"]
    );
    assert!(
        row["emu_cpu_adj_emulator-5554"].is_nan(),
        "emu_cpu_adj should be NaN when offline, got {}",
        row["emu_cpu_adj_emulator-5554"]
    );
    assert!(
        row["emu_ram_emulator-5554"].is_nan(),
        "emu_ram should be NaN when offline, got {}",
        row["emu_ram_emulator-5554"]
    );
    assert!(
        row["emu_disk_pct_emulator-5554"].is_nan(),
        "emu_disk_pct should be NaN when data_pct is None, got {}",
        row["emu_disk_pct_emulator-5554"]
    );
}

#[tokio::test]
async fn test_sleep_does_not_overshoot_short_remainder_when_connecting() {
    let host = ScriptedHostProvider::default();
    let guest = ScriptedGuestProvider::default();
    let monitor = scripted_monitor(&host, &guest);

    // Simulate a tick that already used its full 1.0s budget so only MIN_SLEEP_SECS (0.1s) remains.
    let tick_start = Instant::now() - Duration::from_secs(2);
    let before = Instant::now();
    monitor.sleep(tick_start, true).await;
    let elapsed = before.elapsed();
    assert!(
        elapsed < Duration::from_millis(250),
        "sleep with 0.1s remaining overshot to {elapsed:?} when has_connecting=true"
    );
}

#[tokio::test]
async fn test_disconnected_device_shown_past_cache_eviction_and_reset_on_reconnect() {
    let serial = "emulator-5554";
    let host = ScriptedHostProvider::default();
    let guest = ScriptedGuestProvider::default();
    *host.emulators.lock().unwrap() = vec![scripted_emulator(100, 5554)];
    guest.devices.lock().unwrap().insert(serial.to_string(), "device".to_string());
    guest
        .results
        .lock()
        .unwrap()
        .insert(serial.to_string(), scripted_guest_stats("Pixel 6", false));
    let mut monitor = scripted_monitor(&host, &guest);
    monitor.tick(Instant::now()).await;

    // Device disconnects; after >5s (cache eviction) but <120s (display window),
    // it must still appear as [DISCONNECTED] in the UI.
    monitor.devices.clear();
    monitor.device_states.get_mut(serial).unwrap().disconnect_since =
        Some(Instant::now() - Duration::from_secs(6));
    monitor.update_device_caches();
    assert_eq!(monitor.cached_model(serial), None);

    let mut ts = HashMap::new();
    let guest_ui = monitor.process_guest_results(&mut ts);
    let ui_entry = guest_ui.get(serial).expect(
        "disconnected device within 120s display window should still be shown after 5s cache eviction",
    );
    assert!(ui_entry.is_disconnected);
    assert_eq!(ui_entry.model, "Pixel 6");

    // When a new device later connects on the same serial, its state starts fresh.
    monitor.devices.insert(serial.to_string(), "device".to_string());
    monitor.update_device_caches();
    assert!(!monitor.device_states[serial].boot_completed);
    assert!(monitor.device_states[serial].last_guest_res.is_none());
}

#[tokio::test]
async fn test_csv_schema_and_values_match_python_parity() {
    let host = ScriptedHostProvider::default();
    let guest = ScriptedGuestProvider::default();
    *host.emulators.lock().unwrap() = vec![
        scripted_emulator(100, 5554),
        EmulatorProcess {
            pid: 101,
            port: Some(5556),
            avd_name: Some("Watch".to_string()),
            cpu_usage: 50.0,
            ram_mb: 1024.0,
            threads: 20,
            context_switches: 12,
            gpu_load: None,
        },
        EmulatorProcess {
            pid: 999,
            port: None,
            avd_name: None,
            cpu_usage: 5.24,
            ram_mb: 128.44,
            threads: 4,
            context_switches: 3,
            gpu_load: None,
        },
    ];
    guest.devices.lock().unwrap().insert("emulator-5554".to_string(), "device".to_string());
    guest.devices.lock().unwrap().insert("emulator-5556".to_string(), "device".to_string());
    guest
        .results
        .lock()
        .unwrap()
        .insert("emulator-5554".to_string(), scripted_guest_stats("Pixel 6", false));
    guest
        .results
        .lock()
        .unwrap()
        .insert("emulator-5556".to_string(), scripted_guest_stats("Pixel Watch", false));

    let mut monitor = scripted_monitor(&host, &guest);
    monitor.tick(Instant::now()).await;

    let dir = tempfile::tempdir().unwrap();
    let csv_path = dir.path().join("out.csv");
    summary::export_csv(&monitor.summary, csv_path.to_str().unwrap()).unwrap();
    let csv_text = std::fs::read_to_string(&csv_path).unwrap();
    let mut lines = csv_text.lines();
    let header = lines.next().unwrap();
    let row = lines.next().unwrap();

    let expected_header = [
        "time",
        "host_cpu",
        "host_ram",
        "netsim_cpu",
        "netsim_ram",
        "host_gpu",
        "host_gpu_mem",
        "host_swap",
        "host_thermal_c",
        "host_disk_read_mbs",
        "host_disk_write_mbs",
        "host_paging_in",
        "host_paging_out",
        "host_battery",
        "host_unmapped_qemu_cpu",
        "host_unmapped_qemu_ram",
        "netsim_up",
        "netsim_pid",
        "netsim_restarts",
        "netsim_conns",
        "netsim_devices",
        "netsim_state_Pixel_6_emulator-5554",
        "emu_cpu_tot_Pixel_6_emulator-5554",
        "emu_cpu_adj_Pixel_6_emulator-5554",
        "emu_ram_Pixel_6_emulator-5554",
        "emu_swap_Pixel_6_emulator-5554",
        "emu_errs_Pixel_6_emulator-5554",
        "emu_disk_pct_Pixel_6_emulator-5554",
        "qemu_cpu_Pixel_6_emulator-5554",
        "qemu_ram_Pixel_6_emulator-5554",
        "qemu_cs_Pixel_6_emulator-5554",
        "qemu_gpu_Pixel_6_emulator-5554",
        "netsim_state_Watch_emulator-5556",
        "emu_cpu_tot_Watch_emulator-5556",
        "emu_cpu_adj_Watch_emulator-5556",
        "emu_ram_Watch_emulator-5556",
        "emu_swap_Watch_emulator-5556",
        "emu_errs_Watch_emulator-5556",
        "emu_disk_pct_Watch_emulator-5556",
        "qemu_cpu_Watch_emulator-5556",
        "qemu_ram_Watch_emulator-5556",
        "qemu_cs_Watch_emulator-5556",
        "qemu_gpu_Watch_emulator-5556",
    ]
    .join(",");
    assert_eq!(header, expected_header);

    let cols: Vec<&str> = row.split(',').collect();
    assert_eq!(cols.len(), 43);
    // host_cpu = 1.0, host_gpu = "", host_unmapped_qemu_cpu = 5.2, host_unmapped_qemu_ram = 128.4
    assert_eq!(cols[1], "1.0");
    assert_eq!(cols[5], "");
    assert_eq!(cols[8], "");
    assert_eq!(cols[14], "5.2");
    assert_eq!(cols[15], "128.4");
    // qemu_gpu defaults to 0.0 when QEMU is running without per-process GPU telemetry
    assert_eq!(cols[31], "0.0");
    assert_eq!(cols[42], "0.0");
}

#[tokio::test]
async fn test_already_booted_and_offline_devices_do_not_record_bogus_boot_logs() {
    let serial = "emulator-5554";
    let host = ScriptedHostProvider::default();
    let guest = ScriptedGuestProvider::default();
    *host.emulators.lock().unwrap() = vec![scripted_emulator(100, 5554)];
    guest.devices.lock().unwrap().insert(serial.to_string(), "device".to_string());
    guest
        .results
        .lock()
        .unwrap()
        .insert(serial.to_string(), scripted_guest_stats("Pixel 6", false));
    let mut monitor = scripted_monitor(&host, &guest);
    monitor.tick(Instant::now()).await;

    assert!(
        monitor.summary.boot_logs.get("Pixel_6_emulator-5554").is_none_or(|v| v.is_empty()),
        "Already-booted emulator should not record Boot Progression Log: {:?}",
        monitor.summary.boot_logs
    );
    assert!(
        monitor.device_states[serial].boot_finished_time.is_none(),
        "Already-booted emulator should not start a post-boot tracking window"
    );

    // A booting emulator that is still offline (N/A metrics) must not push N/A rows to boot_logs.
    let offline_serial = "emulator-5556";
    guest.devices.lock().unwrap().insert(offline_serial.to_string(), "offline".to_string());
    guest
        .results
        .lock()
        .unwrap()
        .insert(offline_serial.to_string(), GuestStats::unavailable("Pixel 7", true, "offline"));
    monitor.devices.insert(offline_serial.to_string(), "offline".to_string());
    monitor.tick(Instant::now()).await;
    assert!(
        monitor.summary.boot_logs.get(offline_serial).is_none_or(|v| v.is_empty()),
        "Offline placeholder stats should not be appended to boot_logs: {:?}",
        monitor.summary.boot_logs
    );
}

#[tokio::test]
async fn test_restarted_emulator_after_offline_tick_invalidates_cached_model() {
    let mut monitor = seeded_cache_monitor();

    // Emulator A (PID 100) exits while adb still lists emulator-5554 as offline.
    monitor.stats.emulators.clear();
    monitor.devices.insert("emulator-5554".to_string(), "offline".to_string());
    monitor.update_device_caches();
    monitor.reconcile_guest_tasks(None);
    assert!(monitor.device_states["emulator-5554"].last_known_pid.is_none());
    assert!(monitor.device_states["emulator-5554"].host_process_exited);
    assert_eq!(monitor.cached_model("emulator-5554"), Some("Model A"));

    // Emulator B starts on emulator-5554 (reusing PID 100 or with PID 200).
    monitor.stats.emulators = vec![scripted_emulator(100, 5554)];
    monitor.devices.insert("emulator-5554".to_string(), "device".to_string());
    monitor.update_device_caches();
    monitor.reconcile_guest_tasks(None);
    for (_, task) in monitor.active_guest_tasks.drain() {
        task.abort();
    }
    assert_eq!(
        monitor.cached_model("emulator-5554"),
        None,
        "Stale model from exited PID 100 leaked to restarted emulator"
    );
    assert_eq!(monitor.device_states["emulator-5554"].last_known_pid, Some(100));
}

#[tokio::test]
async fn test_disconnected_device_expires_after_display_window_even_if_offline_or_booting() {
    let serial = "emulator-5554";
    let host = ScriptedHostProvider::default();
    let guest = ScriptedGuestProvider::default();
    *host.emulators.lock().unwrap() = vec![scripted_emulator(100, 5554)];
    guest.devices.lock().unwrap().insert(serial.to_string(), "device".to_string());
    guest
        .results
        .lock()
        .unwrap()
        .insert(serial.to_string(), scripted_guest_stats("Pixel 6", false));
    let mut monitor = scripted_monitor(&host, &guest);
    monitor.tick(Instant::now()).await;

    // Emulator is killed: adb briefly reports "offline", preserving the booted state.
    guest.devices.lock().unwrap().insert(serial.to_string(), "offline".to_string());
    guest
        .results
        .lock()
        .unwrap()
        .insert(serial.to_string(), GuestStats::unavailable("Pixel 6", false, "offline"));
    monitor.devices.insert(serial.to_string(), "offline".to_string());
    monitor.tick(Instant::now()).await;

    // Emulator then disappears from adb; after >120s (DISCONNECTED_DISPLAY_WINDOW_SECS),
    // it must expire from the dashboard and be removed from device_states.
    monitor.devices.clear();
    monitor.device_states.get_mut(serial).unwrap().disconnect_since =
        Some(Instant::now() - Duration::from_secs(600));
    monitor.update_device_caches();
    monitor.device_states.get_mut(serial).unwrap().last_seen_time =
        Some(Instant::now() - Duration::from_secs(600));

    let mut ts = HashMap::new();
    let guest_ui = monitor.process_guest_results(&mut ts);
    assert!(
        !guest_ui.contains_key(serial),
        "Disconnected device still shown after 600s (> 120s window): {guest_ui:?}"
    );
    assert!(
        !monitor.device_states.contains_key(serial),
        "Evicted device_state should be removed once display window expires"
    );
}

#[tokio::test]
async fn test_storage_key_migrates_bare_serial_and_preserves_distinct_avd() {
    let serial = "emulator-5554";
    let host = ScriptedHostProvider::default();
    let guest = ScriptedGuestProvider::default();
    // Tick 1: host process on port 5554 has no avd_name yet and is not in adb devices yet.
    *host.emulators.lock().unwrap() = vec![EmulatorProcess {
        pid: 100,
        port: Some(5554),
        avd_name: None,
        cpu_usage: 45.0,
        ram_mb: 1024.0,
        threads: 10,
        context_switches: 5,
        gpu_load: None,
    }];
    let mut monitor = scripted_monitor(&host, &guest);
    monitor.tick(Instant::now()).await;
    assert!(monitor.summary.time_series[0].contains_key("qemu_cpu_emulator-5554"));

    // Tick 2: avd_name is resolved to Pixel_6 and adb lists emulator-5554.
    *host.emulators.lock().unwrap() = vec![scripted_emulator(100, 5554)];
    guest.devices.lock().unwrap().insert(serial.to_string(), "device".to_string());
    guest
        .results
        .lock()
        .unwrap()
        .insert(serial.to_string(), scripted_guest_stats("Pixel 6", false));
    monitor.devices.insert(serial.to_string(), "device".to_string());
    monitor.tick(Instant::now()).await;

    assert!(
        !monitor.summary.time_series[0].contains_key("qemu_cpu_emulator-5554"),
        "Bare key qemu_cpu_emulator-5554 was not migrated to Pixel_6_emulator-5554: {:?}",
        monitor.summary.time_series[0]
    );
    assert_eq!(monitor.summary.time_series[0].get("qemu_cpu_Pixel_6_emulator-5554"), Some(&45.0));

    // If a distinct AVD key (Pixel_8_emulator-5554) is resolved on the same serial,
    // Pixel_6_emulator-5554 must not be merged into Pixel_8_emulator-5554 or removed.
    let state = monitor.device_states.get_mut(serial).unwrap();
    let new_key = resolve_and_migrate_storage_key(
        &mut monitor.summary,
        state,
        serial,
        "Pixel_8",
        "Pixel 8",
        &mut monitor.bare_key_serials,
    );
    assert_eq!(new_key, "Pixel_8_emulator-5554");
    assert!(
        monitor.summary.device_names.contains_key("Pixel_6_emulator-5554"),
        "Distinct AVD Pixel_6_emulator-5554 must be preserved in summary.device_names"
    );
    assert_eq!(monitor.summary.time_series[0].get("qemu_cpu_Pixel_6_emulator-5554"), Some(&45.0));
}

#[tokio::test]
async fn test_poll_devices_updates_on_every_tick() {
    let serial = "emulator-5554";
    let host = ScriptedHostProvider::default();
    let guest = ScriptedGuestProvider::default();
    let mut monitor = scripted_monitor(&host, &guest);

    // Tick 1: no devices connected.
    monitor.tick(Instant::now()).await;
    assert!(monitor.devices.is_empty());

    // Before Tick 2: emulator-5554 connects.
    guest.devices.lock().unwrap().insert(serial.to_string(), "device".to_string());
    guest
        .results
        .lock()
        .unwrap()
        .insert(serial.to_string(), scripted_guest_stats("Pixel 6", false));
    monitor.tick(Instant::now()).await;

    assert!(
        monitor.devices.contains_key(serial),
        "Tick 2 should observe newly connected device without a dead tick"
    );
}

#[tokio::test]
async fn test_finish_aborts_in_flight_guest_and_device_tasks() {
    let host = ScriptedHostProvider::default();
    let guest = ScriptedGuestProvider::default();
    let mut monitor = scripted_monitor(&host, &guest);
    let dev_handle = tokio::spawn(async {
        tokio::time::sleep(Duration::from_secs(60)).await;
        HashMap::new()
    });
    let guest_handle = tokio::spawn(async {
        tokio::time::sleep(Duration::from_secs(60)).await;
        scripted_guest_stats("Pixel 6", false)
    });
    let dev_abort = dev_handle.abort_handle();
    let guest_abort = guest_handle.abort_handle();
    monitor.active_devices_task = Some(dev_handle);
    monitor.active_guest_tasks.insert("emulator-5554".to_string(), guest_handle);

    monitor.finish(Ok(())).await;
    tokio::task::yield_now().await;

    assert!(dev_abort.is_finished(), "active_devices_task should be aborted on finish()");
    assert!(guest_abort.is_finished(), "active_guest_tasks should be aborted on finish()");
}

#[tokio::test]
async fn test_timed_out_samples_are_not_recorded_again() {
    let serial = "emulator-5554";
    let key = "Pixel_6_emulator-5554";
    let host = ScriptedHostProvider::default();
    let guest = ScriptedGuestProvider::default();
    *host.emulators.lock().unwrap() = vec![scripted_emulator(100, 5554)];
    guest.devices.lock().unwrap().insert(serial.to_string(), "device".to_string());
    let guest_result = |cpu: &str| GuestStats {
        shell_failed: false,
        cpu_total: cpu.to_string(),
        ..scripted_guest_stats("Pixel 6", false)
    };
    guest.results.lock().unwrap().insert(serial.to_string(), guest_result("10%"));
    let mut monitor = scripted_monitor(&host, &guest);
    monitor.tick(Instant::now()).await;

    // Both the host sample and the guest query outlast the 1 s tick, so tick 2 gets
    // neither result; both arrive during tick 3.
    *host.sample_time.lock().unwrap() = Duration::from_millis(1500);
    *guest.query_time.lock().unwrap() = Duration::from_millis(1500);
    guest.results.lock().unwrap().insert(serial.to_string(), guest_result("30%"));
    monitor.tick(Instant::now()).await;
    *host.sample_time.lock().unwrap() = Duration::ZERO;
    *guest.query_time.lock().unwrap() = Duration::ZERO;
    let mut ts = HashMap::new();
    let ui = monitor.process_guest_results(&mut ts);
    assert!(
        ui[serial].cpu_adjusted.ends_with(" (Timeout)"),
        "a timed-out guest shows its last CPU value marked (Timeout): {:?}",
        ui[serial].cpu_adjusted
    );
    monitor.tick(Instant::now()).await;

    let rows = &monitor.summary.time_series;
    let host_cpu: Vec<f32> = rows.iter().map(|row| row["host_cpu"]).collect();
    let qemu_cpu: Vec<f32> = rows.iter().map(|row| row[&format!("qemu_cpu_{key}")]).collect();
    let guest_cpu: Vec<f32> = rows.iter().map(|row| row[&format!("emu_cpu_tot_{key}")]).collect();
    assert_eq!(host_cpu[0], 1.0);
    assert!(host_cpu[1].is_nan(), "stale host sample recorded again: {host_cpu:?}");
    assert_eq!(host_cpu[2], 2.0);
    assert!(qemu_cpu[1].is_nan(), "stale QEMU sample recorded again: {qemu_cpu:?}");
    assert_eq!(guest_cpu[0], 10.0);
    assert!(guest_cpu[1].is_nan(), "stale guest sample recorded again: {guest_cpu:?}");
    assert_eq!(guest_cpu[2], 30.0);
    assert_eq!(monitor.summary.host_cpu_max, 2.0);
}

#[tokio::test]
async fn test_bare_serial_migration_runs_once() {
    let serial = "emulator-5554";
    let host = ScriptedHostProvider::default();
    let guest = ScriptedGuestProvider::default();
    // Tick 1: the emulator's AVD is not known yet, so its metrics go under the bare serial.
    *host.emulators.lock().unwrap() =
        vec![EmulatorProcess { avd_name: None, ..scripted_emulator(100, 5554) }];
    guest.devices.lock().unwrap().insert(serial.to_string(), "device".to_string());
    guest
        .results
        .lock()
        .unwrap()
        .insert(serial.to_string(), scripted_guest_stats("Pixel 6", false));
    let mut monitor = scripted_monitor(&host, &guest);
    monitor.tick(Instant::now()).await;
    assert!(monitor.summary.time_series[0].contains_key("emu_cpu_tot_emulator-5554"));

    // Tick 2: the AVD is known and the bare-serial history moves to the AVD key.
    *host.emulators.lock().unwrap() = vec![scripted_emulator(100, 5554)];
    monitor.tick(Instant::now()).await;
    let row0 = &monitor.summary.time_series[0];
    assert!(!row0.contains_key("emu_cpu_tot_emulator-5554"), "{row0:?}");
    assert_eq!(row0.get("emu_cpu_tot_Pixel_6_emulator-5554"), Some(&50.0));

    // Later ticks have nothing left under the bare serial and must not walk the
    // history again: a bare column planted now stays where it is.
    monitor.summary.time_series[0].insert("qemu_cpu_emulator-5554".to_string(), 99.0);
    monitor.tick(Instant::now()).await;
    assert_eq!(
        monitor.summary.time_series[0].get("qemu_cpu_emulator-5554"),
        Some(&99.0),
        "the bare-serial migration ran again on a later tick"
    );
}

#[tokio::test]
async fn test_host_and_guest_queries_run_concurrently_within_tick() {
    let serial = "emulator-5554";
    let key = "Pixel_6_emulator-5554";
    let host = ScriptedHostProvider::default();
    let guest = ScriptedGuestProvider::default();
    *host.emulators.lock().unwrap() = vec![scripted_emulator(100, 5554)];
    guest.devices.lock().unwrap().insert(serial.to_string(), "device".to_string());
    guest
        .results
        .lock()
        .unwrap()
        .insert(serial.to_string(), scripted_guest_stats("Pixel 6", false));
    let mut monitor = scripted_monitor(&host, &guest);
    monitor.tick(Instant::now()).await;

    // Tick 2 (1.0s interval): 600ms host + 600ms guest fit within 1.0s when run concurrently.
    *host.sample_time.lock().unwrap() = Duration::from_millis(600);
    *guest.query_time.lock().unwrap() = Duration::from_millis(600);
    guest.results.lock().unwrap().insert(
        serial.to_string(),
        GuestStats { cpu_total: "77%".to_string(), ..scripted_guest_stats("Pixel 6", false) },
    );
    monitor.tick(Instant::now()).await;

    // Tick 3: even when the host sample itself exceeds the 1.0s deadline, a fast guest query
    // must still finish and be recorded on its own tick.
    *host.sample_time.lock().unwrap() = Duration::from_millis(1400);
    *guest.query_time.lock().unwrap() = Duration::from_millis(50);
    guest.results.lock().unwrap().insert(
        serial.to_string(),
        GuestStats { cpu_total: "88%".to_string(), ..scripted_guest_stats("Pixel 6", false) },
    );
    monitor.tick(Instant::now()).await;

    let col = format!("emu_cpu_tot_{key}");
    assert_eq!(monitor.summary.time_series[1][&col], 77.0);
    assert_eq!(monitor.summary.time_series[2][&col], 88.0);
    assert!(monitor.summary.time_series[2]["host_cpu"].is_nan());
}

#[tokio::test]
async fn test_qemu_next_group_pid_shifts_preserve_session_and_pid_reuse_resets() {
    let serial = "emulator-5554";
    let host = ScriptedHostProvider::default();
    let guest = ScriptedGuestProvider::default();
    let group_info =
        |primary_pid: u32, start_time: u64, pids: Vec<u32>| netsim::EmuGroupNetsimInfo {
            serial: serial.to_string(),
            primary_pid,
            primary_start_time: start_time,
            pids,
            avd_id: Some("Pixel_6".to_string()),
            display_name: Some("Pixel 6".to_string()),
            ..Default::default()
        };

    // Tick 1: Launcher PID 100 starts first while booting.
    *host.emulators.lock().unwrap() = vec![scripted_emulator(100, 5554)];
    host.emu_groups.lock().unwrap().insert(serial.to_string(), group_info(100, 1000, vec![100]));
    guest.devices.lock().unwrap().insert(serial.to_string(), "device".to_string());
    guest.results.lock().unwrap().insert(serial.to_string(), scripted_guest_stats("Pixel 6", true));
    let mut monitor = scripted_monitor(&host, &guest);
    monitor.tick(Instant::now()).await;
    let initial_first_seen = monitor.device_states[serial].first_seen_time;
    assert!(initial_first_seen.is_some());

    // Tick 2: Worker PID 101 spawns inside the same QEMU-next group and finishes boot.
    *host.emulators.lock().unwrap() = vec![scripted_emulator(101, 5554)];
    host.emu_groups
        .lock()
        .unwrap()
        .insert(serial.to_string(), group_info(101, 1001, vec![100, 101]));
    guest
        .results
        .lock()
        .unwrap()
        .insert(serial.to_string(), scripted_guest_stats("Pixel 6", false));
    monitor.tick(Instant::now()).await;
    assert_eq!(monitor.cached_model(serial), Some("Pixel 6"));
    assert_eq!(monitor.device_states[serial].first_seen_time, initial_first_seen);
    assert!(monitor.device_states[serial].boot_completed);
    monitor.prev_stats.insert(format!("{serial}_real"), 12.5);

    // Tick 3: Worker 101 exits first during shutdown; launcher 100 survives while adb reports offline.
    *host.emulators.lock().unwrap() = vec![scripted_emulator(100, 5554)];
    host.emu_groups.lock().unwrap().insert(serial.to_string(), group_info(100, 1000, vec![100]));
    guest.devices.lock().unwrap().insert(serial.to_string(), "offline".to_string());
    guest
        .results
        .lock()
        .unwrap()
        .insert(serial.to_string(), GuestStats::unavailable("", false, "offline"));
    monitor.tick(Instant::now()).await;
    assert_eq!(monitor.cached_model(serial), Some("Pixel 6"));
    assert!(monitor.device_states[serial].boot_completed);

    // Tick 4: Launcher 100 finishes exiting and adb drops the serial -> [DISCONNECTED] card stays visible.
    host.emulators.lock().unwrap().clear();
    host.emu_groups.lock().unwrap().clear();
    guest.devices.lock().unwrap().clear();
    monitor.tick(Instant::now()).await;
    let mut ts = HashMap::new();
    let ui = monitor.process_guest_results(&mut ts);
    assert!(
        ui.get(serial).is_some_and(|c| c.is_disconnected && c.model == "Pixel 6"),
        "QEMU-next worker->launcher shutdown shift wiped [DISCONNECTED] card: {ui:?}"
    );

    // Tick 5: A new emulator reuses PID 100 with a newer start_time -> state and prev_stats reset.
    *host.emulators.lock().unwrap() = vec![scripted_emulator(100, 5554)];
    host.emu_groups.lock().unwrap().insert(serial.to_string(), group_info(100, 2000, vec![100]));
    guest.devices.lock().unwrap().insert(serial.to_string(), "device".to_string());
    guest.results.lock().unwrap().insert(serial.to_string(), scripted_guest_stats("Pixel 8", true));
    monitor.tick(Instant::now()).await;
    assert_eq!(monitor.cached_model(serial), Some("Pixel 8"));
    assert!(!monitor.device_states[serial].boot_completed);
    assert!(!monitor.prev_stats.contains_key(&format!("{serial}_real")));
}

#[tokio::test]
async fn test_booted_device_offline_and_truncated_batch_preserve_boot_state() {
    let serial = "emulator-5554";
    let host = ScriptedHostProvider::default();
    let guest = ScriptedGuestProvider::default();
    *host.emulators.lock().unwrap() = vec![scripted_emulator(100, 5554)];
    guest.devices.lock().unwrap().insert(serial.to_string(), "device".to_string());
    guest
        .results
        .lock()
        .unwrap()
        .insert(serial.to_string(), scripted_guest_stats("Pixel 6", false));
    let mut monitor = scripted_monitor(&host, &guest);
    monitor.tick(Instant::now()).await;
    assert!(monitor.device_states[serial].boot_completed);

    // RealGuestProvider must preserve is_booting=false when a booted device goes offline.
    let offline_stats = guest::RealGuestProvider::default()
        .get_guest_stats(serial, "Pixel 6", false, "offline")
        .await;
    assert!(!offline_stats.is_booting, "offline stats reset is_booting to true");

    // An already-booted device going offline must not flash [RECORDING BOOT STATS].
    guest.devices.lock().unwrap().insert(serial.to_string(), "offline".to_string());
    guest.results.lock().unwrap().insert(serial.to_string(), offline_stats);
    monitor.tick(Instant::now()).await;
    let mut ts = HashMap::new();
    let ui = monitor.process_guest_results(&mut ts);
    assert!(
        !ui[serial].recording_boot_stats,
        "booted device going offline showed [RECORDING BOOT STATS]: {:?}",
        ui[serial]
    );
    assert!(monitor.device_states[serial].first_seen_time.is_none());

    // A booting device past the 900s boot window stops showing [RECORDING BOOT STATS].
    let boot_serial = "emulator-5556";
    guest.devices.lock().unwrap().insert(boot_serial.to_string(), "device".to_string());
    guest
        .results
        .lock()
        .unwrap()
        .insert(boot_serial.to_string(), scripted_guest_stats("Pixel 7", true));
    monitor.tick(Instant::now()).await;
    monitor.device_states.get_mut(boot_serial).unwrap().first_seen_time =
        Some(Instant::now() - Duration::from_secs(MAX_BOOT_LOG_WINDOW_SECS + 5));
    monitor.tick(Instant::now()).await;
    let ui_after_window = monitor.process_guest_results(&mut ts);
    assert!(!ui_after_window[boot_serial].recording_boot_stats);
}

#[tokio::test]
async fn test_modelless_disconnect_evicts_and_host_only_or_replaced_emus_stay_isolated() {
    let serial = "emulator-5554";
    let host = ScriptedHostProvider::default();
    let guest = ScriptedGuestProvider::default();

    // Part 1: Offline device without cached model disconnects; after >5s eviction and
    // >120s display window, device_states and serial_pids must be cleaned up.
    *host.emulators.lock().unwrap() =
        vec![EmulatorProcess { avd_name: None, ..scripted_emulator(100, 5554) }];
    guest.devices.lock().unwrap().insert(serial.to_string(), "offline".to_string());
    guest
        .results
        .lock()
        .unwrap()
        .insert(serial.to_string(), GuestStats::unavailable("", true, "offline"));
    let mut monitor = scripted_monitor(&host, &guest);
    monitor.tick(Instant::now()).await;
    assert_eq!(monitor.summary.time_series[0].get("qemu_cpu_emulator-5554"), Some(&100.0));

    host.emulators.lock().unwrap().clear();
    guest.devices.lock().unwrap().clear();
    monitor.tick(Instant::now()).await;
    if let Some(st) = monitor.device_states.get_mut(serial) {
        st.disconnect_since = Some(Instant::now() - Duration::from_secs(600));
        st.last_seen_time = Some(Instant::now() - Duration::from_secs(600));
    }
    monitor.tick(Instant::now()).await;
    assert!(
        !monitor.device_states.contains_key(serial),
        "model-less disconnected serial leaked in device_states: {:?}",
        monitor.device_states
    );

    // Part 2: Unrelated replacement emulator PID 200 (Pixel_8) on the same port must NOT
    // absorb PID 100's bare-serial history into Pixel_8_emulator-5554, and host-only
    // emulators must appear in summary.device_names.
    *host.emulators.lock().unwrap() = vec![EmulatorProcess {
        pid: 200,
        port: Some(5554),
        avd_name: Some("Pixel_8".to_string()),
        cpu_usage: 55.0,
        ram_mb: 1024.0,
        threads: 10,
        context_switches: 0,
        gpu_load: None,
    }];
    monitor.tick(Instant::now()).await;
    assert_eq!(
        monitor.summary.time_series[0].get("qemu_cpu_emulator-5554"),
        Some(&100.0),
        "earlier PID 100 bare-serial metrics were wrongly migrated into replacement PID 200"
    );
    assert!(!monitor.summary.time_series[0].contains_key("qemu_cpu_Pixel_8_emulator-5554"));
    assert_eq!(
        monitor.summary.device_names.get("Pixel_8_emulator-5554").map(String::as_str),
        Some("Pixel_8"),
        "host-only emulator missing from summary.device_names: {:?}",
        monitor.summary.device_names
    );
}

#[tokio::test]
async fn test_dashboard_pending_guest_avd_retention_thermal_zero_and_non_leading_na() {
    let serial = "emulator-5554";
    let host = ScriptedHostProvider::default();
    let guest = ScriptedGuestProvider::default();

    // Tick 1: host has Pixel_6 (PID 100, port 5554), adb has not listed it yet.
    *host.emulators.lock().unwrap() = vec![scripted_emulator(100, 5554)];
    let mut monitor = scripted_monitor(&host, &guest);
    monitor.interval = 0.2;
    monitor.tick(Instant::now()).await;

    // Tick 2: emulator-5554 appears in adb, but its first guest query takes 1500ms (> 200ms).
    guest.devices.lock().unwrap().insert(serial.to_string(), "device".to_string());
    *guest.query_time.lock().unwrap() = Duration::from_millis(1500);
    guest.results.lock().unwrap().insert(serial.to_string(), scripted_guest_stats("Pixel 6", true));
    monitor.tick(Instant::now()).await;
    let mut ts = HashMap::new();
    let pending_ui = monitor.process_guest_results(&mut ts);
    let mut prev_stats = HashMap::new();
    let online = HashMap::new();
    let pending_dash = ui::build_dashboard(ui::DashboardInput {
        host_stats: &monitor.stats,
        guest_results: &pending_ui,
        prev_stats: &mut prev_stats,
        iter_count: 2,
        term_width: 110,
        is_once: false,
        hardware_specs: "Specs",
        force_clear: false,
        online_indicator_until: &online,
        netsim_snapshot: None,
        host_timed_out: false,
    });
    assert!(
        !pending_dash.contains("No devices connected"),
        "connected emulator with in-flight initial query hid guest card:\n{pending_dash}"
    );
    assert!(pending_dash.contains("GUEST SYSTEM (Pixel_6)"), "{pending_dash}");
    assert!(pending_dash.contains("Calculating..."), "{pending_dash}");
    assert!(pending_dash.contains("Host QEMU CPU"), "{pending_dash}");
    for task in monitor.active_guest_tasks.values() {
        task.abort();
    }
    monitor.active_guest_tasks.clear();

    // Tick 3: guest query finishes quickly -> model resolved to "Pixel 6".
    *guest.query_time.lock().unwrap() = Duration::ZERO;
    guest
        .results
        .lock()
        .unwrap()
        .insert(serial.to_string(), scripted_guest_stats("Pixel 6", false));
    monitor.tick(Instant::now()).await;

    // Tick 4: QEMU process exits while adb still reports offline -> header retains Pixel_6.
    host.emulators.lock().unwrap().clear();
    guest.devices.lock().unwrap().insert(serial.to_string(), "offline".to_string());
    guest
        .results
        .lock()
        .unwrap()
        .insert(serial.to_string(), GuestStats::unavailable("Pixel 6", false, "offline"));
    monitor.tick(Instant::now()).await;
    let offline_ui = monitor.process_guest_results(&mut ts);
    let offline_dash = ui::build_dashboard(ui::DashboardInput {
        host_stats: &monitor.stats,
        guest_results: &offline_ui,
        prev_stats: &mut prev_stats,
        iter_count: 4,
        term_width: 110,
        is_once: false,
        hardware_specs: "Specs",
        force_clear: false,
        online_indicator_until: &online,
        netsim_snapshot: None,
        host_timed_out: false,
    });
    assert!(
        offline_dash.contains("GUEST SYSTEM (Pixel_6 | Pixel 6)"),
        "offline card after QEMU exit lost AVD name:\n{offline_dash}"
    );

    // Tick 5: adb drops emulator-5554 while a new emulator (Pixel_9) starts on port 5554.
    // The [DISCONNECTED] card must keep Pixel_6 and NOT attach Pixel_9's live QEMU stats.
    guest.devices.lock().unwrap().clear();
    *host.emulators.lock().unwrap() = vec![EmulatorProcess {
        pid: 999,
        port: Some(5554),
        avd_name: Some("Pixel_9".to_string()),
        cpu_usage: 88.0,
        ram_mb: 4096.0,
        threads: 20,
        context_switches: 0,
        gpu_load: Some(45.0),
    }];
    monitor.tick(Instant::now()).await;
    let disc_ui = monitor.process_guest_results(&mut ts);
    monitor.stats.thermal_temp = Some(0.0);
    let disc_dash = ui::build_dashboard(ui::DashboardInput {
        host_stats: &monitor.stats,
        guest_results: &disc_ui,
        prev_stats: &mut prev_stats,
        iter_count: 5,
        term_width: 110,
        is_once: false,
        hardware_specs: "Specs",
        force_clear: false,
        online_indicator_until: &online,
        netsim_snapshot: None,
        host_timed_out: false,
    });
    assert!(
        disc_dash.contains("GUEST SYSTEM (Pixel_6 | Pixel 6)"),
        "disconnected card lost AVD name or collided with new emulator:\n{disc_dash}"
    );
    assert!(!disc_dash.contains("Pixel_9"), "{disc_dash}");
    assert!(!disc_dash.contains("88.0%"), "{disc_dash}");
    let temp_line = disc_dash.lines().find(|l| l.contains("Host Thermal Temperature")).unwrap();
    assert!(!temp_line.contains("0.0°C") && temp_line.contains("N/A"), "{temp_line}");

    // Non-leading "N/A" inside parentheses is NOT a placeholder, while leading "N/A" is.
    let mut disk_guest = GuestUiStats::from_guest_stats(
        &GuestStats {
            shell_failed: false,
            data_space: Some("25% (N/A used/N/A avail)".to_string()),
            ..scripted_guest_stats("Pixel 6", false)
        },
        false,
    );
    disk_guest.cpu_adjusted = "N/A (offline)".to_string();
    let disk_dash = ui::build_dashboard(ui::DashboardInput {
        host_stats: &HostStats::initial(),
        guest_results: &HashMap::from([(serial.to_string(), disk_guest)]),
        prev_stats: &mut prev_stats,
        iter_count: 1,
        term_width: 110,
        is_once: true,
        hardware_specs: "Specs",
        force_clear: true,
        online_indicator_until: &online,
        netsim_snapshot: None,
        host_timed_out: false,
    });
    let disk_line = disk_dash.lines().find(|l| l.contains("Guest Disk Space")).unwrap();
    assert!(
        disk_line.contains("\x1b[92m[█████"),
        "25% (N/A used/N/A avail) should render a green 25% bar, got: {disk_line:?}"
    );
    let adj_line = disk_dash.lines().find(|l| l.contains("Adjusted CPU Load")).unwrap();
    assert!(adj_line.contains("\x1b[96m"), "N/A (offline) must remain cyan: {adj_line:?}");

    // Boot log formatting without parenthetical RAM must not emit an unmatched ')'.
    let mut boot_summary = summary::SessionSummary::new();
    let mut boot_state = DeviceState::default();
    let mut bare_ram_stats = scripted_guest_stats("Pixel 6", true);
    bare_ram_stats.ram = "50.0%".to_string();
    assert!(record_boot_log_if_due(
        &mut boot_summary,
        &mut boot_state,
        "Pixel_6_emulator-5554",
        &bare_ram_stats,
        true,
        "device",
    ));
    let (_, log_str) = &boot_summary.boot_logs["Pixel_6_emulator-5554"][0];
    assert_eq!(
        log_str.chars().filter(|&c| c == '(').count(),
        log_str.chars().filter(|&c| c == ')').count(),
        "unbalanced parentheses in boot log: {log_str}"
    );
}

#[tokio::test]
async fn test_non_finite_interval_time_series_cap_and_sudo_adb_resolution() {
    for bad_interval in [f64::NAN, f64::INFINITY, f64::NEG_INFINITY] {
        let args = Args {
            no_summary: true,
            interval: bad_interval,
            headless: true,
            auto_save_interval: 0,
            no_netsim_log: true,
            ..Args::default()
        };
        let mut monitor = Monitor::new(
            ScriptedHostProvider::default(),
            ScriptedGuestProvider::default(),
            args,
            "Specs".to_string(),
        );
        let t0 = Instant::now();
        monitor.tick(t0).await;
        monitor.tick(t0 + Duration::from_millis(10)).await;
        assert_eq!(monitor.interval, 2.0, "non-finite interval was not sanitized: {bad_interval}");
        if let Some(earlier) = monitor.loop_start_time.checked_sub(Duration::from_secs(1)) {
            monitor.tick(earlier).await;
        }
    }

    // Non-TTY stdout must never enter/leave the alternate screen.
    let interactive_args =
        Args { no_summary: true, auto_save_interval: 0, no_netsim_log: true, ..Args::default() };
    assert!(!should_use_alternate_screen_with_tty(&interactive_args, false));
    assert!(should_use_alternate_screen_with_tty(&interactive_args, true));
    let mut headless_args = interactive_args.clone();
    headless_args.headless = true;
    assert!(!should_use_alternate_screen_with_tty(&headless_args, true));

    // Time-series buffers must stay bounded at MAX_TIME_SERIES_LEN (43,200) in sync.
    let mut cap_monitor = Monitor::new(
        ScriptedHostProvider::default(),
        ScriptedGuestProvider::default(),
        headless_args,
        "Specs".to_string(),
    );
    for i in 0..MAX_TIME_SERIES_LEN {
        cap_monitor.summary.time_series.push(HashMap::from([("time".to_string(), i as f32)]));
        cap_monitor
            .summary
            .time_series_str
            .push(BTreeMap::from([("netsim_daemon_state".to_string(), format!("row_{i}"))]));
    }
    cap_monitor.tick(Instant::now()).await;
    assert_eq!(cap_monitor.summary.time_series.len(), MAX_TIME_SERIES_LEN);
    assert_eq!(cap_monitor.summary.time_series_str.len(), MAX_TIME_SERIES_LEN);
    assert_eq!(cap_monitor.summary.time_series[0].get("time"), Some(&1.0));
    assert_eq!(
        cap_monitor.summary.time_series_str[0].get("netsim_daemon_state").map(String::as_str),
        Some("row_1")
    );

    // Sudo user validation, passwd home resolution, SDK fallback, and sudo -n -u prefix.
    assert_eq!(guest::validate_sudo_user(Some("alice_dev-1.test")), Some("alice_dev-1.test"));
    for bad_user in [None, Some(""), Some("root"), Some("-u"), Some("alice;id"), Some("a/b")] {
        assert_eq!(guest::validate_sudo_user(bad_user), None, "accepted {bad_user:?}");
    }
    let passwd = "# comment\nroot:x:0:0:root:/root:/bin/bash\nalice:x:1000:1000:Alice:/home/alice:/bin/zsh\n";
    assert_eq!(guest::parse_passwd_home(passwd, "alice").as_deref(), Some("/home/alice"));
    assert_eq!(guest::parse_passwd_home(passwd, "missing"), None);
    let sudo_adb =
        guest::resolve_adb_path_with_sudo(None, None, Some("/root"), Some("/home/alice"), &|p| {
            p == "/home/alice/Android/Sdk/platform-tools/adb"
        });
    assert_eq!(sudo_adb.as_deref(), Some("/home/alice/Android/Sdk/platform-tools/adb"));
    assert_eq!(
        guest::adb_invocation(
            std::ffi::OsStr::new("/home/alice/Android/Sdk/platform-tools/adb"),
            Some("alice"),
        ),
        (
            std::ffi::OsString::from("sudo"),
            vec![
                std::ffi::OsString::from("-n"),
                std::ffi::OsString::from("-u"),
                std::ffi::OsString::from("alice"),
                std::ffi::OsString::from("--"),
                std::ffi::OsString::from("/home/alice/Android/Sdk/platform-tools/adb"),
            ]
        )
    );
    assert_eq!(
        guest::adb_invocation(std::ffi::OsStr::new("/usr/bin/adb"), Some("-bad")),
        (std::ffi::OsString::from("/usr/bin/adb"), vec![])
    );
    // Leading-dash and VAR=val-shaped paths remain protected after `--`.
    let (_, var_args) = guest::adb_invocation(std::ffi::OsStr::new("./PATH=evil"), Some("alice"));
    assert_eq!(
        var_args,
        vec![
            std::ffi::OsString::from("-n"),
            std::ffi::OsString::from("-u"),
            std::ffi::OsString::from("alice"),
            std::ffi::OsString::from("--"),
            std::ffi::OsString::from("./PATH=evil"),
        ]
    );
}

#[tokio::test]
async fn test_quickboot_replacement_and_pending_booted_device_skip_bogus_boot_window() {
    let serial = "emulator-5554";
    let host = ScriptedHostProvider::default();
    let guest = ScriptedGuestProvider::default();

    // Tick 1: Emulator A (Pixel_6, PID 100) runs and is booted.
    *host.emulators.lock().unwrap() = vec![scripted_emulator(100, 5554)];
    guest.devices.lock().unwrap().insert(serial.to_string(), "device".to_string());
    guest
        .results
        .lock()
        .unwrap()
        .insert(serial.to_string(), scripted_guest_stats("Pixel 6", false));
    let mut monitor = scripted_monitor(&host, &guest);
    monitor.interval = 0.2;
    monitor.tick(Instant::now()).await;

    // Tick 2: Quickboot replacement Emulator B (Pixel_8, PID 200, already booted) takes over
    // port 5554 while a booted USB phone also connects; initial guest queries exceed 200ms.
    let usb_serial = "HT4A12345678";
    *host.emulators.lock().unwrap() = vec![EmulatorProcess {
        avd_name: Some("Pixel_8".to_string()),
        ..scripted_emulator(200, 5554)
    }];
    guest.devices.lock().unwrap().insert(usb_serial.to_string(), "device".to_string());
    *guest.query_time.lock().unwrap() = Duration::from_millis(500);
    guest
        .results
        .lock()
        .unwrap()
        .insert(serial.to_string(), scripted_guest_stats("Pixel 8", false));
    guest
        .results
        .lock()
        .unwrap()
        .insert(usb_serial.to_string(), scripted_guest_stats("Pixel 9 Pro", false));
    monitor.tick(Instant::now()).await;
    let mut ts = HashMap::new();
    let pending_ui = monitor.process_guest_results(&mut ts);
    assert!(
        !pending_ui[serial].recording_boot_stats && !pending_ui[usb_serial].recording_boot_stats,
        "Pending initial query on online devices flashed [RECORDING BOOT STATS]: {pending_ui:?}"
    );
    for task in monitor.active_guest_tasks.values() {
        task.abort();
    }
    monitor.active_guest_tasks.clear();

    // Tick 3: Initial guest queries finish with is_booting = false -> no bogus 300s window.
    *guest.query_time.lock().unwrap() = Duration::ZERO;
    monitor.tick(Instant::now()).await;

    assert!(
        monitor.device_states[serial].boot_finished_time.is_none(),
        "Quickboot replacement falsely started 300s post-boot window: {:?}",
        monitor.device_states[serial]
    );
    assert!(
        monitor.summary.boot_logs.get("Pixel_8_emulator-5554").is_none_or(|v| v.is_empty()),
        "Quickboot replacement recorded bogus Boot Progression Log: {:?}",
        monitor.summary.boot_logs
    );

    // Tick 4-5: An already-booted phone transitioning unauthorized -> device also skips boot window.
    let unauth_serial = "USB987654321";
    guest.devices.lock().unwrap().insert(unauth_serial.to_string(), "unauthorized".to_string());
    guest
        .results
        .lock()
        .unwrap()
        .insert(unauth_serial.to_string(), GuestStats::unavailable("", true, "unauthorized"));
    monitor.tick(Instant::now()).await;
    guest.devices.lock().unwrap().insert(unauth_serial.to_string(), "device".to_string());
    guest
        .results
        .lock()
        .unwrap()
        .insert(unauth_serial.to_string(), scripted_guest_stats("Pixel 9", false));
    monitor.tick(Instant::now()).await;
    assert!(monitor.device_states[unauth_serial].boot_finished_time.is_none());
    assert!(monitor.summary.boot_logs.get(unauth_serial).is_none_or(|v| v.is_empty()));
}

#[tokio::test]
async fn test_qemu_next_fishtank_shutdown_shift_preserves_session_and_rejects_recycled_member() {
    let serial = "emulator-5554";
    let host = ScriptedHostProvider::default();
    let guest = ScriptedGuestProvider::default();
    let group_info_with_members =
        |primary_pid: u32, start_time: u64, members: &[(u32, u64)]| netsim::EmuGroupNetsimInfo {
            serial: serial.to_string(),
            primary_pid,
            primary_start_time: start_time,
            pids: members.iter().map(|&(p, _)| p).collect(),
            member_start_times: members.iter().copied().collect(),
            avd_id: Some("Pixel_6".to_string()),
            display_name: Some("Pixel 6".to_string()),
            ..Default::default()
        };

    // Tick 1: QEMU-next running with launcher=100 (st=1000), worker=101 (st=1001, primary),
    // fishtank GUI=102 (st=1002, spawned 1s after worker).
    *host.emulators.lock().unwrap() = vec![scripted_emulator(101, 5554)];
    host.emu_groups.lock().unwrap().insert(
        serial.to_string(),
        group_info_with_members(101, 1001, &[(100, 1000), (101, 1001), (102, 1002)]),
    );
    guest.devices.lock().unwrap().insert(serial.to_string(), "device".to_string());
    guest
        .results
        .lock()
        .unwrap()
        .insert(serial.to_string(), scripted_guest_stats("Pixel 6", false));
    let mut monitor = scripted_monitor(&host, &guest);
    monitor.tick(Instant::now()).await;
    assert_eq!(monitor.cached_model(serial), Some("Pixel 6"));

    // Tick 2: Worker 101 exits first; fishtank 102 (st=1002 > 1001, no -avd flag) survives
    // as sole primary while adb reports offline.
    *host.emulators.lock().unwrap() =
        vec![EmulatorProcess { avd_name: None, ..scripted_emulator(102, 5554) }];
    host.emu_groups.lock().unwrap().insert(
        serial.to_string(),
        group_info_with_members(102, 1002, &[(100, 1000), (102, 1002)]),
    );
    guest.devices.lock().unwrap().insert(serial.to_string(), "offline".to_string());
    guest
        .results
        .lock()
        .unwrap()
        .insert(serial.to_string(), GuestStats::unavailable("", false, "offline"));
    monitor.tick(Instant::now()).await;
    assert_eq!(monitor.cached_model(serial), Some("Pixel 6"));
    assert!(monitor.device_states[serial].boot_completed);
    assert!(
        !monitor.summary.device_names.contains_key(serial),
        "Surviving fishtank created spurious bare-serial summary entry: {:?}",
        monitor.summary.device_names
    );

    // Tick 3: Launcher 100 and fishtank 102 exit and adb drops serial -> [DISCONNECTED] stays.
    host.emulators.lock().unwrap().clear();
    host.emu_groups.lock().unwrap().clear();
    guest.devices.lock().unwrap().clear();
    monitor.tick(Instant::now()).await;
    let mut ts = HashMap::new();
    let ui = monitor.process_guest_results(&mut ts);
    assert!(
        ui.get(serial).is_some_and(|c| c.is_disconnected && c.model == "Pixel 6"),
        "QEMU-next worker->fishtank shutdown shift lost [DISCONNECTED] card: {ui:?}"
    );

    // Tick 4: A new QEMU-next session reuses PID 102 as launcher (st=2000 != 1002) -> resets.
    *host.emulators.lock().unwrap() = vec![scripted_emulator(301, 5554)];
    host.emu_groups.lock().unwrap().insert(
        serial.to_string(),
        group_info_with_members(301, 2001, &[(102, 2000), (301, 2001)]),
    );
    guest.devices.lock().unwrap().insert(serial.to_string(), "device".to_string());
    guest.results.lock().unwrap().insert(serial.to_string(), scripted_guest_stats("Pixel 8", true));
    monitor.tick(Instant::now()).await;
    assert_eq!(monitor.cached_model(serial), Some("Pixel 8"));
    assert!(!monitor.device_states[serial].boot_completed);
}

#[tokio::test]
async fn test_physical_and_bare_serial_summary_names_refresh_past_unknown_and_res_na() {
    let usb_serial = "HT4A12345678";
    let emu_serial = "emulator-5554";
    let host = ScriptedHostProvider::default();
    let guest = ScriptedGuestProvider::default();

    // Tick 1: USB phone starts as unauthorized ("Unknown (unauthorized)"), while an AVD
    // emulator resolves its real model.
    *host.emulators.lock().unwrap() = vec![scripted_emulator(100, 5554)];
    guest.devices.lock().unwrap().insert(usb_serial.to_string(), "unauthorized".to_string());
    guest.devices.lock().unwrap().insert(emu_serial.to_string(), "device".to_string());
    guest
        .results
        .lock()
        .unwrap()
        .insert(usb_serial.to_string(), GuestStats::unavailable("", true, "unauthorized"));
    guest.results.lock().unwrap().insert(
        emu_serial.to_string(),
        scripted_guest_stats("Pixel 6 | Android 15 (API 35) | Build: AP4A | Res: 1080x2400", false),
    );
    let mut monitor = scripted_monitor(&host, &guest);
    monitor.tick(Instant::now()).await;

    // Tick 2: USB phone is authorized during early boot ("Res: N/A"), while emulator receives
    // an "Unknown (offline)" placeholder that must NOT overwrite its resolved model.
    guest.devices.lock().unwrap().insert(usb_serial.to_string(), "device".to_string());
    guest.devices.lock().unwrap().insert(emu_serial.to_string(), "offline".to_string());
    guest.results.lock().unwrap().insert(
        usb_serial.to_string(),
        scripted_guest_stats("Pixel 9 Pro | Android 16 (API 36) | Build: BP2A | Res: N/A", true),
    );
    guest
        .results
        .lock()
        .unwrap()
        .insert(emu_serial.to_string(), GuestStats::unavailable("", false, "offline"));
    monitor.tick(Instant::now()).await;
    assert_eq!(
        monitor.summary.device_names.get(usb_serial).map(String::as_str),
        Some("HT4A12345678 | Pixel 9 Pro | Android 16 (API 36) | Build: BP2A | Res: N/A")
    );
    assert_eq!(
        monitor.summary.device_names.get("Pixel_6_emulator-5554").map(String::as_str),
        Some("Pixel_6 | Pixel 6 | Android 15 (API 35) | Build: AP4A | Res: 1080x2400")
    );

    // Tick 3: WindowManager comes up on USB phone -> "Res: 1280x2856" replaces "Res: N/A".
    guest.results.lock().unwrap().insert(
        usb_serial.to_string(),
        scripted_guest_stats(
            "Pixel 9 Pro | Android 16 (API 36) | Build: BP2A | Res: 1280x2856",
            false,
        ),
    );
    monitor.tick(Instant::now()).await;
    assert_eq!(
        monitor.summary.device_names.get(usb_serial).map(String::as_str),
        Some("HT4A12345678 | Pixel 9 Pro | Android 16 (API 36) | Build: BP2A | Res: 1280x2856")
    );
}

#[tokio::test]
async fn test_stale_adb_offline_entry_does_not_poison_boot_window_or_bare_keys() {
    let serial = "emulator-5554";
    let host = ScriptedHostProvider::default();
    let guest = ScriptedGuestProvider::default();

    // Tick 1: Stale killed emulator entry sits in `adb devices` as offline with no host QEMU.
    guest.devices.lock().unwrap().insert(serial.to_string(), "offline".to_string());
    guest
        .results
        .lock()
        .unwrap()
        .insert(serial.to_string(), GuestStats::unavailable("", true, "offline"));
    let mut monitor = scripted_monitor(&host, &guest);
    monitor.tick(Instant::now()).await;
    assert!(
        monitor.device_states[serial].first_seen_time.is_none(),
        "Stale offline entry without host QEMU prematurely locked first_seen_time"
    );

    // Tick 2: User launches cold-booting Pixel_8 (PID 200) on port 5554.
    *host.emulators.lock().unwrap() = vec![EmulatorProcess {
        avd_name: Some("Pixel_8".to_string()),
        ..scripted_emulator(200, 5554)
    }];
    guest.devices.lock().unwrap().insert(serial.to_string(), "device".to_string());
    guest.results.lock().unwrap().insert(serial.to_string(), scripted_guest_stats("Pixel 8", true));
    monitor.tick(Instant::now()).await;

    let logs = monitor.summary.boot_logs.get("Pixel_8_emulator-5554");
    assert!(
        logs.is_some_and(|v| !v.is_empty() && v[0].0 == "+0s"),
        "Cold-booting emulator after stale offline entry failed to record +0s boot log: {logs:?}"
    );
    assert!(
        !monitor.summary.time_series[0].contains_key("emu_cpu_tot_Pixel_8_emulator-5554"),
        "Stale pre-launch offline row was wrongly migrated into Pixel_8_emulator-5554: {:?}",
        monitor.summary.time_series[0]
    );
}

#[tokio::test]
async fn test_transient_initial_shell_failure_and_truncated_batch_do_not_corrupt_boot_tracking() {
    // Verify guest::build_online_guest_stats only sets boot_state_known when sys.boot_completed
    // was actually parsed from MODEL_INFO_SCRIPT or section 3 of BATCH_STATS_SCRIPT.
    let failed = guest::build_online_guest_stats("", true, None, None);
    assert!(!failed.boot_state_known);
    let truncated = guest::build_online_guest_stats(
        "Pixel 8 | Android 15 (API 35) | Build: B | Res: 1080x2400",
        true,
        None,
        Some("MemTotal: 4000000 kB\nMemAvailable: 2000000 kB\n"),
    );
    assert!(!truncated.boot_state_known);
    let model_only = guest::build_online_guest_stats(
        "",
        true,
        Some("Pixel 8|!|15|!|35|!|BP1A|!|Physical size: 1080x2400|!|1"),
        None,
    );
    assert!(model_only.boot_state_known);
    assert!(!model_only.is_booting);

    #[derive(Default)]
    struct TransientFailGuestProvider {
        calls: Mutex<usize>,
    }
    impl provider::GuestProvider for TransientFailGuestProvider {
        async fn get_devices(&self) -> HashMap<String, String> {
            HashMap::from([("emulator-5554".to_string(), "device".to_string())])
        }
        async fn get_guest_stats(
            &self,
            _serial: &str,
            known_model: &str,
            is_booting: bool,
            _status: &str,
        ) -> GuestStats {
            let mut calls = self.calls.lock().unwrap();
            *calls += 1;
            match *calls {
                1 => guest::build_online_guest_stats(known_model, is_booting, None, None),
                2 => guest::build_online_guest_stats(
                    known_model,
                    is_booting,
                    None,
                    Some("MemTotal: 4000000 kB\nMemAvailable: 2000000 kB\n"),
                ),
                _ => scripted_guest_stats("Pixel 8", false),
            }
        }
    }

    let host = ScriptedHostProvider::default();
    *host.emulators.lock().unwrap() = vec![scripted_emulator(100, 5554)];
    let mut monitor = Monitor::new(
        host.clone(),
        TransientFailGuestProvider::default(),
        scripted_args(),
        "Specs".to_string(),
    );
    monitor.tick(Instant::now()).await;
    assert_eq!(
        monitor.device_states["emulator-5554"].is_booting, None,
        "Failed initial adb shell must leave state.is_booting unset"
    );
    monitor.tick(Instant::now()).await;
    assert_eq!(
        monitor.device_states["emulator-5554"].is_booting, None,
        "Truncated batch without sys.boot_completed must leave state.is_booting unset"
    );
    monitor.tick(Instant::now()).await;
    assert!(
        monitor.device_states["emulator-5554"].boot_finished_time.is_none(),
        "Already-booted emulator started bogus 300s post-boot window after initial shell failure: {:?}",
        monitor.device_states["emulator-5554"]
    );
    assert!(monitor.summary.boot_logs.get("Pixel_6_emulator-5554").is_none_or(|v| v.is_empty()));

    // Conversely, a genuinely cold-booting emulator whose first shell fails must NOT latch
    // boot_completed = true early; once sys.boot_completed reads 0 -> 1, it tracks post-boot.
    let guest = ScriptedGuestProvider::default();
    guest.devices.lock().unwrap().insert("emulator-5554".to_string(), "device".to_string());
    guest
        .results
        .lock()
        .unwrap()
        .insert("emulator-5554".to_string(), guest::build_online_guest_stats("", true, None, None));
    let mut cold_mon = scripted_monitor(&host, &guest);
    cold_mon.tick(Instant::now()).await;
    assert!(!cold_mon.device_states["emulator-5554"].boot_completed);
    guest
        .results
        .lock()
        .unwrap()
        .insert("emulator-5554".to_string(), scripted_guest_stats("Pixel 6", true));
    cold_mon.tick(Instant::now()).await;
    assert_eq!(cold_mon.device_states["emulator-5554"].is_booting, Some(true));
    guest
        .results
        .lock()
        .unwrap()
        .insert("emulator-5554".to_string(), scripted_guest_stats("Pixel 6", false));
    cold_mon.tick(Instant::now()).await;
    assert!(cold_mon.device_states["emulator-5554"].boot_finished_time.is_some());
}

#[tokio::test]
async fn test_bare_serial_prior_session_isolated_when_later_avd_has_initial_bare_tick() {
    let serial = "emulator-5554";
    let group_info = |pid: u32, st: u64, members: &[(u32, u64)]| netsim::EmuGroupNetsimInfo {
        serial: serial.to_string(),
        primary_pid: pid,
        primary_start_time: st,
        pids: members.iter().map(|&(p, _)| p).collect(),
        member_start_times: members.iter().copied().collect(),
        ..Default::default()
    };

    // Part 1: Host-only unnamed Emulator A (PID 100) exits without ever appearing in adb;
    // later QEMU-next Emulator B starts with 1 bare-serial launcher tick before worker Pixel_8.
    let host = ScriptedHostProvider::default();
    let guest = ScriptedGuestProvider::default();
    *host.emulators.lock().unwrap() =
        vec![EmulatorProcess { avd_name: None, cpu_usage: 95.0, ..scripted_emulator(100, 5554) }];
    host.emu_groups
        .lock()
        .unwrap()
        .insert(serial.to_string(), group_info(100, 1000, &[(100, 1000)]));
    let mut monitor = scripted_monitor(&host, &guest);
    monitor.tick(Instant::now()).await;
    host.emulators.lock().unwrap().clear();
    host.emu_groups.lock().unwrap().clear();
    monitor.tick(Instant::now()).await;

    *host.emulators.lock().unwrap() =
        vec![EmulatorProcess { avd_name: None, cpu_usage: 15.0, ..scripted_emulator(200, 5554) }];
    host.emu_groups
        .lock()
        .unwrap()
        .insert(serial.to_string(), group_info(200, 2000, &[(200, 2000)]));
    monitor.tick(Instant::now()).await;

    *host.emulators.lock().unwrap() = vec![EmulatorProcess {
        avd_name: Some("Pixel_8".to_string()),
        cpu_usage: 40.0,
        ..scripted_emulator(201, 5554)
    }];
    host.emu_groups
        .lock()
        .unwrap()
        .insert(serial.to_string(), group_info(201, 2001, &[(200, 2000), (201, 2001)]));
    monitor.tick(Instant::now()).await;

    assert_eq!(
        monitor.summary.time_series[0].get("qemu_cpu_emulator-5554"),
        Some(&95.0),
        "Host-only Emulator A's bare-serial row was stolen by Pixel_8"
    );
    assert!(!monitor.summary.time_series[0].contains_key("qemu_cpu_Pixel_8_emulator-5554"));
    assert_eq!(
        monitor.summary.time_series[2].get("qemu_cpu_Pixel_8_emulator-5554"),
        Some(&15.0),
        "Emulator B's own pre-AVD launcher tick should migrate to Pixel_8_emulator-5554"
    );
    assert!(monitor.summary.device_names.contains_key(serial));

    // Part 2: Evicted unnamed ADB session with guest stats & boot log must keep its rows
    // and boot log when a later named AVD starts with 1 bare-serial tick.
    let host2 = ScriptedHostProvider::default();
    let guest2 = ScriptedGuestProvider::default();
    *host2.emulators.lock().unwrap() =
        vec![EmulatorProcess { avd_name: None, ..scripted_emulator(300, 5554) }];
    guest2.devices.lock().unwrap().insert(serial.to_string(), "device".to_string());
    guest2
        .results
        .lock()
        .unwrap()
        .insert(serial.to_string(), scripted_guest_stats("Custom AOSP", true));
    let mut mon2 = scripted_monitor(&host2, &guest2);
    mon2.tick(Instant::now()).await;
    assert_eq!(mon2.summary.boot_logs[serial].len(), 1);

    host2.emulators.lock().unwrap().clear();
    guest2.devices.lock().unwrap().clear();
    mon2.devices.clear();
    mon2.device_states.get_mut(serial).unwrap().disconnect_since =
        Some(Instant::now() - Duration::from_secs(10));
    mon2.tick(Instant::now()).await;

    // Emulator B starts with 1 bare-serial tick (already booted), then resolves AVD Pixel_9.
    *host2.emulators.lock().unwrap() =
        vec![EmulatorProcess { avd_name: None, ..scripted_emulator(400, 5554) }];
    guest2.devices.lock().unwrap().insert(serial.to_string(), "device".to_string());
    guest2.results.lock().unwrap().insert(
        serial.to_string(),
        GuestStats { cpu_total: "22%".to_string(), ..scripted_guest_stats("Pixel 9", false) },
    );
    mon2.tick(Instant::now()).await;
    *host2.emulators.lock().unwrap() = vec![EmulatorProcess {
        avd_name: Some("Pixel_9".to_string()),
        ..scripted_emulator(400, 5554)
    }];
    mon2.tick(Instant::now()).await;

    assert_eq!(mon2.summary.time_series[0].get("emu_cpu_tot_emulator-5554"), Some(&50.0));
    assert_eq!(mon2.summary.time_series[2].get("emu_cpu_tot_Pixel_9_emulator-5554"), Some(&22.0));
    assert_eq!(mon2.summary.boot_logs[serial].len(), 1);
    assert!(mon2.summary.boot_logs.get("Pixel_9_emulator-5554").is_none_or(|v| v.is_empty()));
    assert_eq!(
        mon2.summary.device_names.get(serial).map(String::as_str),
        Some("emulator-5554 | Custom AOSP")
    );
}

#[tokio::test]
async fn test_timed_out_host_scan_does_not_mark_connecting_emulator_offline_without_host() {
    let serial = "emulator-5554";
    let host = ScriptedHostProvider::default();
    let guest = ScriptedGuestProvider::default();
    let mut monitor = scripted_monitor(&host, &guest);
    monitor.interval = 0.2;

    // Tick 1: Idle baseline.
    monitor.tick(Instant::now()).await;

    // Tick 2: Cold-booting Pixel_6 launches; adb sees `offline`, while the host scan takes
    // 500ms (> 200ms deadline) so `collect_host_sample` times out with `active_host_task` live.
    *host.sample_time.lock().unwrap() = Duration::from_millis(500);
    *host.emulators.lock().unwrap() = vec![scripted_emulator(100, 5554)];
    guest.devices.lock().unwrap().insert(serial.to_string(), "offline".to_string());
    guest
        .results
        .lock()
        .unwrap()
        .insert(serial.to_string(), GuestStats::unavailable("", true, "offline"));
    monitor.tick(Instant::now()).await;
    assert!(
        !monitor.device_states[serial].seen_offline_without_host,
        "In-flight timed-out host scan falsely set seen_offline_without_host"
    );

    // Tick 3: In-flight host scan finishes with Pixel_6 (PID 100), and adb reaches `device`.
    *host.sample_time.lock().unwrap() = Duration::ZERO;
    guest.devices.lock().unwrap().insert(serial.to_string(), "device".to_string());
    guest.results.lock().unwrap().insert(serial.to_string(), scripted_guest_stats("Pixel 6", true));
    settle(&monitor).await;
    monitor.tick(Instant::now()).await;

    assert!(
        !monitor.summary.time_series[1].contains_key("emu_cpu_tot_emulator-5554"),
        "Tick 2 bare-serial row should migrate to Pixel_6_emulator-5554 once host scan completes: {:?}",
        monitor.summary.time_series[1]
    );
}

#[tokio::test]
async fn test_online_badge_flashes_after_unauthorized_and_clears_when_non_device_or_pid_reset() {
    let usb = "HT4A12345678";
    let host = ScriptedHostProvider::default();
    let guest = ScriptedGuestProvider::default();
    guest.devices.lock().unwrap().insert(usb.to_string(), "unauthorized".to_string());
    guest
        .results
        .lock()
        .unwrap()
        .insert(usb.to_string(), GuestStats::unavailable("", true, "unauthorized"));
    let mut monitor = scripted_monitor(&host, &guest);
    monitor.tick(Instant::now()).await;
    assert!(monitor.device_states[usb].online_indicator_until.is_none());

    // Transition unauthorized -> device flashes [ONLINE].
    guest.devices.lock().unwrap().insert(usb.to_string(), "device".to_string());
    guest.results.lock().unwrap().insert(usb.to_string(), scripted_guest_stats("Pixel 9", false));
    monitor.tick(Instant::now()).await;
    assert!(
        monitor.device_states[usb].online_indicator_until.is_some(),
        "unauthorized -> device transition should trigger [ONLINE] indicator"
    );

    // Dropping back to offline within the 10s window immediately clears [ONLINE].
    guest.devices.lock().unwrap().insert(usb.to_string(), "offline".to_string());
    guest
        .results
        .lock()
        .unwrap()
        .insert(usb.to_string(), GuestStats::unavailable("Pixel 9", false, "offline"));
    monitor.tick(Instant::now()).await;
    assert!(monitor.device_states[usb].online_indicator_until.is_none());

    let mut ts = HashMap::new();
    let guest_ui = monitor.process_guest_results(&mut ts);
    let online_map: HashMap<String, Instant> = monitor
        .device_states
        .iter()
        .filter_map(|(k, v)| v.online_indicator_until.map(|t| (k.clone(), t)))
        .collect();
    let dash = ui::build_dashboard(ui::DashboardInput {
        host_stats: &monitor.stats,
        guest_results: &guest_ui,
        prev_stats: &mut HashMap::new(),
        iter_count: 3,
        term_width: 110,
        is_once: true,
        hardware_specs: "Specs",
        force_clear: true,
        online_indicator_until: &online_map,
        netsim_snapshot: None,
        host_timed_out: false,
    });
    assert!(
        !dash.contains("[ONLINE]"),
        "Offline card must not display green [ONLINE] badge:\n{dash}"
    );

    // PID reset also clears online_indicator_until and last_status.
    let mut st = DeviceState {
        online_indicator_until: Some(Instant::now() + Duration::from_secs(10)),
        last_status: Some("device".to_string()),
        ..Default::default()
    };
    st.reset_for_new_pid();
    assert!(st.online_indicator_until.is_none());
    assert!(st.last_status.is_none());
}

#[tokio::test]
async fn test_online_badge_flashes_on_pid_replacement_and_short_disconnect_reconnect() {
    let serial = "emulator-5554";
    let host = ScriptedHostProvider::default();
    let guest = ScriptedGuestProvider::default();

    // 1) Stale `adb offline` entry followed by Quickboot emulator launching as `device`.
    guest.devices.lock().unwrap().insert(serial.to_string(), "offline".to_string());
    guest
        .results
        .lock()
        .unwrap()
        .insert(serial.to_string(), GuestStats::unavailable("", true, "offline"));
    let mut monitor = scripted_monitor(&host, &guest);
    monitor.tick(Instant::now()).await;
    assert!(monitor.device_states[serial].seen_offline_without_host);

    *host.emulators.lock().unwrap() = vec![scripted_emulator(200, 5554)];
    guest.devices.lock().unwrap().insert(serial.to_string(), "device".to_string());
    guest
        .results
        .lock()
        .unwrap()
        .insert(serial.to_string(), scripted_guest_stats("Pixel 8", false));
    monitor.tick(Instant::now()).await;
    assert!(
        monitor.device_states[serial].online_indicator_until.is_some(),
        "Quickboot launch after stale offline entry should flash [ONLINE]"
    );

    // 2) Running booted emulator (PID 200) replaced directly by Quickboot emulator (PID 300).
    monitor.device_states.get_mut(serial).unwrap().online_indicator_until = None;
    *host.emulators.lock().unwrap() = vec![EmulatorProcess {
        avd_name: Some("Pixel_9".to_string()),
        ..scripted_emulator(300, 5554)
    }];
    guest
        .results
        .lock()
        .unwrap()
        .insert(serial.to_string(), scripted_guest_stats("Pixel 9", false));
    monitor.tick(Instant::now()).await;
    assert!(
        monitor.device_states[serial].online_indicator_until.is_some(),
        "Online -> online PID replacement should flash [ONLINE]"
    );

    // Replacement starting in `offline` must keep `online_indicator_until = None` until `device`.
    *host.emulators.lock().unwrap() = vec![scripted_emulator(400, 5554)];
    guest.devices.lock().unwrap().insert(serial.to_string(), "offline".to_string());
    guest
        .results
        .lock()
        .unwrap()
        .insert(serial.to_string(), GuestStats::unavailable("", true, "offline"));
    monitor.tick(Instant::now()).await;
    assert!(monitor.device_states[serial].online_indicator_until.is_none());

    // 3) Physical USB device disconnects (<= 5s, [DISCONNECTED]) and reconnects as `device`.
    let usb = "HT4A12345678";
    guest.devices.lock().unwrap().insert(usb.to_string(), "device".to_string());
    guest
        .results
        .lock()
        .unwrap()
        .insert(usb.to_string(), scripted_guest_stats("Pixel 9 Pro", false));
    monitor.tick(Instant::now()).await;
    monitor.device_states.get_mut(usb).unwrap().online_indicator_until = None;

    guest.devices.lock().unwrap().remove(usb);
    monitor.tick(Instant::now()).await;
    assert!(monitor.device_states[usb].online_indicator_until.is_none());

    guest.devices.lock().unwrap().insert(usb.to_string(), "device".to_string());
    monitor.tick(Instant::now()).await;
    assert!(
        monitor.device_states[usb].online_indicator_until.is_some(),
        "[DISCONNECTED] -> device reconnect within 5s should flash [ONLINE]"
    );
}

#[tokio::test]
async fn test_eviction_and_pid_reset_preserve_new_live_emulator_bare_key_owner() {
    let serial = "emulator-5554";
    let group_info = |pid: u32, st: u64, members: &[(u32, u64)]| netsim::EmuGroupNetsimInfo {
        serial: serial.to_string(),
        primary_pid: pid,
        primary_start_time: st,
        pids: members.iter().map(|&(p, _)| p).collect(),
        member_start_times: members.iter().copied().collect(),
        ..Default::default()
    };

    // Part 1: > 5s disconnect eviction of Emulator A while pre-ADB Emulator B owns bare key.
    let host = ScriptedHostProvider::default();
    let guest = ScriptedGuestProvider::default();
    *host.emulators.lock().unwrap() = vec![scripted_emulator(100, 5554)];
    host.emu_groups
        .lock()
        .unwrap()
        .insert(serial.to_string(), group_info(100, 1000, &[(100, 1000)]));
    guest.devices.lock().unwrap().insert(serial.to_string(), "device".to_string());
    guest
        .results
        .lock()
        .unwrap()
        .insert(serial.to_string(), scripted_guest_stats("Pixel 6", false));
    let mut monitor = scripted_monitor(&host, &guest);
    monitor.tick(Instant::now()).await;

    host.emulators.lock().unwrap().clear();
    host.emu_groups.lock().unwrap().clear();
    guest.devices.lock().unwrap().clear();
    monitor.tick(Instant::now()).await;

    *host.emulators.lock().unwrap() =
        vec![EmulatorProcess { avd_name: None, cpu_usage: 35.0, ..scripted_emulator(200, 5554) }];
    host.emu_groups
        .lock()
        .unwrap()
        .insert(serial.to_string(), group_info(200, 2000, &[(200, 2000)]));
    monitor.tick(Instant::now()).await;

    monitor.device_states.get_mut(serial).unwrap().disconnect_since =
        Some(Instant::now() - Duration::from_secs(DISCONNECT_EVICT_TIMEOUT_SECS + 1));
    *host.emulators.lock().unwrap() = vec![EmulatorProcess {
        avd_name: Some("Pixel_8".to_string()),
        cpu_usage: 60.0,
        ..scripted_emulator(201, 5554)
    }];
    host.emu_groups
        .lock()
        .unwrap()
        .insert(serial.to_string(), group_info(201, 2001, &[(200, 2000), (201, 2001)]));
    monitor.tick(Instant::now()).await;

    assert_eq!(
        monitor.summary.time_series[2].get("qemu_cpu_Pixel_8_emulator-5554"),
        Some(&35.0),
        "Emulator B's pre-AVD launcher tick was orphaned under bare serial on eviction: {:?}",
        monitor.summary.time_series[2]
    );
    assert!(!monitor.summary.device_names.contains_key(serial));

    // Part 2: <= 5s ADB reconnect of Emulator B after a pre-ADB bare-serial launcher tick.
    let host2 = ScriptedHostProvider::default();
    let guest2 = ScriptedGuestProvider::default();
    *host2.emulators.lock().unwrap() = vec![scripted_emulator(100, 5554)];
    host2
        .emu_groups
        .lock()
        .unwrap()
        .insert(serial.to_string(), group_info(100, 1000, &[(100, 1000)]));
    guest2.devices.lock().unwrap().insert(serial.to_string(), "device".to_string());
    guest2
        .results
        .lock()
        .unwrap()
        .insert(serial.to_string(), scripted_guest_stats("Pixel 6", false));
    let mut mon2 = scripted_monitor(&host2, &guest2);
    mon2.tick(Instant::now()).await;

    host2.emulators.lock().unwrap().clear();
    host2.emu_groups.lock().unwrap().clear();
    guest2.devices.lock().unwrap().clear();
    mon2.tick(Instant::now()).await;

    *host2.emulators.lock().unwrap() =
        vec![EmulatorProcess { avd_name: None, cpu_usage: 42.0, ..scripted_emulator(200, 5554) }];
    host2
        .emu_groups
        .lock()
        .unwrap()
        .insert(serial.to_string(), group_info(200, 2000, &[(200, 2000)]));
    mon2.tick(Instant::now()).await;

    *host2.emulators.lock().unwrap() = vec![EmulatorProcess {
        avd_name: Some("Pixel_8".to_string()),
        cpu_usage: 65.0,
        ..scripted_emulator(201, 5554)
    }];
    host2
        .emu_groups
        .lock()
        .unwrap()
        .insert(serial.to_string(), group_info(201, 2001, &[(200, 2000), (201, 2001)]));
    guest2.devices.lock().unwrap().insert(serial.to_string(), "device".to_string());
    guest2
        .results
        .lock()
        .unwrap()
        .insert(serial.to_string(), scripted_guest_stats("Pixel 8", false));
    mon2.tick(Instant::now()).await;

    assert_eq!(
        mon2.summary.time_series[2].get("qemu_cpu_Pixel_8_emulator-5554"),
        Some(&42.0),
        "Emulator B's pre-AVD launcher tick was orphaned on <= 5s PID reset: {:?}",
        mon2.summary.time_series[2]
    );
}

#[tokio::test]
async fn test_pre_adb_replacement_within_5s_evicts_dead_session_state() {
    #[derive(Clone, Default)]
    struct RetryAwareGuestProvider {
        devices: Arc<Mutex<HashMap<String, String>>>,
        live_model: Arc<Mutex<String>>,
        live_booting: Arc<Mutex<bool>>,
    }
    impl provider::GuestProvider for RetryAwareGuestProvider {
        async fn get_devices(&self) -> HashMap<String, String> {
            self.devices.lock().unwrap().clone()
        }
        async fn get_guest_stats(
            &self,
            _serial: &str,
            known_model: &str,
            is_booting: bool,
            status: &str,
        ) -> GuestStats {
            if status != "device" {
                return GuestStats::unavailable(known_model, is_booting, status);
            }
            let model = if guest::should_retry_model(known_model, is_booting) {
                self.live_model.lock().unwrap().clone()
            } else {
                known_model.to_string()
            };
            GuestStats {
                shell_failed: false,
                model,
                is_booting: *self.live_booting.lock().unwrap(),
                boot_state_known: true,
                cpu_total: "40%".to_string(),
                cpu_adjusted: "10.0% (over 4 cores)".to_string(),
                ram: "45.0% (1.8GB/4.0GB)".to_string(),
                data_space: Some("20% (2G used/8G avail)".to_string()),
                swap: Some("0.0 MB".to_string()),
                err_count: 0,
                data_pct: Some(20.0),
            }
        }
    }

    let serial = "emulator-5554";
    let group_info = |pid: u32, st: u64| netsim::EmuGroupNetsimInfo {
        serial: serial.to_string(),
        primary_pid: pid,
        primary_start_time: st,
        pids: vec![pid],
        member_start_times: BTreeMap::from([(pid, st)]),
        ..Default::default()
    };

    // Pre-ADB replacement within 5s followed by a slow host scan on ADB connect must keep
    // Emulator A's [DISCONNECTED] card while offline and record Emulator B's initial sample.
    let host = ScriptedHostProvider::default();
    let guest_prov = RetryAwareGuestProvider::default();
    *host.emulators.lock().unwrap() = vec![scripted_emulator(100, 5554)];
    host.emu_groups.lock().unwrap().insert(serial.to_string(), group_info(100, 1000));
    guest_prov.devices.lock().unwrap().insert(serial.to_string(), "device".to_string());
    *guest_prov.live_model.lock().unwrap() =
        "Pixel 6 | Android 15 (API 35) | Build: AP4A | Res: 1080x2400".to_string();
    *guest_prov.live_booting.lock().unwrap() = false;

    let mut monitor =
        Monitor::new(host.clone(), guest_prov.clone(), scripted_args(), "Specs".to_string());
    monitor.interval = 0.2;
    monitor.tick(Instant::now()).await;

    guest_prov.devices.lock().unwrap().clear();
    *host.emulators.lock().unwrap() = vec![EmulatorProcess {
        avd_name: Some("Pixel_8".to_string()),
        ..scripted_emulator(200, 5554)
    }];
    host.emu_groups.lock().unwrap().insert(serial.to_string(), group_info(200, 2000));
    monitor.tick(Instant::now()).await;
    let mut disc_ts = HashMap::new();
    let disc_cards = monitor.process_guest_results(&mut disc_ts);
    assert!(
        disc_cards.get(serial).is_some_and(|c| {
            c.is_disconnected
                && c.avd_name.as_deref() == Some("Pixel_6")
                && c.model.contains("Pixel 6")
        }),
        "Evicted pre-ADB replacement lost prior [DISCONNECTED] card: {disc_cards:?}"
    );

    guest_prov.devices.lock().unwrap().insert(serial.to_string(), "device".to_string());
    *guest_prov.live_model.lock().unwrap() =
        "Pixel 8 | Android 16 (API 36) | Build: BP2A | Res: 1080x2400".to_string();
    *guest_prov.live_booting.lock().unwrap() = true;
    *host.sample_time.lock().unwrap() = Duration::from_millis(350);
    monitor.tick(Instant::now()).await;
    if let Some(task) = monitor.active_host_task.take() {
        let _ = task.await;
    }

    assert_eq!(
        monitor.summary.time_series[2].get("emu_cpu_tot_Pixel_8_emulator-5554"),
        Some(&40.0),
        "Pre-ADB replacement within 5s dropped Tick 3 guest sample when host scan was slow: {:?}",
        monitor.summary.time_series[2]
    );
    assert_eq!(
        monitor.summary.device_names.get("Pixel_8_emulator-5554").map(String::as_str),
        Some("Pixel_8 | Pixel 8 | Android 16 (API 36) | Build: BP2A | Res: 1080x2400")
    );
    assert!(
        monitor
            .summary
            .boot_logs
            .get("Pixel_8_emulator-5554")
            .is_some_and(|logs| !logs.is_empty() && logs[0].0 == "+0s"),
        "Pre-ADB replacement within 5s missed +0s boot log: {:?}",
        monitor.summary.boot_logs
    );

    // Crashed pre-ADB replacement leaving `offline` in ADB must not reclaim dead Pixel_6,
    // and fresh host exit during <= 5s ADB absence must record host_process_exited.
    let host_b = ScriptedHostProvider::default();
    let guest_b = RetryAwareGuestProvider::default();
    *host_b.emulators.lock().unwrap() = vec![scripted_emulator(100, 5554)];
    host_b.emu_groups.lock().unwrap().insert(serial.to_string(), group_info(100, 1000));
    guest_b.devices.lock().unwrap().insert(serial.to_string(), "device".to_string());
    *guest_b.live_model.lock().unwrap() =
        "Pixel 6 | Android 15 (API 35) | Build: AP4A | Res: 1080x2400".to_string();
    *guest_b.live_booting.lock().unwrap() = true;
    let mut mon_b =
        Monitor::new(host_b.clone(), guest_b.clone(), scripted_args(), "Specs".to_string());
    mon_b.tick(Instant::now()).await;

    guest_b.devices.lock().unwrap().clear();
    host_b.emulators.lock().unwrap().clear();
    host_b.emu_groups.lock().unwrap().clear();
    mon_b.tick(Instant::now()).await;
    assert!(
        mon_b.device_states[serial].host_process_exited,
        "Fresh host exit during <= 5s ADB absence must mark host_process_exited"
    );

    *host_b.emulators.lock().unwrap() = vec![EmulatorProcess {
        avd_name: Some("Pixel_8".to_string()),
        ..scripted_emulator(200, 5554)
    }];
    host_b.emu_groups.lock().unwrap().insert(serial.to_string(), group_info(200, 2000));
    mon_b.tick(Instant::now()).await;

    host_b.emulators.lock().unwrap().clear();
    host_b.emu_groups.lock().unwrap().clear();
    guest_b.devices.lock().unwrap().insert(serial.to_string(), "offline".to_string());
    mon_b.tick(Instant::now()).await;

    let mut ts = HashMap::new();
    let ui_cards = mon_b.process_guest_results(&mut ts);
    assert_eq!(
        ui_cards[serial].avd_name, None,
        "Crashed replacement's stale offline entry was misattributed to dead Pixel_6: {:?}",
        ui_cards[serial]
    );
    assert!(
        !ui_cards[serial].model.contains("Pixel 6"),
        "Crashed replacement's stale offline entry inherited Pixel 6 model: {:?}",
        ui_cards[serial]
    );
}

#[tokio::test]
async fn test_host_exit_reconnect_and_offline_to_device_isolate_dead_session_and_keep_disconnected_card()
 {
    #[derive(Clone, Default)]
    struct RetryAwareGuestProvider {
        devices: Arc<Mutex<HashMap<String, String>>>,
        live_model: Arc<Mutex<String>>,
        live_booting: Arc<Mutex<bool>>,
        live_cpu: Arc<Mutex<String>>,
    }
    impl provider::GuestProvider for RetryAwareGuestProvider {
        async fn get_devices(&self) -> HashMap<String, String> {
            self.devices.lock().unwrap().clone()
        }
        async fn get_guest_stats(
            &self,
            _serial: &str,
            known_model: &str,
            is_booting: bool,
            status: &str,
        ) -> GuestStats {
            if status != "device" {
                return GuestStats::unavailable("", is_booting, status);
            }
            let model = if guest::should_retry_model(known_model, is_booting) {
                self.live_model.lock().unwrap().clone()
            } else {
                known_model.to_string()
            };
            GuestStats {
                shell_failed: false,
                model,
                is_booting: *self.live_booting.lock().unwrap(),
                boot_state_known: true,
                cpu_total: self.live_cpu.lock().unwrap().clone(),
                cpu_adjusted: "10.0% (over 4 cores)".to_string(),
                ram: "45.0% (1.8GB/4.0GB)".to_string(),
                data_space: Some("20% (2G used/8G avail)".to_string()),
                swap: Some("0.0 MB".to_string()),
                err_count: 0,
                data_pct: Some(20.0),
            }
        }
    }

    let serial = "emulator-5554";
    let group_info = |pid: u32, st: u64| netsim::EmuGroupNetsimInfo {
        serial: serial.to_string(),
        primary_pid: pid,
        primary_start_time: st,
        pids: vec![pid],
        member_start_times: BTreeMap::from([(pid, st)]),
        ..Default::default()
    };

    // Host exit + ADB removal followed within <= 5s by ADB reconnect during an in-flight
    // host scan must keep Pixel_6's [DISCONNECTED] card after an Unknown(offline) tick
    // while isolating Pixel_8's initial sample from dead Pixel_6.
    let host = ScriptedHostProvider::default();
    let guest_prov = RetryAwareGuestProvider::default();
    *host.emulators.lock().unwrap() = vec![scripted_emulator(100, 5554)];
    host.emu_groups.lock().unwrap().insert(serial.to_string(), group_info(100, 1000));
    guest_prov.devices.lock().unwrap().insert(serial.to_string(), "device".to_string());
    *guest_prov.live_model.lock().unwrap() =
        "Pixel 6 | Android 15 (API 35) | Build: AP4A | Res: 1080x2400".to_string();
    *guest_prov.live_booting.lock().unwrap() = false;
    *guest_prov.live_cpu.lock().unwrap() = "20%".to_string();

    let mut monitor =
        Monitor::new(host.clone(), guest_prov.clone(), scripted_args(), "Specs".to_string());
    monitor.interval = 0.2;
    monitor.tick(Instant::now()).await;

    host.emulators.lock().unwrap().clear();
    host.emu_groups.lock().unwrap().clear();
    guest_prov.devices.lock().unwrap().insert(serial.to_string(), "offline".to_string());
    monitor.tick(Instant::now()).await;

    guest_prov.devices.lock().unwrap().clear();
    monitor.tick(Instant::now()).await;
    let mut disc_ts = HashMap::new();
    let disc_cards = monitor.process_guest_results(&mut disc_ts);
    assert!(
        disc_cards.get(serial).is_some_and(|c| {
            c.is_disconnected
                && c.avd_name.as_deref() == Some("Pixel_6")
                && c.model.contains("Pixel 6")
        }),
        "Evicted session after Unknown(offline) tick lost [DISCONNECTED] card: {disc_cards:?}"
    );

    *host.emulators.lock().unwrap() = vec![EmulatorProcess {
        avd_name: Some("Pixel_8".to_string()),
        ..scripted_emulator(200, 5554)
    }];
    host.emu_groups.lock().unwrap().insert(serial.to_string(), group_info(200, 2000));
    *host.sample_time.lock().unwrap() = Duration::from_millis(350);
    guest_prov.devices.lock().unwrap().insert(serial.to_string(), "device".to_string());
    *guest_prov.live_model.lock().unwrap() =
        "Pixel 8 | Android 16 (API 36) | Build: BP2A | Res: 1080x2400".to_string();
    *guest_prov.live_booting.lock().unwrap() = true;
    *guest_prov.live_cpu.lock().unwrap() = "85%".to_string();
    monitor.tick(Instant::now()).await;
    assert_eq!(
        monitor.summary.time_series[3].get("emu_cpu_tot_Pixel_6_emulator-5554"),
        None,
        "Dead Pixel_6 absorbed replacement Pixel_8's 85% CPU sample on slow host scan: {:?}",
        monitor.summary.time_series[3]
    );

    *host.sample_time.lock().unwrap() = Duration::ZERO;
    while monitor.active_host_task.as_ref().is_some_and(|t| !t.is_finished()) {
        tokio::time::sleep(Duration::from_millis(1)).await;
    }
    monitor.tick(Instant::now()).await;
    assert_eq!(
        monitor.summary.time_series[3].get("emu_cpu_tot_Pixel_8_emulator-5554"),
        Some(&85.0),
        "Pixel_8's initial sample during slow host scan failed to migrate: {:?}",
        monitor.summary.time_series[3]
    );
    assert_eq!(
        monitor.summary.device_names.get("Pixel_8_emulator-5554").map(String::as_str),
        Some("Pixel_8 | Pixel 8 | Android 16 (API 36) | Build: BP2A | Res: 1080x2400")
    );

    // 'device' -> 'offline' (host exited) -> 'device' for a forwarded/remote target
    // (no local host PID) must also isolate the new session and flash [ONLINE].
    let host_b = ScriptedHostProvider::default();
    let guest_b = RetryAwareGuestProvider::default();
    *host_b.emulators.lock().unwrap() = vec![scripted_emulator(100, 5554)];
    host_b.emu_groups.lock().unwrap().insert(serial.to_string(), group_info(100, 1000));
    guest_b.devices.lock().unwrap().insert(serial.to_string(), "device".to_string());
    *guest_b.live_model.lock().unwrap() =
        "Pixel 6 | Android 15 (API 35) | Build: AP4A | Res: 1080x2400".to_string();
    *guest_b.live_booting.lock().unwrap() = false;
    *guest_b.live_cpu.lock().unwrap() = "20%".to_string();

    let mut mon_b =
        Monitor::new(host_b.clone(), guest_b.clone(), scripted_args(), "Specs".to_string());
    mon_b.tick(Instant::now()).await;
    mon_b.device_states.get_mut(serial).unwrap().online_indicator_until = None;

    host_b.emulators.lock().unwrap().clear();
    host_b.emu_groups.lock().unwrap().clear();
    guest_b.devices.lock().unwrap().insert(serial.to_string(), "offline".to_string());
    mon_b.tick(Instant::now()).await;

    guest_b.devices.lock().unwrap().insert(serial.to_string(), "device".to_string());
    *guest_b.live_model.lock().unwrap() =
        "Remote Pixel 9 | Android 16 (API 36) | Build: BP2A | Res: 1080x2400".to_string();
    *guest_b.live_cpu.lock().unwrap() = "65%".to_string();
    mon_b.tick(Instant::now()).await;

    assert!(mon_b.device_states[serial].online_indicator_until.is_some());
    assert_eq!(
        mon_b.summary.time_series[2].get("emu_cpu_tot_Pixel_6_emulator-5554"),
        None,
        "Dead Pixel_6 absorbed forwarded session after 'device'->'offline'->'device': {:?}",
        mon_b.summary.time_series[2]
    );
    assert_eq!(mon_b.summary.time_series[2].get("emu_cpu_tot_emulator-5554"), Some(&65.0));
    assert_eq!(
        mon_b.summary.device_names.get(serial).map(String::as_str),
        Some("emulator-5554 | Remote Pixel 9 | Android 16 (API 36) | Build: BP2A | Res: 1080x2400")
    );
}

#[tokio::test]
async fn test_host_only_bare_to_avd_migration_updates_summary_device_name() {
    let serial = "emulator-5554";
    let host = ScriptedHostProvider::default();
    let guest = ScriptedGuestProvider::default();

    // QEMU-next launcher starts unnamed on Tick 1 (`start_ts_idx == 0`), then worker
    // resolves `avd_name = Some("Pixel_8")` on Tick 2 before ADB lists the serial.
    *host.emulators.lock().unwrap() =
        vec![EmulatorProcess { avd_name: None, cpu_usage: 25.0, ..scripted_emulator(100, 5554) }];
    host.emu_groups.lock().unwrap().insert(
        serial.to_string(),
        netsim::EmuGroupNetsimInfo {
            serial: serial.to_string(),
            primary_pid: 100,
            primary_start_time: 1000,
            pids: vec![100],
            member_start_times: BTreeMap::from([(100, 1000)]),
            ..Default::default()
        },
    );
    let mut monitor = scripted_monitor(&host, &guest);
    monitor.tick(Instant::now()).await;

    *host.emulators.lock().unwrap() = vec![EmulatorProcess {
        avd_name: Some("Pixel_8".to_string()),
        cpu_usage: 60.0,
        ..scripted_emulator(101, 5554)
    }];
    host.emu_groups.lock().unwrap().insert(
        serial.to_string(),
        netsim::EmuGroupNetsimInfo {
            serial: serial.to_string(),
            primary_pid: 101,
            primary_start_time: 1001,
            pids: vec![100, 100 + 1],
            member_start_times: BTreeMap::from([(100, 1000), (101, 1001)]),
            avd_id: Some("Pixel_8".to_string()),
            ..Default::default()
        },
    );
    monitor.tick(Instant::now()).await;
    assert_eq!(
        monitor.summary.device_names.get("Pixel_8_emulator-5554").map(String::as_str),
        Some("Pixel_8"),
        "Host-only bare->AVD migration left device_names stuck on bare serial: {:?}",
        monitor.summary.device_names
    );

    // Bare-serial session with resolved ADB model that disconnects from ADB before its
    // AVD name resolves must rewrite its `<serial> | <model>` prefix to `<avd> | <model>`.
    let serial2 = "emulator-5556";
    *host.emulators.lock().unwrap() =
        vec![EmulatorProcess { avd_name: None, ..scripted_emulator(300, 5556) }];
    host.emu_groups.lock().unwrap().insert(
        serial2.to_string(),
        netsim::EmuGroupNetsimInfo {
            serial: serial2.to_string(),
            primary_pid: 300,
            primary_start_time: 3000,
            pids: vec![300],
            member_start_times: BTreeMap::from([(300, 3000)]),
            ..Default::default()
        },
    );
    guest.devices.lock().unwrap().insert(serial2.to_string(), "device".to_string());
    guest
        .results
        .lock()
        .unwrap()
        .insert(serial2.to_string(), scripted_guest_stats("sdk_gphone64", false));
    monitor.tick(Instant::now()).await;

    guest.devices.lock().unwrap().clear();
    *host.emulators.lock().unwrap() = vec![EmulatorProcess {
        avd_name: Some("Medium_Phone".to_string()),
        ..scripted_emulator(300, 5556)
    }];
    monitor.tick(Instant::now()).await;
    assert_eq!(
        monitor.summary.device_names.get("Medium_Phone_emulator-5556").map(String::as_str),
        Some("Medium_Phone | sdk_gphone64")
    );
}

#[tokio::test]
async fn test_had_prior_emulator_and_reset_replaced_session_helper() {
    let mut s = DeviceState::default();
    assert!(!s.had_prior_emulator());
    s.seen_offline_without_host = true;
    assert!(s.had_prior_emulator());
    s.seen_offline_without_host = false;
    s.host_process_exited = true;
    assert!(s.had_prior_emulator());
    s.host_process_exited = false;
    s.last_known_pid = Some(100);
    assert!(s.had_prior_emulator());

    let host = ScriptedHostProvider::default();
    let guest = ScriptedGuestProvider::default();
    let mut monitor = scripted_monitor(&host, &guest);
    let serial = "emulator-5554";
    let prior = DeviceState {
        last_known_pid: Some(100),
        cached_model: Some("Pixel 6".to_string()),
        ..Default::default()
    };
    monitor.device_states.insert(serial.to_string(), prior);
    monitor.prev_stats.insert(serial.to_string(), 42.0);
    monitor.prev_stats.insert(format!("{serial}_real"), 10.5);
    let (stale_alive, stale_gone) = tokio::sync::oneshot::channel::<()>();
    monitor.active_guest_tasks.insert(
        serial.to_string(),
        tokio::spawn(async move {
            let _alive = stale_alive;
            tokio::time::sleep(Duration::from_secs(60)).await;
            scripted_guest_stats("Stale", false)
        }),
    );

    let new_procs = BTreeMap::from([(200, 2000)]);
    monitor.reset_replaced_session(serial, "device", Some(&new_procs));
    let reset_state = &monitor.device_states[serial];
    assert!(reset_state.cached_model.is_none());
    assert_eq!(reset_state.last_status.as_deref(), Some("device"));
    assert!(reset_state.online_indicator_until.is_some());
    assert!(!monitor.prev_stats.contains_key(serial));
    assert!(!monitor.prev_stats.contains_key(&format!("{serial}_real")));
    assert!(!monitor.active_guest_tasks.contains_key(serial));
    // The stale query is cancelled, not left running: aborting it drops its future.
    let stale = tokio::time::timeout(Duration::from_secs(30), stale_gone).await;
    assert!(stale.is_ok_and(|alive| alive.is_err()), "stale guest query was not aborted");

    // Non-"device" status resets without arming the online flash indicator.
    monitor.reset_replaced_session(serial, "offline", Some(&new_procs));
    assert_eq!(monitor.device_states[serial].last_status.as_deref(), Some("offline"));
    assert!(monitor.device_states[serial].online_indicator_until.is_none());
}

#[tokio::test]
async fn test_device_filter_two_phase_avd_excludes_bystander_and_handles_port_reuse() {
    let host = ScriptedHostProvider::default();
    let guest = RecordingGuestProvider::default();

    // Tick 1: Target AVD on 5554 + bystander AVD on 5556.
    *host.emulators.lock().unwrap() = vec![
        EmulatorProcess { avd_name: Some("Pixel_8".to_string()), ..scripted_emulator(101, 5554) },
        EmulatorProcess {
            avd_name: Some("Bystander_AVD".to_string()),
            ..scripted_emulator(202, 5556)
        },
    ];
    host.emu_groups.lock().unwrap().insert(
        "emulator-5554".to_string(),
        netsim::EmuGroupNetsimInfo {
            serial: "emulator-5554".to_string(),
            primary_pid: 101,
            pids: vec![101],
            avd_id: Some("Pixel_8".to_string()),
            display_name: Some("Pixel 8".to_string()),
            ..Default::default()
        },
    );
    host.emu_groups.lock().unwrap().insert(
        "emulator-5556".to_string(),
        netsim::EmuGroupNetsimInfo {
            serial: "emulator-5556".to_string(),
            primary_pid: 202,
            pids: vec![202],
            avd_id: Some("Bystander_AVD".to_string()),
            display_name: Some("Bystander AVD".to_string()),
            ..Default::default()
        },
    );
    guest.devices.lock().unwrap().insert("emulator-5554".to_string(), "device".to_string());
    guest.devices.lock().unwrap().insert("emulator-5556".to_string(), "device".to_string());

    let args = Args {
        device: Some("Pixel 8".to_string()),
        no_summary: true,
        headless: true,
        no_netsim_log: true,
        auto_save_interval: 0,
        ..Args::default()
    };
    let mut monitor = Monitor::new(host.clone(), guest.clone(), args, "Specs".to_string());
    monitor.tick(Instant::now()).await;

    assert!(monitor.target_device_seen);
    assert!(monitor.device_states["emulator-5554"].online_indicator_until.is_some());
    assert!(monitor.summary.device_names.contains_key("Pixel_8_emulator-5554"));
    assert!(
        !monitor.summary.device_names.keys().any(|k| k.contains("5556") || k.contains("Bystander")),
        "bystander must be excluded from summary: {:?}",
        monitor.summary.device_names
    );
    let queried = guest.queried_serials.lock().unwrap().clone();
    assert_eq!(queried, vec!["emulator-5554".to_string()]);

    // Tick 2: Port 5554 is reused by a different AVD (bystander takes over 5554).
    // Phase-2 revalidation must drop 5554 from matched_serials, abort the speculative
    // guest task before collect_guest_samples runs, and keep bystander stats out of
    // both device_states and summary.
    *guest.model_prefix.lock().unwrap() = "BystanderModel".to_string();
    *host.emulators.lock().unwrap() = vec![EmulatorProcess {
        avd_name: Some("Other_AVD".to_string()),
        ..scripted_emulator(303, 5554)
    }];
    host.emu_groups.lock().unwrap().clear();
    host.emu_groups.lock().unwrap().insert(
        "emulator-5554".to_string(),
        netsim::EmuGroupNetsimInfo {
            serial: "emulator-5554".to_string(),
            primary_pid: 303,
            pids: vec![303],
            avd_id: Some("Other_AVD".to_string()),
            display_name: Some("Other AVD".to_string()),
            ..Default::default()
        },
    );
    monitor.tick(Instant::now()).await;
    assert!(!monitor.matched_serials.contains("emulator-5554"));
    assert!(
        !monitor.active_guest_tasks.contains_key("emulator-5554"),
        "speculative guest task on reused port must be aborted"
    );
    assert_ne!(
        monitor
            .device_states
            .get("emulator-5554")
            .and_then(|s| s.last_guest_res.as_ref())
            .map(|r| r.model.as_str()),
        Some("BystanderModel"),
        "aborted speculative bystander task must never overwrite target last_guest_res"
    );
    assert!(
        !monitor.summary.device_names.keys().any(|k| k.contains("Other_AVD")),
        "reused port bystander must not leak into summary: {:?}",
        monitor.summary.device_names
    );
}

#[tokio::test]
async fn test_device_filter_matches_multiple_instances_of_same_avd() {
    let host = ScriptedHostProvider::default();
    let guest = RecordingGuestProvider::default();
    *host.emulators.lock().unwrap() = vec![
        EmulatorProcess { avd_name: Some("Pixel_8".to_string()), ..scripted_emulator(101, 5554) },
        EmulatorProcess { avd_name: Some("Pixel_8".to_string()), ..scripted_emulator(102, 5556) },
    ];
    guest.devices.lock().unwrap().insert("emulator-5554".to_string(), "device".to_string());
    guest.devices.lock().unwrap().insert("emulator-5556".to_string(), "device".to_string());

    let args = Args {
        device: Some("Pixel_8".to_string()),
        no_summary: true,
        headless: true,
        no_netsim_log: true,
        auto_save_interval: 0,
        ..Args::default()
    };
    let mut monitor = Monitor::new(host, guest, args, "Specs".to_string());
    monitor.tick(Instant::now()).await;

    assert!(monitor.matched_serials.contains("emulator-5554"));
    assert!(monitor.matched_serials.contains("emulator-5556"));
    assert!(monitor.summary.device_names.contains_key("Pixel_8_emulator-5554"));
    assert!(monitor.summary.device_names.contains_key("Pixel_8_emulator-5556"));
}

#[test]
fn test_save_summary_with_options_records_paths_and_write_errors() {
    let mut summary = summary::SessionSummary::new();
    summary.iterations = 1;
    summary
        .time_series
        .push(HashMap::from([("time".to_string(), 1.0), ("host_cpu".to_string(), 20.0)]));

    let dir = tempfile::tempdir().unwrap();
    let opts = summary::SaveOptions {
        out_dir: dir.path(),
        save_csv: true,
        save_txt: true,
        print_console: false,
        print_status_lines: false,
        hardware_specs: "Mock",
        cpu_cores: 4,
        is_autosave: false,
        adb_path: None,
    };
    let ok = summary::save_summary_with_options(&summary, &opts);
    assert!(ok.txt_path.as_ref().is_some_and(|p| p.is_file()));
    assert!(ok.csv_path.as_ref().is_some_and(|p| p.is_file()));
    assert!(ok.errors.is_empty());

    // Passing a regular file as out_dir surfaces errors in SaveOutcome.errors.
    let blocker = dir.path().join("blocker");
    std::fs::write(&blocker, "x").unwrap();
    let bad_opts = summary::SaveOptions { out_dir: &blocker, ..opts };
    let bad = summary::save_summary_with_options(&summary, &bad_opts);
    assert!(bad.txt_path.is_none());
    assert!(bad.csv_path.is_none());
    assert_eq!(bad.errors.len(), 2);
}

#[tokio::test(start_paused = true)]
async fn test_tick1_unbounded_wait_and_duration_sleep_clamping() {
    let host = ScriptedHostProvider::default();
    let guest = RecordingGuestProvider { delay: Duration::from_millis(90), ..Default::default() };
    guest.devices.lock().unwrap().insert("emulator-5554".to_string(), "device".to_string());
    *host.emulators.lock().unwrap() = vec![EmulatorProcess {
        avd_name: Some("Pixel_8".to_string()),
        ..scripted_emulator(101, 5554)
    }];

    // Tick 1 must wait without per-tick deadline clamping even when guest latency exceeds interval.
    let args = Args {
        duration: Some(5.0),
        no_summary: true,
        headless: true,
        no_netsim_log: true,
        auto_save_interval: 0,
        ..Args::default()
    };
    let mut monitor = Monitor::new(host, guest, args, "Specs".to_string());
    monitor.interval = 0.02;
    monitor.tick(Instant::now()).await;
    assert_eq!(monitor.summary.iterations, 1);
    assert_eq!(
        monitor.summary.guest_timeout_ticks.get("Pixel_8_emulator-5554").copied().unwrap_or(0),
        0,
        "Tick 1 must not clamp guest wait to interval"
    );
    assert!(
        monitor.summary.time_series[0]
            .get("emu_cpu_adj_Pixel_8_emulator-5554")
            .is_some_and(|v| v.is_finite()),
        "Tick 1 must record finite guest metrics: {:?}",
        monitor.summary.time_series[0]
    );

    // Monitor::sleep must clamp inter-tick sleep to end_deadline rather than sleeping full interval.
    monitor.interval = 5.0;
    monitor.end_deadline = Some(Instant::now() + Duration::from_millis(35));
    let t0 = Instant::now();
    monitor.sleep(t0, false).await;
    assert_eq!(t0.elapsed(), Duration::from_millis(35));
}

#[tokio::test]
async fn test_device_filter_retains_netsim_state_csv_after_target_exit() {
    let host = ScriptedHostProvider::default();
    let guest = RecordingGuestProvider::default();
    {
        let mut devs = guest.devices.lock().unwrap();
        devs.insert("emulator-5554".to_string(), "device".to_string());
        devs.insert("emulator-5556".to_string(), "device".to_string());
    }
    *host.emulators.lock().unwrap() = vec![
        EmulatorProcess {
            avd_name: Some("Target_AVD".to_string()),
            ..scripted_emulator(101, 5554)
        },
        EmulatorProcess {
            avd_name: Some("Bystander_AVD".to_string()),
            ..scripted_emulator(202, 5556)
        },
    ];

    let args = Args {
        device: Some("Target_AVD".to_string()),
        no_summary: true,
        headless: true,
        no_netsim_log: true,
        auto_save_interval: 0,
        ..Args::default()
    };
    let mut monitor = Monitor::new(host.clone(), guest.clone(), args, "Specs".to_string());
    monitor.tick(Instant::now()).await;

    let target_col = "netsim_state_Target_AVD_emulator-5554";
    let bystander_col = "netsim_state_Bystander_AVD_emulator-5556";
    assert!(
        monitor.summary.time_series_str[0].contains_key(target_col),
        "Tick 1 must record target netsim_state CSV column: {:?}",
        monitor.summary.time_series_str[0]
    );
    assert!(!monitor.summary.time_series_str[0].contains_key(bystander_col));

    // Target exits on Tick 2 while bystander remains alive; CSV must retain Target_AVD's
    // post-exit netsim_state transition and continue excluding Bystander_AVD.
    guest.devices.lock().unwrap().remove("emulator-5554");
    *host.emulators.lock().unwrap() = vec![EmulatorProcess {
        avd_name: Some("Bystander_AVD".to_string()),
        ..scripted_emulator(202, 5556)
    }];
    monitor.tick(Instant::now()).await;

    assert!(
        monitor.summary.time_series_str[1].contains_key(target_col),
        "Post-exit tick must retain target netsim_state CSV column: {:?}",
        monitor.summary.time_series_str[1]
    );
    assert!(!monitor.summary.time_series_str[1].contains_key(bystander_col));
}

#[tokio::test]
async fn test_monotonic_boot_latches_and_shell_failed_flag() {
    let host = ScriptedHostProvider::default();
    let guest = ScriptedGuestProvider::default();
    *host.emulators.lock().unwrap() = vec![EmulatorProcess {
        avd_name: Some("Pixel_8".to_string()),
        ..scripted_emulator(101, 5554)
    }];
    guest.devices.lock().unwrap().insert("emulator-5554".to_string(), "device".to_string());

    // Tick 1: genuine adb shell failure must NOT trigger boot_state_known or boot_observed_booting.
    guest.results.lock().unwrap().insert(
        "emulator-5554".to_string(),
        GuestStats::shell_failed("Pixel 8".to_string(), true, false),
    );

    let args = Args {
        no_summary: true,
        headless: true,
        no_netsim_log: true,
        auto_save_interval: 0,
        ..Args::default()
    };
    let mut monitor = Monitor::new(host.clone(), guest.clone(), args, "Specs".to_string());
    monitor.tick(Instant::now()).await;
    {
        let st = monitor.device_states.get("emulator-5554").unwrap();
        assert!(!st.boot_state_known, "shell_failed tick must not latch boot_state_known");
        assert!(
            !st.boot_observed_booting,
            "shell_failed tick must not latch boot_observed_booting"
        );
        assert!(st.last_guest_res.as_ref().unwrap().shell_failed);
    }

    // Tick 2: real booting response latches both boot_state_known and boot_observed_booting.
    guest
        .results
        .lock()
        .unwrap()
        .insert("emulator-5554".to_string(), scripted_guest_stats("Pixel 8", true));
    monitor.tick(Instant::now()).await;
    {
        let st = monitor.device_states.get("emulator-5554").unwrap();
        assert!(st.boot_state_known);
        assert!(st.boot_observed_booting);
        assert!(!st.boot_completed);
    }

    // Tick 3: transient shell failure afterwards must preserve the monotonic latches.
    guest.results.lock().unwrap().insert(
        "emulator-5554".to_string(),
        GuestStats::shell_failed("Pixel 8".to_string(), true, false),
    );
    monitor.tick(Instant::now()).await;
    {
        let st = monitor.device_states.get("emulator-5554").unwrap();
        assert!(st.boot_state_known);
        assert!(st.boot_observed_booting);
        assert!(!st.boot_completed);
    }

    // Tick 4: boot completes.
    guest
        .results
        .lock()
        .unwrap()
        .insert("emulator-5554".to_string(), scripted_guest_stats("Pixel 8", false));
    monitor.tick(Instant::now()).await;
    {
        let st = monitor.device_states.get("emulator-5554").unwrap();
        assert!(st.boot_state_known);
        assert!(st.boot_observed_booting);
        assert!(st.boot_completed);
    }
}

#[tokio::test]
async fn test_finish_refreshes_netsim_summary_snapshot_even_at_zero_iterations() {
    let host = ScriptedHostProvider::default();
    let guest = ScriptedGuestProvider::default();
    let args = Args {
        no_summary: true,
        headless: true,
        no_netsim_log: true,
        auto_save_interval: 0,
        ..Args::default()
    };
    let mut monitor = Monitor::new(host, guest, args, "Specs".to_string());
    // Finish directly without any ticks (iterations == 0), e.g. immediate SIGINT.
    monitor.summary.exit_reason = cli::ExitReason::Interrupted;
    let outcome = monitor.finish(Ok(())).await;
    assert_eq!(outcome.summary.iterations, 0);
    assert_eq!(outcome.summary.exit_reason, cli::ExitReason::Interrupted);
    let snap = outcome
        .summary
        .netsim_summary
        .as_ref()
        .expect("finish() must populate netsim_summary even when iterations == 0");
    assert!(snap.daemons.is_empty());
    assert!(snap.emulators.is_empty());
}

#[tokio::test]
async fn test_json_mode_loop_panic_captured_without_unwind() {
    let tmp = tempfile::tempdir().unwrap();
    let host = ScriptedHostProvider::default();
    let guest = ScriptedGuestProvider::default();
    let args = Args {
        once: true,
        format: cli::OutputFormat::Json,
        out_dir: Some(tmp.path().to_path_buf()),
        csv: true,
        no_netsim_log: true,
        auto_save_interval: 0,
        ..Args::default()
    };
    let mut monitor = Monitor::new(host, guest, args, "Specs".to_string());
    monitor.summary.iterations = 1;
    let panic_payload: Box<dyn std::any::Any + Send> = Box::new("simulated loop panic");
    let outcome = monitor.finish(Err(panic_payload)).await;
    assert_eq!(outcome.panic_message.as_deref(), Some("simulated loop panic"));
    assert!(outcome.summary.netsim_summary.is_some());
    assert!(outcome.save_outcome.txt_path.is_none());
    assert!(outcome.save_outcome.csv_path.is_none());
    assert_eq!(
        std::fs::read_dir(tmp.path()).unwrap().count(),
        0,
        "JSON loop panic must not persist orphan summary or CSV files"
    );
}

#[tokio::test]
async fn test_online_guest_timeout_ticks_all_three_paths_and_offline_exclusion() {
    let host = ScriptedHostProvider::default();
    let guest = ScriptedGuestProvider::default();
    *host.emulators.lock().unwrap() = vec![EmulatorProcess {
        avd_name: Some("Pixel_8".to_string()),
        ..scripted_emulator(101, 5554)
    }];
    guest.devices.lock().unwrap().insert("emulator-5554".to_string(), "device".to_string());

    let args = Args {
        no_summary: true,
        headless: true,
        no_netsim_log: true,
        auto_save_interval: 0,
        ..Args::default()
    };
    let mut monitor = Monitor::new(host.clone(), guest.clone(), args, "Specs".to_string());
    // Seed state for Path 1: online device with last_guest_res == None and a pending guest task.
    monitor.devices.insert("emulator-5554".to_string(), "device".to_string());
    monitor.device_states.insert("emulator-5554".to_string(), DeviceState::default());
    monitor.stats = HostStats {
        emulators: vec![EmulatorProcess {
            avd_name: Some("Pixel_8".to_string()),
            ..scripted_emulator(101, 5554)
        }],
        ..HostStats::initial()
    };
    let pending = tokio::spawn(async {
        tokio::time::sleep(Duration::from_secs(60)).await;
        scripted_guest_stats("Pixel 8", false)
    });
    monitor.active_guest_tasks.insert("emulator-5554".to_string(), pending);
    let mut ts = HashMap::new();
    monitor.process_guest_results(&mut ts);
    assert_eq!(monitor.summary.guest_timeout_ticks.get("Pixel_8_emulator-5554"), Some(&1));

    // Path 2: online device with stale result (!guest_res_fresh) and pending guest task.
    {
        let st = monitor.device_states.get_mut("emulator-5554").unwrap();
        st.last_guest_res = Some(scripted_guest_stats("Pixel 8", false));
        st.guest_res_fresh = false;
    }
    monitor.process_guest_results(&mut ts);
    assert_eq!(monitor.summary.guest_timeout_ticks.get("Pixel_8_emulator-5554"), Some(&2));
    if let Some(handle) = monitor.active_guest_tasks.remove("emulator-5554") {
        handle.abort();
    }

    // Path 3: online device with fresh result where shell_failed == true.
    {
        let st = monitor.device_states.get_mut("emulator-5554").unwrap();
        st.last_guest_res = Some(GuestStats::shell_failed("Pixel 8".to_string(), true, false));
        st.guest_res_fresh = true;
    }
    monitor.process_guest_results(&mut ts);
    assert_eq!(monitor.summary.guest_timeout_ticks.get("Pixel_8_emulator-5554"), Some(&3));

    // Negative check: offline device with shell_failed or stale result must NOT increment counter.
    monitor.devices.insert("emulator-5554".to_string(), "offline".to_string());
    {
        let st = monitor.device_states.get_mut("emulator-5554").unwrap();
        st.guest_res_fresh = false;
    }
    monitor.process_guest_results(&mut ts);
    assert_eq!(
        monitor.summary.guest_timeout_ticks.get("Pixel_8_emulator-5554"),
        Some(&3),
        "offline device must never increment guest_timeout_ticks"
    );
}

#[test]
fn test_partial_bare_key_migration_isolates_timeouts_and_cleans_evicted_bare_keys() {
    // Case 1: Partial migration preserves prior bare-serial session timeouts & metadata.
    let mut summary = summary::SessionSummary::new();
    summary.iterations = 2;
    summary.time_series.push(HashMap::from([("emu_ram_emulator-5554".to_string(), 30.0)]));
    summary.time_series.push(HashMap::from([("emu_ram_emulator-5554".to_string(), 55.0)]));
    summary.extra_series.push(HashMap::from([("qemu_threads_emulator-5554".to_string(), 10.0)]));
    summary.extra_series.push(HashMap::from([("qemu_threads_emulator-5554".to_string(), 20.0)]));
    summary
        .device_names
        .insert("emulator-5554".to_string(), "emulator-5554 | OldPhone".to_string());
    summary.guest_timeout_ticks.insert("emulator-5554".to_string(), 3);
    summary.device_metadata.insert(
        "emulator-5554".to_string(),
        summary::DeviceSummaryMeta {
            serial: "emulator-5554".to_string(),
            model: Some("OldPhone".to_string()),
            pid: Some(111),
            ..Default::default()
        },
    );

    // Prior session owned tick 0 (2 timeouts); new session owns tick 1 (+1 timeout = total 3).
    summary.migrate_keys_from("emulator-5554", "NewAvd_emulator-5554", 1, 0, 2);
    assert_eq!(summary.guest_timeout_ticks.get("emulator-5554"), Some(&2));
    assert_eq!(summary.guest_timeout_ticks.get("NewAvd_emulator-5554"), Some(&1));
    assert_eq!(
        summary.extra_series[0].get("qemu_threads_emulator-5554"),
        Some(&10.0),
        "tick 0 extra_series must stay on prior bare key"
    );
    assert_eq!(
        summary.extra_series[1].get("qemu_threads_NewAvd_emulator-5554"),
        Some(&20.0),
        "tick 1 extra_series must migrate to AVD key"
    );
    assert_eq!(
        summary.device_metadata.get("emulator-5554").and_then(|m| m.model.as_deref()),
        Some("OldPhone"),
        "prior bare key must keep its own device_metadata"
    );
    assert_eq!(summary.device_metadata.get("emulator-5554").and_then(|m| m.pid), Some(111));
    assert!(
        !summary.device_metadata.contains_key("NewAvd_emulator-5554"),
        "partial migrate_keys_from must not clone prior session metadata into new AVD key"
    );

    // Case 1b: note_or_migrate_bare_key isolates replaced session's device_metadata when the
    // new session ticks bare before discovering its AVD name.
    let mut bare_owners = HashMap::new();
    let old_procs = BTreeMap::from([(111u32, 1000u64)]);
    let new_procs = BTreeMap::from([(222u32, 2000u64)]);
    let mut port_reuse = summary::SessionSummary::new();
    port_reuse.iterations = 1;
    port_reuse.time_series.push(HashMap::from([("emu_ram_emulator-5554".to_string(), 40.0)]));
    port_reuse.extra_series.push(HashMap::from([("qemu_cs_opt_emulator-5554".to_string(), 50.0)]));
    note_or_migrate_bare_key(
        &mut port_reuse,
        &mut bare_owners,
        "emulator-5554",
        "emulator-5554",
        &old_procs,
        false,
    );
    port_reuse.device_names.insert("emulator-5554".to_string(), "emulator-5554 | Old".to_string());
    port_reuse.device_metadata.insert(
        "emulator-5554".to_string(),
        summary::DeviceSummaryMeta {
            serial: "emulator-5554".to_string(),
            model: Some("OldPhone".to_string()),
            pid: Some(111),
            ..Default::default()
        },
    );
    // Replacement PID ticks bare first: old metadata is cleared after capturing baseline.
    note_or_migrate_bare_key(
        &mut port_reuse,
        &mut bare_owners,
        "emulator-5554",
        "emulator-5554",
        &new_procs,
        false,
    );
    assert!(
        !port_reuse.device_metadata.contains_key("emulator-5554"),
        "replaced bare owner must clear prior session metadata from active slot"
    );
    port_reuse.iterations = 2;
    port_reuse.time_series.push(HashMap::from([("emu_ram_emulator-5554".to_string(), 55.0)]));
    port_reuse.extra_series.push(HashMap::from([("qemu_cs_opt_emulator-5554".to_string(), 90.0)]));
    port_reuse.device_metadata.insert(
        "emulator-5554".to_string(),
        summary::DeviceSummaryMeta {
            serial: "emulator-5554".to_string(),
            model: Some("NewPhone".to_string()),
            pid: Some(222),
            ..Default::default()
        },
    );
    note_or_migrate_bare_key(
        &mut port_reuse,
        &mut bare_owners,
        "emulator-5554",
        "NewAvd_emulator-5554",
        &new_procs,
        false,
    );
    assert_eq!(port_reuse.device_metadata["emulator-5554"].model.as_deref(), Some("OldPhone"));
    assert_eq!(port_reuse.device_metadata["emulator-5554"].pid, Some(111));
    assert_eq!(
        port_reuse.device_metadata["NewAvd_emulator-5554"].model.as_deref(),
        Some("NewPhone")
    );
    assert_eq!(port_reuse.device_metadata["NewAvd_emulator-5554"].pid, Some(222));
    assert_eq!(port_reuse.extra_series[0].get("qemu_cs_opt_emulator-5554"), Some(&50.0));
    assert_eq!(port_reuse.extra_series[1].get("qemu_cs_opt_NewAvd_emulator-5554"), Some(&90.0));

    // Case 2: When prior bare entries have been evicted from the ring buffer, migrating removes
    // orphaned guest_timeout_ticks and device_metadata from the bare key completely.
    let mut evicted = summary::SessionSummary::new();
    evicted.iterations = 5;
    evicted.time_series.push(HashMap::from([("emu_ram_emulator-5554".to_string(), 60.0)]));
    evicted.device_names.insert("emulator-5554".to_string(), "emulator-5554".to_string());
    evicted.guest_timeout_ticks.insert("emulator-5554".to_string(), 5);
    evicted.device_metadata.insert(
        "emulator-5554".to_string(),
        summary::DeviceSummaryMeta { serial: "emulator-5554".to_string(), ..Default::default() },
    );
    evicted.migrate_keys_from("emulator-5554", "FreshAvd_emulator-5554", 0, 0, 4);
    assert!(
        !evicted.guest_timeout_ticks.contains_key("emulator-5554"),
        "evicted bare key must not retain orphaned guest_timeout_ticks"
    );
    assert!(
        !evicted.device_metadata.contains_key("emulator-5554"),
        "evicted bare key must not retain orphaned device_metadata"
    );
    assert_eq!(evicted.guest_timeout_ticks.get("FreshAvd_emulator-5554"), Some(&1));
}

#[tokio::test]
async fn test_replacement_pid_resets_device_summary_meta_boot_latches() {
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

    let mut monitor = scripted_monitor(&host, &guest);
    monitor.tick(Instant::now()).await;
    let m1 = &monitor.summary.device_metadata["Pixel_8_emulator-5554"];
    assert!(m1.boot_completed);

    // Same AVD restarts with a new PID (202) and is cold-booting (is_booting = true).
    *host.emulators.lock().unwrap() = vec![EmulatorProcess {
        avd_name: Some("Pixel_8".to_string()),
        ..scripted_emulator(202, 5554)
    }];
    guest
        .results
        .lock()
        .unwrap()
        .insert("emulator-5554".to_string(), scripted_guest_stats("Pixel 8", true));
    monitor.tick(Instant::now()).await;
    let m2 = &monitor.summary.device_metadata["Pixel_8_emulator-5554"];
    assert_eq!(m2.pid, Some(202));
    assert!(m2.boot_state_known);
    assert!(m2.boot_observed_booting);
    assert!(!m2.boot_completed, "restarted cold-booting PID must reset prior boot_completed");
    assert!(m2.boot_duration_secs.is_none());
}

#[tokio::test]
async fn test_guest_timeout_ticks_requires_pending_task_or_fresh_shell_failure() {
    let serial = "emulator-5554";
    let key = "Pixel_8_emulator-5554";
    let host = ScriptedHostProvider::default();
    let guest = ScriptedGuestProvider::default();
    let mut monitor = scripted_monitor(&host, &guest);
    monitor.devices.insert(serial.to_string(), "device".to_string());
    monitor.stats.emulators = vec![EmulatorProcess {
        avd_name: Some("Pixel_8".to_string()),
        ..scripted_emulator(101, 5554)
    }];
    monitor.device_states.insert(serial.to_string(), DeviceState::default());

    // Case 1: Online device with no guest result yet and NO spawned guest task (e.g., upstream
    // poll_devices/collect_host_sample ate the tick deadline) must not increment guest_timeout_ticks.
    let mut ts = HashMap::new();
    monitor.process_guest_results(&mut ts);
    assert_eq!(monitor.summary.guest_timeout_ticks.get(key).copied().unwrap_or(0), 0);

    // Case 2: Prior tick had shell_failed = true, but this tick has fresh = false and NO pending
    // guest task -> stale shell_failed must not double-count.
    let mut failed_res = scripted_guest_stats("Pixel 8", false);
    failed_res.shell_failed = true;
    {
        let state = monitor.device_states.get_mut(serial).unwrap();
        state.last_guest_res = Some(failed_res);
        state.guest_res_fresh = false;
    }
    let mut ts2 = HashMap::new();
    monitor.process_guest_results(&mut ts2);
    assert_eq!(monitor.summary.guest_timeout_ticks.get(key).copied().unwrap_or(0), 0);

    // Case 3: Pending guest task still running past deadline increments guest_timeout_ticks by 1.
    let pending = tokio::spawn(async {
        tokio::time::sleep(Duration::from_secs(60)).await;
        scripted_guest_stats("Pixel 8", false)
    });
    monitor.active_guest_tasks.insert(serial.to_string(), pending);
    let mut ts3 = HashMap::new();
    monitor.process_guest_results(&mut ts3);
    if let Some(handle) = monitor.active_guest_tasks.remove(serial) {
        handle.abort();
    }
    assert_eq!(monitor.summary.guest_timeout_ticks.get(key).copied().unwrap_or(0), 1);

    // Case 4: Fresh result with shell_failed = true (no pending task) increments to 2.
    monitor.device_states.get_mut(serial).unwrap().guest_res_fresh = true;
    let mut ts4 = HashMap::new();
    monitor.process_guest_results(&mut ts4);
    assert_eq!(monitor.summary.guest_timeout_ticks.get(key).copied().unwrap_or(0), 2);
}

#[tokio::test]
async fn test_extra_series_and_record_tick_producer_branches() {
    use provider::HostProvider as _;
    let mut kb_stats = MockHostProvider.get_host_stats(1.0);
    kb_stats.ram_total_gb = 32.0;
    kb_stats.ram_used_gb = 12.5;
    kb_stats.gpu_memory_mb = Some(2048.0);
    kb_stats.paging_in = 512.0;
    kb_stats.paging_out = 256.0;
    kb_stats.paging_str = "In: 512.0 KB/s, Out: 256.0 KB/s".to_string();

    let mut extra_kb = HashMap::new();
    insert_host_extra_metrics(&mut extra_kb, &kb_stats, true);
    assert_eq!(extra_kb["host_ram_used_gb"], 12.5);
    assert_eq!(extra_kb["host_gpu_mem_gb"], 2.0);
    assert_eq!(extra_kb["host_swap_in_mbs"], 0.5);
    assert_eq!(extra_kb["host_swap_out_mbs"], 0.25);
    assert!(extra_kb["host_page_faults"].is_nan());

    let mut pages_stats = MockHostProvider.get_host_stats(1.0);
    pages_stats.ram_total_gb = 0.0;
    pages_stats.paging_in = 120.0;
    pages_stats.paging_out = 30.0;
    pages_stats.paging_str = "150.0 pages/s".to_string();
    let mut extra_pages = HashMap::new();
    insert_host_extra_metrics(&mut extra_pages, &pages_stats, true);
    assert!(extra_pages["host_ram_used_gb"].is_nan());
    assert!(extra_pages["host_gpu_mem_gb"].is_nan());
    assert!(extra_pages["host_swap_in_mbs"].is_nan());
    assert!(extra_pages["host_swap_out_mbs"].is_nan());
    assert_eq!(extra_pages["host_page_faults"], 150.0);

    let mut extra_stale = HashMap::new();
    insert_host_extra_metrics(&mut extra_stale, &kb_stats, false);
    assert!(extra_stale.values().all(|v| v.is_nan()));

    let mut ts = HashMap::new();
    let mut extra_qemu = HashMap::new();
    let mut emu_with_gpu = scripted_emulator(101, 5554);
    emu_with_gpu.threads = 24;
    emu_with_gpu.context_switches = 450;
    emu_with_gpu.gpu_load = Some(17.5);
    record_qemu_metrics(&mut ts, &mut extra_qemu, "Pix_emulator-5554", &emu_with_gpu, true);
    assert_eq!(extra_qemu["qemu_threads_Pix_emulator-5554"], 24.0);
    assert_eq!(extra_qemu["qemu_cs_opt_Pix_emulator-5554"], 450.0);
    assert_eq!(extra_qemu["qemu_gpu_opt_Pix_emulator-5554"], 17.5);

    let mut emu_unsupported = scripted_emulator(102, 5556);
    emu_unsupported.threads = 0;
    emu_unsupported.context_switches = 0;
    emu_unsupported.gpu_load = None;
    record_qemu_metrics(&mut ts, &mut extra_qemu, "Win_emulator-5556", &emu_unsupported, true);
    assert!(extra_qemu["qemu_threads_Win_emulator-5556"].is_nan());
    assert!(extra_qemu["qemu_cs_opt_Win_emulator-5556"].is_nan());
    assert!(extra_qemu["qemu_gpu_opt_Win_emulator-5556"].is_nan());

    let host = ScriptedHostProvider::default();
    let guest = ScriptedGuestProvider::default();
    let mut monitor = scripted_monitor(&host, &guest);
    monitor.stats = kb_stats;
    monitor.host_sample_fresh = true;
    monitor.record_tick(HashMap::new(), HashMap::new());
    assert_eq!(monitor.summary.host_ram_total_gb, 32.0);
    assert_eq!(monitor.summary.host_timeout_ticks, 0);

    monitor.host_sample_fresh = false;
    monitor.record_tick(HashMap::new(), HashMap::new());
    assert_eq!(monitor.summary.host_timeout_ticks, 1);
    assert!(monitor.summary.extra_series[1]["host_ram_used_gb"].is_nan());
}

#[tokio::test]
async fn test_catch_unwind_normal_panic_and_never_repolls_after_panic() {
    use std::future::Future;
    use std::pin::Pin;
    use std::sync::atomic::{AtomicUsize, Ordering};
    use std::task::{Context, Poll};

    // Normal completion across a Pending yield returns Ok(val).
    let res = CatchUnwind::new(std::panic::AssertUnwindSafe(async {
        tokio::task::yield_now().await;
        42_u32
    }))
    .await;
    assert_eq!(res.unwrap(), 42);

    // Panicking future returns Err and clears the inner future so a second poll
    // cannot repoll the panicked inner future.
    struct PanicOnce(Arc<AtomicUsize>);
    impl Future for PanicOnce {
        type Output = ();
        fn poll(self: Pin<&mut Self>, _cx: &mut Context<'_>) -> Poll<()> {
            self.0.fetch_add(1, Ordering::SeqCst);
            panic!("boom");
        }
    }

    let polls = Arc::new(AtomicUsize::new(0));
    let mut fut = CatchUnwind::new(std::panic::AssertUnwindSafe(PanicOnce(polls.clone())));
    let outcome = (&mut fut).await;
    assert!(outcome.is_err());
    assert_eq!(polls.load(Ordering::SeqCst), 1);

    let repoll = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
        let waker = std::task::Waker::noop();
        let mut cx = Context::from_waker(waker);
        let _ = Pin::new(&mut fut).poll(&mut cx);
    }));
    assert!(repoll.is_err());
    assert_eq!(polls.load(Ordering::SeqCst), 1, "panicked inner future must never be repolled");
}

#[tokio::test(start_paused = true)]
async fn test_bounded_missing_device_defers_autosave_and_late_match_autosaves_immediately() {
    let host = ScriptedHostProvider::default();
    let guest = RecordingGuestProvider::default();

    // Part 1: --duration > --auto-save-interval with an unseen --device must leave zero orphan
    // autosave files in --out-dir.
    let unseen_dir = tempfile::tempdir().unwrap();
    let unseen_args = Args {
        duration: Some(130.0),
        interval: 30.0,
        device: Some("Nonexistent_AVD".to_string()),
        out_dir: Some(unseen_dir.path().to_path_buf()),
        csv: true,
        no_summary: false,
        headless: true,
        no_netsim_log: true,
        auto_save_interval: 1,
        ..Args::default()
    };
    let unseen_cfg = cli::ValidatedCliConfig::for_test(&unseen_args);
    let outcome =
        run_with_config(host.clone(), guest.clone(), unseen_args, "Specs".to_string(), unseen_cfg)
            .await;
    assert_eq!(outcome.summary.exit_reason, cli::ExitReason::DurationElapsed);
    assert!(!outcome.target_device_seen);
    assert_eq!(
        std::fs::read_dir(unseen_dir.path()).unwrap().count(),
        0,
        "bounded missing-device run must not leave orphan autosave files"
    );

    // Part 2: Preserving last_auto_save while unseen ensures a late match autosaves immediately.
    let late_dir = tempfile::tempdir().unwrap();
    let late_args = Args {
        duration: Some(300.0),
        interval: 10.0,
        device: Some("Pixel_8".to_string()),
        out_dir: Some(late_dir.path().to_path_buf()),
        csv: true,
        no_summary: false,
        headless: true,
        no_netsim_log: true,
        auto_save_interval: 1,
        ..Args::default()
    };
    let mut monitor = Monitor::new(host.clone(), guest.clone(), late_args, "Specs".to_string());
    monitor.tick(Instant::now()).await;
    tokio::time::advance(Duration::from_secs(65)).await;
    monitor.tick(Instant::now()).await;
    assert!(!monitor.target_device_seen);
    assert_eq!(
        std::fs::read_dir(late_dir.path()).unwrap().count(),
        0,
        "unseen target must defer autosave even past auto_save_interval"
    );

    *host.emulators.lock().unwrap() = vec![EmulatorProcess {
        avd_name: Some("Pixel_8".to_string()),
        ..scripted_emulator(101, 5554)
    }];
    guest.devices.lock().unwrap().insert("emulator-5554".to_string(), "device".to_string());
    monitor.tick(Instant::now()).await;
    assert!(monitor.target_device_seen);
    assert!(
        late_dir.path().join("device_monitor_summary_autosave.txt").is_file(),
        "late device match must immediately write txt autosave"
    );
    assert!(
        late_dir.path().join("device_monitor_summary_autosave.csv").is_file(),
        "late device match must immediately write csv autosave"
    );
}

#[tokio::test(start_paused = true)]
async fn test_tick2_clamps_probe_deadline_to_end_deadline() {
    let serial = "emulator-5554";
    let host = ScriptedHostProvider::default();
    let guest = ScriptedGuestProvider::default();
    *host.emulators.lock().unwrap() = vec![EmulatorProcess {
        avd_name: Some("Pixel_8".to_string()),
        ..scripted_emulator(101, 5554)
    }];
    guest.devices.lock().unwrap().insert(serial.to_string(), "device".to_string());
    guest
        .results
        .lock()
        .unwrap()
        .insert(serial.to_string(), scripted_guest_stats("Pixel 8", false));

    let args = Args {
        duration: Some(10.0),
        interval: 2.0,
        no_summary: true,
        headless: true,
        no_netsim_log: true,
        auto_save_interval: 0,
        ..Args::default()
    };
    let mut monitor = Monitor::new(host.clone(), guest.clone(), args, "Specs".to_string());
    // Tick 1 establishes iterations == 1 without deadline clamping.
    monitor.tick(Instant::now()).await;
    assert_eq!(monitor.summary.iterations, 1);

    // Tick 2 starts 300ms before end_deadline with a 2.0s interval and a 1.5s guest probe.
    // Clamping deadline to end_deadline must bound Tick 2 to 300ms instead of overshooting.
    *guest.query_time.lock().unwrap() = Duration::from_millis(1500);
    let t0 = Instant::now();
    monitor.end_deadline = Some(t0 + Duration::from_millis(300));
    monitor.tick(t0).await;
    assert_eq!(t0.elapsed(), Duration::from_millis(300));

    monitor.finish(Ok(())).await;
}
