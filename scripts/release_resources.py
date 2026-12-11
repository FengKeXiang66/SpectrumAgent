"""Stage and verify one complete frozen backend for a Windows release."""
import hashlib
import json
from pathlib import Path, PureWindowsPath
import re
import shutil
import sys


class ReleaseResources:
    def __init__(self, workspace, payload, output):
        self.root = Path(workspace).resolve()
        self.source = self.checked(payload)
        self.output = self.checked(output)
        self.staged = self.checked(self.root / 'src-tauri/resources/backend')
        self.release = self.checked(self.root / 'src-tauri/target/release/resources/backend')

    def checked(self, path):
        path = Path(path).absolute()
        if path == self.root or not path.is_relative_to(self.root):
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

    def inventory(self, directory):
        entries = []
        for path in sorted(directory.rglob('*')):
            self.checked(path)
            if path.is_file():
                entries.append(dict(path=path.relative_to(directory).as_posix(),
                                    bytes=path.stat().st_size, sha256=self.sha(path)))
        if not entries:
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

    def replace_tree(self, destination, backup_name, prepared_name, expected):
        backup = self.checked(self.output / backup_name)
        prepared = self.checked(self.output / prepared_name)
        if backup.exists() or prepared.exists():
            raise ValueError(f'Refuse to overwrite a previous packaging backup: {backup}')
        shutil.copytree(self.source, prepared)
        self.require_same(expected, self.inventory(prepared), 'Prepared backend')
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.exists():
            self.inventory(destination)  # Reject linked descendants before moving anything.
            destination.rename(backup)
        try:
            prepared.rename(destination)
        except OSError:
            if backup.exists():
                backup.rename(destination)
            raise

    def restore(self):
        retained = self.checked(self.output / 'staged-backend')
        backup = self.checked(self.output / 'prior-resources-backend')
        if retained.exists():
            raise ValueError(f'Refuse to overwrite retained backend: {retained}')
        self.inventory(self.staged)
        if backup.exists():
            self.inventory(backup)
        self.staged.rename(retained)
        if backup.exists():
            backup.rename(self.staged)
        print('Restored the original source resource tree')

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
                target = self.checked(Path(path))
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
        shutil.copyfile(nsi, self.output / 'installer.nsi')

    def run(self, operation):
        if operation == 'restore':
            return self.restore()
        originals = list((self.root / 'src-python/spectrumagent').rglob('*.json'))
        if not originals or not (self.source / 'app.exe').is_file():
            raise ValueError('Backend executable or source package JSON resources missing')
        for original in originals:
            relative = original.relative_to(self.root / 'src-python/spectrumagent')
            frozen = self.checked(self.source / '_internal/spectrumagent' / relative)
            if not frozen.is_file() or self.sha(original) != self.sha(frozen):
                raise ValueError(f'Frozen JSON missing or different: {relative}')
        expected = self.inventory(self.source)
        if operation == 'stage':
            self.replace_tree(self.staged, 'prior-resources-backend', 'prepared-backend', expected)
        elif operation == 'prepare-bundled':
            self.require_same(expected, self.inventory(self.staged), 'Staged backend')
            # Cargo/Tauri copy resources incrementally and leave removed files
            # behind. Preserve that tree, then start with this complete payload.
            self.replace_tree(self.release, 'prior-release-backend', 'prepared-release-backend', expected)
        elif operation == 'bundled':
            self.require_same(expected, self.inventory(self.staged), 'Staged backend')
            self.require_same(expected, self.inventory(self.release), 'Bundled backend')
            self.verify_installer_sources(expected)
        else:
            raise ValueError(f'Unknown resource operation: {operation}')
        (self.output / f'{operation}-inventory.json').write_text(
            json.dumps(dict(source=str(self.source), files=expected), ensure_ascii=False, indent=2) + '\n', 'utf-8')
        print(f'{operation}: verified {len(expected)} files and {len(originals)} JSON resources')


if __name__ == '__main__':
    operation, workspace, payload, output = sys.argv[1:]
    ReleaseResources(workspace, payload, output).run(operation)
