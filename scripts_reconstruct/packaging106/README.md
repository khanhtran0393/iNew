# iNew 1.0.6 integration packaging

This builder packages a deliberately selected runtime. It does not rebuild the original Nuitka native application, change licensing, launch services, run installers, import production application configuration, download models, or copy developer/user caches. Existing root `iNew.spec`, `iNewLauncher.cs`, and application files are not edited by this workflow.

`preflight` is read-only unless `--write-evidence` is explicitly supplied. No runtime choice defaults to `unresolved` and exits 2. The evidence JSON is a technical input manifest, not a user confirmation workflow. Source changes invalidate previous evidence. Build output must be a new directory under `output/integration-1.0.6`; the builder does not erase old outputs.

From `D:\iNew`, after the source identity module is finalized:

```powershell
# Inspect only; unresolved mode intentionally exits 2.
& '.\.venv\Scripts\python.exe' -B 'scripts_reconstruct\build_integrated_106.py' preflight

# Record root's explicit reconstructed-runtime decision and exact source/baseline provenance.
& '.\.venv\Scripts\python.exe' -B 'scripts_reconstruct\build_integrated_106.py' preflight --runtime-mode reconstructed --write-evidence 'output\integration-1.0.6\runtime-source-evidence.json'

# Build package + installer only after runtime choice. Does not run either executable.
& '.\.venv\Scripts\python.exe' -B 'scripts_reconstruct\build_integrated_106.py' build --evidence 'output\integration-1.0.6\runtime-source-evidence.json' --output 'output\integration-1.0.6\build-source-20261206'

# Execute the real new backend's read-only diagnostic once a build exists.
& '.\output\integration-1.0.6\build-source-20261206\dist\iNew\iNewRuntime.exe' --diagnose
```

For an original-preserving sidecar route, first prepare a clean runtime directory in a separately authorized task. The folder must contain the exact original executable bytes plus an implemented sidecar entrypoint. Record it with `preflight --runtime-mode original-sidecar --prepared-runtime <directory> --runtime-entrypoint <relative-sidecar.exe> --original-relative-exe <relative-original.exe> --write-evidence <new-json>`. The builder checks hashes, private files, links, and entrypoint collisions; it does not invent or implement the sidecar integration. The sidecar must expose the same build identity on `/health/info`. Packaging an unchanged original alone does not integrate reconstructed Python fixes.

The reconstructed path copies a clean source snapshot, freezes `app/packaged_entry.py` with PyInstaller as `iNewRuntime.exe`, and generates a sibling C# launcher from the current audited source. The generated launcher checks `build_id` before reusing port 8000. A different/unverified process gets a clear close-old-version message; it is never killed or restarted. It writes new launcher logs to `%LOCALAPPDATA%/iNew/logs` so Program Files installations do not require write permission. Existing logs are not removed. The shared application entrypoint owns `--diagnose` and isolated serve options; packaging does not replace or duplicate that contract. Full server/isolated health QA is a separate authorized step after building. Build subprocesses use a cache within their own work directory and offline model settings.

Both PE versions and setup are 1.0.6.0/1.0.6; `app.version.BUILD_ID` supplies the integrated identity. Package manifests retain source hashes, original baseline hash, dependency metadata, actual package hashes and explicit limitations. A complete `source-exclusions.json` records skipped source paths/directories; non-cache Python/native-code exclusions block the build. User databases, .env, install secrets, user-root sessions, licensing state, developer venvs and linked/global caches are excluded. Legitimate vendor `data`/`sessions` code and resources remain included. Existing install data is never deleted by this installer template.

VieNeu scope: the restored CPU v3 Turbo path has separate real source-level audio evidence; other native modes remain unverified. Packaging explicitly includes its pinned upstream license/manifest/assets and native soundfile/kaldi/soxr/tokenizers dependencies. The `models/MODEL-MANIFEST.json` contract must declare all 22 public fp32/int8/clone/codec weight files, immutable revisions, SHA256/bytes, model cards, full licenses and notices. Only these individually staged public files are accepted; private/cache/reparse and undeclared files block preflight. The collected package is checked again against the manifest. No developer cache is copied. External AI providers and other model variants need their own configuration/validation. A successful package, diagnostic, or isolated health test is not original native functional parity or proof of frozen audio inference. The original decompiled installer language/code stubs are not reused.

Read-only guard verification:

```powershell
& '.\.venv\Scripts\python.exe' -B 'scripts_reconstruct\packaging106\test_guards.py'
```
