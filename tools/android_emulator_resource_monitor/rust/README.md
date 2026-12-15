# Android Emulator & Device Resource Monitor (Rust Implementation)

This directory contains the Rust implementation of the Android Emulator & Device Resource Monitor.

A lightweight, cross-platform terminal tool to monitor resource consumption (CPU and RAM) on your host machine and all connected Android Emulators and physical devices.

## Features

*   **Real-Time Dashboard**: Live-updating terminal interface with color-coded bars.
*   **Host & Guest Monitoring**: Tracks CPU and RAM for your computer and all connected Android devices simultaneously.
*   **Per-Device QEMU Tracking**: Automatically maps host QEMU emulator processes to their corresponding guest devices for precise resource attribution.
*   **Host GPU Monitoring**: Tracks GPU load and memory usage (graceful fallback if not available).
*   **Network Simulator Tracking & PCAP Capture**: Monitors `netsimd` CPU/RAM, standalone daemon lifecycle outside AVDs, per-emulator transport & chip attach latency (`BT`, `WIFI`, `UWB`), live PCAP status/sizes, and opt-in PCAP harvesting (`--netsim-pcap`).
*   **Terminal Plotting**: Displays live sparklines in the dashboard and full ASCII charts in the summary file.
*   **CSV Data Export**: Supports exporting time-series data to CSV for easy analysis.
*   **Auto-Discovery**: Automatically detects when devices are connected or disconnected.
*   **Guest Swap Memory Tracking**: Tracks guest swap memory usage extracted directly from devices via ADB.
*   **Periodic Auto-Saving**: Automatically checkpoints time-series metrics to disk to prevent data loss on long 24+ hour runs.
*   **Boot Logging**: Actively logs CPU and RAM usage for the first 5 minutes of a device's connection to help analyze boot performance.
*   **Session Summary**: Generates a detailed text report on exit, including averages, peaks, and boot logs.

## Prerequisites

*   **Rust Toolchain** (cargo, rustc)
*   **ADB (Android Debug Bridge)** installed and available in your system's PATH.

## How to Build

Build the project using Cargo from this directory:

```bash
cargo build --release
```

The binary will be generated in `target/release/`.

## How to Run

You can run it directly via Cargo from this directory:

```bash
cargo run --release -- [options]
```

Or run the compiled binary directly:

```bash
./target/release/rust [options]
```

### Options

*   `-1` or `--once`: Prints the metrics once and exits immediately. Useful for automated scripts or CI environments.
*   `--no-summary`: Disables saving the session summary text file on exit.
*   `--csv`: Exports time-series data to a CSV file on exit.
*   `-o <dir>` or `--out-dir <dir>`: Directory to save session summaries and CSV files (default: current directory).
*   `-i <seconds>` or `--interval <seconds>`: Adjustable refresh rate (default: 2.0s).
*   `--headless`: Suppresses terminal UI updates completely.
*   `--auto-save-interval <minutes>`: Sets the auto-save frequency in minutes (default: 5, use 0 to disable).
*   `--netsim-pcap[=<dir>]`: Enables `netsim` packet capture for connected emulators, harvests `.pcap` files and rotation `.zip` archives into `<dir>` (default: `<out-dir>/netsim_pcaps`), and restores capture state on exit.
*   `--netsim-pcap-max-mb <mb>`: Maximum total disk space in MB to harvest under `--netsim-pcap` (default: 500).
*   `--no-netsim-log`: Disables parsing `netsim_*.log` files (falls back to socket/process inspection only).
*   `--adb-path <path>`: Explicit path to the `adb` executable, bypassing `PATH` and Android SDK auto-discovery.
*   `--device <serial|avd>`: Scope guest ADB queries, dashboard cards, and summary output to one device serial, AVD ID, or AVD display name while keeping host-wide telemetry accurate.
*   `--duration <seconds>`: Stop automatically after monitoring for the specified duration (mutually exclusive with `-1`/`--once`).
*   `-f <text|json>` or `--format <text|json>`: Output format (default: `text`). Under `json`, suppresses the TUI and emits a single `schema_version: 1` JSON document on `stdout` (`AgentSummary` or `AgentErrorReport`) for all exit `0` and exit `1` paths. In `json` mode, `--once` completes in a single tick and summary `.txt` files are skipped unless `-o`/`--out-dir` is explicitly provided.

### Exit Codes

*   `0`: Normal completion (`--once`, `--duration`, or clean `SIGINT`/`SIGTERM`/`CTRL_BREAK` interrupt).
*   `1`: Runtime or validation failure (`invalid_argument`, `adb_not_found`, bounded `--device` not found, artifact write error, or `internal_error` under `-f json`). Note: a monitoring-loop panic exits `1` with an `internal_error` JSON report only under `-f json`; in `text` mode, the summary is saved and the panic is re-raised (Rust's default panic exit status, `101`).
*   `2`: CLI syntax error or conflicting flags (such as `--once` combined with `--duration`). Raised by `clap` before `--format` is processed, so usage is written to `stderr` with no JSON document on `stdout`.

## Running Tests

Run the test suite using Cargo from this directory:

```bash
cargo test
```

Unit tests live in `tests/`, mirroring `src/` (`tests/<module>_test.rs`, `tests/main_test.rs` for `src/lib.rs`, `tests/host/host_test.rs` for `src/host/mod.rs`, and shared Unix test helpers in `tests/test_support.rs`). To run a single module's tests, filter by its module path, for example `cargo test netsim::pcap::tests`.
