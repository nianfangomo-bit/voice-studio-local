"""Build a source-only release using an explicit privacy allowlist."""
from pathlib import Path
import hashlib
import json
import zipfile

root = Path(__file__).resolve().parent
version = (root / 'VERSION').read_text(encoding='utf-8').strip()
assert json.loads((root/'app/package.json').read_text(encoding='utf-8'))['version'] == version, '版本号不一致'
out = root.parent / 'voice-studio-release-artifacts'
out.mkdir(exist_ok=True)
top = {'README.md', 'LICENSE', 'THIRD_PARTY_NOTICES.md', 'CHANGELOG.md',
       '.gitignore', 'tested-environment.json', 'build-release.py', 'VERSION',
       'run-tests.ps1', 'run-tests.cmd'}
app_files = {'environment_selection.py', 'tests/test_environment_selection.py', 'HardwareAdvisor.cs', 'HardwareAdvisor.exe', 'hardware_advisor.py', 'tests/test_hardware_advisor.py', 'runtime_guard.py', 'tests/test_runtime_guard.py', 'studio.py', 'server.py', 'launcher.py', 'training.py', 'training_probe.py', 'training_worker.py',
             'inference_worker.py', 'indextts_engine.py', 'engine_entry.py', 'worker_lease.py', '启动.cmd', 'build.cjs', 'package.json',
             'ui/app.jsx', 'ui/Training.jsx', 'ui/HardwareAdvice.jsx', 'ui/voice-selection.mjs', 'static/index.html',
             'static/style.css', 'static/app.js', 'tests/test_studio.py',
             'tests/voice-selection.test.mjs', 'legacy/voice_tool/main.py'}
app_files.update({'preparation.py','preparation_worker.py','build_portable.py',
                  'tests/test_preparation.py','tests/test_preparation_api.py'})
app_files.update({'offline_check.py','环境检查.cmd','Start.cmd','OFFLINE-README.md',
                  'OFFLINE-THIRD-PARTY.md','package_offline.py','split_offline.py','prepare_offline_assets.py',
                  'OfflineSetup.cs','publish_offline_release.py','DownloadOffline.ps1'})
app_files.update({'bootstrap.ps1','diagnostics.py','environment_probe.py',
                  'migrate_data.py','MigrateData.cmd'})
# 源码交付保留维护回归测试；这些文件不进入运行时 APP_FILES 安装清单。
app_files.update({'tests/test_maintenance_security.py', 'tests/test_launcher.py',
                  'tests/test_release_validation.py', 'tests/test_startup_safety.py', 'tests/test_font_policy.py',
                  'tests/test_data_migration.py', 'tests/test_launcher_entry.py',
                  'tests/test_queue_backoff.py', 'tests/test_recovery.py', 'tests/test_recovery_data.py',
                  'tests/test_restart_orphan.py', 'tests/test_training_preflight.py',
                  'tests/test_worker_identity_recovery.py', 'tests/test_worker_lifecycle.py',
                  'tests/test_indextts_engine.py'})
files = [root / p for p in sorted(top)] + [root / 'app' / p for p in sorted(app_files)]
files += sorted((root / 'docs').glob('*.md')) + sorted((root / 'licenses').glob('*.txt'))
files.append(root/'docs/maintenance-inventory.json')
files.append(root/'docs/font-policy-check.json')
files.append(root/'docs/offline-rc102-acceptance.json')
files.append(root/'docs/cover.png')
files += sorted((root/'packaging').glob('*.py')) + sorted((root/'packaging').glob('*.sh'))
files += sorted((root/'.github/workflows').glob('*.yml'))
files += [p for p in sorted((root/'app/third-party-sources').glob('*')) if p.is_file()]
manifest = []
for p in files:
    data = p.read_bytes()
    manifest.append({'path': p.relative_to(root).as_posix(), 'bytes': len(data),
                     'sha256': hashlib.sha256(data).hexdigest()})
dest = out / ('voice-studio-local-v' + version + '-source.zip')
if dest.exists():
    raise RuntimeError('版本文件已存在，请增加版本号，不能覆盖既有发行资产。')
with zipfile.ZipFile(dest, 'w', zipfile.ZIP_DEFLATED) as z:
    for p in files:
        z.write(p, p.relative_to(root).as_posix())
    z.writestr('MANIFEST.json', json.dumps(manifest, ensure_ascii=False, indent=2))
with zipfile.ZipFile(dest) as z:
    assert z.testzip() is None
digest = hashlib.sha256(dest.read_bytes()).hexdigest()
(out / (dest.name + '.sha256')).write_text(f'{digest}  {dest.name}\n', encoding='utf-8')
print(json.dumps({'zip': str(dest), 'files': len(files)+1, 'bytes': dest.stat().st_size,
                  'sha256': digest}, ensure_ascii=False))
