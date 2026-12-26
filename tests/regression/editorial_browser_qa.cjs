/* Uses the original running snapshot app, original article and real cached AI narration. */
const fs = require('fs');
const path = require('path');
const assert = require('assert');
const {chromium} = require(process.env.INEW_PLAYWRIGHT || 'C:/Users/Khanh/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright');
(async () => {
    const base = process.env.INEW_QA_URL, out = process.env.INEW_QA_OUT;
    assert(base && out && process.env.INEW_QA_TOKEN && process.env.INEW_QA_NARRATION);
    const browser = await chromium.launch({executablePath: 'C:/Program Files/Google/Chrome/Application/chrome.exe', headless: true});
    const context = await browser.newContext({viewport: {width: 1440, height: 1000}});
    await context.addCookies([{name: 'inew_session', value: process.env.INEW_QA_TOKEN, url: base}]);
    const page = await context.newPage();
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    const narration = fs.readFileSync(process.env.INEW_QA_NARRATION, 'utf8').replace(/\r\n/g, '\n');
    function emit(check, details={}) { console.log(JSON.stringify({check, passed: true, ...details})); }
    try {
        await page.goto(base + '/feed?status=all&page=2', {waitUntil: 'domcontentloaded'});
        await page.waitForFunction(() => !!document.getElementById('feed-context-config') && !!localStorage.getItem('inew:feed:1'));
        const feed = await page.evaluate(() => JSON.parse(localStorage.getItem('inew:feed:1')));
        assert(feed.url.includes('status=all') && feed.url.includes('page=2'));
        await page.evaluate(() => { const scroller = document.querySelector('main.overflow-y-auto'); if (scroller) scroller.scrollTop = 500; else scrollTo(0, 500); });
        await page.waitForTimeout(300);
        await page.goto(base + '/posts/6874', {waitUntil: 'domcontentloaded'});
        assert((await page.locator('#editor-back-feed').getAttribute('href')).includes('status=all'));
        emit('browser_filtered_feed_return_link');
        await page.locator('#editor-text').fill(narration);
        await page.waitForFunction(() => document.getElementById('editor-save-status').textContent.includes('tự lưu nháp riêng trên máy chủ'));
        await page.reload({waitUntil: 'domcontentloaded'});
        await page.locator('#editor-recovery:not([hidden])').waitFor();
        await page.locator('#editor-restore').click();
        assert.equal(await page.locator('#editor-text').inputValue(), narration);
        emit('browser_reloaded_draft_recovered');
        await page.waitForFunction(() => document.getElementById('editor-save-status').textContent.includes('tự lưu nháp riêng trên máy chủ'));
        page.once('dialog', dialog => dialog.accept());
        await page.goto(base + '/feed?status=all&page=2', {waitUntil: 'domcontentloaded'});
        await page.evaluate(() => { for (const key of Object.keys(localStorage)) if (key.startsWith('inew:draft:') || key.startsWith('inew:recovery:')) localStorage.removeItem(key); });
        await page.goto(base + '/posts/6874', {waitUntil: 'domcontentloaded'});
        await page.locator('#editor-recovery:not([hidden])').waitFor();
        await page.locator('#editor-restore').click();
        assert.equal(await page.locator('#editor-text').inputValue(), narration);
        emit('browser_server_draft_recovered_without_local_copy');
        await page.screenshot({path: path.join(out, 'editor-recovered.png'), fullPage: true});
        await page.keyboard.press('Control+s');
        await page.waitForFunction(() => document.getElementById('editor-save-status').textContent.includes('Đã lưu nội dung biên tập'));
        const current = await page.evaluate(async () => (await (await fetch('/api/posts/6874')).json()).post);
        assert.equal(current.edited_text, narration);
        emit('browser_keyboard_save_canonical_content');
        const back = await page.locator('#editor-back-feed').getAttribute('href');
        await page.goto(base + back, {waitUntil: 'domcontentloaded'});
        await page.waitForTimeout(400);
        assert((new URL(page.url())).searchParams.get('page') === '2');
        assert(await page.evaluate(() => (document.querySelector('main.overflow-y-auto')?.scrollTop || scrollY) > 100));
        emit('browser_feed_page_filters_scroll_restored');
        const id = feed.postIds[0], nextId = feed.postIds[1];
        const first = await (await context.request.get(base + `/api/posts/${id}`)).json();
        if (['new', 'claimed'].includes(first.post.workflow_status)) await context.request.post(base + `/posts/${id}/claim`);
        await page.goto(base + `/posts/${id}`, {waitUntil: 'domcontentloaded'});
        await page.locator('#editor-save-next').waitFor();
        await page.locator('#editor-save-next').click();
        await page.waitForURL(url => url.pathname === `/posts/${nextId}`);
        emit('browser_save_next_after_success', {from: id, to: nextId});
        if (feed.nextPage) {
            const lastId = feed.postIds[feed.postIds.length - 1];
            const last = await (await context.request.get(base + `/api/posts/${lastId}`)).json();
            if (['new', 'claimed'].includes(last.post.workflow_status)) await context.request.post(base + `/posts/${lastId}/claim`);
            await page.goto(base + `/posts/${lastId}`, {waitUntil: 'domcontentloaded'});
            await page.locator('#editor-save-next').click();
            await page.waitForURL(url => url.pathname.startsWith('/posts/') && url.pathname !== `/posts/${lastId}`);
            const nextContext = await page.evaluate(() => JSON.parse(localStorage.getItem('inew:feed:1')));
            assert.equal(nextContext.url, feed.nextPage);
            assert.equal((new URL(page.url())).pathname, `/posts/${nextContext.postIds[0]}`);
            emit('browser_save_next_crosses_filtered_page_boundary');
        }
        await page.screenshot({path: path.join(out, 'editor-next.png'), fullPage: true});
        assert.deepEqual(errors, []);
        emit('browser_no_javascript_errors');
    } finally { await browser.close(); }
})().catch(error => { console.error(error.stack); process.exit(1); });
