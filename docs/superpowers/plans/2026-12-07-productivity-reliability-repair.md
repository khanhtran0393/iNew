# iNew Productivity and Reliability Repair Implementation Plan

> **For agentic workers:** Use subagent-driven-development for independent owned-file tasks, then independent review and empirical integration checks.

**Goal:** Implement all eleven recommendations R1–R11 from the audited app, including the reproduced failures, and verify the actual resulting behavior.

**Architecture:** Preserve FastAPI/SQLAlchemy and the current app. Keep narration separate from editorial content, centralize validation and job visibility, optimize media availability, preserve existing provider choices and checkpoint recovery. Maintain byte-for-byte mirrors under source/app.

**Tech Stack:** Existing Python, FastAPI, SQLite, FFmpeg, Jinja and browser JavaScript; no new runtime dependency unless essential.

**Spec:** C:/Users/Khanh/AppData/Local/Temp/inew-audit-20261207/INEW_AUDIT_REPORT.md and recommendations.json. User approved the complete scope with “sửa tất cả giúp tôi”.

## Global Constraints

- Preserve pre-existing modified/untracked work. Never reset, clean or bulk-revert the workspace.
- Source backup and read-only SQLite snapshot: .task-backups/productivity-repair-20261207.
- Ruling: work in the current deployment checkout with bounded backups, because HEAD excludes substantial current working app code; a fresh checkout would omit the app being repaired. QA writes use isolated data and ephemeral ports.
- Do not create fake provider responses, media or successful test evidence. Use original app code, real input/media and real services. Record provider refusals/outages accurately.
- Preserve saved voice/model/provider choices. Do not switch providers merely to obtain a passing result. Existing documented fallback behavior may remain explicit.
- No public publication, third-party messages, credential changes, or destructive primary-data cleanup as part of QA.
- Mirror every changed/new app file to source/app after an owned task is stable.
- No commits until the combined changes have been reviewed; do not stage unrelated user changes.

## Review Focus

- Approved content cannot be changed by failed generation; manual changes invalidate stale approvals and competing saves report conflicts.
- Nonzero trim start/end must affect all streams/layers/subtitles and be independently checked in the generated file.
- Failed or empty AI results must not become success; finite retry respects provider terminal failures and preserves outputs.
- Missing/deleted assets and legacy data remain visible as accurate history; restore never overwrites primary data.
- Cancel/shutdown/restart must not orphan work or reset live jobs owned by another process; publication retains duplicate guards.

## Task ownership / interfaces

| Task | Produces | Consumes / overlap ruling |
|---|---|---|
| 1 Editorial integrity and efficient navigation (R1/R7) | narration drafts, revision validation, autosave, remembered feed | Own posts.py, editorial_workflow.py, one_click_video.py, one_click.py, post_detail/feed templates and new editor JS; root coordinates publication template afterward |
| 2 Correct rendering (R11/R10 probe) | trim-aware real render with expected duration | Own video_editor_service.py and proc.py; root owns api_routes.py integration |
| 3 Recoverable backups and consistency (R4/R5) | full backup/restore-validation, read-only integrity report | Own backup_service.py, new data_integrity.py, system_routes.py/settings template; no automatic destructive primary repair |
| 4 Media performance and resource handling (R2/R10) | fast file resolution, metadata/catalog pagination, consolidated counts | Root owns config.py, videos.py, new media_catalog.py and dashboard.py; model changes coordinated with task 1 |
| 5 Truthful readiness and AI/TTS errors (R3) | preflight checks, verified nonempty AI outputs, real TTS diagnosis/remediation | Root owns api_routes.py, ai_copilot/llm provider contracts, readiness.py; no provider-policy bypass |
| 6 Durable task visibility/lifecycle and publishing review (R6/R8) | jobs list/cancel/resume, heartbeat/ownership, explicit target review | Root initially owns tasks.py/main.py/new jobs route+template; delegated after tasks 1–3 free slots; no cross-owner edits |
| 7 Empirical QA entrypoint and integration (R9) | safe real-system checker, per-stage logs/output hashes and final report | Never run unsafe old verification runner against primary DB; no mocked suite claimed as full system evidence |

Each task follows this sequence:

- [x] Revalidate the current failure/contract and retain the original evidence.
- [x] Implement the owned changes and necessary meaningful regression check.
- [x] Run the original app against real snapshot input and inspect logs/files.
- [x] Mirror owned files, self-review and report exact changed paths plus limitations.
- [x] Independent review; fix findings and re-run affected checks.

## Completion gates

- [x] R1: failed/successful one-click never overwrites editorial content; draft application is explicit; approvals/revision conflicts/autosave recovery verified.
- [x] R2: same real media dataset filtered correctly with median HTTP under one second; external file removal is reconciled.
- [x] R3: readiness detects local prerequisites; empty scenes return actionable failure; saved-voice TTS works or a concrete external limitation is demonstrated with correct app handling.
- [x] R4: orphan references/history are accurately reported and safe migration preserves audit history; no new orphan references on app deletion paths.
- [x] R5: full backup restore into a separate directory proves DB integrity, asset hashes and decryptability without exposing secrets.
- [x] R6: jobs remain discoverable after closing pages, cancellation and restart are consistent, ownership is checked before recovery.
- [x] R7: feed context/next article and editor saving are verifiable, no unsaved content loss on reload.
- [x] R8: targets are explicitly selected; review includes exact video/caption/channel, and only provider-confirmed statuses imply publication.
- [x] R9: safe checker reports passed/failed/blocked/not-run with actual output, never a broad synthetic success.
- [x] R10: FFprobe no longer blocks async request processing; bounded resource/provider concurrency and dashboard query behavior verified as applicable.
- [x] R11: output duration matches 0–8s and a nonzero-start interval within 0.2s, with audio and valid layout.
- [x] Full app/source mirror, import/syntax checks, independent review, actual live restart and smoke, packaged verification where available.

## Progress / rulings

- Baseline evidence reviewed. Current working tree contains additional existing edits since the audit; all work is incremental against the current files.
- Initial goal turn revalidated the failures and captured 340 source files plus primary SQLite into a local rollback snapshot.
- Ruling: user approval covers implementation of the report; no extra design/plan confirmation is required.
- External publication remains a separate external-state verification gate; never fabricate success for unavailable credentials or provider content refusal.
- R1/R7 implemented: 29 original snapshot checks and 8 Chrome behavior checks, including simultaneous revisions [200,409], autosave recovery and next-page feed context. Independent review found no additional proven blocker in these paths.
- R2 implemented: actual 51 local media correctly classified; HTTP median 30–39ms versus audited 6293ms. Independent two-process first refresh reproduced and then verified atomic DDL/upsert repair; externally removed copy reconciles.
- R3 implemented: original failed 4400-character narration now succeeds with unchanged saved NamMinh voice, 225.696s audio/104 SRT cues (119.69s wall; finite retries). Original script yields 13 exact-narration scenes in 63.02s; verified repeat 0.09s. Local prerequisites and truthful 422/502 contracts added.
- R4 implemented on real snapshot: original 11 missing-parent references preserved, two explicitly unknown inactive archival parents added, FK=0. Original child/content/audit rows unchanged; 12 actual invalid SQLite mutations rejected. The current primary DB was checked read-only after the live restart: integrity_check=ok and foreign_key_check returned no rows.
- R5 implemented: full original DB/media/config/key backup restores separately with hashes/counts/decryptability verified; encrypted jobs registry backup and restore retains 50 rows and detaches old process ownership safely.
- R6 integrated with durable process identity, leases, managed cleanup and unified page. Real lifecycle tests cover active different-process protection, cancellation (including real VieNeu inference), crash recovery, persisted history, HTTP render and package availability.
- R8 implemented explicit target review and saved groups. 18 snapshot + 6 Chrome checks. Independent reviewer found stale selection/config race; immutable dispatch-intent fix added and original endpoint race regression passes 9 checks with no external send. Final independent review found no remaining proven blocker.
- R9 safe CLI/UI runner replaces primary-database unittest/cleanup runner: selected actual routes and media checks run in disposable snapshot, 18 passed/0 failed/0 blocked/8 explicitly not-run. Provider/render/backup/publication evidence remains separate rather than an invented whole-app pass.
- R10: dashboard aggregates independently match DB; FFprobe and TTS postprocessing off event loop; two-slot render/image/text/TTS gates. Readiness diagnostic exempted from render queue; real contention check completes in 0.071s while two actual renders run.
- R11 actual services and HTTP now produce exact 8s/4s intervals; source audio correlation >0.99997, long title fit inspected, 65-layer fractional wrapper output 4.109s. HTTP output library save and Range206 passed; async health median 2–3ms during export. Render time budget scales with duration with finite 3600s cap.
- Final current-state audit: 103 Python files per app tree parse with zero AST errors; all 103 app files have byte-identical source/app mirrors. Independent read-only review confirms all R1–R11 evidence and current primary DB integrity. Live `/health/ready` and `/health/info` return HTTP 200. Installer build runtime smoke verifies upgrade exit 0, readiness ready, and all eight representative screens return HTTP 200; primary DB hash is unchanged by that isolated smoke.
- Full legacy pytest suite was also executed: 406 passed, 21 skipped, 38 failed, 89 setup errors. This is not counted as a clean suite pass. Focused inspection shows stale harness assumptions in several groups: subprocess tests run with `lifespan='off'` but poll a readiness endpoint that correctly remains 503 until lifespan startup; old voice tests use invalid byte strings and patch only duration despite current real-audio validation; the flow-cookie test calls an admin-only endpoint without logging in; and older one-click tests share the durable job registry instead of isolating it. The clean-room tests also scan generated dependency caches and PyInstaller build output: a rerun with `PYTHONDONTWRITEBYTECODE=1` still found 443 existing `.pyc` files in the current workspace. The broad suite remains red pending a separate test-harness modernization; the audited R1–R11 behavior is covered by dedicated real-input, isolated-snapshot and packaged checks listed above.
- Real provider limitation was preserved honestly: the first image-provider request returned a content-policy refusal. The app retained the approved article and narration; the source-photo recovery path then completed a 13-image H.264/AAC video (225.7s), served byte ranges correctly, and created no publication log.
