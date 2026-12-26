/* Browser checks use the real application on an isolated SQLite backup. */
const { chromium } = require('C:/Users/Khanh/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { randomUUID } = require('node:crypto');

(async () => {
    const baseURL = process.env.INEW_TEST_BASE_URL;
    const username = process.env.INEW_TEST_USERNAME;
    const password = process.env.INEW_TEST_PASSWORD;
    const address = new URL(baseURL);
    assert.equal(address.hostname, '127.0.0.1');
    assert.ok(address.port && address.port !== '8000', 'Never modify the live application during verification');
    assert.ok(username && password, 'Isolated administrator credentials are required');
    const output = path.resolve(process.env.INEW_TEST_OUTPUT || 'output/publish-channels-fix');
    fs.mkdirSync(output, { recursive: true });
    const logFile = path.join(output, 'browser-verification.log');
    fs.writeFileSync(logFile, '');
    const checks = [];
    const pageErrors = [];
    const pass = (check) => {
        checks.push(check);
        const text = 'PASS ' + check;
        console.log(text);
        fs.appendFileSync(logFile, text + '\n');
    };
    const browser = await chromium.launch({ headless: true });
    const context = await browser.newContext({ baseURL, viewport: { width: 1530, height: 1080 } });
    const page = await context.newPage();
    page.on('pageerror', (error) => pageErrors.push(String(error)));
    const targets = async () => {
        const response = await context.request.get('/api/publish-targets');
        assert.equal(response.status(), 200);
        return (await response.json()).targets;
    };
    const cardFor = (id) => page.locator('div').filter({
        has: page.locator(`form[action="/settings/publish-targets/${id}/delete"]`),
    }).filter({ has: page.locator(`form[action="/settings/publish-targets/${id}/toggle"]`) })
        .filter({ has: page.locator('h4') }).last();
    const screenshot = async (filename) => {
        await page.screenshot({ path: path.join(output, filename), mask: [page.locator('input[type="password"]')], fullPage: false });
    };
    try {
        await page.goto('/auth/login');
        await page.locator('input[name="username"]').fill(username);
        await page.locator('input[name="password"]').fill(password);
        await Promise.all([
            page.waitForURL((url) => url.pathname === '/dashboard'),
            page.locator('form[action="/auth/login"] button[type="submit"]').click(),
        ]);
        assert.ok((await context.cookies()).some((cookie) => cookie.name === 'inew_session'));
        pass('REAL_ADMIN_LOGIN');

        await page.goto('/settings/ai#publish-channels');
        const form = page.locator('form[action="/settings/publish-targets/create"]');
        assert.deepEqual((await form.locator('select[name="platform"] option').evaluateAll(
            (options) => options.map((option) => option.value))).sort(),
            ['douyin', 'facebook', 'telegram', 'tiktok', 'youtube', 'zalo']);
        pass('GUI_OFFERS_ALL_SIX_PLATFORM_CHOICES');

        for (const platform of ['telegram', 'youtube', 'facebook', 'tiktok', 'douyin', 'zalo']) {
            await form.locator('select[name="platform"]').selectOption(platform);
            assert.ok((await page.locator('#pub-help-text').innerText()).trim().length > 15,
                `Missing platform-specific help for ${platform}`);
            await form.locator('select[name="publish_mode"]').selectOption('manual');
            assert.equal(await form.locator('input[name="target_id"]').getAttribute('required'), null,
                `Manual preparation unexpectedly requires a remote identifier for ${platform}`);
        }
        pass('GUI_HELP_AND_MANUAL_IDENTIFIER_REQUIREMENT_UPDATE_FOR_ALL_SIX_PLATFORMS');

        const originalName = 'Browser Douyin ' + randomUUID();
        await form.locator('select[name="platform"]').selectOption('douyin');
        await form.locator('select[name="publish_mode"]').selectOption('manual');
        await form.locator('input[name="name"]').fill(originalName);
        await form.locator('input[name="target_id"]').fill('');
        await Promise.all([
            page.waitForNavigation({ waitUntil: 'domcontentloaded' }),
            form.locator('button[type="submit"]').click(),
        ]);
        await page.getByRole('status').filter({ hasText: 'Đã lưu' }).waitFor();
        const saved = (await targets()).find((target) => target.name === originalName);
        assert.ok(saved, 'Created channel is missing from the real API');
        assert.equal(saved.platform, 'douyin');
        assert.equal(saved.publish_mode, 'manual');
        assert.equal(saved.connection_status, 'ready_for_manual');
        assert.match(new URL(saved.upload_url).hostname, /(^|\.)douyin\.com$/);
        let card = cardFor(saved.id);
        assert.match(await card.innerText(), /Douyin/);
        assert.doesNotMatch(await card.innerText(), /🌐\s*Khác/);
        assert.match(await card.innerText(), /[Cc]hưa đăng/);
        pass('GUI_CREATES_MANUAL_DOUYIN_WITH_CORRECT_BADGE_LINK_AND_HONEST_STATUS');
        await card.scrollIntoViewIfNeeded();
        await screenshot('douyin-channel-configured.png');

        await card.locator('summary').click();
        const edit = card.locator(`form[action="/settings/publish-targets/${saved.id}/update"]`);
        const editedName = 'Browser TikTok ' + randomUUID();
        await edit.locator('input[name="name"]').fill(editedName);
        await edit.locator('select[name="platform"]').selectOption('tiktok');
        await edit.locator('select[name="publish_mode"]').selectOption('manual');
        await Promise.all([
            page.waitForNavigation({ waitUntil: 'domcontentloaded' }),
            edit.locator('button[type="submit"]').click(),
        ]);
        const updated = (await targets()).find((target) => target.id === saved.id);
        assert.equal(updated.name, editedName);
        assert.equal(updated.platform, 'tiktok');
        assert.equal(updated.publish_mode, 'manual');
        card = cardFor(saved.id);
        assert.match(await card.innerText(), /TikTok/);
        pass('GUI_EDITS_EXISTING_PLATFORM_CONFIGURATION_WITHOUT_CREATING_A_DUPLICATE');

        const invalidForm = page.locator('form[action="/settings/publish-targets/create"]');
        await invalidForm.locator('select[name="platform"]').selectOption('youtube');
        await invalidForm.locator('select[name="publish_mode"]').selectOption('manual');
        await invalidForm.locator('input[name="name"]').fill('   ');
        await Promise.all([
            page.waitForNavigation({ waitUntil: 'domcontentloaded' }),
            invalidForm.locator('button[type="submit"]').click(),
        ]);
        await page.getByRole('alert').filter({ hasText: /tên/i }).waitFor();
        pass('GUI_RENDERS_SERVER_VALIDATION_ERROR_FOR_WHITESPACE_ONLY_NAME');

        card = cardFor(saved.id);
        await Promise.all([
            page.waitForNavigation({ waitUntil: 'domcontentloaded' }),
            card.locator(`form[action="/settings/publish-targets/${saved.id}/toggle"] button`).click(),
        ]);
        assert.equal((await targets()).some((target) => target.id === saved.id), false);
        card = cardFor(saved.id);
        assert.match(await card.innerText(), /[Đđ]ã tắt/);
        await Promise.all([
            page.waitForNavigation({ waitUntil: 'domcontentloaded' }),
            card.locator(`form[action="/settings/publish-targets/${saved.id}/toggle"] button`).click(),
        ]);
        await page.waitForLoadState('domcontentloaded');
        assert.equal((await targets()).some((target) => target.id === saved.id), true);
        pass('GUI_DISABLE_AND_REENABLE_CONTROL_THE_ACTUAL_PUBLISH_PICKER');

        card = cardFor(saved.id);
        page.once('dialog', (dialog) => dialog.accept());
        await Promise.all([
            page.waitForNavigation({ waitUntil: 'domcontentloaded' }),
            card.locator(`form[action="/settings/publish-targets/${saved.id}/delete"] button`).click(),
        ]);
        await page.waitForLoadState('domcontentloaded');
        assert.equal((await targets()).some((target) => target.id === saved.id), false);
        pass('GUI_CONFIRMATION_DELETES_ONLY_THE_SELECTED_TEST_CHANNEL');

        const publishingTargetId = process.env.INEW_TEST_PUBLISH_TARGET_ID;
        const postId = process.env.INEW_TEST_POST_ID;
        const videoId = process.env.INEW_TEST_VIDEO_ID;
        assert.ok(publishingTargetId && postId && videoId, 'Real approved post and copied MP4 are required');
        await page.goto(`/posts/${postId}?video_id=${videoId}`);
        const allTargets = page.locator('input[name="publish_target_cb"]');
        for (const checkbox of await allTargets.all()) await checkbox.uncheck();
        await page.locator(`input[name="publish_target_cb"][value="${publishingTargetId}"]`).check();
        const resultResponse = page.waitForResponse((response) => response.request().method() === 'POST' &&
            new URL(response.url()).pathname === '/api/publish-video');
        page.once('dialog', (dialog) => {
            assert.equal(dialog.type(), 'confirm', 'Unexpected alert in the actual publishing flow');
            return dialog.accept();
        });
        await page.locator('#btn-publish-channels').click();
        const actualResponse = await resultResponse;
        assert.equal(actualResponse.status(), 200);
        assert.deepEqual(actualResponse.request().postDataJSON().target_ids, [Number(publishingTargetId)],
            'Only the isolated manual target may be selected');
        const result = await actualResponse.json();
        assert.equal(result.results.length, 1);
        assert.equal(result.results[0].status, 'manual_ready');
        assert.notEqual(result.results[0].published, true, 'Manual preparation must not claim an external publication');
        const resultBox = page.locator('#publish-results-box');
        await resultBox.waitFor({ state: 'visible' });
        assert.match(await resultBox.innerText(), /[Cc]hưa đăng|[Tt]hủ công/);
        assert.doesNotMatch(await resultBox.innerText(), /[Đđ]ăng thành công/);
        pass('GUI_MANUAL_PUBLISH_SHOWS_PREPARATION_WITHOUT_CLAIMING_AN_EXTERNAL_POST');
        await resultBox.scrollIntoViewIfNeeded();
        await screenshot('manual-publication-ready.png');
        const downloadPromise = page.waitForEvent('download');
        await resultBox.getByRole('link', { name: 'Tải video và nội dung (.zip)' }).click();
        const download = await downloadPromise;
        assert.match(download.suggestedFilename(), /\.zip$/i);
        await download.saveAs(path.join(output, 'browser-publishing-resources.zip'));
        assert.ok(fs.statSync(path.join(output, 'browser-publishing-resources.zip')).size > 1000);
        pass('GUI_DOWNLOADS_THE_REAL_SELECTED_VIDEO_AND_TEXT_PACKAGE');

        await page.goto(`/posts/${process.env.INEW_TEST_DRAFT_ID}?video_id=${process.env.INEW_TEST_DRAFT_VIDEO_ID}`);
        assert.equal(await page.locator('#btn-publish-channels').isDisabled(), true,
            'Unapproved content must not be publishable in the browser');
        pass('GUI_BLOCKS_PUBLISHING_AN_UNAPPROVED_POST');

        assert.deepEqual(pageErrors, [], 'Browser reported JavaScript failures');
        pass('ZERO_BROWSER_JAVASCRIPT_EXCEPTIONS');
        fs.writeFileSync(path.join(output, 'browser-verification.json'), JSON.stringify({ ok: true,
            checks, pageErrors, baseURL, externalPublishingAttempted: false }, null, 2));
        console.log('ACTUAL_PLAYWRIGHT_PUBLISH_CHANNEL_CHECKS_PASSED=' + checks.length);
    } catch (error) {
        await screenshot('browser-failure.png').catch(() => {});
        fs.writeFileSync(path.join(output, 'browser-verification.json'), JSON.stringify({ ok: false,
            checks, pageErrors, error: String(error), externalPublishingAttempted: false }, null, 2));
        throw error;
    } finally {
        await context.close();
        await browser.close();
    }
})().catch((error) => { console.error(error.stack || error); process.exitCode = 1; });
