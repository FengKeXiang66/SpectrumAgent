# Run in a fresh shell: powershell.exe -NoProfile -ExecutionPolicy Bypass -File scripts/check_agent_baseline.ps1
# Local, offline contract checks. Run the affected suites and production build separately.
$ErrorActionPreference = 'Stop'
$root = (Resolve-Path -LiteralPath "$PSScriptRoot\..").Path
Set-Location -LiteralPath $root
$timer = [Diagnostics.Stopwatch]::StartNew()
$work = Join-Path $root ('.tmp-agent-check-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $work | Out-Null
try {
    $env:TEMP = $env:TMP = $work
    $env:LOCALAPPDATA = "$work\local"
    $env:APPDATA = "$work\roaming"
    $env:MPLCONFIGDIR = "$work\mpl"
    New-Item -ItemType Directory -Path $env:LOCALAPPDATA,$env:APPDATA | Out-Null
    $env:PYTHONDONTWRITEBYTECODE = '1'
    $env:PYTHONUTF8 = '1'
    $env:PYTHONPATH = "$root;$root\src-python;$root\tests"
    $env:OMP_NUM_THREADS = $env:OPENBLAS_NUM_THREADS = $env:MKL_NUM_THREADS = '1'
    $env:SPECTRUMAGENT_TEST_PYTHON = "$root\.toolchains\dev-venv\Scripts\python.exe"
    $env:PATH = "$root\.toolchains\node-v24.19.0-win-x64;$root\.cargo-home\bin;$env:PATH"
    $cases = @(
        'tests/test_agent_tool_kits.py::test_live_catalog_contract_and_counterexamples'
        'tests/test_agent_tool_kits.py::test_core_and_hidden_compatibility_handlers'
        'tests/test_agent_tool_kits.py::test_seven_kits_offer_only_tools_for_the_selected_context'
        'tests/test_session_management.py::test_snapshot_uses_only_sqlite_and_tracks_live_tasks'
        'tests/test_single_loop_agent.py::test_resume_completed_training_requires_edit_before_reconfirmation'
        'tests/test_single_loop_agent.py::test_parallel_confirmations'
        'tests/test_single_loop_agent.py::test_close_training_draft_preserves_archive_and_inference'
        'tests/test_single_loop_agent.py::test_silent_experiment_activation_binds_before_validation'
        'tests/test_single_loop_agent.py::test_study_does_not_read_holdout_and_mixed_writes_are_rejected'
        'tests/test_ui_actions.py::test_parameterless_draft_actions_and_work_scope'
        'tests/test_ui_actions.py::test_csv_target_kind_contract'
    )
    & $env:SPECTRUMAGENT_TEST_PYTHON -B -m pytest -q -p no:cacheprovider --basetemp="$work\pytest" @cases
    if ($LASTEXITCODE) { throw 'Python baseline failed' }

    node.exe --experimental-strip-types --test --test-concurrency=1 tests/ui-action-contract.test.mjs tests/active-action-dock.test.mjs tests/ui-actions.test.mjs
    if ($LASTEXITCODE) { throw 'Node baseline failed' }

    $env:RUSTUP_HOME = "$root\.toolchains\rustup"
    $env:CARGO_HOME = "$root\.cargo-home"
    $env:CARGO_TARGET_DIR = "$root\src-tauri\target"
    $env:CARGO_PROFILE_DEV_DEBUG = '0'
    $vcvars = "$root\.toolchains\VSBuildTools\VC\Auxiliary\Build\vcvars64.bat"
    if (Test-Path -LiteralPath $vcvars) {
        $vcEnvironment = & $env:ComSpec /d /c ('call "{0}" >nul && set' -f $vcvars)
        if ($LASTEXITCODE) { throw 'MSVC initialization failed' }
        foreach ($entry in $vcEnvironment) {
            if ($entry -match '^([^=]+)=(.+)$') { [Environment]::SetEnvironmentVariable($Matches[1], $Matches[2]) }
        }
    }
    cargo.exe test --manifest-path src-tauri/Cargo.toml --locked --offline --lib agent::ui_actions::
    if ($LASTEXITCODE) { throw 'Rust baseline failed' }
    foreach ($check in 'update_api_schema','update_operator_surfaces','audit_project_resources') {
        & $env:SPECTRUMAGENT_TEST_PYTHON -B "scripts/$check.py" --check
        if ($LASTEXITCODE) { throw "$check failed" }
    }
} finally {
    if ((Resolve-Path -LiteralPath $work).Path -eq $work -and !(Get-Item -LiteralPath $work).LinkType) {
        Remove-Item -LiteralPath $work -Recurse -Force
    }
    Write-Host ('Elapsed: {0:F1}s' -f $timer.Elapsed.TotalSeconds)
}
