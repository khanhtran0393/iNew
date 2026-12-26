const assert = require('assert');
const path = require('path');
const {chromium} = require('C:/Users/Khanh/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright');
(async () => {
    const base = process.env.INEW_QA_URL, out = process.env.INEW_QA_OUT;
    const browser = await chromium.launch({executablePath: 'C:/Program Files/Google/Chrome/Application/chrome.exe', headless: true});
    const context = await browser.newContext({viewport: {width: 1440, height: 1000}});
    await context.addCookies([{name: 'inew_session', value: process.env.INEW_QA_TOKEN, url: base}]);
    const page = await context.newPage(), errors = [], sends = [];
    page.on('pageerror', error => errors.push(error.message));
    page.on('request', request => { if (new URL(request.url()).pathname === '/api/publish-video' && request.method() === 'POST') sends.push(request.url()); });
    const emit = check => console.log(JSON.stringify({check, passed: true}));
    try {
        await page.goto(base + `/posts/${process.env.INEW_QA_POST}?video_id=${process.env.INEW_QA_VIDEO}`, {waitUntil: 'domcontentloaded'});
        assert.equal(await page.locator('input[name="publish_target_cb"]:checked').count(), 0);
        emit('browser_no_default_publication_targets');
        await page.locator('#btn-publish-channels').click();
        await page.waitForFunction(() => document.getElementById('publish-review-status').textContent.includes('Chưa chọn đích đăng'));
        assert.equal(await page.locator('#publication-review-dialog').count(), 0);
        emit('browser_requires_explicit_target_selection');
        await page.locator(`#publish-target-group option[value="${process.env.INEW_QA_GROUP}"]`).waitFor({state: 'attached'});
        await page.locator('#publish-target-group').selectOption(process.env.INEW_QA_GROUP);
        assert.equal(await page.locator('input[name="publish_target_cb"]:checked').count(), 0);
        await page.locator('#publish-apply-group').click();
        assert.equal(await page.locator('input[name="publish_target_cb"]:checked').count(), 1);
        assert(await page.locator(`input[name="publish_target_cb"][value="${process.env.INEW_QA_TARGET}"]`).isChecked());
        emit('browser_saved_group_applied_only_by_explicit_action');
        await page.locator('#btn-publish-channels').click();
        const dialog = page.locator('#publication-review-dialog'); await dialog.waitFor();
        const content = await dialog.innerText();
        assert(content.includes('Video trong Kho #' + process.env.INEW_QA_VIDEO));
        assert(content.includes(process.env.INEW_QA_GROUP));
        assert(content.includes('Quyền xem:') && content.includes('Nội dung gửi') && content.includes('chưa đăng lên nền tảng'));
        assert(await page.locator('#publication-review-submit').isDisabled());
        const videoSrc = await dialog.locator('video').getAttribute('src'); assert(videoSrc.startsWith('/media/download?path='));
        emit('browser_review_exact_library_video_caption_channels_privacy');
        await page.screenshot({path: path.join(out, 'publication-review.png'), fullPage: true});
        await page.locator('#publication-review-confirm').check();
        assert(await page.locator('#publication-review-submit').isEnabled());
        // Deliberately close rather than sending to a real provider.
        await page.locator('#publication-review-cancel').click();
        assert.deepEqual(sends, []); assert.deepEqual(errors, []);
        emit('browser_final_confirmation_gate_and_cancel_without_send');
        await page.reload({waitUntil: 'domcontentloaded'});
        assert.equal(await page.locator('input[name="publish_target_cb"]:checked').count(), 0);
        emit('browser_saved_group_does_not_autoselect_after_reload');
    } finally { await browser.close(); }
})().catch(error => { console.error(error.stack); process.exit(1); });
