/* Real browser smoke against the installed application. No provider interception or fake media. */
const { chromium } = require('C:/Users/Khanh/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright');
const fs = require('node:fs');
const path = require('node:path');
(async () => {
    const root = path.resolve(__dirname, '..');
    const folder = path.join(root, 'output', 'one-click-verification');
    fs.mkdirSync(folder, { recursive: true });
    const browser = await chromium.launch({ headless: true });
    const context = await browser.newContext({ viewport: { width: 1500, height: 1000 } });
    const page = await context.newPage();
    const errors = [];
    page.on('pageerror', (error) => errors.push(error.message));
    try {
        await page.goto('http://127.0.0.1:8000/login');
        await page.locator('input[name="username"]').fill(process.env.INEW_TEST_USERNAME || 'admin');
        await page.locator('input[name="password"]').fill(process.env.INEW_TEST_PASSWORD || 'admin123456');
        await Promise.all([page.waitForURL('**/dashboard'), page.locator('button[type="submit"]').click()]);
        console.log('NORMAL_LOGIN_OK');
        if (process.env.INEW_RUN_ID) {
            await page.goto('http://127.0.0.1:8000/editor/video?post_id=6874&run=' + encodeURIComponent(process.env.INEW_RUN_ID));
        } else {
            await page.goto('http://127.0.0.1:8000/posts/6874');
            await page.locator('#ai-lang').waitFor();
            await page.screenshot({ path: path.join(folder, '01-copilot.png'), fullPage: true });
            await page.locator('#btn-full-auto').click();
        }
        await page.waitForURL(/\/editor\/video\?post_id=6874&run=/);
        const runId = new URL(page.url()).searchParams.get('run');
        console.log('RUN_ID=' + runId);
        await page.waitForFunction(() => window.inewStudio?.ready === true, { timeout: 60000 });
        console.log('STUDIO_READY canvas=' + await page.locator('#studio-canvas').count());
        await page.screenshot({ path: path.join(folder, '02-studio.png'), fullPage: true });
        const deadline = Date.now() + 600000;
        let finalRun;
        let last = '';
        while (Date.now() < deadline) {
            const response = await context.request.get(`http://127.0.0.1:8000/api/one-click/${runId}`);
            const data = await response.json();
            if (!response.ok()) throw new Error('Run status HTTP ' + response.status());
            finalRun = data.run;
            const state = finalRun.status + ':' + finalRun.stages.map((s) => s.key + '=' + s.status).join(',');
            if (state !== last) { console.log(state); last = state; }
            if (['done', 'failed'].includes(finalRun.status)) break;
            await new Promise((resolve) => setTimeout(resolve, 1500));
        }
        await page.screenshot({ path: path.join(folder, '03-stage-results.png'), fullPage: true });
        fs.writeFileSync(path.join(folder, 'result.json'), JSON.stringify({ run_id: runId, status: finalRun?.status,
            error: finalRun?.error, stages: finalRun?.stages, browser_errors: errors }, null, 2));
        console.log('FINAL_STATUS=' + finalRun?.status);
        console.log('BROWSER_ERRORS=' + JSON.stringify(errors));
        if (finalRun?.error) console.log('ACTUAL_STAGE_ERROR=' + finalRun.error);
        if (errors.length) process.exitCode = 2;
        else if (finalRun?.status !== 'done') process.exitCode = 3;
    } finally { await browser.close(); }
})().catch((error) => { console.error(error.message); process.exitCode = 1; });
