use crate::host::{EmulatorProcess, HostStats};
use crate::netsim;
use crate::provider::{self, GuestStats};
use std::collections::HashMap;
use std::sync::{Arc, Mutex};
use std::time::Duration;

#[cfg(unix)]
/// Runs `launch` until it stops failing with `ETXTBSY`.
///
/// A child that another test thread forks while a freshly written executable is still
/// open for writing keeps that handle until it calls `exec`; launching the file before
/// then fails with `ETXTBSY`.
pub(crate) fn retry_while_text_busy<T>(
    mut launch: impl FnMut() -> std::io::Result<T>,
) -> std::io::Result<T> {
    for _ in 0..1000 {
        match launch() {
            Err(e) if e.kind() == std::io::ErrorKind::ExecutableFileBusy => {
                std::thread::sleep(std::time::Duration::from_millis(5));
            }
            res => return res,
        }
    }
    launch()
}

/// Host provider whose emulator list and sample duration a test changes between ticks;
/// `cpu_usage` counts the samples taken.
#[derive(Clone, Default)]
pub(crate) struct ScriptedHostProvider {
    pub(crate) emulators: Arc<Mutex<Vec<EmulatorProcess>>>,
    pub(crate) emu_groups: Arc<Mutex<HashMap<String, netsim::EmuGroupNetsimInfo>>>,
    pub(crate) samples: Arc<std::sync::atomic::AtomicU32>,
    pub(crate) sample_time: Arc<Mutex<Duration>>,
}

impl provider::HostProvider for ScriptedHostProvider {
    fn get_cpu_cores(&self) -> usize {
        4
    }
    fn get_host_stats(&mut self, _: f64) -> HostStats {
        let sample = self.samples.fetch_add(1, std::sync::atomic::Ordering::SeqCst) + 1;
        std::thread::sleep(*self.sample_time.lock().unwrap());
        HostStats {
            cpu_usage: sample as f32,
            emulators: self.emulators.lock().unwrap().clone(),
            emu_groups: self.emu_groups.lock().unwrap().clone(),
            ..HostStats::initial()
        }
    }
}

/// Guest provider whose `adb devices` list, per-serial results and query duration a test
/// changes between ticks.
#[derive(Clone, Default)]
pub(crate) struct ScriptedGuestProvider {
    pub(crate) devices: Arc<Mutex<HashMap<String, String>>>,
    pub(crate) results: Arc<Mutex<HashMap<String, GuestStats>>>,
    pub(crate) query_time: Arc<Mutex<Duration>>,
}

impl provider::GuestProvider for ScriptedGuestProvider {
    async fn get_devices(&self) -> HashMap<String, String> {
        self.devices.lock().unwrap().clone()
    }
    async fn get_guest_stats(&self, serial: &str, _: &str, _: bool, _: &str) -> GuestStats {
        let result = self.results.lock().unwrap()[serial].clone();
        let query_time = *self.query_time.lock().unwrap();
        tokio::time::sleep(query_time).await;
        result
    }
}

pub(crate) fn scripted_emulator(pid: u32, port: u16) -> EmulatorProcess {
    EmulatorProcess {
        pid,
        port: Some(port),
        avd_name: Some("Pixel_6".to_string()),
        cpu_usage: 100.0,
        ram_mb: 2048.0,
        threads: 40,
        context_switches: 0,
        gpu_load: None,
    }
}

pub(crate) fn scripted_guest_stats(model: &str, is_booting: bool) -> GuestStats {
    GuestStats {
        shell_failed: false,
        model: model.to_string(),
        is_booting,
        boot_state_known: true,
        cpu_total: "50%".to_string(),
        cpu_adjusted: "12.5%".to_string(),
        ram: "40%".to_string(),
        data_space: None,
        swap: None,
        err_count: 0,
        data_pct: None,
    }
}

#[derive(Clone, Default)]
pub(crate) struct RecordingGuestProvider {
    pub(crate) devices: Arc<Mutex<HashMap<String, String>>>,
    pub(crate) queried_serials: Arc<Mutex<Vec<String>>>,
    pub(crate) model_prefix: Arc<Mutex<String>>,
    pub(crate) delay: Duration,
}

impl provider::GuestProvider for RecordingGuestProvider {
    async fn get_devices(&self) -> HashMap<String, String> {
        self.devices.lock().unwrap().clone()
    }

    async fn get_guest_stats(
        &self,
        serial: &str,
        _known_model: &str,
        _is_booting: bool,
        status: &str,
    ) -> GuestStats {
        if !self.delay.is_zero() {
            tokio::time::sleep(self.delay).await;
        }
        self.queried_serials.lock().unwrap().push(serial.to_string());
        if status != "device" {
            return GuestStats::unavailable("Unknown", false, status);
        }
        let prefix = self.model_prefix.lock().unwrap().clone();
        let label = if prefix.is_empty() { format!("Model-{serial}") } else { prefix };
        scripted_guest_stats(&label, false)
    }
}
