"""Repeated packaging must remove stale resources without losing backups."""
import importlib.util
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location('release_resources', Path(__file__).resolve().parents[1] / 'scripts/release_resources.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
ReleaseResources = module.ReleaseResources


@pytest.fixture
def release(tmp_path):
    root = tmp_path / 'workspace'
    source = root / 'artifacts/new/engine-dist/app'
    output = root / 'artifacts/new'
    original = root / 'src-python/spectrumagent/api/catalog.json'
    original.parent.mkdir(parents=True)
    original.write_bytes(b'{"version":2}')
    frozen = source / '_internal/spectrumagent/api/catalog.json'
    frozen.parent.mkdir(parents=True)
    frozen.write_bytes(original.read_bytes())
    (source / 'app.exe').write_bytes(b'new-engine')
    service = ReleaseResources(root, source, output)
    service.staged.mkdir(parents=True)
    (service.staged / 'previous.exe').write_bytes(b'old-resources')
    service.release.mkdir(parents=True)
    (service.release / 'stale.dll').write_bytes(b'previous-runtime')
    (service.release / 'app.exe').write_bytes(b'old-engine')
    return service


def installer(service):
    webview = service.root / 'src-tauri/target/.tauri/x64/webview2.exe'
    webview.parent.mkdir(parents=True)
    webview.write_bytes(b'offline-runtime')
    nsi = service.root / 'src-tauri/target/release/nsis/x64/installer.nsi'
    nsi.parent.mkdir(parents=True)
    lines = ['!define ARCH "x64"', '!define INSTALLWEBVIEW2MODE "offlineInstaller"',
             f'!define WEBVIEW2INSTALLERPATH "{webview}"',
             'File "/oname=$TEMP\\MicrosoftEdgeWebView2RuntimeInstaller.exe" "${WEBVIEW2INSTALLERPATH}"']
    lines += [f'File /a "/oname=resources/backend/{row["path"]}" "{service.staged / row["path"]}"'
              for row in service.inventory(service.source)]
    nsi.write_text('\n'.join(lines), 'utf-8')


def test_repeated_build_uses_exact_payload_and_preserves_old_files(release):
    release.run('stage')
    release.run('prepare-bundled')
    assert not (release.release / 'stale.dll').exists()
    assert (release.output / 'prior-release-backend/stale.dll').read_bytes() == b'previous-runtime'
    assert (release.output / 'prior-release-backend/app.exe').read_bytes() == b'old-engine'
    assert release.inventory(release.source) == release.inventory(release.release)
    installer(release)
    release.run('bundled')
    assert (release.output / 'bundled-inventory.json').is_file()
    release.run('restore')
    assert (release.staged / 'previous.exe').read_bytes() == b'old-resources'
    assert (release.output / 'staged-backend/app.exe').read_bytes() == b'new-engine'


def test_verification_still_rejects_extra_and_changed_release_bytes(release):
    release.run('stage')
    release.run('prepare-bundled')
    (release.release / 'extra.dll').write_bytes(b'extra')
    with pytest.raises(ValueError, match="extra=.*extra.dll"):
        release.run('bundled')
    (release.release / 'extra.dll').unlink()
    (release.release / 'app.exe').write_bytes(b'bad-engine')
    with pytest.raises(ValueError, match="changed=.*app.exe"):
        release.run('bundled')


def test_backup_is_never_overwritten(release):
    release.run('stage')
    release.run('prepare-bundled')
    with pytest.raises(ValueError, match='Refuse to overwrite'):
        release.run('prepare-bundled')
    assert (release.output / 'prior-release-backend/stale.dll').read_bytes() == b'previous-runtime'
    assert (release.release / 'app.exe').read_bytes() == b'new-engine'


def test_outside_workspace_and_wrong_frozen_json_are_rejected(release):
    with pytest.raises(ValueError, match='within workspace'):
        ReleaseResources(release.root, release.root.parent / 'outside', release.output)
    (release.source / '_internal/spectrumagent/api/catalog.json').write_bytes(b'{}')
    with pytest.raises(ValueError, match='Frozen JSON'):
        release.run('stage')
    assert (release.staged / 'previous.exe').read_bytes() == b'old-resources'
