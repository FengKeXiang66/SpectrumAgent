//! TASK-04 §5.7: fixed annotation operations, never a general HTTP bridge.
pub use crate::datasets_dev::ForwardError;
use crate::handshake::Handshake;
use reqwest::{Method, Url, blocking::Client};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::{io::Read, time::Duration};

// Same transport limit as datasets_dev; TASK-04 §5.7 preserves the #02 boundary.
pub const MAX_RESPONSE_BYTES: u64 = 8 * 1024 * 1024;
// TASK-04 R21: request limit for the dynamic label body, not the response limit.
const MAX_LABEL_BODY_BYTES: usize = 64 * 1024;

#[derive(Deserialize, Serialize)]
#[serde(untagged, deny_unknown_fields)]
pub enum Seed {
    Point { point: [i64; 2] },
    Box { r#box: [i64; 4] },
    Doodle { doodle: Vec<[i64; 2]> },
}

#[derive(Deserialize, Serialize)]
#[serde(untagged, deny_unknown_fields)]
pub enum Geometry {
    Superpixels { superpixels: Vec<u32> },
    Polygon { polygon: Vec<[f64; 2]> },
    Eraser { erase_runs: Vec<[u32; 3]>, revision: u64 },
}

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Action {
    Confirm,
    Erase,
    Uncertain,
}

// Missing optional parameters are omitted from HTTP bodies: the Python request
// models remain the authority for defaults (no second set of defaults in Rust).
// Explicit null is only permitted for label_id/note, as in those request models.
fn optional_present<'de, D, T>(deserializer: D) -> Result<Option<T>, D::Error>
where
    D: serde::Deserializer<'de>,
    T: Deserialize<'de>,
{
    T::deserialize(deserializer).map(Some)
}

#[derive(Deserialize, Serialize)]
#[serde(tag = "op", rename_all = "snake_case", deny_unknown_fields)]
pub enum AnnotationRequest {
    BandSelection { id: String, body: Value },
    SchemePreview { id: String, body: Value },
    PreparationStart { id: String, body: Value },
    PreparationRead { id: String, body: Value },
    PreparationOverview { id: String, body: Value },
    PreparationThumbnail { id: String },
    PreparationCancel { id: String, body: Value },
    PreparationRetry { id: String, body: Value },
    AutoPick { id: String, body: Value },
    AutoEvaluation { id: String, body: Value },
    AutoStandards { id: String, body: Value },
    AutoReferences { id: String, body: Value },
    ImageClass { id: String, body: Value },
    AutoStart { id: String, body: Value },
    AutoRead { id: String, body: Value },
    AutoCancel { id: String, body: Value },
    AutoPreview { id: String, body: Value },
    AutoReview { id: String, body: Value },
    AutoDecide { id: String, body: Value },
    AutoSummary { id: String, body: Value },
    AutoSubmit { id: String, body: Value },
    SamStatus {},
    SamView { id: String, body: Value },
    SamPredict { id: String, body: Value },
    SamTrim { id: String, body: Value },
    SamAccept { id: String, body: Value },
    SamReject { id: String, body: Value },
    GetSuperpixels {
        id: String,
    },
    Superpixels {
        id: String,
        #[serde(
            default,
            deserialize_with = "optional_present",
            skip_serializing_if = "Option::is_none"
        )]
        n_segments: Option<u32>,
        #[serde(
            default,
            deserialize_with = "optional_present",
            skip_serializing_if = "Option::is_none"
        )]
        compactness: Option<f64>,
        #[serde(
            default,
            deserialize_with = "optional_present",
            skip_serializing_if = "Option::is_none"
        )]
        pca_components: Option<u32>,
        #[serde(
            default,
            deserialize_with = "optional_present",
            skip_serializing_if = "Option::is_none"
        )]
        force: Option<bool>,
    },
    Diffuse {
        id: String,
        seed: Seed,
        #[serde(
            default,
            deserialize_with = "optional_present",
            skip_serializing_if = "Option::is_none"
        )]
        threshold: Option<f64>,
        #[serde(
            default,
            deserialize_with = "optional_present",
            skip_serializing_if = "Option::is_none"
        )]
        queue_min_similarity: Option<f64>,
    },
    Regions {
        id: String,
        #[serde(skip_serializing_if = "Option::is_none")]
        label_id: Option<String>,
        geometry: Geometry,
        action: Action,
    },
    Undo {
        id: String,
    },
    Working {
        id: String,
    },
    Validate {
        id: String,
    },
    Save {
        id: String,
        #[serde(skip_serializing_if = "Option::is_none")]
        note: Option<String>,
    },
    Current { id: String },
    Export {
        id: String, format: String,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        annotation_version_id: Option<String>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        precision: Option<String>,
    },
    ExportDirectory { id: String },
    Projects {},
    Labels {
        project_id: String,
    },
    AddLabel {
        body: Value,
    },
    Catalog {},
    PatchLabel { label_id: String, body: Value },
    DeleteLabel { label_id: String, #[serde(default)] confirm: bool, #[serde(default)] only_unused: bool },
    MergeLabels { body: Value },
    FolderContext { body: Value },
    FolderMapping { body: Value },
    FolderUndo { body: Value },
    ImportTreePreview { body: Value },
    ImportTreeApply { body: Value },
    AssignSamples { body: Value },
    SampleLabels {
        #[serde(default, deserialize_with = "optional_present", skip_serializing_if = "Option::is_none")]
        project_id: Option<String>,
    },
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct MergeLabelsBody { source_id: String, target_id: String }

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct FolderContext { project_id: String }

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct MappingBody {
    project_id: String, session_id: String, intake_id: String, action: String,
    table: Option<String>, sheet: Option<String>, plan: Option<Value>,
    page: Option<u32>, status: Option<String>, preview_token: Option<String>,
    confirm_changes: Option<bool>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct FolderUndo { project_id: String, batch_id: String }

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct TreeRule {
    directory: String,
    label_id: Option<String>,
    name: Option<String>,
    #[serde(default)]
    exclude: bool,
    #[serde(default)]
    same_class: bool,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct TreeScope {
    project_id: String, root: String,
    cube_ids: Vec<String>,
    #[serde(default, deserialize_with = "optional_present")]
    depth: Option<u8>,
    #[serde(default, deserialize_with = "optional_present")]
    mode: Option<String>,
    #[serde(default)]
    rules: Vec<TreeRule>,
    #[serde(default, deserialize_with = "optional_present")]
    preview_token: Option<String>,
}

fn hex_id(s: &str, len: usize) -> bool {
    s.len() == len && s.bytes().all(|b| b.is_ascii_hexdigit())
}

fn valid_plan(body: &Value, apply: bool) -> Result<bool, ForwardError> {
    let b: TreeScope = label_body(body)?;
    let mut ids = std::collections::HashSet::new();
    for id in &b.cube_ids {
        uuid(id, "INVALID_DATASET_ID")?;
        if !ids.insert(id) { return Ok(false); }
    }
    let mut paths = std::collections::HashSet::new();
    for rule in &b.rules {
        let path = &rule.directory;
        if !paths.insert(path) || path.contains(['\\', ':', '\0'])
            || (path != "." && path.split('/').any(|p| p.is_empty() || p == "." || p == ".."))
            || (rule.same_class && !matches!(b.mode.as_deref(), Some("prefill" | "folder_spectral")))
            || (rule.exclude && (rule.same_class || rule.label_id.is_some() || rule.name.is_some()))
            || rule.name.as_ref().is_some_and(|n| n.trim().is_empty() || rule.label_id.is_some())
        { return Ok(false); }
        if let Some(id) = &rule.label_id { uuid(id, "INVALID_LABEL_ID")?; }
    }
    let token_ok = match (&b.preview_token, apply) {
        (None, false) => true,
        (Some(t), true) => t.split_once('.').is_some_and(|(id, hash)| hex_id(id, 32) && hex_id(hash, 64)),
        _ => false,
    };
    Ok(tree_scope(&b.project_id, &b.root, b.depth)? && token_ok
        && (1..=1000).contains(&ids.len()) && b.rules.len() <= 1000
        && matches!(b.mode.as_deref(), None | Some("image" | "prefill" | "folder_spectral")))
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct AssignSamplesBody { project_id: String, cube_ids: Vec<String>, label_id: String, source: String }

fn label_body<T: serde::de::DeserializeOwned>(body: &Value) -> Result<T, ForwardError> {
    if serde_json::to_vec(body).map_err(|_| invalid_request())?.len() > MAX_LABEL_BODY_BYTES {
        return Err(ForwardError::new("REQUEST_TOO_LARGE", "标签请求超过64KiB上限"));
    }
    serde_json::from_value(body.clone()).map_err(|_| invalid_request())
}

fn color(value: &str) -> bool {
    value.len() == 7 && value.starts_with('#') && value.bytes().skip(1).all(|b| b.is_ascii_hexdigit())
}

fn tree_scope(project_id: &str, root: &str, depth: Option<u8>) -> Result<bool, ForwardError> {
    uuid(project_id, "INVALID_PROJECT_ID")?;
    // Native absolute path only. The backend's persisted source guard is the
    // authority for registered-root membership, including resolved links.
    Ok(!root.contains('\0') && root.len() <= 4096 && std::path::Path::new(root).is_absolute()
        && !root.replace('\\', "/").split('/').any(|s| s == "..")
        && depth.is_none_or(|d| (1..=10).contains(&d)))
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
    // Never include serde's error text: unknown keys/values can contain secrets.
    ForwardError::new("INVALID_REQUEST", "标注请求字段、类型或取值非法")
}

// The command accepts JSON only to convert deserialization failures to the
// existing structured envelope. No unvalidated Value reaches the transport.
pub fn parse_request(value: Value) -> Result<AnnotationRequest, ForwardError> {
    let request: AnnotationRequest =
        serde_json::from_value(value).map_err(|_| invalid_request())?;
    request.validate()?;
    Ok(request)
}

impl AnnotationRequest {
    fn id(&self) -> Option<&str> {
        match self {
            Self::BandSelection { id, .. } | Self::SchemePreview { id, .. } => Some(id),
            Self::PreparationStart { id, .. } | Self::PreparationRead { id, .. }
            | Self::PreparationOverview { id, .. } | Self::PreparationThumbnail { id }
            | Self::PreparationCancel { id, .. } | Self::PreparationRetry { id, .. }
            | Self::AutoEvaluation { id, .. } | Self::AutoStandards { id, .. } | Self::AutoReferences { id, .. } | Self::AutoPick { id, .. } | Self::ImageClass { id, .. } | Self::AutoStart { id, .. } | Self::AutoRead { id, .. }
            | Self::AutoCancel { id, .. } | Self::AutoPreview { id, .. } | Self::AutoReview { id, .. } | Self::AutoDecide { id, .. } | Self::AutoSummary { id, .. } | Self::AutoSubmit { id, .. } => Some(id),
            Self::SamView { id, .. } | Self::SamPredict { id, .. } | Self::SamTrim { id, .. } | Self::SamAccept { id, .. } | Self::SamReject { id, .. } => Some(id),
            Self::SamStatus {} => None,
            Self::Superpixels { id, .. }
            | Self::GetSuperpixels { id }
            | Self::Diffuse { id, .. }
            | Self::Regions { id, .. }
            | Self::Undo { id }
            | Self::Working { id }
            | Self::Validate { id }
            | Self::Save { id, .. }
            | Self::Export { id, .. }
            | Self::ExportDirectory { id }
            | Self::Current { id } => Some(id),
            Self::Projects {} | Self::Labels { .. } | Self::AddLabel { .. } | Self::Catalog {}
            | Self::PatchLabel { .. } | Self::DeleteLabel { .. } | Self::MergeLabels { .. }
            | Self::FolderContext { .. } | Self::FolderMapping { .. } | Self::FolderUndo { .. } | Self::ImportTreePreview { .. } | Self::ImportTreeApply { .. }
            | Self::AssignSamples { .. } | Self::SampleLabels { .. } => {
                None
            }
        }
    }

    fn validate(&self) -> Result<(), ForwardError> {
        if let Some(id) = self.id() {
            uuid(id, "INVALID_DATASET_ID")?;
        }
        let valid = match self {
            Self::BandSelection { body, .. } | Self::SchemePreview { body, .. } => body.is_object()
                && serde_json::to_vec(body).map_err(|_| invalid_request())?.len() <= 65536,
            Self::PreparationThumbnail { .. } => true,
            Self::ImageClass { body, .. } => body.is_object() && serde_json::to_vec(body).map_err(|_| invalid_request())?.len() <= 1024,
            Self::PreparationOverview { body, .. } |
            Self::PreparationStart { body, .. } | Self::PreparationRead { body, .. }
            | Self::PreparationCancel { body, .. } | Self::PreparationRetry { body, .. }
            | Self::AutoEvaluation { body, .. } | Self::AutoStandards { body, .. } | Self::AutoReferences { body, .. } | Self::AutoPick { body, .. } | Self::AutoStart { body, .. } | Self::AutoRead { body, .. } | Self::AutoCancel { body, .. }
            | Self::AutoPreview { body, .. } | Self::AutoReview { body, .. } | Self::AutoDecide { body, .. } | Self::AutoSummary { body, .. } | Self::AutoSubmit { body, .. } =>
                body.is_object() && serde_json::to_vec(body).map_err(|_| invalid_request())?.len() <= 65536,
            Self::SamView { body, .. } | Self::SamPredict { body, .. } | Self::SamTrim { body, .. } | Self::SamAccept { body, .. } | Self::SamReject { body, .. } => body.is_object() && serde_json::to_vec(body).map_err(|_| invalid_request())?.len() <= 65536,
            Self::Superpixels {
                n_segments,
                compactness,
                pca_components,
                ..
            } => {
                n_segments.is_none_or(|v| v > 0)
                    && pca_components.is_none_or(|v| v > 0)
                    && compactness.is_none_or(|v| v.is_finite() && v > 0.0)
            }
            Self::Diffuse {
                seed,
                threshold,
                queue_min_similarity,
                ..
            } => {
                !matches!(seed, Seed::Doodle { doodle } if doodle.is_empty())
                    && [threshold, queue_min_similarity]
                        .into_iter()
                        .all(|v| v.is_none_or(|v| v.is_finite() && (-1.0..=1.0).contains(&v)))
            }
            Self::Regions { geometry, action, label_id, .. } => match geometry {
                Geometry::Eraser { erase_runs, .. } => {
                    matches!(action, Action::Erase) && label_id.is_none()
                        && (1..=5000).contains(&erase_runs.len())
                        && erase_runs.iter().all(|run| run[2] > 0)
                }
                Geometry::Superpixels { superpixels } => !superpixels.is_empty(),
                Geometry::Polygon { polygon } => {
                    polygon.len() >= 3 && polygon.iter().flatten().all(|v| v.is_finite())
                }
            },
            // TASK-04 R19: note <= 2000 Unicode characters, matching Pydantic.
            Self::Save { note, .. } => note.as_ref().is_none_or(|v| v.chars().count() <= 2000),
            Self::Export { format, annotation_version_id, precision, .. } => {
                if let Some(version) = annotation_version_id { uuid(version, "INVALID_VERSION_ID")?; }
                ["csv", "npz", "mat"].contains(&format.as_str())
                    && precision.as_ref().is_none_or(|p| matches!(p.as_str(), "preserve" | "float32_lossy"))
            },
            Self::Labels { project_id } => {
                uuid(project_id, "INVALID_PROJECT_ID")?;
                true
            }
            Self::AddLabel { body } => {
                if serde_json::to_vec(body)
                    .map_err(|_| invalid_request())?
                    .len()
                    > MAX_LABEL_BODY_BYTES
                {
                    return Err(ForwardError::new(
                        "REQUEST_TOO_LARGE",
                        "标签请求超过64KiB上限",
                    ));
                }
                true
            }
            Self::PatchLabel { label_id, body } => {
                uuid(label_id, "INVALID_LABEL_ID")?;
                let object: serde_json::Map<String, Value> = label_body(body)?;
                !object.is_empty() && object.iter().all(|(key, value)| match key.as_str() {
                    "name" | "tree_path" => value.as_str().is_some_and(|s| !s.trim().is_empty()),
                    "color_hex" => value.as_str().is_some_and(color),
                    "shortcut_key" => value.is_null() || value.as_u64().is_some_and(|n| n <= 9),
                    _ => false,
                })
            }
            Self::DeleteLabel { label_id, .. } => { uuid(label_id, "INVALID_LABEL_ID")?; true }
            Self::MergeLabels { body } => {
                let b: MergeLabelsBody = label_body(body)?;
                uuid(&b.source_id, "INVALID_LABEL_ID")?;
                uuid(&b.target_id, "INVALID_LABEL_ID")?;
                !b.source_id.eq_ignore_ascii_case(&b.target_id)
            }
            Self::FolderMapping { body } => {
                let b: MappingBody = label_body(body)?;
                uuid(&b.project_id, "INVALID_PROJECT_ID")?;
                uuid(&b.session_id, "INVALID_SESSION_ID")?;
                uuid(&b.intake_id, "INVALID_INTAKE_ID")?;
                matches!(b.action.as_str(), "discover" | "suggest" | "preview" | "edit" | "apply")
                    && (b.action != "edit" || b.preview_token.is_some())
                    && b.table.as_ref().is_none_or(|s| s.is_empty() || hex_id(s, 24))
                    && b.sheet.as_ref().is_none_or(|s| s.chars().count() <= 64)
                    && b.status.as_ref().is_none_or(|s| s.len() <= 32)
                    && b.page.unwrap_or(0) <= 100000
                    && (b.action == "apply" || b.confirm_changes.is_none())
                    && b.plan.as_ref().is_none_or(Value::is_object)
                    && (b.action != "apply" || (b.plan.is_some() && b.preview_token.as_ref().is_some_and(|s|
                        s.split_once('.').is_some_and(|(a,b)| hex_id(a,32) && hex_id(b,64)))))
            }
            Self::FolderContext { body } => {
                let b: FolderContext = label_body(body)?;
                uuid(&b.project_id, "INVALID_PROJECT_ID")?;
                true
            }
            Self::FolderUndo { body } => {
                let b: FolderUndo = label_body(body)?;
                uuid(&b.project_id, "INVALID_PROJECT_ID")?;
                hex_id(&b.batch_id, 32)
            }
            Self::ImportTreePreview { body } => valid_plan(body, false)?,
            Self::ImportTreeApply { body } => {
                if body.get("preview_token").is_none() || body.get("cube_ids").is_none() {
                    return Err(ForwardError::new("FOLDER_STALE", "缺少范围或预览凭据，请重新预览"));
                }
                valid_plan(body, true)?
            }
            Self::AssignSamples { body } => {
                let b: AssignSamplesBody = label_body(body)?;
                uuid(&b.project_id, "INVALID_PROJECT_ID")?;
                uuid(&b.label_id, "INVALID_LABEL_ID")?;
                for id in &b.cube_ids { uuid(id, "INVALID_DATASET_ID")?; }
                (1..=1000).contains(&b.cube_ids.len()) && matches!(b.source.as_str(), "manual" | "dialog")
            }
            Self::SampleLabels { project_id } => {
                if let Some(id) = project_id { uuid(id, "INVALID_PROJECT_ID")?; }
                true
            }
            _ => true,
        };
        if !valid {
            return Err(invalid_request());
        }
        Ok(())
    }

    fn destination(&self, port: u16) -> Result<(Url, Method, Option<Value>), ForwardError> {
        self.validate()?;
        let mut url = Url::parse("http://127.0.0.1/")
            .map_err(|_| ForwardError::new("TRANSPORT", "本机地址构造失败"))?;
        if port == 0 || url.set_port(Some(port)).is_err() {
            return Err(ForwardError::new("TRANSPORT", "握手端口非法"));
        }
        // R21: management operations have no dataset id and use literal paths.
        match self {
            Self::PreparationThumbnail { id } => {
                url.set_path(&format!("/api/v1/datasets/{id}/annotations/preparation/thumbnail"));
                return Ok((url, Method::POST, None));
            }
            Self::PreparationStart { id, body } | Self::PreparationRead { id, body }
            | Self::PreparationOverview { id, body }
            | Self::PreparationCancel { id, body } | Self::PreparationRetry { id, body } => {
                let action = match self { Self::PreparationStart { .. } => "start", Self::PreparationRead { .. } => "read",
                    Self::PreparationOverview { .. } => "overview",
                    Self::PreparationCancel { .. } => "cancel", _ => "retry" };
                url.set_path(&format!("/api/v1/datasets/{id}/annotations/preparation/{action}"));
                return Ok((url, Method::POST, Some(body.clone())));
            }
            Self::ImageClass { id, body } => {
                url.set_path(&format!("/api/v1/datasets/{id}/annotations/image-class"));
                return Ok((url, Method::POST, Some(body.clone())));
            }
            Self::AutoEvaluation { id, body } | Self::AutoStandards { id, body } | Self::AutoReferences { id, body } | Self::AutoPick { id, body } | Self::AutoStart { id, body } | Self::AutoRead { id, body } | Self::AutoCancel { id, body }
            | Self::AutoPreview { id, body } | Self::AutoReview { id, body } | Self::AutoDecide { id, body } | Self::AutoSummary { id, body } | Self::AutoSubmit { id, body } => {
                let action = match self { Self::AutoEvaluation { .. } => "evaluation", Self::AutoStandards { .. } => "standards", Self::AutoReferences { .. } => "references", Self::AutoPick { .. } => "pick", Self::AutoStart { .. } => "start", Self::AutoRead { .. } => "read",
                    Self::AutoCancel { .. } => "cancel", Self::AutoPreview { .. } => "preview",
                    Self::AutoDecide { .. } => "decide", Self::AutoSummary { .. } => "summary",
                    Self::AutoSubmit { .. } => "submit", _ => "review" };
                url.set_path(&format!("/api/v1/datasets/{id}/annotations/auto/{action}"));
                return Ok((url, Method::POST, Some(body.clone())));
            }
            Self::BandSelection { id, body } => {
                url.set_path(&format!("/api/v1/datasets/{id}/annotations/band-selection"));
                return Ok((url, Method::POST, Some(body.clone())));
            }
            Self::SchemePreview { id, body } => {
                url.set_path(&format!("/api/v1/datasets/{id}/annotations/scheme-preview"));
                return Ok((url, Method::POST, Some(body.clone())));
            }
            Self::SamStatus {} => {
                url.set_path("/api/v1/annotations/sam/status");
                return Ok((url, Method::GET, None));
            }
            Self::SamView { id, body } | Self::SamPredict { id, body } | Self::SamTrim { id, body } | Self::SamAccept { id, body } | Self::SamReject { id, body } => {
                let action = match self { Self::SamView { .. } => "view", Self::SamPredict { .. } => "predict", Self::SamTrim { .. } => "trim", Self::SamAccept { .. } => "accept", _ => "reject" };
                url.set_path(&format!("/api/v1/datasets/{id}/annotations/sam/{action}"));
                return Ok((url, Method::POST, Some(body.clone())));
            }
            Self::Projects {} => {
                url.set_path("/api/v1/projects");
                return Ok((url, Method::GET, None));
            }
            Self::Labels { project_id } => {
                url.set_path("/api/v1/labels");
                // Strict uuid() validation above makes this a canonical hex/hyphen
                // value. Approved R21 correction: no new dependency or parser.
                url.set_query(Some(&format!(
                    "project_id={}",
                    project_id.to_ascii_lowercase()
                )));
                return Ok((url, Method::GET, None));
            }
            Self::AddLabel { body } => {
                url.set_path("/api/v1/labels");
                return Ok((url, Method::POST, Some(body.clone())));
            }
            Self::Catalog {} => {
                url.set_path("/api/v1/catalog/plastic");
                return Ok((url, Method::GET, None));
            }
            Self::PatchLabel { label_id, body } => {
                url.set_path(&format!("/api/v1/labels/{label_id}"));
                return Ok((url, Method::PATCH, Some(body.clone())));
            }
            Self::DeleteLabel { label_id, confirm, only_unused } => {
                url.set_path(&format!("/api/v1/labels/{label_id}"));
                let body = if *only_unused {
                    serde_json::json!({"confirm":confirm,"only_unused":true})
                } else {
                    serde_json::json!({"confirm":confirm})
                };
                return Ok((url, Method::DELETE, Some(body)));
            }
            Self::MergeLabels { body } => {
                url.set_path("/api/v1/labels/merge");
                return Ok((url, Method::POST, Some(body.clone())));
            }
            Self::FolderMapping { body } => {
                url.set_path("/api/v1/labels/import-tree/mapping");
                return Ok((url, Method::POST, Some(body.clone())));
            }
            Self::FolderContext { body } | Self::FolderUndo { body } => {
                url.set_path(if matches!(self, Self::FolderUndo { .. }) {
                    "/api/v1/labels/import-tree/undo"
                } else {
                    "/api/v1/labels/import-tree/context"
                });
                return Ok((url, Method::POST, Some(body.clone())));
            }
            Self::ImportTreePreview { body } => {
                url.set_path("/api/v1/labels/import-tree/preview");
                return Ok((url, Method::POST, Some(body.clone())));
            }
            Self::ImportTreeApply { body } => {
                url.set_path("/api/v1/labels/import-tree/apply");
                return Ok((url, Method::POST, Some(body.clone())));
            }
            Self::AssignSamples { body } => {
                url.set_path("/api/v1/labels/assign-samples");
                return Ok((url, Method::POST, Some(body.clone())));
            }
            Self::SampleLabels { project_id } => {
                url.set_path("/api/v1/sample-labels");
                if let Some(id) = project_id { url.set_query(Some(&format!("project_id={}", id.to_ascii_lowercase()))); }
                return Ok((url, Method::GET, None));
            }
            _ => {}
        }
        // Keep the nine audited dataset routes and original id spelling intact.
        let (suffix, method, has_body) = match self {
            Self::GetSuperpixels { .. } => ("superpixels".to_owned(), Method::GET, false),
            Self::Superpixels { .. } => ("superpixels".to_owned(), Method::POST, true),
            Self::Diffuse { .. } => ("diffuse".to_owned(), Method::POST, true),
            Self::Regions { .. } => ("annotations/regions".to_owned(), Method::POST, true),
            Self::Undo { .. } => ("annotations/undo".to_owned(), Method::POST, false),
            Self::Working { .. } => ("annotations/working".to_owned(), Method::GET, false),
            Self::Validate { .. } => ("annotations/validate".to_owned(), Method::POST, false),
            Self::Save { .. } => ("annotations/save".to_owned(), Method::POST, true),
            Self::Current { .. } => ("annotations".to_owned(), Method::GET, false),
            Self::Export { .. } => ("annotations/export".to_owned(), Method::POST, true),
            Self::ExportDirectory { .. } => ("annotations/export-directory".to_owned(), Method::GET, false),
            _ => return Err(invalid_request()),
        };
        url.set_path(&format!(
            "/api/v1/datasets/{}/{suffix}",
            self.id().ok_or_else(invalid_request)?
        ));
        let body = if has_body {
            let mut value = serde_json::to_value(self).map_err(|_| invalid_request())?;
            let object = value.as_object_mut().ok_or_else(invalid_request)?;
            object.remove("op");
            object.remove("id");
            Some(value)
        } else {
            None
        };
        Ok((url, method, body))
    }
}

// Each save request runs a serial loop over the selected images. Keep the
// shared client's short deadline for regular reads and cancellation requests.
fn save_timeout(request: &AnnotationRequest) -> Option<Duration> {
    use AnnotationRequest::{AutoSubmit, AutoSummary};
    let seconds = match request {
        AutoSummary { body, .. } => {
            let count = body.get("cube_ids")?.as_array()?.len().min(1000);
            30 + 5 * count
        }
        AutoSubmit { body, .. } => {
            let count = body.get("revisions")?.as_object()?.len().min(1000);
            60 + 15 * count
        }
        _ => return None,
    };
    Some(Duration::from_secs(seconds as u64))
}

pub fn forward(identity: &Handshake, request: &AnnotationRequest) -> Result<Value, ForwardError> {
    let (url, method, body) = request.destination(identity.port)?;
    let long_request = matches!(request, AnnotationRequest::SamView { .. } | AnnotationRequest::SamPredict { .. }
        | AnnotationRequest::BandSelection { .. } | AnnotationRequest::SchemePreview { .. } | AnnotationRequest::FolderMapping { .. }
        | AnnotationRequest::AutoEvaluation { .. } | AnnotationRequest::AutoStandards { .. } | AnnotationRequest::AutoReferences { .. } | AnnotationRequest::ImportTreePreview { .. } | AnnotationRequest::ImportTreeApply { .. });
    let client = crate::http_client::shared(if long_request { "sam-local" } else { "domain-short" }, || Client::builder()
        .no_proxy()
        .redirect(reqwest::redirect::Policy::none())
        .connect_timeout(Duration::from_millis(500))
        .timeout(Duration::from_secs(if long_request { 180 } else { 30 })))
        .map_err(|_| ForwardError::new("TRANSPORT", "本机请求初始化失败"))?;
    let mut outgoing = client.request(method, url).bearer_auth(identity.token());
    if let Some(timeout) = save_timeout(request) {
        outgoing = outgoing.timeout(timeout);
    }
    if let Some(body) = body {
        outgoing = outgoing.json(&body);
    }
    let response = outgoing.send().map_err(|error| {
        let message = match request {
            AnnotationRequest::AutoSummary { .. } if error.is_timeout() =>
                "保存前核对超时，尚未提交保存。请重新核对或缩小保存范围。",
            AnnotationRequest::AutoSubmit { .. } =>
                "未收到完整保存回执，部分图片可能已保存。请点击「重查本次提交」。",
            _ if error.is_connect() => "无法连接本机数据引擎，请检查引擎是否正在运行",
            _ => "数据引擎请求失败或超时",
        };
        ForwardError::new("TRANSPORT", message)
    })?;
    // Identity is checked before status and body, including errors and redirects.
    let header = |key| response.headers().get(key).and_then(|v| v.to_str().ok());
    if header("X-SpectrumAgent-Boot-Id") != Some(identity.boot_id.as_str())
        || header("X-SpectrumAgent-Pid") != Some(identity.pid.to_string().as_str())
    {
        return Err(ForwardError::new(
            "DATASET_IDENTITY_MISMATCH",
            "数据响应与本代引擎身份不匹配",
        ));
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
    if bytes
        .windows(identity.token().len())
        .any(|slice| slice == identity.token().as_bytes())
    {
        return Err(ForwardError::new(
            "SENSITIVE_RESPONSE",
            "数据响应包含敏感身份信息，已拒绝转发",
        ));
    }
    let value: Value = serde_json::from_slice(&bytes)
        .map_err(|_| ForwardError::new("INVALID_BODY", "数据响应不是有效JSON"))?;
    // JSON escapes must not let a reflected credential cross the bridge either.
    let canonical = serde_json::to_vec(&value)
        .map_err(|_| ForwardError::new("INVALID_BODY", "数据响应无法序列化"))?;
    if canonical
        .windows(identity.token().len())
        .any(|slice| slice == identity.token().as_bytes())
    {
        return Err(ForwardError::new(
            "SENSITIVE_RESPONSE",
            "数据响应包含敏感身份信息，已拒绝转发",
        ));
    }
    if !status.is_success() {
        return Err(serde_json::from_value(value)
            .unwrap_or_else(|_| ForwardError::new("HTTP_ERROR", "数据引擎返回错误")));
    }
    Ok(value)
}

#[cfg(test)]
mod tests {
    #[test]
    fn save_deadlines_scale_with_selection_and_leave_other_requests_alone() {
        use super::{save_timeout, AnnotationRequest::*};
        use serde_json::json;
        let id = String::new();
        let summary = AutoSummary { id: id.clone(), body: json!({"cube_ids":vec!["a"; 35]}) };
        let submit = AutoSubmit { id: id.clone(), body: json!({"revisions":{"a":0,"b":3}}) };
        assert_eq!(save_timeout(&summary).unwrap().as_secs(), 205);
        assert_eq!(save_timeout(&submit).unwrap().as_secs(), 90);
        assert!(save_timeout(&AutoSummary { id: id.clone(), body: json!({"cancel_operation":"x"}) }).is_none());
        assert!(save_timeout(&AutoRead { id, body: json!({}) }).is_none());
    }

    #[test]
    fn sam_routes_are_fixed_and_body_is_unwrapped() {
        use serde_json::json;
        let id = "10000000-0000-4000-8000-000000000001";
        for (op, action, body) in [
            ("sam_view", "view", json!({"bands":[5,3,1],"stretch":"auto"})),
            ("sam_predict", "predict", json!({"view_ref":format!("v-{}","a".repeat(64)),"revision":0,"prompt":{"points":[[4,7]],"point_labels":[1]}})),
            ("sam_trim", "trim", json!({"candidate_ref":format!("c-{}","a".repeat(32)),"revision":0,"radius":2})),
            ("sam_accept", "accept", json!({"candidate_ref":format!("c-{}","a".repeat(32)),"revision":0,"label_id":id})),
            ("sam_reject", "reject", json!({"candidate_ref":format!("c-{}","a".repeat(32))})),
        ] {
            let request = super::parse_request(json!({"op":op,"id":id,"body":body})).unwrap();
            let (url, method, forwarded) = request.destination(12345).unwrap();
            assert_eq!(url.as_str(), format!("http://127.0.0.1:12345/api/v1/datasets/{id}/annotations/sam/{action}"));
            assert_eq!(method, reqwest::Method::POST);
            assert_eq!(forwarded, Some(body));
        }
        assert!(super::parse_request(json!({"op":"sam_view","id":"../bad","body":{}})).is_err());
        assert!(super::parse_request(json!({"op":"sam_status","url":"https://example.com"})).is_err());
    }
    #[test]
    fn l2_evidence_and_split_stay_on_existing_routes() {
        let id = "10000000-0000-4000-8000-000000000001";
        for (action, payload) in [
            ("preview", json!({"job_ref":"j","mode":"spectra","candidate_ref":"c"})),
            ("preview", json!({"job_ref":"j","mode":"thumbnails","candidates":["c"]})),
            ("review", json!({"job_ref":"j","action":"split","axis":"y","position":40,"revision":3})),
        ] {
            let input = json!({"op":format!("auto_{action}"),"id":id,"body":payload});
            let (url, method, body) = super::parse_request(input).unwrap().destination(12345).unwrap();
            assert_eq!(url.path(),format!("/api/v1/datasets/{id}/annotations/auto/{action}"));
            assert_eq!(method, reqwest::Method::POST);
            assert_eq!(body,Some(payload));
        }
    }

    #[test]
    fn automatic_routes_are_bounded_to_dataset_annotations() {
        let id = "10000000-0000-4000-8000-000000000001";
        for action in ["start", "read", "cancel", "preview", "review", "pick", "decide", "summary", "submit"] {
            let request = super::parse_request(json!({"op": format!("auto_{action}"), "id":id,"body":{}})).unwrap();
            let (url, method, body) = request.destination(12345).unwrap();
            assert_eq!(url.path(), format!("/api/v1/datasets/{id}/annotations/auto/{action}"));
            assert_eq!(method, reqwest::Method::POST);
            assert_eq!(body, Some(json!({})));
        }
        let evaluation = super::parse_request(json!({"op":"auto_evaluation","id":id,"body":{"action":"read"}})).unwrap();
        assert!(evaluation.destination(9221).unwrap().0.path().ends_with("/auto/evaluation"));
        assert!(super::parse_request(json!({"op":"auto_evaluation","id":id,"body":[]})).is_err());
        let csv = super::parse_request(json!({"op":"auto_standards","id":id,"body":{"action":"current"}})).unwrap();
        assert!(csv.destination(9221).unwrap().0.path().ends_with("/auto/standards"));
        assert!(super::parse_request(json!({"op":"auto_standards","id":id,"body":[]})).is_err());
        let refs = super::parse_request(json!({"op":"auto_references","id":id,"body":{"action":"catalog"}})).unwrap();
        assert!(refs.destination(9221).unwrap().0.path().ends_with("/auto/references"));
        assert!(super::parse_request(json!({"op":"auto_references","id":id,"body":[]})).is_err());
        assert!(super::parse_request(json!({"op":"auto_models","id":id})).is_err());
        let request = super::parse_request(json!({"op":"image_class","id":id,"body":{"revision":1,"previous":null,"label_id":id}})).unwrap();
        assert!(request.destination(12345).unwrap().0.path().ends_with("/annotations/image-class"));
        assert!(super::parse_request(json!({"op":"auto_read","id":"../other","body":{}})).is_err());
        assert!(super::parse_request(json!({"op":"auto_read","id":id,"body":{},"url":"https://example.com"})).is_err());
        assert!(super::parse_request(json!({"op":"auto_start","id":id,"body":{"large":"x".repeat(65536)}})).is_err());
    }
    use super::*;
    use serde_json::json;
    use std::{
        io::{self, Write},
        net::TcpListener,
        thread,
        time::Instant,
    };

    fn exchange(
        status: &str,
        headers: &str,
        body: Vec<u8>,
        length: Option<u64>,
    ) -> Result<Result<Value, ForwardError>, Box<dyn std::error::Error>> {
        exchange_operation(status, headers, body, length, false)
    }

    fn exchange_operation(
        status: &str,
        headers: &str,
        body: Vec<u8>,
        length: Option<u64>,
        get_superpixels: bool,
    ) -> Result<Result<Value, ForwardError>, Box<dyn std::error::Error>> {
        let listener = TcpListener::bind(("127.0.0.1", 0))?;
        let port = listener.local_addr()?.port();
        listener.set_nonblocking(true)?;
        let identity = crate::handshake::parse(&serde_json::to_vec(&json!({
            "boot_id":"1234abcd","pid":123,"port":port,
            "token":"0123456789abcdef0123456789abcdef","protocol":1,"version":"0.1.0",
            "process_created_at":"2026-10-19T00:00:00.000Z","started_at":"2026-10-19T00:00:00.000Z"
        }))?)?;
        let mut response = format!("HTTP/1.1 {status}\r\nConnection: close\r\n{headers}");
        if let Some(length) = length {
            response.push_str(&format!("Content-Length: {length}\r\n"));
        }
        response.push_str("\r\n");
        let server = thread::spawn(move || -> io::Result<()> {
            let deadline = Instant::now() + Duration::from_secs(5);
            let mut socket = loop {
                match listener.accept() {
                    Ok((socket, _)) => break socket,
                    Err(error) if error.kind() == io::ErrorKind::WouldBlock => {
                        if Instant::now() >= deadline {
                            return Err(io::Error::new(
                                io::ErrorKind::TimedOut,
                                "stub server: accept timeout",
                            ));
                        }
                        thread::sleep(Duration::from_millis(2));
                    }
                    Err(error) => return Err(error),
                }
            };
            socket.set_nonblocking(false)?;
            socket.set_read_timeout(Some(Duration::from_secs(3)))?;
            let mut incoming = Vec::new();
            let mut buffer = [0u8; 1024];
            while !incoming.windows(4).any(|part| part == b"\r\n\r\n") {
                let n = socket.read(&mut buffer)?;
                if n == 0 || incoming.len() > 16384 {
                    return Err(io::Error::other("invalid request"));
                }
                incoming.extend_from_slice(&buffer[..n]);
            }
            let incoming = String::from_utf8_lossy(&incoming);
            let suffix = if get_superpixels {
                "superpixels"
            } else {
                "annotations/working"
            };
            assert!(incoming.starts_with(&format!(
                "GET /api/v1/datasets/00000000-0000-0000-0000-000000000001/{suffix} HTTP/1.1"
            )));
            assert!(
                incoming
                    .to_ascii_lowercase()
                    .contains("authorization: bearer ")
            );
            socket.write_all(response.as_bytes())?;
            // The bounded reader may close deliberately before this finishes.
            let _ = socket.write_all(&body);
            Ok(())
        });
        let id = "00000000-0000-0000-0000-000000000001".into();
        let request = if get_superpixels {
            AnnotationRequest::GetSuperpixels { id }
        } else {
            AnnotationRequest::Working { id }
        };
        let result = forward(&identity, &request);
        server
            .join()
            .map_err(|_| io::Error::other("stub thread failed"))??;
        Ok(result)
    }

    const IDENTITY: &str = "X-SpectrumAgent-Boot-Id: 1234abcd\r\nX-SpectrumAgent-Pid: 123\r\n";

    #[test]
    fn response_identity_precedes_status_and_body() -> Result<(), Box<dyn std::error::Error>> {
        for headers in [
            "",
            "X-SpectrumAgent-Boot-Id: deadbeef\r\nX-SpectrumAgent-Pid: 123\r\n",
            "X-SpectrumAgent-Boot-Id: 1234abcd\r\nX-SpectrumAgent-Pid: abc\r\n",
        ] {
            let result = exchange("500 Error", headers, b"not json".to_vec(), Some(8))?;
            assert_eq!(
                result.err().map(|e| e.error),
                Some("DATASET_IDENTITY_MISMATCH".into())
            );
        }
        let value = exchange(
            "200 OK",
            "x-sPectrumAgent-bOoT-iD: 1234abcd\r\nx-spectrumagent-pid: 123\r\n",
            b"{\"ok\":true}".to_vec(),
            Some(11),
        )??;
        assert_eq!(value, json!({"ok":true}));
        Ok(())
    }

    #[test]
    fn declared_and_streaming_response_limits_are_enforced()
    -> Result<(), Box<dyn std::error::Error>> {
        for length in [Some(MAX_RESPONSE_BYTES + 1), None] {
            let body = if length.is_none() {
                vec![b' '; (MAX_RESPONSE_BYTES + 1) as usize]
            } else {
                Vec::new()
            };
            let result = exchange("200 OK", IDENTITY, body, length)?;
            assert_eq!(
                result.err().map(|e| e.error),
                Some("RESPONSE_TOO_LARGE".into())
            );
        }
        Ok(())
    }

    #[test]
    fn redirects_are_not_followed_and_sensitive_bodies_never_leave_rust()
    -> Result<(), Box<dyn std::error::Error>> {
        let result = exchange(
            "307 Redirect",
            &format!("{IDENTITY}Location: http://127.0.0.1:1/forbidden\r\n"),
            b"{}".to_vec(),
            Some(2),
        )?;
        assert_eq!(result.err().map(|e| e.error), Some("HTTP_ERROR".into()));
        let result = exchange(
            "200 OK",
            IDENTITY,
            b"\"0123456789abcdef0123456789abcdef\"".to_vec(),
            Some(34),
        )?;
        let error = result
            .err()
            .ok_or_else(|| io::Error::other("expected sensitive rejection"))?;
        assert_eq!(error.error, "SENSITIVE_RESPONSE");
        assert!(!serde_json::to_string(&error)?.contains("0123456789abcdef"));
        let escaped = format!(
            "\"{}\"",
            "0123456789abcdef0123456789abcdef"
                .chars()
                .map(|c| format!("\\u{:04x}", c as u32))
                .collect::<String>()
        )
        .into_bytes();
        let length = escaped.len() as u64;
        let error = exchange("200 OK", IDENTITY, escaped, Some(length))?
            .err()
            .ok_or_else(|| io::Error::other("expected escaped credential rejection"))?;
        assert_eq!(error.error, "SENSITIVE_RESPONSE");
        Ok(())
    }

    #[test]
    fn structured_sidecar_errors_are_preserved_after_identity_validation()
    -> Result<(), Box<dyn std::error::Error>> {
        let body =
            br#"{"error":"FILE_NOT_FOUND","detail":"source missing","context":{"path":"C:/data"}}"#
                .to_vec();
        let length = body.len() as u64;
        let error = exchange("400 Bad Request", IDENTITY, body, Some(length))?
            .err()
            .ok_or_else(|| io::Error::other("expected error"))?;
        assert_eq!(error.error, "FILE_NOT_FOUND");
        assert_eq!(error.context["path"], "C:/data");
        Ok(())
    }

    const ID: &str = "00000000-0000-0000-0000-000000000001";

    #[test]
    fn get_superpixels_is_fixed_bodyless_get_and_rejects_extras() -> Result<(), ForwardError> {
        let request = parse_request(json!({"op":"get_superpixels","id":ID}))?;
        let (url, method, body) = request.destination(1234)?;
        assert_eq!(
            url.as_str(),
            format!("http://127.0.0.1:1234/api/v1/datasets/{ID}/superpixels")
        );
        assert_eq!(method, Method::GET);
        assert!(body.is_none());
        for extra in ["url", "path", "query", "force", "n_segments", "body"] {
            let mut value = json!({"op":"get_superpixels","id":ID});
            value[extra] = json!("forbidden");
            assert!(parse_request(value).is_err());
        }
        for id in ["../secret", "http://localhost", "", "a/b"] {
            assert!(parse_request(json!({"op":"get_superpixels","id":id})).is_err());
        }
        Ok(())
    }

    #[test]
    fn get_superpixels_preserves_identity_errors_and_response_bound()
    -> Result<(), Box<dyn std::error::Error>> {
        let value = exchange_operation(
            "200 OK",
            IDENTITY,
            b"{\"status\":\"missing\"}".to_vec(),
            Some(20),
            true,
        )??;
        assert_eq!(value["status"], "missing");
        let identity = exchange_operation("200 OK", "", b"{}".to_vec(), Some(2), true)?;
        assert_eq!(
            identity.err().map(|e| e.error),
            Some("DATASET_IDENTITY_MISMATCH".into())
        );
        let oversized = exchange_operation(
            "200 OK",
            IDENTITY,
            Vec::new(),
            Some(MAX_RESPONSE_BYTES + 1),
            true,
        )?;
        assert_eq!(
            oversized.err().map(|e| e.error),
            Some("RESPONSE_TOO_LARGE".into())
        );
        let body = br#"{"error":"SEGMENTATION_CORRUPT","detail":"invalid","context":{}}"#.to_vec();
        let error = exchange_operation(
            "409 Conflict",
            IDENTITY,
            body.clone(),
            Some(body.len() as u64),
            true,
        )?;
        assert_eq!(
            error.err().map(|e| e.error),
            Some("SEGMENTATION_CORRUPT".into())
        );
        Ok(())
    }

    #[test]
    fn all_nine_operations_have_exact_paths_methods_and_bodies() -> Result<(), ForwardError> {
        let cases: [(Value, String, Method, Option<Value>); 8] = [
            (
                json!({"op":"superpixels","id":ID,"n_segments":800,"compactness":0.5,"pca_components":3,"force":true}),
                "superpixels".into(),
                Method::POST,
                Some(json!({"n_segments":800,"compactness":0.5,"pca_components":3,"force":true})),
            ),
            (
                json!({"op":"diffuse","id":ID,"seed":{"point":[1,2]},"threshold":0.92,"queue_min_similarity":0.8}),
                "diffuse".into(),
                Method::POST,
                Some(json!({"seed":{"point":[1,2]},"threshold":0.92,"queue_min_similarity":0.8})),
            ),
            (
                json!({"op":"regions","id":ID,"geometry":{"superpixels":[0,1]},"action":"confirm","label_id":"label"}),
                "annotations/regions".into(),
                Method::POST,
                Some(
                    json!({"geometry":{"superpixels":[0,1]},"action":"confirm","label_id":"label"}),
                ),
            ),
            (
                json!({"op":"undo","id":ID}),
                "annotations/undo".into(),
                Method::POST,
                None,
            ),
            (
                json!({"op":"working","id":ID}),
                "annotations/working".into(),
                Method::GET,
                None,
            ),
            (
                json!({"op":"validate","id":ID}),
                "annotations/validate".into(),
                Method::POST,
                None,
            ),
            (
                json!({"op":"save","id":ID,"note":"备注"}),
                "annotations/save".into(),
                Method::POST,
                Some(json!({"note":"备注"})),
            ),
            (
                json!({"op":"current","id":ID}),
                "annotations".into(),
                Method::GET,
                None,
            ),
        ];
        for (input, suffix, method, body) in cases {
            let (url, actual_method, actual_body) = parse_request(input)?.destination(4321)?;
            assert_eq!(url.scheme(), "http");
            assert_eq!(url.host_str(), Some("127.0.0.1"));
            assert_eq!(url.port(), Some(4321));
            assert_eq!(url.path(), format!("/api/v1/datasets/{ID}/{suffix}"));
            assert_eq!(url.query(), None);
            assert_eq!(url.fragment(), None);
            assert_eq!(actual_method, method);
            assert_eq!(actual_body, body);
        }
        Ok(())
    }

    #[test]
    fn omitted_parameters_stay_omitted_and_all_prompt_geometries_are_typed()
    -> Result<(), ForwardError> {
        for (input, expected) in [
            (json!({"op":"superpixels","id":ID}), json!({})),
            (json!({"op":"save","id":ID}), json!({})),
            (
                json!({"op":"diffuse","id":ID,"seed":{"box":[0,2,0,3]}}),
                json!({"seed":{"box":[0,2,0,3]}}),
            ),
            (
                json!({"op":"diffuse","id":ID,"seed":{"doodle":[[0,0],[2,3]]}}),
                json!({"seed":{"doodle":[[0,0],[2,3]]}}),
            ),
            (
                json!({"op":"regions","id":ID,"geometry":{"polygon":[[0,0],[1,0],[0,1]]},"action":"uncertain"}),
                json!({"geometry":{"polygon":[[0.0,0.0],[1.0,0.0],[0.0,1.0]]},"action":"uncertain"}),
            ),
            (
                json!({"op":"regions","id":ID,"geometry":{"superpixels":[1]},"action":"erase"}),
                json!({"geometry":{"superpixels":[1]},"action":"erase"}),
            ),
            (
                json!({"op":"regions","id":ID,"geometry":{"erase_runs":[[1,2,3],[2,4,1]],"revision":7},"action":"erase"}),
                json!({"geometry":{"erase_runs":[[1,2,3],[2,4,1]],"revision":7},"action":"erase"}),
            ),
        ] {
            assert_eq!(parse_request(input)?.destination(4321)?.2, Some(expected));
        }
        Ok(())
    }

    #[test]
    fn unknown_operations_and_fields_are_structured_and_never_reflect_input()
    -> Result<(), Box<dyn std::error::Error>> {
        for input in [
            json!({"op":"proxy","url":"https://example.com"}),
            json!({"op":"working","id":ID,"body":{}}),
            json!({"op":"superpixels","id":ID,"convert2lab":true}),
            json!({"op":"diffuse","id":ID,"seed":{"point":[0,0],"box":[0,1,0,1]}}),
            json!({"op":"diffuse","id":ID,"seed":{"point":[0,0],"width":2}}),
            json!({"op":"regions","id":ID,"geometry":{"superpixels":[1],"polygon":[[0,0],[1,0],[0,1]]},"action":"uncertain"}),
            json!({"op":"regions","id":ID,"geometry":{"superpixels":[1],"dilate":1},"action":"erase"}),
            json!({"op":"working","id":ID,"0123456789abcdef0123456789abcdef":true}),
        ] {
            let error = parse_request(input)
                .err()
                .ok_or_else(|| io::Error::other("expected rejection"))?;
            assert_eq!(error.error, "INVALID_REQUEST");
            let value = serde_json::to_value(error)?;
            assert!(value["detail"].is_string());
            assert_eq!(value["context"], json!({}));
            assert!(!value.to_string().contains("0123456789abcdef"));
        }
        Ok(())
    }

    #[test]
    fn no_free_url_host_port_path_or_method_can_enter_any_operation() -> Result<(), ForwardError> {
        for op in [
            "superpixels",
            "diffuse",
            "regions",
            "undo",
            "working",
            "validate",
            "save",
            "current",
        ] {
            let mut input = json!({"op":op,"id":ID});
            match op {
                "diffuse" => input["seed"] = json!({"point":[0,0]}),
                "regions" => {
                    input["geometry"] = json!({"superpixels":[0]});
                    input["action"] = json!("uncertain");
                }
                _ => {}
            }
            parse_request(input.clone())?;
            for field in ["url", "host", "port", "path", "method"] {
                let mut bad = input.clone();
                bad[field] = json!("http://example.com/../../health");
                assert!(parse_request(bad).is_err());
            }
        }
        for input in [
            json!({"op":"projects"}),
            json!({"op":"labels","project_id":ID}),
            json!({"op":"add_label","body":{}}),
            json!({"op":"catalog"}),
        ] {
            parse_request(input.clone())?;
            for field in [
                "id", "url", "host", "port", "path", "method", "query", "fragment",
            ] {
                let mut bad = input.clone();
                bad[field] = json!("http://example.com/../../health");
                assert!(parse_request(bad).is_err());
            }
        }
        Ok(())
    }

    #[test]
    fn four_management_operations_have_literal_paths_methods_and_bodies() -> Result<(), ForwardError>
    {
        for (input, path, method, body, query) in [
            (
                json!({"op":"projects"}),
                "/api/v1/projects",
                Method::GET,
                None,
                None,
            ),
            (
                json!({"op":"labels","project_id":ID}),
                "/api/v1/labels",
                Method::GET,
                None,
                Some(format!("project_id={ID}")),
            ),
            (
                json!({"op":"add_label","body":{"project_id":ID,"code":"X"}}),
                "/api/v1/labels",
                Method::POST,
                Some(json!({"project_id":ID,"code":"X"})),
                None,
            ),
            (
                json!({"op":"catalog"}),
                "/api/v1/catalog/plastic",
                Method::GET,
                None,
                None,
            ),
        ] {
            let request = parse_request(input)?;
            assert_eq!(request.id(), None);
            let (url, actual_method, actual_body) = request.destination(4321)?;
            assert_eq!(url.host_str(), Some("127.0.0.1"));
            assert_eq!(url.port(), Some(4321));
            assert_eq!(url.path(), path);
            // No caller-controlled query: only Labels has this constructed pair.
            assert_eq!(url.query(), query.as_deref());
            assert_eq!(url.fragment(), None);
            assert_eq!(actual_method, method);
            assert_eq!(actual_body, body);
        }
        Ok(())
    }

    #[test]
    fn project_query_is_strict_then_lowercase_but_dataset_path_is_unchanged()
    -> Result<(), ForwardError> {
        let upper = "ABCDEFAB-CDEF-ABCD-EFAB-CDEFABCDEFAB";
        let url = parse_request(json!({"op":"labels","project_id":upper}))?
            .destination(4321)?
            .0;
        assert_eq!(
            url.query(),
            Some("project_id=abcdefab-cdef-abcd-efab-cdefabcdefab")
        );
        assert_eq!(url.query_pairs().count(), 1);
        let url = parse_request(json!({"op":"working","id":upper}))?
            .destination(4321)?
            .0;
        assert_eq!(
            url.path(),
            format!("/api/v1/datasets/{upper}/annotations/working")
        );
        for suffix in ["&x=1", "?x=1", "#x", "/x", "%26x=1"] {
            assert_eq!(
                parse_request(json!({"op":"labels","project_id":format!("{ID}{suffix}")}))
                    .err()
                    .map(|e| e.error),
                Some("INVALID_PROJECT_ID".into())
            );
        }
        Ok(())
    }

    #[test]
    fn label_body_limit_counts_serialized_utf8_and_business_validation_stays_in_python()
    -> Result<(), ForwardError> {
        // JSON quotes count too: this serializes to exactly the approved 64 KiB.
        let exact = json!("x".repeat(MAX_LABEL_BODY_BYTES - 2));
        assert_eq!(
            serde_json::to_vec(&exact)
                .map_err(|_| invalid_request())?
                .len(),
            MAX_LABEL_BODY_BYTES
        );
        assert_eq!(
            parse_request(json!({"op":"add_label","body":exact.clone()}))?
                .destination(4321)?
                .2,
            Some(exact)
        );
        assert_eq!(
            parse_request(json!({"op":"add_label","body":"x".repeat(MAX_LABEL_BODY_BYTES-1)}))
                .err()
                .map(|e| e.error),
            Some("REQUEST_TOO_LARGE".into())
        );
        assert_eq!(
            parse_request(json!({"op":"add_label","body":"字".repeat(MAX_LABEL_BODY_BYTES/3)}))
                .err()
                .map(|e| e.error),
            Some("REQUEST_TOO_LARGE".into())
        );
        // Not a second LabelRequest implementation: mixed/missing/unknown body
        // fields pass through here for Python's existing field-level 422 errors.
        for body in [
            json!({}),
            json!({"code":"X","schema":{},"from_catalog":"plastic"}),
            json!({"url":"ignored-as-business-field"}),
            json!(null),
        ] {
            assert_eq!(
                parse_request(json!({"op":"add_label","body":body.clone()}))?
                    .destination(4321)?
                    .2,
                Some(body)
            );
        }
        Ok(())
    }

    #[test]
    fn identifiers_cannot_escape_and_version_numbers_are_not_uuids() {
        for bad in [
            "../../health",
            "http://127.0.0.1:1234/",
            "1",
            "",
            "00000000-0000-0000-0000-000000000001/..",
            "%2fhealth",
        ] {
            let dataset = parse_request(json!({"op":"working","id":bad}));
            assert_eq!(
                dataset.err().map(|e| e.error),
                Some("INVALID_DATASET_ID".into())
            );
        }
    }

    #[test]
    fn bad_types_lengths_and_out_of_range_parameters_are_rejected() {
        for input in [
            json!(null),
            json!([]),
            json!({"op":"save"}),
            json!({"op":"superpixels","id":ID,"n_segments":0}),
            json!({"op":"superpixels","id":ID,"n_segments":-1}),
            json!({"op":"superpixels","id":ID,"n_segments":4294967296_u64}),
            json!({"op":"superpixels","id":ID,"n_segments":3.5}),
            json!({"op":"superpixels","id":ID,"pca_components":0}),
            json!({"op":"superpixels","id":ID,"compactness":0}),
            json!({"op":"superpixels","id":ID,"force":"true"}),
            json!({"op":"superpixels","id":ID,"force":null}),
            json!({"op":"diffuse","id":ID,"seed":{"point":[0,0]},"threshold":1.01}),
            json!({"op":"diffuse","id":ID,"seed":{"point":[0,0]},"queue_min_similarity":-1.01}),
            json!({"op":"diffuse","id":ID,"seed":{"point":[0,0]},"threshold":null}),
            json!({"op":"diffuse","id":ID,"seed":{"point":[true,0]}}),
            json!({"op":"diffuse","id":ID,"seed":{"point":[0,0,0]}}),
            json!({"op":"diffuse","id":ID,"seed":{"box":[0,1,0]}}),
            json!({"op":"diffuse","id":ID,"seed":{"doodle":[]}}),
            json!({"op":"regions","id":ID,"geometry":{"superpixels":[]},"action":"erase"}),
            json!({"op":"regions","id":ID,"geometry":{"superpixels":[-1]},"action":"erase"}),
            json!({"op":"regions","id":ID,"geometry":{"polygon":[[0,0],[1,1]]},"action":"erase"}),
            json!({"op":"regions","id":ID,"geometry":{"erase_runs":[[1,1,0]],"revision":1},"action":"erase"}),
            json!({"op":"regions","id":ID,"geometry":{"erase_runs":[[1,1,1]],"revision":1},"action":"confirm"}),
            json!({"op":"regions","id":ID,"geometry":{"superpixels":[1]},"action":"automatic"}),
            json!({"op":"save","id":ID,"confirm":1}),
            json!({"op":"save","id":ID,"note":true}),
            json!({"op":"save","id":ID,"note":"字".repeat(2001)}),
        ] {
            assert_eq!(
                parse_request(input).err().map(|e| e.error),
                Some("INVALID_REQUEST".into())
            );
        }
    }

    #[test]
    fn parameter_edges_and_unicode_note_match_http_contract() -> Result<(), ForwardError> {
        parse_request(json!({"op":"save","id":ID,"note":"字".repeat(2000)}))?;
        parse_request(json!({"op":"save","id":ID,"note":null}))?;
        for threshold in [-1.0, 1.0] {
            parse_request(
                json!({"op":"diffuse","id":ID,"seed":{"point":[0,0]},"threshold":threshold,"queue_min_similarity":threshold}),
            )?;
        }
        Ok(())
    }

    #[test]
    fn only_the_supplied_nonzero_handshake_port_is_used() -> Result<(), ForwardError> {
        let request = parse_request(json!({"op":"working","id":ID}))?;
        assert_eq!(
            request.destination(0).err().map(|e| e.error),
            Some("TRANSPORT".into())
        );
        for port in [1, 80, 4321, u16::MAX] {
            let url = request.destination(port)?.0;
            assert_eq!(url.host_str(), Some("127.0.0.1"));
            assert_eq!(url.port_or_known_default(), Some(port));
            assert_eq!(url.username(), "");
            assert_eq!(url.password(), None);
        }
        assert_eq!(MAX_RESPONSE_BYTES, crate::datasets_dev::MAX_RESPONSE_BYTES);
        Ok(())
    }

    #[test]
    fn an_exactly_eight_mib_json_response_is_allowed() -> Result<(), Box<dyn std::error::Error>> {
        let mut body = b"{\"ok\":true}".to_vec();
        body.resize(MAX_RESPONSE_BYTES as usize, b' ');
        assert_eq!(
            exchange("200 OK", IDENTITY, body, Some(MAX_RESPONSE_BYTES))??,
            json!({"ok":true})
        );
        Ok(())
    }

    #[test]
    fn folder_plan_requires_exact_scope_and_signed_application() -> Result<(), ForwardError> {
        let root = std::env::temp_dir().to_string_lossy().into_owned();
        let plan = json!({"project_id":ID,"root":root,"cube_ids":[ID],"mode":"prefill",
            "rules":[{"directory":"批次A/PP","label_id":ID,"same_class":true}]});
        let send = |op: &str, body: Value| parse_request(json!({"op":op,"body":body}));
        for (op, suffix, body) in [
            ("folder_context","context",json!({"project_id":ID})),
            ("folder_undo","undo",json!({"project_id":ID,"batch_id":"a".repeat(32)})),
            ("import_tree_preview","preview",plan.clone()),
        ] {
            let (url, method, posted) = send(op, body.clone())?.destination(4321)?;
            assert_eq!(url.path(), format!("/api/v1/labels/import-tree/{suffix}"));
            assert_eq!(method, Method::POST);
            assert_eq!(posted, Some(body));
        }
        assert!(send("import_tree_apply", plan.clone()).is_err());
        for ids in [json!([]), json!([ID,ID]), json!(vec![ID;1001])] {
            let mut changed = plan.clone();
            changed["cube_ids"] = ids;
            assert!(send("import_tree_preview", changed).is_err());
        }
        let mut bad = plan;
        bad["rules"][0]["directory"] = json!("../escape");
        assert!(send("import_tree_preview", bad).is_err());
        Ok(())
    }

    #[test]
    fn label_automation_uses_fixed_management_routes() -> Result<(), ForwardError> {
        let other = "00000000-0000-0000-0000-000000000002";
        let root = std::env::temp_dir().to_string_lossy().into_owned();
        let token = format!("{}.{}", "a".repeat(32), "b".repeat(64));
        for (request, path, method, body) in [
            (json!({"op":"patch_label","label_id":ID,"body":{"name":"新名","shortcut_key":null}}), format!("/api/v1/labels/{ID}"), Method::PATCH, Some(json!({"name":"新名","shortcut_key":null}))),
            (json!({"op":"delete_label","label_id":ID}), format!("/api/v1/labels/{ID}"), Method::DELETE, Some(json!({"confirm":false}))),
            (json!({"op":"delete_label","label_id":ID,"confirm":true}), format!("/api/v1/labels/{ID}"), Method::DELETE, Some(json!({"confirm":true}))),
            (json!({"op":"delete_label","label_id":ID,"confirm":true,"only_unused":true}), format!("/api/v1/labels/{ID}"), Method::DELETE, Some(json!({"confirm":true,"only_unused":true}))),
            (json!({"op":"merge_labels","body":{"source_id":ID,"target_id":other}}), "/api/v1/labels/merge".into(), Method::POST, Some(json!({"source_id":ID,"target_id":other}))),
            (json!({"op":"import_tree_preview","body":{"project_id":ID,"root":root,"depth":1,"cube_ids":[ID]}}), "/api/v1/labels/import-tree/preview".into(), Method::POST, Some(json!({"project_id":ID,"root":root,"depth":1,"cube_ids":[ID]}))),
            (json!({"op":"import_tree_apply","body":{"project_id":ID,"root":root,"cube_ids":[ID],"preview_token":token}}), "/api/v1/labels/import-tree/apply".into(), Method::POST, Some(json!({"project_id":ID,"root":root,"cube_ids":[ID],"preview_token":token}))),
            (json!({"op":"assign_samples","body":{"project_id":ID,"cube_ids":[ID],"label_id":other,"source":"dialog"}}), "/api/v1/labels/assign-samples".into(), Method::POST, Some(json!({"project_id":ID,"cube_ids":[ID],"label_id":other,"source":"dialog"}))),
            (json!({"op":"sample_labels"}), "/api/v1/sample-labels".into(), Method::GET, None),
        ] {
            let parsed = parse_request(request)?;
            assert!(parsed.id().is_none());
            let (url, actual_method, actual_body) = parsed.destination(4321)?;
            assert_eq!((url.host_str(), url.port()), (Some("127.0.0.1"), Some(4321)));
            assert_eq!((url.path(), actual_method, actual_body), (path.as_str(), method, body));
            assert_eq!(url.query(), None);
        }
        let (url, method, body) = parse_request(json!({"op":"sample_labels","project_id":ID}))?.destination(4321)?;
        assert_eq!(url.query(), Some(format!("project_id={}", ID.to_ascii_lowercase()).as_str()));
        assert_eq!((method, body), (Method::GET, None));
        Ok(())
    }

    #[test]
    fn label_automation_rejects_injection_unknown_fields_and_invalid_batches() {
        let root = std::env::temp_dir().to_string_lossy().into_owned();
        for value in [
            json!({"op":"patch_label","label_id":"../settings","body":{"name":"x"}}),
            json!({"op":"delete_label","label_id":ID,"url":"http://elsewhere/"}),
            json!({"op":"patch_label","label_id":ID,"body":{"code":"CHANGE"}}),
            json!({"op":"patch_label","label_id":ID,"body":{}}),
            json!({"op":"patch_label","label_id":ID,"body":{"name":null}}),
            json!({"op":"patch_label","label_id":ID,"body":{"color_hex":"red"}}),
            json!({"op":"patch_label","label_id":ID,"body":{"shortcut_key":true}}),
            json!({"op":"merge_labels","body":{"source_id":ID,"target_id":ID}}),
            json!({"op":"merge_labels","body":{"source_id":ID,"target_id":ID,"extra":1}}),
            json!({"op":"import_tree_preview","body":{"project_id":ID,"root":"../escape"}}),
            json!({"op":"import_tree_preview","body":{"project_id":ID,"root":format!("{root}/../escape")}}),
            json!({"op":"import_tree_preview","body":{"project_id":ID,"root":root,"depth":0}}),
            json!({"op":"import_tree_preview","body":{"project_id":ID,"root":root,"depth":null}}),
            json!({"op":"import_tree_apply","body":{"project_id":ID,"root":root,"candidates":[]}}),
            json!({"op":"assign_samples","body":{"project_id":ID,"label_id":ID,"cube_ids":[],"source":"manual"}}),
            json!({"op":"assign_samples","body":{"project_id":ID,"label_id":ID,"cube_ids":vec![ID;1001],"source":"manual"}}),
            json!({"op":"assign_samples","body":{"project_id":ID,"label_id":ID,"cube_ids":[ID],"source":"folder"}}),
            json!({"op":"sample_labels","project_id":"x&token=secret"}),
            json!({"op":"sample_labels","project_id":null}),
            json!({"op":"patch_label","label_id":ID,"body":{"name":"x".repeat(MAX_LABEL_BODY_BYTES)}}),
        ] { assert!(parse_request(value).is_err()); }
    }

    #[test]
    fn v2_export_preserves_optional_source_and_precision_with_a_fixed_route() -> Result<(), ForwardError> {
        let value = json!({"op":"export","id":ID,"format":"npz","annotation_version_id":ID,"precision":"preserve"});
        let request: AnnotationRequest = serde_json::from_value(value).map_err(|_| invalid_request())?;
        request.validate()?;
        let (url,method,body) = request.destination(4321)?;
        assert_eq!(url.path(),format!("/api/v1/datasets/{ID}/annotations/export"));
        assert_eq!(method,Method::POST);
        assert_eq!(body,Some(json!({"format":"npz","annotation_version_id":ID,"precision":"preserve"})));
        for bad in [
            json!({"op":"export","id":ID,"format":"npz","annotation_version_id":"../health"}),
            json!({"op":"export","id":ID,"format":"npz","precision":"float64"}),
        ] {
            let parsed: AnnotationRequest=serde_json::from_value(bad).map_err(|_| invalid_request())?;
            assert!(parsed.validate().is_err());
        }
        Ok(())
    }
    #[test]
    fn batch_preparation_uses_fixed_bounded_annotation_routes() -> Result<(), ForwardError> {
        for action in ["start", "read", "cancel", "retry"] {
            let body = json!({"job_ref":"p-0123456789abcdef0123456789abcdef"});
            let request = parse_request(json!({"op":format!("preparation_{action}"),"id":ID,"body":body}))?;
            let (url,method,forwarded) = request.destination(4321)?;
            assert_eq!(url.path(),format!("/api/v1/datasets/{ID}/annotations/preparation/{action}"));
            assert_eq!(method,Method::POST); assert_eq!(forwarded,Some(body));
        }
        let single = json!({"job_ref":"p-0123456789abcdef0123456789abcdef","target_id":ID});
        let request = parse_request(json!({"op":"preparation_retry","id":ID,"body":single}))?;
        assert_eq!(request.destination(4321)?.2, Some(single));
        for invalid in [
            json!({"op":"preparation_read","id":"../escape","body":{}}),
            json!({"op":"preparation_start","id":ID,"body":[],"url":"https://example.com"}),
            json!({"op":"preparation_start","id":ID,"body":{"huge":"x".repeat(65536)}}),
        ] { assert!(parse_request(invalid).is_err()); }
        Ok(())
    }

}
