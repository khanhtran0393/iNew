const { chromium } = require('C:/Users/Khanh/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright');
(async () => {
  const browser = await chromium.launch({ headless: true });
  const page = await browser.newPage();
  try {
    await page.goto('http://127.0.0.1:8000/login');
    await page.locator('input[name="username"]').fill(process.env.INEW_TEST_USERNAME || 'admin');
    await page.locator('input[name="password"]').fill(process.env.INEW_TEST_PASSWORD || 'admin123456');
    await Promise.all([page.waitForURL('**/dashboard'), page.locator('button[type="submit"]').click()]);
    await page.goto('http://127.0.0.1:8000/voice');
    await page.locator('#default-voice').waitFor();
    const key = 'edge:vi-VN-NamMinhNeural';
    if (!(await page.locator(`#default-voice option[value="${key}"]`).count())) throw new Error('Nam Minh không có trong danh sách giọng');
    await page.locator('#default-voice').selectOption(key);
    await page.getByRole('button', { name: 'Lưu giọng mặc định' }).click();
    await page.waitForFunction(() => document.getElementById('default-msg')?.textContent.includes('Video sẽ dùng giọng:'));
    console.log('VOICE_STUDIO_UI_SAVE_OK=' + key);
    console.log('VOICE_STUDIO_UI_MESSAGE=' + (await page.locator('#default-msg').innerText()));
  } finally { await browser.close(); }
})().catch((error) => { console.error(error.message); process.exitCode = 1; });
