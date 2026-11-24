use std::process::ExitCode;

#[tokio::main]
async fn main() -> ExitCode {
    emulator_resource_monitor::run_cli().await
}
