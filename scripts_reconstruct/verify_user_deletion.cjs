/* Actual browser interactions against an isolated running iNew application. */
const { chromium } = require('C:/Users/Khanh/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

(async () => {
    const baseURL = process.env.INEW_TEST_BASE_URL;
    const adminUsername = process.env.INEW_TEST_USERNAME;
    const password = process.env.INEW_TEST_PASSWORD;
    const adminId = Number(process.env.INEW_TEST_ADMIN_ID);
    assert.ok(baseURL && adminUsername && password && adminId, 'Dedicated test server and admin are required');
    assert.notEqual(new URL(baseURL).port, '8000', 'Use the isolated server, never the live application');
    const output = path.resolve(process.env.INEW_TEST_OUTPUT || 'output/user-deletion-verification');
    fs.mkdirSync(output, { recursive: true });
    const logFile = path.join(output, 'browser-verification.log');
    fs.writeFileSync(logFile, '');
    const log = (message) => {
        console.log(message);
        fs.appendFileSync(logFile, message + '\n');
    };
    const browser = await chromium.launch({ headless: true });
    const context = await browser.newContext({ baseURL, viewport: { width: 1630, height: 980 }, colorScheme: 'dark' });
    await context.addInitScript(() => localStorage.setItem('inew-theme', 'dark'));
    const page = await context.newPage();
    const pageErrors = [];
    const deleteRequests = [];
    page.on('pageerror', (error) => pageErrors.push(String(error)));
    page.on('request', (request) => {
        if (request.method() === 'POST' && /\/users\/\d+\/delete$/.test(new URL(request.url()).pathname)) {
            deleteRequests.push({ url: request.url(), confirmation: new URLSearchParams(request.postData()).get('confirm_username') });
        }
    });
    const memberCount = async () => {
        const heading = await page.getByRole('heading', { name: /Danh Sách Thành Viên/ }).innerText();
        return Number(heading.match(/\((\d+)\)/)[1]);
    };
    const confirmDialog = (accept) => new Promise((resolve, reject) => {
        page.once('dialog', async (dialog) => {
            try {
                assert.equal(dialog.type(), 'confirm');
                const message = dialog.message();
                await (accept ? dialog.accept() : dialog.dismiss());
                resolve(message);
            } catch (error) { reject(error); }
        });
    });
    try {
        await page.goto('/auth/login');
        await page.locator('input[name="username"]').fill(adminUsername);
        await page.locator('input[name="password"]').fill(password);
        await Promise.all([page.waitForURL('**/dashboard'), page.locator('button[type="submit"]').click()]);
        await page.goto('/users');
        assert.ok(await page.locator('html').evaluate((element) => element.classList.contains('dark')));
        const originalCount = await memberCount();
        assert.equal(await page.locator(`form[action="/users/${adminId}/delete"]`).count(), 0);
        log('GUI_LOGIN_AND_CURRENT_ADMIN_PROTECTION_OK');

        const username = `delete_ui_${Date.now()}_"&'<q>`;
        const creation = page.locator('form[action="/users/create"]');
        await creation.locator('[name="username"]').fill(username);
        await creation.locator('[name="password"]').fill(password);
        await creation.locator('[name="full_name"]').fill('Kiểm thử xóa tài khoản qua giao diện');
        await creation.locator('[name="role_slug"]').selectOption('editor');
        await Promise.all([
            page.waitForResponse((response) => response.request().method() === 'POST' && new URL(response.url()).pathname === '/users/create'),
            creation.getByRole('button', { name: 'Tạo Tài Khoản', exact: true }).click(),
        ]);
        const target = page.locator('tbody tr').filter({ hasText: '@' + username });
        await target.waitFor();
        assert.equal(await memberCount(), originalCount + 1);
        const form = target.locator('form').filter({ has: page.getByRole('button', { name: 'Xóa tài khoản', exact: true }) });
        const action = await form.getAttribute('action');
        const userId = Number(action.match(/\/users\/(\d+)\/delete/)[1]);
        assert.equal(await form.locator('[name="confirm_username"]').inputValue(), username);
        await page.locator('main').evaluate((element) => { element.scrollTop = 0; });
        await page.screenshot({ path: path.join(output, 'users-desktop-dark.png') });
        log(`GUI_CREATE_ACCOUNT_OK count=${originalCount}->${originalCount + 1} target_id=${userId}`);

        const cancelled = confirmDialog(false);
        await form.getByRole('button', { name: 'Xóa tài khoản', exact: true }).click();
        const cancelMessage = await cancelled;
        assert.ok(cancelMessage.includes('"' + username + '"'), 'Quoted username must survive HTML escaping exactly');
        assert.ok(cancelMessage.includes('không thể hoàn tác'));
        assert.ok(cancelMessage.includes('bài viết') && cancelMessage.includes('lịch sử'));
        assert.equal(deleteRequests.length, 0, 'Cancel must not submit a deletion request');
        assert.equal(await memberCount(), originalCount + 1);
        assert.equal(await target.count(), 1);
        log('GUI_CANCEL_DELETE_NO_REQUEST_AND_ACCOUNT_RETAINED_OK');

        await page.setViewportSize({ width: 390, height: 844 });
        await page.reload();
        const mobileForm = page.locator(`form[action="/users/${userId}/delete"]`);
        const mobileButton = mobileForm.getByRole('button', { name: 'Xóa tài khoản', exact: true });
        await mobileButton.scrollIntoViewIfNeeded();
        await page.locator('main').evaluate((element) => { element.scrollTop = element.scrollHeight; });
        const scrolling = await page.locator('table').evaluate((table) => {
            const container = table.parentElement;
            container.scrollLeft = container.scrollWidth;
            return { width: container.clientWidth, contentWidth: container.scrollWidth, scrollLeft: container.scrollLeft };
        });
        await mobileButton.scrollIntoViewIfNeeded();
        const mobileBox = await mobileButton.boundingBox();
        assert.ok(mobileBox && mobileBox.x >= 0 && mobileBox.x + mobileBox.width <= 391, 'Deletion must be reachable within the mobile viewport');
        assert.ok(mobileBox.y >= 0 && mobileBox.y + mobileBox.height < 795, 'Deletion must not be covered by mobile bottom navigation');
        assert.ok(scrolling.contentWidth > scrolling.width && scrolling.scrollLeft > 0, 'Table must support horizontal mobile scrolling');
        await page.screenshot({ path: path.join(output, 'users-mobile-delete-reachable.png') });
        log('GUI_MOBILE_390PX_TABLE_SCROLL_AND_DELETE_REACHABLE_OK');

        const accepted = confirmDialog(true);
        const deletionResponse = page.waitForResponse((response) => response.request().method() === 'POST' && new URL(response.url()).pathname === action);
        await mobileButton.click();
        const acceptMessage = await accepted;
        assert.equal((await deletionResponse).status(), 303);
        await page.waitForURL((url) => url.pathname === '/users' && url.searchParams.has('notice'));
        const notice = page.getByRole('status');
        await notice.waitFor();
        const noticeText = await notice.innerText();
        assert.ok(noticeText.includes(username));
        assert.equal(await page.locator(`form[action="/users/${userId}/delete"]`).count(), 0);
        assert.equal(await memberCount(), originalCount);
        assert.equal(deleteRequests.length, 1);
        assert.equal(deleteRequests[0].confirmation, username);
        assert.equal(await page.locator(`form[action="/users/${adminId}/delete"]`).count(), 0);
        log(`GUI_ACCEPT_DELETE_NOTICE_AND_COUNT_UPDATED_OK count=${originalCount + 1}->${originalCount}`);

        await page.setViewportSize({ width: 1630, height: 980 });
        await page.reload();
        await page.getByRole('status').waitFor();
        await page.screenshot({ path: path.join(output, 'users-desktop-after-delete.png') });
        assert.deepEqual(pageErrors, [], 'Application must not produce browser exceptions');
        const result = {
            verifiedAt: new Date().toISOString(), baseURL, targetId: userId, targetUsername: username,
            memberCountBefore: originalCount, memberCountCreated: originalCount + 1, memberCountAfter: await memberCount(),
            currentAdminProtected: true, cancelSentNoRequest: true, cancelMessage, acceptMessage,
            deletionRequests: deleteRequests, notice: noticeText, mobileViewport: { width: 390, height: 844 },
            mobileButton: mobileBox, mobileTable: scrolling, pageErrors,
            screenshots: ['users-desktop-dark.png', 'users-mobile-delete-reachable.png', 'users-desktop-after-delete.png'],
        };
        fs.writeFileSync(path.join(output, 'browser-result.json'), JSON.stringify(result, null, 2));
        log('ACTUAL_PLAYWRIGHT_USER_DELETION_ALL_CHECKS_PASSED');
    } catch (error) {
        await page.screenshot({ path: path.join(output, 'browser-failure.png') }).catch(() => {});
        log('BROWSER_VERIFICATION_FAILED: ' + String(error));
        throw error;
    } finally {
        await browser.close();
    }
})().catch((error) => { console.error(error); process.exitCode = 1; });
