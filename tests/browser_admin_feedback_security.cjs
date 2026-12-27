// Real admin page, offline requests only. Includes DOM parsing and event execution.
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const root = path.resolve(__dirname, '..');
const output = '/tmp/urp-feedback-security';
const html = fs.readFileSync(path.join(root, 'templates/admin.html'), 'utf8')
    .replace(/{{\s*static_versioned\('([^']+)'\)\s*}}/g, (_, file) => `/static/${file}`)
    .replace(/{%[\s\S]*?%}|{{[\s\S]*?}}/g, '');
const markup = '<img src=x onerror="window.feedbackInjected=true">\n下一行 & <文字>';
const breakout = '&quot;);window.feedbackInjected=true;//';
const rows = [markup, breakout].map((content, index) => ({ id: index + 1, username: 'offline-student',
    content, visibility: index ? 'self' : 'public', create_time: '2026-11-16T12:00:00',
    replies: [{ username: markup, content: markup, create_time: '2026-11-16T12:01:00' }] }));

(async () => {
    fs.mkdirSync(output, { recursive: true });
    const browser = await chromium.launch({ channel: 'chrome', headless: true });
    try {
        for (const [width, colorScheme] of [[1440, 'light'], [390, 'dark']]) {
            const context = await browser.newContext({ viewport: { width, height: 900 }, colorScheme, reducedMotion: 'reduce' });
            const mutations = [], errors = [];
            await context.route('**/*', async route => {
                const request = route.request();
                const pathname = new URL(request.url()).pathname;
                if (pathname === '/') return route.fulfill({ contentType: 'text/html', body: html });
                if (pathname.startsWith('/static/')) return route.fulfill({ path: root + pathname });
                if (pathname === '/api/admin/feedback') return route.fulfill({ json: { success: true, feedbacks: rows } });
                if (/^\/api\/admin\/feedback\/\d+(?:\/reply)?$/.test(pathname)) {
                    mutations.push({ pathname, method: request.method(), body: request.postDataJSON() });
                    return route.fulfill({ json: { success: true } });
                }
                const fixtures = {
                    '/api/admin/auth': { success: true },
                    '/api/admin/users': { success: false, message: '离线安全回归' },
                };
                return route.fulfill({ json: fixtures[pathname] || { success: true, data: [] } });
            });
            const page = await context.newPage();
            page.on('pageerror', error => errors.push(error.message));
            page.on('dialog', dialog => dialog.accept());
            await page.goto('http://urp.test/');
            await page.locator('#admin-key').fill('offline-key');
            await page.locator('#admin-login-form button[type="submit"]').click();
            await page.locator('#tab-content-button').click();
            await page.locator('#feedback-list .announcement-card').first().waitFor();
            assert.equal(await page.locator('#feedback-list img').count(), 0);
            assert.equal(await page.locator('#feedback-list [onclick]').count(), 0);
            assert.ok((await page.locator('#feedback-list').textContent()).includes(markup));
            const contrast = await page.locator('#feedback-list .announcement-content').first().evaluate(node => {
                const style = getComputedStyle(node);
                const luminance = color => {
                    const rgb = color.match(/[\d.]+/g).slice(0, 3).map(Number).map(value => {
                        const channel = value / 255;
                        return channel <= 0.04045 ? channel / 12.92 : ((channel + 0.055) / 1.055) ** 2.4;
                    });
                    return rgb[0] * .2126 + rgb[1] * .7152 + rgb[2] * .0722;
                };
                const a = luminance(style.color), b = luminance(style.backgroundColor);
                return (Math.max(a, b) + .05) / (Math.min(a, b) + .05);
            });
            assert.ok(contrast >= 4.5, `正文对比度 ${contrast.toFixed(2)}，需要至少 4.5`);
            await page.screenshot({ path: `${output}/feedback-${width}-${colorScheme}.png`, fullPage: true });
            for (let index = 0; index < 2; index++) {
                await page.locator('#feedback-list .edit-btn').nth(index).click();
                await page.locator('#feedback-reply-modal').waitFor({ state: 'visible' });
                assert.equal(await page.locator('#feedback-reply-original').textContent(), rows[index].content);
                assert.equal(await page.locator('#feedback-reply-original img').count(), 0);
                await page.keyboard.press('Escape');
                await page.locator('#feedback-reply-modal').waitFor({ state: 'hidden' });
            }
            await page.locator('#feedback-list .edit-btn').first().click();
            await page.locator('#feedback-reply-content').fill('安全回复 & <原文>');
            await page.locator('#feedback-reply-modal button[type="submit"]').click();
            await page.waitForFunction(() => !document.querySelector('#feedback-reply-modal').classList.contains('active'));
            assert.deepEqual(mutations[0], { pathname: '/api/admin/feedback/1/reply', method: 'POST', body: { content: '安全回复 & <原文>' } });
            await page.locator('#feedback-list .delete-btn').first().click();
            await page.waitForTimeout(50);
            assert.equal(mutations[1].method, 'DELETE');
            assert.equal(await page.evaluate(() => window.feedbackInjected), undefined);
            assert.deepEqual(errors, []);
            assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false);
            await context.close();
        }
        console.log(`反馈 XSS 与回复/删除交互浏览器回归通过；截图：${output}`);
    } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
