/* Actual UI/API checks; restores the original saved Copilot preferences. */
const { chromium } = require('C:/Users/Khanh/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright');
const assert = require('node:assert/strict');
const fs = require('node:fs');
(async () => {
    const browser = await chromium.launch({ headless: true });
    const context = await browser.newContext();
    const page = await context.newPage();
    let original;
    try {
        await page.goto('http://127.0.0.1:8000/login');
        await page.locator('[name=username]').fill(process.env.INEW_TEST_USERNAME || 'admin');
        await page.locator('[name=password]').fill(process.env.INEW_TEST_PASSWORD || 'admin123456');
        await Promise.all([page.waitForURL('**/dashboard'), page.locator('[type=submit]').click()]);
        original = (await (await context.request.get('http://127.0.0.1:8000/api/one-click/preferences')).json()).options;
        await page.goto('http://127.0.0.1:8000/posts/6874');
        await page.waitForFunction(() => !document.getElementById('ai-lang').disabled);
        const expected = { language: 'en', script_length: 'custom', custom_minutes: 1.25,
            headline_style: 'serious', aspect_ratio: '16:9' };
        await page.locator('#ai-lang').selectOption(expected.language);
        await page.locator('#ai-script-length').selectOption(expected.script_length);
        await page.locator('#ai-custom-minutes').fill(String(expected.custom_minutes));
        await page.locator('#ai-headline-style').selectOption(expected.headline_style);
        await page.locator('#ai-aspect-ratio').selectOption(expected.aspect_ratio);
        assert.deepEqual(await page.evaluate(() => window.savedCopilotOptions()), expected);
        await page.reload();
        await page.waitForFunction(() => !document.getElementById('ai-lang').disabled);
        assert.deepEqual(await page.evaluate(() => window.savedCopilotOptions()), expected);
        console.log('ALL_FIVE_COPILOT_FIELDS_PERSISTED_OK');
        const sent = page.waitForRequest((req) => req.url().endsWith('/api/ai-assist'));
        await page.evaluate(() => { window.callIntegratedScript(); });
        const request = await sent;
        const body = request.postDataJSON();
        for (const [key, value] of Object.entries(expected)) assert.equal(body[key], value);
        console.log('INTEGRATED_SCRIPT_USES_CURRENT_SAVED_FIELDS_OK');
        const response = await request.response();
        assert.equal(response.status(), 200);
        const data = await response.json();
        assert.ok(data.result?.length > 50);
        console.log('ACTUAL_INTEGRATED_SCRIPT_RESPONSE_CHARS=' + data.result.length);
        fs.writeFileSync('output/one-click-verification/preferences-result.json', JSON.stringify({
            saved_fields: expected, integrated_request: body, actual_response_chars: data.result.length,
        }, null, 2));
    } finally {
        if (original) {
            const restored = await context.request.post('http://127.0.0.1:8000/api/one-click/preferences', { data: original });
            assert.equal(restored.status(), 200);
            console.log('ORIGINAL_COPILOT_PREFERENCES_RESTORED');
        }
        await browser.close();
    }
})().catch((error) => { console.error(error); process.exitCode = 1; });
