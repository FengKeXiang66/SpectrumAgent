"""Stage and verify one complete frozen backend for a Windows release."""
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import sys


class ReleaseResources:
    def __init__(self, workspace, payload, output):
        self.root = Path(workspace).resolve()
        self.source = self.checked(payload)
        self.output = self.checked(output)
        if (self.output.parent != self.root / 'artifacts/releases'
                or self.source != self.output / 'engine-dist/app' or not self.output.is_dir()):
            raise ValueError('Payload and records must belong to one release directory')
        self.staged = self.checked(self.root / 'src-tauri/resources/backend')
        self.release = self.checked(self.root / 'src-tauri/target/release/resources/backend')

    def checked(self, path):
        path = Path(path).absolute()
        if '..' in path.parts or path == self.root or not path.is_relative_to(self.root):
            raise ValueError(f'Packaging path must stay within workspace: {path}')
        for item in (path, *path.parents):
            if item == self.root:
                break
            if item.is_symlink() or item.is_junction():
                raise ValueError(f'Linked packaging path: {item}')
        if not path.resolve().is_relative_to(self.root):
            raise ValueError(f'Resolved packaging path escapes workspace: {path}')
        return path

    @staticmethod
    def sha(path):
        with path.open('rb') as stream:
            return hashlib.file_digest(stream, 'sha256').hexdigest()

    def inventory(self, directory, *, allow_empty=False):
        entries = []
        for path in sorted(directory.rglob('*')):
            self.checked(path)
            if path.is_file():
                entries.append(dict(path=path.relative_to(directory).as_posix(),
                                    bytes=path.stat().st_size, sha256=self.sha(path)))
        if not entries and not allow_empty:
            raise ValueError(f'Empty backend payload: {directory}')
        return entries

    @staticmethod
    def require_same(expected, actual, label):
        wanted = {row['path']: row for row in expected}
        found = {row['path']: row for row in actual}
        missing = sorted(wanted.keys() - found.keys())
        extra = sorted(found.keys() - wanted.keys())
        changed = sorted(key for key in wanted.keys() & found.keys() if wanted[key] != found[key])
        if missing or extra or changed:
            raise ValueError(f'{label} differs: missing={missing[:10]}, extra={extra[:10]}, changed={changed[:10]}')

    def record(self, name, data):
        """Publish complete ownership evidence before the first rename."""
        path = self.checked(self.output / name)
        temp = self.checked(path.with_suffix('.tmp'))
        if path.exists():
            raise ValueError(f'Refuse to overwrite release record: {name}')
        with temp.open('x', encoding='utf-8') as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        temp.rename(path)

    def recorded(self, name):
        return json.loads(self.checked(self.output / name).read_text('utf-8'))

    def stamp(self, path, entries=None):
        path = self.checked(path)
        stat = path.stat()
        if not stat.st_ino:
            raise ValueError(f'Cannot establish ownership of {path}')
        if path.is_dir():
            files = self.inventory(path, allow_empty=True) if entries is None else entries
            folders = [p.relative_to(path).as_posix() for p in sorted(path.rglob('*'))
                       if self.checked(p).is_dir()]
            digest = hashlib.sha256(json.dumps([files, folders], sort_keys=True).encode()).hexdigest()
        elif path.is_file():
            digest = self.sha(path)
        else:
            raise ValueError(f'Unsupported release object: {path}')
        return [stat.st_dev, stat.st_ino, digest]

    def replace_tree(self, destination, backup_name, prepared_name, expected):
        backup = self.checked(self.output / backup_name)
        prepared = self.checked(self.output / prepared_name)
        if backup.exists() or prepared.exists():
            raise ValueError(f'Refuse to overwrite a previous packaging backup: {backup}')
        shutil.copytree(self.source, prepared)
        copied = self.inventory(prepared)
        self.require_same(expected, copied, 'Prepared backend')
        destination.parent.mkdir(parents=True, exist_ok=True)
        old = self.stamp(destination) if destination.exists() else None
        self.record(backup_name + '.json', dict(previous=old, replacement=self.stamp(prepared, copied)))
        if old:
            destination.rename(backup)
        prepared.rename(destination)

    def restore(self, destination, backup_name, retained_name, replacement=None):
        """A missing record means this batch never started changing this target."""
        name = backup_name + '.json'
        if not self.checked(self.output / name).exists():
            return
        record = self.recorded(name)
        backup = self.checked(self.output / backup_name)
        retained = self.checked(self.output / retained_name)
        previous = record['previous']
        current = self.stamp(destination) if destination.exists() else None
        if current == previous and not backup.exists():
            return  # Not moved yet, or already restored.
        if previous is not None:
            if not backup.exists() or self.stamp(backup) != previous:
                raise ValueError(f'Original backup missing or changed: {backup}')
        elif backup.exists():
            raise ValueError(f'Unexpected backup: {backup}')
        if current is not None:
            if current != record.get('replacement', replacement) or retained.exists():
                raise ValueError(f'Refuse to replace unowned or modified output: {destination}')
            destination.rename(retained)
        if previous is not None:
            backup.rename(destination)
        print(f'Restored {destination}')

    def installer(self, operation):
        config = json.loads(self.checked(self.root / 'src-tauri/tauri.conf.json').read_text('utf-8-sig'))
        name = f"{config['productName']}_{config['version']}_x64-setup.exe"
        if not re.fullmatch(r'SpectrumAgent_[0-9]+\.[0-9]+\.[0-9]+_x64-setup\.exe', name):
            raise ValueError('Unexpected NSIS output name')
        path = self.checked(self.root / 'src-tauri/target/release/bundle/nsis' / name)
        backup = self.checked(self.output / 'prior-installer.exe')
        marker = 'prior-installer.exe.json'
        candidate = 'installer-candidate.json'
        script = self.checked(self.root / 'src-tauri/target/release/nsis/x64/installer.nsi')
        if operation == 'prepare-installer':
            if backup.exists() or (path.exists() and not path.is_file()):
                raise ValueError('Unsafe installer backup or destination')
            previous = self.stamp(path) if path.exists() else None
            prior_script = script.stat() if script.is_file() else None
            self.record(marker, dict(previous=previous, name=name,
                        prior_script=[prior_script.st_ino, prior_script.st_mtime_ns] if prior_script else None))
            if previous:
                path.rename(backup)
            return
        if not self.checked(self.output / marker).exists():
            if operation == 'restore-installer':
                return
            raise ValueError('Installer preparation record missing')
        if self.recorded(marker)['name'] != name:
            raise ValueError('Installer name changed during release')
        if operation == 'capture-installer':
            if not path.is_file() or not path.stat().st_size:
                raise ValueError('New installer missing or empty')
            self.record(candidate, dict(stamp=self.stamp(path)))
            generated = script.stat()
            if [generated.st_ino, generated.st_mtime_ns] == self.recorded(marker)['prior_script']:
                raise ValueError('NSIS script was not regenerated by this build')
        elif operation == 'restore-installer':
            replacement = self.recorded(candidate)['stamp'] if self.checked(self.output / candidate).exists() else None
            self.restore(path, backup.name, 'failed-installer.exe', replacement)
        elif operation == 'deliver':
            expected = self.recorded('bundled-inventory.json')['files']
            self.require_same(expected, self.inventory(self.source), 'Frozen backend after smoke')
            self.require_same(expected, self.inventory(self.release), 'Bundled backend after smoke')
            self.require_same(expected, self.inventory(self.checked(self.output / 'staged-backend')), 'Restored stage')
            stamp = self.recorded(candidate)['stamp']
            if self.stamp(path) != stamp:
                raise ValueError('Installer changed after bundling')
            delivery = self.checked(self.output / name)
            with path.open('rb') as source, delivery.open('xb') as target:
                shutil.copyfileobj(source, target)
            if self.sha(delivery) != stamp[-1]:
                raise ValueError('Installer delivery copy differs')

    def check_inputs(self):
        package = self.checked(self.root / 'src-python/spectrumagent')
        frozen = self.checked(self.source / '_internal/spectrumagent')
        inputs = self.recorded('freeze-inputs.json')
        inventory = self.recorded('source-inventory.json')
        hashes = {row['path']: row['sha256'] for row in inventory['files']}
        if not self.checked(self.source / 'app.exe').is_file():
            raise ValueError('Backend executable missing')
        originals = set()
        for path in package.rglob('*'):
            relative = path.relative_to(package)
            if any(part.startswith('.') or part in {'tests', 'testing', '__pycache__'} for part in relative.parts):
                continue
            if path.suffix not in {'.py', '.json'} or not self.checked(path).is_file():
                continue
            counterpart = self.checked(frozen / relative)
            digest = self.sha(path)
            if (not counterpart.is_file() or digest != self.sha(counterpart)
                    or hashes.get(path.relative_to(self.root).as_posix()) != digest):
                raise ValueError(f'Frozen input missing, changed or outside source inventory: {relative}')
            originals.add(relative)
        if Path('annotation/catalog/plastic.json') not in originals:
            raise ValueError('Migration catalog missing')
        packaged = {p.relative_to(frozen) for p in frozen.rglob('*') if self.checked(p).is_file()}
        if packaged != originals:
            raise ValueError('Unexpected package data in frozen backend')
        if inputs['sam_runtime']:
            config = self.checked(self.source / '_internal/sam2/configs/sam2.1/sam2.1_hiera_t.yaml')
            if not config.is_file():
                raise ValueError('SAM Tiny configuration missing')
        weight = self.checked(self.source / '_internal/models/sam2.1_hiera_tiny.pt')
        expected = inputs['sam_checkpoint_sha256']
        if (self.sha(weight) if weight.is_file() else None) != expected:
            raise ValueError('Bundled SAM checkpoint differs from freeze inputs')
        if expected and self.sha(self.checked(self.root / 'models' / weight.name)) != expected:
            raise ValueError('SAM checkpoint changed during release')
        return len(originals)

    def verify_installer_sources(self, expected):
        nsi = self.checked(self.root / 'src-tauri/target/release/nsis/x64/installer.nsi')
        script = nsi.read_text('utf-8-sig')
        targets = {}
        for name, path in re.findall(r'^\s*File /a "/oname=([^"]+)" "([^"]+)"', script, re.MULTILINE):
            file = PureWindowsPath(name)
            if file.is_relative_to(PureWindowsPath('resources/backend')):
                relative = file.relative_to(PureWindowsPath('resources/backend')).as_posix()
                if relative in targets:
                    raise ValueError(f'Duplicate NSIS backend file: {relative}')
                target = self.checked(Path(path.replace('$$', '$').replace('$\\`', '`')))
                if target != self.staged / relative:
                    raise ValueError(f'NSIS backend file is not from the current stage: {relative}')
                targets[relative] = target
        if set(targets) != {entry['path'] for entry in expected}:
            raise ValueError('NSIS resource directives do not match the complete backend inventory')
        for entry in expected:
            if self.sha(targets[entry['path']]) != entry['sha256']:
                raise ValueError(f"NSIS source file differs: {entry['path']}")
        webview = re.search(r'^!define WEBVIEW2INSTALLERPATH "([^"]+)"', script, re.MULTILINE)
        if ('!define ARCH "x64"' not in script or '!define INSTALLWEBVIEW2MODE "offlineInstaller"' not in script or not webview
                or not self.checked(webview[1].replace('$$', '$').replace('$\\`', '`')).is_file()
                or 'File "/oname=$TEMP\\MicrosoftEdgeWebView2RuntimeInstaller.exe" "${WEBVIEW2INSTALLERPATH}"' not in script):
            raise ValueError('NSIS installer does not embed the offline WebView2 runtime')
        with nsi.open('rb') as src, self.checked(self.output / 'installer.nsi').open('xb') as dest:
            shutil.copyfileobj(src, dest)

    def run(self, operation):
        if operation == 'restore':
            return self.restore(self.staged, 'prior-resources-backend', 'staged-backend')
        if operation == 'restore-bundled':
            return self.restore(self.release, 'prior-release-backend', 'failed-release-backend')
        if operation in {'prepare-installer', 'capture-installer', 'restore-installer', 'deliver'}:
            return self.installer(operation)
        if operation == 'portable':
            originals = self.check_inputs()
            expected = self.inventory(self.source)
            self.require_same(self.recorded('stage-inventory.json')['files'], expected, 'Frozen batch')
            self.require_same(expected, self.inventory(self.staged), 'Staged backend')
            self.require_same(expected, self.inventory(self.release), 'Bundled backend')
            self.record('bundled-inventory.json', dict(source=str(self.source), files=expected))
            print(f'portable: verified {len(expected)} files and {originals} runtime inputs')
            return
        if operation not in {'stage', 'prepare-bundled', 'bundled'}:
            raise ValueError(f'Unknown resource operation: {operation}')
        originals = self.check_inputs()
        expected = self.inventory(self.source)
        if operation != 'stage':
            self.require_same(self.recorded('stage-inventory.json')['files'], expected, 'Frozen batch')
            self.require_same(expected, self.inventory(self.staged), 'Staged backend')
        if operation == 'bundled':
            self.require_same(expected, self.inventory(self.release), 'Bundled backend')
            self.verify_installer_sources(expected)
        else:
            target, backup, prepared, retained = (
                (self.staged, 'prior-resources-backend', 'prepared-backend', 'staged-backend')
                if operation == 'stage' else
                (self.release, 'prior-release-backend', 'prepared-release-backend', 'failed-release-backend'))
            if self.checked(self.output / (backup + '.json')).exists():
                raise ValueError('Batch already prepared this resource tree')
            try:
                self.replace_tree(target, backup, prepared, expected)
                self.record(f'{operation}-inventory.json', dict(source=str(self.source), files=expected))
            except Exception as failure:
                try:
                    self.restore(target, backup, retained)
                except Exception as recovery:
                    raise ExceptionGroup('Staging and restoration failed', [failure, recovery]) from None
                raise
        if operation == 'bundled':
            self.record('bundled-inventory.json', dict(source=str(self.source), files=expected))
        print(f'{operation}: verified {len(expected)} files and {originals} runtime inputs')


if __name__ == '__main__':
    operation, workspace, payload, output = sys.argv[1:]
    ReleaseResources(workspace, payload, output).run(operation)
