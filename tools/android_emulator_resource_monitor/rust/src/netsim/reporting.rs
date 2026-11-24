use chrono::TimeZone;
use std::collections::{BTreeMap, HashMap};

use super::*;

fn format_chip_entries<'a>(
    chips: impl Iterator<Item = (&'a str, f64, bool)>,
    unknown_chip_count: usize,
) -> String {
    let parts: Vec<String> = chips
        .map(|(kind, attach_s, approx)| {
            let prefix = if approx { "~" } else { "" };
            format!("{kind}:{prefix}{attach_s:.1}s")
        })
        .collect();
    if !parts.is_empty() {
        return parts.join(",");
    }
    if unknown_chip_count > 0 {
        return format!("chips={unknown_chip_count}");
    }
    "no-chips".to_string()
}

impl NetsimTracker {
    pub(crate) fn format_chip_summary(rec: &EmulatorNetsimRecord) -> String {
        format_chip_entries(
            rec.chip_attach_s.iter().map(|(k, &(val_s, is_approx))| (k.as_str(), val_s, is_approx)),
            rec.unknown_chip_count,
        )
    }

    fn format_chip_summary_from_records(
        chips: &[ChipAttachSummary],
        unknown_chip_count: usize,
    ) -> String {
        format_chip_entries(
            chips.iter().map(|c| (c.kind.as_str(), c.attach_s, c.approximate)),
            unknown_chip_count,
        )
    }

    fn stale_ini_names(&self) -> Vec<String> {
        let mut names: Vec<String> = self
            .stale_inis
            .keys()
            .filter_map(|p| p.file_name().map(|s| s.to_string_lossy().to_string()))
            .collect();
        names.sort();
        names
    }

    pub(crate) fn get_dashboard_snapshot(&self, now_wall: f64) -> NetsimDashboardSnapshot {
        let mut daemon_rows = Vec::new();
        let active_daemons: Vec<&DaemonRecord> =
            self.daemons.values().filter(|d| !d.exited && !d.client_mode_recorded).collect();
        for (idx, d) in active_daemons.iter().enumerate() {
            let uptime_s = (now_wall - d.start_wall).max(0.0) as u64;
            let ver = d.version.as_deref().unwrap_or("?");
            let ready_str = d
                .netsim_daemon_ready_s
                .map(|r| format!("{:.2}s", r))
                .unwrap_or_else(|| "N/A".to_string());
            let ui_str = if d.frontend_disabled { "off" } else { "on" };
            let log_str = if d.log_available { "ok" } else { "unavail" };
            let pcap_mode = if self.pcap_mgr.enabled {
                "auto"
            } else if d.pcap_flag {
                "on"
            } else {
                "off"
            };
            let pcap_str = format!("{} ({:.1}KB)", pcap_mode, d.pcap_live_bytes as f64 / 1024.0);
            let label = if active_daemons.len() == 1 {
                "Netsim Daemon".to_string()
            } else {
                format!("Netsim Daemon #{}", idx + 1)
            };
            let val = format!(
                "pid={} | v={} | up={}s | restarts={} | ready={} | conns={} | ui={} | log={} | pcap={}",
                d.pid,
                ver,
                uptime_s,
                self.restart_count,
                ready_str,
                d.active_socket_conns,
                ui_str,
                log_str,
                pcap_str
            );
            daemon_rows.push((label, val));
        }

        let daemon_status_row = if active_daemons.is_empty() {
            let stale_names = self.stale_ini_names();
            if !stale_names.is_empty() {
                Some(format!("STALE_INI ({})", stale_names.join(", ")))
            } else {
                Some("N/A".to_string())
            }
        } else {
            None
        };

        let mut best_by_serial: HashMap<&str, &EmulatorNetsimRecord> = HashMap::new();
        for rec in self.emulator_records.values() {
            let replace = match best_by_serial.get(rec.serial.as_str()) {
                None => true,
                Some(prev) => match (prev.is_inactive(), rec.is_inactive()) {
                    (true, false) => true,
                    (false, true) => false,
                    _ => rec.first_seen_mono >= prev.first_seen_mono,
                },
            };
            if replace {
                best_by_serial.insert(rec.serial.as_str(), rec);
            }
        }
        let mut emulator_rows = HashMap::new();
        for (serial, rec) in best_by_serial {
            let amb = if rec.ambiguous { " [ambiguous]" } else { "" };
            let conn_s = rec.netsim_connect_s.map(|c| format!(" {:.2}s", c)).unwrap_or_default();
            let chips = Self::format_chip_summary(rec);
            emulator_rows.insert(
                serial.to_string(),
                format!(
                    "netsim: {}{} ({}) | disc={}{}",
                    rec.state, conn_s, chips, rec.disconnect_count, amb
                ),
            );
        }

        NetsimDashboardSnapshot { daemon_rows, daemon_status_row, emulator_rows }
    }

    /// This tick's CSV columns: daemon totals and every emulator's state. Covers
    /// emulators adb does not list yet, since netsim can connect first, and ones
    /// that have exited.
    pub(crate) fn get_csv_fields(&self) -> BTreeMap<String, String> {
        let active_daemons: Vec<&DaemonRecord> =
            self.daemons.values().filter(|d| !d.exited && !d.client_mode_recorded).collect();
        let mut fields = BTreeMap::new();
        if let Some(d0) = active_daemons.first() {
            let conns: usize = active_daemons.iter().map(|d| d.active_socket_conns).sum();
            let devs: usize = active_daemons.iter().map(|d| d.joined_emulator_count).sum();
            fields.insert("netsim_up".to_string(), "1".to_string());
            fields.insert("netsim_pid".to_string(), d0.pid.to_string());
            fields.insert("netsim_restarts".to_string(), self.restart_count.to_string());
            fields.insert("netsim_conns".to_string(), conns.to_string());
            fields.insert("netsim_devices".to_string(), devs.to_string());
        } else {
            fields.insert("netsim_up".to_string(), "0".to_string());
            fields.insert("netsim_pid".to_string(), String::new());
            fields.insert("netsim_restarts".to_string(), self.restart_count.to_string());
            fields.insert("netsim_conns".to_string(), "0".to_string());
            fields.insert("netsim_devices".to_string(), "0".to_string());
        }
        for (k, rec) in &self.emulator_records {
            fields.insert(format!("netsim_state_{}", k), rec.state.clone());
        }
        fields
    }

    /// Builds a typed, deterministically sorted netsim summary snapshot shared by
    /// both human text formatting and structured JSON reporting.
    pub(crate) fn build_summary_snapshot(
        &self,
        now_mono: f64,
        device_filter: Option<&crate::cli::DeviceTarget>,
    ) -> NetsimSummarySnapshot {
        let mut raw_daemons: Vec<&DaemonRecord> =
            self.daemons.values().filter(|d| !d.client_mode_recorded).collect();
        raw_daemons.sort_by_key(|d| (d.create_time, d.pid));
        let daemons = raw_daemons
            .into_iter()
            .map(|d| {
                let status = if d.exited {
                    DaemonStatus::Exited
                } else if d.orphaned {
                    DaemonStatus::Orphaned
                } else {
                    DaemonStatus::Running
                };
                DaemonSummaryRecord {
                    pid: d.pid,
                    spawner: d.spawner.clone(),
                    version: d.version.clone(),
                    grpc_port: d.grpc_port,
                    ready_s: d.netsim_daemon_ready_s,
                    status,
                    exit_reason: d
                        .exited
                        .then(|| d.exit_reason.clone().unwrap_or_else(|| "unknown".to_string())),
                }
            })
            .collect();

        let mut emulators: Vec<EmulatorNetsimSummaryRecord> = self
            .emulator_records
            .iter()
            .filter(|(key, rec)| {
                device_filter.is_none_or(|target| {
                    let key_avd_fallback = rec.avd_id.as_deref().or_else(|| {
                        let suffix = format!("_{}", rec.serial);
                        key.strip_suffix(&suffix).filter(|s| !s.is_empty())
                    });
                    target.matches_identity(
                        &rec.serial,
                        key_avd_fallback,
                        rec.device_name.as_deref(),
                    )
                })
            })
            .map(|(key, rec)| {
                let mut tot_conn = rec.connected_total_s;
                if let Some(st) = rec.connected_start_mono {
                    let end = rec.missing_since_mono.unwrap_or(now_mono);
                    tot_conn += (end - st).max(0.0);
                }
                let chips = rec
                    .chip_attach_s
                    .iter()
                    .map(|(kind, &(attach_s, approximate))| ChipAttachSummary {
                        kind: kind.clone(),
                        attach_s,
                        approximate,
                    })
                    .collect();
                EmulatorNetsimSummaryRecord {
                    key: key.clone(),
                    serial: rec.serial.clone(),
                    device_label: rec.device_name.clone().unwrap_or_else(|| rec.serial.clone()),
                    ambiguous: rec.ambiguous,
                    state: rec.state.clone(),
                    ready_s: rec.netsim_daemon_ready_s,
                    connect_s: rec.netsim_connect_s,
                    chips,
                    unknown_chip_count: rec.unknown_chip_count,
                    wifi_associated_s: rec.wifi_associated_s,
                    disconnect_count: rec.disconnect_count,
                    connected_time_s: tot_conn,
                }
            })
            .collect();
        emulators.sort_by(|a, b| a.key.cmp(&b.key));

        let files = self
            .pcap_mgr
            .copied_files
            .iter()
            .map(|(path, &(bytes, _))| PcapFileSummary { path: path.clone(), bytes })
            .collect();
        let pcap = PcapSummaryRecord {
            enabled: self.pcap_mgr.enabled,
            files,
            notes: self.pcap_mgr.skipped_notes.clone(),
        };

        NetsimSummarySnapshot {
            daemons,
            restart_count: self.restart_count,
            stale_inis: self.stale_ini_names(),
            emulators,
            pcap,
        }
    }

    pub(super) fn format_summary_sections_from_snapshot(
        snapshot: &NetsimSummarySnapshot,
        timeline: &[(f64, String)],
    ) -> Vec<String> {
        let mut lines = vec!["Netsim daemon lifecycle:".to_string()];
        if timeline.is_empty() && snapshot.daemons.is_empty() {
            lines.push("  No netsimd daemon activity observed.".to_string());
        } else {
            for d in &snapshot.daemons {
                let status = match d.status {
                    DaemonStatus::Exited => {
                        format!("EXITED({})", d.exit_reason.as_deref().unwrap_or("unknown"))
                    }
                    DaemonStatus::Orphaned => "ORPHANED".to_string(),
                    DaemonStatus::Running => "RUNNING".to_string(),
                };
                let ready_s =
                    d.ready_s.map(|r| format!("{:.2}s", r)).unwrap_or_else(|| "N/A".to_string());
                lines.push(format!(
                    "  Daemon pid={} spawner={} version={} port={} ready_s={} status={} restarts={}",
                    d.pid,
                    d.spawner,
                    d.version.as_deref().unwrap_or("N/A"),
                    d.grpc_port.map(|p| p.to_string()).unwrap_or_else(|| "N/A".to_string()),
                    ready_s,
                    status,
                    snapshot.restart_count
                ));
            }
            for (ts, ev) in timeline {
                let dt = chrono::Local
                    .timestamp_opt(*ts as i64, 0)
                    .single()
                    .unwrap_or_else(chrono::Local::now);
                lines.push(format!("  [{}] {}", dt.format("%H:%M:%S"), ev));
            }
        }
        lines.push(String::new());

        lines.push("Netsim attach:".to_string());
        if snapshot.emulators.is_empty() {
            lines.push("  No emulator netsim sessions recorded.".to_string());
        } else {
            for rec in &snapshot.emulators {
                let ready_s =
                    rec.ready_s.map(|r| format!("{:.2}s", r)).unwrap_or_else(|| "N/A".to_string());
                let conn_s = rec
                    .connect_s
                    .map(|c| format!("{:.2}s", c))
                    .unwrap_or_else(|| "N/A".to_string());
                let chips =
                    Self::format_chip_summary_from_records(&rec.chips, rec.unknown_chip_count);
                let wifi_s = rec
                    .wifi_associated_s
                    .map(|w| format!("{:.2}s", w))
                    .unwrap_or_else(|| "N/A".to_string());
                let amb = if rec.ambiguous { " (ambiguous)" } else { "" };
                lines.push(format!(
                    "  {} ({}){}: state={} ready_s={} connect_s={} chips=[{}] wifi_assoc_s={} disconnects={} connected_time={:.1}s",
                    rec.key,
                    rec.device_label,
                    amb,
                    rec.state,
                    ready_s,
                    conn_s,
                    chips,
                    wifi_s,
                    rec.disconnect_count,
                    rec.connected_time_s
                ));
            }
        }
        lines.push(String::new());

        lines.push("Netsim pcap manifest:".to_string());
        if !snapshot.pcap.enabled {
            lines.push("  Pcap collection disabled (pass --netsim-pcap).".to_string());
        } else {
            if snapshot.pcap.files.is_empty() {
                lines.push("  No pcap files copied.".to_string());
            } else {
                for f in &snapshot.pcap.files {
                    lines.push(format!("  {} ({} bytes)", f.path, f.bytes));
                }
            }
            for note in &snapshot.pcap.notes {
                lines.push(format!("  Note: {}", note));
            }
        }
        lines.push(String::new());
        lines
    }

    #[cfg(test)]
    pub(super) fn format_summary_sections(&self, now_mono: f64) -> Vec<String> {
        let snapshot = self.build_summary_snapshot(now_mono, None);
        Self::format_summary_sections_from_snapshot(&snapshot, &self.timeline)
    }

    pub(crate) fn format_summary_sections_for_snapshot(
        &self,
        snapshot: &NetsimSummarySnapshot,
    ) -> Vec<String> {
        Self::format_summary_sections_from_snapshot(snapshot, &self.timeline)
    }
}
