# One-click video follow-up

Goal: Complete the seven requested corrections in the existing installation.
The user clarified that completed videos stay in the video library for approval
and manual publishing. No automatic publishing is authorized.

Architecture: Keep the existing durable six-stage service and actual Fabric
Studio. Use all saved Copilot fields, the saved narration voice, and the selected
image engine/model. Freeze run settings at start; retries may refresh voice and
image settings after the user corrects a failed prerequisite. Preserve existing
workspace edits and mirror application changes into source/app.

## Findings from actual execution

- Saved narration voice is Nam Minh; real audio and TTS SRT were produced.
- Browser opens Studio and displays real stage states without browser errors.
- Scene JSON was truncated mid-object at the 3000-token budget.
- Copilot preference writes can race; the integrated script reads the server
  before the last write completes.
- Flow's inner fallback can change providers despite strict image selection.
- Export currently hides library/database persistence failures.

## Work and verification

- [x] Save Copilot changes in order, and pass current settings to both actions.
- [x] Snapshot voice/image/design settings; keep the selected Copilot aspect.
- [x] Increase scene output budget and persist original provider responses.
- [x] Validate SRT ranges before building timelines; retain completed artifacts.
- [x] Honor strict Flow/model selection across the complete image call chain.
- [x] Keep render errors visible and record completion only after library save.
- [x] Run focused regressions and attempt full-suite and actual browser/provider checks; report external and baseline failures.

Review focus: late preference writes, settings changed during a run, malformed
SRT, truncated JSON, provider failure, reload during export, duplicate renders,
and successful video export with a failed library write. Tests must distinguish
real provider results from local function and FFmpeg checks.

## Verification status

Focused production tests: 16 passed, 4 subtests passed. Actual browser Copilot
checks persisted all five fields and sent them to integrated_script; provider
returned 3422 characters. Actual one-click run 244b402df4ac4fdaaabb6f0a7e09b890
completed script, saved Nam Minh audio/SRT and six scenes. Flow/NARWHAL image
generation encountered project login failure and HTTP 401; no output video or
end-to-end success claimed. Independent review findings fixed and rechecked.

Global pytest is not green: normal collection finds four duplicate test module
names; importlib mode stops on app/source symmetry differences in renderer,
producer, remixer and topics files outside the fully mirrored flow files.
Standalone backend restoration: 11 of 12 passed; its separate Hoai My TTS
request received no audio (external service failure).

The separate backend video-pipeline check was rerun: TTS/export returned ok,
but its expected intermediate audio file was absent. This remains a failing
backend test and is not evidence of one-click success. The check run was stopped
after confirmed Flow authentication failures, artifacts preserved, and the
latest application code restarted through iNew.exe.
