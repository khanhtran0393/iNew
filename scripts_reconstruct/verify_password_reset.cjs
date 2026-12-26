/* Real Playwright interactions against an isolated, already-running iNew. */
const { chromium } = require('C:/Users/Khanh/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const http = require('node:http');
const path = require('node:path');
const { randomUUID } = require('node:crypto');

(async () => {
    const baseURL = process.env.INEW_TEST_BASE_URL;
    const adminUsername = process.env.INEW_TEST_USERNAME;
    const adminPassword = process.env.INEW_TEST_PASSWORD;
    assert.ok(baseURL && adminUsername && adminPassword, 'Dedicated server URL and administrator credentials are required');
    const address = new URL(baseURL);
    assert.equal(address.protocol, 'http:');
    assert.equal(address.hostname, '127.0.0.1', 'Verification must use the isolated loopback test server');
    assert.ok(address.port && address.port !== '8000', 'Never run password-changing verification on the live application');

    const output = path.resolve(process.env.INEW_TEST_OUTPUT || 'output/password-reset-verification');
    fs.mkdirSync(output, { recursive: true });
    const logFile = path.join(output, 'browser-verification.log');
    const resultFile = path.join(output, 'browser-verification.json');
    fs.writeFileSync(logFile, '');
    const checks = [];
    const pageErrors = [];
    const log = (message) => {
        console.log(message);
        fs.appendFileSync(logFile, message + '\n');
    };
    const pass = (message) => { checks.push(message); log('PASS ' + message); };
    const screenshots = [];
    const browser = await chromium.launch({ headless: true });
    const contexts = [];
    let originServer;
    let lastPage;
    const newContext = async () => {
        const context = await browser.newContext({ baseURL, viewport: { width: 1530, height: 980 } });
        context.on('page', (page) => page.on('pageerror', (error) => pageErrors.push(String(error))));
        contexts.push(context);
        return context;
    };
    const login = async (context, username, password, accepted = true) => {
        const page = await context.newPage();
        lastPage = page;
        await page.goto('/auth/login');
        await page.locator('input[name="username"]').fill(username);
        await page.locator('input[name="password"]').fill(password);
        const submitResponse = page.waitForResponse((response) => response.request().method() === 'POST' &&
            new URL(response.url()).pathname === '/auth/login');
        if (accepted) {
            await Promise.all([
                page.waitForURL((url) => url.pathname === '/dashboard'),
                page.locator('form[action="/auth/login"] button[type="submit"]').click(),
            ]);
            assert.equal((await submitResponse).status(), 303, 'Valid exact password must log in');
            assert.ok((await context.cookies()).some((cookie) => cookie.name === 'inew_session'));
        } else {
            await page.locator('form[action="/auth/login"] button[type="submit"]').click();
            assert.equal((await submitResponse).status(), 200, 'Invalid password must remain on the login page');
            await page.getByText('Tên đăng nhập hoặc mật khẩu không chính xác.', { exact: true }).waitFor();
            assert.equal((await context.cookies()).filter((cookie) => cookie.name === 'inew_session').length, 0,
                'Rejected password must not receive an authenticated cookie');
        }
        return page;
    };
    const sessionCookie = async (context) => (await context.cookies()).find((cookie) => cookie.name === 'inew_session')?.value;
    const screenshot = async (page, filename) => {
        // Password fields are masked even when an assertion later changes the page state.
        await page.screenshot({ path: path.join(output, filename), mask: [page.locator('input[type="password"]')] });
        screenshots.push(filename);
    };
    const assertRevoked = async (page) => {
        await Promise.all([
            page.waitForURL((url) => url.pathname === '/auth/login' || url.pathname === '/login'),
            page.reload(),
        ]);
        await page.locator('form[action="/auth/login"]').waitFor();
    };

    let userId;
    let username;
    let crossOriginStatus;
    let crossOriginCookieSent = false;
    try {
        const adminContext = await newContext();
        const adminPage = await login(adminContext, adminUsername, adminPassword);
        await adminPage.goto('/users');
        pass('GUI_ADMIN_LOGIN');

        username = 'password_ui_' + randomUUID().replaceAll('-', '').slice(0, 16);
        const initialPassword = 'Initial-' + randomUUID();
        const resetPassword = ' Reset-' + randomUUID() + ' ';
        const finalPassword = ' Final-' + randomUUID() + ' ';
        const creation = await adminContext.request.post('/users/create', {
            form: { username, password: initialPassword, full_name: 'Kiểm thử đặt lại mật khẩu', role_slug: 'editor' },
            maxRedirects: 0,
        });
        assert.equal(creation.status(), 303, 'Setup must create an actual editor account');
        await adminPage.reload();
        const row = adminPage.locator('tbody tr').filter({ hasText: '@' + username });
        await row.waitFor();
        const resetForm = row.locator('form[action$="/reset-password"]');
        const resetAction = await resetForm.getAttribute('action');
        userId = Number(resetAction.match(/^\/users\/(\d+)\/reset-password$/)?.[1]);
        assert.ok(userId > 0);
        const oldEditorContext = await newContext();
        const oldEditor = await login(oldEditorContext, username, initialPassword);
        await oldEditor.goto('/change-password');
        pass('REAL_EDITOR_CREATED_AND_LOGGED_IN_BEFORE_RESET');

        // A genuinely different loopback origin serves this browser page.  The
        // browser, rather than APIRequestContext, supplies its admin cookie and
        // Origin header.  No request interception or mock response is used.
        originServer = http.createServer((request, response) => {
            response.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8' });
            response.end('<!doctype html><html><body><p>Cross-origin password protection verification</p></body></html>');
        });
        await new Promise((resolve, reject) => {
            originServer.once('error', reject);
            originServer.listen(0, '127.0.0.1', resolve);
        });
        const foreignOrigin = 'http://127.0.0.1:' + originServer.address().port;
        assert.notEqual(foreignOrigin, address.origin);
        const foreignPage = await adminContext.newPage();
        await foreignPage.goto(foreignOrigin);
        const crossOriginRequest = foreignPage.waitForRequest((request) => request.method() === 'POST' &&
            new URL(request.url()).pathname === resetAction);
        const crossOriginResponse = await foreignPage.evaluate(async ({ target, replacement }) => {
            const response = await fetch(target, {
                method: 'POST', credentials: 'include',
                headers: { 'Content-Type': 'application/x-www-form-urlencoded', 'Accept': 'application/json' },
                body: new URLSearchParams({ new_password: replacement }),
            });
            return { status: response.status, body: await response.json() };
        }, { target: new URL(resetAction, baseURL).href, replacement: 'Forbidden-' + randomUUID() });
        const foreignHeaders = await (await crossOriginRequest).allHeaders();
        crossOriginCookieSent = (foreignHeaders.cookie || '').includes('inew_session=');
        assert.equal(foreignHeaders.origin, foreignOrigin);
        assert.ok(crossOriginCookieSent, 'Cross-origin browser check must actually send the administrator cookie');
        crossOriginStatus = crossOriginResponse.status;
        assert.equal(crossOriginStatus, 403, 'Authenticated reset from another origin must be rejected');
        assert.equal(crossOriginResponse.body.ok, false);
        await oldEditor.reload();
        assert.equal(new URL(oldEditor.url()).pathname, '/change-password', 'Rejected foreign reset must leave the existing password and session intact');
        const unchangedContext = await newContext();
        await login(unchangedContext, username, initialPassword);
        await unchangedContext.close();
        await foreignPage.close();
        pass('BROWSER_FOREIGN_ORIGIN_WITH_REAL_ADMIN_COOKIE_REJECTED_403_AND_PASSWORD_UNCHANGED');

        const resetRequests = [];
        adminPage.on('request', (request) => {
            if (request.method() === 'POST' && new URL(request.url()).pathname === resetAction) {
                resetRequests.push({ method: request.method(), pathname: resetAction });
            }
        });
        const newPasswordField = resetForm.locator('[name="new_password"]');
        await newPasswordField.pressSequentially('short');
        await resetForm.getByRole('button', { name: 'Đặt lại', exact: true }).click();
        assert.equal(await newPasswordField.evaluate((input) => input.validity.tooShort), true);
        assert.equal(await resetForm.evaluate((form) => form.checkValidity()), false);
        assert.equal(resetRequests.length, 0, 'Browser validation must prevent submission of a short password');
        pass('GUI_MINLENGTH_BLOCKS_SHORT_PASSWORD_WITHOUT_POST');

        await newPasswordField.fill(resetPassword);
        const resetResponse = adminPage.waitForResponse((response) => response.request().method() === 'POST' &&
            new URL(response.url()).pathname === resetAction);
        await Promise.all([
            adminPage.waitForURL((url) => url.pathname === '/users' && url.searchParams.has('notice')),
            resetForm.getByRole('button', { name: 'Đặt lại', exact: true }).click(),
        ]);
        assert.equal((await resetResponse).status(), 303);
        const resetNotice = adminPage.getByRole('status');
        await resetNotice.waitFor();
        assert.ok((await resetNotice.innerText()).includes(username));
        assert.equal(await adminPage.locator(`form[action="${resetAction}"] [name="new_password"]`).inputValue(), '');
        assert.equal(resetRequests.length, 1);
        await adminPage.locator('main').evaluate((element) => { element.scrollTop = 0; });
        await screenshot(adminPage, 'users-password-reset-success.png');
        pass('GUI_RESET_WITH_EDGE_SPACES_VISIBLE_NOTICE_AND_CLEARED_FIELD');
        await assertRevoked(oldEditor);
        pass('GUI_OLD_EDITOR_SESSION_REDIRECTED_TO_LOGIN_AFTER_RESET');

        const rejectedContext = await newContext();
        await login(rejectedContext, username, resetPassword.trim(), false);
        const editorContext = await newContext();
        const editorPage = await login(editorContext, username, resetPassword);
        await editorPage.goto('/change-password');
        const peerContext = await newContext();
        const peerPage = await login(peerContext, username, resetPassword);
        await peerPage.goto('/change-password');
        pass('GUI_EXACT_SPACED_PASSWORD_LOGS_IN_AND_TRIMMED_PASSWORD_REJECTED');

        const beforeCookie = await sessionCookie(editorContext);
        assert.ok(beforeCookie);
        const ownForm = editorPage.locator('form[action="/users/me/password"]');
        await ownForm.locator('[name="current_password"]').fill(resetPassword);
        await ownForm.locator('[name="new_password"]').fill(finalPassword);
        await ownForm.locator('[name="confirm_password"]').fill(finalPassword);
        const ownResponse = editorPage.waitForResponse((response) => response.request().method() === 'POST' &&
            new URL(response.url()).pathname === '/users/me/password');
        await Promise.all([
            editorPage.waitForURL((url) => url.pathname === '/change-password' && url.searchParams.has('ok')),
            ownForm.getByRole('button', { name: 'Lưu mật khẩu mới', exact: true }).click(),
        ]);
        assert.equal((await ownResponse).status(), 303);
        const ownNotice = editorPage.getByRole('status');
        await ownNotice.waitFor();
        assert.ok((await ownNotice.innerText()).includes('Đã đổi mật khẩu thành công'));
        const afterCookie = await sessionCookie(editorContext);
        assert.ok(afterCookie);
        assert.ok(afterCookie !== beforeCookie, 'Successful own-password change must issue a fresh authenticated cookie');
        for (const name of ['current_password', 'new_password', 'confirm_password']) {
            assert.equal(await editorPage.locator(`form[action="/users/me/password"] [name="${name}"]`).inputValue(), '');
        }
        await screenshot(editorPage, 'self-password-change-success.png');
        await editorPage.reload();
        assert.equal(new URL(editorPage.url()).pathname, '/change-password', 'Current browser must remain logged in with the new cookie');
        pass('GUI_SELF_CHANGE_WITH_EXACT_SPACES_VISIBLE_SUCCESS_AND_NEW_COOKIE');
        await assertRevoked(peerPage);
        pass('GUI_OTHER_EDITOR_SESSION_REVOKED_AFTER_SELF_CHANGE');

        const finalContext = await newContext();
        const finalPage = await login(finalContext, username, finalPassword);
        await finalPage.goto('/change-password');
        assert.equal(new URL(finalPage.url()).pathname, '/change-password');
        const finalRejectedContext = await newContext();
        await login(finalRejectedContext, username, finalPassword.trim(), false);
        const previousRejectedContext = await newContext();
        await login(previousRejectedContext, username, resetPassword, false);
        pass('GUI_FINAL_EXACT_PASSWORD_LOGS_IN_OLD_AND_TRIMMED_PASSWORDS_REJECTED');

        assert.deepEqual(pageErrors, [], 'Application pages must produce no browser exceptions');
        pass('ZERO_BROWSER_PAGE_EXCEPTIONS');
        fs.writeFileSync(resultFile, JSON.stringify({
            verifiedAt: new Date().toISOString(), verified: true, baseURL, targetId: userId, targetUsername: username,
            checks, crossOriginStatus, crossOriginCookieSent, pageErrors, screenshots,
            passwordsOrCookiesLogged: false,
        }, null, 2));
        log('ACTUAL_PLAYWRIGHT_PASSWORD_RESET_ALL_CHECKS_PASSED');
    } catch (error) {
        if (lastPage && !lastPage.isClosed()) {
            await screenshot(lastPage, 'browser-failure.png').catch(() => {});
        }
        fs.writeFileSync(resultFile, JSON.stringify({
            verifiedAt: new Date().toISOString(), verified: false, baseURL, targetId: userId, targetUsername: username,
            checks, crossOriginStatus, crossOriginCookieSent, pageErrors, screenshots, error: String(error),
        }, null, 2));
        log('BROWSER_VERIFICATION_FAILED: ' + String(error));
        throw error;
    } finally {
        if (originServer) {
            originServer.closeAllConnections();
            await new Promise((resolve) => originServer.close(resolve));
        }
        await Promise.all(contexts.map((context) => context.close().catch(() => {})));
        await browser.close();
    }
})().catch((error) => { console.error(error); process.exitCode = 1; });
