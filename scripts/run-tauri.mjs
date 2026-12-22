import { execFileSync } from 'node:child_process';
import { existsSync } from 'node:fs';
import { createRequire } from 'node:module';
import { join, resolve } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const require = createRequire(import.meta.url);
const repository = fileURLToPath(new URL('../', import.meta.url));

// Initialize only this process and its children; never change the user's PATH.
export function initializeMsvc() {
  if (process.platform !== 'win32') return;

  let vcvars = join(repository, '.toolchains', 'VSBuildTools', 'VC', 'Auxiliary', 'Build', 'vcvars64.bat');
  if (!existsSync(vcvars)) {
    const programFiles = process.env['ProgramFiles(x86)'] || process.env.ProgramFiles;
    const vswhere = programFiles && join(programFiles, 'Microsoft Visual Studio', 'Installer', 'vswhere.exe');
    if (!vswhere || !existsSync(vswhere)) {
      throw new Error('未找到 Visual Studio 安装器。请安装 Build Tools，并勾选“使用 C++ 的桌面开发”。');
    }
    const installation = execFileSync(vswhere, [
      '-latest', '-products', '*',
      '-requires', 'Microsoft.VisualStudio.Component.VC.Tools.x86.x64',
      '-property', 'installationPath', '-utf8',
    ], { encoding: 'utf8', windowsHide: true }).trim();
    vcvars = installation && join(installation, 'VC', 'Auxiliary', 'Build', 'vcvars64.bat');
  }
  if (!vcvars || !existsSync(vcvars)) {
    throw new Error('未找到 x64 C++ 编译工具。请在 Visual Studio Installer 中勾选“使用 C++ 的桌面开发”和 Windows SDK。');
  }

  // Keep paths in an environment variable rather than interpolating them into
  // shell code. /u preserves Unicode paths in the internal `set` command output.
  const variable = 'SPECTRUMAGENT_VCVARS_BOOTSTRAP';
  const output = execFileSync(process.env.ComSpec || 'cmd.exe', [
    '/d', '/u', '/s', '/c', `"call "%${variable}%" >nul && set"`,
  ], {
    encoding: 'utf16le',
    windowsHide: true,
    windowsVerbatimArguments: true,
    env: { ...process.env, [variable]: vcvars },
  });
  for (const line of output.split(/\r?\n/)) {
    const separator = line.indexOf('=');
    if (separator <= 0) continue; // Ignore cmd's private drive variables (=C:=...).
    const name = line.slice(0, separator);
    if (name.toUpperCase() !== variable) {
      process.env[name] = line.slice(separator + 1);
    }
  }
}

if (process.argv[1] && pathToFileURL(resolve(process.argv[1])).href === import.meta.url) {
  try {
    if (['dev', 'build'].includes(process.argv[2])) initializeMsvc();
    if (process.argv[2] === 'build') {
      // Only this CLI process and its descendants. The installed host also
      // constructs its own engine environment on every launch.
      for (const name of ['SPECTRUM_ENGINE_EXE', 'SPECTRUMAGENT_DEV_PYTHON',
        'SPECTRUMAGENT_OPEN_ACCESS', 'SPECTRUM_ACCEPTANCE_PROBE']) {
        delete process.env[name];
      }
      process.env.CARGO_PROFILE_RELEASE_DEBUG_ASSERTIONS = 'false';
    }
    const cli = join(require.resolve('@tauri-apps/cli/package.json'), '..', 'tauri.js');
    require(cli);
  } catch (error) {
    console.error(`[tauri] ${error.message}`);
    process.exitCode = 1;
  }
}
