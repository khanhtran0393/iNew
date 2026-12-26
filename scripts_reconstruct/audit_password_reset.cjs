/* Real Chromium reset form verification on the isolated iNew server. */
const { chromium } = require('C:/Users/Khanh/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const crypto = require('node:crypto');

(async () => {
  const baseURL = process.env.INEW_TEST_BASE_URL;
  assert.ok(baseURL && new URL(baseURL).port !== '8000', 'Isolated server required');
  const output = process.env.INEW_TEST_OUTPUT;
  const username = 'reset_browser_' + crypto.randomBytes(6).toString('hex');
  const original = crypto.randomBytes(16).toString('hex');
  const replacement = crypto.randomBytes(16).toString('hex');
  const browser = await chromium.launch({headless:true});
  try {
    const context = await browser.newContext({baseURL, viewport:{width:1630,height:980}});
    const page = await context.newPage();
    const exceptions = [];
    page.on('pageerror', error => exceptions.push(String(error)));
    await page.goto('/auth/login');
    await page.locator('[name="username"]').fill(process.env.INEW_TEST_USERNAME);
    await page.locator('[name="password"]').fill(process.env.INEW_TEST_PASSWORD);
    await Promise.all([page.waitForURL('**/dashboard'), page.getByRole('button',{name:'Đăng nhập hệ thống'}).click()]);
    const create = await context.request.post('/users/create', {form:{username,password:original,full_name:'Password reset browser audit',role_slug:'editor'}});
    assert.equal(create.status(),200);
    await page.goto('/users');
    const row = page.locator('tbody tr').filter({hasText:'@'+username});
    const form = row.locator('form[action$="/reset-password"]');
    await form.locator('[name="new_password"]').fill('x');
    await form.locator('button[type="submit"]').click();
    const shortValid = await form.locator('[name="new_password"]').evaluate(e=>e.validity.valid);
    assert.equal(shortValid,false);
    await form.locator('[name="new_password"]').fill(replacement);
    const [resetResponse] = await Promise.all([
      page.waitForResponse(r=>r.request().method()==='POST' && new URL(r.url()).pathname.endsWith('/reset-password')),
      form.locator('button[type="submit"]').click()
    ]);
    await page.waitForLoadState('networkidle');
    const statusVisible = await page.locator('[role="status"]').count() > 0;
    await row.scrollIntoViewIfNeeded();
    await row.screenshot({path:path.join(output,'reset-after-submit.png')});
    const probe = async password => {
      const ctx = await browser.newContext({baseURL});
      try {
        const resp = await ctx.request.post('/auth/login',{form:{username,password},maxRedirects:0});
        return resp.status()===303 && (await ctx.cookies()).some(c=>c.name==='inew_session');
      } finally {await ctx.close();}
    };
    const normalWorks = await probe(replacement);
    const oldWorks = await probe(original);
    await form.locator('[name="new_password"]').fill(' '+replacement+' ');
    const spacesValid = await form.locator('[name="new_password"]').evaluate(e=>e.checkValidity());
    const [spacedResponse] = await Promise.all([
      page.waitForResponse(r=>r.request().method()==='POST' && new URL(r.url()).pathname.endsWith('/reset-password')),
      form.locator('button[type="submit"]').click()
    ]);
    await page.waitForLoadState('networkidle');
    const spacedLogin = await probe(' '+replacement+' ');
    const report = {reset_status:resetResponse.status(),normal_login_works:normalWorks,
      old_password_works:oldWorks,browser_blocks_short_password:!shortValid,
      success_message_visible:statusVisible,spaces_pass_browser_validation:spacesValid,
      spaced_reset_status:spacedResponse.status(),spaced_password_login_works:spacedLogin,
      page_exceptions:exceptions};
    fs.writeFileSync(path.join(output,'browser-audit.json'),JSON.stringify(report,null,2));
    console.log('REAL_BROWSER_PASSWORD_RESET='+JSON.stringify(report));
    assert.equal(normalWorks,true);
    assert.equal(oldWorks,false);
    assert.equal(exceptions.length,0);
  } finally {await browser.close();}
})().catch(error=>{console.error(error);process.exitCode=1;});
