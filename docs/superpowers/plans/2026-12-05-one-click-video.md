# One-click video implementation plan

**Goal:** Implement the user's approved flow using the current FastAPI application and retain only iNew.exe as the user-facing launcher.

**Architecture:** Persist each run and its real stage outputs, prepare assets in a background task, then let the actual Fabric Studio apply its saved design and export layers through the existing verified FFmpeg render endpoint. Use the saved Voice Studio voice and image engine/model; fail at the actual stage without substituting unrelated assets.

**Spec:** User instructions in this chat, including the original ordered flow and December 5 launcher consolidation request.

**Constraints:** Preserve existing edits and data. No fake providers, manufactured success, silent provider/voice substitution, or automatic publishing. Keep FFmpeg/runtime helper executables. Use the working bundled Python 3.13 runtime. Do not commit unrelated changes.

## Tasks
- [ ] Regression tests: SRT scene alignment, preserved Studio design, persisted failed-stage outputs, preference validation, launcher.
- [ ] One-click service and authenticated run/status/render endpoints: new script, narration/TTS, scenes/prompts, all images, SRT timeline; persist every stage output and precise failure.
- [ ] Restore integrated-script controls and saved preferences in Copilot; start/poll the actual run and open Studio; apply generated assets without overwriting saved layout; export and show real outputs.
- [ ] Build iNew.exe source launcher; smoke actual startup; remove explicitly obsolete launch executables/batch files after verification.
- [ ] Focused tests, project suite, actual configured-provider run, independent review and evidence report.

## Review focus
Reload during/after a run must preserve outputs; missing AI/voice/image configuration must stop the correct stage; retries must not silently replace images or voice; subtitles must determine scene boundaries; exported video must have verified audio/video and preserve Studio settings.

## Decisions
Work in the requested existing installation because it contains the user's current uncommitted application state; preserve an initial patch backup. The user has already approved implementation, so no further design approval is needed. Separate unit/real FFmpeg verification from live provider success. A successful local test does not prove an unavailable external provider works.
