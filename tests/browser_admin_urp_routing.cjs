const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');

const root = path.resolve(__dirname, '..');
const html = fs.readFileSync(path.join(root, 'templates/admin.html'), 'utf8')
    .replace(/{{\s*static_versioned\('([^']+)'\)\s*}}/g, (_, file) => `/static/${file}`)
    .replace(/{%[\s\S]*?%}|{{[\s\S]*?}}/g, '');
const directUrl = 'http://urp.test:8081';
const newUrl = 'http://192.168.16.207:9002/';
const displayUrl = `${directUrl}/<strong>连接</strong>`;

async function checkRouting(browser, width, colorScheme) {
    const context = await browser.newContext({ viewport: { width, height: 900 }, colorScheme });
    try {
        let settings = { transport: 'zerotier', direct_urls: [{ url: directUrl, enabled: true }] };
        let loadError = false;
        let v5vpn;
        let showRoutes = true;
        let recovery = null;
        let routeUrl = displayUrl;
        const probes = [];
        const saves = [];
        await context.route('**/*', async route => {
            const request = route.request();
            const pathname = new URL(request.url()).pathname;
            if (pathname === '/') return route.fulfill({ contentType: 'text/html', body: html });
            if (pathname.startsWith('/static/')) return route.fulfill({ path: root + pathname });
            if (pathname === '/api/admin/urp-routing/recover') {
                assert.equal(request.method(), 'POST');
                assert.equal(request.headers()['x-admin-key'], 'routing-test-key');
                probes.push(request.postDataJSON());
                if (recovery === 'server') {
                    recovery = 'manual';
                    return route.fulfill({ status: 409, json: { success: false, message: '请稍后验证' } });
                }
                recovery = null;
                return route.fulfill({ json: { success: true, message: '线路已恢复' } });
            }
            if (pathname === '/api/admin/urp-routing') {
                assert.equal(request.headers()['x-admin-key'], 'routing-test-key');
                if (request.method() === 'POST') {
                    const body = request.postDataJSON();
                    saves.push(body);
                    if (body.transport === 'v5vpn' && !v5vpn?.online) {
                        return route.fulfill({ status: 400, json: { success: false, message: 'V5VPN 离线或状态已过期，请检查服务后刷新。' } });
                    }
                    settings = body;
                }
                if (loadError) return route.fulfill({ status: 503, json: { success: false, message: '统计暂不可用' } });
                return route.fulfill({ json: {
                    success: true,
                    settings, v5vpn,
                    routes: showRoutes ? [{
                        url: routeUrl, kind: 'direct', status: recovery ? 'quarantined' : 'verified', recovery, in_flight: 1,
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
        await page.goto('https://urp-admin.test/');
        await page.locator('#admin-key').fill('routing-test-key');
        await page.locator('#admin-login-form button[type="submit"]').click();
        await page.locator('#admin-panel').waitFor();
        if (await page.locator('.admin-nav-toggle').isVisible()) await page.locator('.admin-nav-toggle').click();
        await page.getByRole('tab', { name: '系统配置' }).click();

        const table = page.getByRole('table', { name: '线路使用情况' });
        await table.getByText(displayUrl, { exact: true }).waitFor();
        assert.equal(await table.getByText('连接', { exact: true }).count(), 0);
        assert.equal(await table.getByRole('cell', { name: /72/ }).count(), 1);
        assert.equal(await table.getByText('登录已验证', { exact: true }).count(), 1);
        assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false);
        const mode = page.getByLabel('登录模式');
        const active = page.locator('#urp-routing-effective');
        const health = page.locator('#urp-routing-health');
        const save = page.getByRole('button', { name: '保存线路配置' });
        const refresh = page.getByRole('button', { name: '刷新线路用量' });
        assert.deepEqual(await mode.locator('option').evaluateAll(options => options.map(o => o.value)), ['zerotier', 'v5vpn', 'auto']);
        assert.equal(await mode.inputValue(), 'zerotier');
        assert.match(await active.textContent(), /ZeroTier 直连/);
        assert.match(await health.textContent(), /状态未知/);
        v5vpn = { online: true, ports: [9001, 9002, 9003, 9004], latency_ms: 0, checked_at: 1796954400 };
        await mode.selectOption('auto');
        await refresh.click();
        await page.getByText(/V5VPN 服务在线.*9004.*0 ms.*2026/).waitFor();
        assert.equal(await mode.inputValue(), 'auto');
        assert.match(await active.textContent(), /ZeroTier 直连/);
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

        const recover = table.getByRole('button', { name: /验证并恢复/ });
        assert.equal(await recover.count(), 0);
        recovery = 'server';
        await refresh.click();
        await recover.click();
        await page.getByText('请稍后验证', { exact: true }).waitFor();
        assert.deepEqual(probes, [{ url: displayUrl }]);
        assert.equal(await newLine.inputValue(), newUrl);
        await recover.click();
        const dialog = page.getByRole('dialog', { name: '验证并恢复线路' });
        const password = dialog.getByLabel('测试密码');
        await password.fill('test-password');
        await page.keyboard.press('Escape');
        assert.equal(await recover.evaluate(node => document.activeElement === node), true);
        await recover.click();
        assert.equal(await password.inputValue(), '');
        await dialog.getByLabel('专用测试账号').fill('test-account');
        await password.fill('test-password');
        const confirm = dialog.getByRole('button', { name: '验证并恢复' });
        await confirm.click();
        assert.equal(probes.length, 1);
        await dialog.getByRole('checkbox').check();
        assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false);
        if (process.env.URP_ROUTING_SCREENSHOT_DIR) {
            await page.screenshot({ path: path.join(process.env.URP_ROUTING_SCREENSHOT_DIR, `recovery-${width}.png`) });
        }
        await confirm.click();
        await page.getByText('线路已恢复', { exact: true }).waitFor();
        assert.equal(await recover.count(), 0);
        assert.equal(await newLine.inputValue(), newUrl);
        assert.deepEqual(probes[1], {
            url: displayUrl, account: { username: 'test-account', password: 'test-password', allow_http: true },
        });
        recovery = 'manual';
        routeUrl = 'https://urp.test:8443/';
        await refresh.click();
        await recover.click();
        assert.equal(await dialog.getByRole('checkbox').count(), 0);
        assert.equal(await dialog.getByText(/URP_PROBE_ALLOW_HTTP/).isVisible(), false);
        await page.mouse.click(5, 5);
        await dialog.waitFor({ state: 'hidden' });
        assert.equal(probes.length, 2);
        recovery = null;
        loadError = true;
        await refresh.click();
        await page.getByText('统计暂不可用', { exact: false }).waitFor();
        loadError = false;
        showRoutes = false;
        await refresh.click();
        await page.getByText('暂无线路用量', { exact: true }).waitFor();
        assert.equal(await newLine.inputValue(), newUrl);

        v5vpn = { online: false, ports: [], latency_ms: null, checked_at: null };
        await refresh.click();
        await page.getByText('V5VPN 服务离线').waitFor();
        await mode.selectOption('v5vpn');
        await save.click();
        await page.getByText(/V5VPN 离线或状态已过期/).waitFor();
        assert.match(await active.textContent(), /ZeroTier 直连/);
        assert.equal(await mode.inputValue(), 'v5vpn');
        v5vpn = { online: true, ports: [9002], latency_ms: 21, checked_at: 1796954420 };
        for (const [value, label] of [['v5vpn', 'V5VPN 客户端'], ['auto', '自动切换'], ['zerotier', 'ZeroTier 直连']]) {
            await mode.selectOption(value);
            await save.click();
            await page.getByText('线路配置已保存', { exact: true }).waitFor();
            assert.deepEqual(saves.at(-1), {
                transport: value,
                direct_urls: [{ url: directUrl, enabled: false }, { url: newUrl, enabled: true }],
            });
            assert.equal(await mode.inputValue(), value);
            assert.ok((await active.textContent()).includes(label));
            assert.match(await health.textContent(), /V5VPN 服务在线.*9002.*21 ms/);
        }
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
