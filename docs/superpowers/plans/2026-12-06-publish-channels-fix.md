# Publishing Channels Repair Plan

**Goal:** Repair all six channel integrations and their configuration, truthful status, automatic upload paths, and real manual download flow.
**Architecture:** Keep existing FastAPI/SQLAlchemy application. One platform registry drives settings/cards/API. Existing encrypted credentials hold raw access tokens or provider JSON; no secrets returned. Six API upload paths distinguish confirmed success, processing, manual requirements and failures. Real ZIP download uses actual stored generated video. Preserve existing account and unrelated changes.
**Authorization:** User requested fix all after the concrete six-platform audit. Proceed autonomously; no public test publication authorized.

## Steps
- [x] Reproduce UI/config validation failures with real HTTP and SQLite backup.
- [x] Add registry, six choices, accurate labels/help, edit configuration and safe server validation.
- [x] Implement documented API uploads for six platforms and truthful asynchronous outcomes.
- [x] Add authenticated real video/caption/instructions ZIP, correct Douyin URL, and post UI results.
- [x] Correct automatic worker handling for manual/pending outcomes and later configuration changes.
- [x] Verify real HTTP/browser, private DB integrity, source mirrors, full suite and independent review.
- [x] Verify current live app version and report any account authorization needed for external verification.

## Checks and constraints
- A configured/active channel is not a verified external connection.
- No network publication tests, fabricated video or mocked API success.
- No secrets, absolute media paths, raw provider responses, cookies or token fingerprints exposed.
- Only valid platform IDs, trimmed nonblank names, required IDs by provider, safe Origin, rollback friendly errors.
- Credentials remain encrypted; blank update retains token, explicit clear supported.
- Keep source/app mirrored and leave unrelated Voice work untouched.
- Full external publication validation requires authorized real platform credentials and a concrete test post. Do not claim this gate passed without evidence.

## Rulings
- Work in the current heavily modified deployment tree with bounded backups, so prior fixes and user changes remain present; no reset or new clean worktree.
- User authorization to fix all overrides extra approval loops in planning skills. Existing architecture and appearance retained.

## Ledger
- Initial audit confirmed three fixed dropdown options, six backend branches, four manual placeholders, and manual-as-completed worker bug.

- Final independent review found and fixed: nonterminal status errors releasing duplicate guards, approval revocation during Zalo continuation, lock-order duplicate race, discarded TikTok caption, and premature YouTube success. All have fresh RED/GREEN evidence.
- External upload remains unverified: four existing channels have zero stored access tokens. No external post sent.
- One pre-existing news status-contract test reproduced with original posts.py overlay: HTML authorization denies mutation through 303/login whereas test expects403.
- Final source freeze, source mirrors synchronized; final full suite running and final live restart requested.

- Completion audit: 28HTTP/12Chromium/29backend/13worker pass; final fullsuite472passed1pre-existing news-status failure105subtests; live200/newroutes4of4/anonymous401/mirrors0mismatch/channelconfigunchanged. Externalpublishnotverifiedandclearlydisclosed, no publication requested or attempted.
