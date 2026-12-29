//! TASK-05 11.5/R13/R14: fixed preprocessing operations, not a general proxy.
use crate as spectrum_agent;
pub use crate::annotation::ForwardError;
use crate::{handshake::Handshake, state::Phase, supervisor::Snapshot};
use reqwest::{
    Method, Url,
    blocking::{Client, ClientBuilder},
};
use serde::Deserialize;
use serde_json::{Value, json};
use spectrum_agent::annotation::MAX_RESPONSE_BYTES;
use std::{io::Read, time::Duration};

#[derive(Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ArtifactKind {
    SampleSpectra,
    Report,
}

#[derive(Deserialize)]
#[serde(tag = "op", rename_all = "snake_case", deny_unknown_fields)]
pub enum PreprocessRequest {
    CurrentState,
    CurrentImpact { body: Value },
    Rebuild { body: Value },
    SaveCurrentRecipe { id: String, body: Value },
    RunCurrent { dataset_id: String, recipe_id: String },
    Submit {
        submission_ref: String,
        request: Box<PreprocessRequest>,
    },
    GetSubmission {
        submission_ref: String,
        #[serde(default)]
        session_id: Option<String>,
    },
    CheckOperation {
        operation_id: String,
        #[serde(default)]
        session_id: Option<String>,
    },
    ListOperators,
    SidebarCatalog,
    OperatorIssue { session_id: String, request_id: String, body: Value },
    OperatorSubmit { session_id: String, body: Value },
    OperatorCard { session_id: String, id: String },
    OperatorByCard { session_id: String, id: String },
    OperatorReceipt { session_id: String, id: String },
    OperatorTask { session_id: String, id: String },
    DraftCurrent {
        session_id: String,
    },
    DraftCreate {
        session_id: String,
        body: Value,
    },
    DraftGet {
        session_id: String,
        draft_id: String,
    },
    DraftUpdate {
        session_id: String,
        draft_id: String,
        body: Value,
    },
    DraftSave {
        session_id: String,
        draft_id: String,
        body: Value,
    },
    DraftConfirm {
        session_id: String,
        draft_id: String,
        body: Value,
    },
    DraftExecute {
        session_id: String,
        body: Value,
    },
    DraftRetry {
        session_id: String,
        body: Value,
    },
    DeleteRecipe {
        id: String,
    },
    RestoreRecipe {
        id: String,
    },
    ListRecipes,
    CreateRecipe {
        body: Value,
    },
    GetRecipe {
        id: String,
    },
    UpdateRecipe {
        id: String,
        body: Value,
    },
    SelectRecipe {
        project_id: String,
        recipe_id: String,
    },
    DeselectRecipe {
        project_id: String,
        recipe_id: String,
    },
    ListProjectRecipes {
        project_id: String,
    },
    CreateRun {
        dataset_id: String,
        body: Value,
    },
    CreateRunBatch {
        items: Vec<BatchItem>,
    },
    ListRuns {
        dataset_id: String,
    },
    GetRun {
        id: String,
    },
    Compare {
        dataset_id: String,
        body: Value,
    },
    GetArtifact {
        run_id: String,
        kind: ArtifactKind,
    },
    Export {
        run_id: String,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        scope: Option<String>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        format: Option<String>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        precision: Option<String>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        missing_storage: Option<String>,
    },
    GetExport {
        export_id: String,
    },
    DownloadExportInstance {
        export_id: String,
        filename: String,
        destination: String,
    },
    DownloadExport {
        run_id: String,
        filename: String,
        destination: String,
    },
}

#[derive(Deserialize, serde::Serialize)]
#[serde(deny_unknown_fields)]
pub struct BatchItem {
    pub cube_id: String,
    pub annotation_version_id: String,
    pub recipe_version_id: String,
}

fn uuid(value: &str, code: &str) -> Result<(), ForwardError> {
    if value.len() != 36
        || !value.bytes().enumerate().all(|(i, c)| {
            if matches!(i, 8 | 13 | 18 | 23) {
                c == b'-'
            } else {
                c.is_ascii_hexdigit()
            }
        })
    {
        return Err(ForwardError::new(code, "路径标识必须为规范UUID"));
    }
    Ok(())
}

fn invalid_request() -> ForwardError {
    // Caller-controlled serde diagnostics must never reflect a credential.
    ForwardError::new("INVALID_REQUEST", "预处理请求字段、类型或取值非法")
}

pub fn parse_request(value: Value) -> Result<PreprocessRequest, ForwardError> {
    // Serde's internally tagged UNIT variant ignores surplus keys even with
    // deny_unknown_fields. Keep ListRecipes a unit variant but enforce its
    // empty payload explicitly, before discarding the caller's object.
    let extra_unit_fields = value.as_object().is_some_and(|fields| fields.len() != 1);
    let request: PreprocessRequest =
        serde_json::from_value(value).map_err(|_| invalid_request())?;
    if matches!(
        request,
        PreprocessRequest::ListRecipes | PreprocessRequest::ListOperators
            | PreprocessRequest::SidebarCatalog | PreprocessRequest::CurrentState
    ) && extra_unit_fields
    {
        return Err(invalid_request());
    }
    request.validate()?;
    Ok(request)
}

// No caller-controlled destination, authority or transport options. The
// engine also validates nested discriminated schemas and the signed intent.
fn operator_body(body: &Value, signed: bool) -> Result<(), ForwardError> {
    let fields = body.as_object().ok_or_else(invalid_request)?;
    let extra: &[&str] = match body["kind"].as_str() {
        Some("operator_add_to_plan") => &["insert_at", "steps"],
        Some("operator_execute_once") => &["variant"],
        Some("operator_compare_plans") => &["variants", "split_id", "seed"],
        _ => return Err(invalid_request()),
    };
    let mut keys = vec!["plan_id", "plan_revision", "inputs", "kind"];
    keys.extend_from_slice(extra);
    if signed {
        keys.extend_from_slice(&["card_id", "idempotency_key"]);
        uuid(body["card_id"].as_str().ok_or_else(invalid_request)?, "INVALID_CARD_ID")?;
        if !body["idempotency_key"].as_str().is_some_and(|s| s.len() == 32 && s.bytes().all(|c| c.is_ascii_hexdigit())) {
            return Err(invalid_request());
        }
    }
    if fields.len() != keys.len() || keys.iter().any(|k| !fields.contains_key(*k))
        || !body["plan_revision"].is_u64() || body.to_string().len() > 512 * 1024 {
        return Err(invalid_request());
    }
    uuid(body["plan_id"].as_str().ok_or_else(invalid_request)?, "INVALID_DRAFT_ID")?;
    let inputs = body["inputs"].as_array().ok_or_else(invalid_request)?;
    if inputs.len() != 1 { return Err(invalid_request()); }
    let input = &inputs[0];
    if signed {
        uuid(input["resource_id"].as_str().ok_or_else(invalid_request)?, "INVALID_CUBE_ID")?;
    } else {
        uuid(input["cube_id"].as_str().ok_or_else(invalid_request)?, "INVALID_CUBE_ID")?;
        uuid(input["annotation_version_id"].as_str().ok_or_else(invalid_request)?, "INVALID_ANNOTATION_ID")?;
    }
    Ok(())
}

impl PreprocessRequest {
    fn validate(&self) -> Result<(), ForwardError> {
        match self {
            Self::Submit {
                submission_ref,
                request,
            } => {
                uuid(submission_ref, "INVALID_SUBMISSION_ID")?;
                if !matches!(
                    request.as_ref(),
                    Self::CreateRecipe { .. }
                        | Self::UpdateRecipe { .. }
                        | Self::CreateRun { .. }
                        | Self::CreateRunBatch { .. }
                        | Self::Compare { .. }
                ) {
                    if !matches!(
                        request.as_ref(),
                        Self::DraftSave { .. } | Self::DraftExecute { .. } | Self::DraftRetry { .. }
                    ) {
                        return Err(invalid_request());
                    }
                }
                request.validate()
            }
            Self::GetSubmission {
                submission_ref,
                session_id,
            } => {
                uuid(submission_ref, "INVALID_SUBMISSION_ID")?;
                if let Some(id) = session_id {
                    uuid(id, "INVALID_SESSION_ID")?;
                }
                Ok(())
            }
            Self::CheckOperation {
                operation_id,
                session_id,
            } => {
                uuid(operation_id, "INVALID_OPERATION_ID")?;
                if let Some(id) = session_id {
                    uuid(id, "INVALID_SESSION_ID")?;
                }
                Ok(())
            }
            Self::OperatorIssue { session_id, body, .. } | Self::OperatorSubmit { session_id, body } => {
                if let Self::OperatorIssue { request_id, .. } = self {
                    uuid(request_id, "INVALID_REQUEST_ID")?;
                }
                uuid(session_id, "INVALID_SESSION_ID")?;
                operator_body(body, matches!(self, Self::OperatorSubmit { .. }))
            }
            Self::OperatorCard { session_id, id } | Self::OperatorByCard { session_id, id }
            | Self::OperatorReceipt { session_id, id } | Self::OperatorTask { session_id, id } => {
                uuid(session_id, "INVALID_SESSION_ID")?;
                uuid(id, "INVALID_ACTION_ID")
            }
            Self::DraftCurrent { session_id }
            | Self::DraftCreate { session_id, .. }
            | Self::DraftExecute { session_id, .. }
            | Self::DraftRetry { session_id, .. } => uuid(session_id, "INVALID_SESSION_ID"),
            Self::DraftGet {
                session_id,
                draft_id,
            }
            | Self::DraftUpdate {
                session_id,
                draft_id,
                ..
            }
            | Self::DraftSave {
                session_id,
                draft_id,
                ..
            }
            | Self::DraftConfirm {
                session_id,
                draft_id,
                ..
            } => {
                uuid(session_id, "INVALID_SESSION_ID")?;
                uuid(draft_id, "INVALID_DRAFT_ID")
            }
            Self::DeleteRecipe { id } | Self::RestoreRecipe { id } => uuid(id, "INVALID_RECIPE_ID"),
            Self::CreateRunBatch { items } => {
                if items.is_empty() || items.len() > 32 {
                    return Err(invalid_request());
                }
                let mut seen = std::collections::HashSet::new();
                for item in items {
                    uuid(&item.cube_id, "INVALID_DATASET_ID")?;
                    uuid(&item.annotation_version_id, "INVALID_VERSION_ID")?;
                    uuid(&item.recipe_version_id, "INVALID_RECIPE_ID")?;
                    if !seen.insert(item.cube_id.to_ascii_lowercase()) {
                        return Err(invalid_request());
                    }
                }
                Ok(())
            }
            Self::Rebuild { body } => {
                let fields = body.as_object().ok_or_else(invalid_request)?;
                if fields.keys().any(|key| !matches!(key.as_str(),
                    "project_id" | "session_id" | "kind" | "source_id" | "action" | "request_id" | "revision" | "token" | "run_id"))
                    || !matches!(body["kind"].as_str(), Some("legacy_model" | "experiment" | "experiment_task"))
                    || !matches!(body["action"].as_str(), Some("preview" | "create" | "compute" | "assemble" | "abandon" | "resume_archive" | "select_run")) {
                    return Err(invalid_request());
                }
                if body["action"] == "select_run" {
                    uuid(body["run_id"].as_str().ok_or_else(invalid_request)?, "INVALID_RUN_ID")?;
                } else if fields.contains_key("run_id") {
                    return Err(invalid_request());
                }
                for key in ["source_id", "project_id", "session_id", "request_id"] {
                    uuid(body[key].as_str().ok_or_else(invalid_request)?, "INVALID_REBUILD_REFERENCE")?;
                }
                Ok(())
            }
            Self::CurrentImpact { body } => {
                let fields = body.as_object().ok_or_else(invalid_request)?;
                if fields.keys().any(|key| !matches!(key.as_str(),
                    "project_id" | "session_id" | "kind" | "id" | "mode" | "revision" | "projected" | "pipeline" | "value"))
                    || !matches!(body["kind"].as_str(), Some("annotation" | "recipe" | "target")) {
                    return Err(invalid_request());
                }
                for key in ["id", "project_id", "session_id"] {
                    if key == "session_id" && body[key].is_null() { continue; }
                    uuid(body[key].as_str().ok_or_else(invalid_request)?, "INVALID_IMPACT_REFERENCE")?;
                }
                Ok(())
            }
            Self::SaveCurrentRecipe { id, .. } | Self::GetRecipe { id } | Self::UpdateRecipe { id, .. } => uuid(id, "INVALID_RECIPE_ID"),
            Self::GetRun { id } => uuid(id, "INVALID_RUN_ID"),
            Self::DownloadExport {
                run_id,
                filename,
                destination,
            } => {
                uuid(run_id, "INVALID_RUN_ID")?;
                if !matches!(
                    filename.as_str(),
                    "processed_cube.img" | "processed_cube.hdr" | "export_manifest.json"
                ) || !std::path::Path::new(destination).is_absolute()
                {
                    return Err(ForwardError::new(
                        "INVALID_EXPORT_DESTINATION",
                        "导出文件或保存位置无效",
                    ));
                }
                Ok(())
            }
            Self::GetExport { export_id } => uuid(export_id, "INVALID_EXPORT_ID"),
            Self::DownloadExportInstance { export_id, filename, destination } => {
                uuid(export_id, "INVALID_EXPORT_ID")?;
                if !matches!(filename.as_str(), "data.csv" | "data.npz" | "data.mat" | "processed_cube.img"
                    | "processed_cube.hdr" | "meta.json" | "manifest.json" | "region_map.npz"
                    | "row_missing.npz" | "fitted_states.json") || !std::path::Path::new(destination).is_absolute() {
                    return Err(ForwardError::new("INVALID_EXPORT_DESTINATION", "导出文件或保存位置无效"));
                }
                Ok(())
            }
            Self::Export { run_id, precision, missing_storage, scope, format } => {
                uuid(run_id, "INVALID_RUN_ID")?;
                if scope.as_ref().is_some_and(|p| !matches!(p.as_str(), "full_cube" | "table"))
                    || format.as_ref().is_some_and(|p| !matches!(p.as_str(), "envi" | "csv" | "npz" | "mat"))
                    || precision.as_ref().is_some_and(|p| !matches!(p.as_str(), "float64" | "float32_lossy"))
                    || missing_storage.as_ref().is_some_and(|p| !matches!(p.as_str(), "summary_only" | "sidecar")) {
                    return Err(invalid_request());
                }
                Ok(())
            }
            Self::GetArtifact { run_id, .. } => {
                uuid(run_id, "INVALID_RUN_ID")
            }
            Self::CreateRun { dataset_id, .. }
            | Self::ListRuns { dataset_id }
            | Self::Compare { dataset_id, .. } => uuid(dataset_id, "INVALID_DATASET_ID"),
            Self::SelectRecipe {
                project_id,
                recipe_id,
            }
            | Self::DeselectRecipe {
                project_id,
                recipe_id,
            } => {
                uuid(project_id, "INVALID_PROJECT_ID")?;
                uuid(recipe_id, "INVALID_RECIPE_ID")
            }
            Self::ListProjectRecipes { project_id } => uuid(project_id, "INVALID_PROJECT_ID"),
            Self::RunCurrent { dataset_id, recipe_id } => {
                uuid(dataset_id, "INVALID_DATASET_ID")?;
                uuid(recipe_id, "INVALID_RECIPE_ID")
            }
            Self::ListRecipes | Self::ListOperators | Self::SidebarCatalog
            | Self::CurrentState | Self::CreateRecipe { .. } => Ok(()),
        }
    }

    fn destination(&self, port: u16) -> Result<(Url, Method, Option<Value>), ForwardError> {
        self.validate()?;
        let mut url = Url::parse("http://127.0.0.1/")
            .map_err(|_| ForwardError::new("TRANSPORT", "本机地址构造失败"))?;
        if port == 0 || url.set_port(Some(port)).is_err() {
            return Err(ForwardError::new("TRANSPORT", "握手端口非法"));
        }
        let (path, method, body) = match self {
            Self::Submit { request, .. } => return request.destination(port),
            Self::GetSubmission { submission_ref, .. } => (
                format!("/api/v1/preprocess/submissions/{submission_ref}"),
                Method::GET,
                None,
            ),
            Self::CheckOperation { operation_id, .. } => (
                format!("/api/v1/preprocess/operations/{operation_id}/check"),
                Method::POST,
                None,
            ),
            Self::ListOperators => ("/api/v1/preprocess/operators".into(), Method::GET, None),
            Self::SidebarCatalog => ("/api/v1/preprocess/sidebar-catalog".into(), Method::GET, None),
            Self::OperatorIssue { session_id, body, .. } => (
                format!("/api/v1/agent/sessions/{session_id}/operator-actions/cards"), Method::POST, Some(body.clone())),
            Self::OperatorSubmit { session_id, body } => (
                format!("/api/v1/agent/sessions/{session_id}/operator-actions"), Method::POST, Some(body.clone())),
            Self::OperatorCard { session_id, id } => (
                format!("/api/v1/agent/sessions/{session_id}/operator-actions/cards/{id}"), Method::GET, None),
            Self::OperatorByCard { session_id, id } => (
                format!("/api/v1/agent/sessions/{session_id}/operator-actions/cards/{id}/receipt"), Method::GET, None),
            Self::OperatorReceipt { session_id, id } => (
                format!("/api/v1/agent/sessions/{session_id}/operator-actions/{id}"), Method::GET, None),
            Self::OperatorTask { session_id, id } => (
                format!("/api/v1/agent/sessions/{session_id}/operator-actions/tasks/{id}"), Method::GET, None),
            Self::DraftCurrent { session_id } => (
                format!("/api/v1/preprocess/sessions/{session_id}/drafts/current"),
                Method::GET,
                None,
            ),
            Self::DraftCreate { session_id, body } => (
                format!("/api/v1/preprocess/sessions/{session_id}/drafts"),
                Method::POST,
                Some(body.clone()),
            ),
            Self::DraftGet {
                session_id,
                draft_id,
            } => (
                format!("/api/v1/preprocess/sessions/{session_id}/drafts/{draft_id}"),
                Method::GET,
                None,
            ),
            Self::DraftUpdate {
                session_id,
                draft_id,
                body,
            } => (
                format!("/api/v1/preprocess/sessions/{session_id}/drafts/{draft_id}"),
                Method::PUT,
                Some(body.clone()),
            ),
            Self::DraftSave {
                session_id,
                draft_id,
                body,
            } => (
                format!("/api/v1/preprocess/sessions/{session_id}/drafts/{draft_id}/save"),
                Method::POST,
                Some(body.clone()),
            ),
            Self::DraftConfirm {
                session_id,
                draft_id,
                body,
            } => (
                format!("/api/v1/preprocess/sessions/{session_id}/drafts/{draft_id}/confirm"),
                Method::POST,
                Some(body.clone()),
            ),
            Self::DraftExecute { session_id, body } => (
                format!("/api/v1/preprocess/sessions/{session_id}/drafts/execute"),
                Method::POST,
                Some(body.clone()),
            ),
            Self::DraftRetry { session_id, body } => (
                format!("/api/v1/preprocess/sessions/{session_id}/drafts/retry"),
                Method::POST,
                Some(body.clone()),
            ),
            Self::DeleteRecipe { id } => (
                format!("/api/v1/preprocess/recipes/{id}"),
                Method::DELETE,
                None,
            ),
            Self::RestoreRecipe { id } => (
                format!("/api/v1/preprocess/recipes/{id}/restore"),
                Method::POST,
                None,
            ),
            Self::CreateRunBatch { items } => (
                "/api/v1/preprocess/runs/batch".into(),
                Method::POST,
                Some(json!({ "items": items })),
            ),
            Self::CurrentState => ("/api/v1/preprocess/current".into(), Method::GET, None),
            Self::CurrentImpact { body } => ("/api/v1/preprocess/current/impact".into(), Method::POST, Some(body.clone())),
            Self::Rebuild { body } => ("/api/v1/preprocess/current/rebuild".into(), Method::POST, Some(body.clone())),
            Self::SaveCurrentRecipe { id, body } => (format!("/api/v1/preprocess/current/recipes/{id}"), Method::PUT, Some(body.clone())),
            Self::RunCurrent { dataset_id, recipe_id } => (format!("/api/v1/preprocess/current/datasets/{dataset_id}/run"), Method::POST, Some(json!({"recipe_id":recipe_id}))),
            Self::ListRecipes => ("/api/v1/preprocess/recipes".into(), Method::GET, None),
            Self::CreateRecipe { body } => (
                "/api/v1/preprocess/recipes".into(),
                Method::POST,
                Some(body.clone()),
            ),
            Self::GetRecipe { id } => (
                format!("/api/v1/preprocess/recipes/{id}"),
                Method::GET,
                None,
            ),
            Self::UpdateRecipe { id, body } => (
                format!("/api/v1/preprocess/recipes/{id}/current"),
                Method::PUT,
                Some(body.clone()),
            ),
            Self::SelectRecipe {
                project_id,
                recipe_id,
            } => (
                format!("/api/v1/preprocess/projects/{project_id}/recipes/{recipe_id}"),
                Method::POST,
                None,
            ),
            Self::DeselectRecipe {
                project_id,
                recipe_id,
            } => (
                format!("/api/v1/preprocess/projects/{project_id}/recipes/{recipe_id}"),
                Method::DELETE,
                None,
            ),
            Self::ListProjectRecipes { project_id } => (
                format!("/api/v1/preprocess/projects/{project_id}/recipes"),
                Method::GET,
                None,
            ),
            Self::CreateRun { dataset_id, body } => (
                format!("/api/v1/datasets/{dataset_id}/preprocess/runs"),
                Method::POST,
                Some(body.clone()),
            ),
            Self::ListRuns { dataset_id } => (
                format!("/api/v1/datasets/{dataset_id}/preprocess/runs"),
                Method::GET,
                None,
            ),
            Self::GetRun { id } => (format!("/api/v1/preprocess/runs/{id}"), Method::GET, None),
            Self::Compare { dataset_id, body } => (
                format!("/api/v1/datasets/{dataset_id}/preprocess/compare"),
                Method::POST,
                Some(body.clone()),
            ),
            Self::Export { run_id, precision, missing_storage, scope, format } => {
                let mut body = serde_json::Map::new();
                if let Some(s) = scope { body.insert("scope".into(), json!(s)); }
                if let Some(f) = format { body.insert("format".into(), json!(f)); }
                if let Some(p) = precision { body.insert("precision".into(), json!(p)); }
                if let Some(m) = missing_storage { body.insert("missing_storage".into(), json!(m)); }
                (format!("/api/v1/preprocess/runs/{run_id}/exports"), Method::POST,
                 if body.is_empty() { None } else { Some(Value::Object(body)) })
            },
            Self::GetExport { export_id } => (format!("/api/v1/exports/{export_id}"), Method::GET, None),
            Self::DownloadExportInstance { export_id, filename, .. } => (
                format!("/api/v1/exports/{export_id}/files/{filename}"), Method::GET, None),
            Self::DownloadExport {
                run_id, filename, ..
            } => (
                format!("/api/v1/preprocess/runs/{run_id}/exports/{filename}"),
                Method::GET,
                None,
            ),
            Self::GetArtifact { run_id, kind } => {
                let kind = match kind {
                    ArtifactKind::SampleSpectra => "sample_spectra",
                    ArtifactKind::Report => "report",
                };
                (
                    format!("/api/v1/preprocess/runs/{run_id}/artifacts/{kind}"),
                    Method::GET,
                    None,
                )
            }
        };
        url.set_path(&path);
        if let Self::GetSubmission {
            session_id: Some(id),
            ..
        }
        | Self::CheckOperation {
            session_id: Some(id),
            ..
        } = self
        {
            url.query_pairs_mut().append_pair("owner_session_id", id);
        }
        Ok((url, method, body))
    }
}

fn client_builder() -> ClientBuilder {
    Client::builder()
        .no_proxy()
        .redirect(reqwest::redirect::Policy::none())
        .connect_timeout(Duration::from_millis(500))
        .timeout(Duration::from_secs(300))
}

fn reject_sensitive(bytes: &[u8], identity: &Handshake) -> Result<(), ForwardError> {
    if bytes
        .windows(identity.token().len())
        .any(|slice| slice == identity.token().as_bytes())
    {
        return Err(ForwardError::new(
            "SENSITIVE_RESPONSE",
            "数据响应包含敏感身份信息，已拒绝转发",
        ));
    }
    Ok(())
}

fn base64(bytes: &[u8]) -> String {
    const ALPHABET: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let mut encoded = String::with_capacity(bytes.len().div_ceil(3) * 4);
    for chunk in bytes.chunks(3) {
        let first = chunk[0];
        let second = chunk.get(1).copied().unwrap_or(0);
        let third = chunk.get(2).copied().unwrap_or(0);
        encoded.push(ALPHABET[(first >> 2) as usize] as char);
        encoded.push(ALPHABET[(((first & 3) << 4) | (second >> 4)) as usize] as char);
        encoded.push(if chunk.len() > 1 {
            ALPHABET[(((second & 15) << 2) | (third >> 6)) as usize] as char
        } else {
            '='
        });
        encoded.push(if chunk.len() > 2 {
            ALPHABET[(third & 63) as usize] as char
        } else {
            '='
        });
    }
    encoded
}

pub fn validate_generation(generation: u64, current: &Snapshot) -> Result<(), ForwardError> {
    if current.generation_id != generation || current.phase != Phase::Ready {
        return Err(ForwardError::new(
            "STALE_RESPONSE",
            "引擎代次已变化，请重试",
        ));
    }
    Ok(())
}

pub fn forward(identity: &Handshake, request: &PreprocessRequest) -> Result<Value, ForwardError> {
    let (url, method, body) = request.destination(identity.port)?;
    let client = crate::http_client::shared("domain-long", client_builder)
        .map_err(|_| ForwardError::new("TRANSPORT", "本机请求初始化失败"))?;
    let mut outgoing = client.request(method, url).bearer_auth(identity.token());
    if let PreprocessRequest::Submit { submission_ref, .. } = request {
        outgoing = outgoing.header("X-Submission-Ref", submission_ref);
    }
    if let PreprocessRequest::OperatorIssue { request_id, .. } = request {
        outgoing = outgoing.header("X-Operator-Request-Id", request_id);
    }
    if let Some(body) = body {
        outgoing = outgoing.json(&body);
    }
    let response = outgoing
        .send()
        .map_err(|_| ForwardError::new("TRANSPORT", "数据引擎请求失败或超时"))?;
    let header = |key| response.headers().get(key).and_then(|v| v.to_str().ok());
    if header("X-SpectrumAgent-Boot-Id") != Some(identity.boot_id.as_str())
        || header("X-SpectrumAgent-Pid") != Some(identity.pid.to_string().as_str())
    {
        return Err(ForwardError::new(
            "DATASET_IDENTITY_MISMATCH",
            "数据响应与本代引擎身份不匹配",
        ));
    }
    if let PreprocessRequest::DownloadExport { destination, .. }
        | PreprocessRequest::DownloadExportInstance { destination, .. } = request {
        if response.status().is_success() {
            if header("Content-Type") != Some("application/octet-stream") {
                return Err(ForwardError::new(
                    "BAD_EXPORT_RESPONSE",
                    "导出响应类型无效，未写入文件",
                ));
            }
            use std::io::Write;
            let destination = std::path::Path::new(destination);
            if destination.exists() {
                return Err(ForwardError::new(
                    "EXPORT_DESTINATION_EXISTS",
                    "保存位置已有文件，请选择新文件名",
                ));
            }
            let temporary = destination.with_extension(format!("{}.part", std::process::id()));
            let mut file = std::fs::OpenOptions::new()
                .write(true)
                .create_new(true)
                .open(&temporary)
                .map_err(|_| ForwardError::new("EXPORT_WRITE_FAILED", "无法创建下载文件"))?;
            let mut response = response;
            let result = (|| -> std::io::Result<u64> {
                let count = std::io::copy(&mut response, &mut file)?;
                file.flush()?;
                file.sync_all()?;
                std::fs::hard_link(&temporary, destination)?;
                Ok(count)
            })();
            drop(file);
            let _ = std::fs::remove_file(&temporary);
            return result
                .map(|bytes| json!({"saved":true,"bytes":bytes}))
                .map_err(|_| {
                    ForwardError::new("EXPORT_WRITE_FAILED", "下载未完成，已保留服务器产物")
                });
        }
    }
    if response
        .content_length()
        .is_some_and(|n| n > MAX_RESPONSE_BYTES)
    {
        return Err(ForwardError::new(
            "RESPONSE_TOO_LARGE",
            "数据响应超过8MiB上限",
        ));
    }
    let status = response.status();
    let binary = matches!(request, PreprocessRequest::GetArtifact { .. })
        && status.is_success()
        && header("Content-Type") == Some("application/octet-stream");
    // 11.3 artifact filenames are fixed; use FileResponse's ASCII filename when present.
    let filename = header("Content-Disposition")
        .and_then(|value| {
            value.split(';').find_map(|part| {
                part.trim()
                    .strip_prefix("filename=")
                    .map(|name| name.trim_matches('"').to_owned())
            })
        })
        .unwrap_or_else(|| match request {
            PreprocessRequest::GetArtifact {
                kind: ArtifactKind::Report,
                ..
            } => "report.json".into(),
            _ => "sample_spectra.npz".into(),
        });
    let mut bytes = Vec::new();
    response
        .take(MAX_RESPONSE_BYTES + 1)
        .read_to_end(&mut bytes)
        .map_err(|_| ForwardError::new("TRANSPORT", "读取数据响应失败"))?;
    if bytes.len() as u64 > MAX_RESPONSE_BYTES {
        return Err(ForwardError::new(
            "RESPONSE_TOO_LARGE",
            "数据响应超过8MiB上限",
        ));
    }
    reject_sensitive(&bytes, identity)?;
    if status == 204 {
        return Ok(Value::Null);
    }
    let value = if binary {
        json!({"content_type":"application/octet-stream", "body_base64":base64(&bytes), "filename":filename})
    } else {
        serde_json::from_slice(&bytes)
            .map_err(|_| ForwardError::new("INVALID_BODY", "数据响应不是有效JSON"))?
    };
    let canonical = serde_json::to_vec(&value)
        .map_err(|_| ForwardError::new("INVALID_BODY", "数据响应无法序列化"))?;
    reject_sensitive(&canonical, identity)?;
    if !status.is_success() {
        return Err(serde_json::from_value(value)
            .unwrap_or_else(|_| ForwardError::new("HTTP_ERROR", "数据引擎返回错误")));
    }
    if matches!(request, PreprocessRequest::OperatorSubmit { .. } | PreprocessRequest::OperatorByCard { .. }
        | PreprocessRequest::OperatorReceipt { .. } | PreprocessRequest::OperatorTask { .. }) {
        return public_receipt(value);
    }
    Ok(value)
}

fn public_receipt(mut value: Value) -> Result<Value, ForwardError> {
    let row = value.as_object_mut().ok_or_else(invalid_request)?;
    row.retain(|key, _| matches!(key.as_str(), "receipt_id" | "project_id" | "session_id" |
        "card_id" | "kind" | "status" | "task_id" | "plan_revision" | "members"));
    for item in row.get_mut("members").and_then(Value::as_array_mut).ok_or_else(invalid_request)? {
        let mean = item.pointer("/result/metrics/snr/mean").and_then(Value::as_f64);
        let code = item.pointer("/error/error").and_then(Value::as_str)
            .filter(|s| s.len() <= 64 && s.bytes().all(|b| b.is_ascii_uppercase() || b == b'_'));
        *item = json!({"member_id":item["member_id"], "variant_id":item["variant_id"],
            "status":item["status"], "run_id":item["run_id"], "snr_mean":mean, "code":code});
    }
    Ok(value)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::{
        io::{self, Write},
        net::{TcpListener, TcpStream},
        thread,
        time::Instant,
    };

    const ID: &str = "00000000-0000-0000-0000-000000000001";
    const OTHER: &str = "00000000-0000-0000-0000-000000000002";
    const TOKEN: &str = "0123456789abcdef0123456789abcdef";
    const IDENTITY: &str = "X-SpectrumAgent-Boot-Id: 1234abcd\r\nX-SpectrumAgent-Pid: 123\r\n";
    type TestResult = Result<(), Box<dyn std::error::Error>>;

    fn read_request(socket: &mut TcpStream) -> io::Result<String> {
        let mut incoming = Vec::new();
        let mut buffer = [0u8; 1024];
        loop {
            let n = socket.read(&mut buffer)?;
            if n == 0 || incoming.len() > 65536 {
                return Err(io::Error::other("invalid stub request"));
            }
            incoming.extend_from_slice(&buffer[..n]);
            if let Some(end) = incoming.windows(4).position(|part| part == b"\r\n\r\n") {
                let headers = String::from_utf8_lossy(&incoming[..end]);
                let length = headers
                    .lines()
                    .find_map(|line| {
                        line.to_ascii_lowercase()
                            .strip_prefix("content-length: ")
                            .and_then(|v| v.parse::<usize>().ok())
                    })
                    .unwrap_or(0);
                if incoming.len() >= end + 4 + length {
                    return String::from_utf8(incoming).map_err(io::Error::other);
                }
            }
        }
    }

    fn exchange(
        request: Value,
        status: &str,
        headers: &str,
        body: Vec<u8>,
        length: Option<u64>,
    ) -> Result<(Result<Value, ForwardError>, String), Box<dyn std::error::Error>> {
        let request = parse_request(request)?;
        let listener = TcpListener::bind(("127.0.0.1", 0))?;
        let port = listener.local_addr()?.port();
        listener.set_nonblocking(true)?;
        let identity = crate::handshake::parse(&serde_json::to_vec(&json!({
            "boot_id":"1234abcd","pid":123,"port":port,"token":TOKEN,"protocol":1,"version":"0.1.0",
            "process_created_at":"2026-10-19T00:00:00.000Z","started_at":"2026-10-19T00:00:00.000Z"
        }))?)?;
        let mut response = format!("HTTP/1.1 {status}\r\nConnection: close\r\n{headers}");
        if let Some(length) = length {
            response.push_str(&format!("Content-Length: {length}\r\n"));
        }
        response.push_str("\r\n");
        let server = thread::spawn(move || -> io::Result<String> {
            let deadline = Instant::now() + Duration::from_secs(5);
            let mut socket = loop {
                match listener.accept() {
                    Ok((socket, _)) => break socket,
                    Err(error) if error.kind() == io::ErrorKind::WouldBlock => {
                        if Instant::now() >= deadline {
                            return Err(io::Error::new(
                                io::ErrorKind::TimedOut,
                                "stub accept timeout",
                            ));
                        }
                        thread::sleep(Duration::from_millis(2));
                    }
                    Err(error) => return Err(error),
                }
            };
            socket.set_nonblocking(false)?;
            socket.set_read_timeout(Some(Duration::from_secs(3)))?;
            let incoming = read_request(&mut socket)?;
            assert!(
                incoming
                    .to_ascii_lowercase()
                    .contains(&format!("authorization: bearer {TOKEN}"))
            );
            socket.write_all(response.as_bytes())?;
            let _ = socket.write_all(&body); // A size guard can intentionally close early.
            Ok(incoming)
        });
        let result = forward(&identity, &request);
        let incoming = server
            .join()
            .map_err(|_| io::Error::other("stub thread failed"))??;
        Ok((result, incoming))
    }

    fn decode_base64(text: &str) -> Result<Vec<u8>, io::Error> {
        // Independent decoder: bit accumulator, rather than encoder chunk logic.
        let alphabet = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
        let (mut accumulator, mut bits, mut result) = (0u32, 0u32, Vec::new());
        for c in text.bytes().take_while(|&c| c != b'=') {
            let value = alphabet
                .iter()
                .position(|&v| v == c)
                .ok_or_else(|| io::Error::other("invalid base64"))?;
            accumulator = (accumulator << 6) | value as u32;
            bits += 6;
            if bits >= 8 {
                bits -= 8;
                result.push((accumulator >> bits) as u8);
                accumulator &= (1 << bits) - 1;
            }
        }
        Ok(result)
    }

    #[test]
    fn operator_routes_are_closed_and_receipts_redacted() -> TestResult {
        for (op, suffix) in [("operator_card", format!("cards/{ID}")),
            ("operator_by_card", format!("cards/{ID}/receipt")),
            ("operator_receipt", ID.to_string()), ("operator_task", format!("tasks/{ID}"))] {
            let (url, method, body) = parse_request(json!({"op":op,"session_id":OTHER,"id":ID}))?.destination(8080)?;
            assert_eq!(method, Method::GET);
            assert!(body.is_none());
            assert_eq!(url.path(),format!("/api/v1/agent/sessions/{OTHER}/operator-actions/{suffix}"));
            assert!(parse_request(json!({"op":op,"session_id":ID,"id":"../x"})).is_err());
            assert!(parse_request(json!({"op":op,"session_id":ID,"id":ID,"url":"x"})).is_err());
        }
        let mut body=json!({"kind":"operator_add_to_plan","plan_id":ID,"plan_revision":1,"insert_at":0,
            "steps":[],"inputs":[{"cube_id":ID,"annotation_version_id":OTHER}]});
        assert!(parse_request(json!({"op":"operator_issue","session_id":ID,"request_id":OTHER,"body":body})).is_ok());
        body["handler"]=json!("forged");
        assert!(parse_request(json!({"op":"operator_issue","session_id":ID,"request_id":OTHER,"body":body})).is_err());
        let safe=public_receipt(json!({"evidence_directory":"secret","idempotency_key":"secret",
            "members":[{"confirmation_id":"secret","result":{"artifacts":["secret"]},"error":{"detail":"secret"}}]}))?;
        assert!(!safe.to_string().contains("secret"));
        Ok(())
    }

    #[test]
    fn sidebar_catalog_only_accepts_a_fixed_read() -> TestResult {
        let (url, method, body) = parse_request(json!({"op":"sidebar_catalog"}))?.destination(1234)?;
        assert_eq!(url.path(), "/api/v1/preprocess/sidebar-catalog");
        assert!(url.query().is_none() && body.is_none());
        assert_eq!(method, Method::GET);
        assert!(parse_request(json!({"op":"sidebar_catalog","body":{}})).is_err());
        assert!(parse_request(json!({"op":"sidebar_catalog","url":"other"})).is_err());
        Ok(())
    }

    #[test]
    fn all_thirteen_destinations_methods_and_exact_bodies() -> TestResult {
        let body = json!({"deliberately_dynamic":true});
        let cases = [
            (
                json!({"op":"list_recipes"}),
                "/api/v1/preprocess/recipes".into(),
                Method::GET,
                None,
            ),
            (
                json!({"op":"create_recipe","body":body}),
                "/api/v1/preprocess/recipes".into(),
                Method::POST,
                Some(body.clone()),
            ),
            (
                json!({"op":"get_recipe","id":ID}),
                format!("/api/v1/preprocess/recipes/{ID}"),
                Method::GET,
                None,
            ),
            (
                json!({"op":"update_recipe","id":ID,"body":body}),
                format!("/api/v1/preprocess/recipes/{ID}/current"),
                Method::PUT,
                Some(body.clone()),
            ),
            (
                json!({"op":"select_recipe","project_id":ID,"recipe_id":OTHER}),
                format!("/api/v1/preprocess/projects/{ID}/recipes/{OTHER}"),
                Method::POST,
                None,
            ),
            (
                json!({"op":"deselect_recipe","project_id":ID,"recipe_id":OTHER}),
                format!("/api/v1/preprocess/projects/{ID}/recipes/{OTHER}"),
                Method::DELETE,
                None,
            ),
            (
                json!({"op":"list_project_recipes","project_id":ID}),
                format!("/api/v1/preprocess/projects/{ID}/recipes"),
                Method::GET,
                None,
            ),
            (
                json!({"op":"create_run","dataset_id":ID,"body":body}),
                format!("/api/v1/datasets/{ID}/preprocess/runs"),
                Method::POST,
                Some(body.clone()),
            ),
            (
                json!({"op":"list_runs","dataset_id":ID}),
                format!("/api/v1/datasets/{ID}/preprocess/runs"),
                Method::GET,
                None,
            ),
            (
                json!({"op":"get_run","id":ID}),
                format!("/api/v1/preprocess/runs/{ID}"),
                Method::GET,
                None,
            ),
            (
                json!({"op":"compare","dataset_id":ID,"body":body}),
                format!("/api/v1/datasets/{ID}/preprocess/compare"),
                Method::POST,
                Some(body.clone()),
            ),
            (
                json!({"op":"get_artifact","run_id":ID,"kind":"sample_spectra"}),
                format!("/api/v1/preprocess/runs/{ID}/artifacts/sample_spectra"),
                Method::GET,
                None,
            ),
            (
                json!({"op":"export","run_id":ID}),
                format!("/api/v1/preprocess/runs/{ID}/exports"),
                Method::POST,
                None,
            ),
        ];
        for (value, path, expected_method, expected_body) in cases {
            let mut extra = value.clone();
            extra["url"] = json!("http://outside/forbidden");
            assert_eq!(
                parse_request(extra).err().map(|e| e.error),
                Some("INVALID_REQUEST".into())
            );
            let (url, method, body) = parse_request(value)?.destination(54321)?;
            assert_eq!(url.path(), path);
            assert_eq!(method, expected_method);
            assert_eq!(body, expected_body);
            assert_eq!(url.host_str(), Some("127.0.0.1"));
            assert_eq!(url.port(), Some(54321));
            assert_eq!(url.scheme(), "http");
            assert!(url.query().is_none() && url.fragment().is_none());
        }
        assert!(
            parse_request(json!({"op":"get_artifact","run_id":ID,"kind":"report"}))?
                .destination(1234)?
                .0
                .path()
                .ends_with("/artifacts/report")
        );
        Ok(())
    }

    #[test]
    fn batch_fixed_destination_preserves_all_three_bindings_and_order() -> TestResult {
        let items = json!([
            {"cube_id":OTHER,"annotation_version_id":ID,"recipe_version_id":OTHER},
            {"cube_id":ID,"annotation_version_id":OTHER,"recipe_version_id":ID}
        ]);
        let request = parse_request(json!({"op":"create_run_batch","items":items}))?;
        let (url, method, body) = request.destination(8123)?;
        assert_eq!(url.path(), "/api/v1/preprocess/runs/batch");
        assert_eq!(method, Method::POST);
        assert_eq!(body, Some(json!({"items":items})));
        assert_eq!(url.port(), Some(8123));
        Ok(())
    }

    #[test]
    fn batch_forward_roundtrips_summary_and_exact_three_key_http_error() -> TestResult {
        let items = json!([{"cube_id":ID,"annotation_version_id":OTHER,"recipe_version_id":ID}]);
        let request = json!({"op":"create_run_batch","items":items});
        let summary = json!({"items":[{"cube_id":ID,"run_id":OTHER,"status":"succeeded","error_code":null}],
            "succeeded":1,"failed":0,"truncated":false});
        let bytes = serde_json::to_vec(&summary)?;
        let (result, incoming) = exchange(
            request.clone(),
            "200 OK",
            &format!("{IDENTITY}Content-Type: application/json\r\n"),
            bytes.clone(),
            Some(bytes.len() as u64),
        )?;
        assert_eq!(result?, summary);
        assert!(incoming.starts_with("POST /api/v1/preprocess/runs/batch HTTP/1.1"));
        let body = incoming
            .split_once("\r\n\r\n")
            .ok_or("missing HTTP body")?
            .1;
        assert_eq!(serde_json::from_str::<Value>(body)?, json!({"items":items}));
        let error = json!({"error":"INVALID_REQUEST","detail":"too large","context":{
            "fields":["items"],"limit":32,"actual":33,"reason":"batch_too_large"}});
        let bytes = serde_json::to_vec(&error)?;
        let (result, _) = exchange(
            request,
            "400 Bad Request",
            IDENTITY,
            bytes.clone(),
            Some(bytes.len() as u64),
        )?;
        let Err(actual) = result else {
            return Err("HTTP refusal was reported as success".into());
        };
        assert_eq!(serde_json::to_value(actual)?, error);
        Ok(())
    }

    #[test]
    fn batch_refuses_missing_extra_wrong_types_duplicates_and_33_before_network() -> TestResult {
        let item = json!({"cube_id":ID,"annotation_version_id":OTHER,"recipe_version_id":ID});
        let mut cases = vec![
            json!({"op":"create_run_batch"}),
            json!({"op":"create_run_batch","items":[]}),
            json!({"op":"create_run_batch","items":[item.clone(),item.clone()]}),
            json!({"op":"create_run_batch","items":[item.clone()],"path":"/arbitrary"}),
        ];
        for key in ["cube_id", "annotation_version_id", "recipe_version_id"] {
            let mut missing = item.clone();
            missing
                .as_object_mut()
                .ok_or("fixture must be an object")?
                .remove(key);
            cases.push(json!({"op":"create_run_batch","items":[missing]}));
            for invalid in [json!(null), json!(true), json!(17), json!("../escape")] {
                let mut bad = item.clone();
                bad[key] = invalid;
                cases.push(json!({"op":"create_run_batch","items":[bad]}));
            }
        }
        for key in ["latest", "default", "body"] {
            let mut extra = item.clone();
            extra[key] = json!(true);
            cases.push(json!({"op":"create_run_batch","items":[extra]}));
        }
        let items: Vec<_> = (0..33)
            .map(|i| {
                json!({"cube_id":format!("00000000-0000-0000-0000-{i:012x}"),
            "annotation_version_id":OTHER,"recipe_version_id":ID})
            })
            .collect();
        assert!(parse_request(json!({"op":"create_run_batch","items":&items[..32]})).is_ok());
        cases.push(json!({"op":"create_run_batch","items":items}));
        for value in cases {
            assert!(
                parse_request(value.clone()).is_err(),
                "unexpected accepted request: {value}"
            );
        }
        Ok(())
    }

    #[test]
    fn four_uuid_error_codes_cover_every_identifier_field() {
        let cases = [
            (
                json!({"op":"create_run","dataset_id":"bad","body":{}}),
                "INVALID_DATASET_ID",
            ),
            (
                json!({"op":"list_runs","dataset_id":"bad"}),
                "INVALID_DATASET_ID",
            ),
            (
                json!({"op":"compare","dataset_id":"bad","body":{}}),
                "INVALID_DATASET_ID",
            ),
            (json!({"op":"get_run","id":"bad"}), "INVALID_RUN_ID"),
            (
                json!({"op":"get_artifact","run_id":"bad","kind":"report"}),
                "INVALID_RUN_ID",
            ),
            (json!({"op":"get_recipe","id":"bad"}), "INVALID_RECIPE_ID"),
            (
                json!({"op":"update_recipe","id":"bad","body":{}}),
                "INVALID_RECIPE_ID",
            ),
            (
                json!({"op":"select_recipe","project_id":ID,"recipe_id":"bad"}),
                "INVALID_RECIPE_ID",
            ),
            (
                json!({"op":"deselect_recipe","project_id":ID,"recipe_id":"bad"}),
                "INVALID_RECIPE_ID",
            ),
            (
                json!({"op":"select_recipe","project_id":"bad","recipe_id":ID}),
                "INVALID_PROJECT_ID",
            ),
            (
                json!({"op":"deselect_recipe","project_id":"bad","recipe_id":ID}),
                "INVALID_PROJECT_ID",
            ),
            (
                json!({"op":"list_project_recipes","project_id":"bad"}),
                "INVALID_PROJECT_ID",
            ),
        ];
        for (value, code) in cases {
            assert_eq!(
                parse_request(value).err().map(|e| e.error),
                Some(code.into())
            );
        }
    }

    #[test]
    fn unknown_fields_ops_types_artifact_values_and_free_destinations_are_rejected() {
        for value in [
            json!({"op":"http","url":"http://outside/"}),
            json!({"op":"list_recipes","url":"http://outside/"}),
            json!({"op":"list_recipes","host":"outside"}),
            json!({"op":"list_recipes","port":123}),
            json!({"op":"list_recipes","path":"/other"}),
            json!({"op":"list_recipes","method":"DELETE"}),
            json!({"op":"get_run","id":7}),
            json!({"op":"create_recipe"}),
            json!({"op":"get_artifact","run_id":ID,"kind":"../report"}),
            json!({"op":"get_artifact","run_id":ID,"kind":"processed_cube"}),
            json!({"op":"get_artifact","run_id":ID,"kind":null}),
        ] {
            assert_eq!(
                parse_request(value).err().map(|e| e.error),
                Some("INVALID_REQUEST".into())
            );
        }
    }

    #[test]
    fn uuid_copy_and_port_boundary_preserve_closed_destination() -> TestResult {
        let original = include_str!("annotation.rs")
            .split("fn uuid(")
            .nth(1)
            .ok_or_else(|| io::Error::other("missing uuid"))?
            .split("\nfn invalid_request")
            .next()
            .ok_or_else(|| io::Error::other("missing uuid boundary"))?;
        let copied = include_str!("preprocess.rs")
            .split("fn uuid(")
            .nth(1)
            .ok_or_else(|| io::Error::other("missing copied uuid"))?
            .split("\nfn invalid_request")
            .next()
            .ok_or_else(|| io::Error::other("missing copied uuid boundary"))?;
        assert_eq!(copied, original);
        for id in [
            "../x",
            "http://outside/",
            "00000000-0000-0000-0000-00000000000g",
            "000000000000-0000-0000-000000000001",
        ] {
            assert!(parse_request(json!({"op":"get_run","id":id})).is_err());
        }
        assert!(
            parse_request(json!({"op":"list_recipes"}))?
                .destination(0)
                .is_err()
        );
        Ok(())
    }

    #[test]
    fn json_success_is_unchanged_and_post_body_is_forwarded() -> TestResult {
        let value = json!({"metrics":{"fisher":2.25},"status":"succeeded"});
        let body = serde_json::to_vec(&value)?;
        let (result, incoming) = exchange(
            json!({"op":"create_recipe","body":{"code":"x"}}),
            "200 OK",
            IDENTITY,
            body.clone(),
            Some(body.len() as u64),
        )?;
        assert_eq!(result?, value);
        assert!(incoming.starts_with("POST /api/v1/preprocess/recipes HTTP/1.1"));
        assert!(incoming.ends_with("{\"code\":\"x\"}"));
        Ok(())
    }

    #[test]
    fn binary_artifact_roundtrips_and_keeps_filename() -> TestResult {
        for length in [0, 1, 2, 3, 255, 256] {
            let body = (0..length).map(|i| i as u8).collect::<Vec<_>>();
            let (result, _) = exchange(
                json!({"op":"get_artifact","run_id":ID,"kind":"sample_spectra"}),
                "200 OK",
                &format!(
                    "{IDENTITY}Content-Type: application/octet-stream\r\nContent-Disposition: attachment; filename=\"sample_spectra.npz\"\r\n"
                ),
                body.clone(),
                Some(length as u64),
            )?;
            let value = result?;
            assert_eq!(value["filename"], "sample_spectra.npz");
            assert_eq!(value["content_type"], "application/octet-stream");
            let encoded = value["body_base64"]
                .as_str()
                .ok_or_else(|| io::Error::other("missing base64"))?;
            assert_eq!(decode_base64(encoded)?, body);
        }
        Ok(())
    }

    #[test]
    fn manual_base64_matches_rfc4648_vectors() {
        for (plain, encoded) in [
            ("", ""),
            ("f", "Zg=="),
            ("fo", "Zm8="),
            ("foo", "Zm9v"),
            ("foob", "Zm9vYg=="),
            ("fooba", "Zm9vYmE="),
            ("foobar", "Zm9vYmFy"),
        ] {
            assert_eq!(base64(plain.as_bytes()), encoded);
        }
    }

    #[test]
    fn only_204_maps_empty_body_to_null_not_200() -> TestResult {
        let request = json!({"op":"deselect_recipe","project_id":ID,"recipe_id":OTHER});
        let (value, incoming) =
            exchange(request.clone(), "204 No Content", IDENTITY, vec![], Some(0))?;
        assert_eq!(value?, Value::Null);
        assert!(incoming.starts_with(&format!(
            "DELETE /api/v1/preprocess/projects/{ID}/recipes/{OTHER} HTTP/1.1"
        )));
        assert_eq!(
            exchange(request, "200 OK", IDENTITY, vec![], Some(0))?
                .0
                .err()
                .map(|e| e.error),
            Some("INVALID_BODY".into())
        );
        Ok(())
    }

    #[test]
    fn report_stays_json_and_nonartifact_binary_is_rejected() -> TestResult {
        let value = exchange(
            json!({"op":"get_artifact","run_id":ID,"kind":"report"}),
            "200 OK",
            &format!("{IDENTITY}Content-Type: application/json\r\n"),
            b"{\"ok\":true}".to_vec(),
            Some(11),
        )?
        .0?;
        assert_eq!(value, json!({"ok":true}));
        let result = exchange(
            json!({"op":"list_recipes"}),
            "200 OK",
            &format!("{IDENTITY}Content-Type: application/octet-stream\r\n"),
            vec![255],
            Some(1),
        )?
        .0;
        assert_eq!(result.err().map(|e| e.error), Some("INVALID_BODY".into()));
        Ok(())
    }

    #[test]
    fn identity_checks_precede_http_status_and_body() -> TestResult {
        for headers in [
            "",
            "X-SpectrumAgent-Boot-Id: deadbeef\r\nX-SpectrumAgent-Pid: 123\r\n",
            "X-SpectrumAgent-Boot-Id: 1234abcd\r\nX-SpectrumAgent-Pid: 9\r\n",
        ] {
            let result = exchange(
                json!({"op":"list_recipes"}),
                "500 Error",
                headers,
                b"x".to_vec(),
                Some(1),
            )?
            .0;
            assert_eq!(
                result.err().map(|e| e.error),
                Some("DATASET_IDENTITY_MISMATCH".into())
            );
        }
        assert_eq!(
            exchange(
                json!({"op":"list_recipes"}),
                "200 OK",
                IDENTITY,
                b"[]".to_vec(),
                Some(2)
            )?
            .0?,
            json!([])
        );
        Ok(())
    }

    #[test]
    fn declared_and_streaming_limits_reject_above_eight_mib() -> TestResult {
        for length in [Some(MAX_RESPONSE_BYTES + 1), None] {
            let body = if length.is_none() {
                vec![b' '; (MAX_RESPONSE_BYTES + 1) as usize]
            } else {
                vec![]
            };
            let result = exchange(
                json!({"op":"list_recipes"}),
                "200 OK",
                IDENTITY,
                body,
                length,
            )?
            .0;
            assert_eq!(
                result.err().map(|e| e.error),
                Some("RESPONSE_TOO_LARGE".into())
            );
        }
        Ok(())
    }

    #[test]
    fn raw_and_canonical_tokens_never_cross_bridge() -> TestResult {
        let escaped = format!(
            "\"{}\"",
            TOKEN
                .chars()
                .map(|c| format!("\\u{:04x}", c as u32))
                .collect::<String>()
        );
        for body in [format!("\"{TOKEN}\"").into_bytes(), escaped.into_bytes()] {
            let size = body.len() as u64;
            let result = exchange(
                json!({"op":"list_recipes"}),
                "200 OK",
                IDENTITY,
                body,
                Some(size),
            )?
            .0;
            let error = result
                .err()
                .ok_or_else(|| io::Error::other("missing sensitive rejection"))?;
            assert_eq!(error.error, "SENSITIVE_RESPONSE");
            assert!(!serde_json::to_string(&error)?.contains(TOKEN));
        }
        Ok(())
    }

    #[test]
    fn binary_payload_and_wrapper_filename_are_also_sensitive_checked() -> TestResult {
        let request = json!({"op":"get_artifact","run_id":ID,"kind":"sample_spectra"});
        let headers = format!("{IDENTITY}Content-Type: application/octet-stream\r\n");
        assert_eq!(
            exchange(
                request.clone(),
                "200 OK",
                &headers,
                TOKEN.as_bytes().to_vec(),
                Some(32)
            )?
            .0
            .err()
            .map(|e| e.error),
            Some("SENSITIVE_RESPONSE".into())
        );
        let headers = format!("{headers}Content-Disposition: attachment; filename=\"{TOKEN}\"\r\n");
        assert_eq!(
            exchange(request, "200 OK", &headers, b"npz".to_vec(), Some(3))?
                .0
                .err()
                .map(|e| e.error),
            Some("SENSITIVE_RESPONSE".into())
        );
        Ok(())
    }

    #[test]
    fn structured_http_error_preserves_three_fields() -> TestResult {
        let body = br#"{"error":"INVALID_OPERATOR_PARAMS","detail":"bad","context":{"field":"x"}}"#
            .to_vec();
        let result = exchange(
            json!({"op":"list_recipes"}),
            "400 Bad Request",
            IDENTITY,
            body.clone(),
            Some(body.len() as u64),
        )?
        .0;
        let error = result
            .err()
            .ok_or_else(|| io::Error::other("missing error"))?;
        assert_eq!(error.error, "INVALID_OPERATOR_PARAMS");
        assert_eq!(error.detail, "bad");
        assert_eq!(error.context, json!({"field":"x"}));
        Ok(())
    }

    #[test]
    fn malformed_http_envelope_uses_generic_error() -> TestResult {
        let result = exchange(
            json!({"op":"list_recipes"}),
            "500 Error",
            IDENTITY,
            b"{}".to_vec(),
            Some(2),
        )?
        .0;
        assert_eq!(result.err().map(|e| e.error), Some("HTTP_ERROR".into()));
        Ok(())
    }

    #[test]
    fn redirects_are_not_followed() -> TestResult {
        let result = exchange(
            json!({"op":"list_recipes"}),
            "307 Redirect",
            &format!("{IDENTITY}Location: http://127.0.0.1:1/forbidden\r\n"),
            b"{}".to_vec(),
            Some(2),
        )?
        .0;
        assert_eq!(result.err().map(|e| e.error), Some("HTTP_ERROR".into()));
        Ok(())
    }

    #[test]
    fn actual_generation_guard_used_by_command_rejects_stale_or_nonready() -> TestResult {
        let mut current = Snapshot {
            generation_id: 7,
            phase: Phase::Ready,
            pid: None,
            port: None,
            boot_id: None,
            failure: None,
            cleanup_complete: true,
            pending_activation: false,
        };
        validate_generation(7, &current)?;
        current.generation_id = 8;
        assert_eq!(
            validate_generation(7, &current).err().map(|e| e.error),
            Some("STALE_RESPONSE".into())
        );
        current.generation_id = 7;
        current.phase = Phase::Stopping;
        assert_eq!(
            validate_generation(7, &current).err().map(|e| e.error),
            Some("STALE_RESPONSE".into())
        );
        assert!(include_str!("main.rs").contains("validate_generation(generation, &current)?;"));
        Ok(())
    }

    #[test]
    fn submission_wrapper_is_strict_and_forwards_stable_header() -> TestResult {
        let write = json!({"op":"draft_save","session_id":ID,"draft_id":OTHER,
                           "body":{"expected_revision":3,"recipe_id":ID}});
        let (result, incoming) = exchange(
            json!({"op":"submit","submission_ref":OTHER,"request":write}),
            "200 OK",
            IDENTITY,
            b"{}".to_vec(),
            Some(2),
        )?;
        assert_eq!(result?, json!({}));
        assert!(incoming.starts_with(&format!(
            "POST /api/v1/preprocess/sessions/{ID}/drafts/{OTHER}/save "
        )));
        assert!(
            incoming
                .to_ascii_lowercase()
                .contains(&format!("x-submission-ref: {OTHER}"))
        );
        assert!(!incoming.contains("\"submission_ref\""));
        for request in [
            json!({"op":"list_recipes"}),
            json!({"op":"draft_update","session_id":ID,"draft_id":OTHER,"body":{}}),
            json!({"op":"submit","submission_ref":ID,"request":{"op":"create_recipe","body":{}}}),
        ] {
            assert!(
                parse_request(json!({"op":"submit","submission_ref":OTHER,"request":request}))
                    .is_err()
            );
        }
        assert!(
            parse_request(json!({"op":"submit","submission_ref":"bad","request":write})).is_err()
        );
        Ok(())
    }

    #[test]
    fn confirmed_retry_preserves_owner_body_and_submission_identity() -> TestResult {
        let body=json!({"confirmation_id":OTHER,"retry_of_submission":ID,
            "inputs":[{"cube_id":ID,"annotation_version_id":OTHER,"recipe_version_id":ID}]});
        let (result,incoming)=exchange(json!({"op":"submit","submission_ref":OTHER,
            "request":{"op":"draft_retry","session_id":ID,"body":body}}),
            "200 OK",IDENTITY,b"{}".to_vec(),Some(2))?;
        assert_eq!(result?,json!({}));
        assert!(incoming.starts_with(&format!("POST /api/v1/preprocess/sessions/{ID}/drafts/retry ")));
        assert!(incoming.to_ascii_lowercase().contains(&format!("x-submission-ref: {OTHER}")));
        assert!(incoming.contains("retry_of_submission"));
        assert!(parse_request(json!({"op":"draft_retry","session_id":"../bad","body":body})).is_err());
        Ok(())
    }

    #[test]
    fn draft_and_recovery_routes_accept_only_fixed_uuid_destinations() -> TestResult {
        for (value, path, method) in [
            (
                json!({"op":"draft_current","session_id":ID}),
                format!("/api/v1/preprocess/sessions/{ID}/drafts/current"),
                Method::GET,
            ),
            (
                json!({"op":"draft_update","session_id":ID,"draft_id":OTHER,"body":{}}),
                format!("/api/v1/preprocess/sessions/{ID}/drafts/{OTHER}"),
                Method::PUT,
            ),
            (
                json!({"op":"delete_recipe","id":ID}),
                format!("/api/v1/preprocess/recipes/{ID}"),
                Method::DELETE,
            ),
            (
                json!({"op":"restore_recipe","id":ID}),
                format!("/api/v1/preprocess/recipes/{ID}/restore"),
                Method::POST,
            ),
            (
                json!({"op":"check_operation","operation_id":ID}),
                format!("/api/v1/preprocess/operations/{ID}/check"),
                Method::POST,
            ),
        ] {
            let (url, actual, _) = parse_request(value)?.destination(50001)?;
            assert_eq!(url.path(), path);
            assert_eq!(actual, method);
        }
        let (url, _, _) =
            parse_request(json!({"op":"get_submission","submission_ref":ID,"session_id":OTHER}))?
                .destination(50001)?;
        assert_eq!(
            url.query(),
            Some(format!("owner_session_id={OTHER}").as_str())
        );
        for bad in ["../x", "https://example.invalid", "?owner_session_id=other"] {
            assert!(
                parse_request(json!({"op":"draft_get","session_id":bad,"draft_id":ID})).is_err()
            );
            assert!(
                parse_request(json!({"op":"get_submission","submission_ref":ID,"session_id":bad}))
                    .is_err()
            );
        }
        Ok(())
    }

    #[test]
    fn builder_sets_three_hundred_seconds_without_waiting() -> TestResult {
        // reqwest blocking ClientBuilder has no timeout getter (Debug omits it).
        // Check the exact builder passed to forward, then actually build it.
        let source = include_str!("preprocess.rs")
            .split("fn client_builder()")
            .nth(1)
            .ok_or_else(|| io::Error::other("missing client builder"))?
            .split("\nfn reject_sensitive")
            .next()
            .ok_or_else(|| io::Error::other("missing client builder boundary"))?;
        assert!(source.contains(".timeout(Duration::from_secs(300))"));
        assert!(source.contains(".connect_timeout(Duration::from_millis(500))"));
        assert!(source.contains(".no_proxy()"));
        assert!(source.contains(".redirect(reqwest::redirect::Policy::none())"));
        let _client = client_builder().build()?;
        Ok(())
    }

    #[test]
    fn export_stream_saves_large_file_without_json_limit_and_never_overwrites() -> TestResult {
        let folder = std::env::temp_dir().join(format!(
            "sa-download-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)?
                .as_nanos()
        ));
        std::fs::create_dir(&folder)?;
        let destination = folder.join("saved.img");
        let body = vec![42u8; (MAX_RESPONSE_BYTES + 17) as usize];
        let request = json!({"op":"download_export","run_id":ID,"filename":"processed_cube.img","destination":destination.to_string_lossy()});
        let (result, incoming) = exchange(
            request.clone(),
            "200 OK",
            &(IDENTITY.to_owned() + "Content-Type: application/octet-stream\r\n"),
            body.clone(),
            Some(body.len() as u64),
        )?;
        assert_eq!(result?.get("bytes"), Some(&json!(body.len())));
        assert!(incoming.starts_with(&format!(
            "GET /api/v1/preprocess/runs/{ID}/exports/processed_cube.img "
        )));
        assert_eq!(std::fs::read(&destination)?, body);
        let (result, _) = exchange(
            request,
            "200 OK",
            &(IDENTITY.to_owned() + "Content-Type: application/octet-stream\r\n"),
            Vec::new(),
            Some(0),
        )?;
        assert_eq!(
            result.err().ok_or("missing overwrite rejection")?.error,
            "EXPORT_DESTINATION_EXISTS"
        );
        assert_eq!(std::fs::metadata(&destination)?.len(), body.len() as u64);
        std::fs::remove_file(destination)?;
        std::fs::remove_dir(folder)?;
        Ok(())
    }

    #[test]
    fn export_download_rejects_filename_traversal_before_network() -> TestResult {
        for filename in ["../processed_cube.img", "other.img", "C:\\private"] {
            assert!(parse_request(json!({"op":"download_export","run_id":ID,"filename":filename,"destination":"C:\\export.img"})).is_err());
        }
        Ok(())
    }
    #[test]
    fn current_workspace_has_fixed_routes_and_rejects_version_commands() -> Result<(), Box<dyn std::error::Error>> {
        for (input,path,method) in [
            (json!({"op":"current_state"}),"/api/v1/preprocess/current".to_owned(),Method::GET),
            (json!({"op":"save_current_recipe","id":ID,"body":{"pipeline":{"steps":[]}}}),format!("/api/v1/preprocess/current/recipes/{ID}"),Method::PUT),
            (json!({"op":"run_current","dataset_id":ID,"recipe_id":OTHER}),format!("/api/v1/preprocess/current/datasets/{ID}/run"),Method::POST),
        ] {
            let (url,actual,_) = parse_request(input)?.destination(4321)?;
            assert_eq!(url.path(),path);assert_eq!(actual,method);
            assert_eq!(url.host_str(),Some("127.0.0.1"));assert_eq!(url.port(),Some(4321));
        }
        assert!(parse_request(json!({"op":"add_version","id":ID,"body":{}})).is_err());
        assert!(parse_request(json!({"op":"current_state","path":"/health"})).is_err());
        assert!(parse_request(json!({"op":"run_current","dataset_id":"../health","recipe_id":OTHER})).is_err());
        Ok(())
    }

    #[test]
    fn instance_export_routes_and_options_are_closed() -> TestResult {
        for (input, path, method, expected_body) in [
            (json!({"op":"get_export","export_id":ID}), format!("/api/v1/exports/{ID}"), Method::GET, None),
            (json!({"op":"download_export_instance","export_id":ID,"filename":"meta.json","destination":"C:\\out\\meta.json"}),
             format!("/api/v1/exports/{ID}/files/meta.json"), Method::GET, None),
            (json!({"op":"export","run_id":ID,"precision":"float32_lossy","missing_storage":"sidecar"}),
             format!("/api/v1/preprocess/runs/{ID}/exports"), Method::POST,
             Some(json!({"precision":"float32_lossy","missing_storage":"sidecar"}))),
        ] {
            let (url, actual, body) = parse_request(input)?.destination(4321)?;
            assert_eq!(url.path(), path);
            assert_eq!(url.host_str(), Some("127.0.0.1"));
            assert_eq!(actual, method); assert_eq!(body, expected_body);
        }
        for input in [
            json!({"op":"get_export","export_id":"../health"}),
            json!({"op":"get_export","export_id":ID,"url":"http://example.com"}),
            json!({"op":"export","run_id":ID,"precision":"float32"}),
            json!({"op":"export","run_id":ID,"missing_storage":"embedded"}),
            json!({"op":"download_export_instance","export_id":ID,"filename":"../data.npz","destination":"C:\\out\\x"}),
            json!({"op":"download_export_instance","export_id":ID,"filename":"export_manifest.json","destination":"C:\\out\\x"}),
        ] { assert!(parse_request(input).is_err()); }
        Ok(())
    }

    #[test]
    fn processed_table_scope_and_formats_forward_without_changing_old_defaults() -> TestResult {
        for format in ["csv", "npz", "mat"] {
            let request = parse_request(json!({"op":"export","run_id":ID,"scope":"table","format":format}))?;
            request.validate()?;
            let (_, method, body) = request.destination(4321)?;
            assert_eq!(method, Method::POST);
            assert_eq!(body, Some(json!({"scope":"table","format":format})));
        }
        for field in [json!({"scope":"other"}), json!({"format":"exe"})] {
            let mut value=json!({"op":"export","run_id":ID});
            value.as_object_mut().unwrap().extend(field.as_object().unwrap().clone());
            assert!(parse_request(value).is_err());
        }
        Ok(())
    }

    #[test]
    fn instance_download_streams_large_files_and_never_overwrites() -> TestResult {
        let folder = std::env::temp_dir().join(format!("sa-instance-{}-{}", std::process::id(),
            std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos()));
        std::fs::create_dir(&folder)?;
        let target = folder.join("data.npz");
        let bytes = vec![23; (MAX_RESPONSE_BYTES + 19) as usize];
        let input = json!({"op":"download_export_instance","export_id":ID,"filename":"data.npz","destination":target.to_string_lossy()});
        let (result, incoming) = exchange(input.clone(), "200 OK",
            &(IDENTITY.to_owned()+"Content-Type: application/octet-stream\r\n"), bytes.clone(), Some(bytes.len() as u64))?;
        assert_eq!(result?["bytes"], json!(bytes.len()));
        assert!(incoming.starts_with(&format!("GET /api/v1/exports/{ID}/files/data.npz ")));
        assert_eq!(std::fs::read(&target)?, bytes);
        let (repeated, _) = exchange(input, "200 OK", &(IDENTITY.to_owned()+"Content-Type: application/octet-stream\r\n"), Vec::new(), Some(0))?;
        assert_eq!(repeated.err().ok_or("overwrite must fail")?.error, "EXPORT_DESTINATION_EXISTS");
        std::fs::remove_file(target)?; std::fs::remove_dir(folder)?;
        Ok(())
    }

}
