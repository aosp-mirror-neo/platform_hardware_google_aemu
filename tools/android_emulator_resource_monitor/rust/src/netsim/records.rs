use serde::Serialize;
use serde_json::Value;
use std::collections::{BTreeMap, BTreeSet, HashMap};
use std::path::PathBuf;

use super::NetsimLogTailer;

/// Identifies a `netsimd` daemon instance by `(pid, start_time)`.
pub(crate) type DaemonKey = (u32, u64);

/// Identifies a chip capture enabled by the monitor by `(daemon_key, chip_id)`.
pub(crate) type EnabledChipKey = (DaemonKey, u32);

/// Maps normalized chip kind to `(attach_latency_s, is_approximate)`.
pub(crate) type ResolvedChipMap = BTreeMap<String, (f64, bool)>;

#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) struct CaptureRow {
    pub(crate) id: u32,
    pub(crate) device_name: String,
    pub(crate) adb_serial: Option<String>,
    pub(crate) chip_kind: String,
    pub(crate) raw_chip_kind: String,
    pub(crate) state: String,
    pub(crate) timestamp: String,
    pub(crate) records: u64,
    pub(crate) size_bytes: u64,
}

#[derive(Debug, Clone)]
pub(crate) struct ChipAddEvent {
    pub(crate) ts: f64,
    pub(crate) chip_id: Option<String>,
    pub(crate) kind: String,
    pub(crate) device_name: String,
    pub(crate) peer_port: Option<u16>,
}

#[derive(Debug, Clone, Default)]
pub(crate) struct NetsimDaemonProc {
    pub(crate) pid: u32,
    pub(crate) parent: Option<u32>,
    pub(crate) parent_name: Option<String>,
    pub(crate) start_time: u64,
    pub(crate) exe: Option<PathBuf>,
    pub(crate) cmd: Vec<String>,
    pub(crate) environ: HashMap<String, String>,
    /// Real UID of the daemon process on Unix (`None` on Windows or synthetic fixtures).
    pub(crate) uid: Option<u32>,
    /// The daemon runs as the monitor's user (see `host::is_same_user`).
    /// Only such daemons may nominate a sibling `netsim` CLI or have their
    /// artifact directory harvested.
    pub(crate) same_user: bool,
}

#[derive(Debug, Clone, Default)]
pub(crate) struct EmuGroupNetsimInfo {
    pub(crate) serial: String,
    pub(crate) primary_pid: u32,
    pub(crate) primary_start_time: u64,
    pub(crate) pids: Vec<u32>,
    pub(crate) member_start_times: BTreeMap<u32, u64>,
    pub(crate) avd_id: Option<String>,
    pub(crate) display_name: Option<String>,
    pub(crate) grpc_endpoint: Option<String>,
    pub(crate) no_netsim: bool,
}

#[derive(Debug, Clone, Default)]
pub(crate) struct NetsimDashboardSnapshot {
    pub(crate) daemon_rows: Vec<(String, String)>,
    pub(crate) daemon_status_row: Option<String>,
    pub(crate) emulator_rows: HashMap<String, String>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum DaemonStatus {
    Running,
    Orphaned,
    Exited,
}

#[derive(Debug, Clone, PartialEq, Serialize)]
pub(crate) struct DaemonSummaryRecord {
    pub(crate) pid: u32,
    pub(crate) spawner: String,
    pub(crate) version: Option<String>,
    pub(crate) grpc_port: Option<u16>,
    pub(crate) ready_s: Option<f64>,
    pub(crate) status: DaemonStatus,
    pub(crate) exit_reason: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Serialize)]
pub(crate) struct ChipAttachSummary {
    pub(crate) kind: String,
    pub(crate) attach_s: f64,
    pub(crate) approximate: bool,
}

#[derive(Debug, Clone, PartialEq, Serialize)]
pub(crate) struct EmulatorNetsimSummaryRecord {
    pub(crate) key: String,
    pub(crate) serial: String,
    pub(crate) device_label: String,
    pub(crate) ambiguous: bool,
    pub(crate) state: String,
    pub(crate) ready_s: Option<f64>,
    pub(crate) connect_s: Option<f64>,
    pub(crate) chips: Vec<ChipAttachSummary>,
    pub(crate) unknown_chip_count: usize,
    pub(crate) wifi_associated_s: Option<f64>,
    pub(crate) disconnect_count: u32,
    pub(crate) connected_time_s: f64,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub(crate) struct PcapFileSummary {
    pub(crate) path: String,
    pub(crate) bytes: u64,
}

#[derive(Debug, Clone, PartialEq, Eq, Default, Serialize)]
pub(crate) struct PcapSummaryRecord {
    pub(crate) enabled: bool,
    pub(crate) files: Vec<PcapFileSummary>,
    pub(crate) notes: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Default, Serialize)]
pub(crate) struct NetsimSummarySnapshot {
    pub(crate) daemons: Vec<DaemonSummaryRecord>,
    pub(crate) restart_count: u32,
    pub(crate) stale_inis: Vec<String>,
    pub(crate) emulators: Vec<EmulatorNetsimSummaryRecord>,
    pub(crate) pcap: PcapSummaryRecord,
}

#[derive(Debug, Clone)]
pub(crate) struct StatsCache {
    pub(crate) mtime: f64,
    pub(crate) parsed: Value,
}

pub(crate) fn normalize_chip_kind(kind_str: &str) -> String {
    let k = kind_str.trim().to_uppercase();
    if k.is_empty() {
        return "?".to_string();
    }
    match k.as_str() {
        "BLUETOOTH_LOW_ENERGY" | "BLUETOOTH_CLASSIC" | "BLUETOOTH" | "BLE" => "BT".to_string(),
        _ => k,
    }
}

#[derive(Debug, Clone)]
pub(crate) struct DaemonRecord {
    pub(crate) daemon_key: (u32, u64),
    pub(crate) pid: u32,
    pub(crate) create_time: u64,
    pub(crate) start_wall: f64,
    pub(crate) spawner: String,
    pub(crate) instance_num: Option<u32>,
    pub(crate) artifact_dir: PathBuf,
    pub(crate) log_path: PathBuf,
    pub(crate) tailer: Option<NetsimLogTailer>,
    pub(crate) netsim_cli_bin: String,
    /// Copied from `NetsimDaemonProc::same_user`.
    pub(crate) same_user: bool,
    /// Expected Unix owner UID for this daemon's artifacts, logs, stats, and INIs.
    pub(crate) expected_uid: Option<u32>,
    pub(crate) version: Option<String>,
    pub(crate) ini_path: Option<PathBuf>,
    pub(crate) grpc_port: Option<u16>,
    pub(crate) ready_ts: Option<f64>,
    pub(crate) ready_recorded: bool,
    pub(crate) netsim_daemon_ready_s: Option<f64>,
    pub(crate) frontend_disabled: bool,
    pub(crate) pcap_flag: bool,
    pub(crate) log_available: bool,
    pub(crate) log_unavail_recorded: bool,
    pub(crate) client_mode_recorded: bool,
    pub(crate) exited: bool,
    pub(crate) exit_reason_hint: Option<String>,
    pub(crate) exit_reason: Option<String>,
    pub(crate) orphaned: bool,
    pub(crate) zero_devices_since_mono: Option<f64>,
    pub(crate) stats_cache: Option<StatsCache>,
    pub(crate) pcap_live_bytes: u64,
    pub(crate) pcap_live_files: usize,
    pub(crate) active_socket_conns: usize,
    pub(crate) joined_emulator_count: usize,
}

#[derive(Debug, Clone, Default)]
pub(crate) struct EmulatorNetsimRecord {
    pub(crate) storage_key: String,
    pub(crate) serial: String,
    pub(crate) avd_id: Option<String>,
    pub(crate) device_name: Option<String>,
    pub(crate) worker_pid: u32,
    pub(crate) worker_create_time: u64,
    pub(crate) group_pids: Vec<u32>,
    pub(crate) group_procs: BTreeMap<u32, u64>,
    pub(crate) worker_start_ts: f64,
    pub(crate) first_seen_mono: f64,
    pub(crate) no_netsim: bool,
    pub(crate) state: String,
    pub(crate) ambiguous: bool,
    pub(crate) daemon_key: Option<(u32, u64)>,
    pub(crate) netsim_daemon_ready_s: Option<f64>,
    pub(crate) first_transport_ts: Option<f64>,
    pub(crate) netsim_connect_s: Option<f64>,
    pub(crate) chip_attach_s: BTreeMap<String, (f64, bool)>,
    pub(crate) chip_ids: BTreeSet<String>,
    pub(crate) unknown_chip_count: usize,
    pub(crate) wifi_associated_s: Option<f64>,
    pub(crate) disconnect_count: u32,
    pub(crate) connected_start_mono: Option<f64>,
    pub(crate) connected_total_s: f64,
    pub(crate) adb_online_since_mono: Option<f64>,
    /// First tick of the current run of host-scan misses.
    pub(crate) missing_since_mono: Option<f64>,
    /// Ticks of that run on which adb did not list the serial either.
    pub(crate) missed_ticks: u32,
    /// Earliest daemon log timestamp accepted after a same-AVD worker restart.
    pub(crate) min_log_ts: Option<f64>,
    /// Settled snapshot of an earlier unnamed bare-serial run on this port,
    /// restored if a replacement worker on the bare key later resolves an AVD name.
    pub(crate) prior_bare_snapshot: Option<Box<EmulatorNetsimRecord>>,
}

impl EmulatorNetsimRecord {
    pub(crate) fn is_settled(&self) -> bool {
        self.state == "DISCONNECTED" || self.state.starts_with("FAILED")
    }

    /// Whether the session has finished (settled or an exited `-no-netsim` run).
    pub(crate) fn is_inactive(&self) -> bool {
        self.is_settled()
            || (self.no_netsim && self.missed_ticks >= super::SETTLE_AFTER_MISSED_TICKS)
    }

    /// Returns a settled snapshot of `self` before a new worker replaces it on
    /// a bare-serial key (`storage_key == serial`).
    pub(crate) fn settled_bare_snapshot(&self, prev_exit: Option<&str>, now_mono: f64) -> Self {
        let mut snap = self.clone();
        snap.prior_bare_snapshot = None;
        snap.adb_online_since_mono = None;
        let end = snap.missing_since_mono.unwrap_or(now_mono);
        if snap.no_netsim {
            snap.missed_ticks = super::SETTLE_AFTER_MISSED_TICKS;
        } else if !snap.is_settled() {
            if snap.state == "CONNECTED" || snap.state == "CONNECTED_NO_CHIPS" {
                snap.state = "DISCONNECTED".to_string();
                snap.disconnect_count += 1;
                if let Some(st) = snap.connected_start_mono.take() {
                    snap.connected_total_s += (end - st).max(0.0);
                }
            } else if prev_exit == Some("startup_timeout") {
                snap.state = "FAILED(launcher_abort)".to_string();
            } else {
                snap.state = "FAILED(worker_exit_no_connect)".to_string();
            }
        }
        snap
    }

    /// Carries cumulative connection totals from an earlier run on the same
    /// key into a newly migrated bare-serial record and sets `min_log_ts` so
    /// pre-restart daemon log entries are ignored.
    pub(crate) fn merge_prior_run(&mut self, mut prev: EmulatorNetsimRecord, now_mono: f64) {
        if prev.state == "CONNECTED" || prev.state == "CONNECTED_NO_CHIPS" {
            prev.disconnect_count += 1;
            // A held run stopped counting at its first missed tick.
            let end = prev.missing_since_mono.unwrap_or(now_mono);
            if let Some(st) = prev.connected_start_mono.take() {
                prev.connected_total_s += (end - st).max(0.0);
            }
        }
        self.disconnect_count += prev.disconnect_count;
        self.connected_total_s += prev.connected_total_s;
        self.min_log_ts = Some(self.worker_start_ts);
    }

    /// Resets per-run connection and chip state when a new worker PID replaces
    /// a previous worker on the same session key, preserving cumulative
    /// `disconnect_count` and `connected_total_s`.
    pub(crate) fn reset_for_new_worker(
        &mut self,
        worker_pid: u32,
        worker_create_time: u64,
        worker_start_ts: f64,
        _first_seen_mono: f64,
        no_netsim: bool,
        now_mono: f64,
    ) {
        if self.state == "CONNECTED" || self.state == "CONNECTED_NO_CHIPS" {
            self.disconnect_count += 1;
            let end = self.missing_since_mono.unwrap_or(now_mono);
            if let Some(st) = self.connected_start_mono.take() {
                self.connected_total_s += (end - st).max(0.0);
            }
        }
        self.avd_id = None;
        self.device_name = None;
        self.worker_pid = worker_pid;
        self.worker_create_time = worker_create_time;
        self.group_pids.clear();
        self.group_procs.clear();
        self.worker_start_ts = worker_start_ts;
        self.first_seen_mono = now_mono;
        self.no_netsim = no_netsim;
        self.state = "CONNECTING".to_string();
        self.ambiguous = false;
        self.daemon_key = None;
        self.netsim_daemon_ready_s = None;
        self.first_transport_ts = None;
        self.netsim_connect_s = None;
        self.chip_attach_s.clear();
        self.chip_ids.clear();
        self.unknown_chip_count = 0;
        self.wifi_associated_s = None;
        self.connected_start_mono = None;
        self.adb_online_since_mono = None;
        self.missing_since_mono = None;
        self.missed_ticks = 0;
        self.min_log_ts = Some(worker_start_ts);
        self.prior_bare_snapshot = None;
    }
}
