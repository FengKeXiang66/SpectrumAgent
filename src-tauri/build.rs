fn main() {
    // Windows loads the title-bar icon from the executable's compiled resources.
    println!("cargo:rerun-if-changed=icons/icon.ico");
    let attributes = tauri_build::Attributes::new()
        .windows_attributes(
            tauri_build::WindowsAttributes::new()
                .app_manifest(include_str!("windows-app-manifest.xml")),
        )
        .app_manifest(tauri_build::AppManifest::new().commands(&[
            "engine_status",
            "retry_engine",
            "run_smoke",
            "open_data_directory",
            "open_exports_directory",
            "open_sampling_directory",
            "open_exploration_report",
            "open_exploration_directory",
            "open_inference_report",
            "boot_probe",
            // Permission is declarative; the handler enforces fixed routes and identity.
            "datasets_forward",
            "annotations_forward",
            "preprocess_forward",
            "models_forward",
            "agent_forward",
            "agent_stream",
            "settings_forward",
            "annotations_draft_forward",
        ]));
    if let Err(error) = tauri_build::try_build(attributes) {
        eprintln!("Tauri 构建失败：{error}");
        std::process::exit(1);
    }
}
