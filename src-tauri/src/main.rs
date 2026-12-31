#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

#[cfg(all(debug_assertions, not(feature = "custom-protocol")))]
mod acceptance;
mod boot;

use boot::{BootAction, NORMAL_TITLE, PENDING_TITLE, TitleRecovery, boot_decision};
use serde_json::json;
use spectrum_agent::{
    engine_path::EngineSelection,
    health::{SmokeFailure, SmokeMetrics},
    logging::ShellLog,
    workspace_root,
    state::Phase,
    supervisor::{EngineSupervisor, Snapshot, SupervisorEvent, SupervisorHandle},
    win32::NativeWin32,
};
use std::{
    collections::{BTreeMap, btree_map::Entry},
    path::{Path, PathBuf},
    sync::{
        Arc, Mutex,
        atomic::{AtomicBool, Ordering},
    },
    time::{Duration, Instant},
};
use tauri::{Emitter, Manager};
use tauri_plugin_opener::OpenerExt;

struct Desktop {
    supervisor: SupervisorHandle,
    data_root: PathBuf,
    log: ShellLog,
    closing: AtomicBool,
    exit_allowed: AtomicBool,
}

struct BootGeneration {
    started: Instant,
    started_at: String,
    reload_attempted: bool,
    finished: bool,
}

#[derive(Default)]
struct BootMonitor {
    // This belongs to the live WebView document, not to the engine generation.
    boot_at: Option<String>,
    generations: BTreeMap<u64, BootGeneration>,
    title_recovery: TitleRecovery,
}

impl BootMonitor {
    fn document_started(&mut self) {
        self.boot_at = None;
    }

    fn begin_generation(&mut self, generation: u64) -> bool {
        if let Entry::Vacant(entry) = self.generations.entry(generation) {
            entry.insert(BootGeneration {
                started: Instant::now(),
                started_at: chrono::Utc::now().to_rfc3339_opts(chrono::SecondsFormat::Millis, true),
                reload_attempted: false,
                finished: false,
            });
            true
        } else {
            false
        }
    }

    fn decide(&mut self, generation: u64, elapsed: Duration) -> Option<BootAction> {
        let current = self.generations.get_mut(&generation)?;
        if current.finished {
            return None;
        }
        let action = boot_decision(self.boot_at.is_some(), current.reload_attempted, elapsed);
        if action == BootAction::Reload {
            current.reload_attempted = true;
        }
        if self.boot_at.is_some() || action == BootAction::GiveUp {
            current.finished = true;
        }
        Some(action)
    }
}

#[tauri::command]
fn boot_probe(
    app: tauri::AppHandle,
    state: tauri::State<'_, Desktop>,
    monitor: tauri::State<'_, Mutex<BootMonitor>>,
) -> Result<(), String> {
    let generation = state.supervisor.snapshot()?.generation_id;
    let timestamp = chrono::Utc::now().to_rfc3339_opts(chrono::SecondsFormat::Millis, true);
    let restore = {
        let mut guard = monitor.lock().map_err(|_| "boot monitor lock poisoned".to_owned())?;
        guard.boot_at = Some(timestamp.clone());
        guard.title_recovery.take_restore()
    };
    if restore {
        // A late document boot invalidates the fallback title. Restore the
        // declared window title on the main thread, same as the degradation.
        let host = app.clone();
        let log = state.log.clone();
        let target_generation = generation;
        let dispatched = app.run_on_main_thread(move || {
            let result = host.get_webview_window("main")
                .ok_or_else(|| "main window unavailable".to_owned())
                .and_then(|window| window.set_title(NORMAL_TITLE).map_err(|error| error.to_string()));
            let _ = log.event("boot_title_restored", json!({
                "generation_id": target_generation,
                "title": NORMAL_TITLE,
                "success": result.is_ok(),
                "error": result.err(),
            }));
        });
        let _ = state.log.event("boot_title_restore_dispatched", json!({
            "generation_id": generation, "success": dispatched.is_ok(),
        }));
    }
    state.log.event("boot_received", json!({"generation_id":generation,"boot_at":timestamp}))
        .map_err(|error| error.to_string())
}

#[tauri::command]
fn engine_status(state: tauri::State<'_, Desktop>) -> Result<Snapshot, String> {
    state.supervisor.snapshot()
}
#[tauri::command]
fn retry_engine(state: tauri::State<'_, Desktop>) -> Result<(), String> {
    state.supervisor.retry()
}
#[tauri::command]
async fn run_smoke(state: tauri::State<'_, Desktop>) -> Result<SmokeMetrics, SmokeFailure> {
    let supervisor = state.supervisor.clone();
    tauri::async_runtime::spawn_blocking(move || supervisor.run_smoke())
        .await
        .map_err(|_| SmokeFailure::Transport)?
}
// Approved D1: the same constrained dataset command serves debug and release.
#[tauri::command]
async fn datasets_forward(
    state: tauri::State<'_, Desktop>,
    request: spectrum_agent::datasets_dev::DatasetRequest,
) -> Result<serde_json::Value, spectrum_agent::datasets_dev::ForwardError> {
    use spectrum_agent::datasets_dev::{ForwardError, forward};
    let supervisor = state.supervisor.clone();
    tauri::async_runtime::spawn_blocking(move || {
        let (generation, identity) = supervisor.dataset_identity()
            .map_err(|_| ForwardError::new("ENGINE_NOT_READY", "数据引擎尚未就绪"))?;
        let result = forward(&identity, &request);
        let current = supervisor.snapshot()
            .map_err(|_| ForwardError::new("ENGINE_NOT_READY", "无法核验当前引擎代次"))?;
        if current.generation_id != generation || current.phase != Phase::Ready {
            return Err(ForwardError::new("STALE_RESPONSE", "引擎代次已变化，请重试"));
        }
        result
    }).await.map_err(|_| ForwardError::new("WORKER_FAILED", "数据请求工作线程失败"))?
}
// TASK-04 §5.7: annotations_forward release registration approved 2026-10-20.
#[tauri::command]
async fn annotations_forward(
    state: tauri::State<'_, Desktop>,
    request: serde_json::Value,
) -> Result<serde_json::Value, spectrum_agent::annotation::ForwardError> {
    use spectrum_agent::annotation::{ForwardError, forward, parse_request};
    // Convert enum deserialization errors into ForwardError before any I/O.
    let request = parse_request(request)?;
    let supervisor = state.supervisor.clone();
    tauri::async_runtime::spawn_blocking(move || {
        let (generation, identity) = supervisor.dataset_identity()
            .map_err(|_| ForwardError::new("ENGINE_NOT_READY", "数据引擎尚未就绪"))?;
        let result = forward(&identity, &request);
        let current = supervisor.snapshot()
            .map_err(|_| ForwardError::new("ENGINE_NOT_READY", "无法核验当前引擎代次"))?;
        if current.generation_id != generation || current.phase != Phase::Ready {
            return Err(ForwardError::new("STALE_RESPONSE", "引擎代次已变化，请重试"));
        }
        result
    }).await.map_err(|_| ForwardError::new("WORKER_FAILED", "数据请求工作线程失败"))?
}
#[tauri::command]
async fn models_forward(
    state: tauri::State<'_, Desktop>, request: serde_json::Value,
) -> Result<serde_json::Value, spectrum_agent::models::ForwardError> {
    use spectrum_agent::models::{ForwardError, forward_traced, parse_request, request_id};
    let supervisor=state.supervisor.clone();
    let log = state.log.clone();
    tauri::async_runtime::spawn_blocking(move || {
        let trace = request_id();
        let started = std::time::Instant::now();
        let _ = log.event("model_invoke_enter", json!({"request_id":trace}));
        let (generation,identity)=supervisor.dataset_identity().map_err(|_|ForwardError::new("ENGINE_NOT_READY","引擎尚未就绪"))?;
        let request=parse_request(request)?;
        let _ = log.event("model_request_send", json!({"request_id":trace,"generation":generation,"boot_id":identity.boot_id}));
        let result=forward_traced(&identity,&request,&trace);
        let _ = log.event("model_request_return", json!({"request_id":trace,"elapsed_ms":started.elapsed().as_millis(),
            "error":result.as_ref().err().map(|e|e.error.as_str())}));
        let current=supervisor.snapshot().map_err(|_|ForwardError::new("ENGINE_NOT_READY","无法核验引擎代次"))?;
        spectrum_agent::preprocess::validate_generation(generation,&current)?;
        result
    }).await.map_err(|_|ForwardError::new("WORKER_FAILED","建模工作线程失败"))?
}
// TASK-05 §11.5/R13/R14: fixed preprocessing operations, 300s request timeout.
#[tauri::command]
async fn preprocess_forward(
    state: tauri::State<'_, Desktop>,
    request: serde_json::Value,
) -> Result<serde_json::Value, spectrum_agent::preprocess::ForwardError> {
    use spectrum_agent::preprocess::{ForwardError, forward, parse_request, validate_generation};
    let supervisor = state.supervisor.clone();
    tauri::async_runtime::spawn_blocking(move || {
        let (generation, identity) = supervisor.dataset_identity()
            .map_err(|_| ForwardError::new("ENGINE_NOT_READY", "数据引擎尚未就绪"))?;
        let request = parse_request(request)?;
        let result = forward(&identity, &request);
        let current = supervisor.snapshot()
            .map_err(|_| ForwardError::new("ENGINE_NOT_READY", "无法核验当前引擎代次"))?;
        validate_generation(generation, &current)?;
        result
    }).await.map_err(|_| ForwardError::new("WORKER_FAILED", "数据请求工作线程失败"))?
}
#[tauri::command]
async fn open_data_directory(
    app: tauri::AppHandle,
    state: tauri::State<'_, Desktop>,
) -> Result<(), String> {
    let root = state.data_root.to_string_lossy().into_owned();
    tauri::async_runtime::spawn_blocking(move || app.opener().open_path(root, None::<&str>))
        .await
        .map_err(|_| "打开数据目录的工作线程失败。".to_owned())?
        .map_err(|_| "无法打开数据目录。".to_owned())
}

fn exports_directory(root: &std::path::Path, cube_id: &str) -> Result<PathBuf, String> {
    if cube_id.len() != 36
        || !cube_id.bytes().enumerate().all(|(i, c)| {
            if matches!(i, 8 | 13 | 18 | 23) {
                c == b'-'
            } else {
                c.is_ascii_hexdigit()
            }
        })
    {
        return Err("数据集标识必须为规范 UUID。".to_owned());
    }
    Ok(root.join("exports").join(cube_id.to_ascii_lowercase()))
}

#[tauri::command]
async fn open_exports_directory(
    app: tauri::AppHandle,
    state: tauri::State<'_, Desktop>,
    cube_id: String,
) -> Result<(), String> {
    exports_directory(&state.data_root, &cube_id)?; // Validate the fixed dataset identity.
    let response = annotations_forward(state, serde_json::json!({"op":"export_directory","id":cube_id})).await
        .map_err(|_| "无法读取项目导出目录。".to_owned())?;
    let directory = response.get("path").and_then(|value| value.as_str())
        .filter(|value| std::path::Path::new(value).is_absolute())
        .ok_or_else(|| "项目导出目录无效。".to_owned())?.to_owned();
    tauri::async_runtime::spawn_blocking(move || app.opener().open_path(directory, None::<&str>))
        .await
        .map_err(|_| "打开投影目录的工作线程失败。".to_owned())?
        .map_err(|_| "无法打开 JSON 所在文件夹。".to_owned())
}

fn sampling_directory(card: &serde_json::Value, table_id: &str) -> Result<PathBuf, String> {
    if card["status"] != "succeeded" || card["table_id"].as_str() != Some(table_id) {
        return Err("采样结果已变化。".to_owned());
    }
    let files = &card["exports"];
    let folder = files["csv"].as_str().or_else(|| files["npz"].as_str())
        .and_then(|s| std::path::Path::new(s).parent())
        .filter(|p| p.is_absolute() && p.ends_with("exports/光谱采样"))
        .ok_or_else(|| "采样导出目录不可用。".to_owned())?;
    Ok(folder.to_path_buf())
}

#[tauri::command]
async fn open_sampling_directory(
    app: tauri::AppHandle,
    state: tauri::State<'_, Desktop>,
    session_id: String,
    table_id: String,
) -> Result<(), String> {
    // Only the current table's published location can be opened. No path from the renderer.
    let response = agent_forward(state, serde_json::json!({
        "op":"extractions","action":"current","body":{"session_id":session_id,"sampling":true}
    })).await.map_err(|_| "无法核对采样结果。".to_owned())?;
    let card = &response["card"];
    let folder = sampling_directory(card, &table_id)?;
    if !folder.is_dir() {
        return Err("采样导出目录不可用。".to_owned());
    }
    let folder = folder.to_string_lossy().into_owned();
    tauri::async_runtime::spawn_blocking(move || app.opener().open_path(folder, None::<&str>))
        .await.map_err(|_| "打开目录的工作线程失败。".to_owned())?
        .map_err(|_| "无法打开采样导出目录。".to_owned())
}

async fn open_exploration_output(
    app: tauri::AppHandle, state: tauri::State<'_, Desktop>, run_id: String, directory: bool,
) -> Result<(), String> {
    let response = agent_forward(state, serde_json::json!({"op":"exploration_report_location","run_id":run_id}))
        .await.map_err(|_| "请核对当前项目和探索报告。".to_owned())?;
    tauri::async_runtime::spawn_blocking(move || {
        if response["run_id"].as_str() != Some(run_id.as_str()) {
            return Err("探索记录不匹配。".to_owned());
        }
        let root = PathBuf::from(response["exploration_root"].as_str().ok_or("探索目录无效。")?);
        let digest = response["report_sha256"].as_str().ok_or("缺少报告摘要。")?;
        let mut path = spectrum_agent::agent::verified_exploration_report(&root, &run_id, digest)
            .map_err(|err| err.detail)?;
        if directory {
            path.pop();
        }
        app.opener().open_path(path.to_string_lossy().into_owned(), None::<&str>)
            .map_err(|_| "无法打开探索报告或目录。".to_owned())
    }).await.map_err(|_| "打开报告的工作线程失败。".to_owned())?
}

#[tauri::command]
async fn open_exploration_report(app: tauri::AppHandle, state: tauri::State<'_, Desktop>, run_id: String) -> Result<(), String> {
    open_exploration_output(app, state, run_id, false).await
}

#[tauri::command]
async fn open_exploration_directory(app: tauri::AppHandle, state: tauri::State<'_, Desktop>, run_id: String) -> Result<(), String> {
    open_exploration_output(app, state, run_id, true).await
}

#[tauri::command]
async fn open_inference_report(
    app: tauri::AppHandle,
    state: tauri::State<'_, Desktop>,
    session_id: String,
    model_id: String,
    run_id: String,
) -> Result<(), String> {
    let response = agent_forward(state, serde_json::json!({"op":"inference_report_location","id":session_id,"model_id":model_id,"run_id":run_id})).await
        .map_err(|_| "无法核验项目中的对比报告。".to_owned())?;
    let root = response.get("archive_root").and_then(|value| value.as_str()).map(PathBuf::from)
        .filter(|path| path.is_absolute()).ok_or_else(|| "项目归档目录无效。".to_owned())?;
    tauri::async_runtime::spawn_blocking(move || {
        let canonical_root = root.canonicalize().map_err(|_| "实验归档目录不可用。".to_owned())?;
        let digest = response.get("report_sha256").map(|v| v.as_str().ok_or("对比报告摘要无效。")).transpose()?;
        let report = spectrum_agent::agent::comparison_report_path(&canonical_root,&model_id,&run_id,digest)
            .map_err(|_| "模型、推理任务或报告摘要无效。".to_owned())?;
        let requested = spectrum_agent::agent::comparison_report_path(&root,&model_id,&run_id,digest)
            .map_err(|_| "模型、推理任务或报告摘要无效。".to_owned())?;
        let actual = requested.canonicalize().map_err(|_| "请先生成并核验对比报告。".to_owned())?;
        if actual != report || !actual.is_file() {
            return Err("报告路径越出归档或已变化。".to_owned());
        }
        app.opener().open_path(requested.to_string_lossy().into_owned(),None::<&str>)
            .map_err(|_| "无法在系统浏览器打开对比报告。".to_owned())
    }).await.map_err(|_| "打开对比报告的工作线程失败。".to_owned())?
}

#[cfg(test)]
mod exports_tests {
    use super::{exports_directory, sampling_directory};

    #[test]
    fn sampling_folder_requires_current_successful_table_and_export() {
        let folder = std::env::temp_dir().join("exports").join("光谱采样");
        let mut card = serde_json::json!({"status":"succeeded", "table_id":"table",
            "exports":{"csv":folder.join("data.csv")}});
        assert_eq!(sampling_directory(&card, "table").unwrap(), folder);
        assert!(sampling_directory(&card, "stale").is_err());
        card["status"] = "running".into();
        assert!(sampling_directory(&card, "table").is_err());
        card["status"] = "succeeded".into();
        card["exports"] = serde_json::json!({"npz":folder.join("data.npz")});
        assert_eq!(sampling_directory(&card, "table").unwrap(), folder);
        card["exports"] = serde_json::json!({"csv":"../exports/光谱采样/data.csv"});
        assert!(sampling_directory(&card, "table").is_err());
    }

    #[test]
    fn export_folder_is_scoped_to_a_canonical_cube_uuid() -> Result<(), String> {
        let root = std::path::Path::new("E:/isolated-app");
        let id = "ABCDEFAB-CDEF-ABCD-EFAB-CDEFABCDEFAB";
        assert_eq!(
            exports_directory(root, id)?,
            root.join("exports").join(id.to_ascii_lowercase())
        );
        Ok(())
    }

    #[test]
    fn export_folder_rejects_paths_and_malformed_ids() {
        for id in [
            "../other",
            "E:/other",
            "",
            "abcdefab-cdef-abcd-efab-cdefabcdefa/",
            "../00000000000000000000000000000000",
        ] {
            assert!(exports_directory(std::path::Path::new("E:/isolated-app"), id).is_err());
        }
    }
}

// TASK-07 R11/R12: fixed agent operations, collected SSE, same generation gate.
#[tauri::command]
async fn agent_forward(
    state: tauri::State<'_, Desktop>,
    request: serde_json::Value,
) -> Result<serde_json::Value, spectrum_agent::agent::ForwardError> {
    use spectrum_agent::agent::{ForwardError, forward, parse_request, validate_generation};
    let supervisor = state.supervisor.clone();
    tauri::async_runtime::spawn_blocking(move || {
        let (generation, identity) = supervisor.dataset_identity()
            .map_err(|_| ForwardError::new("ENGINE_NOT_READY", "数据引擎尚未就绪"))?;
        let request = parse_request(request)?;
        let result = forward(&identity, &request);
        let current = supervisor.snapshot()
            .map_err(|_| ForwardError::new("ENGINE_NOT_READY", "无法核验当前引擎代次"))?;
        validate_generation(generation, &current)?;
        result
    }).await.map_err(|_| ForwardError::new("WORKER_FAILED", "请求工作线程失败"))?
}

#[tauri::command]
async fn agent_stream(
    state: tauri::State<'_, Desktop>,
    request: serde_json::Value,
    on_event: tauri::ipc::Channel<serde_json::Value>,
    reply_delta: Option<bool>,
) -> Result<serde_json::Value, spectrum_agent::agent::ForwardError> {
    use spectrum_agent::agent::{ForwardError, forward_stream, parse_request, validate_generation};
    let supervisor = state.supervisor.clone();
    tauri::async_runtime::spawn_blocking(move || {
        let (generation, identity) = supervisor.dataset_identity()
            .map_err(|_| ForwardError::new("ENGINE_NOT_READY", "数据引擎尚未就绪"))?;
        // This validation runs before any event or HTTP call. Transport errors
        // after this point still require journal reconciliation.
        let request = parse_request(request).map_err(|mut err| {
            err.context = serde_json::json!({"pre_execution": true});
            err
        })?;
        forward_stream(&identity, &request, reply_delta.unwrap_or(false), |event| {
            let current = supervisor.snapshot()
                .map_err(|_| ForwardError::new("ENGINE_NOT_READY", "无法核验当前引擎代次"))?;
            validate_generation(generation, &current)?;
            on_event.send(event).map_err(|_| ForwardError::new("TRANSPORT", "会话事件通道已关闭"))
        })?;
        let current = supervisor.snapshot()
            .map_err(|_| ForwardError::new("ENGINE_NOT_READY", "无法核验当前引擎代次"))?;
        validate_generation(generation, &current)?;
        on_event.send(json!({"event":"stream_end","data":null}))
            .map_err(|_| ForwardError::new("TRANSPORT", "会话事件通道已关闭"))?;
        Ok(json!({"events":[]}))
    }).await.map_err(|_| ForwardError::new("WORKER_FAILED", "请求工作线程失败"))?
}

#[tauri::command]
async fn settings_forward(
    state: tauri::State<'_, Desktop>,
    request: serde_json::Value,
) -> Result<serde_json::Value, spectrum_agent::settings::ForwardError> {
    use spectrum_agent::settings::{ForwardError, forward, parse_request, validate_generation};
    let supervisor = state.supervisor.clone();
    tauri::async_runtime::spawn_blocking(move || {
        let (generation, identity) = supervisor.dataset_identity()
            .map_err(|_| ForwardError::new("ENGINE_NOT_READY", "数据引擎尚未就绪"))?;
        let request = parse_request(request)?;
        let result = forward(&identity, &request);
        let current = supervisor.snapshot()
            .map_err(|_| ForwardError::new("ENGINE_NOT_READY", "无法核验当前引擎代次"))?;
        validate_generation(generation, &current)?;
        result
    }).await.map_err(|_| ForwardError::new("WORKER_FAILED", "请求工作线程失败"))?
}

#[tauri::command]
async fn annotations_draft_forward(
    state: tauri::State<'_, Desktop>,
    request: serde_json::Value,
) -> Result<serde_json::Value, spectrum_agent::annotations_draft::ForwardError> {
    use spectrum_agent::annotations_draft::{ForwardError, forward, parse_request, validate_generation};
    let supervisor = state.supervisor.clone();
    tauri::async_runtime::spawn_blocking(move || {
        let (generation, identity) = supervisor.dataset_identity()
            .map_err(|_| ForwardError::new("ENGINE_NOT_READY", "数据引擎尚未就绪"))?;
        let request = parse_request(request)?;
        let result = forward(&identity, &request);
        let current = supervisor.snapshot()
            .map_err(|_| ForwardError::new("ENGINE_NOT_READY", "无法核验当前引擎代次"))?;
        validate_generation(generation, &current)?;
        result
    }).await.map_err(|_| ForwardError::new("WORKER_FAILED", "请求工作线程失败"))?
}

fn begin_shutdown(app: &tauri::AppHandle, exit_code: i32) {
    let Some(state) = app.try_state::<Desktop>() else {
        return;
    };
    if state.closing.swap(true, Ordering::AcqRel) {
        return;
    }
    let supervisor = state.supervisor.clone();
    let app = app.clone();
    let _ = supervisor.stop();
    tauri::async_runtime::spawn_blocking(move || {
        let result = supervisor.shutdown_and_join();
        if let Some(state) = app.try_state::<Desktop>() {
            let _ = state
                .log
                .event("host_cleanup_completed", json!({"success":result.is_ok()}));
            // Processing data is durable. Only generation-owned process and
            // handshake resources are cleaned up by the supervisor.
            let _ = state.log.event("workspace_data_preserved", json!({}));
            // Opt-in acceptance only: let the existing bounded observer capture
            // React's Stopping DOM after engine cleanup, without blocking the UI.
            #[cfg(all(debug_assertions, not(feature = "custom-protocol")))]
            if acceptance::enabled() {
                let _ = state.log.event(
                    "acceptance_close_capture_window",
                    json!({"duration_ms":350}),
                );
                std::thread::sleep(std::time::Duration::from_millis(350));
            }
            state.exit_allowed.store(true, Ordering::Release);
        }
        app.exit(if result.is_ok() { exit_code } else { 1 });
    });
}

fn show_window(app: &tauri::AppHandle, log: &ShellLog, generation: u64, activate: bool) {
    if let Some(window) = app.get_webview_window("main") {
        let shown = window.show().is_ok();
        let visible = window.is_visible().ok();
        if activate {
            let _ = window.unminimize();
            let _ = window.set_focus();
        }
        let _ = log.event(
            "window_shown",
            json!({"generation_id":generation,"success":shown,"visible":visible,"activated":activate}),
        );
        start_boot_monitor(app, log, generation);
    }
}

fn early_window_enabled() -> bool {
    std::env::var("SPECTRUMAGENT_EARLY_WINDOW").as_deref() != Ok("0")
}

fn start_boot_monitor(app: &tauri::AppHandle, log: &ShellLog, generation: u64) {
    let Some(state) = app.try_state::<Mutex<BootMonitor>>() else { return; };
    let Ok(mut monitor) = state.lock() else { return; };
    if !monitor.begin_generation(generation) { return; }
    drop(monitor);
    let app = app.clone();
    let thread_log = log.clone();
    let done = Arc::new(AtomicBool::new(false));
    let result = std::thread::Builder::new().name(format!("boot-monitor-{generation}")).spawn(move || {
        while !done.load(Ordering::Acquire) {
            let host = app.clone();
            let finished = done.clone();
            if app.run_on_main_thread(move || {
                let Some(desktop) = host.try_state::<Desktop>() else { finished.store(true, Ordering::Release); return; };
                let active = desktop.supervisor.snapshot().is_ok_and(|snapshot| snapshot.generation_id == generation);
                if !active || desktop.closing.load(Ordering::Acquire) { finished.store(true, Ordering::Release); return; }
                let Some(state) = host.try_state::<Mutex<BootMonitor>>() else { finished.store(true, Ordering::Release); return; };
                let Ok(mut monitor) = state.lock() else { finished.store(true, Ordering::Release); return; };
                let Some(current) = monitor.generations.get(&generation) else { finished.store(true, Ordering::Release); return; };
                let elapsed = current.started.elapsed();
                let Some(action) = monitor.decide(generation, elapsed) else { finished.store(true, Ordering::Release); return; };
                if monitor.boot_at.is_some() { finished.store(true, Ordering::Release); return; }
                let Some(window) = host.get_webview_window("main") else { finished.store(true, Ordering::Release); return; };
                match action {
                    BootAction::Wait => {}
                    BootAction::Reload => {
                        let result = window.eval("location.reload()");
                        let _ = desktop.log.event("boot_reload", json!({"generation_id":generation,
                            "elapsed_ms":elapsed.as_millis(),"success":result.is_ok(),"error":result.err().map(|e|e.to_string())}));
                    }
                    BootAction::GiveUp => {
                        finished.store(true, Ordering::Release);
                        let _ = desktop.log.event("boot_timeout_final", json!({"generation_id":generation,"elapsed_ms":elapsed.as_millis()}));
                        let result = window.set_title(PENDING_TITLE);
                        if result.is_ok() {
                            monitor.title_recovery.mark_degraded();
                        }
                        let _ = desktop.log.event("boot_title_changed", json!({"generation_id":generation,"title":PENDING_TITLE,
                            "success":result.is_ok(),"error":result.err().map(|e|e.to_string())}));
                        let Some(current) = monitor.generations.get(&generation) else { return; };
                        let failure = json!({"generation_id":generation,"started_at":current.started_at,
                            "boot_at":monitor.boot_at,"reload_attempted":current.reload_attempted,
                            "webview_version":tauri::webview_version().unwrap_or_else(|error|format!("unavailable: {error}")),
                            "url":window.url().map(|url|url.to_string()).unwrap_or_else(|error|format!("unavailable: {error}"))});
                        let path = desktop.log.directory().join("boot_failure.json");
                        let result = serde_json::to_vec_pretty(&failure).map_err(std::io::Error::other)
                            .and_then(|bytes|std::fs::write(&path,bytes));
                        let _ = desktop.log.event("boot_failure_written", json!({"generation_id":generation,"path":path,
                            "success":result.is_ok(),"error":result.err().map(|e|e.to_string())}));
                    }
                }
            }).is_err() { break; }
            std::thread::sleep(Duration::from_millis(100));
        }
    });
    if let Err(error) = result {
        let _ = thread_log.event("boot_monitor_failed", json!({"generation_id":generation,"error":error.to_string()}));
    }
}

#[cfg(test)]
mod boot_monitor_tests {
    use super::{BootAction, BootMonitor};
    use std::time::Duration;

    #[test]
    fn reload_budget_is_independent_and_activations_do_not_reset_it() {
        let mut monitor = BootMonitor::default();
        assert!(monitor.begin_generation(1));
        assert_eq!(monitor.decide(1, Duration::from_secs(5)), Some(BootAction::Reload));
        assert!(!monitor.begin_generation(1));
        monitor.document_started(); // The automatic reload preserves its generation budget.
        assert_eq!(monitor.decide(1, Duration::from_secs(10)), Some(BootAction::Wait));
        assert_eq!(monitor.decide(1, Duration::from_secs(15)), Some(BootAction::GiveUp));
        assert_eq!(monitor.decide(1, Duration::from_secs(60)), None);
        assert!(monitor.begin_generation(2));
        assert_eq!(monitor.decide(2, Duration::from_secs(5)), Some(BootAction::Reload));
    }

    #[test]
    fn engine_retry_keeps_healthy_document_until_real_navigation() {
        let mut monitor = BootMonitor { boot_at: Some("document boot timestamp".to_owned()), ..BootMonitor::default() };
        for generation in [1, 2, 99] {
            assert!(monitor.begin_generation(generation));
            // Wait produces no reload/title/failure-file operation in the caller.
            assert_eq!(monitor.decide(generation, Duration::from_secs(60)), Some(BootAction::Wait));
            assert_eq!(monitor.decide(generation, Duration::from_secs(120)), None);
        }
        monitor.document_started();
        assert!(monitor.boot_at.is_none());
        assert!(monitor.begin_generation(100));
        assert_eq!(monitor.decide(100, Duration::from_secs(5)), Some(BootAction::Reload));
    }
}

fn report_startup_failure(stage: &str, error: &dyn std::fmt::Display, log: Option<&ShellLog>) {
    let detail = error.to_string();
    if let Some(log) = log {
        let _ = log.event("shell_startup_failed", json!({"stage":stage,"error":detail}));
    }
    let location = log.map(|log| log.directory().display().to_string())
        .unwrap_or_else(|| "%LOCALAPPDATA%\\SpectrumAgent\\logs".to_owned());
    let recovery = if stage == "webview" {
        "请退出其他 SpectrumAgent 窗口后重开。若仍失败，请检查 Microsoft Edge WebView2 Runtime，或使用完整安装包重新安装。"
    } else {
        "请确认安装完整，并检查本机应用数据目录是否可写。"
    };
    let message = format!("{recovery}\n\n阶段：{stage}\n错误：{detail}\n日志目录：{location}");
    eprintln!("SpectrumAgent 启动失败：{message}");
    #[cfg(windows)]
    {
        use windows_sys::Win32::UI::WindowsAndMessaging::{
            MB_ICONERROR, MB_OK, MB_SETFOREGROUND, MessageBoxW,
        };
        let title: Vec<u16> = "SpectrumAgent 启动失败".encode_utf16().chain([0]).collect();
        let message: Vec<u16> = message.encode_utf16().chain([0]).collect();
        // Both buffers remain valid through the native dialog call.
        unsafe {
            MessageBoxW(std::ptr::null_mut(), message.as_ptr(), title.as_ptr(),
                MB_OK | MB_ICONERROR | MB_SETFOREGROUND);
        }
    }
}

fn create_main_window(app: &tauri::App, log: &ShellLog) -> Result<(), Box<dyn std::error::Error>> {
    let started = Instant::now();
    let _ = log.event("webview_initialization_started", json!({}));
    let config = app.config().app.windows.iter().find(|window| window.label == "main")
        .ok_or("缺少主窗口配置")?;
    tauri::WebviewWindowBuilder::from_config(app.handle(), config)?.build()?;
    let _ = log.event("webview_initialized", json!({"elapsed_ms":started.elapsed().as_millis()}));
    Ok(())
}

fn run(root: &Path, log: &ShellLog) -> Result<(), Box<dyn std::error::Error>> {
    let started = Instant::now();
    log.event("shell_started", json!({"pid":std::process::id()}))?;
    let root = root.to_path_buf();
    let pending_activation = Arc::new(AtomicBool::new(false));
    let pending_callback = pending_activation.clone();
    let callback_log = log.clone();
    let setup_log = log.clone();
    let builder = tauri::Builder::default()
        .manage(Mutex::new(BootMonitor::default()))
        .on_page_load(|webview, payload| {
            if webview.label() == "main" && payload.event() == tauri::webview::PageLoadEvent::Started
                && let Some(state) = webview.app_handle().try_state::<Mutex<BootMonitor>>()
                && let Ok(mut monitor) = state.lock() {
                monitor.document_started();
            }
        })
        // Must be the first registered plugin; it acquires the lock before setup/spawn.
        .plugin(tauri_plugin_single_instance::init(move |app, _args, _cwd| {
            pending_callback.store(true, Ordering::Release);
            let _ = callback_log.event("single_instance_activation", json!({}));
            if let Some(state) = app.try_state::<Desktop>() {
                let _ = state.supervisor.activate();
                if let Ok(status) = state.supervisor.snapshot()
                    && matches!(status.phase, Phase::Ready | Phase::Failed) {
                    show_window(app, &callback_log, status.generation_id, true);
                    pending_callback.store(false, Ordering::Release);
                }
            }
        }))
        .plugin(tauri_plugin_opener::init())
        .plugin(tauri_plugin_dialog::init());
    let builder = builder
        .invoke_handler(tauri::generate_handler![engine_status, retry_engine, run_smoke, open_data_directory, open_exports_directory, open_sampling_directory, open_exploration_report, open_exploration_directory, open_inference_report, boot_probe, datasets_forward, annotations_forward, preprocess_forward, agent_forward, agent_stream, settings_forward, annotations_draft_forward, models_forward]);
    let app = builder.setup(move |app| {
        // Create the configured window here so a WebView2 error can reach the
        // native dialog before Tauri handles setup errors as panics.
        if let Err(error) = create_main_window(app, &setup_log) {
            report_startup_failure("webview", &error, Some(&setup_log));
            app.handle().exit(1);
            return Ok(());
        }
        let initialized = (|| -> Result<(), Box<dyn std::error::Error>> {
            setup_log.event("single_instance_lock_acquired", json!({}))?;
            // Reopen the same workspace on every launch, after the instance lock.
            let workspace = workspace_root::open(&root)?;
            let resource = app.path().resolve("resources/backend/app.exe", tauri::path::BaseDirectory::Resource)?;
            let selection = EngineSelection::resolve(None, || resource);
            let (handle, events) = EngineSupervisor::start_desktop(
                selection, workspace.clone(), root.clone(), Arc::new(NativeWin32),
            )?;
            app.manage(Desktop { supervisor: handle.clone(), data_root: workspace,
                log: setup_log.clone(), closing: AtomicBool::new(false), exit_allowed: AtomicBool::new(false) });
            if early_window_enabled() {
                let generation = handle.snapshot().map(|status| status.generation_id).unwrap_or(1);
                show_window(app.handle(), &setup_log, generation, true);
            }
            #[cfg(all(debug_assertions, not(feature = "custom-protocol")))]
            if let Some(state) = app.try_state::<Desktop>() {
                acceptance::start(app.handle().clone(), state.data_root.clone(), setup_log.clone(), started)?;
            }
            if pending_activation.load(Ordering::Acquire) { let _ = handle.activate(); }
            let host = app.handle().clone();
            let event_log = setup_log.clone();
            std::thread::Builder::new().name("desktop-status-events".to_owned()).spawn(move || {
                let mut last_phase = Phase::Starting;
                for event in events {
                    if let SupervisorEvent::Status(snapshot) = event {
                        let _ = host.emit("engine-status", &snapshot);
                        if matches!(snapshot.phase, Phase::Ready | Phase::Failed) {
                            let first = snapshot.phase != last_phase;
                            let activate = pending_activation.swap(false, Ordering::AcqRel);
                            if first || activate {
                                show_window(&host, &event_log, snapshot.generation_id, first || activate);
                                let _ = event_log.event("desktop_presented", json!({"generation_id":snapshot.generation_id,"phase":snapshot.phase,"elapsed_ms":started.elapsed().as_millis()}));
                            }
                        } else if snapshot.phase == Phase::Starting
                            && let Some(window) = host.get_webview_window("main") {
                            if early_window_enabled() {
                                show_window(&host, &event_log, snapshot.generation_id, false);
                            } else {
                                let hidden = window.hide().is_ok();
                                let _ = event_log.event("window_hidden", json!({"generation_id":snapshot.generation_id,"success":hidden,"visible":window.is_visible().ok()}));
                            }
                        }
                        last_phase = snapshot.phase;
                    }
                }
            })?;
            Ok(())
        })();
        if let Err(error) = initialized {
            report_startup_failure("desktop_setup", &error, Some(&setup_log));
            if app.try_state::<Desktop>().is_some() {
                begin_shutdown(app.handle(), 1);
            } else {
                app.handle().exit(1);
            }
        }
        Ok(())
    })
        .on_window_event(|window, event| {
            if let tauri::WindowEvent::CloseRequested { api, .. } = event
                && window.app_handle().try_state::<Desktop>().is_some()
            {
                api.prevent_close();
                begin_shutdown(window.app_handle(), 0);
            }
        })
        .build(tauri::generate_context!())?;
    app.run(|app, event| {
        if let tauri::RunEvent::ExitRequested { api, .. } = event
            && let Some(state) = app.try_state::<Desktop>()
            && !state.exit_allowed.load(Ordering::Acquire)
        {
            api.prevent_exit();
            begin_shutdown(app, 0);
        }
    });
    Ok(())
}

fn main() {
    let Some(local_app_data) = std::env::var_os("LOCALAPPDATA") else {
        report_startup_failure("app_data", &"LOCALAPPDATA 缺失", None);
        std::process::exit(1);
    };
    let root = PathBuf::from(local_app_data).join("SpectrumAgent");
    if !root.is_absolute() {
        report_startup_failure("app_data", &"LOCALAPPDATA 必须是绝对路径", None);
        std::process::exit(1);
    }
    let log = match ShellLog::new(&root) {
        Ok(log) => log,
        Err(error) => {
            report_startup_failure("app_data", &error, None);
            std::process::exit(1);
        }
    };
    if let Err(error) = run(&root, &log) {
        report_startup_failure("desktop_runtime", &error, Some(&log));
        std::process::exit(1);
    }
}
