/* Real browser, original API/database, actual configured providers and FFmpeg. */
const { chromium } = require('C:/Users/Khanh/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright');
const fs = require('node:fs');
const path = require('node:path');
(async () => {
    const root = path.resolve(__dirname, '..');
    const folder = path.join(root, 'output', process.env.INEW_VERIFY_FOLDER || 'one-click-recovery-verification');
    const base = process.env.INEW_BASE_URL || 'http://127.0.0.1:61179';
    const postId = Number(process.env.INEW_POST_ID || '6874');
    fs.mkdirSync(folder, { recursive: true });
    const browser = await chromium.launch({ headless: true });
    const context = await browser.newContext({ viewport: { width: 1500, height: 1000 } });
    const page = await context.newPage();
    const errors = [];
    page.on('pageerror', (error) => errors.push(error.message));
    try {
        await page.goto(base + '/login');
        await page.locator('input[name="username"]').fill(process.env.INEW_TEST_USERNAME || 'admin');
        await page.locator('input[name="password"]').fill(process.env.INEW_TEST_PASSWORD || 'admin123456');
        await Promise.all([page.waitForURL('**/dashboard'), page.locator('button[type="submit"]').click()]);
        console.log('NORMAL_LOGIN_OK');
        let runId = process.env.INEW_RUN_ID;
        if (runId) {
            if (process.env.INEW_RETRY === '1') {
                const response = await context.request.post(base + `/api/one-click/${runId}/retry`, { data: {} });
                if (!response.ok()) throw new Error('Retry HTTP ' + response.status() + ': ' + await response.text());
                console.log('RETRY_FROM_SAVED_OUTPUTS');
            }
            await page.goto(base + `/editor/video?post_id=${postId}&run=${encodeURIComponent(runId)}`);
        } else {
            await page.goto(base + `/posts/${postId}`);
            await page.locator('#ai-lang').waitFor();
            await page.waitForFunction(() => !document.querySelector('#ai-lang').disabled);
            await page.locator('#btn-full-auto').click();
            await page.waitForURL(/\/editor\/video\?post_id=\d+&run=/);
            runId = new URL(page.url()).searchParams.get('run');
        }
        console.log('RUN_ID=' + runId);
        fs.writeFileSync(path.join(folder, 'run-id.txt'), runId);
        const deadline = Date.now() + 900000;
        let finalRun, previous = '';
        while (Date.now() < deadline) {
            const response = await context.request.get(base + `/api/one-click/${runId}`);
            const data = await response.json();
            if (!response.ok()) throw new Error('Status HTTP ' + response.status());
            finalRun = data.run;
            const state = finalRun.status + ':' + finalRun.stages.map((s) => s.key + '=' + s.status).join(',');
            if (state !== previous) { console.log(state); previous = state; }
            fs.writeFileSync(path.join(folder, 'result.json'), JSON.stringify({ run: finalRun, browser_errors: errors }, null, 2));
            if (['done', 'failed'].includes(finalRun.status)) break;
            await page.waitForTimeout(1500);
        }
        await page.waitForTimeout(1800);
        const recoveryDetails = page.locator('#one-click-output details');
        for (let i = 0; i < await recoveryDetails.count(); i++) await recoveryDetails.nth(i).evaluate((node) => { node.open = true; });
        await page.screenshot({ path: path.join(folder, 'stage-results.png'), fullPage: true });
        console.log('FINAL_STATUS=' + finalRun?.status);
        for (const stage of finalRun.stages) for (const note of stage.recoveries || []) console.log('RECOVERY ' + stage.key + ': ' + note);
        console.log('BROWSER_ERRORS=' + JSON.stringify(errors));
        if (finalRun?.error) console.log('ACTUAL_STAGE_ERROR=' + finalRun.error);
        if (finalRun?.result) console.log('ACTUAL_VIDEO=' + JSON.stringify(finalRun.result));
        if (errors.length) process.exitCode = 2;
        else if (finalRun?.status !== 'done') process.exitCode = 3;
    } finally { await browser.close(); }
})().catch((error) => { console.error(error.stack || error.message); process.exitCode = 1; });
