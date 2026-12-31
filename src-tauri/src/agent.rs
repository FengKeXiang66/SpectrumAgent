//! TASK-07 R11/R12: three fixed operations; collect bounded SSE before IPC.
use crate::{handshake::Handshake, state::Phase, supervisor::Snapshot};
use reqwest::{Method, Url, blocking::Client};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::{io::{BufRead, BufReader, Read}, time::Duration};

#[path = "agent_ui_action.rs"]
mod ui_actions;
pub use ui_actions::UiAction;

pub const MAX_RESPONSE_BYTES: u64 = crate::annotation::MAX_RESPONSE_BYTES;

#[derive(Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ForwardError {
    pub error: String,
    pub detail: String,
    pub context: Value,
    // Preserve preflight HTTP status alongside the original error envelope.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub status_code: Option<u16>,
}

impl ForwardError {
    pub fn new(code: &str, detail: &str) -> Self {
        Self {
            error: code.into(),
            detail: detail.into(),
            context: json!({}),
            status_code: None,
        }
    }
}
impl std::fmt::Display for ForwardError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "{}: {}", self.error, self.detail)
    }
}
impl std::error::Error for ForwardError {}

pub(crate) fn invalid_request() -> ForwardError {
    // No serde diagnostics, body, URL, credential or caller input in errors.
    ForwardError::new("INVALID_REQUEST", "请求字段、类型或取值非法")
}

pub(crate) fn uuid(value: &str) -> Result<(), ForwardError> {
    if value.len() != 36
        || !value.bytes().enumerate().all(|(i, c)| {
            if matches!(i, 8 | 13 | 18 | 23) {
                c == b'-'
            } else {
                c.is_ascii_hexdigit()
            }
        })
    {
        return Err(invalid_request());
    }
    Ok(())
}

pub fn verified_exploration_report(root: &std::path::Path, run_id: &str, digest: &str)
    -> Result<std::path::PathBuf, ForwardError>
{
    use sha2::{Digest, Sha256};
    uuid(run_id)?;
    if !root.is_absolute() || digest.len() != 64 || !digest.bytes().all(|b| b.is_ascii_hexdigit()) {
        return Err(invalid_request());
    }
    let invalid = || ForwardError::new("EXPLORATION_REPORT_INVALID", "报告路径或文件内容已变化。");
    let relative = std::path::PathBuf::from(run_id.to_ascii_lowercase()).join("report.html");
    let requested = root.join(&relative);
    let expected = root.canonicalize().map_err(|_| invalid())?.join(relative);
    if requested.canonicalize().map_err(|_| invalid())? != expected {
        return Err(invalid());
    }
    let meta = requested.symlink_metadata().map_err(|_| invalid())?;
    if !meta.is_file() || meta.len() > 10 * 1024 * 1024 {
        return Err(invalid());
    }
    let data = std::fs::read(&requested).map_err(|_| invalid())?;
    if format!("{:x}", Sha256::digest(data)) != digest {
        return Err(invalid());
    }
    Ok(requested)
}

/// The report must be the fixed file in the permanent inference archive.
pub fn inference_report_path(root: &std::path::Path, model_id: &str, run_id: &str)
    -> Result<std::path::PathBuf, ForwardError>
{
    uuid(model_id)?;
    uuid(run_id)?;
    Ok(root.join("experiments").join(model_id.to_ascii_lowercase())
        .join("inferences").join(run_id.to_ascii_lowercase()).join("report.html"))
}

/// The backend may select an immutable comparison by digest, never by path.
pub fn comparison_report_path(root: &std::path::Path, model_id: &str, run_id: &str, digest: Option<&str>)
    -> Result<std::path::PathBuf, ForwardError>
{
    let base = inference_report_path(root, model_id, run_id)?;
    match digest {
        None => Ok(base),
        Some(hash) if hash.len() == 64 && hash.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f')) =>
            Ok(base.with_file_name(format!("report-{}.html", &hash[..24]))),
        _ => Err(invalid_request()),
    }
}

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Decision {
    Approve,
    Reject,
}

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum PlanAction {
    Approve,
    Reject,
    Skip,
    Rollback,
}

fn present_value<'de, D, T>(deserializer: D) -> Result<Option<T>, D::Error>
where
    D: serde::Deserializer<'de>,
    T: Deserialize<'de>,
{
    T::deserialize(deserializer).map(Some)
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct BandSelection {
    band: u32,
    polarity: String,
    threshold: Option<f64>,
    min_area: i32,
    fill: bool,
    picks: Vec<[u32; 2]>,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct BandStrokes {
    generation: String,
    runs: Vec<(u32, u32, i32)>,
}

impl BandStrokes {
    fn validate(&self) -> Result<(), ForwardError> {
        uuid(&self.generation)?;
        if self.runs.len() > 2000 {
            return Err(invalid_request());
        }
        let mut previous = (0, 0);
        let mut total = 0;
        for &(y, x, length) in &self.runs {
            let width = length.unsigned_abs();
            if width == 0 || width > 32768 - total || y >= 16_777_216 || x >= 16_777_216
                || (y, x) < previous {
                return Err(invalid_request());
            }
            total += width;
            previous = (y, x + width);
        }
        Ok(())
    }
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct BandCanvas {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    strokes: Option<BandStrokes>,
    revision: u64,
    unfinished: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    display_index: Option<u32>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    configuration: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    selection: Option<BandSelection>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    label_id: Option<String>,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct WorkspaceContext {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    band_canvas: Option<BandCanvas>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    canvas_detached: Option<bool>,
    #[serde(
        default,
        deserialize_with = "present_value",
        skip_serializing_if = "Option::is_none"
    )]
    cube_id: Option<String>,
    #[serde(
        default,
        deserialize_with = "present_value",
        skip_serializing_if = "Option::is_none"
    )]
    gesture_ref: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    candidate_ref: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    view_ref: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    annotation_method: Option<String>,
}

fn gesture_reference(value: &str) -> bool {
    value.len() == 34
        && value.starts_with("g-")
        && value
            .bytes()
            .skip(2)
            .all(|c| c.is_ascii_digit() || (b'a'..=b'f').contains(&c))
}

impl WorkspaceContext {
    fn validate(&self) -> Result<(), ForwardError> {
        if let Some(canvas) = &self.band_canvas {
            if self.cube_id.is_none()
                || canvas.configuration.as_ref().is_some_and(|v| v.len() != 64 || !v.bytes().all(|b| b.is_ascii_hexdigit()))
                || canvas.selection.as_ref().is_some_and(|s| canvas.configuration.is_none()
                    || s.picks.len() > 512 || s.min_area < 1 || !matches!(s.polarity.as_str(), "bright" | "dark")
                    || s.threshold.is_some_and(|v| !v.is_finite())) {
                return Err(invalid_request());
            }
            if let Some(strokes) = &canvas.strokes {
                if canvas.selection.is_none() || self.canvas_detached == Some(true) {
                    return Err(invalid_request());
                }
                strokes.validate()?;
            }
            if let Some(label) = &canvas.label_id {
                uuid(label)?;
            }
        }
        if self.candidate_ref.as_ref().is_some_and(|v| self.cube_id.is_none() || v.len()!=34 || !v.starts_with("c-") || !v[2..].bytes().all(|b| b.is_ascii_hexdigit()))
            || self.view_ref.as_ref().is_some_and(|v| self.cube_id.is_none() || v.len()!=66 || !v.starts_with("v-") || !v[2..].bytes().all(|b| b.is_ascii_hexdigit()))
            || self.annotation_method.as_ref().is_some_and(|v| v!="sam" && v!="superpixels") {
            return Err(invalid_request());
        }
        if let Some(cube) = &self.cube_id {
            uuid(cube)?;
        }
        if self
            .gesture_ref
            .as_ref()
            .is_some_and(|value| self.cube_id.is_none() || !gesture_reference(value))
        {
            return Err(invalid_request());
        }
        Ok(())
    }
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ObjectPin {
    alias: String,
    kind: String,
    id: String,
    version: String,
    position: u32,
}

fn check_pins(pins: &Option<Vec<ObjectPin>>) -> Result<(), ForwardError> {
    if let Some(rows) = pins {
        if rows.is_empty() || rows.len() > 32 { return Err(invalid_request()); }
        for row in rows {
            if row.alias.chars().count() > 32 || row.kind.len() > 24 ||
                row.version.len() != 64 || !row.version.bytes().all(|b| b.is_ascii_hexdigit()) {
                return Err(invalid_request());
            }
            if row.id.len()!=64 || !row.id.bytes().all(|b| b.is_ascii_hexdigit()) {
                uuid(&row.id)?;
            }
        }
    }
    Ok(())
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ObjectQuery {
    project_id: String,
    search: Option<String>,
    offset: Option<u32>,
    browse: Option<bool>,
    bring: Option<String>,
    group: Option<String>,
    vote: Option<String>,
    region: Option<u64>,
}

#[derive(Deserialize, Serialize)]
#[serde(untagged, deny_unknown_fields)]
pub enum MessageBody {
    Recovery {
        request_id: String,
        recover_request_id: String,
    },
    UiAction {
        #[serde(default, skip_serializing_if = "Option::is_none")]
        request_id: Option<String>,
        ui_action: UiAction,
        #[serde(default, deserialize_with = "present_value", skip_serializing_if = "Option::is_none")]
        workspace: Option<WorkspaceContext>,
    },
    Content {
        #[serde(default, skip_serializing_if = "Option::is_none")]
        request_id: Option<String>,
        content: String,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        operator_prompt: Option<PromptReference>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        references: Option<Vec<ObjectPin>>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        sampling_cubes: Option<Vec<String>>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        sampling_stamp: Option<String>,
        #[serde(
            default,
            deserialize_with = "present_value",
            skip_serializing_if = "Option::is_none"
        )]
        workspace: Option<WorkspaceContext>,
    },
    Answer {
        #[serde(default, skip_serializing_if = "Option::is_none")]
        request_id: Option<String>,
        check_id: String,
        decision: Decision,
    },
    Plan {
        #[serde(default, skip_serializing_if = "Option::is_none")]
        request_id: Option<String>,
        plan_id: String,
        action: PlanAction,
        #[serde(
            default,
            deserialize_with = "present_value",
            skip_serializing_if = "Option::is_none"
        )]
        step_ref: Option<u64>,
        #[serde(
            default,
            deserialize_with = "present_value",
            skip_serializing_if = "Option::is_none"
        )]
        reason: Option<String>,
    },
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct PromptReference {
    prompt_id: String,
    verification_id: String,
}

#[derive(Deserialize, Serialize)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
pub enum SessionScope {
    Global {},
    DatasetVersion { dataset_version_id: String },
}
#[derive(Deserialize, Serialize, Default)]
#[serde(deny_unknown_fields)]
pub struct SessionQuery {
    pub kind: Option<String>,
    pub dataset_version_id: Option<String>,
    pub limit: Option<u32>,
    pub cursor: Option<String>,
}
#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ValidationEdit {
    slot: u32,
    index: u32,
    #[serde(default)]
    object_id: String,
    #[serde(default)]
    batch: String,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ValidationReview {
    preparation: String,
    grouping: String,
    protocol: String,
    objective: Option<String>,
    edits: Vec<ValidationEdit>,
}

fn default_exploration_steps() -> u8 { 30 }
fn default_exploration_folds() -> u8 { 3 }

#[derive(Deserialize)]
#[serde(tag = "op", rename_all = "snake_case", deny_unknown_fields)]
pub enum AgentRequest {
    Extractions { action: String, #[serde(default)] body: Option<Value> },
    OperatorPrompts { id: String, action: String, prompt_id: Option<String>, cube_id: Option<String>, body: Option<Value> },
    ExplorationList { table_id: Option<String>, session_id: Option<String> },
    ExplorationStart { table_id: Option<String>, session_id: Option<String>, user_note: String,
        #[serde(default = "default_exploration_steps")] max_steps: u8,
        #[serde(default = "default_exploration_folds")] cv_folds: u8,
        #[serde(default)] evaluate_holdout: bool, draft_revision: Option<u64> },
    ExplorationReportLocation { run_id: String },
    ExplorationDetail { run_id: String },
    ExplorationCancel { run_id: String },
    SpectralTables { action: String, #[serde(default)] body: Option<Value> },
    SpectralTableDownload { table_id: String, filename: String, destination: String },
    ListProjects {},
    ProjectsOverview {},
    ProjectResults { project_id: String, offset: Option<u32>, limit: Option<u32>, category: Option<String>, status: Option<String>, search: Option<String> },
    ProjectResult { project_id: String, kind: String, id: String },
    ProjectResultPlot { project_id: String, kind: String, id: String, name: String },
    LocalExchange { id: String, body: Value },
    CreateProject { name: String, output_root: Option<String> },
    SelectProject { project_id: String },
    ProjectDeletionPreview { project_id: String },
    DeleteProject { project_id: String, confirm_name: String, confirmation_token: String },
    ProjectMigrationPreview {},
    PreprocessingEditor { id: String, kind: String, cube_id: Option<String> },
    RegressionPlan { id: String },
    InferenceHistory { id: String, model_id: String },
    InferenceTask { id: String, model_id: String, run_id: String, action: String },
    InferencePlot { id: String, model_id: String, run_id: String, file_index: u32, kind: Option<String> },
    InferenceExport { id: String, model_id: String, run_id: String, destination: String },
    RegionVote { id: String, model_id: String, run_id: String, file_index: u32, expected: Option<String> },
    RegionVoteExport { id: String, model_id: String, run_id: String, file_index: u32, expected: String, destination: String },
    PrepareInferenceReport { id: String, model_id: String, run_id: String },
    InferenceReportLocation { id: String, model_id: String, run_id: String },
    ExperimentHistory { id: String, offset: Option<u32>, limit: Option<u32> },
    PairingView { id: String, preview_id: Option<String>, section: String, offset: u32, limit: u32,
                  search: Option<String>, role: Option<String>, label: Option<String> },
    PairingFile { id: String, preview_id: String, index: u32, kind: String },
    SelectExperiment { id: String, experiment_id: String },
    CompareExperiments { id: String, first_id: String, second_id: String },
    ArchivedExperimentResult { id: String, experiment_id: String },
    ExperimentImageErrors { id: String, experiment_id: String, role: String, project: bool },
    ArchivedExperimentPlot { id: String, experiment_id: String, name: String },
    BandValidation { id: String, reference: String, number: u64, workspace: Option<WorkspaceContext>, review: Option<ValidationReview> },
    BandTrial { id: String, group: String, workspace: WorkspaceContext },
    ForegroundLayer { id: String, group: String, number: u32, plan: String, reference: String, layer: String },
    SamTrial { id: String, group: String, workspace: Option<WorkspaceContext> },
    PreprocessTrial { id: String, group: String, workspace: Option<WorkspaceContext>, nm: Option<[f64; 2]>, view_step: Option<u8> },
    SpatialPreview { id: String, preview_id: String, number: u32 },
    DataProfile { id: String, profile_id: String },
    DataProfilePlot { id: String, profile_id: String, name: String },
    DataProfileExport { id: String, profile_id: String, destination: String },
    ArchivedExperimentExport { id: String, experiment_id: String, kind: String, destination: String },
    ExperimentResult { id: String, task_id: String },
    ExperimentPlot { id: String, task_id: String, name: String },
    ExperimentExport { id: String, task_id: String, kind: String, destination: String },
    ExperimentTask { id: String, task_id: String, action: String },
    Study { id: String, study_id: String, action: String },
    ForegroundProbe { id: String },
    SessionObjects { id: String, body: ObjectQuery },
    CancelRequest { id: String, request_id: String },
    GetRequest { id: String, request_id: String },
    StartAnnotation {
        id: String,
        request_id: String,
        cube_ids: Vec<String>,
        mode: String,
    },
    AnnotationTask {
        id: String,
        task_id: String,
        action: String,
        after: Option<u32>,
        limit: Option<u32>,
        version: Option<u64>,
        request_id: Option<String>,
        mode: Option<String>,
        authorization_id: Option<String>,
    },
    CheckBatchPrepare {
        id: String,
        dataset_version_id: Option<String>,
    },
    CreateSession {
        project_id: Option<String>,
        scope: Option<SessionScope>,
        request_id: Option<String>,
        partial_confirmation_token: Option<String>,
    },
    PreflightSession {
        dataset_version_id: String,
    },
    ListSessions {
        #[serde(default)]
        query: SessionQuery,
    },
    ActivateSession { id: String },
    AutomaticProgress { id: String },
    GetSession {
        id: String,
    },
    ListMembers {
        id: String,
        after: Option<u32>,
        limit: Option<u32>,
    },
    GetHistory {
        id: String,
        before: Option<u64>,
        after: Option<u64>,
        limit: Option<u32>,
    },
    SelectCube {
        id: String,
        cube_id: Option<String>,
    },
    SendMessage {
        id: String,
        body: MessageBody,
    },
    GetSteps {
        id: String,
    },
    GetRuntime {},
    ArchiveSession {
        id: String,
    },
}

pub fn parse_request(value: Value) -> Result<AgentRequest, ForwardError> {
    if value.get("op").and_then(Value::as_str) == Some("select_cube")
        && value.get("cube_id").is_none()
    {
        return Err(invalid_request());
    }
    let request: AgentRequest = serde_json::from_value(value).map_err(|_| invalid_request())?;
    request.validate()?;
    Ok(request)
}
fn bounded_text(value: &Option<String>, maximum: usize) -> Result<(), ForwardError> {
    if value
        .as_ref()
        .is_some_and(|s| s.is_empty() || s.len() > maximum)
    {
        return Err(invalid_request());
    }
    Ok(())
}
fn page_limit(limit: &Option<u32>, maximum: u32) -> Result<(), ForwardError> {
    if limit.is_some_and(|v| v == 0 || v > maximum) {
        return Err(invalid_request());
    }
    Ok(())
}
impl AgentRequest {
    fn validate(&self) -> Result<(), ForwardError> {
        match self {
            Self::Extractions { action, body } => {
                if action=="methods" && body.is_none() { return Ok(()); }
                if !["inputs","current","prepare","execute","review","accept-answer","commit","task","reconcile","cancel-draft"].contains(&action.as_str()) {return Err(invalid_request());}
                let value=body.as_ref().filter(|v|v.is_object()).ok_or_else(invalid_request)?;
                uuid(value.get("session_id").and_then(Value::as_str).ok_or_else(invalid_request)?)?;
                Ok(())
            }
            Self::SpectralTableDownload { table_id, filename, destination } => {
                uuid(table_id)?;
                let path=std::path::Path::new(destination);
                if !["data.csv","metadata.json","evidence.json","original.csv","data.npz","readable.csv"].contains(&filename.as_str())
                    || !path.is_absolute() || destination.len()>4096
                    || path.extension()!=std::path::Path::new(filename).extension() { return Err(invalid_request()); }
                Ok(())
            }
            Self::ExplorationList { table_id, session_id } => {
                if table_id.is_some() && session_id.is_some() { return Err(invalid_request()); }
                table_id.as_ref().or(session_id.as_ref()).map_or(Ok(()), |id| uuid(id))
            }
            Self::ExplorationReportLocation { run_id } | Self::ExplorationDetail { run_id } | Self::ExplorationCancel { run_id } => uuid(run_id),
            Self::ExplorationStart { table_id, session_id, user_note, max_steps, cv_folds, evaluate_holdout, draft_revision } => {
                if (*evaluate_holdout && session_id.is_none()) || *draft_revision == Some(0) || table_id.is_some() == session_id.is_some() || user_note.chars().count() > 1000
                    || !(5..=40).contains(max_steps) || !(2..=10).contains(cv_folds) { return Err(invalid_request()); }
                uuid(table_id.as_ref().or(session_id.as_ref()).ok_or_else(invalid_request)?)
            }
            Self::SpectralTables { action, body } => {
                if action == "list" && body.is_none() || ["probe-preview","inspect","import","prepare","commit","accept-answer","cancel-draft","review","task","resume","read","download"].contains(&action.as_str()) && body.as_ref().is_some_and(Value::is_object) {
                    Ok(())
                } else { Err(invalid_request()) }
            }
            Self::ListProjects {} | Self::ProjectsOverview {} | Self::ProjectMigrationPreview {} => Ok(()),
            Self::ProjectResults { project_id, limit, category, status, search, .. } => {
                uuid(project_id)?; page_limit(limit, 50)?; bounded_text(search, 300)?; bounded_text(status, 32)?;
                if category.as_ref().is_some_and(|v| !["training","study","inference","extraction"].contains(&v.as_str())) {return Err(invalid_request());}
                Ok(())
            }
            Self::ProjectResult { project_id, kind, id } => {
                uuid(project_id)?; uuid(id)?;
                if !["experiment","experiment_task","study","inference","extraction","legacy_model"].contains(&kind.as_str()) {return Err(invalid_request());}
                Ok(())
            }
            Self::ProjectResultPlot { project_id, kind, id, name } => {
                uuid(project_id)?; uuid(id)?;
                let inference_name = name.strip_prefix("input-").or_else(||name.strip_prefix("prediction-"))
                    .and_then(|s|s.strip_suffix(".png")).is_some_and(|s|!s.is_empty()&&s.len()<=6&&s.bytes().all(|c|c.is_ascii_digit()));
                if !(kind=="experiment"&&["train_input.png","train_processed.png","test_input.png","test_processed.png","wavelength_importance.png","regression_scatter.png","regression_residuals.png"].contains(&name.as_str()) || kind=="inference"&&inference_name) {return Err(invalid_request());}
                Ok(())
            }
            Self::LocalExchange { id, body } => {
                uuid(id)?;
                if !body.is_object() || serde_json::to_vec(body).map_err(|_| invalid_request())?.len() > 65536 { return Err(invalid_request()); }
                Ok(())
            },
            Self::SelectProject { project_id } | Self::ProjectDeletionPreview { project_id } => uuid(project_id),
            Self::DeleteProject { project_id, confirm_name, confirmation_token } => {
                uuid(project_id)?;
                if confirm_name.is_empty() || confirm_name.chars().count() > 100
                    || confirmation_token.len() != 64 || !confirmation_token.bytes().all(|c| c.is_ascii_hexdigit()) {
                    return Err(invalid_request());
                }
                Ok(())
            },
            Self::CreateProject { name, output_root } => {
                if name.trim().is_empty() || name.chars().count() > 100 || name.chars().any(char::is_control) { return Err(invalid_request()); }
                if let Some(path) = output_root
                    && (path.trim().is_empty() || path.len() > 4096 || !std::path::Path::new(path).is_absolute())
                {
                    return Err(invalid_request());
                }
                Ok(())
            },
            Self::OperatorPrompts { id, action, prompt_id, cube_id, body } => {
                uuid(id)?;
                if let Some(cube) = cube_id { uuid(cube)?; }
                if let Some(prompt) = prompt_id { uuid(prompt)?; }
                let valid = match action.as_str() {
                    "options" => prompt_id.is_none() && body.is_none(),
                    "preview" => prompt_id.is_none() && cube_id.is_none() && body.as_ref().is_some_and(Value::is_object),
                    "get" => prompt_id.is_some() && cube_id.is_none() && body.is_none(),
                    "verify" => prompt_id.is_some() && cube_id.is_none() && body.as_ref().is_some_and(|b|
                        b.as_object().is_some_and(|o| o.len()==1 && o.get("text").is_some_and(|s| s.as_str().is_some_and(|v| !v.is_empty() && v.len()<=32768)))),
                    _ => false,
                };
                if valid { Ok(()) } else { Err(invalid_request()) }
            },
            Self::RegressionPlan { id } => uuid(id),
            Self::PreprocessingEditor { id, kind, cube_id } => {
                uuid(id)?;
                if !["classification", "recipe"].contains(&kind.as_str()) { return Err(invalid_request()); }
                if let Some(cube) = cube_id { uuid(cube)?; }
                Ok(())
            }
            Self::InferenceHistory { id, model_id } => { uuid(id)?; uuid(model_id) }
            Self::RegionVote { id, model_id, run_id, expected, .. } => {
                uuid(id)?; uuid(model_id)?; uuid(run_id)?;
                if expected.as_ref().is_some_and(|v| v.len()!=64 || !v.bytes().all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase())) {
                    return Err(invalid_request());
                }
                Ok(())
            }
            Self::RegionVoteExport { id, model_id, run_id, expected, destination, .. } => {
                uuid(id)?; uuid(model_id)?; uuid(run_id)?;
                let path=std::path::Path::new(destination);
                if expected.len()!=64 || !expected.bytes().all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase())
                    || !path.is_absolute() || path.extension().and_then(|v|v.to_str())!=Some("zip") {
                    return Err(invalid_request());
                }
                Ok(())
            }
            Self::InferenceTask { id, model_id, run_id, action } => {
                uuid(id)?;uuid(model_id)?;uuid(run_id)?;
                if !["get","cancel","result","focus"].contains(&action.as_str()) { return Err(invalid_request()); }
                Ok(())
            }
            Self::InferencePlot { id, model_id, run_id, kind, .. } => {
                uuid(id)?;uuid(model_id)?;uuid(run_id)?;
                if kind.as_ref().is_some_and(|v| !["prediction","input"].contains(&v.as_str())) { return Err(invalid_request()); }
                Ok(())
            }
            Self::PrepareInferenceReport { id, model_id, run_id } | Self::InferenceReportLocation { id, model_id, run_id } => {
                uuid(id)?; uuid(model_id)?; uuid(run_id)
            }
            Self::InferenceExport { id, model_id, run_id, destination } => {
                uuid(id)?;uuid(model_id)?;uuid(run_id)?;
                let path=std::path::Path::new(destination);
                if !path.is_absolute() || path.extension().and_then(|v|v.to_str())!=Some("zip") { return Err(invalid_request()); }
                Ok(())
            }
            Self::ExperimentHistory { id, limit, .. } => { uuid(id)?; page_limit(limit,50) }
            Self::PairingView { id, preview_id, section, limit, search, role, label, .. } => {
                uuid(id)?;
                if let Some(preview) = preview_id { uuid(preview)?; }
                if !matches!(section.as_str(), "pairs" | "unused" | "issues")
                    || role.as_deref().is_some_and(|value| !matches!(value, "训练" | "测试"))
                    || search.as_ref().is_some_and(|value| value.chars().count() > 200)
                    || label.as_ref().is_some_and(|value| value.chars().count() > 100)
                {
                    return Err(invalid_request());
                }
                page_limit(&Some(*limit), 50)
            }
            Self::PairingFile { id, preview_id, kind, .. } => {
                uuid(id)?;
                uuid(preview_id)?;
                if matches!(kind.as_str(), "hdr" | "annotation") { Ok(()) } else { Err(invalid_request()) }
            }
            Self::ExperimentImageErrors { id, experiment_id, role, .. } => {
                uuid(id)?;
                uuid(experiment_id)?;
                if matches!(role.as_str(), "train" | "test") { Ok(()) } else { Err(invalid_request()) }
            }
            Self::SelectExperiment { id, experiment_id } | Self::ArchivedExperimentResult { id, experiment_id } => {
                uuid(id)?; uuid(experiment_id)
            }
            Self::CompareExperiments { id, first_id, second_id } => { uuid(id)?; uuid(first_id)?; uuid(second_id) }
            Self::BandValidation { id, reference, number, workspace, review } => {
                if let Some(item) = review {
                    uuid(&item.preparation)?;
                    if *number != 0 || workspace.is_none() || item.edits.len() > 4096
                        || !matches!(item.grouping.as_str(), "object" | "batch")
                        || !matches!(item.protocol.as_str(), "fixed" | "leave_one_group_out")
                        || !matches!(item.objective.as_deref(), None | Some("recall" | "iou" | "miss_rate"))
                        || item.edits.iter().any(|e| e.slot > 4096 || e.index > 65536
                            || e.object_id.chars().count() > 128 || e.batch.chars().count() > 128)
                    { return Err(invalid_request()); }
                }
                uuid(id)?;
                uuid(reference)?;
                if *number > 9_007_199_254_740_991 { return Err(invalid_request()); }
                workspace.as_ref().map_or(Ok(()), WorkspaceContext::validate)
            }
            Self::PreprocessTrial { id, group, workspace, nm, view_step } => {
                if view_step.is_some_and(|step| !(1..=12).contains(&step)) { return Err(invalid_request()); }
                uuid(id)?;
                uuid(group)?;
                if let Some([lo, hi]) = nm {
                    if !lo.is_finite() || !hi.is_finite() || lo >= hi { return Err(invalid_request()); }
                }
                workspace.as_ref().map_or(Ok(()), WorkspaceContext::validate)
            }
            Self::ForegroundLayer { id, group, number, plan, reference, layer } => {
                uuid(id)?;
                uuid(group)?;
                if !(1..=2_147_483_647).contains(number)
                    || !matches!(plan.as_str(), "current" | "A" | "B" | "C")
                    || !matches!(reference.as_str(), "current" | "A" | "B" | "C")
                    || !matches!(layer.as_str(), "input" | "mask" | "reasons" | "difference") {
                    return Err(invalid_request());
                }
                Ok(())
            }
            Self::SamTrial { id, group, workspace } => {
                uuid(id)?;
                uuid(group)?;
                workspace.as_ref().map_or(Ok(()), WorkspaceContext::validate)
            }
            Self::BandTrial { id, group, workspace } => {
                uuid(id)?;
                uuid(group)?;
                if workspace.cube_id.is_none() { return Err(invalid_request()); }
                workspace.validate()
            }
            Self::SpatialPreview { id, preview_id, number } => {
                uuid(id)?;
                uuid(preview_id)?;
                if *number == 0 { return Err(invalid_request()); }
                Ok(())
            }
            Self::DataProfile { id, profile_id } => { uuid(id)?; uuid(profile_id) }
            Self::DataProfilePlot { id, profile_id, name } => {
                uuid(id)?;
                uuid(profile_id)?;
                let is_annotation = name.strip_prefix("annotation_")
                    .and_then(|rest| rest.strip_suffix(".png"))
                    .is_some_and(|digits| digits.len() == 3 && digits.bytes().all(|b| b.is_ascii_digit()));
                if !is_annotation && !matches!(name.as_str(), "mean_curves.png" | "band_separability.png"
                    | "processed_mean_curves.png" | "processed_band_separability.png") {
                    return Err(invalid_request());
                }
                Ok(())
            }
            Self::DataProfileExport { id, profile_id, destination } => {
                uuid(id)?;
                uuid(profile_id)?;
                let path = std::path::Path::new(destination);
                if !path.is_absolute() || path.extension().and_then(|v| v.to_str()) != Some("html") {
                    return Err(invalid_request());
                }
                Ok(())
            }
            Self::ExperimentResult { id, task_id } => { uuid(id)?; uuid(task_id) }
            Self::ExperimentPlot { id, task_id, name } | Self::ArchivedExperimentPlot { id, experiment_id: task_id, name } => {
                uuid(id)?; uuid(task_id)?;
                if !["train_input.png","train_processed.png","test_input.png","test_processed.png","wavelength_importance.png","regression_scatter.png","regression_residuals.png"].contains(&name.as_str()) { return Err(invalid_request()); }
                Ok(())
            }
            Self::ExperimentExport { id, task_id, kind, destination } | Self::ArchivedExperimentExport { id, experiment_id: task_id, kind, destination } => {
                uuid(id)?; uuid(task_id)?;
                let expected = match kind.as_str() { "report" => "html", "bundle" => "zip", _ => return Err(invalid_request()) };
                let path = std::path::Path::new(destination);
                if !path.is_absolute() || path.extension().and_then(|v|v.to_str()) != Some(expected) { return Err(invalid_request()); }
                Ok(())
            }
            Self::ExperimentTask { id, task_id, action } => {
                uuid(id)?;
                uuid(task_id)?;
                if !["get", "cancel"].contains(&action.as_str()) { return Err(invalid_request()); }
                Ok(())
            }
            Self::Study { id, study_id, action } => {
                uuid(id)?;
                uuid(study_id)?;
                if !["get", "result", "cancel"].contains(&action.as_str()) { return Err(invalid_request()); }
                Ok(())
            }
            Self::ForegroundProbe { id } => uuid(id),
            Self::SessionObjects { id, body } => {
                uuid(id)?;
                uuid(&body.project_id)?;
                if body.search.as_ref().is_some_and(|q| q.chars().count() > 128)
                    || body.offset.unwrap_or(0) > 1_000_000
                    || body.bring.as_ref().is_some_and(|s| s.len()!=64 || !s.bytes().all(|b| b.is_ascii_hexdigit()))
                    || body.vote.as_ref().is_some_and(|s| s.chars().count()>12)
                    || body.group.as_ref().is_some_and(|s| s.chars().count()>13) {
                    return Err(invalid_request());
                }
                Ok(())
            }
            Self::CancelRequest { id, request_id } | Self::GetRequest { id, request_id } => {
                uuid(id)?;
                uuid(request_id)
            }
            Self::StartAnnotation { id, request_id, cube_ids, mode } => {
                uuid(id)?;
                uuid(request_id)?;
                if cube_ids.is_empty() || !["per_image", "all"].contains(&mode.as_str()) {
                    return Err(invalid_request());
                }
                let mut seen = std::collections::HashSet::new();
                for cube in cube_ids {
                    uuid(cube)?;
                    if !seen.insert(cube) { return Err(invalid_request()); }
                }
                Ok(())
            }
            Self::AnnotationTask { id, task_id, action, after, limit, version, request_id, mode, authorization_id } => {
                uuid(id)?; uuid(task_id)?;
                if let Some(grant) = authorization_id { uuid(grant)?; }
                if authorization_id.is_some() && action != "prepare" { return Err(invalid_request()); }
                match action.as_str() {
                    "get" | "cancel" if after.is_none() && limit.is_none() && version.is_none() && request_id.is_none() && mode.is_none() => Ok(()),
                    "items" if request_id.is_none() && mode.is_none() && *version != Some(0) => page_limit(limit, 100),
                    "prepare" if after.is_none() && limit.is_none() && version.is_none() && mode.is_none() => {
                        uuid(request_id.as_deref().ok_or_else(invalid_request)?)
                    }
                    "focus" | "blur" if after.is_none() && limit.is_none() && version.is_none() && mode.is_none() && request_id.is_none() => Ok(()),
                    "retry" if after.is_none() && limit.is_none() && version.is_none() => {
                        uuid(request_id.as_deref().ok_or_else(invalid_request)?)?;
                        if mode.as_deref().is_some_and(|m| m != "failed" && m != "remaining") { return Err(invalid_request()); }
                        Ok(())
                    }
                    _ => Err(invalid_request()),
                }
            }
            Self::CheckBatchPrepare {
                id,
                dataset_version_id,
            } => {
                uuid(id)?;
                if let Some(version) = dataset_version_id {
                    uuid(version)?;
                }
                Ok(())
            }
            Self::CreateSession {
                project_id,
                scope,
                request_id,
                partial_confirmation_token,
            } => {
                if let Some(project) = project_id { uuid(project)?; }
                if let Some(SessionScope::DatasetVersion { dataset_version_id }) = scope {
                    uuid(dataset_version_id)?;
                }
                if let Some(id) = request_id {
                    uuid(id)?;
                }
                bounded_text(partial_confirmation_token, 4096)
            }
            Self::PreflightSession { dataset_version_id } => uuid(dataset_version_id),
            Self::ArchiveSession { id } => uuid(id),
            Self::ListSessions { query } => {
                if query
                    .kind
                    .as_ref()
                    .is_some_and(|k| k != "global" && k != "dataset_version")
                {
                    return Err(invalid_request());
                }
                if let Some(id) = &query.dataset_version_id {
                    uuid(id)?;
                }
                page_limit(&query.limit, 50)?;
                bounded_text(&query.cursor, 4096)
            }
            Self::GetSteps { id } | Self::GetSession { id } | Self::ActivateSession { id }
            | Self::AutomaticProgress { id } => uuid(id),
            Self::ListMembers { id, limit, .. } => {
                uuid(id)?;
                page_limit(limit, 100)
            }
            Self::GetHistory {
                id,
                before,
                after,
                limit,
            } => {
                uuid(id)?;
                page_limit(limit, 100)?;
                if before.is_some() && after.is_some() {
                    return Err(invalid_request());
                }
                Ok(())
            }
            Self::SelectCube { id, cube_id } => {
                uuid(id)?;
                if let Some(cube) = cube_id {
                    uuid(cube)?;
                }
                Ok(())
            }
            Self::GetRuntime {} => Ok(()),
            Self::SendMessage { id, body } => {
                if let MessageBody::Content { references, operator_prompt, sampling_cubes, sampling_stamp, .. } = body {
                    if let Some(stamp) = sampling_stamp {
                        if stamp.len() != 64 || !stamp.bytes().all(|b| b.is_ascii_hexdigit()) {
                            return Err(invalid_request());
                        }
                    }
                    if let Some(ids) = sampling_cubes {
                        if ids.is_empty() || ids.len() > 1000 || operator_prompt.is_some() || references.is_some() {
                            return Err(invalid_request());
                        }
                        for cube in ids { uuid(cube)?; }
                    }
                    check_pins(references)?;
                    if references.is_some() && operator_prompt.is_some() { return Err(invalid_request()); }
                }
                uuid(id)?;
                let request_id = match body {
                    MessageBody::Recovery { request_id, recover_request_id } => {
                        uuid(request_id)?;
                        uuid(recover_request_id)?;
                        if request_id == recover_request_id { return Err(invalid_request()); }
                        return Ok(());
                    }
                    MessageBody::Content { request_id, .. }
                    | MessageBody::Answer { request_id, .. }
                    | MessageBody::Plan { request_id, .. }
                    | MessageBody::UiAction { request_id, .. } => request_id,
                };
                if let Some(id) = request_id {
                    uuid(id)?;
                }
                match body {
                    MessageBody::Recovery { .. } => Ok(()),
                    MessageBody::Content { content, .. } if content.trim().is_empty() => {
                        Err(invalid_request())
                    }
                    MessageBody::Content { operator_prompt: Some(reference), workspace, .. } => {
                        if workspace.is_some() { return Err(invalid_request()); }
                        uuid(&reference.prompt_id)?;
                        uuid(&reference.verification_id)
                    }
                    MessageBody::Content {
                        workspace: Some(workspace),
                        ..
                    } => workspace.validate(),
                    MessageBody::Answer { check_id, .. } => uuid(check_id),
                    MessageBody::UiAction { ui_action, workspace, request_id } => {
                        ui_action.validate()?;
                        match (ui_action, workspace) {
                            (UiAction::BandTrialApply { .. } | UiAction::BandTrialSelect { .. } | UiAction::BandValidationStart { .. }, Some(w))
                                if request_id.is_some() && w.band_canvas.is_some() && w.canvas_detached != Some(true) => w.validate(),
                            (UiAction::BandTrialApply { .. } | UiAction::BandTrialSelect { .. } | UiAction::BandValidationStart { .. }, _) | (_, Some(_)) =>
                                Err(invalid_request()),
                            _ => Ok(()),
                        }
                    }
                    MessageBody::Plan {
                        plan_id,
                        action,
                        step_ref,
                        reason,
                        ..
                    } => {
                        uuid(plan_id)?;
                        let valid = match action {
                            PlanAction::Approve => step_ref.is_none() && reason.is_none(),
                            PlanAction::Reject => {
                                step_ref.is_none()
                                    && reason.as_ref().is_some_and(|r| !r.trim().is_empty())
                            }
                            PlanAction::Skip | PlanAction::Rollback => {
                                step_ref.is_some_and(|n| n >= 1)
                                    && reason.as_ref().is_some_and(|r| !r.trim().is_empty())
                            }
                        };
                        if valid {
                            Ok(())
                        } else {
                            Err(invalid_request())
                        }
                    }
                    _ => Ok(()),
                }
            }
        }
    }
    pub fn destination(&self, port: u16) -> Result<(Url, Method, Option<Value>), ForwardError> {
        self.validate()?;
        let (path, method, body) = match self {
            Self::Extractions { action, body } => (format!("/api/v1/agent/extractions/{action}"),if action=="methods" {Method::GET}else{Method::POST},body.clone()),
            Self::SpectralTableDownload { table_id, filename, .. } =>
                (format!("/api/v1/agent/spectral-tables/{table_id}/files/{filename}"),Method::GET,None),
            Self::ExplorationList { .. } => ("/api/exploration".into(), Method::GET, None),
            Self::ExplorationReportLocation { run_id } => (format!("/api/exploration/{run_id}/report-location"), Method::GET, None),
            Self::ExplorationDetail { run_id } => (format!("/api/exploration/{run_id}"), Method::GET, None),
            Self::ExplorationCancel { run_id } => (format!("/api/exploration/{run_id}/cancel"), Method::POST, None),
            Self::ExplorationStart { table_id, session_id, user_note, max_steps, cv_folds, evaluate_holdout, draft_revision } => (
                "/api/exploration/start".into(), Method::POST, Some(serde_json::json!({
                    "table_id":table_id, "session_id":session_id, "user_note":user_note, "max_steps":max_steps, "cv_folds":cv_folds,
                    "evaluate_holdout":evaluate_holdout, "draft_revision":draft_revision
                }))),
            Self::SpectralTables { action, body } => if action == "list" {
                ("/api/v1/agent/spectral-tables".into(), Method::GET, None)
            } else { (format!("/api/v1/agent/spectral-tables/{action}"), Method::POST, body.clone()) },
            Self::ListProjects {} => ("/api/v1/agent/projects".into(), Method::GET, None),
            Self::ProjectsOverview {} => ("/api/v1/agent/projects/overview".into(), Method::GET, None),
            Self::ProjectResults { project_id, .. } => (format!("/api/v1/agent/projects/{project_id}/results"), Method::GET, None),
            Self::ProjectResult { project_id, kind, id } => (format!("/api/v1/agent/projects/{project_id}/results/{kind}/{id}"), Method::GET, None),
            Self::ProjectResultPlot { project_id, kind, id, name } => (format!("/api/v1/agent/projects/{project_id}/results/{kind}/{id}/plots/{name}"), Method::GET, None),
            Self::InferenceReportLocation { id, model_id, run_id } => (
                format!("/api/v1/agent/sessions/{id}/experiment-history/{model_id}/inferences/{run_id}/report-location"), Method::GET, None),
            Self::LocalExchange { id, body } => (format!("/api/v1/agent/sessions/{id}/local-exchanges"), Method::POST, Some(body.clone())),
            Self::CreateProject { name, output_root } => ("/api/v1/agent/projects".into(), Method::POST, Some(match output_root {
                Some(path) => json!({"name":name,"output_root":path}),
                None => json!({"name":name}),
            })),
            Self::SelectProject { project_id } => (format!("/api/v1/agent/projects/{project_id}/current"), Method::PUT, None),
            Self::ProjectDeletionPreview { project_id } => (format!("/api/v1/agent/projects/{project_id}/deletion-preview"), Method::GET, None),
            Self::DeleteProject { project_id, confirm_name, confirmation_token } => (format!("/api/v1/agent/projects/{project_id}/delete"), Method::POST,
                Some(json!({"confirm_name":confirm_name,"confirmation_token":confirmation_token}))),
            Self::ProjectMigrationPreview {} => ("/api/v1/agent/projects/migration-preview".into(), Method::GET, None),
            Self::OperatorPrompts { id, action, prompt_id, body, .. } => {
                let base = format!("/api/v1/agent/sessions/{id}/operator-prompts");
                match action.as_str() {
                    "preview" => (base, Method::POST, body.clone()),
                    "verify" => (format!("{base}/{}/verify", prompt_id.as_ref().ok_or_else(invalid_request)?), Method::POST, body.clone()),
                    "get" => (format!("{base}/{}", prompt_id.as_ref().ok_or_else(invalid_request)?), Method::GET, None),
                    _ => (base, Method::GET, None),
                }
            },
            Self::RegressionPlan { id } => (
                format!("/api/v1/agent/sessions/{id}/regression-plan"), Method::GET, None),
            Self::PreprocessingEditor { id, .. } => (
                format!("/api/v1/agent/sessions/{id}/preprocessing-editor"), Method::GET, None),
            Self::InferenceHistory { id, model_id } => (format!("/api/v1/agent/sessions/{id}/experiment-history/{model_id}/inferences"),Method::GET,None),
            Self::RegionVote { id, model_id, run_id, file_index, expected } => (
                format!("/api/v1/agent/sessions/{id}/experiment-history/{model_id}/inferences/{run_id}/region-votes/{file_index}"),
                if expected.is_some() { Method::POST } else { Method::GET },
                expected.as_ref().map(|key| json!({"expected":key}))),
            Self::RegionVoteExport { id, model_id, run_id, file_index, .. } => (
                format!("/api/v1/agent/sessions/{id}/experiment-history/{model_id}/inferences/{run_id}/region-votes/{file_index}/export"),Method::GET,None),
            Self::InferenceTask { id, model_id, run_id, action } => {
                let base=format!("/api/v1/agent/sessions/{id}/experiment-history/{model_id}/inferences/{run_id}");
                let (suffix, method) = match action.as_str() {
                    "cancel" => ("/cancel", Method::POST),
                    "result" => ("/result", Method::GET),
                    "focus" => ("/focus", Method::POST),
                    _ => ("", Method::GET),
                };
                (format!("{base}{suffix}"),method,None)
            }
            Self::InferencePlot { id, model_id, run_id, file_index, .. } => (format!("/api/v1/agent/sessions/{id}/experiment-history/{model_id}/inferences/{run_id}/plots/{file_index}"),Method::GET,None),
            Self::InferenceExport { id, model_id, run_id, .. } => (format!("/api/v1/agent/sessions/{id}/experiment-history/{model_id}/inferences/{run_id}/export"),Method::GET,None),
            Self::PrepareInferenceReport { id, model_id, run_id } => (
                format!("/api/v1/agent/sessions/{id}/experiment-history/{model_id}/inferences/{run_id}/report"),
                Method::POST, None),
            Self::ExperimentHistory { id, .. } => (format!("/api/v1/agent/sessions/{id}/experiment-history"), Method::GET, None),
            Self::PairingView { id, .. } => (format!("/api/v1/agent/sessions/{id}/pairing-view"), Method::GET, None),
            Self::PairingFile { id, preview_id, index, kind } => (
                format!("/api/v1/agent/sessions/{id}/pairing-view/{preview_id}/files/{index}/{kind}"), Method::GET, None),
            Self::SelectExperiment { id, experiment_id } => (format!("/api/v1/agent/sessions/{id}/experiment-history/selection"), Method::POST, Some(json!({"experiment_id":experiment_id}))),
            Self::CompareExperiments { id, first_id, second_id } => (format!("/api/v1/agent/sessions/{id}/experiment-history/comparison"), Method::POST, Some(json!({"first_id":first_id,"second_id":second_id}))),
            Self::ExperimentImageErrors { id, experiment_id, role, project } => {
                let base = if *project {
                    format!("/api/v1/agent/projects/{id}/results/experiment")
                } else {
                    format!("/api/v1/agent/sessions/{id}/experiment-history")
                };
                (format!("{base}/{experiment_id}/image-errors/{role}"), Method::GET, None)
            }
            Self::ArchivedExperimentResult { id, experiment_id } => (format!("/api/v1/agent/sessions/{id}/experiment-history/{experiment_id}/result"), Method::GET, None),
            Self::ArchivedExperimentPlot { id, experiment_id, name } => (format!("/api/v1/agent/sessions/{id}/experiment-history/{experiment_id}/plots/{name}"), Method::GET, None),
            Self::ArchivedExperimentExport { id, experiment_id, kind, .. } => (format!("/api/v1/agent/sessions/{id}/experiment-history/{experiment_id}/export/{kind}"), Method::GET, None),
            Self::BandValidation { id, reference, number, workspace, review } =>
                (format!("/api/v1/agent/sessions/{id}/band-validations/{reference}/{number}"), Method::POST, Some(json!({"workspace":workspace,"review":review}))),
            Self::PreprocessTrial { id, group, workspace, nm, view_step } =>
                (format!("/api/v1/agent/sessions/{id}/preprocess-trials/{group}"), Method::POST, Some(json!({"workspace":workspace,"nm":nm,"view_step":view_step}))),
            Self::ForegroundLayer { id, group, number, plan, reference, layer } =>
                (format!("/api/v1/agent/sessions/{id}/foreground-trials/{group}"), Method::POST,
                 Some(json!({"number":number,"plan":plan,"reference":reference,"layer":layer}))),
            Self::SamTrial { id, group, workspace } =>
                (format!("/api/v1/agent/sessions/{id}/sam-trials/{group}"), Method::POST, Some(json!({"workspace":workspace}))),
            Self::BandTrial { id, group, workspace } =>
                (format!("/api/v1/agent/sessions/{id}/band-trials/{group}"), Method::POST, Some(json!(workspace))),
            Self::SpatialPreview { id, preview_id, number } =>
                (format!("/api/v1/agent/sessions/{id}/spatial-preview/{preview_id}/{number}"), Method::GET, None),
            Self::DataProfile { id, profile_id } => (format!("/api/v1/agent/sessions/{id}/data-profiles/{profile_id}"), Method::GET, None),
            Self::DataProfilePlot { id, profile_id, name } => (format!("/api/v1/agent/sessions/{id}/data-profiles/{profile_id}/plots/{name}"), Method::GET, None),
            Self::DataProfileExport { id, profile_id, .. } => (format!("/api/v1/agent/sessions/{id}/data-profiles/{profile_id}/export/report"), Method::GET, None),
            Self::ExperimentResult { id, task_id } => (format!("/api/v1/agent/sessions/{id}/experiments/{task_id}/result"), Method::GET, None),
            Self::ExperimentPlot { id, task_id, name } => (format!("/api/v1/agent/sessions/{id}/experiments/{task_id}/plots/{name}"), Method::GET, None),
            Self::ExperimentExport { id, task_id, kind, .. } => (format!("/api/v1/agent/sessions/{id}/experiments/{task_id}/export/{kind}"), Method::GET, None),
            Self::ExperimentTask { id, task_id, action } => {
                let base = format!("/api/v1/agent/sessions/{id}/experiments/{task_id}");
                if action == "cancel" { (format!("{base}/cancel"), Method::POST, None) }
                else { (base, Method::GET, None) }
            }
            Self::Study { id, study_id, action } => {
                let base = format!("/api/v1/agent/sessions/{id}/studies/{study_id}");
                match action.as_str() {
                    "get" => (base, Method::GET, None),
                    "result" => (format!("{base}/result"), Method::GET, None),
                    "cancel" => (format!("{base}/cancel"), Method::POST, None),
                    _ => return Err(invalid_request()),
                }
            }
            Self::ForegroundProbe { id } => (format!("/api/v1/agent/sessions/{id}/foreground-probe"), Method::GET, None),
            Self::StartAnnotation { id, request_id, cube_ids, mode } => (
                format!("/api/v1/agent/sessions/{id}/annotation-flow"), Method::POST,
                Some(json!({"request_id": request_id, "cube_ids": cube_ids, "mode": mode})),
            ),
            Self::AnnotationTask { id, task_id, action, request_id, mode, authorization_id, .. } => {
                let base = format!("/api/v1/agent/sessions/{id}/batch-prepare/{task_id}");
                match action.as_str() {
                    "get" => (base, Method::GET, None),
                    "items" => (format!("{base}/items"), Method::GET, None),
                    "cancel" => (format!("{base}/cancel"), Method::POST, None),
                    "prepare" => {
                        let mut body = json!({"request_id":request_id});
                        if let Some(grant) = authorization_id { body["authorization_id"] = json!(grant); }
                        (format!("/api/v1/agent/sessions/{id}/annotation-flow/{task_id}/prepare"), Method::POST, Some(body))
                    },
                    "focus" | "blur" => (format!("/api/v1/agent/sessions/{id}/annotation-flow/{task_id}/{action}"), Method::POST, None),
                    "retry" => (format!("{base}/retry"), Method::POST, Some(json!({"request_id":request_id, "mode":mode.as_deref().unwrap_or("failed")}))),
                    _ => return Err(invalid_request()),
                }
            }
            Self::CheckBatchPrepare {
                id,
                dataset_version_id,
            } => (
                format!("/api/v1/agent/sessions/{id}/batch-prepare/check"),
                Method::POST,
                Some(
                    dataset_version_id
                        .as_ref()
                        .map_or_else(|| json!({}), |v| json!({"dataset_version_id":v})),
                ),
            ),
            Self::CreateSession {
                project_id,
                scope,
                request_id,
                partial_confirmation_token,
            } => {
                let mut value = json!({});
                if let Some(project) = project_id { value["project_id"] = json!(project); }
                if let Some(scope) = scope {
                    value["scope"] = serde_json::to_value(scope).map_err(|_| invalid_request())?;
                }
                if let Some(id) = request_id {
                    value["request_id"] = json!(id);
                }
                if let Some(token) = partial_confirmation_token {
                    value["partial_confirmation_token"] = json!(token);
                }
                ("/api/v1/agent/sessions".into(), Method::POST, Some(value))
            }
            Self::PreflightSession { dataset_version_id } => (
                "/api/v1/agent/sessions/preflight".into(),
                Method::POST,
                Some(json!({"dataset_version_id":dataset_version_id})),
            ),
            Self::ListSessions { .. } => ("/api/v1/agent/sessions".into(), Method::GET, None),
            Self::SessionObjects { id, body } => (
                format!("/api/v1/agent/sessions/{id}/objects"), Method::POST,
                Some(json!({"project_id":body.project_id, "search":body.search.as_deref().unwrap_or(""),
                    "offset":body.offset.unwrap_or(0), "browse":body.browse.unwrap_or(false),
                    "bring":body.bring, "group":body.group, "vote":body.vote, "region":body.region}))),
            Self::CancelRequest { id, request_id } => (
                format!("/api/v1/agent/sessions/{id}/requests/{request_id}/cancel"), Method::POST, None),
            Self::GetRequest { id, request_id } => (
                format!("/api/v1/agent/sessions/{id}/requests/{request_id}"), Method::GET, None),
            Self::GetSession { id } => (format!("/api/v1/agent/sessions/{id}"), Method::GET, None),
            Self::AutomaticProgress { id } => (format!("/api/v1/agent/sessions/{id}/automatic"), Method::GET, None),
            Self::ActivateSession { id } => (format!("/api/v1/agent/sessions/{id}/activate"), Method::POST, None),
            Self::ListMembers { id, .. } => (
                format!("/api/v1/agent/sessions/{id}/members"),
                Method::GET,
                None,
            ),
            Self::GetHistory { id, .. } => (
                format!("/api/v1/agent/sessions/{id}/history"),
                Method::GET,
                None,
            ),
            Self::SelectCube { id, cube_id } => (
                format!("/api/v1/agent/sessions/{id}/selection"),
                Method::PATCH,
                Some(json!({"cube_id":cube_id})),
            ),
            Self::GetSteps { id } => (
                format!("/api/v1/agent/sessions/{id}/steps"),
                Method::GET,
                None,
            ),
            Self::GetRuntime {} => ("/api/v1/agent/runtime".into(), Method::GET, None),
            Self::ArchiveSession { id } => (
                format!("/api/v1/agent/sessions/{id}/archive"),
                Method::POST,
                None,
            ),
            Self::SendMessage { id, body } => (
                format!("/api/v1/agent/sessions/{id}/messages"),
                Method::POST,
                Some(serde_json::to_value(body).map_err(|_| invalid_request())?),
            ),
        };
        let mut url = fixed_url(port, &path)?;
        {
            let mut q = url.query_pairs_mut();
            match self {
                Self::ExplorationList { table_id: Some(id), .. } => { q.append_pair("table_id", id); }
                Self::ExplorationList { session_id: Some(id), .. } => { q.append_pair("session_id", id); }
                Self::ProjectResults { offset, limit, category, status, search, .. } => {
                    if let Some(v) = offset {q.append_pair("offset", &v.to_string());}
                    if let Some(v) = limit {q.append_pair("limit", &v.to_string());}
                    if let Some(v) = category {q.append_pair("category", v);}
                    if let Some(v) = status {q.append_pair("status", v);}
                    if let Some(v) = search {q.append_pair("search", v);}
                }
                Self::OperatorPrompts { cube_id: Some(cube), .. } => { q.append_pair("cube_id", cube); }
                Self::PreprocessingEditor { kind, cube_id, .. } => {
                    q.append_pair("kind", kind);
                    if let Some(cube) = cube_id { q.append_pair("cube_id", cube); }
                }
                Self::AnnotationTask { action, after, limit, version, .. } if action == "items" => {
                    if let Some(v) = after { q.append_pair("after", &v.to_string()); }
                    if let Some(v) = limit { q.append_pair("limit", &v.to_string()); }
                    if let Some(v) = version { q.append_pair("version", &v.to_string()); }
                }
                Self::InferencePlot { kind, .. } => {
                    if let Some(value)=kind { q.append_pair("kind",value); }
                }
                Self::RegionVoteExport { expected, .. } => { q.append_pair("expected",expected); }
                Self::PairingView { preview_id, section, offset, limit, search, role, label, .. } => {
                    q.append_pair("section", section);
                    q.append_pair("offset", &offset.to_string());
                    q.append_pair("limit", &limit.to_string());
                    for (key, value) in [("preview_id", preview_id), ("search", search), ("role", role), ("label", label)] {
                        if let Some(value) = value { q.append_pair(key, value); }
                    }
                }
                Self::ExperimentHistory { offset, limit, .. } => {
                    q.append_pair("offset", &offset.unwrap_or(0).to_string());
                    q.append_pair("limit", &limit.unwrap_or(20).to_string());
                }
                Self::ListSessions { query } => {
                    if let Some(v) = &query.kind {
                        q.append_pair("kind", v);
                    }
                    if let Some(v) = &query.dataset_version_id {
                        q.append_pair("dataset_version_id", v);
                    }
                    if let Some(v) = &query.cursor {
                        q.append_pair("cursor", v);
                    }
                    if let Some(v) = query.limit {
                        q.append_pair("limit", &v.to_string());
                    }
                }
                Self::ListMembers { after, limit, .. } => {
                    if let Some(v) = after {
                        q.append_pair("after", &v.to_string());
                    }
                    if let Some(v) = limit {
                        q.append_pair("limit", &v.to_string());
                    }
                }
                Self::GetHistory {
                    before,
                    after,
                    limit,
                    ..
                } => {
                    if let Some(v) = before {
                        q.append_pair("before", &v.to_string());
                    }
                    if let Some(v) = after {
                        q.append_pair("after", &v.to_string());
                    }
                    if let Some(v) = limit {
                        q.append_pair("limit", &v.to_string());
                    }
                }
                _ => {}
            }
        }
        if url.query() == Some("") {
            url.set_query(None);
        }
        Ok((url, method, body))
    }
}

pub(crate) fn fixed_url(port: u16, path: &str) -> Result<Url, ForwardError> {
    let mut url = Url::parse("http://127.0.0.1/")
        .map_err(|_| ForwardError::new("TRANSPORT", "本机地址构造失败"))?;
    if port == 0 || url.set_port(Some(port)).is_err() {
        return Err(ForwardError::new("TRANSPORT", "握手端口非法"));
    }
    url.set_path(path);
    Ok(url)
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

pub fn parse_sse(text: &str) -> Result<Value, ForwardError> {
    fn flush(
        events: &mut Vec<Value>,
        event: &mut Option<String>,
        data: &mut Vec<String>,
    ) -> Result<(), ForwardError> {
        if data.is_empty() {
            *event = None;
            return Ok(());
        }
        let name = event
            .take()
            .ok_or_else(|| ForwardError::new("INVALID_BODY", "SSE 事件缺少类型"))?;
        if !matches!(
            name.as_str(),
            "step" | "clarify" | "human_check" | "plan" | "workspace" | "done" | "error" | "progress"
                | "reply_delta" | "round_state"
        ) {
            return Err(ForwardError::new("INVALID_BODY", "SSE 事件类型非法"));
        }
        let value: Value = serde_json::from_str(&data.join("\n"))
            .map_err(|_| ForwardError::new("INVALID_BODY", "SSE 数据不是有效JSON"))?;
        if !value.is_object() {
            return Err(ForwardError::new("INVALID_BODY", "SSE 数据必须为对象"));
        }
        if matches!(name.as_str(), "reply_delta" | "round_state") {
            let fields = value.as_object().ok_or_else(invalid_request)?;
            let valid = fields.len() == 2
                && value["seq"].as_u64().is_some_and(|n| n <= 9_007_199_254_740_991)
                && if name == "reply_delta" {
                    value["text"].as_str().is_some_and(|s| !s.is_empty() && s.chars().count() <= 200)
                } else {
                    matches!(value["state"].as_str(), Some("process" | "answer"))
                };
            if !valid {
                return Err(ForwardError::new("INVALID_BODY", "SSE 回复增量非法"));
            }
        }
        if name == "progress" && (!value.get("phase").and_then(Value::as_str)
            .is_some_and(|phase| ["model", "tool"].contains(&phase))
            || value.as_object().is_some_and(|fields| fields.keys().any(|key| !["phase", "tool", "activity"].contains(&key.as_str())))
            || value.get("activity").is_some_and(|v| !matches!(v.as_str(), Some("compatibility" | "center_replay")))
            || value.get("tool").is_some_and(|tool| !tool.is_string())) {
            return Err(ForwardError::new("INVALID_BODY", "SSE 阶段非法"));
        }
        if name == "workspace" {
            let object = value.as_object().ok_or_else(invalid_request)?;
            if object.keys().any(|key| {
                ![
                    "cube_id",
                    "gesture_ref",
                    "display_name",
                    "stage",
                    "revision",
                ]
                .contains(&key.as_str())
            }) || !value
                .get("cube_id")
                .and_then(Value::as_str)
                .is_some_and(|cube| uuid(cube).is_ok())
                || value
                    .get("gesture_ref")
                    .is_some_and(|gesture| !gesture.as_str().is_some_and(gesture_reference))
                || value
                    .get("display_name")
                    .is_some_and(|name| !name.is_string())
                || value.get("stage").is_some_and(|stage| {
                    !stage
                        .as_str()
                        .is_some_and(|value| ["annotation", "preprocess"].contains(&value))
                })
                || value
                    .get("revision")
                    .is_some_and(|revision| revision.as_u64().is_none())
            {
                return Err(ForwardError::new("INVALID_BODY", "SSE 工作区引用非法"));
            }
        }
        events.push(json!({"event":name,"data":value}));
        data.clear();
        Ok(())
    }
    let (mut events, mut event, mut data) = (Vec::new(), None, Vec::new());
    for line in text.split('\n') {
        let line = line.strip_suffix('\r').unwrap_or(line);
        if line.is_empty() {
            flush(&mut events, &mut event, &mut data)?;
            continue;
        }
        if let Some((field, value)) = line.split_once(':') {
            let value = value.strip_prefix(' ').unwrap_or(value);
            match field {
                "event" => event = Some(value.to_owned()),
                "data" => data.push(value.to_owned()),
                _ => {}
            }
        }
    }
    flush(&mut events, &mut event, &mut data)?;
    Ok(json!({"events":events}))
}

fn reject_sensitive(bytes: &[u8], secrets: &[&str]) -> Result<(), ForwardError> {
    if secrets.iter().any(|secret| {
        !secret.is_empty()
            && bytes
                .windows(secret.len())
                .any(|part| part == secret.as_bytes())
    }) {
        return Err(ForwardError::new(
            "SENSITIVE_RESPONSE",
            "响应包含敏感信息，已拒绝转发",
        ));
    }
    Ok(())
}

fn reject_sensitive_value(value: &Value, secrets: &[&str]) -> Result<(), ForwardError> {
    match value {
        Value::String(text) => reject_sensitive(text.as_bytes(), secrets),
        Value::Array(items) => items
            .iter()
            .try_for_each(|item| reject_sensitive_value(item, secrets)),
        Value::Object(fields) => fields.iter().try_for_each(|(key, item)| {
            reject_sensitive(key.as_bytes(), secrets)?;
            reject_sensitive_value(item, secrets)
        }),
        _ => Ok(()),
    }
}

// Shared only by the two fixed domain forwarders, never exposed as an IPC proxy.
pub(crate) fn forward_http(
    identity: &Handshake,
    url: Url,
    method: Method,
    body: Option<Value>,
    sse: bool,
    secrets: &[&str],
) -> Result<Value, ForwardError> {
    forward_http_scoped(identity, url, method, body, sse, (secrets, &[]))
}

// Large sampled tables carry per-pixel evidence. Only these local draft operations
// need a longer read deadline while the engine verifies and freezes the split.
fn table_draft_timeout(body: Option<&Value>) -> Option<Duration> {
    match body?.pointer("/ui_action/kind")?.as_str()? {
        "csv_start_training" | "csv_group_split" => Some(Duration::from_secs(15 * 60)),
        _ => None,
    }
}

// Project paths must be visible in successful settings responses. They remain
// forbidden in error envelopes; credentials keep the stronger all-response rule.
pub(crate) fn forward_http_scoped(
    identity: &Handshake,
    url: Url,
    method: Method,
    body: Option<Value>,
    sse: bool,
    protected: (&[&str], &[&str]),
) -> Result<Value, ForwardError> {
    let (secrets, error_secrets) = protected;
    // Native CSV workflows carry row metadata and may run over many source files.
    // Identity/structure checks still apply; dataset size is not a transport cap.
    let csv_workflow = ["/api/v1/agent/extractions/", "/api/v1/agent/spectral-tables/"]
        .iter().any(|prefix| url.path()==prefix.trim_end_matches('/') || url.path().starts_with(prefix));
    let client = crate::http_client::shared(if csv_workflow { "csv-workflow" } else { "agent" }, || {
        let builder = Client::builder()
        .no_proxy()
        .redirect(reqwest::redirect::Policy::none())
        .connect_timeout(Duration::from_millis(500));
        if csv_workflow { builder } else { builder.timeout(Duration::from_secs(300)) }
    })
        .map_err(|_| ForwardError::new("TRANSPORT", "本机请求初始化失败"))?;
    // Preparing an extraction verifies every source before acknowledging it.
    // The blocking CSV client otherwise defaults to 30 seconds.
    let preparing = url.path() == "/api/v1/agent/extractions/prepare";
    let mut outgoing = client.request(method, url).bearer_auth(identity.token());
    if preparing {
        outgoing = outgoing.timeout(Duration::from_secs(300));
    } else if sse {
        if let Some(timeout) = table_draft_timeout(body.as_ref()) {
            outgoing = outgoing.timeout(timeout);
        }
    }
    if let Some(body) = body {
        outgoing = outgoing.json(&body);
    }
    let response = outgoing.send().map_err(|error| {
        if preparing && error.is_timeout() {
            ForwardError::new("EXTRACTION_TIMEOUT", "采样请求等待超时，请核对采样状态")
        } else {
            ForwardError::new("TRANSPORT", "数据引擎请求失败或超时")
        }
    })?;
    let header = |key| response.headers().get(key).and_then(|v| v.to_str().ok());
    // Identity MUST precede status, limits and body parsing, even on errors.
    if header("X-SpectrumAgent-Boot-Id") != Some(identity.boot_id.as_str())
        || header("X-SpectrumAgent-Pid") != Some(identity.pid.to_string().as_str())
    {
        return Err(ForwardError::new(
            "DATASET_IDENTITY_MISMATCH",
            "响应与本代引擎身份不匹配",
        ));
    }
    if !csv_workflow && response
        .content_length()
        .is_some_and(|n| n > MAX_RESPONSE_BYTES)
    {
        return Err(ForwardError::new("RESPONSE_TOO_LARGE", "响应超过8MiB上限"));
    }
    let status = response.status();
    if sse
        && status.is_success()
        && !header("Content-Type").is_some_and(|v| v.split(';').next() == Some("text/event-stream"))
    {
        return Err(ForwardError::new("INVALID_BODY", "响应不是SSE流"));
    }
    let mut bytes = Vec::new();
    response
        .take(if csv_workflow { u64::MAX } else { MAX_RESPONSE_BYTES + 1 })
        .read_to_end(&mut bytes)
        .map_err(|_| ForwardError::new("TRANSPORT", "读取响应失败"))?;
    if !csv_workflow && bytes.len() as u64 > MAX_RESPONSE_BYTES {
        return Err(ForwardError::new("RESPONSE_TOO_LARGE", "响应超过8MiB上限"));
    }
    let secrets: Vec<&str> = std::iter::once(identity.token())
        .chain(secrets.iter().copied())
        .chain(
            error_secrets
                .iter()
                .copied()
                .filter(|_| !status.is_success()),
        )
        .collect();
    reject_sensitive(&bytes, &secrets)?;
    let value = if sse && status.is_success() {
        parse_sse(
            std::str::from_utf8(&bytes)
                .map_err(|_| ForwardError::new("INVALID_BODY", "SSE 编码非法"))?,
        )?
    } else {
        serde_json::from_slice(&bytes)
            .map_err(|_| ForwardError::new("INVALID_BODY", "响应不是有效JSON"))?
    };
    reject_sensitive_value(&value, &secrets)?;
    reject_sensitive(
        &serde_json::to_vec(&value)
            .map_err(|_| ForwardError::new("INVALID_BODY", "响应无法序列化"))?,
        &secrets,
    )?;
    if !status.is_success() {
        let mut error = serde_json::from_value::<ForwardError>(value)
            .unwrap_or_else(|_| ForwardError::new("HTTP_ERROR", "数据引擎返回错误"));
        error.status_code = Some(status.as_u16());
        return Err(error);
    }
    Ok(value)
}

fn copy_experiment_export(
    mut source: impl Read,
    mut target: impl std::io::Write,
    expected: Option<u64>,
    limit: Option<u64>,
    token: &str,
) -> Result<u64, ForwardError> {
    // Retain enough bytes to detect credentials spanning two chunks.
    let overlap = token.len().saturating_sub(1);
    let mut buf = vec![0; 64 * 1024 + overlap];
    let (mut prefix, mut total) = (0, 0u64);
    loop {
        let read = source.read(&mut buf[prefix..])
            .map_err(|_| ForwardError::new("TRANSPORT", "报告下载中断"))?;
        if read == 0 { break; }
        let end = prefix + read;
        total += read as u64;
        if limit.is_some_and(|size| total > size) || expected.is_some_and(|size| total > size) {
            return Err(ForwardError::new("INVALID_BODY", "报告下载超过预期大小或上限"));
        }
        reject_sensitive(&buf[..end], &[token])?;
        target.write_all(&buf[prefix..end])
            .map_err(|_| ForwardError::new("EXPORT_WRITE_FAILED", "无法写入导出文件"))?;
        prefix = overlap.min(end);
        buf.copy_within(end - prefix..end, 0);
    }
    if expected.is_some_and(|size| total != size) {
        return Err(ForwardError::new("INVALID_BODY", "报告下载不完整"));
    }
    Ok(total)
}

fn save_experiment_export(identity: &Handshake, url: Url, destination: &str, limit: Option<u64>) -> Result<Value, ForwardError> {
    use std::io::Write;
    let path = std::path::Path::new(destination);
    if path.exists() { return Err(ForwardError::new("EXPORT_DESTINATION_EXISTS", "保存位置已有文件，请选择新文件名")); }
    let client_key = if limit.is_some() { "experiment-report" } else { "experiment-bundle" };
    let response = crate::http_client::shared(client_key, || Client::builder().no_proxy().redirect(reqwest::redirect::Policy::none())
        .connect_timeout(Duration::from_secs(2)).timeout(limit.map(|_| Duration::from_secs(60))))
        .map_err(|_|ForwardError::new("TRANSPORT","无法初始化导出连接"))?
        .get(url).bearer_auth(identity.token()).send()
        .map_err(|_|ForwardError::new("TRANSPORT","无法读取实验报告"))?;
    let header = |key|response.headers().get(key).and_then(|v|v.to_str().ok());
    if header("X-SpectrumAgent-Boot-Id") != Some(identity.boot_id.as_str())
        || header("X-SpectrumAgent-Pid") != Some(identity.pid.to_string().as_str()) {
        return Err(ForwardError::new("SESSION_IDENTITY_MISMATCH","导出响应与当前引擎不一致"));
    }
    if !response.status().is_success() || header("Content-Type") != Some("application/octet-stream") {
        return Err(ForwardError::new("EXPERIMENT_EXPORT_FAILED","报告尚未就绪或产物校验失败，未写入文件"));
    }
    let expected = response.content_length();
    if expected.zip(limit).is_some_and(|(size, cap)| size > cap) {
        return Err(ForwardError::new("RESPONSE_TOO_LARGE","报告超过导出上限"));
    }
    let stamp = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)
        .map_err(|_|ForwardError::new("EXPORT_WRITE_FAILED","无法创建临时文件"))?.as_nanos();
    let temporary=path.with_extension(format!("{stamp}.part"));
    let mut file=std::fs::OpenOptions::new().write(true).create_new(true).open(&temporary)
        .map_err(|_|ForwardError::new("EXPORT_WRITE_FAILED","无法创建导出文件"))?;
    let saved = (|| {
        let bytes = copy_experiment_export(response, &mut file, expected, limit, identity.token())?;
        file.flush().and_then(|_| file.sync_all()).and_then(|_| std::fs::hard_link(&temporary, path))
            .map_err(|_| ForwardError::new("EXPORT_WRITE_FAILED","未完成保存，请选择新文件名；服务器产物保留"))?;
        Ok::<_, ForwardError>(bytes)
    })();
    drop(file);
    let _ = std::fs::remove_file(&temporary);
    Ok(json!({"saved": true, "bytes": saved?}))
}

pub fn forward(identity: &Handshake, request: &AgentRequest) -> Result<Value, ForwardError> {
    let (url, method, body) = request.destination(identity.port)?;
    if let AgentRequest::SpectralTableDownload { destination, .. } = request {
        return save_experiment_export(identity, url, destination, None);
    }
    if let AgentRequest::DataProfileExport { destination, .. } = request {
        return save_experiment_export(identity, url, destination, Some(32 * 1024 * 1024));
    }
    if let AgentRequest::ExperimentExport { destination, kind, .. } | AgentRequest::ArchivedExperimentExport { destination, kind, .. } = request {
        let limit = (kind == "report").then_some(16 * 1024 * 1024);
        return save_experiment_export(identity, url, destination, limit);
    }
    if let AgentRequest::InferenceExport { destination, .. } | AgentRequest::RegionVoteExport { destination, .. } = request {
        return save_experiment_export(identity, url, destination, None);
    }
    let mut result = forward_http(
        identity,
        url,
        method,
        body,
        matches!(request, AgentRequest::SendMessage { .. }),
        &[],
    )?;
    if matches!(request, AgentRequest::GetRuntime {}) {
        result["desktop_transport"] = json!({"protocol":1,"stream":true,"reply_delta":true,"annotation_actions":2});
    }
    Ok(result)
}

/// Deliver only complete, validated frames. UTF-8, secret scanning, identity,
/// response bounds and the engine generation gate also apply to live events.
pub fn forward_stream(
    identity: &Handshake,
    request: &AgentRequest,
    reply_delta: bool,
    mut on_event: impl FnMut(Value) -> Result<(), ForwardError>,
) -> Result<(), ForwardError> {
    if !matches!(request, AgentRequest::SendMessage { .. }) {
        return Err(invalid_request());
    }
    let (mut url, method, body) = request.destination(identity.port)?;
    url.query_pairs_mut().append_pair("progress", "true");
    let client = crate::http_client::shared("agent", || Client::builder().no_proxy()
        .redirect(reqwest::redirect::Policy::none())
        .connect_timeout(Duration::from_millis(500))
        .timeout(Duration::from_secs(300)))
        .map_err(|_| ForwardError::new("TRANSPORT", "本机请求初始化失败"))?;
    let mut outgoing = client.request(method, url).bearer_auth(identity.token());
    if let Some(timeout) = table_draft_timeout(body.as_ref()) {
        outgoing = outgoing.timeout(timeout);
    }
    if reply_delta {
        outgoing = outgoing.header("X-SpectrumAgent-Reply", "delta-v1");
    }
    let response = outgoing.json(&body).send()
        .map_err(|_| ForwardError::new("TRANSPORT", "数据引擎请求失败或超时"))?;
    let header = |key| response.headers().get(key).and_then(|v| v.to_str().ok());
    if header("X-SpectrumAgent-Boot-Id") != Some(identity.boot_id.as_str())
        || header("X-SpectrumAgent-Pid") != Some(identity.pid.to_string().as_str()) {
        return Err(ForwardError::new("DATASET_IDENTITY_MISMATCH", "响应与本代引擎身份不匹配"));
    }
    if response.content_length().is_some_and(|size| size > MAX_RESPONSE_BYTES) {
        return Err(ForwardError::new("RESPONSE_TOO_LARGE", "响应超过8MiB上限"));
    }
    let status = response.status();
    if status.is_success() && !header("Content-Type")
        .is_some_and(|value| value.split(';').next() == Some("text/event-stream")) {
        return Err(ForwardError::new("INVALID_BODY", "响应不是SSE流"));
    }
    let secrets = [identity.token()];
    if !status.is_success() {
        let mut bytes = Vec::new();
        response.take(MAX_RESPONSE_BYTES + 1).read_to_end(&mut bytes)
            .map_err(|_| ForwardError::new("TRANSPORT", "读取响应失败"))?;
        if bytes.len() as u64 > MAX_RESPONSE_BYTES {
            return Err(ForwardError::new("RESPONSE_TOO_LARGE", "响应超过8MiB上限"));
        }
        reject_sensitive(&bytes, &secrets)?;
        let value: Value = serde_json::from_slice(&bytes)
            .map_err(|_| ForwardError::new("INVALID_BODY", "响应不是有效JSON"))?;
        reject_sensitive_value(&value, &secrets)?;
        let mut failure = serde_json::from_value::<ForwardError>(value)
            .unwrap_or_else(|_| ForwardError::new("HTTP_ERROR", "数据引擎返回错误"));
        failure.status_code = Some(status.as_u16());
        return Err(failure);
    }
    stream_frames(response, &secrets, &mut on_event)
}

fn stream_frames(
    reader: impl Read,
    secrets: &[&str],
    on_event: &mut impl FnMut(Value) -> Result<(), ForwardError>,
) -> Result<(), ForwardError> {
    let mut reader = BufReader::new(reader.take(MAX_RESPONSE_BYTES + 1));
    let mut frame = Vec::new();
    let mut total = 0u64;
    loop {
        let start = frame.len();
        let count = reader.read_until(b'\n', &mut frame)
            .map_err(|_| ForwardError::new("TRANSPORT", "读取响应失败"))?;
        total += count as u64;
        if total > MAX_RESPONSE_BYTES {
            return Err(ForwardError::new("RESPONSE_TOO_LARGE", "响应超过8MiB上限"));
        }
        if count == 0 {
            if !frame.is_empty() {
                return Err(ForwardError::new("INVALID_BODY", "SSE 响应中断，事件不完整"));
            }
            return Ok(());
        }
        if frame[start..] != *b"\n" && frame[start..] != *b"\r\n" {
            continue;
        }
        reject_sensitive(&frame, secrets)?;
        let text = std::str::from_utf8(&frame)
            .map_err(|_| ForwardError::new("INVALID_BODY", "SSE 编码非法"))?;
        let batch = parse_sse(text)?;
        reject_sensitive_value(&batch, secrets)?;
        if let Some(events) = batch["events"].as_array() {
            for event in events { on_event(event.clone())?; }
        }
        frame.clear();
    }
}

#[cfg(test)]
mod streaming_tests {
    #[test]
    fn reply_frames_and_progress_activity() -> Result<(), ForwardError> {
        let frame = |name: &str, data: Value| format!("event: {name}\ndata: {data}\n\n");
        let wire = frame("progress", json!({"phase":"tool","activity":"compatibility"}))
            + &frame("progress", json!({"phase":"tool","activity":"center_replay"}))
            + &frame("reply_delta", json!({"seq":0,"text":" 首\n"}))
            + &frame("round_state", json!({"seq":0,"state":"answer"}));
        let mut events = vec![];
        stream_frames(wire.as_bytes(), &[], &mut |e| { events.push(e); Ok(()) })?;
        assert_eq!(events.len(), 4);
        assert_eq!(events[2]["data"]["text"], " 首\n");
        for bad in [
            frame("other", json!({})),
            frame("progress", json!({"phase":"tool","activity":"other"})),
            frame("reply_delta", json!({"seq":0,"text":"好","extra":0})),
            frame("reply_delta", json!({"seq":0,"text":""})),
            frame("reply_delta", json!({"seq":0,"text":"好".repeat(201)})),
            frame("reply_delta", json!({"seq":-1,"text":"好"})),
            frame("round_state", json!({"seq":"1","state":"answer"})),
            frame("round_state", json!({"seq":1,"state":"other"})),
        ] {
            assert!(stream_frames(bad.as_bytes(), &[], &mut |_| Ok(())).is_err());
        }
        Ok(())
    }
    #[test]
    fn only_local_table_draft_writes_extend_the_timeout() {
        for kind in ["csv_start_training", "csv_group_split"] {
            assert_eq!(table_draft_timeout(Some(&json!({"ui_action":{"kind":kind}}))),
                       Some(Duration::from_secs(900)));
        }
        for body in [json!({"content":"csv_group_split"}), json!({"ui_action":{"kind":"experiment_confirm"}})] {
            assert_eq!(table_draft_timeout(Some(&body)), None);
        }
    }

    #[test]
    fn csv_workflow_keeps_large_requests_and_responses() -> Result<(), Box<dyn std::error::Error>> {
        use std::{io::Write, net::TcpListener, thread};
        let sid="00000000-0000-0000-0000-000000000001";
        let coordinates: Vec<Value>=(0..10000).map(|row|json!({"source_id":sid,"row":row,"col":0})).collect();
        let request=parse_request(json!({"op":"extractions","action":"prepare","body":{
            "session_id":sid,"parameters":{"coordinates":coordinates}}}))?;
        let (_,_,body)=request.destination(12345)?;
        assert_eq!(body.as_ref().and_then(|b|b["parameters"]["coordinates"].as_array()).map(Vec::len),Some(10000));
        assert!(serde_json::to_vec(&body)?.len()>131072);

        let listener=TcpListener::bind(("127.0.0.1",0))?;
        let identity=crate::handshake::parse(&serde_json::to_vec(&json!({
            "boot_id":"1234abcd","pid":123,"port":listener.local_addr()?.port(),
            "token":"0123456789abcdef0123456789abcdef","protocol":1,"version":"0.1.0",
            "process_created_at":"2026-10-19T00:00:00.000Z","started_at":"2026-10-19T00:00:00.000Z"
        }))?)?;
        let server=thread::spawn(move || -> std::io::Result<()> {
            let (mut socket,_)=listener.accept()?;
            socket.set_read_timeout(Some(Duration::from_secs(5)))?;
            let mut incoming=Vec::new();
            while !incoming.ends_with(b"\r\n\r\n") {
                let mut byte=[0];
                if socket.read(&mut byte)?==0 {return Err(std::io::Error::other("incomplete request"));}
                incoming.push(byte[0]);
            }
            let payload=serde_json::to_vec(&json!({"metadata":{"row_ids":["x".repeat(9*1024*1024)]}}))?;
            socket.write_all(format!("HTTP/1.1 200 OK\r\nConnection: close\r\nX-SpectrumAgent-Boot-Id: 1234abcd\r\nX-SpectrumAgent-Pid: 123\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n",payload.len()).as_bytes())?;
            socket.write_all(&payload)
        });
        let url=Url::parse(&format!("http://127.0.0.1:{}/api/v1/agent/spectral-tables",identity.port))?;
        let result=forward_http(&identity,url,Method::GET,None,false,&[]);
        server.join().map_err(|_|std::io::Error::other("stub thread failed"))??;
        assert_eq!(result?["metadata"]["row_ids"][0].as_str().map(str::len),Some(9*1024*1024));
        Ok(())
    }

    #[test]
    fn ui_action_forwards_fixed_message_route_without_losing_null_saturation() -> Result<(), super::ForwardError> {
        use super::{parse_request, Method};
        use serde_json::json;
        let id = "12345678-0000-4000-8000-123456789abc";
        let body = json!({"request_id": id, "ui_action": {
            "kind": "inference_adjust", "expected_revision": 2,
            "quality": {"saturation": null}, "foreground": {"mode": "none"}
        }});
        let (url, method, forwarded) = parse_request(json!({"op":"send_message", "id":id, "body":body}))?.destination(12345)?;
        assert_eq!(url.path(), format!("/api/v1/agent/sessions/{id}/messages"));
        assert_eq!(method, Method::POST);
        assert_eq!(forwarded, Some(body));
        Ok(())
    }

    #[test]
    fn ui_action_rejects_invalid_union_and_action_boundaries() {
        use super::parse_request;
        use serde_json::json;
        let id = "12345678-0000-4000-8000-123456789abc";
        for invalid in [
            json!({"ui_action":{"kind":"unknown"}}),
            json!({"ui_action":{"kind":"annotation_complete","cube_ids":[]}}),
            json!({"ui_action":{"kind":"annotation_complete","cube_ids":["not-a-uuid"]}}),
            json!({"ui_action":{"kind":"annotation_complete","cube_ids":[id,id]}}),
            json!({"ui_action":{"kind":"annotation_complete","cube_ids":[id],"extra":true}}),
            json!({"ui_action":{"kind":"inference_confirm","extra":true}}),
            json!({"content":"确认执行","ui_action":{"kind":"experiment_confirm"}}),
            json!({"ui_action":{"kind":"study_confirm","study_preview_id":"not-a-uuid"}}),
            json!({"ui_action":{"kind":"study_auto_start","revision":1,"folds":11}}),
            json!({"ui_action":{"kind":"study_auto_start","revision":9007199254740992u64,"folds":2}}),
            json!({"ui_action":{"kind":"study_adopt","study_id":id,"candidate_id":0}}),
            json!({"ui_action":{"kind":"intake_select_mode","intake_id":id,"mode":"invalid"}}),
            json!({"ui_action":{"kind":"intake_create_labels","intake_id":id,"names":[]}}),
            json!({"ui_action":{"kind":"inference_adjust","expected_revision":2,"quality":{"max_zero_fraction":1.1}}}),
            json!({"ui_action":{"kind":"sample_evaluation_submit","experiment_id":id,"form_id":id,
                "expected_revision":0,"mode":"IMAGE","minimum_valid":100,"mapping_csv":"table.csv"}}),
        ] {
            assert!(parse_request(json!({"op":"send_message","id":id,"body":invalid})).is_err(), "{invalid}");
        }
    }

    #[test]
    fn data_profile_routes_are_fixed_and_validate_identifiers_and_plot_names() -> Result<(), super::ForwardError> {
        use super::{parse_request, Method};
        use serde_json::json;
        let id = "12345678-0000-4000-8000-123456789abc";
        let profile = "32145678-0000-4000-8000-123456789abc";
        let (url, method, _) = parse_request(json!({"op":"spatial_preview","id":id,"preview_id":profile,"number":2}))?.destination(12345)?;
        assert_eq!(url.path(), format!("/api/v1/agent/sessions/{id}/spatial-preview/{profile}/2"));
        assert_eq!(method, Method::GET);
        let root = format!("/api/v1/agent/sessions/{id}/data-profiles/{profile}");
        let (url, method, body) = parse_request(json!({"op":"data_profile","id":id,"profile_id":profile}))?.destination(12345)?;
        assert_eq!(url.path(), root);
        assert_eq!(method, Method::GET);
        assert!(body.is_none());
        for name in ["mean_curves.png", "band_separability.png",
                     "processed_mean_curves.png", "processed_band_separability.png"] {
            let (url, method, body) = parse_request(json!({"op":"data_profile_plot","id":id,"profile_id":profile,"name":name}))?.destination(12345)?;
            assert_eq!(url.path(), format!("{root}/plots/{name}"));
            assert_eq!(method, Method::GET);
            assert!(body.is_none());
        }
        for invalid in [
            json!({"op":"data_profile","id":id,"profile_id":"../outside"}),
            json!({"op":"data_profile_plot","id":"bad","profile_id":profile,"name":"mean_curves.png"}),
            json!({"op":"data_profile_plot","id":id,"profile_id":profile,"name":"../summary.json"}),
            json!({"op":"data_profile_plot","id":id,"profile_id":profile,"name":"other.png"}),
        ] {
            assert!(parse_request(invalid).is_err());
        }
        Ok(())
    }

    #[test]
    fn annotation_completion_forwards_scope_as_a_typed_action() -> Result<(), super::ForwardError> {
        use super::{parse_request, Method};
        use serde_json::json;
        let id = "12345678-0000-4000-8000-123456789abc";
        let body = json!({"request_id":id,"ui_action":{"kind":"annotation_complete","cube_ids":[id]}});
        let (url, method, forwarded) = parse_request(json!({"op":"send_message","id":id,"body":body}))?.destination(12345)?;
        assert_eq!(url.path(), format!("/api/v1/agent/sessions/{id}/messages"));
        assert_eq!(method, Method::POST);
        assert_eq!(forwarded, Some(body));
        Ok(())
    }

    #[test]
    fn project_results_use_bounded_read_only_project_routes() -> Result<(), super::ForwardError> {
        use super::{parse_request, Method};
        use serde_json::json;
        let id="12345678-0000-4000-8000-123456789abc";
        let (url, method, body)=parse_request(json!({"op":"projects_overview"}))?.destination(12345)?;
        assert_eq!(url.path(),"/api/v1/agent/projects/overview");
        assert_eq!(method,Method::GET);assert!(body.is_none());
        assert!(parse_request(json!({"op":"projects_overview","project_id":id})).is_err());
        let (url, method, body)=parse_request(json!({"op":"project_results","project_id":id,"offset":20,"limit":20,"category":"training","search":"PE / PET"}))?.destination(12345)?;
        assert_eq!(url.path(),format!("/api/v1/agent/projects/{id}/results"));
        assert_eq!(method,Method::GET);assert!(body.is_none());
        assert!(url.query_pairs().any(|(k,v)|k=="search"&&v=="PE / PET"));
        for kind in ["experiment","experiment_task","study","inference","extraction","legacy_model"] {
            let (url,method,body)=parse_request(json!({"op":"project_result","project_id":id,"kind":kind,"id":id}))?.destination(12345)?;
            assert_eq!(url.path(),format!("/api/v1/agent/projects/{id}/results/{kind}/{id}"));
            assert_eq!(method,Method::GET);assert!(body.is_none());
        }
        for invalid in [
            json!({"op":"project_results","project_id":id,"limit":51}),
            json!({"op":"project_results","project_id":id,"url":"https://other"}),
            json!({"op":"project_result","project_id":id,"kind":"execute","id":id}),
            json!({"op":"project_result","project_id":id,"kind":"experiment","id":"../other"}),
            json!({"op":"project_result_plot","project_id":id,"kind":"experiment","id":id,"name":"model.joblib"}),
            json!({"op":"project_result_plot","project_id":id,"kind":"inference","id":id,"name":"prediction-../file.png"})
        ] { assert!(parse_request(invalid).is_err()); }
        let (url,_,_)=parse_request(json!({"op":"project_result_plot","project_id":id,"kind":"inference","id":id,"name":"prediction-0.png"}))?.destination(12345)?;
        assert_eq!(url.path(),format!("/api/v1/agent/projects/{id}/results/inference/{id}/plots/prediction-0.png"));
        Ok(())
    }

    #[test]
    fn project_operations_have_fixed_routes_and_session_identity() -> Result<(), super::ForwardError> {
        use super::{parse_request, Method};
        use serde_json::json;
        let pid = "00000000-0000-0000-0000-000000000001";
        let (url, method, body) = parse_request(json!({"op":"select_project","project_id":pid}))?.destination(12345)?;
        assert_eq!(url.path(), format!("/api/v1/agent/projects/{pid}/current"));
        assert_eq!(method, Method::PUT);
        assert!(body.is_none());
        let (_, _, body) = parse_request(json!({"op":"create_session","project_id":pid}))?.destination(12345)?;
        assert_eq!(body.unwrap()["project_id"], pid);
        assert!(parse_request(json!({"op":"select_project","project_id":"../other"})).is_err());
        assert!(parse_request(json!({"op":"create_project","name":" ","url":"http://other"})).is_err());
        let (url, method, body) = parse_request(json!({"op":"create_project","name":"本机项目"}))?.destination(12345)?;
        assert_eq!(url.path(), "/api/v1/agent/projects");
        assert_eq!(method, Method::POST);
        assert_eq!(body, Some(json!({"name":"本机项目"})));
        assert!(parse_request(json!({"op":"create_project","name":"项目","output_root":"relative"})).is_err());
        let (url, method, body) = parse_request(json!({"op":"delete_project","project_id":pid,
            "confirm_name":"蛋项目","confirmation_token":"a".repeat(64)}))?.destination(12345)?;
        assert_eq!(url.path(), format!("/api/v1/agent/projects/{pid}/delete"));
        assert_eq!(method, Method::POST);
        assert_eq!(body.unwrap()["confirm_name"], "蛋项目");
        assert!(parse_request(json!({"op":"restore_project","project_id":pid})).is_err());
        assert!(parse_request(json!({"op":"delete_project","project_id":pid,
            "confirm_name":"蛋项目","confirmation_token":"bad"})).is_err());
        Ok(())
    }

    #[test]
    fn regression_plan_is_fixed_read_only_and_session_scoped() -> Result<(), super::ForwardError> {
        use super::{parse_request, Method};
        use serde_json::json;
        let sid = "00000000-0000-0000-0000-000000000001";
        let request = parse_request(json!({"op":"regression_plan","id":sid}))?;
        let (url, method, body) = request.destination(12345)?;
        assert_eq!(url.path(), format!("/api/v1/agent/sessions/{sid}/regression-plan"));
        assert!(url.query().is_none());
        assert_eq!(method, Method::GET);
        assert!(body.is_none());
        assert!(parse_request(json!({"op":"regression_plan","id":"../other"})).is_err());
        assert!(parse_request(json!({"op":"regression_plan","id":sid,"action":"execute"})).is_err());
        Ok(())
    }

    #[test]
    fn operator_prompts_are_fixed_routes_without_execution_authority() -> Result<(), super::ForwardError> {
        use super::{parse_request, Method};
        use serde_json::json;
        let sid = "00000000-0000-0000-0000-000000000001";
        let pid = "00000000-0000-0000-0000-000000000002";
        for (action,method) in [("options",Method::GET),("preview",Method::POST),("get",Method::GET),("verify",Method::POST)] {
            let mut value=json!({"op":"operator_prompts","id":sid,"action":action});
            if ["get","verify"].contains(&action) { value["prompt_id"]=json!(pid); }
            if action=="preview" { value["body"]=json!({"params":{}}); }
            if action=="verify" { value["body"]=json!({"text":"edited"}); }
            let (url,actual,_)=parse_request(value)?.destination(12345)?;
            assert_eq!(actual,method);
            assert!(url.path().starts_with(&format!("/api/v1/agent/sessions/{sid}/operator-prompts")));
        }
        for value in [
            json!({"op":"operator_prompts","id":sid,"action":"execute"}),
            json!({"op":"operator_prompts","id":sid,"action":"get","prompt_id":"../other"}),
            json!({"op":"operator_prompts","id":sid,"action":"verify","prompt_id":pid,"body":{"text":"x","handler":"run"}}),
            json!({"op":"operator_prompts","id":sid,"action":"options","tool":"http://other"}),
            json!({"op":"send_message","id":sid,"body":{"content":"x","operator_prompt":{"prompt_id":pid,"verification_id":"../bad"}}}),
            json!({"op":"send_message","id":sid,"body":{"content":"x","operator_prompt":{"prompt_id":pid,"verification_id":pid,"handler":"run"}}}),
            json!({"op":"send_message","id":sid,"body":{"content":"x","workspace":{"cube_id":pid},"operator_prompt":{"prompt_id":pid,"verification_id":pid}}}),
        ] { assert!(parse_request(value).is_err()); }
        let reference=json!({"prompt_id":pid,"verification_id":pid});
        let (_,_,body)=parse_request(json!({"op":"send_message","id":sid,"body":{"content":"exact edited text","operator_prompt":reference}}))?.destination(12345)?;
        assert_eq!(body.unwrap()["operator_prompt"],reference);
        Ok(())
    }

    #[test]
    fn preprocessing_editor_is_read_only_and_session_scoped() -> Result<(), super::ForwardError> {
        use super::{parse_request, Method};
        use serde_json::json;
        let sid = "00000000-0000-0000-0000-000000000001";
        let cube = "00000000-0000-0000-0000-000000000002";
        for kind in ["classification", "recipe"] {
            let request = parse_request(json!({"op":"preprocessing_editor","id":sid,"kind":kind,"cube_id":cube}))?;
            let (url, method, body) = request.destination(12345)?;
            assert_eq!(method, Method::GET);
            assert_eq!(url.path(), format!("/api/v1/agent/sessions/{sid}/preprocessing-editor"));
            assert_eq!(url.query(), Some(format!("kind={kind}&cube_id={cube}").as_str()));
            assert!(body.is_none());
        }
        assert!(parse_request(json!({"op":"preprocessing_editor","id":sid,"kind":"execute"})).is_err());
        assert!(parse_request(json!({"op":"preprocessing_editor","id":"../session","kind":"recipe"})).is_err());
        assert!(parse_request(json!({"op":"preprocessing_editor","id":sid,"kind":"recipe","cube_id":"../cube"})).is_err());
        assert!(parse_request(json!({"op":"preprocessing_editor","id":sid,"kind":"recipe","tool":"workspace.preprocess"})).is_err());
        Ok(())
    }

    #[test]
    fn inference_report_path_requires_two_uuids() -> Result<(), super::ForwardError> {
        let root = std::path::Path::new("E:/permanent");
        let model = "ABCDEFAB-CDEF-ABCD-EFAB-CDEFABCDEFAB";
        let run = "ad1881e2-16d9-4e85-a51c-5b94e1bf2fb5";
        let expected = root.join("experiments").join(model.to_ascii_lowercase())
            .join("inferences").join(run).join("report.html");
        assert_eq!(super::inference_report_path(root,model,run)?,expected);
        let hash = "a1".repeat(32);
        assert_eq!(super::comparison_report_path(root,model,run,None)?,expected);
        assert_eq!(super::comparison_report_path(root,model,run,Some(&hash))?,
            expected.with_file_name(format!("report-{}.html", &hash[..24])));
        for bad in ["", "../report.html", &"a".repeat(63), &"A".repeat(64), &"/".repeat(64)] {
            assert!(super::comparison_report_path(root,model,run,Some(bad)).is_err());
        }
        for invalid in ["../other","C:/another","bad",""] {
            assert!(super::inference_report_path(root,invalid,run).is_err());
            assert!(super::inference_report_path(root,model,invalid).is_err());
        }
        let request = super::parse_request(serde_json::json!({"op":"prepare_inference_report","id":run,
            "model_id":model,"run_id":run}))?;
        let (url,method,_) = request.destination(1234)?;
        assert!(url.path().ends_with("/report"));
        assert_eq!(method,reqwest::Method::POST);
        Ok(())
    }

    use super::*;
    use std::sync::{Arc, atomic::{AtomicBool, Ordering}};

    #[test]
    fn study_and_probe_use_fixed_session_routes() -> Result<(), ForwardError> {
        let session = "92e094d1-cb00-489f-9dae-bbac81729d51";
        let study = "77927f43-08b9-4f78-9eb8-7eead7ef47a0";
        let request = parse_request(json!({"op":"study","id":session,"study_id":study,"action":"cancel"}))?;
        let (url, method, _) = request.destination(39301)?;
        assert_eq!(url.path(), format!("/api/v1/agent/sessions/{session}/studies/{study}/cancel"));
        assert_eq!(method, Method::POST);
        let request = parse_request(json!({"op":"foreground_probe","id":session}))?;
        assert_eq!(request.destination(39301)?.0.path(), format!("/api/v1/agent/sessions/{session}/foreground-probe"));
        assert!(parse_request(json!({"op":"study","id":session,"study_id":study,"action":"train"})).is_err());
        Ok(())
    }

    #[test]
    fn export_stream_exceeds_old_bundle_limits_and_checks_chunk_boundaries() -> Result<(), ForwardError> {
        let size = 65 * 1024 * 1024;
        assert_eq!(copy_experiment_export(std::io::repeat(0).take(size), std::io::sink(),
            Some(size), None, "local-token")?, size);
        let mut payload = vec![b'x'; 64 * 1024 - 3];
        payload.extend_from_slice(b"local-token");
        let source = std::io::Cursor::new(payload);
        let error = copy_experiment_export(source, std::io::sink(), None, None, "local-token").unwrap_err();
        assert_eq!(error.error, "SENSITIVE_RESPONSE");
        let error = copy_experiment_export("abc".as_bytes(), std::io::sink(), Some(4), None, "").unwrap_err();
        assert_eq!(error.error, "INVALID_BODY");
        Ok(())
    }

    #[test]
    fn live_event_arrives_before_eof_and_utf8_survives_byte_reads() -> Result<(), ForwardError> {
        struct Gated {
            bytes: Vec<u8>, index: usize, first_end: usize, delivered: Arc<AtomicBool>,
        }
        impl Read for Gated {
            fn read(&mut self, out: &mut [u8]) -> std::io::Result<usize> {
                if self.index == self.first_end && !self.delivered.load(Ordering::SeqCst) {
                    return Err(std::io::Error::other("first event was buffered"));
                }
                if self.index == self.bytes.len() { return Ok(0); }
                out[0] = self.bytes[self.index];
                self.index += 1;
                Ok(1)
            }
        }
        let first = "event: progress\r\ndata: {\"phase\":\"model\"}\r\n\r\n";
        let second = "event: done\ndata: {\"content\":\"分割就绪\",\"step_count\":0}\n\n";
        let delivered = Arc::new(AtomicBool::new(false));
        let reader = Gated {bytes: format!("{first}{second}").into_bytes(),index:0,
            first_end:first.len(),delivered:delivered.clone()};
        let mut events = Vec::new();
        stream_frames(reader, &[], &mut |event| {
            delivered.store(true, Ordering::SeqCst);
            events.push(event);
            Ok(())
        })?;
        assert_eq!(events.len(), 2);
        assert_eq!(events[1]["data"]["content"], "分割就绪");
        Ok(())
    }

    #[test]
    fn live_frames_reject_decoded_secrets_and_incomplete_events() {
        let escaped = b"event: done\ndata: {\"content\":\"s\\u0065cret\"}\n\n";
        let mut delivered = 0;
        assert!(stream_frames(&escaped[..], &["secret"], &mut |_| { delivered+=1; Ok(()) }).is_err());
        assert_eq!(delivered, 0);
        assert!(stream_frames(&b"event: done\ndata: {}"[..], &[], &mut |_| Ok(())).is_err());
        assert!(stream_frames(&b"event: progress\ndata: {\"phase\":\"invented\"}\n\n"[..], &[], &mut |_| Ok(())).is_err());
    }

    #[test]
    fn cancel_destination_is_fixed_and_requires_owned_identifiers() -> Result<(), ForwardError> {
        let sid = "00000000-0000-0000-0000-000000000001";
        let rid = "00000000-0000-0000-0000-000000000002";
        let request = parse_request(json!({"op":"cancel_request","id":sid,"request_id":rid}))?;
        let (url, method, body) = request.destination(1234)?;
        assert_eq!(url.path(), format!("/api/v1/agent/sessions/{sid}/requests/{rid}/cancel"));
        assert_eq!(method, Method::POST);
        assert!(body.is_none());
        assert!(parse_request(json!({"op":"cancel_request","id":sid,"request_id":"../other"})).is_err());
        assert!(parse_request(json!({"op":"cancel_request","id":sid,"request_id":rid,"url":"http://other"})).is_err());
        Ok(())
    }

    #[test]
    fn experiment_task_routes_only_query_and_cancel() -> Result<(), ForwardError> {
        let sid = "00000000-0000-0000-0000-000000000001";
        let tid = "00000000-0000-0000-0000-000000000002";
        for action in ["get", "cancel"] {
            let request = parse_request(json!({"op":"experiment_task","id":sid,"task_id":tid,"action":action}))?;
            let (url, method, body) = request.destination(1234)?;
            let suffix = if action == "cancel" { "/cancel" } else { "" };
            assert_eq!(url.path(), format!("/api/v1/agent/sessions/{sid}/experiments/{tid}{suffix}"));
            assert_eq!(method, if action == "cancel" { Method::POST } else { Method::GET });
            assert!(body.is_none());
        }
        assert!(parse_request(json!({"op":"experiment_task","id":sid,"task_id":tid,"action":"run"})).is_err());
        assert!(parse_request(json!({"op":"experiment_task","id":sid,"task_id":"../other","action":"get"})).is_err());
        Ok(())
    }

    #[test]
    fn experiment_results_allow_only_fixed_files_and_export_formats() -> Result<(), ForwardError> {
        let sid = "00000000-0000-0000-0000-000000000001";
        let tid = "00000000-0000-0000-0000-000000000002";
        let request = parse_request(json!({"op":"experiment_result","id":sid,"task_id":tid}))?;
        assert_eq!(request.destination(1234)?.0.path(), format!("/api/v1/agent/sessions/{sid}/experiments/{tid}/result"));
        for name in ["train_input.png","train_processed.png","test_input.png","test_processed.png","wavelength_importance.png","regression_scatter.png","regression_residuals.png"] {
            let request = parse_request(json!({"op":"experiment_plot","id":sid,"task_id":tid,"name":name}))?;
            assert_eq!(request.destination(1234)?.0.path(), format!("/api/v1/agent/sessions/{sid}/experiments/{tid}/plots/{name}"));
        }
        for name in ["../model.joblib", "model.joblib", "test_input.png?other=1", "wavelength_importance.json"] {
            assert!(parse_request(json!({"op":"experiment_plot","id":sid,"task_id":tid,"name":name})).is_err());
        }
        let path = std::env::temp_dir().join("report.html");
        assert!(parse_request(json!({"op":"experiment_export","id":sid,"task_id":tid,"kind":"model","destination":path})).is_err());
        assert!(parse_request(json!({"op":"experiment_export","id":sid,"task_id":tid,"kind":"bundle","destination":path})).is_err());
        assert!(parse_request(json!({"op":"experiment_export","id":sid,"task_id":tid,"kind":"report","destination":"relative.html"})).is_err());
        Ok(())
    }

    #[test]
    fn pairing_view_routes_only_to_session_snapshots_and_text() -> Result<(), ForwardError> {
        let id = "723706ca-6d40-45a9-b296-8323c21788da";
        let preview = "ca239f03-f9b0-410d-a13a-d05badc964bd";
        let request = parse_request(json!({"op":"pairing_view","id":id,"preview_id":preview,
            "section":"pairs","offset":20,"limit":20,"role":"测试","label":"PE","search":"a&b.hdr"}))?;
        let (url, method, _) = request.destination(8844)?;
        assert_eq!(method, Method::GET);
        assert!(url.path().ends_with("/pairing-view"));
        let query: std::collections::HashMap<_,_> = url.query_pairs().collect();
        assert_eq!(query.get("search").map(|value| value.as_ref()), Some("a&b.hdr"));
        assert!(parse_request(json!({"op":"pairing_view","id":id,"section":"pairs","offset":0,"limit":51})).is_err());
        assert!(parse_request(json!({"op":"pairing_file","id":id,"preview_id":preview,"index":0,"kind":"img"})).is_err());
        let file = parse_request(json!({"op":"pairing_file","id":id,"preview_id":preview,"index":0,"kind":"hdr"}))?;
        assert!(file.destination(8844)?.0.path().ends_with("/files/0/hdr"));
        Ok(())
    }

    #[test]
    fn exploration_report_requires_valid_id_and_hash() -> Result<(), Box<dyn std::error::Error>> {
        use sha2::{Digest, Sha256};
        use super::verified_exploration_report;
        let id = "11111111-1111-4111-8111-111111111111";
        let root = std::env::temp_dir().join(format!("spectrum-report-test-{}", std::process::id()));
        std::fs::create_dir(&root)?;
        let dir = root.join(id);
        std::fs::create_dir(&dir)?;
        let path = dir.join("report.html");
        std::fs::write(&path, b"test")?;
        let hash = format!("{:x}", Sha256::digest(b"test"));
        assert_eq!(verified_exploration_report(&root, id, &hash)?, path);
        assert!(verified_exploration_report(&root, "../state.json", &hash).is_err());
        std::fs::write(&path, b"changed")?;
        assert!(verified_exploration_report(&root, id, &hash).is_err());
        std::fs::remove_file(path)?;
        std::fs::remove_dir(dir)?;
        std::fs::remove_dir(root)?;
        Ok(())
    }

    #[test]
    fn exploration_routes_are_fixed() -> Result<(), ForwardError> {
        let id = "11111111-1111-4111-8111-111111111111";
        let start = parse_request(json!({"op":"exploration_start","session_id":id,"user_note":""}))?;
        assert_eq!(start.destination(1234)?.0.path(), "/api/exploration/start");
        let defaults = start.destination(1234)?.2.ok_or_else(invalid_request)?;
        assert_eq!(defaults["evaluate_holdout"], false);
        assert_eq!(defaults["max_steps"], 30);
        assert_eq!(defaults["cv_folds"], 3);
        for (steps, folds) in [(5, 2), (17, 5), (40, 10)] {
            let req = parse_request(json!({"op":"exploration_start","table_id":id,"user_note":"",
                "max_steps":steps, "cv_folds":folds}))?;
            let body = req.destination(1234)?.2.ok_or_else(invalid_request)?;
            assert_eq!(body["cv_folds"], folds);
            assert_eq!(body["max_steps"], steps);
        }
        for (steps, folds) in [(4, 3), (41, 3), (30, 1), (30, 11)] {
            assert!(parse_request(json!({"op":"exploration_start","session_id":id,"user_note":"",
                "max_steps":steps, "cv_folds":folds})).is_err());
        }
        let blind = parse_request(json!({"op":"exploration_start","session_id":id,"user_note":"","max_steps":30,
            "evaluate_holdout":true,"draft_revision":2}))?;
        let body = blind.destination(1234)?.2.ok_or_else(invalid_request)?;
        assert_eq!(body["evaluate_holdout"], true);
        assert_eq!(body["draft_revision"], 2);
        assert!(parse_request(json!({"op":"exploration_start","table_id":id,"user_note":"","max_steps":30,
            "evaluate_holdout":true})).is_err());
        let location = parse_request(json!({"op":"exploration_report_location","run_id":id}))?;
        assert_eq!(location.destination(1234)?.0.path(), format!("/api/exploration/{id}/report-location"));
        assert!(parse_request(json!({"op":"exploration_report_location","run_id":"../state.json"})).is_err());
        assert!(parse_request(json!({"op":"exploration_report_location","run_id":id,"path":"report.html"})).is_err());
        let stop = parse_request(json!({"op":"exploration_cancel","run_id":id}))?;
        assert_eq!(stop.destination(1234)?.0.path(), format!("/api/exploration/{id}/cancel"));
        assert!(parse_request(json!({"op":"exploration_detail","run_id":"../settings"})).is_err());
        Ok(())
    }

    #[test]
    fn spectral_table_routes_have_a_fixed_operation_allowlist() -> Result<(), ForwardError> {
        let request=parse_request(json!({"op":"spectral_tables","action":"list"}))?;
        let (url,method,body)=request.destination(1234)?;
        assert_eq!(url.path(),"/api/v1/agent/spectral-tables");
        assert_eq!(method,Method::GET);assert!(body.is_none());
        for action in ["probe-preview","inspect","import","prepare","commit","accept-answer","cancel-draft","review","task","resume","read","download"] {
            let payload=json!({"session_id":"00000000-0000-0000-0000-000000000001"});
            let request=parse_request(json!({"op":"spectral_tables","action":action,"body":payload}))?;
            let (url,method,body)=request.destination(1234)?;
            assert_eq!(url.path(),format!("/api/v1/agent/spectral-tables/{action}"));
            assert_eq!(method,Method::POST);assert_eq!(body,Some(payload));
        }
        for request in [json!({"op":"spectral_tables","action":"../projects","body":{}}),
            json!({"op":"spectral_tables","action":"train"}),
            json!({"op":"spectral_tables","action":"list","body":{}}),
            json!({"op":"spectral_tables","action":"inspect","body":[],"url":"http://other"})] {
            assert!(parse_request(request).is_err());
        }
        Ok(())
    }

    #[test]
    fn readable_spectral_table_download_keeps_path_constraints() -> Result<(), ForwardError> {
        let tid="00000000-0000-0000-0000-000000000001";
        let dir=std::env::temp_dir();
        let payload=|filename: &str, destination: std::path::PathBuf|
            json!({"op":"spectral_table_download","table_id":tid,"filename":filename,"destination":destination});
        let request=parse_request(payload("readable.csv",dir.join("table-wavelengths.csv")))?;
        let (url,method,body)=request.destination(1234)?;
        assert_eq!(url.path(),format!("/api/v1/agent/spectral-tables/{tid}/files/readable.csv"));
        assert_eq!(method,Method::GET);
        assert!(body.is_none());
        assert!(parse_request(payload("readable.csv",dir.join("table.json"))).is_err());
        assert!(parse_request(payload("../readable.csv",dir.join("table.csv"))).is_err());
        Ok(())
    }

    #[test]
    fn measured_sampling_preserves_review_and_zero_targets() -> Result<(), ForwardError> {
        let payload = json!({
            "session_id":"00000000-0000-0000-0000-000000000001",
            "ui_action":{
                "kind":"sampling_confirm",
                "review_token":"00000000-0000-0000-0000-000000000002",
                "ordinary_without_complete_batches":true,
                "regression_targets":{"image-a:r-0001":0.0,"image-b:r-0001":12.5},
                "target_unit":"%"
            }
        });
        let request = parse_request(json!({"op":"extractions","action":"prepare","body":payload}))?;
        let (url, method, body) = request.destination(1234)?;
        assert_eq!(url.path(), "/api/v1/agent/extractions/prepare");
        assert_eq!(method, Method::POST);
        assert_eq!(body, Some(payload));
        Ok(())
    }

    #[test]
    fn extraction_routes_are_fixed_scoped_and_not_arbitrary_handlers() -> Result<(), ForwardError> {
        let sid="00000000-0000-0000-0000-000000000001";
        for action in ["inputs","current","prepare","execute","review","accept-answer","commit","task","reconcile","cancel-draft"] {
            let payload=json!({"session_id":sid,"operation_ref":"csv-ui:fixed"});
            let request=parse_request(json!({"op":"extractions","action":action,"body":payload}))?;
            let (url,method,body)=request.destination(1234)?;
            assert_eq!(url.path(),format!("/api/v1/agent/extractions/{action}"));
            assert_eq!(method,Method::POST);assert_eq!(body,Some(payload));
        }
        let (url,method,body)=parse_request(json!({"op":"extractions","action":"methods"}))?.destination(1234)?;
        assert_eq!(url.path(),"/api/v1/agent/extractions/methods");assert_eq!(method,Method::GET);assert!(body.is_none());
        for value in [json!({"op":"extractions","action":"../projects","body":{"session_id":sid}}),
            json!({"op":"extractions","action":"prepare","body":{}}),json!({"op":"extractions","action":"execute"}),
            json!({"op":"extractions","action":"methods","body":{"session_id":sid}}),
            json!({"op":"extractions","action":"commit","body":{"session_id":"../bad"}}),
            json!({"op":"extractions","action":"commit","body":{"session_id":sid},"url":"http://external"})] {
            assert!(parse_request(value).is_err());
        }
        Ok(())
    }

    #[test]
    fn retired_csv_services_and_direct_spectral_models_are_unavailable() {
        let id="00000000-0000-0000-0000-000000000001";
        for op in ["csv_preprocessing","csv_modeling","prediction"] {
            assert!(parse_request(json!({"op":op,"action":"prepare","body":{"session_id":id}})).is_err());
        }
        for op in ["csv_model_download","prediction_download"] {
            let path=std::env::temp_dir().join("result.json");
            assert!(parse_request(json!({"op":op,"session_id":id,"run_id":id,"filename":"result.json","destination":path})).is_err());
        }
        for action in ["preprocess","train","predict"] {
            assert!(parse_request(json!({"op":"spectral_tables","action":action,"body":{"session_id":id}})).is_err());
        }
        for kind in ["csv_model","prediction","preprocessing"] {
            assert!(parse_request(json!({"op":"project_result","kind":kind,"project_id":id,"id":id})).is_err());
        }
    }

    #[test]
    fn archived_experiment_routes_are_bounded_and_use_real_ids() -> Result<(), ForwardError> {
        let sid="00000000-0000-0000-0000-000000000001";
        let eid="00000000-0000-0000-0000-000000000002";
        let request=parse_request(json!({"op":"experiment_history","id":sid,"offset":20,"limit":20}))?;
        let (url,method,body)=request.destination(1234)?;
        assert_eq!(url.path(),format!("/api/v1/agent/sessions/{sid}/experiment-history"));
        assert_eq!(url.query(),Some("offset=20&limit=20"));
        assert_eq!(method,Method::GET);assert!(body.is_none());
        let request=parse_request(json!({"op":"select_experiment","id":sid,"experiment_id":eid}))?;
        let (url,method,body)=request.destination(1234)?;
        assert_eq!(url.path(),format!("/api/v1/agent/sessions/{sid}/experiment-history/selection"));
        assert_eq!(method,Method::POST);assert_eq!(body,Some(json!({"experiment_id":eid})));
        for (op,suffix,extra) in [
            ("archived_experiment_result","result",json!({})),
            ("experiment_image_errors","image-errors/test",json!({"role":"test","project":false})),
            ("archived_experiment_plot","plots/test_input.png",json!({"name":"test_input.png"})),
            ("archived_experiment_plot","plots/wavelength_importance.png",json!({"name":"wavelength_importance.png"})),
            ("archived_experiment_export","export/report",json!({"kind":"report","destination":std::env::temp_dir().join("report.html")})),
        ] {
            let mut value=json!({"op":op,"id":sid,"experiment_id":eid});
            if let (Some(target),Some(extra))=(value.as_object_mut(),extra.as_object()) { target.extend(extra.clone()); }
            let request=parse_request(value)?;
            assert_eq!(request.destination(1234)?.0.path(),format!("/api/v1/agent/sessions/{sid}/experiment-history/{eid}/{suffix}"));
        }
        let errors = |role| parse_request(json!({"op":"experiment_image_errors","id":sid,
            "experiment_id":eid,"project":true,"role":role}));
        assert_eq!(errors("train")?.destination(1234)?.0.path(),
            format!("/api/v1/agent/projects/{sid}/results/experiment/{eid}/image-errors/train"));
        assert!(errors("../test").is_err());
        assert!(parse_request(json!({"op":"experiment_history","id":sid,"limit":51})).is_err());
        assert!(parse_request(json!({"op":"experiment_history","id":sid,"offset":-1})).is_err());
        assert!(parse_request(json!({"op":"archived_experiment_result","id":sid,"experiment_id":"../other"})).is_err());
        assert!(parse_request(json!({"op":"archived_experiment_plot","id":sid,"experiment_id":eid,"name":"model.joblib"})).is_err());
        assert!(parse_request(json!({"op":"archived_experiment_result","id":sid,"experiment_id":eid,"url":"http://other"})).is_err());
        Ok(())
    }

    #[test]
    fn data_profile_plot_and_export_routes_validate_names_and_destinations() -> Result<(), ForwardError> {
        let sid = "00000000-0000-0000-0000-000000000001";
        let pid = "00000000-0000-0000-0000-000000000002";
        let plot = parse_request(json!({"op":"data_profile_plot","id":sid,"profile_id":pid,"name":"annotation_001.png"}))?;
        assert_eq!(plot.destination(1234)?.0.path(), format!("/api/v1/agent/sessions/{sid}/data-profiles/{pid}/plots/annotation_001.png"));
        assert!(parse_request(json!({"op":"data_profile_plot","id":sid,"profile_id":pid,"name":"annotation_1.png"})).is_err());
        assert!(parse_request(json!({"op":"data_profile_plot","id":sid,"profile_id":pid,"name":"../summary.json"})).is_err());
        let html = std::env::temp_dir().join("profile-report.html");
        let export = parse_request(json!({"op":"data_profile_export","id":sid,"profile_id":pid,"destination":html}))?;
        let (url, method, body) = export.destination(1234)?;
        assert_eq!(url.path(), format!("/api/v1/agent/sessions/{sid}/data-profiles/{pid}/export/report"));
        assert_eq!(method, Method::GET);
        assert!(body.is_none());
        assert!(parse_request(json!({"op":"data_profile_export","id":sid,"profile_id":pid,"destination":"relative.html"})).is_err());
        assert!(parse_request(json!({"op":"data_profile_export","id":sid,"profile_id":pid,"destination":std::env::temp_dir().join("report.zip")})).is_err());
        Ok(())
    }

    #[test]
    fn object_routes_preserve_pins_and_reject_extra_fields() -> Result<(), ForwardError> {
        let id="00000000-0000-0000-0000-000000000001";
        let mut req=json!({"op":"session_objects","id":id,"body":{"project_id":id,"search":"模型"}});
        let (url,verb,_)=parse_request(req.clone())?.destination(1234)?;
        assert!(url.path().ends_with("/objects"));
        assert_eq!(verb,Method::POST);
        req["body"]["path"]=json!("unexpected");
        assert!(parse_request(req).is_err());
        let pins=json!([{"alias":"模型1","id":id,"kind":"model","position":0,"version":"a".repeat(64)}]);
        let mut msg=json!({"op":"send_message","id":id,"body":{"request_id":id,"content":"@模型1","references":pins}});
        assert_eq!(parse_request(msg.clone())?.destination(1234)?.2.unwrap()["references"],pins);
        msg["body"]["references"][0]["version"]=json!("invalid");
        assert!(parse_request(msg).is_err());
        Ok(())
    }

    #[test]
    fn region_vote_routes_bind_file_and_revision() -> Result<(), ForwardError> {
        let id="00000000-0000-0000-0000-000000000001";
        let mut req=json!({"op":"region_vote","id":id,"model_id":id,"run_id":id,"file_index":3});
        assert_eq!(parse_request(req.clone())?.destination(1234)?.1,Method::GET);
        req["expected"]=json!("a".repeat(64));
        let (url,verb,body)=parse_request(req.clone())?.destination(1234)?;
        assert!(url.path().ends_with("/region-votes/3"));
        assert_eq!(verb, Method::POST);
        assert_eq!(body,Some(json!({"expected":"a".repeat(64)})));
        req["path"]=json!("bad");
        assert!(parse_request(req.clone()).is_err());
        req.as_object_mut().unwrap().remove("path");
        req["op"]=json!("region_vote_export");
        req["destination"]=json!(std::env::temp_dir().join("result.zip"));
        let (url,verb,body)=parse_request(req.clone())?.destination(1234)?;
        assert!(url.path().ends_with("/region-votes/3/export"));
        assert_eq!(url.query(),Some(format!("expected={}","a".repeat(64)).as_str()));
        assert_eq!(verb, Method::GET);
        assert!(body.is_none());
        req["expected"]=json!("../../");
        assert!(parse_request(req).is_err());
        Ok(())
    }

    #[test]
    fn inference_routes_do_not_allow_training_paths_or_arbitrary_downloads() -> Result<(), ForwardError> {
        let sid="00000000-0000-0000-0000-000000000001";
        let mid="00000000-0000-0000-0000-000000000002";
        let rid="00000000-0000-0000-0000-000000000003";
        for action in ["get","cancel","result","focus"] {
            let request=parse_request(json!({"op":"inference_task","id":sid,"model_id":mid,"run_id":rid,"action":action}))?;
            let (url,method,body)=request.destination(1234)?;
            let suffix=match action {"cancel"=>"/cancel","result"=>"/result","focus"=>"/focus",_=>""};
            assert_eq!(url.path(),format!("/api/v1/agent/sessions/{sid}/experiment-history/{mid}/inferences/{rid}{suffix}"));
            assert_eq!(method,if ["cancel","focus"].contains(&action){Method::POST}else{Method::GET});
            assert!(body.is_none());
        }
        let request=parse_request(json!({"op":"inference_plot","id":sid,"model_id":mid,"run_id":rid,"file_index":0}))?;
        assert!(request.destination(1234)?.0.path().ends_with("/plots/0"));
        let input=parse_request(json!({"op":"inference_plot","id":sid,"model_id":mid,"run_id":rid,"file_index":0,"kind":"input"}))?;
        assert_eq!(input.destination(1234)?.0.query(),Some("kind=input"));
        assert!(parse_request(json!({"op":"inference_plot","id":sid,"model_id":mid,"run_id":rid,"file_index":0,"kind":"model.joblib"})).is_err());
        assert!(parse_request(json!({"op":"inference_task","id":sid,"model_id":mid,"run_id":rid,"action":"train"})).is_err());
        assert!(parse_request(json!({"op":"inference_plot","id":sid,"model_id":mid,"run_id":rid,"file_index":-1})).is_err());
        assert!(parse_request(json!({"op":"inference_task","id":sid,"model_id":"../model","run_id":rid,"action":"get"})).is_err());
        assert!(parse_request(json!({"op":"inference_export","id":sid,"model_id":mid,"run_id":rid,"destination":"relative.zip"})).is_err());
        assert!(parse_request(json!({"op":"inference_export","id":sid,"model_id":mid,"run_id":rid,"destination":std::env::temp_dir().join("report.html")})).is_err());
        assert!(parse_request(json!({"op":"inference_task","id":sid,"model_id":mid,"run_id":rid,"action":"get","url":"http://other"})).is_err());
        Ok(())
    }

    #[test]
    fn report_download_checks_identity_and_never_overwrites() -> Result<(), Box<dyn std::error::Error>> {
        use std::{io::Write, net::TcpListener, thread};
        let sid = "00000000-0000-0000-0000-000000000001";
        let tid = "00000000-0000-0000-0000-000000000002";
        let stamp = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos();
        let folder = std::env::temp_dir().join(format!("spectrum-result-{}-{stamp}",std::process::id()));
        std::fs::create_dir(&folder)?;
        let run = (|| -> Result<(), Box<dyn std::error::Error>> {
            for valid_identity in [false, true] {
                let listener = TcpListener::bind(("127.0.0.1",0))?;
                listener.set_nonblocking(true)?;
                let identity = crate::handshake::parse(&serde_json::to_vec(&json!({
                    "boot_id":"1234abcd","pid":123,"port":listener.local_addr()?.port(),
                    "token":"0123456789abcdef0123456789abcdef","protocol":1,"version":"0.1.0",
                    "process_created_at":"2026-10-19T00:00:00.000Z","started_at":"2026-10-19T00:00:00.000Z"
                }))?)?;
                let path = folder.join("report.html");
                let request = parse_request(json!({"op":"experiment_export","id":sid,"task_id":tid,"kind":"report","destination":path}))?;
                let server = thread::spawn(move || -> std::io::Result<String> {
                    let deadline = std::time::Instant::now()+Duration::from_secs(5);
                    let mut socket = loop {
                        match listener.accept() {
                            Ok((socket,_))=>break socket,
                            Err(error) if error.kind()==std::io::ErrorKind::WouldBlock => {
                                if std::time::Instant::now()>=deadline { return Err(std::io::Error::other("stub accept timeout")); }
                                thread::sleep(Duration::from_millis(2));
                            }
                            Err(error)=>return Err(error),
                        }
                    };
                    socket.set_nonblocking(false)?;
                    socket.set_read_timeout(Some(Duration::from_secs(3)))?;
                    let mut incoming=Vec::new();
                    while !incoming.ends_with(b"\r\n\r\n") && incoming.len()<65536 {
                        let mut byte=[0];
                        if socket.read(&mut byte)?==0 { return Err(std::io::Error::other("incomplete request")); }
                        incoming.push(byte[0]);
                    }
                    let boot=if valid_identity {"1234abcd"} else {"different"};
                    socket.write_all(format!("HTTP/1.1 200 OK\r\nConnection: close\r\nX-SpectrumAgent-Boot-Id: {boot}\r\nX-SpectrumAgent-Pid: 123\r\nContent-Type: application/octet-stream\r\nContent-Length: 15\r\n\r\n<html>ok</html>").as_bytes())?;
                    Ok(String::from_utf8_lossy(&incoming).into_owned())
                });
                let result=forward(&identity,&request);
                let incoming=server.join().map_err(|_|std::io::Error::other("stub thread failed"))??;
                assert!(incoming.starts_with(&format!("GET /api/v1/agent/sessions/{sid}/experiments/{tid}/export/report ")));
                assert!(incoming.to_ascii_lowercase().contains("authorization: bearer 0123456789abcdef0123456789abcdef"));
                if valid_identity {
                    assert_eq!(result?["saved"],true);
                    assert_eq!(std::fs::read(&path)?,b"<html>ok</html>");
                    assert_eq!(forward(&identity,&request).err().map(|e|e.error),Some("EXPORT_DESTINATION_EXISTS".into()));
                    assert_eq!(std::fs::read(&path)?,b"<html>ok</html>");
                } else {
                    assert_eq!(result.err().map(|e|e.error),Some("SESSION_IDENTITY_MISMATCH".into()));
                    assert!(!path.exists());
                }
            }
            assert_eq!(std::fs::read_dir(&folder)?.count(),1); // no partial download remains
            Ok(())
        })();
        std::fs::remove_file(folder.join("report.html")).ok();
        std::fs::remove_dir(folder)?;
        run
    }
    #[test]
    fn csv_download_checks_identity_fixed_route_and_never_overwrites() -> Result<(), Box<dyn std::error::Error>> {
        use std::{io::Write, net::TcpListener, thread};
        let tid = "00000000-0000-0000-0000-000000000002";
        let stamp = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos();
        let folder = std::env::temp_dir().join(format!("spectrum-csv-result-{}-{stamp}",std::process::id()));
        std::fs::create_dir(&folder)?;
        let run = (|| -> Result<(), Box<dyn std::error::Error>> {
            for valid_identity in [false, true] {
                let listener = TcpListener::bind(("127.0.0.1",0))?;
                listener.set_nonblocking(true)?;
                let identity = crate::handshake::parse(&serde_json::to_vec(&json!({
                    "boot_id":"1234abcd","pid":123,"port":listener.local_addr()?.port(),
                    "token":"0123456789abcdef0123456789abcdef","protocol":1,"version":"0.1.0",
                    "process_created_at":"2026-10-19T00:00:00.000Z","started_at":"2026-10-19T00:00:00.000Z"
                }))?)?;
                let path = folder.join("data.csv");
                let request = parse_request(json!({"op":"spectral_table_download","table_id":tid,"filename":"data.csv","destination":path}))?;
                let server = thread::spawn(move || -> std::io::Result<String> {
                    let deadline = std::time::Instant::now()+Duration::from_secs(5);
                    let mut socket = loop {
                        match listener.accept() {
                            Ok((socket,_))=>break socket,
                            Err(error) if error.kind()==std::io::ErrorKind::WouldBlock => {
                                if std::time::Instant::now()>=deadline { return Err(std::io::Error::other("stub accept timeout")); }
                                thread::sleep(Duration::from_millis(2));
                            }
                            Err(error)=>return Err(error),
                        }
                    };
                    socket.set_nonblocking(false)?;
                    socket.set_read_timeout(Some(Duration::from_secs(3)))?;
                    let mut incoming=Vec::new();
                    while !incoming.ends_with(b"\r\n\r\n") && incoming.len()<65536 {
                        let mut byte=[0];
                        if socket.read(&mut byte)?==0 { return Err(std::io::Error::other("incomplete request")); }
                        incoming.push(byte[0]);
                    }
                    let boot=if valid_identity {"1234abcd"} else {"different"};
                    let payload=if valid_identity { b"a,b\n1,2\n".repeat(4_194_305) } else { b"a,b\n1,2\n".to_vec() };
                    socket.write_all(format!("HTTP/1.1 200 OK\r\nConnection: close\r\nX-SpectrumAgent-Boot-Id: {boot}\r\nX-SpectrumAgent-Pid: 123\r\nContent-Type: application/octet-stream\r\nContent-Length: {}\r\n\r\n",payload.len()).as_bytes())?;
                    socket.write_all(&payload)?;
                    Ok(String::from_utf8_lossy(&incoming).into_owned())
                });
                let result=forward(&identity,&request);
                let incoming=server.join().map_err(|_|std::io::Error::other("stub thread failed"))??;
                assert!(incoming.starts_with(&format!("GET /api/v1/agent/spectral-tables/{tid}/files/data.csv ")));
                assert!(incoming.to_ascii_lowercase().contains("authorization: bearer 0123456789abcdef0123456789abcdef"));
                if valid_identity {
                    assert_eq!(result?["saved"],true);
                    let data=std::fs::read(&path)?;
                    assert_eq!(data.len(),8*4_194_305);
                    assert_eq!(&data[..8],b"a,b\n1,2\n");
                    assert_eq!(&data[data.len()-8..],b"a,b\n1,2\n");
                    assert_eq!(forward(&identity,&request).err().map(|e|e.error),Some("EXPORT_DESTINATION_EXISTS".into()));
                    assert!(std::fs::read(&path)?==data,"existing download was overwritten");
                } else {
                    assert_eq!(result.err().map(|e|e.error),Some("SESSION_IDENTITY_MISMATCH".into()));
                    assert!(!path.exists());
                }
            }
            assert_eq!(std::fs::read_dir(&folder)?.count(),1); // no partial download remains
            Ok(())
        })();
        std::fs::remove_file(folder.join("data.csv")).ok();
        std::fs::remove_dir(folder)?;
        run
    }
}
