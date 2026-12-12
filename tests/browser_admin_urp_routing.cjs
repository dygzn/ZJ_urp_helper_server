const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');

const root = path.resolve(__dirname, '..');
const html = fs.readFileSync(path.join(root, 'templates/admin.html'), 'utf8')
    .replace(/{{\s*static_versioned\('([^']+)'\)\s*}}/g, (_, file) => `/static/${file}`)
    .replace(/{%[\s\S]*?%}|{{[\s\S]*?}}/g, '');
const directUrl = 'http://urp.test:8081';
const newUrl = 'http://urp.test:8082';
const vpnUrl = 'https://vpn.urp.test';
const displayUrl = `${directUrl}/<strong>连接</strong>`;

async function checkRouting(browser, width, colorScheme) {
    const context = await browser.newContext({ viewport: { width, height: 900 }, colorScheme });
    try {
        let settings = { mode: 'direct', direct_urls: [{ url: directUrl, enabled: true }], vpn_url: vpnUrl };
        let loadError = false;
        let showRoutes = true;
        const saves = [];
        await context.route('**/*', async route => {
            const request = route.request();
            const pathname = new URL(request.url()).pathname;
            if (pathname === '/') return route.fulfill({ contentType: 'text/html', body: html });
            if (pathname.startsWith('/static/')) return route.fulfill({ path: root + pathname });
            if (pathname === '/api/admin/urp-routing') {
                assert.equal(request.headers()['x-admin-key'], 'routing-test-key');
                if (request.method() === 'POST') {
                    settings = request.postDataJSON();
                    saves.push(settings);
                }
                if (loadError) return route.fulfill({ status: 503, json: { success: false, message: '统计暂不可用' } });
                return route.fulfill({ json: {
                    success: true,
                    settings,
                    routes: showRoutes ? [{
                        url: displayUrl, kind: 'direct', status: 'verified', in_flight: 1,
                        attempts_15m: 3, attempts_today: 72, success_15m: 2, timeouts_15m: 0,
                        failures_15m: 0, rejections_15m: 1, p95_ms: 200,
                    }] : [],
                    generated_at: '2026-12-11T02:00:00Z',
                } });
            }
            if (pathname === '/api/admin/auth') return route.fulfill({ json: { success: true } });
            if (pathname === '/api/admin/config') return route.fulfill({ json: { success: true, config: {} } });
            return route.fulfill({ json: { success: false } });
        });

        const page = await context.newPage();
        page.setDefaultTimeout(4000);
        const errs = [];
        page.on('pageerror', error => errs.push(error.message));
        await page.goto('http://urp-admin.test/');
        await page.locator('#admin-key').fill('routing-test-key');
        await page.locator('#admin-login-form button[type="submit"]').click();
        await page.locator('#admin-panel').waitFor();
        if (await page.locator('.admin-nav-toggle').isVisible()) await page.locator('.admin-nav-toggle').click();
        await page.getByRole('tab', { name: '系统配置' }).click();

        const table = page.getByRole('table', { name: '线路使用情况' });
        await table.getByText(displayUrl, { exact: true }).waitFor();
        assert.equal(await table.getByText('连接', { exact: true }).count(), 0);
        assert.equal(await table.getByRole('cell', { name: /72/ }).count(), 1);
        assert.equal(await table.getByText('登录及数据均已验证', { exact: true }).count(), 1);
        assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false);
        if (process.env.URP_ROUTING_SCREENSHOT_DIR) {
            const output = process.env.URP_ROUTING_SCREENSHOT_DIR;
            fs.mkdirSync(output, { recursive: true });
            await page.locator('#tab-config > .config-container').screenshot({
                path: path.join(output, `admin-routing-${width}.png`),
            });
        }
        await page.getByRole('button', { name: '添加直连地址' }).click();
        const newLine = page.getByRole('textbox', { name: '直连地址 2' });
        assert.equal(await newLine.evaluate(node => node === document.activeElement), true);
        await newLine.fill(newUrl);
        await page.getByRole('checkbox', { name: '启用直连地址 1' }).uncheck();

        const refresh = page.getByRole('button', { name: '刷新线路用量' });
        loadError = true;
        await refresh.click();
        await page.getByText('统计暂不可用', { exact: false }).waitFor();
        loadError = false;
        showRoutes = false;
        await refresh.click();
        await page.getByText('暂无线路用量', { exact: true }).waitFor();
        assert.equal(await newLine.inputValue(), newUrl);

        await page.getByLabel('登录模式').selectOption('vpn');
        await page.getByRole('button', { name: '保存线路配置' }).click();
        await page.getByText('线路配置已保存', { exact: true }).waitFor();
        assert.deepEqual(saves, [{
            mode: 'vpn',
            direct_urls: [{ url: directUrl, enabled: false }, { url: newUrl, enabled: true }],
            vpn_url: vpnUrl,
        }]);
        await page.getByRole('button', { name: '移除直连地址 2' }).click();
        assert.equal(await page.getByRole('textbox', { name: '直连地址 2' }).count(), 0);
        assert.deepEqual(errs, []);
    } finally {
        await context.close();
    }
}

(async () => {
    const browser = await chromium.launch({ channel: 'chrome', headless: true });
    try {
        await checkRouting(browser, 1440, 'light');
        await checkRouting(browser, 390, 'dark');
        console.log('后台线路管理浏览器检查通过');
    } finally {
        await browser.close();
    }
})().catch(error => {
    console.error(error);
    process.exitCode = 1;
});
