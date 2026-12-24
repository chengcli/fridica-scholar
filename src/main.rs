fn main() -> std::process::ExitCode {
    std::process::ExitCode::from(fridica_scholar::cli::run(std::env::args().collect()) as u8)
}
