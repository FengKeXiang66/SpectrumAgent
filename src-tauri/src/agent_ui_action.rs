//! Strict desktop action transport. Authorization remains in the Python service.
use super::{ForwardError, invalid_request, present_value, uuid};
use serde::{Deserialize, Serialize};

const MAX_SAFE_INTEGER: u64 = (1 << 53) - 1;

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum SamplingPreset {
    Raw, Snv, L2,
}

#[derive(Deserialize, Serialize)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
pub enum UiAction {
    AnnotationCatalog { operation: AnnotationCatalogOperation },
    AnnotationCard {
        operation: AnnotationCardOperation, card_ref: String,
        #[serde(skip_serializing_if = "Option::is_none")]
        declare: Option<bool>,
        #[serde(skip_serializing_if = "Option::is_none")]
        radius: Option<u8>,
    },
    ExperimentEditConfirm { offer_id: String, revision: u64 },
    TaskStopConfirm { offer_id: String },
    TaskReconcileConfirm { offer_id: String },
    AnnotationTask { operation: AnnotationTaskOperation, control_ref: String },
    AnnotationRound { operation: AnnotationRoundOperation, card_ref: String, code: String },
    AnnotationRegions {
        card_ref: String, samples: Vec<String>,
        #[serde(skip_serializing_if = "Option::is_none")]
        object_id: Option<String>,
        #[serde(skip_serializing_if = "Option::is_none")]
        batch: Option<String>,
        #[serde(skip_serializing_if = "Option::is_none")]
        purpose: Option<ReferencePurpose>,
    },
    AttachAnnotations { cube_id: String },
    AnnotationComplete {
        cube_ids: Vec<String>,
        #[serde(skip_serializing_if = "Option::is_none")]
        preset: Option<SamplingPreset>,
    },
    IntakeCheckSameDir { intake_id: String },
    IntakePreviewChosen { intake_id: String },
    IntakePreviewAuto { intake_id: String },
    IntakePreviewFolders { intake_id: String },
    IntakeUsePaired { intake_id: String },
    IntakeAdjustAnnotations { intake_id: String },
    IntakeViewIssues { intake_id: String },
    IntakeEnterAnnotation { intake_id: String },
    IntakeStartTraining { intake_id: String },
    IntakeRetryFailed { intake_id: String },
    IntakeResume { intake_id: String },
    IntakeCancel { intake_id: String },
    IntakeSelectMode { intake_id: String, mode: IntakeMode },
    IntakeCreateLabels { intake_id: String, names: Vec<String> },
    ExperimentCancel {
        #[serde(skip_serializing_if = "Option::is_none")]
        revision: Option<u64>,
    },
    ExperimentResume {
        #[serde(skip_serializing_if = "Option::is_none")]
        revision: Option<u64>,
    },
    StudyCancel {
        #[serde(skip_serializing_if = "Option::is_none")]
        study_preview_id: Option<String>,
    },
    InferenceCancel {
        #[serde(skip_serializing_if = "Option::is_none")]
        revision: Option<u64>,
    },
    ExperimentConfirm {
        #[serde(skip_serializing_if = "Option::is_none")]
        revision: Option<u64>,
        #[serde(skip_serializing_if = "Option::is_none")]
        review_token: Option<String>,
    },
    InferenceConfirm {
        #[serde(skip_serializing_if = "Option::is_none")]
        revision: Option<u64>,
        #[serde(skip_serializing_if = "Option::is_none")]
        review_token: Option<String>,
    },
    WavelengthAdopt { revision: u64 },
    PairingAction {
        action: PairAction,
        #[serde(skip_serializing_if = "Option::is_none")]
        preview_id: Option<String>,
    },
    ExperimentExplain { experiment_id: String },
    WorkspaceRepreview {
        preview_id: String,
        mode: WorkspaceRepreviewMode,
        #[serde(skip_serializing_if = "Option::is_none")]
        csv_text: Option<String>,
        #[serde(default)]
        replace: bool,
        #[serde(skip_serializing_if = "Option::is_none")]
        goal: Option<WorkspaceRepreviewGoal>,
        #[serde(skip_serializing_if = "Option::is_none")]
        test_numbers: Option<Vec<u64>>,
    },
    BandValidationStart { preparation: String, manual: Vec<u64>, background: Vec<u64> },
    BandTrialSelect { group: String, letter: BandTrialLetter },
    BandTrialApply { group: String, letter: BandTrialLetter, apply_ref: String },
    WorkspaceImageRoles { revision: u64, test_numbers: Vec<u64>, inference_numbers: Vec<u64> },
    InferenceFromReserve { experiment_id: String },
    InferenceFromHoldout { model_id: String },
    InferenceFromFiles { model_id: String, paths: Vec<String> },
    WorkspaceSplitApply { preview_id: String },
    WorkspaceSplitDiscard { preview_id: String },
    SpatialApply { preview_id: String },
    SpatialMove {
        preview_id: String,
        position: f64,
        #[serde(skip_serializing_if = "Option::is_none")]
        image_number: Option<u32>,
    },
    ApplyExplicitBands {
        wavelengths_nm: Vec<f64>,
        #[serde(skip_serializing_if = "Option::is_none")]
        tolerance_nm: Option<f64>,
        #[serde(skip_serializing_if = "Option::is_none")]
        source_experiment_id: Option<String>,
        #[serde(skip_serializing_if = "Option::is_none")]
        source_label: Option<BandReuseSource>,
    },
    StudyFromArchive { experiment_id: String },
    StudyAutoStart { revision: u64, folds: u8 },
    StudySwitchTarget {
        evaluation_target: EvaluationTarget,
        #[serde(skip_serializing_if = "Option::is_none")]
        study_preview_id: Option<String>,
    },
    StudyConfirm { study_preview_id: String },
    StudyAdopt {
        study_id: String,
        #[serde(skip_serializing_if = "Option::is_none")]
        candidate_id: Option<u64>,
    },
    InferenceProbe {
        action: ProbeAction,
        #[serde(skip_serializing_if = "Option::is_none")]
        probe_id: Option<String>,
        #[serde(skip_serializing_if = "Option::is_none")]
        revision: Option<u64>,
    },
    InferenceViewLatest {},
    InferenceRestart {
        revision: u64,
        #[serde(skip_serializing_if = "Option::is_none")]
        token: Option<String>,
    },
    InferenceAdjust {
        expected_revision: u64,
        #[serde(skip_serializing_if = "Option::is_none")]
        neighborhood: Option<u64>,
        #[serde(skip_serializing_if = "Option::is_none")]
        probe_id: Option<String>,
        #[serde(skip_serializing_if = "Option::is_none")]
        quality: Option<QualityAdjustment>,
        #[serde(skip_serializing_if = "Option::is_none")]
        foreground: Option<ForegroundAdjustment>,
    },
    SampleEvaluationSubmit {
        experiment_id: String,
        expected_revision: u64,
        form_id: String,
        mode: SampleMode,
        #[serde(default = "minimum_valid_default")]
        minimum_valid: u32,
        #[serde(default)]
        mapping: Vec<MappingRow>,
        #[serde(skip_serializing_if = "Option::is_none")]
        mapping_csv: Option<String>,
    },
    SplitAction {
        action: SplitOperation,
        #[serde(skip_serializing_if = "Option::is_none")]
        split_id: Option<String>,
    },
    CenterAction {
        action: CenterOperation,
        preview_id: String,
        #[serde(skip_serializing_if = "Option::is_none")]
        replay_id: Option<String>,
    },
    CsvImportUpdate {
        source_ref: String,
        expected_sha256: String,
        #[serde(skip_serializing_if = "Option::is_none")]
        target_col_ref: Option<String>,
        #[serde(skip_serializing_if = "Option::is_none")]
        target_kind: Option<CsvTargetKind>,
        #[serde(skip_serializing_if = "Option::is_none")]
        unlabeled_confirmed: Option<bool>,
        #[serde(skip_serializing_if = "Option::is_none")]
        wavelength_unit: Option<CsvWavelengthUnit>,
        #[serde(skip_serializing_if = "Option::is_none")]
        values_stage: Option<CsvValuesStage>,
        #[serde(skip_serializing_if = "Option::is_none")]
        ordinary_without_complete_batches: Option<bool>,
        #[serde(skip_serializing_if = "Option::is_none")]
        next_intent: Option<CsvNextIntent>,
    },
    CsvImportConfirm {
        operation_ref: String,
        review_token: String,
        #[serde(skip_serializing_if = "Option::is_none")]
        next_intent: Option<CsvNextIntent>,
    },
    DataProfileAdvice { profile_id: String, revision: u64 },
    StudyProfilePreview { profile_id: String, revision: u64 },
    StudyModelPreview { profile_id: String, revision: u64 },
    DataProfileRun {
        source_kind: DataProfileSource,
        #[serde(skip_serializing_if = "Option::is_none")]
        table_id: Option<String>,
    },
    CsvGroupSplit { revision: u64, table_id: String, test_numbers: Vec<u64> },
    CsvStartTraining {
        table_id: String,
        #[serde(skip_serializing_if = "Option::is_none")]
        preset: Option<SamplingPreset>,
        #[serde(skip_serializing_if = "Option::is_none")]
        test_table_id: Option<String>,
        #[serde(skip_serializing_if = "Option::is_none")]
        revision: Option<u64>,
    },
    InferenceFromCsv {
        table_id: String,
        #[serde(skip_serializing_if = "Option::is_none")]
        model_id: Option<String>,
    },
}

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "UPPERCASE")]
pub enum BandTrialLetter {
    A,
    B,
    C,
}

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum AnnotationCatalogOperation {
    Catalog,
    Rounds,
}

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum AnnotationCardOperation {
    Labels,
    Permission,
    Freeze,
    Reuse,
    Cancel,
    CancelAuto,
    Start,
    Verify,
    Resegment,
    Retry,
    Single,
    Multiple,
    Interior,
    Scope,
    Intake,
    Chosen,
    Project,
    Screen,
    Sam,
    Bright,
    Dark,
    Auto,
    Trim,
    Samples,
    Expected,
    Defaults,
    Previous,
    Next,
    UseAll,
    Replace,
    Close,
}

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum AnnotationTaskOperation {
    Progress,
    Stop,
    Errors,
    Results,
    RetryFailed,
    Resume,
    RetryEmpty,
    VerifyTask,
}

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum AnnotationRoundOperation {
    Use,
    Renew,
}

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum ReferencePurpose {
    Reference,
    Exclude,
    Test,
    Revoke,
}

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum WorkspaceRepreviewMode {
    Mapping,
    Group,
    Images,
}

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum WorkspaceRepreviewGoal {
    Object,
    Batch,
}

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum BandReuseSource {
    KeyBands,
    FrozenBands,
    DiffBands,
}

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum DataProfileSource {
    ProjectCsv,
    WorkspaceAnnotations,
    ActiveDraft,
}

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum IntakeMode {
    Unlabeled,
    Labeled,
}

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum PairAction {
    Approve,
    Edit,
    Train,
}

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum EvaluationTarget {
    Sample,
    Pixel,
}

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum ProbeAction {
    Probe,
    Adopt,
    Disable,
}

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "UPPERCASE")]
pub enum SampleMode {
    Image,
    Mapped,
    Mixed,
}

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum SplitOperation {
    View,
    Confirm,
    Baseline,
}

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum CenterOperation {
    Verify,
    Train,
}

fn minimum_valid_default() -> u32 {
    100
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct MappingRow {
    source_ref: String,
    sample_id: String,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct QualityAdjustment {
    #[serde(skip_serializing_if = "Option::is_none")]
    min_mean: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    min_std: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    max_zero_fraction: Option<f64>,
    #[serde(default, deserialize_with = "present_value", skip_serializing_if = "Option::is_none")]
    saturation: Option<Option<f64>>,
}

#[derive(Deserialize, Serialize)]
#[serde(tag = "mode", rename_all = "snake_case", deny_unknown_fields)]
pub enum ForegroundAdjustment {
    None {},
    BrightnessEdges {
        #[serde(skip_serializing_if = "Option::is_none")]
        wavelengths_nm: Option<Vec<f64>>,
        #[serde(skip_serializing_if = "Option::is_none")]
        threshold: Option<f64>,
        #[serde(skip_serializing_if = "Option::is_none")]
        top_min: Option<u64>,
        #[serde(skip_serializing_if = "Option::is_none")]
        bottom_min: Option<u64>,
        #[serde(skip_serializing_if = "Option::is_none")]
        left_min: Option<u64>,
        #[serde(skip_serializing_if = "Option::is_none")]
        right_min: Option<u64>,
        #[serde(skip_serializing_if = "Option::is_none")]
        edge_search_columns: Option<u64>,
        #[serde(skip_serializing_if = "Option::is_none")]
        edge_bad_fraction: Option<f64>,
        #[serde(skip_serializing_if = "Option::is_none")]
        edge_low: Option<f64>,
        #[serde(skip_serializing_if = "Option::is_none")]
        edge_high: Option<f64>,
    },
}

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum CsvTargetKind {
    Classification,
    Regression,
}

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum CsvWavelengthUnit {
    Nm,
    Um,
}

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum CsvValuesStage {
    RawDn,
    Reflectance,
    Absorbance,
    Preprocessed,
    Unknown,
}

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum CsvNextIntent {
    Training,
    Inference,
}

fn numbered_ref(value: &str, prefix: char) -> bool {
    value.strip_prefix(prefix).is_some_and(|digits| {
        matches!(digits.as_bytes().first(), Some(b'1'..=b'9'))
            && digits.bytes().all(|byte| byte.is_ascii_digit())
    })
}

fn lower_hex(value: &str, size: usize) -> bool {
    value.len() == size && value.bytes().all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase())
}

fn canonical_id(value: &str) -> Result<(), ForwardError> {
    uuid(value)?;
    boundary(!value.bytes().any(|byte| byte.is_ascii_uppercase()))
}

fn optional_id(value: Option<&str>) -> Result<(), ForwardError> {
    value.map_or(Ok(()), canonical_id)
}

fn boundary(valid: bool) -> Result<(), ForwardError> {
    if valid { Ok(()) } else { Err(invalid_request()) }
}

fn safe_text(value: &str, length: usize) -> bool {
    !value.is_empty() && value.chars().count() <= length && !value.bytes().any(|b| b.is_ascii_control())
}

impl UiAction {
    pub(super) fn validate(&self) -> Result<(), ForwardError> {
        let rev = |n| boundary(n <= MAX_SAFE_INTEGER);
        match self {
            Self::WorkspaceRepreview { preview_id, mode, csv_text, replace, goal, test_numbers } => {
                canonical_id(preview_id)?;
                boundary(match mode {
                    WorkspaceRepreviewMode::Mapping => goal.is_none() && test_numbers.is_none()
                        && csv_text.as_ref().is_some_and(|s| s.chars().count() <= 200000),
                    WorkspaceRepreviewMode::Group => !*replace && csv_text.is_none() && test_numbers.is_none(),
                    WorkspaceRepreviewMode::Images => !*replace && csv_text.is_none() && test_numbers.as_ref().is_some_and(|v|
                        !v.is_empty() && v.len() <= 4096 && v.iter().all(|n| (1..=MAX_SAFE_INTEGER).contains(n))),
                })
            }
            Self::BandValidationStart { preparation, manual, background } => {
                canonical_id(preparation)?;
                for items in [manual, background] {
                    boundary(items.len() <= 6 && items.iter().enumerate().all(|(i, n)|
                        *n > 0 && *n <= MAX_SAFE_INTEGER && !items[..i].contains(n)))?;
                }
                Ok(())
            }
            Self::BandTrialSelect { group, .. } | Self::BandTrialApply { group, .. } => {
                canonical_id(group)?;
                if let Self::BandTrialApply { apply_ref, .. } = self {
                    canonical_id(apply_ref)?;
                }
                Ok(())
            }
            Self::WorkspaceImageRoles { revision, test_numbers, inference_numbers } => {
                let mut seen = std::collections::HashSet::new();
                boundary((1..=MAX_SAFE_INTEGER).contains(revision)
                    && test_numbers.len() + inference_numbers.len() <= 1000
                    && test_numbers.iter().chain(inference_numbers).all(|n|
                        (1..=MAX_SAFE_INTEGER).contains(n) && seen.insert(*n)))
            }
            Self::InferenceFromReserve { experiment_id } => canonical_id(experiment_id),
            Self::InferenceFromHoldout { model_id } => canonical_id(model_id),
            Self::InferenceFromFiles { model_id, paths } => {
                canonical_id(model_id)?;
                boundary((1..=20).contains(&paths.len()) && paths.iter().all(|path|
                    std::path::Path::new(path).is_absolute() && safe_text(path, 32768)))
            }
            Self::WorkspaceSplitApply { preview_id }
            | Self::WorkspaceSplitDiscard { preview_id }
            | Self::SpatialApply { preview_id } => canonical_id(preview_id),
            Self::SpatialMove { preview_id, position, image_number } => {
                canonical_id(preview_id)?;
                boundary(*position > 0.0 && *position < 1.0 && *image_number != Some(0))
            }
            Self::ApplyExplicitBands { wavelengths_nm, tolerance_nm, source_experiment_id, .. } => {
                optional_id(source_experiment_id.as_deref())?;
                boundary(tolerance_nm.is_none_or(|v| v.is_finite() && v >= 0.0))?;
                boundary((2..=256).contains(&wavelengths_nm.len()) && wavelengths_nm.iter().enumerate().all(|(i, w)| {
                    w.is_finite() && *w > 0.0 && wavelengths_nm[..i].iter().all(|v| (v - w).abs() > 1e-9)
                }))
            }
            Self::AnnotationCatalog { .. } => Ok(()),
            Self::AnnotationCard { operation, card_ref, declare, radius } => {
                let execute = matches!(
                    operation,
                    AnnotationCardOperation::Start
                        | AnnotationCardOperation::Verify
                        | AnnotationCardOperation::Resegment
                        | AnnotationCardOperation::Retry
                );
                let trim = matches!(operation, AnnotationCardOperation::Trim);
                boundary(lower_hex(card_ref, 32) && (execute || !declare.unwrap_or(false))
                    && trim == radius.is_some() && radius.unwrap_or_default() <= 10)
            }
            Self::ExperimentEditConfirm { offer_id, revision } => {
                canonical_id(offer_id)?;
                rev(*revision)
            }
            Self::TaskStopConfirm { offer_id } | Self::TaskReconcileConfirm { offer_id } => canonical_id(offer_id),
            Self::AnnotationTask { control_ref, .. } => boundary(lower_hex(control_ref, 32)),
            Self::AnnotationRound { card_ref, code, .. } => boundary(lower_hex(card_ref, 32)
                && code.strip_prefix('B').is_some_and(|id| lower_hex(id, 10))),
            Self::AnnotationRegions { card_ref, samples, object_id, batch, .. } => {
                boundary(lower_hex(card_ref, 32) && (1..=256).contains(&samples.len())
                    && samples.iter().all(|s| s.strip_prefix('R').is_some_and(|id| lower_hex(id, 10)))
                    && samples.iter().collect::<std::collections::HashSet<_>>().len() == samples.len()
                    && [object_id, batch].into_iter().flatten().all(|s| !s.trim().is_empty()
                        && s.chars().count() <= 80 && !s.chars().any(|c| c.is_control() || matches!(c, '“' | '”' | '"'))))
            }
            Self::AttachAnnotations { cube_id } => canonical_id(cube_id),
            Self::AnnotationComplete { cube_ids, .. } => {
                boundary((1..=1000).contains(&cube_ids.len()))?;
                for id in cube_ids { canonical_id(id)?; }
                boundary(cube_ids.iter().collect::<std::collections::HashSet<_>>().len() == cube_ids.len())
            }
            Self::IntakeCheckSameDir { intake_id }
            | Self::IntakeUsePaired { intake_id }
            | Self::IntakePreviewChosen { intake_id }
            | Self::IntakePreviewAuto { intake_id }
            | Self::IntakePreviewFolders { intake_id }
            | Self::IntakeAdjustAnnotations { intake_id }
            | Self::IntakeViewIssues { intake_id }
            | Self::IntakeEnterAnnotation { intake_id }
            | Self::IntakeStartTraining { intake_id }
            | Self::IntakeRetryFailed { intake_id }
            | Self::IntakeResume { intake_id }
            | Self::IntakeCancel { intake_id }
            | Self::IntakeSelectMode { intake_id, .. } => canonical_id(intake_id),
            Self::IntakeCreateLabels { intake_id, names } => {
                canonical_id(intake_id)?;
                boundary((1..=100).contains(&names.len()) && names.iter().all(|name| safe_text(name.trim(), 100)))
            }
            Self::ExperimentConfirm { revision, review_token } | Self::InferenceConfirm { revision, review_token } => {
                rev(revision.unwrap_or_default())?;
                optional_id(review_token.as_deref())
            }
            Self::WavelengthAdopt { revision } => rev(*revision),
            Self::PairingAction { preview_id, .. } => optional_id(preview_id.as_deref()),
            Self::CenterAction { action, preview_id, replay_id } => {
                canonical_id(preview_id)?;
                boundary(matches!(action, CenterOperation::Train) == replay_id.is_some())?;
                optional_id(replay_id.as_deref())
            }
            Self::ExperimentExplain { experiment_id } | Self::StudyFromArchive { experiment_id } => canonical_id(experiment_id),
            Self::StudyAutoStart { revision, folds } => {
                rev(*revision)?;
                boundary((2..=10).contains(folds))
            }
            Self::StudySwitchTarget { study_preview_id, .. } => optional_id(study_preview_id.as_deref()),
            Self::StudyConfirm { study_preview_id } => canonical_id(study_preview_id),
            Self::StudyAdopt { study_id, candidate_id } => {
                canonical_id(study_id)?;
                boundary(candidate_id.is_none_or(|id| (1..=MAX_SAFE_INTEGER).contains(&id)))
            }
            Self::InferenceProbe { revision, probe_id, .. } => {
                rev(revision.unwrap_or_default())?;
                optional_id(probe_id.as_deref())
            }
            Self::ExperimentCancel { revision } | Self::ExperimentResume { revision }
            | Self::InferenceCancel { revision } => rev(revision.unwrap_or_default()),
            Self::StudyCancel { study_preview_id } => optional_id(study_preview_id.as_deref()),
            Self::InferenceViewLatest {} => Ok(()),
            Self::InferenceRestart { revision, token } => {
                rev(*revision)?;
                optional_id(token.as_deref())
            }
            Self::InferenceAdjust { expected_revision, neighborhood, quality, foreground, probe_id } => {
                boundary(neighborhood.is_none_or(|n| (1..=MAX_SAFE_INTEGER).contains(&n)))?;
                rev(*expected_revision)?;
                optional_id(probe_id.as_deref())?;
                if let Some(q) = quality {
                    boundary([q.min_mean, q.min_std, q.max_zero_fraction, q.saturation.flatten()]
                        .into_iter().flatten().all(f64::is_finite)
                        && q.min_std.is_none_or(|x| x >= 0.)
                        && q.max_zero_fraction.is_none_or(|x| (0. ..=1.).contains(&x)))?;
                }
                if let Some(ForegroundAdjustment::BrightnessEdges { wavelengths_nm, threshold,
                    top_min, bottom_min, left_min, right_min, edge_search_columns, edge_bad_fraction, edge_low, edge_high }) = foreground {
                    boundary([*threshold, *edge_bad_fraction, *edge_low, *edge_high].into_iter().flatten().all(f64::is_finite)
                        && edge_bad_fraction.is_none_or(|x| x > 0. && x <= 1.)
                        && [*top_min, *bottom_min, *left_min, *right_min, *edge_search_columns]
                            .into_iter().flatten().all(|x| x <= MAX_SAFE_INTEGER)
                        && wavelengths_nm.as_ref().is_none_or(|xs| (1..=10000).contains(&xs.len())
                            && xs.iter().all(|x| x.is_finite() && *x > 0.)))?;
                }
                Ok(())
            }
            Self::SampleEvaluationSubmit { experiment_id, expected_revision, form_id, mode, minimum_valid, mapping, mapping_csv } => {
                canonical_id(experiment_id)?;
                canonical_id(form_id)?;
                rev(*expected_revision)?;
                boundary((1..=1_000_000).contains(minimum_valid) && mapping.len() <= 4096
                    && mapping.iter().all(|row| {
                        row.source_ref.len() == 64 && row.source_ref.bytes().all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase())
                            && safe_text(&row.sample_id, 160)
                    })
                    && mapping_csv.as_ref().is_none_or(|path| matches!(mode, SampleMode::Mapped) && mapping.is_empty()
                        && safe_text(path, 32768)))
            }
            Self::SplitAction { split_id, .. } => optional_id(split_id.as_deref()),
            Self::CsvImportUpdate {
                source_ref, expected_sha256, target_col_ref, target_kind, unlabeled_confirmed, wavelength_unit,
                values_stage, ordinary_without_complete_batches, next_intent,
            } => boundary(
                numbered_ref(source_ref, 'S')
                    && expected_sha256.len() == 64
                    && expected_sha256.bytes().all(|byte| matches!(byte, b'0'..=b'9' | b'a'..=b'f'))
                    && target_col_ref.as_deref().is_none_or(|value| numbered_ref(value, 'C'))
                    && !((target_col_ref.is_some() || target_kind.is_some()) && *unlabeled_confirmed == Some(true))
                    && (target_col_ref.is_some() || target_kind.is_some() || unlabeled_confirmed.is_some() || wavelength_unit.is_some()
                        || values_stage.is_some() || ordinary_without_complete_batches.is_some() || next_intent.is_some()),
            ),
            Self::CsvImportConfirm { operation_ref, review_token, .. } => {
                canonical_id(operation_ref.strip_prefix("csv-ui:").ok_or_else(invalid_request)?)?;
                canonical_id(review_token)
            }
            Self::DataProfileAdvice { profile_id, revision }
            | Self::StudyProfilePreview { profile_id, revision }
            | Self::StudyModelPreview { profile_id, revision } => {
                canonical_id(profile_id)?;
                boundary((1..=MAX_SAFE_INTEGER).contains(revision))
            }
            Self::DataProfileRun { source_kind, table_id } => {
                optional_id(table_id.as_deref())?;
                boundary(table_id.is_none() || matches!(source_kind, DataProfileSource::ProjectCsv))
            }
            Self::CsvGroupSplit { revision, table_id, test_numbers } => {
                canonical_id(table_id)?;
                let mut seen = std::collections::HashSet::new();
                boundary((1..=MAX_SAFE_INTEGER).contains(revision)
                    && (1..=1000).contains(&test_numbers.len())
                    && test_numbers.iter().all(|n| (1..=MAX_SAFE_INTEGER).contains(n) && seen.insert(*n)))
            }
            Self::CsvStartTraining { table_id, test_table_id, revision, preset } => {
                boundary(preset.is_none() || (test_table_id.is_none() && revision.is_none()))?;
                if let Some(value) = revision {
                    boundary(test_table_id.is_some() && *value > 0)?;
                    rev(*value)?;
                }
                canonical_id(table_id)?;
                optional_id(test_table_id.as_deref())
            }
            Self::InferenceFromCsv { table_id, model_id } => {
                canonical_id(table_id)?;
                optional_id(model_id.as_deref())
            }
        }
    }
}

#[cfg(test)]
mod annotation_tests {
    use super::UiAction;

    #[test]
    fn annotation_actions_are_closed_and_bound() {
        use serde_json::json;
        let valid = |body| serde_json::from_value::<UiAction>(body).is_ok_and(|a| a.validate().is_ok());
        let id = "a".repeat(32);
        for kind in ["intake_preview_folders", "intake_preview_auto", "intake_enter_annotation"] {
            let batch = "38e42c68-9b43-4a85-9566-0c075decc2e3";
            assert!(valid(json!({"kind":kind,"intake_id":batch})));
            assert!(!valid(json!({"kind":kind,"intake_id":"stale"})));
            assert!(!valid(json!({"kind":kind,"intake_id":batch,"extra":true})));
        }
        assert!(valid(json!({"kind":"annotation_card","operation":"start","card_ref":id,"declare":true})));
        for op in ["scope", "intake", "chosen", "project", "screen", "sam", "bright", "dark", "auto"] {
            assert!(valid(json!({"kind":"annotation_card","operation":op,"card_ref":id})));
            assert!(!valid(json!({"kind":"annotation_card","operation":op,"card_ref":id,"radius":0})));
        }
        for radius in [0, 10] {
            assert!(valid(json!({"kind":"annotation_card","operation":"trim","card_ref":id,"radius":radius})));
        }
        for radius in [json!(-1), json!(11), json!("3"), json!(true), json!(null)] {
            assert!(!valid(json!({"kind":"annotation_card","operation":"trim","card_ref":id,"radius":radius})));
        }
        assert!(!valid(json!({"kind":"annotation_card","operation":"trim","card_ref":id})));
        assert!(!valid(json!({"kind":"annotation_card","operation":"trim","card_ref":"stale","radius":3})));
        assert!(valid(json!({"kind":"annotation_task","operation":"retry_empty","control_ref":id})));
        assert!(valid(json!({"kind":"annotation_regions","card_ref":id,"samples":["R0123456789"],"purpose":"test"})));
        assert!(valid(json!({"kind":"annotation_round","card_ref":id,"operation":"renew","code":"B0123456789"})));
        assert!(!valid(json!({"kind":"annotation_regions","card_ref":id,"samples":["第2张"]})));
        assert!(!valid(json!({"kind":"annotation_card","operation":"cancel","card_ref":id,"declare":true})));
        assert!(!valid(json!({"kind":"annotation_task","operation":"start","control_ref":id})));
        assert!(!valid(json!({"kind":"annotation_catalog","operation":"rounds","content":"确认"})));
    }
}

#[cfg(test)]
mod band_tests {
    use super::UiAction;
    use serde_json::json;

    #[test]
    fn spatial_line_contract() {
        let id = "01234567-1234-4123-8123-123456789abc";
        for (pos, valid) in [(0.0, false), (0.2, true), (1.1, false)] {
            let body = json!({"kind":"spatial_move","preview_id":id,"position":pos});
            assert_eq!(serde_json::from_value::<UiAction>(body).unwrap().validate().is_ok(), valid);
        }
        assert!(serde_json::from_value::<UiAction>(json!({"kind":"spatial_apply","preview_id":id,"position":0.1})).is_err());
    }

    #[test]
    fn reserved_image_actions() {
        let mut roles = json!({"kind":"workspace_image_roles","revision":3,"test_numbers":[1,4],"inference_numbers":[3]});
        let valid = |v| serde_json::from_value::<UiAction>(v).is_ok_and(|a| a.validate().is_ok());
        assert!(valid(roles.clone()));
        for numbers in [json!([0]), json!([3,3]), json!([4])] {
            roles["inference_numbers"] = numbers;
            assert!(!valid(roles.clone()));
        }
        assert!(!valid(json!({"kind":"inference_from_reserve","experiment_id":"bad"})));
        assert!(valid(json!({"kind":"inference_from_reserve","experiment_id":"01234567-1234-4123-8123-123456789abc"})));
    }

    #[test]
    fn explicit_bands_wire_contract() {
        let body = json!({"kind":"apply_explicit_bands","wavelengths_nm":[1100.0,1150.0],
            "source_label":"key_bands","source_experiment_id":"01234567-1234-4123-8123-123456789abc","tolerance_nm":0.0});
        let mut action: UiAction = serde_json::from_value(body.clone()).unwrap();
        assert!(action.validate().is_ok());
        assert_eq!(serde_json::to_value(&action).unwrap(), body);
        if let UiAction::ApplyExplicitBands { wavelengths_nm, .. } = &mut action {
            wavelengths_nm[0] = f64::NAN;
        }
        assert!(action.validate().is_err());
        for waves in [json!([1]), json!([-1,2]), json!([1,1]), json!((1..=257).collect::<Vec<_>>())] {
            let mut bad = body.clone();
            bad["wavelengths_nm"] = waves;
            assert!(serde_json::from_value::<UiAction>(bad).unwrap().validate().is_err());
        }
        for (key, value) in [("source_label",json!("free")), ("source_experiment_id",json!("bad")),
                             ("other",json!(true)), ("tolerance_nm",json!(-1))] {
            let mut bad = body.clone();
            bad[key] = value;
            assert!(!serde_json::from_value::<UiAction>(bad).is_ok_and(|a| a.validate().is_ok()));
        }
    }
}

#[cfg(test)]
mod csv_action_tests {
    use super::UiAction;
    use serde_json::json;

    #[test]
    fn draft_actions_are_parameterless() {
        for kind in ["experiment_cancel", "experiment_resume", "study_cancel", "inference_cancel"] {
            let body = serde_json::json!({"kind": kind});
            let action: UiAction = serde_json::from_value(body.clone()).unwrap();
            assert!(action.validate().is_ok());
            assert_eq!(serde_json::to_value(action).unwrap(), body);
            assert!(serde_json::from_value::<UiAction>(serde_json::json!({"kind":kind, "id":"x"})).is_err());
        }
    }

    #[test]
    fn csv_import_update_validates_refs_digest_and_declarations() {
        let base = json!({"kind":"csv_import_update","source_ref":"S1","expected_sha256":"a".repeat(64)});
        let valid = |body| serde_json::from_value::<UiAction>(body).is_ok_and(|action| action.validate().is_ok());
        assert!(!valid(base.clone()));
        for kind in ["classification", "regression"] {
            let mut update = base.clone();
            update["target_kind"] = json!(kind);
            let action: UiAction = serde_json::from_value(update.clone()).unwrap();
            assert!(action.validate().is_ok());
            assert_eq!(serde_json::to_value(action).unwrap(), update);
            update["unlabeled_confirmed"] = json!(true);
            assert!(!valid(update));
        }
        let mut ready = base.clone();
        ready["wavelength_unit"] = json!("um");
        ready["values_stage"] = json!("preprocessed");
        ready["ordinary_without_complete_batches"] = json!(false);
        ready["next_intent"] = json!("inference");
        assert!(valid(ready.clone()));
        for (key, value) in [
            ("source_ref", json!("S01")), ("expected_sha256", json!("A".repeat(64))),
            ("target_col_ref", json!("C0")), ("wavelength_unit", json!("mm")),
            ("target_kind", json!("unknown")),
            ("values_stage", json!("imagined")), ("next_intent", json!("execute")),
        ] {
            let mut broken = ready.clone();
            broken[key] = value;
            assert!(!valid(broken), "{key}");
        }
        ready["target_col_ref"] = json!("C5");
        ready["unlabeled_confirmed"] = json!(true);
        assert!(!valid(ready));
    }

    #[test]
    fn csv_import_confirm_requires_operation_namespace_token_and_known_intent() {
        let token = "43103baa-1c5d-4bcd-8263-27120be03fd0";
        let operation = format!("csv-ui:{token}");
        let accepted = json!({"kind":"csv_import_confirm","operation_ref":operation,"review_token":token,"next_intent":"training"});
        let valid = |body| serde_json::from_value::<UiAction>(body).is_ok_and(|action| action.validate().is_ok());
        assert!(valid(accepted.clone()));
        for (key, value) in [("operation_ref", token), ("review_token", "../data.csv"), ("next_intent", "execute")] {
            let mut body = accepted.clone();
            body[key] = json!(value);
            assert!(!valid(body));
        }
    }

    #[test]
    fn data_profile_action_accepts_only_known_sources_and_canonical_table_ids() {
        let id = "43103baa-1c5d-4bcd-8263-27120be03fd0";
        for expected in [
            json!({"kind":"data_profile_run","source_kind":"project_csv","table_id":id}),
            json!({"kind":"data_profile_run","source_kind":"workspace_annotations"}),
            json!({"kind":"data_profile_run","source_kind":"active_draft"}),
            json!({"kind":"data_profile_advice","profile_id":id,"revision":1}),
            json!({"kind":"study_profile_preview","profile_id":id,"revision":2}),
            json!({"kind":"study_model_preview","profile_id":id,"revision":2}),
        ] {
            let action: UiAction = serde_json::from_value(expected.clone()).unwrap();
            assert!(action.validate().is_ok());
            assert_eq!(serde_json::to_value(action).unwrap(),expected);
        }
        for request in [
            json!({"kind":"data_profile_run","source_kind":"path","table_id":id}),
            json!({"kind":"study_model_preview","profile_id":id,"revision":1,"test_numbers":[2]}),
            json!({"kind":"study_model_preview","profile_id":"../x","revision":1}),
            json!({"kind":"study_profile_preview","profile_id":id,"revision":1,"folds":5}),
            json!({"kind":"study_profile_preview","profile_id":id,"revision":0}),
            json!({"kind":"data_profile_advice","profile_id":"../profile","revision":1}),
            json!({"kind":"data_profile_advice","profile_id":id,"revision":0}),
            json!({"kind":"data_profile_advice","profile_id":id,"revision":1,"text":"injected"}),
            json!({"kind":"data_profile_run","source_kind":"project_csv","table_id":"../table.csv"}),
            json!({"kind":"data_profile_run","source_kind":"workspace_annotations","table_id":id}),
            json!({"kind":"data_profile_run","source_kind":"project_csv","path":"data.csv"}),
        ] {
            assert!(!serde_json::from_value::<UiAction>(request).is_ok_and(|action| action.validate().is_ok()));
        }
    }

    #[test]
    fn prediction_sources_are_bound_to_a_model() {
        let id = "43103baa-1c5d-4bcd-8263-27120be03fd0";
        let file = std::env::temp_dir().join("sample.hdr");
        for body in [
            json!({"kind":"inference_from_files","model_id":id,"paths":[file]}),
            json!({"kind":"inference_from_holdout","model_id":id}),
        ] {
            let action: UiAction = serde_json::from_value(body.clone()).unwrap();
            assert!(action.validate().is_ok());
            assert_eq!(serde_json::to_value(action).unwrap(),body);
        }
        for body in [
            json!({"kind":"inference_from_files","model_id":id,"paths":[]}),
            json!({"kind":"inference_from_files","model_id":id,"paths":["relative.csv"]}),
            json!({"kind":"inference_from_holdout","model_id":"invalid"}),
            json!({"kind":"inference_from_holdout","model_id":id,"paths":[file]}),
        ] {
            assert!(!serde_json::from_value::<UiAction>(body).is_ok_and(|a| a.validate().is_ok()));
        }
    }

    #[test]
    fn table_group_split_requires_a_revision_and_unique_group_numbers() {
        let valid = json!({"kind":"csv_group_split","revision":1,
            "table_id":"43103baa-1c5d-4bcd-8263-27120be03fd0","test_numbers":[2,4]});
        let action: UiAction = serde_json::from_value(valid.clone()).unwrap();
        assert!(action.validate().is_ok());
        assert_eq!(serde_json::to_value(action).unwrap(), valid);
        for (key, value) in [("revision", json!(0)), ("table_id", json!("bad")),
                              ("test_numbers", json!([])), ("test_numbers", json!([1,1])),
                              ("test_numbers", json!([0]))] {
            let mut body = valid.clone();
            body[key] = value;
            assert!(serde_json::from_value::<UiAction>(body).unwrap().validate().is_err());
        }
    }

    #[test]
    fn inference_adjustment_forwards_window_and_four_borders() {
        let body = json!({"kind":"inference_adjust","expected_revision":3,"neighborhood":13,
            "foreground":{"mode":"brightness_edges","top_min":0,"bottom_min":2,"left_min":1,"right_min":3}});
        let action: UiAction = serde_json::from_value(body.clone()).unwrap();
        assert!(action.validate().is_ok());
        assert_eq!(serde_json::to_value(action).unwrap(), body);
        for key in ["top_min", "bottom_min"] {
            let mut invalid = body.clone();
            invalid["foreground"][key] = json!(super::MAX_SAFE_INTEGER + 1);
            assert!(serde_json::from_value::<UiAction>(invalid).unwrap().validate().is_err());
        }
        let mut invalid = body;
        invalid["neighborhood"] = json!(0);
        assert!(serde_json::from_value::<UiAction>(invalid).unwrap().validate().is_err());
    }

    #[test]
    fn preprocessing_presets_only_create_new_drafts() {
        let id = "43103baa-1c5d-4bcd-8263-27120be03fd0";
        for mut body in [json!({"kind":"csv_start_training","table_id":id}),
                         json!({"kind":"annotation_complete","cube_ids":[id]})] {
            for preset in ["raw", "snv", "l2"] {
                body["preset"] = json!(preset);
                let action: UiAction = serde_json::from_value(body.clone()).unwrap();
                assert!(action.validate().is_ok());
                assert_eq!(serde_json::to_value(action).unwrap(),body);
            }
            body["preset"] = json!("bad");
            assert!(serde_json::from_value::<UiAction>(body).is_err());
        }
        let update: UiAction = serde_json::from_value(json!({"kind":"csv_start_training",
            "table_id":id,"test_table_id":id,"revision":2,"preset":"snv"})).unwrap();
        assert!(update.validate().is_err());
    }

    #[test]
    fn csv_actions_keep_strict_ids_and_known_fields() {
        let id = "43103baa-1c5d-4bcd-8263-27120be03fd0";
        for (kind,optional) in [("csv_start_training","test_table_id"),("inference_from_csv","model_id")] {
            let mut body = json!({"kind":kind,"table_id":id});
            body[optional] = json!(id);
            let action: UiAction = serde_json::from_value(body.clone()).unwrap();
            assert!(action.validate().is_ok());
            assert_eq!(serde_json::to_value(action).unwrap(),body);
            body[optional] = json!("../local.csv");
            assert!(serde_json::from_value::<UiAction>(body.clone()).unwrap().validate().is_err());
            body["unexpected"] = json!(true);
            assert!(serde_json::from_value::<UiAction>(body).is_err());
        }
    }
}
