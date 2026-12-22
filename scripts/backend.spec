# -*- mode: python ; coding: utf-8 -*-
"""Current source onedir; build_release.ps1 supplies a new, isolated build root."""
import os
from pathlib import Path
import sys
import importlib.util

from PyInstaller.config import CONF
from PyInstaller.utils.hooks import collect_data_files, collect_submodules

ROOT = Path(SPECPATH).resolve().parent
OUTPUT = Path(os.environ["SPECTRUM_BUILD_ROOT"]).resolve()
RELEASES = ROOT / 'artifacts' / 'releases'
if OUTPUT.parent != RELEASES or not OUTPUT.is_dir() or any(
        (OUTPUT / part).exists() for part in ('engine-build', 'engine-dist')):
    raise ValueError("SPECTRUM_BUILD_ROOT must be a fresh release directory")
sys.path[:0] = [str(ROOT / 'src-python'), str(ROOT)]
CONF["distpath"] = str(OUTPUT / "engine-dist")
CONF["workpath"] = str(OUTPUT / "engine-build")
Path(CONF["workpath"]).mkdir(parents=True, exist_ok=True)

slim = os.environ.get("SPECTRUMAGENT_SLIM_BACKEND") == "1"
def runtime_module(name):
    return not {'tests', 'testing', 'test', '__pycache__'}.intersection(name.split('.'))

hiddenimports = (collect_submodules("rasterio", filter=(lambda name: runtime_module(name) and not name.startswith("rasterio.rio")) if slim else lambda name: True)
                 + collect_submodules("uvicorn")
                 + collect_submodules("spectrumagent", filter=runtime_module, on_error="raise")
                 + collect_submodules("spectral", filter=runtime_module if slim else lambda name: True)
                 # savefig selects this backend by output suffix at runtime;
                 # the automatic matplotlib hook only sees use("Agg").
                 + ["matplotlib.backends.backend_svg"])
# Python modules and package data are separate collections. In particular the
# catalog is read during database migration, before the readiness handshake.
# Model provenance hashes the exact implementation sources at runtime. PYZ
# bytecode alone cannot satisfy those reads in an installed application.
package = ROOT / "src-python" / "spectrumagent"
def runtime_data():
    for source, target in collect_data_files("spectrumagent", include_py_files=True,
                                             includes=["**/*.py", "**/*.json"]):
        path = Path(source)
        relative = path.resolve().relative_to(package)
        if any(part.startswith('.') or part in {'tests', 'testing', '__pycache__'}
               for part in relative.parts):
            continue
        yield source, target

datas = collect_data_files("rasterio") + list(runtime_data())
sam_runtime = importlib.util.find_spec('sam2') is not None
checkpoint = ROOT / 'models' / 'sam2.1_hiera_tiny.pt'
if sam_runtime:
    hiddenimports += collect_submodules('sam2', filter=lambda name: not any(part in name for part in ('automatic_mask_generator', 'sam2_video_predictor')))
    hiddenimports += collect_submodules('hydra') + collect_submodules('omegaconf')
    hiddenimports += ['torch', 'torchvision', 'sam2.build_sam', 'sam2.sam2_image_predictor']
    datas += collect_data_files('sam2') + collect_data_files('hydra')
    if checkpoint.is_file():
        if checkpoint.resolve() != checkpoint or checkpoint.is_symlink():
            raise ValueError('SAM checkpoint must be a local release input')
        datas.append((str(checkpoint), 'models'))

# Keep only build facts. No environment dump or user runtime paths.
import hashlib
import json
weight_hash = None
if sam_runtime and checkpoint.is_file():
    with checkpoint.open('rb') as stream:
        weight_hash = hashlib.file_digest(stream, 'sha256').hexdigest()
with (OUTPUT / 'freeze-inputs.json').open('x', encoding='utf-8') as record:
    json.dump(dict(slim=slim, sam_runtime=sam_runtime, sam_checkpoint_sha256=weight_hash), record)

a = Analysis(
    [str(ROOT / "backend" / "__main__.py")],
    pathex=[str(ROOT), str(ROOT / "src-python")], binaries=[], datas=datas,
    hiddenimports=hiddenimports, hookspath=[], hooksconfig={"matplotlib":{"backends":["Agg","svg"]}} if slim else {},
    runtime_hooks=[], excludes=["pysptools","pytest","_pytest","IPython","tkinter","PyQt5","PyQt6","PySide2","PySide6"] if slim else [], noarchive=False, optimize=0,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz, a.scripts, [], exclude_binaries=True,
    name="app", debug=False, bootloader_ignore_signals=False,
    strip=False, upx=False, console=True, disable_windowed_traceback=False,
    contents_directory="_internal",
)
coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False, name="app")
