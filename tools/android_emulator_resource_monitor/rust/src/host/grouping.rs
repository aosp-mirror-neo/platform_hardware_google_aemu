use std::ffi::OsString;

use super::cmdline::{
    is_descendant_of_self, is_emulator_process, is_netsimd_process, is_worker_process,
    parse_cmdline_details, parse_cmdline_netsim_endpoint,
};
use super::{EmulatorProcess, HOST_CMD_TIMEOUT};

const EMU_CONSOLE_PORT_RANGE: std::ops::RangeInclusive<u16> = 5554..=5584;
#[cfg(target_os = "linux")]
const TCP_LISTEN_STATE_HEX: &str = "0A";
const HIERARCHY_PROPAGATION_PASSES: usize = 2;

fn is_emulator_console_port(port: u16) -> bool {
    EMU_CONSOLE_PORT_RANGE.contains(&port) && port.is_multiple_of(2)
}

#[cfg(any(target_os = "macos", target_os = "windows", test))]
fn parse_listening_console_port(addr: &str) -> Option<u16> {
    let port = addr.rsplit(':').next()?.parse::<u16>().ok()?;
    is_emulator_console_port(port).then_some(port)
}

#[cfg(target_os = "linux")]
fn get_socket_inodes(pid: u32) -> Vec<u64> {
    let mut inodes = Vec::new();
    if let Ok(entries) = std::fs::read_dir(format!("/proc/{}/fd", pid)) {
        for entry in entries.flatten() {
            if let Ok(link) = std::fs::read_link(entry.path()) {
                let link_str = link.to_string_lossy();
                if let Some(inode) = link_str
                    .strip_prefix("socket:[")
                    .and_then(|s| s.strip_suffix(']'))
                    .and_then(|s| s.parse::<u64>().ok())
                {
                    inodes.push(inode);
                }
            }
        }
    }
    inodes
}

#[cfg(target_os = "linux")]
pub(crate) fn get_listening_port(pid: u32) -> Option<u16> {
    let inodes = get_socket_inodes(pid);
    if inodes.is_empty() {
        return None;
    }
    for tcp_file in ["/proc/net/tcp", "/proc/net/tcp6"] {
        if let Ok(tcp) = std::fs::read_to_string(tcp_file) {
            for line in tcp.lines().skip(1) {
                let parts: Vec<&str> = line.split_whitespace().collect();
                if parts.len() >= 10 && parts[3] == TCP_LISTEN_STATE_HEX {
                    let inode = parts[9].parse::<u64>().unwrap_or(0);
                    if inodes.contains(&inode) {
                        let local = parts[1];
                        if let Some(port_hex) = local.split(':').nth(1) {
                            if let Ok(port) = u16::from_str_radix(port_hex, 16) {
                                if is_emulator_console_port(port) {
                                    return Some(port);
                                }
                            }
                        }
                    }
                }
            }
        }
    }
    None
}

#[cfg(any(target_os = "macos", test))]
fn parse_macos_lsof_listening_port(stdout: &str, pid: u32) -> Option<u16> {
    let mut current_pid: Option<u32> = None;
    for line in stdout.lines().map(str::trim) {
        if let Some(rest) = line.strip_prefix('p') {
            current_pid = rest.parse::<u32>().ok();
        } else if current_pid == Some(pid) {
            if let Some(ep) = line.strip_prefix('n') {
                if !ep.contains("->") {
                    if let Some(port) = parse_listening_console_port(ep) {
                        return Some(port);
                    }
                }
            }
        }
    }
    None
}

#[cfg(target_os = "macos")]
pub(crate) fn get_listening_port(pid: u32) -> Option<u16> {
    let pid_str = pid.to_string();
    let output = crate::netsim::run_with_timeout(
        "lsof",
        &["-n", "-P", "-F", "pn", "-a", "-iTCP", "-sTCP:LISTEN", "-p", &pid_str],
        HOST_CMD_TIMEOUT,
    )?;

    parse_macos_lsof_listening_port(&String::from_utf8_lossy(&output.stdout), pid)
}

#[cfg(any(target_os = "windows", test))]
fn parse_windows_netstat_listening_port(stdout: &str, pid: u32) -> Option<u16> {
    for line in stdout.lines() {
        let parts: Vec<&str> = line.split_whitespace().collect();
        if parts.len() >= 5 && parts[3] == "LISTENING" && parts[4].parse::<u32>().ok() == Some(pid)
        {
            if let Some(port) = parse_listening_console_port(parts[1]) {
                return Some(port);
            }
        }
    }
    None
}

#[cfg(target_os = "windows")]
pub(crate) fn get_listening_port(pid: u32) -> Option<u16> {
    let output = crate::netsim::run_with_timeout("netstat", &["-ano"], HOST_CMD_TIMEOUT)?;
    parse_windows_netstat_listening_port(&String::from_utf8_lossy(&output.stdout), pid)
}

/// One process as sampled by the host provider.
#[derive(Clone, Debug, Default)]
pub(crate) struct ProcSample {
    pub(crate) pid: u32,
    pub(crate) parent: Option<u32>,
    pub(crate) name: String,
    pub(crate) exe: Option<std::path::PathBuf>,
    pub(crate) cmd: Vec<OsString>,
    pub(crate) start_time: u64,
    pub(crate) cpu: f32,
    pub(crate) ram_mb: f64,
    /// Real uid on unix; `None` on Windows or when sysinfo has no owner.
    pub(crate) uid: Option<u32>,
}

const MAX_UNMAPPED_PORT_PROBES: u8 = 30;
const UNMAPPED_PORT_PROBE_WINDOW: std::time::Duration = std::time::Duration::from_secs(60);

#[derive(Clone, Debug)]
pub(crate) struct PortCacheEntry {
    pub(crate) port: Option<u16>,
    pub(crate) avd_name: Option<String>,
    pub(crate) explicit_avd: Option<String>,
    pub(crate) first_probe_at: std::time::Instant,
    pub(crate) unmapped_probes: u8,
}

impl PortCacheEntry {
    fn is_settled_unmapped(&self, now: std::time::Instant) -> bool {
        self.port.is_none()
            && (self.unmapped_probes >= MAX_UNMAPPED_PORT_PROBES
                || now.duration_since(self.first_probe_at) >= UNMAPPED_PORT_PROBE_WINDOW)
    }
}

pub(crate) type PortCache = std::collections::HashMap<(u32, u64), PortCacheEntry>;

/// Per-tick lookups used while grouping processes; injected so tests can use fakes.
pub(crate) struct ProcessLookups<'a> {
    pub(crate) self_pid: u32,
    /// The monitor's uid (`None` on Windows or when sysinfo has no owner).
    pub(crate) self_uid: Option<u32>,
    pub(crate) gpu_by_pid: &'a std::collections::HashMap<u32, f32>,
    pub(crate) parent_of: &'a dyn Fn(u32) -> Option<u32>,
    pub(crate) listening_port: &'a dyn Fn(u32) -> Option<u16>,
    pub(crate) proc_status: &'a dyn Fn(u32) -> (u64, u32),
    /// Environment of a process (`/proc` on Linux, sysinfo elsewhere).
    pub(crate) environ_of: &'a dyn Fn(u32) -> std::collections::HashMap<String, String>,
    /// Name of any live process, sampled or not.
    pub(crate) name_of: &'a dyn Fn(u32) -> Option<String>,
}

/// Real uid of a sysinfo process on unix; Windows SIDs are not compared.
#[cfg(unix)]
pub(crate) fn process_uid(p: &sysinfo::Process) -> Option<u32> {
    p.user_id().map(|u| **u)
}

#[cfg(not(unix))]
pub(crate) fn process_uid(_p: &sysinfo::Process) -> Option<u32> {
    None
}

/// Whether a process runs as the monitor's user.
///
/// Windows has no uids; there the temp dir a daemon reports is already per
/// logon session, so every daemon counts as the monitor's own. On unix an
/// unknown owner is treated as foreign.
pub(crate) fn is_same_user(proc_uid: Option<u32>, self_uid: Option<u32>) -> bool {
    if cfg!(windows) {
        return true;
    }
    match (proc_uid, self_uid) {
        (Some(p), Some(s)) => p == s,
        _ => false,
    }
}

pub(crate) struct ProcessAggregate {
    pub(crate) emulators: Vec<EmulatorProcess>,
    pub(crate) netsim_cpu: f32,
    pub(crate) netsim_ram_mb: f64,
    pub(crate) netsim_count: usize,
    pub(crate) netsim_daemons: Vec<crate::netsim::NetsimDaemonProc>,
    pub(crate) emu_groups: std::collections::HashMap<String, crate::netsim::EmuGroupNetsimInfo>,
}

/// Parses `(real_uid, effective_uid)` from `/proc/<pid>/status`
/// (`Uid:\t<real>\t<effective>\t<saved_set>\t<fs>`).
///
/// Unlike `stat("/proc/self")`, which Linux resets to `GLOBAL_ROOT_UID` (`0`) under
/// `PR_SET_DUMPABLE=0` and sets to `euid` otherwise, `/proc/self/status` always reports
/// the process's true real and effective UIDs.
#[cfg(any(unix, test))]
pub(crate) fn parse_proc_status_uids(status: &str) -> Option<(u32, u32)> {
    for line in status.lines() {
        if let Some(rest) = line.strip_prefix("Uid:") {
            let mut fields = rest.split_whitespace();
            let real_uid = fields.next()?.parse::<u32>().ok()?;
            let effective_uid = fields.next()?.parse::<u32>().ok()?;
            return Some((real_uid, effective_uid));
        }
    }
    None
}

#[cfg(any(target_os = "linux", test))]
fn parse_proc_status(status: &str) -> (u64, u32) {
    let mut vol: u64 = 0;
    let mut nonvol: u64 = 0;
    let mut threads: u64 = 0;
    for line in status.lines() {
        if line.starts_with("Threads:") {
            threads =
                line.split_whitespace().nth(1).and_then(|s| s.parse::<u64>().ok()).unwrap_or(0);
        } else if line.starts_with("voluntary_ctxt_switches:") {
            vol = line.split_whitespace().nth(1).and_then(|s| s.parse::<u64>().ok()).unwrap_or(0);
        } else if line.starts_with("nonvoluntary_ctxt_switches:") {
            nonvol =
                line.split_whitespace().nth(1).and_then(|s| s.parse::<u64>().ok()).unwrap_or(0);
        }
    }
    let total_cs = u32::try_from(vol.saturating_add(nonvol)).unwrap_or(u32::MAX);
    (threads, total_cs)
}

/// Returns (threads, voluntary + nonvoluntary context switches) from /proc/<pid>/status.
#[cfg(target_os = "linux")]
pub(super) fn read_proc_status(pid: u32) -> (u64, u32) {
    std::fs::read_to_string(format!("/proc/{}/status", pid))
        .map(|s| parse_proc_status(&s))
        .unwrap_or((0, 0))
}

const TOP_FIELD_SUFFIXES: &[char] = &['+', '-', '*'];

fn parse_mac_top_threads(token: &str) -> Option<u64> {
    let token = token.trim_end_matches(TOP_FIELD_SUFFIXES);
    match token.split_once('/') {
        Some((total, running)) => {
            let _ = running.parse::<u64>().ok()?;
            total.trim_end_matches(TOP_FIELD_SUFFIXES).parse::<u64>().ok()
        }
        None => token.parse::<u64>().ok(),
    }
}

fn parse_mac_top_csw(token: &str) -> Option<u32> {
    // Apple `top` prints XNU's signed 32-bit `pti_csw` slot; reinterpreting
    // negative `i32` values as `u32` preserves monotonic counts past `i32::MAX`,
    // while wider unsigned outputs saturate at `u32::MAX`.
    let trimmed = token.trim_end_matches(TOP_FIELD_SUFFIXES);
    trimmed
        .parse::<u64>()
        .map(|v| u32::try_from(v).unwrap_or(u32::MAX))
        .or_else(|_| trimmed.parse::<i32>().map(|v| v as u32))
        .ok()
}

/// Parses `(threads, context_switches)` by PID from
/// `top -e -l 1 -s 0 -F -R -pid ... -stats pid,th,csw`.
fn parse_mac_top_proc_status(stdout: &str) -> std::collections::HashMap<u32, (u64, u32)> {
    let mut statuses = std::collections::HashMap::new();
    let mut in_table = false;
    for line in stdout.lines() {
        let trimmed = line.trim();
        if trimmed.is_empty() {
            in_table = false;
            continue;
        }
        let mut cols = trimmed.split_whitespace();
        let (Some(c0), Some(c1), Some(c2), None) =
            (cols.next(), cols.next(), cols.next(), cols.next())
        else {
            continue;
        };
        if (c0, c1, c2) == ("PID", "#TH", "CSW") {
            in_table = true;
            continue;
        }
        if !in_table {
            continue;
        }
        let Some(pid) =
            c0.trim_end_matches(TOP_FIELD_SUFFIXES).parse::<u32>().ok().filter(|&pid| pid > 0)
        else {
            continue;
        };
        if let (Some(threads), Some(csw)) = (parse_mac_top_threads(c1), parse_mac_top_csw(c2)) {
            statuses.insert(pid, (threads, csw));
        }
    }
    statuses
}

/// Queries live `(threads, context_switches)` on macOS in a single `top -e` pass.
///
/// Returns `None` only when `top` fails to run, times out, or produces empty stdout;
/// when all queried PIDs exit mid-probe, `top` exits `0` without a table header and
/// this returns `Some` with an empty map so `TimedProbeCache` does not latch failure.
pub(super) fn read_mac_top_proc_status(
    pids: &[u32],
) -> Option<std::collections::HashMap<u32, (u64, u32)>> {
    let pid_strs: Vec<String> = pids
        .iter()
        .copied()
        .filter(|&pid| pid > 0 && i32::try_from(pid).is_ok())
        .map(|pid| pid.to_string())
        .collect();
    if pid_strs.is_empty() {
        return Some(std::collections::HashMap::new());
    }
    let mut args = Vec::with_capacity(9 + 2 * pid_strs.len());
    // `-e` reports cumulative counters rather than deltas; `-F -R` skips shared-lib
    // and VM-region traversals so single-sample `-l 1 -s 0` stays fast.
    args.extend_from_slice(&["-e", "-l", "1", "-s", "0", "-F", "-R"]);
    for pid_str in &pid_strs {
        args.push("-pid");
        args.push(pid_str.as_str());
    }
    args.extend_from_slice(&["-stats", "pid,th,csw"]);
    let output = crate::netsim::run_with_timeout("top", &args, HOST_CMD_TIMEOUT)?;
    if !output.status.success() || output.stdout.is_empty() {
        return None;
    }
    Some(parse_mac_top_proc_status(&String::from_utf8_lossy(&output.stdout)))
}

#[cfg(target_os = "macos")]
pub(super) fn read_proc_status(pid: u32) -> (u64, u32) {
    read_mac_top_proc_status(&[pid]).and_then(|map| map.get(&pid).copied()).unwrap_or((0, 0))
}

#[cfg(not(any(target_os = "linux", target_os = "macos")))]
pub(super) fn read_proc_status(_pid: u32) -> (u64, u32) {
    (0, 0)
}

fn is_authoritative_avd(name: Option<&str>) -> bool {
    name.is_some_and(|s| !s.is_empty() && !super::is_placeholder_avd(s))
}

fn normalized_ini_avd_name(ini: &std::collections::HashMap<String, String>) -> Option<String> {
    ini.get("avd.name")
        .filter(|s| !s.is_empty() && !super::is_placeholder_avd(s))
        .map(|s| s.replace(' ', "_"))
}

struct ResolvedEmuSample<'a> {
    sample: &'a ProcSample,
    parent: Option<u32>,
    port: Option<u16>,
    avd_name: Option<String>,
    /// AVD id from this process's own `-avd`, `-name`, `@` or `avd_id=` flag.
    explicit_avd: Option<String>,
    no_netsim: bool,
    is_worker: bool,
}

impl ResolvedEmuSample<'_> {
    fn merge_identity(
        &mut self,
        other_port: Option<u16>,
        other_avd: Option<&String>,
        other_avd_explicit: bool,
        other_no_netsim: bool,
    ) {
        if self.port.is_none() && other_port.is_some() {
            self.port = other_port;
        }
        let self_has_auth = is_authoritative_avd(self.avd_name.as_deref());
        let self_has_auth_explicit = is_authoritative_avd(self.explicit_avd.as_deref());
        let other_is_auth = is_authoritative_avd(other_avd.map(String::as_str));
        if self.avd_name.is_none()
            || (!self_has_auth && other_is_auth)
            || (!self_has_auth_explicit && other_avd_explicit && other_is_auth)
        {
            if let Some(avd) = other_avd {
                self.avd_name = Some(avd.clone());
                if other_avd_explicit {
                    self.explicit_avd = Some(avd.clone());
                } else if !self_has_auth_explicit {
                    self.explicit_avd = None;
                }
            }
        }
        if other_no_netsim {
            self.no_netsim = true;
        }
    }
}

fn prefer_authoritative_avd(primary: Option<String>, fallback: Option<String>) -> Option<String> {
    if is_authoritative_avd(primary.as_deref()) {
        primary
    } else if is_authoritative_avd(fallback.as_deref()) {
        fallback
    } else {
        primary.or(fallback)
    }
}

#[derive(Clone)]
struct EmuIdentity {
    port: Option<u16>,
    avd_name: Option<String>,
    avd_explicit: bool,
    no_netsim: bool,
}

fn collect_netsim_daemon(
    sample: &ProcSample,
    lookups: &ProcessLookups,
) -> crate::netsim::NetsimDaemonProc {
    let parent = sample.parent.or_else(|| (lookups.parent_of)(sample.pid));
    let parent_name = parent.and_then(lookups.name_of);
    crate::netsim::NetsimDaemonProc {
        pid: sample.pid,
        parent,
        parent_name,
        start_time: sample.start_time,
        exe: sample.exe.clone(),
        cmd: sample.cmd.iter().map(|s| s.to_string_lossy().into_owned()).collect(),
        environ: (lookups.environ_of)(sample.pid),
        uid: sample.uid,
        same_user: is_same_user(sample.uid, lookups.self_uid),
    }
}

fn resolve_emu_sample<'a>(
    sample: &'a ProcSample,
    lookups: &ProcessLookups,
    port_cache: &PortCache,
) -> ResolvedEmuSample<'a> {
    let cache_key = (sample.pid, sample.start_time);
    let (cmd_port, cmd_explicit_avd, fallback_avd, no_netsim) = parse_cmdline_details(&sample.cmd);
    let (port, explicit_avd, avd_name) = if let Some(cached) = port_cache.get(&cache_key) {
        let exp = prefer_authoritative_avd(cached.explicit_avd.clone(), cmd_explicit_avd);
        let avd = prefer_authoritative_avd(
            prefer_authoritative_avd(exp.clone(), cached.avd_name.clone()),
            fallback_avd,
        );
        (cached.port.or(cmd_port), exp, avd)
    } else {
        let avd = prefer_authoritative_avd(cmd_explicit_avd.clone(), fallback_avd);
        (cmd_port, cmd_explicit_avd, avd)
    };
    let parent = sample.parent.or_else(|| (lookups.parent_of)(sample.pid));
    let is_worker = is_worker_process(&sample.name, sample.exe.as_deref(), &sample.cmd);
    ResolvedEmuSample { sample, parent, port, avd_name, explicit_avd, no_netsim, is_worker }
}

/// Propagates `port`, `avd_name`, and `no_netsim` between parent and child
/// emulator processes across two passes so supervisor, worker, and GUI share
/// the same emulator identity regardless of which process carries the flag.
fn propagate_emu_hierarchy(emu_samples: &mut [ResolvedEmuSample<'_>]) {
    for _ in 0..HIERARCHY_PROPAGATION_PASSES {
        let by_pid: std::collections::HashMap<u32, EmuIdentity> = emu_samples
            .iter()
            .map(|e| {
                (
                    e.sample.pid,
                    EmuIdentity {
                        port: e.port,
                        avd_name: e.avd_name.clone(),
                        avd_explicit: is_authoritative_avd(e.explicit_avd.as_deref()),
                        no_netsim: e.no_netsim,
                    },
                )
            })
            .collect();

        for item in emu_samples.iter_mut() {
            let Some(pp) = item.parent else {
                continue;
            };
            if let Some(parent_id) = by_pid.get(&pp) {
                item.merge_identity(
                    parent_id.port,
                    parent_id.avd_name.as_ref(),
                    parent_id.avd_explicit,
                    parent_id.no_netsim,
                );
            }
        }

        let child_snapshots: Vec<(u32, EmuIdentity)> = emu_samples
            .iter()
            .filter_map(|e| {
                Some((
                    e.parent?,
                    EmuIdentity {
                        port: e.port,
                        avd_name: e.avd_name.clone(),
                        avd_explicit: is_authoritative_avd(e.explicit_avd.as_deref()),
                        no_netsim: e.no_netsim,
                    },
                ))
            })
            .collect();

        for (parent_pid, child_id) in &child_snapshots {
            for item in emu_samples.iter_mut() {
                if item.sample.pid == *parent_pid {
                    item.merge_identity(
                        child_id.port,
                        child_id.avd_name.as_ref(),
                        child_id.avd_explicit,
                        child_id.no_netsim,
                    );
                }
            }
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq)]
struct PrimaryRank {
    is_worker: bool,
    cpu: f32,
    ram_mb: f64,
    start_time: u64,
}

impl PrimaryRank {
    fn outranks(&self, prev: &Self) -> bool {
        (self.is_worker && !prev.is_worker)
            || (self.is_worker == prev.is_worker
                && (self.cpu > prev.cpu || (self.cpu == prev.cpu && self.ram_mb > prev.ram_mb)))
    }
}

struct PortGroup {
    emu: EmulatorProcess,
    primary_rank: PrimaryRank,
    primary_uid: Option<u32>,
    pids: Vec<u32>,
    member_start_times: std::collections::BTreeMap<u32, u64>,
    avd_id: Option<String>,
    no_netsim: bool,
    netsim_endpoint: Option<String>,
}

impl PortGroup {
    fn new(
        emu: EmulatorProcess,
        primary_rank: PrimaryRank,
        primary_uid: Option<u32>,
        no_netsim: bool,
        netsim_endpoint: Option<String>,
    ) -> Self {
        let pid = emu.pid;
        let member_start_times = std::collections::BTreeMap::from([(pid, primary_rank.start_time)]);
        Self {
            emu,
            primary_rank,
            primary_uid,
            pids: vec![pid],
            member_start_times,
            avd_id: None,
            no_netsim,
            netsim_endpoint,
        }
    }

    fn merge(
        &mut self,
        emu: EmulatorProcess,
        rank: PrimaryRank,
        sample_uid: Option<u32>,
        no_netsim: bool,
        endpoint: Option<String>,
    ) {
        self.pids.push(emu.pid);
        self.member_start_times.insert(emu.pid, rank.start_time);
        if no_netsim {
            self.no_netsim = true;
        }
        if self.netsim_endpoint.is_none() {
            self.netsim_endpoint = endpoint;
        }
        let is_new_primary = rank.outranks(&self.primary_rank);
        if is_new_primary {
            self.primary_rank = rank;
            self.emu.pid = emu.pid;
            self.primary_uid = sample_uid.or(self.primary_uid);
            self.emu.avd_name = prefer_authoritative_avd(emu.avd_name, self.emu.avd_name.take());
        } else {
            if self.primary_uid.is_none() {
                self.primary_uid = sample_uid;
            }
            self.emu.avd_name = prefer_authoritative_avd(self.emu.avd_name.take(), emu.avd_name);
        }
        self.emu.cpu_usage += emu.cpu_usage;
        self.emu.ram_mb += emu.ram_mb;
        self.emu.threads += emu.threads;
        self.emu.context_switches = self.emu.context_switches.saturating_add(emu.context_switches);
        if let Some(g) = emu.gpu_load {
            self.emu.gpu_load = Some(self.emu.gpu_load.unwrap_or(0.0) + g);
        }
    }
}

fn group_emu_samples(
    emu_samples: Vec<ResolvedEmuSample<'_>>,
    lookups: &ProcessLookups,
    port_cache: &mut PortCache,
    now: std::time::Instant,
) -> (std::collections::HashMap<u16, PortGroup>, Vec<EmulatorProcess>) {
    let mut port_groups: std::collections::HashMap<u16, PortGroup> =
        std::collections::HashMap::new();
    let mut unmapped_emus: Vec<EmulatorProcess> = Vec::new();

    for resolved in emu_samples {
        let sample = resolved.sample;
        let cache_key = (sample.pid, sample.start_time);
        if resolved.port.is_some() {
            port_cache.insert(
                cache_key,
                PortCacheEntry {
                    port: resolved.port,
                    avd_name: resolved.avd_name.clone(),
                    explicit_avd: resolved.explicit_avd.clone(),
                    first_probe_at: now,
                    unmapped_probes: 0,
                },
            );
        } else {
            let entry = port_cache.entry(cache_key).or_insert_with(|| PortCacheEntry {
                port: None,
                avd_name: resolved.avd_name.clone(),
                explicit_avd: resolved.explicit_avd.clone(),
                first_probe_at: now,
                unmapped_probes: 0,
            });
            if !is_authoritative_avd(entry.explicit_avd.as_deref())
                && is_authoritative_avd(resolved.explicit_avd.as_deref())
            {
                entry.avd_name = resolved.avd_name.clone();
            } else {
                entry.avd_name =
                    prefer_authoritative_avd(entry.avd_name.take(), resolved.avd_name.clone());
            }
            entry.explicit_avd =
                prefer_authoritative_avd(entry.explicit_avd.take(), resolved.explicit_avd.clone());
            entry.unmapped_probes = entry.unmapped_probes.saturating_add(1);
        }
        let (threads, context_switches) = (lookups.proc_status)(sample.pid);
        let emu = EmulatorProcess {
            pid: sample.pid,
            port: resolved.port,
            avd_name: resolved.avd_name,
            cpu_usage: sample.cpu,
            ram_mb: sample.ram_mb,
            threads,
            context_switches,
            gpu_load: lookups.gpu_by_pid.get(&sample.pid).copied(),
        };

        if let Some(port) = resolved.port {
            let rank = PrimaryRank {
                is_worker: resolved.is_worker,
                cpu: sample.cpu,
                ram_mb: sample.ram_mb,
                start_time: sample.start_time,
            };
            let endpoint = parse_cmdline_netsim_endpoint(&sample.cmd);
            let group =
                match port_groups.entry(port) {
                    std::collections::hash_map::Entry::Occupied(entry) => {
                        let g = entry.into_mut();
                        g.merge(emu, rank, sample.uid, resolved.no_netsim, endpoint);
                        g
                    }
                    std::collections::hash_map::Entry::Vacant(entry) => entry.insert(
                        PortGroup::new(emu, rank, sample.uid, resolved.no_netsim, endpoint),
                    ),
                };
            group.avd_id = prefer_authoritative_avd(group.avd_id.take(), resolved.explicit_avd);
        } else {
            unmapped_emus.push(emu);
        }
    }

    (port_groups, unmapped_emus)
}

fn expected_discovery_uid(sample_uid: Option<u32>, self_uid: Option<u32>) -> Option<u32> {
    if is_same_user(sample_uid, self_uid) { self_uid.filter(|&u| u == 0) } else { sample_uid }
}

fn finalize_port_group(
    port: u16,
    group: PortGroup,
    lookups: &ProcessLookups,
    cached_ini: Option<std::collections::HashMap<String, String>>,
) -> (EmulatorProcess, crate::netsim::EmuGroupNetsimInfo) {
    let mut emu = group.emu;
    let serial = format!("emulator-{}", port);
    let pid_ini = cached_ini.unwrap_or_else(|| {
        let env = (lookups.environ_of)(emu.pid);
        let expected_uid = expected_discovery_uid(group.primary_uid, lookups.self_uid);
        crate::netsim::discover_emulator_pid_ini(emu.pid, &env, expected_uid)
    });
    let ini_avd_id = pid_ini.get("avd.id").filter(|s| !s.is_empty()).cloned();
    let group_avd_id = group.avd_id.filter(|s| !s.is_empty());
    let emu_avd_name = emu.avd_name.clone().filter(|s| !s.is_empty());
    let avd_id = prefer_authoritative_avd(
        prefer_authoritative_avd(prefer_authoritative_avd(ini_avd_id, group_avd_id), emu_avd_name),
        normalized_ini_avd_name(&pid_ini),
    );
    emu.avd_name = avd_id.clone();
    // Only avd.name: consumers fall back to avd_id themselves and must
    // be able to tell the two apart.
    let display_name = pid_ini
        .get("avd.name")
        .filter(|s| !s.is_empty() && !super::is_placeholder_avd(s))
        .map(|s| s.replace('_', " "));
    // The emulator's gRPC plugin writes the endpoint as `netsim.endpoint`.
    let grpc_endpoint = group
        .netsim_endpoint
        .filter(|s| !s.is_empty())
        .or_else(|| pid_ini.get("netsim.endpoint").filter(|s| !s.is_empty()).cloned());
    let info = crate::netsim::EmuGroupNetsimInfo {
        serial,
        primary_pid: emu.pid,
        primary_start_time: group.primary_rank.start_time,
        pids: group.pids,
        member_start_times: group.member_start_times,
        avd_id,
        display_name,
        grpc_endpoint,
        no_netsim: group.no_netsim,
    };
    (emu, info)
}

pub(crate) fn aggregate_processes(
    samples: &[ProcSample],
    lookups: &ProcessLookups,
    port_cache: &mut PortCache,
) -> ProcessAggregate {
    let mut netsim_cpu = 0.0;
    let mut netsim_ram_mb = 0.0;
    let mut netsim_count = 0;
    let mut netsim_daemons = Vec::new();
    let mut emu_samples = Vec::new();

    for sample in samples {
        if is_descendant_of_self(sample.pid, sample.parent, lookups.self_pid, lookups.parent_of) {
            continue;
        }
        if is_netsimd_process(&sample.name, sample.exe.as_deref(), &sample.cmd) {
            netsim_cpu += sample.cpu;
            netsim_ram_mb += sample.ram_mb;
            netsim_count += 1;
            netsim_daemons.push(collect_netsim_daemon(sample, lookups));
        } else if is_emulator_process(&sample.name, sample.exe.as_deref(), &sample.cmd) {
            emu_samples.push(resolve_emu_sample(sample, lookups, port_cache));
        }
    }

    propagate_emu_hierarchy(&mut emu_samples);
    let now = std::time::Instant::now();
    let mut ini_by_pid: std::collections::HashMap<u32, std::collections::HashMap<String, String>> =
        std::collections::HashMap::new();
    let mut found_ini_identity = false;
    for item in &mut emu_samples {
        let cache_key = (item.sample.pid, item.sample.start_time);
        let already_settled = port_cache
            .get(&cache_key)
            .is_some_and(|entry| entry.port.is_some() || entry.is_settled_unmapped(now));
        if item.port.is_none() && !already_settled {
            let env = (lookups.environ_of)(item.sample.pid);
            let expected_uid = expected_discovery_uid(item.sample.uid, lookups.self_uid);
            let ini = crate::netsim::discover_emulator_pid_ini(item.sample.pid, &env, expected_uid);
            if let Some(id) = ini
                .get("avd.id")
                .filter(|s| !s.is_empty() && !super::is_placeholder_avd(s))
                .cloned()
                .or_else(|| normalized_ini_avd_name(&ini))
            {
                if !is_authoritative_avd(item.explicit_avd.as_deref()) {
                    item.explicit_avd = Some(id.clone());
                    item.avd_name = Some(id);
                    found_ini_identity = true;
                }
            }
            if let Some(p) =
                ini.get("port.serial").and_then(|s| s.parse::<u16>().ok()).filter(|&p| p > 0)
            {
                item.port = Some(p);
                found_ini_identity = true;
            }
            ini_by_pid.insert(item.sample.pid, ini);
        }
    }
    if found_ini_identity {
        propagate_emu_hierarchy(&mut emu_samples);
    }

    for check_workers in [true, false] {
        let mut found_socket_port = false;
        for item in &mut emu_samples {
            if item.is_worker != check_workers {
                continue;
            }
            let cache_key = (item.sample.pid, item.sample.start_time);
            let already_settled = port_cache
                .get(&cache_key)
                .is_some_and(|entry| entry.port.is_some() || entry.is_settled_unmapped(now));
            if item.port.is_none() && !already_settled {
                if let Some(port) = (lookups.listening_port)(item.sample.pid) {
                    item.port = Some(port);
                    found_socket_port = true;
                }
            }
        }
        if found_socket_port {
            propagate_emu_hierarchy(&mut emu_samples);
        }
    }
    let (port_groups, unmapped_emus) = group_emu_samples(emu_samples, lookups, port_cache, now);

    let mut emu_groups = std::collections::HashMap::with_capacity(port_groups.len());
    let mut emulators = Vec::with_capacity(port_groups.len() + unmapped_emus.len());
    for (port, group) in port_groups {
        let cached_ini = ini_by_pid.remove(&group.emu.pid);
        let (emu, info) = finalize_port_group(port, group, lookups, cached_ini);
        emu_groups.insert(info.serial.clone(), info);
        emulators.push(emu);
    }
    emulators.extend(unmapped_emus);

    ProcessAggregate {
        emulators,
        netsim_cpu,
        netsim_ram_mb,
        netsim_count,
        netsim_daemons,
        emu_groups,
    }
}

#[cfg(test)]
#[path = "../../tests/host/grouping_test.rs"]
mod tests;
