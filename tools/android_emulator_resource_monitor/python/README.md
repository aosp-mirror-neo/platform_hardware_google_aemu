# Android Emulator & Device Resource Monitor (Python Implementation)

This directory contains the Python implementation of the Android Emulator & Device Resource Monitor.

A lightweight, cross-platform terminal tool to monitor resource consumption (CPU and RAM) on your host machine and all connected Android Emulators and physical devices.

## Features

*   **Real-Time Dashboard**: Live-updating terminal interface with color-coded bars.
*   **Host & Guest Monitoring**: Tracks CPU and RAM for your computer and all connected Android devices simultaneously.
*   **Per-Device QEMU Tracking**: Automatically maps host QEMU emulator processes to their corresponding guest devices for precise resource attribution.
*   **Host GPU Monitoring**: Tracks GPU load and memory usage (graceful fallback if not available).
*   **Network Simulator Tracking & PCAP Capture**: Monitors `netsimd` CPU/RAM, standalone daemon lifecycle outside AVDs, per-emulator transport & chip attach latency (`BT`, `WIFI`, `UWB`), live PCAP status/sizes, and opt-in PCAP harvesting (`--netsim-pcap`).
*   **Terminal Plotting**: Displays live sparklines in the dashboard and full ASCII charts in the summary file.
*   **CSV Data Export**: Supports exporting time-series data to CSV for easy analysis in Google Sheets.
*   **Auto-Discovery**: Automatically detects when devices are connected or disconnected.
*   **Guest Swap Memory Tracking**: Tracks guest swap memory usage extracted directly from devices via ADB.
*   **Periodic Auto-Saving**: Automatically checkpoints time-series metrics to disk to prevent data loss on long 24+ hour runs.
*   **Boot Logging**: Actively logs CPU and RAM usage for the first 5 minutes of a device's connection to help analyze boot performance.
*   **Session Summary**: Generates a detailed text report on exit, including averages, peaks, **P95 percentiles**, and boot logs.

## Prerequisites

*   **Python 3.x**
*   **ADB (Android Debug Bridge)** installed and available in your system's PATH.
*   **Root/Sudo Privileges** (Optional): Required for monitoring Intel GPUs on Linux and any GPU on macOS due to OS-level security restrictions. NVIDIA and AMD on Linux, and all GPUs on Windows work without root.

## Installation

This tool requires `psutil`, `GPUtil`, and `plotille`. Run the provided install script from this directory:

```bash
python3 install.py
```

This will install the required dependencies for your user using `pip`.

## How to Run

Open your terminal/command prompt in this directory and run:

```bash
python3 emulator_resource_monitor.py
```

### Options

*   `--once` or `-1`: Prints the metrics once and exits immediately. Useful for automated scripts or CI environments.
*   `--no-summary`: Disables saving the session summary text file on exit.
*   `--csv`: Exports time-series data to a CSV file on exit.
*   `-o <dir>` or `--out-dir <dir>`: Directory to save session summaries and CSV files (default: current directory).
*   `-i <seconds>` or `--interval <seconds>`: Adjustable refresh rate clamped from 1.0s to 10.0s (default: 2.0s).
*   `--headless`: Suppresses terminal UI updates completely (High performance for background operations).
*   `--auto-save-interval <minutes>`: Sets the auto-save frequency in minutes (default: 5, use 0 to disable).
*   `--netsim-pcap[=<dir>]`: Enables `netsim` packet capture for connected emulators, harvests `.pcap` files and rotation `.zip` archives into `<dir>` (default: `<out-dir>/netsim_pcaps`), and restores capture state on exit.
*   `--netsim-pcap-max-mb <mb>`: Maximum total disk space in MB to harvest under `--netsim-pcap` (default: 500).
*   `--no-netsim-log`: Disables parsing `netsim_*.log` files (falls back to socket/process inspection only).
*   `--adb-path <path>`: Explicit path to the `adb` executable, bypassing `PATH` and Android SDK auto-discovery.
*   `--device <serial|avd>`: Scope guest ADB queries, dashboard cards, and summary output to one device serial, AVD ID, or AVD display name while keeping host-wide telemetry accurate.
*   `--duration <seconds>`: Stop automatically after monitoring for the specified duration (mutually exclusive with `-1`/`--once`).
*   `-f <text|json>` or `--format <text|json>`: Output format (default: `text`). Under `json`, suppresses the TUI and emits a single `schema_version: 1` JSON document on `stdout` (`AgentSummary` or `AgentErrorReport`) for all exit `0` and exit `1` paths. In `json` mode, `--once` completes in a single tick and summary `.txt` files are skipped unless `-o`/`--out-dir` is explicitly provided.

### Exit Codes

*   `0`: Normal completion (`--once`, `--duration`, or clean `SIGINT`/`SIGTERM`/`SIGBREAK` interrupt).
*   `1`: Runtime or validation failure (`invalid_argument`, `adb_not_found`, bounded `--device` not found, artifact write error, or `internal_error` under `-f json`). Note: a monitoring-loop exception exits `1` with an `internal_error` JSON report under `-f json` (skipping the final summary save); in `text` mode, a fatal error logs its traceback to `stderr`, saves the summary, and exits `1` (or re-raises unhandled exceptions outside `run_session`).
*   `2`: CLI syntax error or conflicting flags (such as `--once` combined with `--duration`). Raised by `argparse` before `--format` is processed, so usage is written to `stderr` with no JSON document on `stdout`.


## Understanding the Dashboard

The dashboard is designed to be intuitive even for non-technical users:

### Colors
*   **Green**: Normal usage.
*   **Yellow**: Moderate usage, worth keeping an eye on.
*   **Red**: High usage.
*   **Red + Bold + [!!]**: Extremely high usage (above 90%), action may be needed.

### Key Metrics

#### Host System
*   **Complete System CPU**: Total CPU usage of your computer.
*   **Complete System RAM**: Total memory usage of your computer.
*   **Backup Memory (Swap) Usage**: Usage of disk space as extra memory.
*   **Memory Swapping Activity**: Rate of data moving between RAM and disk.
*   **Host GPU Load**: GPU usage percentage (if available). *Note: Intel GPUs on Linux and all GPUs on macOS require running the script with `sudo`.*
*   **Host GPU Memory**: GPU memory usage (if available).
*   **Host Thermal Temperature**: Core temperature in Celsius fetched from hardware sensors.
*   **Host Disk I/O Rate**: System wide Read/Write bandwidth in Megabytes per second (MB/s).
*   **Laptop Battery Status**: Power percentage and DC Discharging / Plugged status fetched on laptops.
*   **Network Simulator (netsim)**: CPU and RAM used by the network simulator, with process counts.
*   **Host CPU History**: Live sparkline showing CPU usage over time.

#### Guest System (Devices)
*   **Total Device CPU Usage**: Combined CPU usage across all cores of the device.
*   **Adjusted CPU Load**: Average load per CPU core.
*   **Guest RAM Usage**: Memory usage inside the Android device with absolute error logs frequency and `/data` partition disk fullness triggers.
*   **Host QEMU CPU/RAM**: Resource usage of the specific emulator process on the host, containing threads allocation (thr) and voluntary context switches (cs).
*   **Guest Swap Memory**: Tracks guest swap memory usage extracted directly from devices via ADB.

### Indicators
*   `[ONLINE]`: Appears in green for 10 seconds when a device is newly detected or reconnects.
*   `[RECORDING BOOT STATS]`: Appears in yellow when the tool is actively recording boot-time statistics for the device.
*   `[DISCONNECTED]`: Appears in red when a device disconnects. Devices will linger in the list for up to 2 minutes after disconnect (or longer if they were booting) to prevent them from disappearing immediately.

## Session Summary

When you stop the script (by pressing `Ctrl+C`), it will automatically save a summary file in the same directory with a name like `device_monitor_summary_YYYYMMDD_HHMMSS.txt`.

This file contains:
*   Session duration and total loops.
*   Host OS, CPU cores, and ADB version.
*   Average, Peak, and **P95 Percentile** CPU/RAM usage for Host, Guests, Netsim, and QEMU.
*   Full ASCII charts for Host (CPU, RAM, Swap, GPU), Netsim, and Emulator (Guest and Host QEMU) history.
*   Boot progression logs for relevant devices.

If you used the `--csv` flag, it will also generate a file like `device_monitor_data_YYYYMMDD_HHMMSS.csv` containing full time-series data.

## Running Tests

The unit tests live in `tests/`, split by subject into `host_test.py`, `guest_test.py`, `session_test.py`, `ui_summary_test.py`, `cli_plumbing_test.py`, `agent_summary_test.py`, `netsim_io_security_test.py`, `netsim_tracker_test.py`, `netsim_pcap_test.py` and `install_test.py`, with shared helpers and fixtures in `tests/test_support.py`.

Run all of them from this directory with Python's `unittest` discovery (`-p '*_test.py'` selects the `*_test.py` suites rather than `test_support.py`):

```bash
python3 -m unittest discover -s tests -p '*_test.py'
```

A single file can also be run directly, for example `python3 tests/host_test.py`.
