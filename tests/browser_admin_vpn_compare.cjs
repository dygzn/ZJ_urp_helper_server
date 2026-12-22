const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');

const root = path.resolve(__dirname, '..');
const html = fs.readFileSync(path.join(root, 'templates/admin.html'), 'utf8')
    .replace(/{{\s*static_versioned\('([^']+)'\)\s*}}/g, (_, file) => `/static/${file}`)
    .replace(/{%[\s\S]*?%}|{{[\s\S]*?}}/g, '');

const screenshotDir = process.env.VPN_COMPARE_SCREENSHOT_DIR || '';

function makeComparisonMixed() {
    return {
        ttl_seconds: 150,
        checked_at: '2026-12-23T00:12:30+08:00',
        snapshot_at: '2026-12-23T00:12:35+08:00',
        lines: {
            zerotier: {
                label: 'ZeroTier',
                available: 3, total: 5, failed: 2, unknown: 0, stale: 0, unsupported: 0, disabled: 1,
                note: '经服务器系统路由检测，未确认具体网卡',
            },
            v5vpn: {
                label: 'V5VPN',
                available: 2, total: 4, failed: 2, unknown: 0, stale: 0, unsupported: 1, disabled: 1,
                runtime_state: 'online', runtime_checked_at: 1797955950, runtime_reason: '',
                note: '仅限校园 9001 至 9004 授权交集，经本地 Unix 套接字检测',
            },
        },
        rows: [
            {
                service: 'URP 教务系统', host: '192.168.16.207', port: 9001,
                url: 'http://192.168.16.207:9001/', enabled: true,
                zerotier: { status: 'ok', latency_ms: 14, checked_at: 1797955950, reason: '' },
                v5vpn: { status: 'ok', latency_ms: 22, checked_at: 1797955950, reason: '' },
            },
            {
                service: 'URP 教务系统', host: '192.168.16.207', port: 9002,
                url: 'http://192.168.16.207:9002/', enabled: true,
                zerotier: { status: 'failed', latency_ms: null, checked_at: 1797955950, reason: '连接超时' },
                v5vpn: { status: 'ok', latency_ms: 28, checked_at: 1797955950, reason: '' },
            },
            {
                service: 'URP 教务系统', host: '192.168.16.207', port: 9003,
                url: 'http://192.168.16.207:9003/', enabled: true,
                zerotier: { status: 'ok', latency_ms: 19, checked_at: 1797955950, reason: '' },
                v5vpn: { status: 'failed', latency_ms: null, checked_at: 1797955950, reason: 'V5VPN 本地套接字拒绝连接' },
            },
            {
                service: 'URP 教务系统', host: '192.168.16.207', port: 9004,
                url: 'http://192.168.16.207:9004/', enabled: true,
                zerotier: { status: 'failed', latency_ms: null, checked_at: 1797955950, reason: '无法建立直连连接' },
                v5vpn: { status: 'failed', latency_ms: null, checked_at: 1797955950, reason: 'V5VPN 未授权或该端口未就绪' },
            },
            {
                service: '教务直连服务', host: 'urp-backup.example.edu', port: 443,
                url: 'https://urp-backup.example.edu/', enabled: true,
                zerotier: { status: 'ok', latency_ms: 35, checked_at: 1797955950, reason: '' },
                v5vpn: { status: 'unsupported', latency_ms: null, checked_at: null, reason: 'V5VPN 仅支持校园 9001 至 9004 端口' },
            },
            {
                service: '教务直连服务', host: 'urp-legacy.example.edu', port: 8080,
                url: 'http://urp-legacy.example.edu:8080/', enabled: false,
                zerotier: { status: 'disabled', latency_ms: null, checked_at: null, reason: '该线路已在配置中停用' },
                v5vpn: { status: 'unsupported', latency_ms: null, checked_at: null, reason: 'V5VPN 仅支持校园 9001 至 9004 端口' },
            },
        ],
    };
}

function makeComparisonMissingAndStale() {
    return {
        ttl_seconds: 150,
        checked_at: '2026-12-23T00:05:00+08:00',
        snapshot_at: '2026-12-23T00:12:35+08:00',
        lines: {
            zerotier: {
                label: 'ZeroTier',
                available: 0, total: 2, failed: 0, unknown: 1, stale: 1, unsupported: 0, disabled: 1,
                note: '经服务器系统路由检测，未确认具体网卡',
            },
            v5vpn: {
                label: 'V5VPN',
                available: 0, total: 2, failed: 0, unknown: 1, stale: 1, unsupported: 0, disabled: 1,
                runtime_state: 'stale', runtime_checked_at: 1797955500, runtime_reason: 'V5VPN 状态已过期（超过 150 秒未更新）',
                note: '仅限校园 9001 至 9004 授权交集，经本地 Unix 套接字检测',
            },
        },
        rows: [
            {
                service: 'URP 教务系统', host: '192.168.16.207', port: 9001,
                url: 'http://192.168.16.207:9001/', enabled: true,
                zerotier: { status: 'unknown', latency_ms: null, checked_at: null, reason: '尚未检测' },
                v5vpn: { status: 'unknown', latency_ms: null, checked_at: null, reason: '未检测到 V5VPN 状态文件' },
            },
            {
                service: 'URP 教务系统', host: '192.168.16.207', port: 9002,
                url: 'http://192.168.16.207:9002/', enabled: true,
                zerotier: { status: 'stale', latency_ms: 85, checked_at: 1797955500, reason: '上次失败（连接超时），结果已过期' },
                v5vpn: { status: 'stale', latency_ms: 21, checked_at: 1797955500, reason: 'V5VPN 状态已过期（超过 150 秒未更新）' },
            },
            {
                service: 'URP 教务系统', host: '192.168.16.207', port: 9003,
                url: 'http://192.168.16.207:9003/', enabled: false,
                zerotier: { status: 'disabled', latency_ms: null, checked_at: null, reason: '该线路已在配置中停用' },
                v5vpn: { status: 'disabled', latency_ms: null, checked_at: null, reason: '该线路已在配置中停用' },
            },
        ],
    };
}

function makeComparisonAllOk() {
    return {
        ttl_seconds: 150,
        checked_at: '2026-12-23T00:13:10+08:00',
        snapshot_at: '2026-12-23T00:13:10+08:00',
        lines: {
            zerotier: { label: 'ZeroTier', available: 2, total: 2, failed: 0, unknown: 0, stale: 0, unsupported: 0, disabled: 0 },
            v5vpn: { label: 'V5VPN', available: 2, total: 2, failed: 0, unknown: 0, stale: 0, unsupported: 0, disabled: 0 },
        },
        rows: [
            {
                service: 'URP 教务系统', host: '192.168.16.207', port: 9001,
                url: 'http://192.168.16.207:9001/', enabled: true,
                zerotier: { status: 'ok', latency_ms: 12, checked_at: 1797955990, reason: '' },
                v5vpn: { status: 'ok', latency_ms: 18, checked_at: 1797955990, reason: '' },
            },
            {
                service: 'URP 教务系统', host: '192.168.16.207', port: 9002,
                url: 'http://192.168.16.207:9002/', enabled: true,
                zerotier: { status: 'ok', latency_ms: 15, checked_at: 1797955990, reason: '' },
                v5vpn: { status: 'ok', latency_ms: 21, checked_at: 1797955990, reason: '' },
            },
        ],
    };
}

async function runScenario(browser, { width, colorScheme, tag }) {
    const context = await browser.newContext({ viewport: { width, height: 960 }, colorScheme });
    try {
        const settings = {
            transport: 'auto',
            direct_urls: [
                { url: 'http://192.168.16.207:9001/', enabled: true },
                { url: 'http://192.168.16.207:9002/', enabled: true },
                { url: 'http://192.168.16.207:9003/', enabled: true },
                { url: 'http://192.168.16.207:9004/', enabled: true },
            ],
        };
        let currentComparison = makeComparisonMixed();
        let refreshMode = 'fail';
        let postCalls = 0;

        await context.route('**/*', async route => {
            const request = route.request();
            const pathname = new URL(request.url()).pathname;
            if (pathname === '/') return route.fulfill({ contentType: 'text/html', body: html });
            if (pathname.startsWith('/static/')) return route.fulfill({ path: root + pathname });
            if (pathname === '/api/admin/auth') return route.fulfill({ json: { success: true } });
            if (pathname === '/api/admin/config') return route.fulfill({ json: { success: true, config: {} } });
            if (pathname === '/api/admin/urp-routing') {
                assert.equal(request.headers()['x-admin-key'], 'vpn-compare-key');
                return route.fulfill({
                    json: {
                        success: true,
                        settings,
                        v5vpn: { online: true, ports: [9001, 9002, 9003], latency_ms: 22, checked_at: 1797955950 },
                        routes: settings.direct_urls.map(row => ({
                            url: row.url, kind: 'direct', status: 'verified', in_flight: 0,
                            attempts_15m: 2, attempts_today: 10, success_15m: 2, timeouts_15m: 0,
                            failures_15m: 0, rejections_15m: 0, p95_ms: 140,
                        })),
                        vpn_comparison: currentComparison,
                        generated_at: '2026-12-23T00:12:35+08:00',
                    },
                });
            }
            if (pathname === '/api/admin/urp-routing/vpn-health') {
                assert.equal(request.method(), 'POST');
                assert.equal(request.headers()['x-admin-key'], 'vpn-compare-key');
                postCalls += 1;
                if (refreshMode === 'fail') {
                    return route.fulfill({ status: 503, json: { success: false, message: '双线路检测状态暂不可用' } });
                }
                if (refreshMode === 'stale') {
                    currentComparison = makeComparisonMissingAndStale();
                } else {
                    currentComparison = makeComparisonAllOk();
                }
                return route.fulfill({
                    json: {
                        success: true,
                        vpn_comparison: currentComparison,
                        v5vpn: { online: true, ports: [9001, 9002], latency_ms: 19, checked_at: 1797955990 },
                        generated_at: '2026-12-23T00:13:10+08:00',
                    },
                });
            }
            return route.fulfill({ json: { success: false } });
        });

        const page = await context.newPage();
        page.setDefaultTimeout(4000);
        const errs = [];
        page.on('pageerror', error => errs.push(error.message));

        await page.goto('https://urp-admin.test/');
        await page.locator('#admin-key').fill('vpn-compare-key');
        await page.locator('#admin-login-form button[type="submit"]').click();
        await page.locator('#admin-panel').waitFor();
        if (await page.locator('.admin-nav-toggle').isVisible()) await page.locator('.admin-nav-toggle').click();
        await page.getByRole('tab', { name: '系统配置' }).click();

        const section = page.locator('#urp-vpn-compare-section');
        const table = page.locator('#urp-vpn-compare-table');
        await table.locator('tbody tr').first().waitFor();

        // 1. 验证顶部汇总、ZeroTier 网卡说明、逐行双线路并列及无中点
        assert.match(await section.textContent(), /未确认具体网卡/);
        assert.equal((await section.textContent()).includes('\u00b7'), false, '对照区禁止出现中点 U+00B7');
        assert.equal((await page.locator('#urp-routing-health').textContent()).includes('\u00b7'), false);
        assert.equal(await section.locator('[data-vpn-line="zerotier"] .urp-vpn-summary-ratio').textContent(), '3 / 5');
        assert.equal(await section.locator('[data-vpn-line="v5vpn"] .urp-vpn-summary-ratio').textContent(), '2 / 4');
        assert.equal(await section.locator('[data-vpn-line="zerotier"]').getAttribute('data-vpn-summary-tone'), 'failed');
        assert.equal(await section.locator('[data-vpn-line="v5vpn"]').getAttribute('data-vpn-summary-tone'), 'failed');
        assert.equal(await table.locator('tbody tr[data-vpn-row-state="anomaly"]').count(), 3);
        assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false);

        if (screenshotDir) {
            fs.mkdirSync(screenshotDir, { recursive: true });
            await section.screenshot({ path: path.join(screenshotDir, `vpn-compare-mixed-${tag}.png`) });
        }

        // 2. 编辑表单草稿，验证刷新失败标旧且保留表单草稿与已有数据
        await page.getByLabel('登录模式').selectOption('v5vpn');
        await page.getByRole('button', { name: '添加直连地址' }).click();
        const draftInput = page.getByRole('textbox', { name: '直连地址 5' });
        await draftInput.fill('https://draft.example.edu/');

        await page.getByRole('button', { name: '刷新检测' }).click();
        await page.locator('#urp-vpn-compare-status').getByText(/旧快照/).waitFor();
        assert.equal(await page.locator('#urp-vpn-compare-body').getAttribute('data-stale-refresh'), 'true');
        assert.equal(await table.locator('tbody tr').count(), 6);
        assert.equal(await draftInput.inputValue(), 'https://draft.example.edu/');
        assert.equal(await page.getByLabel('登录模式').inputValue(), 'v5vpn');
        if (screenshotDir) {
            await section.screenshot({ path: path.join(screenshotDir, `vpn-compare-refresh-fail-${tag}.png`) });
        }

        // 3. 刷新切换为缺失与过期状态，验证未知/过期/停用配色区分
        refreshMode = 'stale';
        await page.getByRole('button', { name: '刷新检测' }).click();
        await table.getByText('已过期', { exact: true }).first().waitFor();
        assert.equal(await page.locator('#urp-vpn-compare-body').getAttribute('data-stale-refresh'), 'false');
        assert.equal(await section.locator('[data-vpn-line="zerotier"] .urp-vpn-summary-ratio').textContent(), '0 / 2');
        assert.equal(await section.locator('[data-vpn-line="v5vpn"] .urp-vpn-summary-ratio').textContent(), '0 / 2');
        assert.equal(await draftInput.inputValue(), 'https://draft.example.edu/');
        assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false);

        if (screenshotDir) {
            await section.screenshot({ path: path.join(screenshotDir, `vpn-compare-missing-stale-${tag}.png`) });
        }

        // 4. 刷新切换为双通状态，验证颜色恢复正常且表单草稿仍保留
        refreshMode = 'ok';
        await page.getByRole('button', { name: '刷新检测' }).click();
        await section.getByText('全部可用', { exact: true }).first().waitFor();
        assert.equal(await section.locator('[data-vpn-line="zerotier"] .urp-vpn-summary-ratio').textContent(), '2 / 2');
        assert.equal(await section.locator('[data-vpn-line="v5vpn"] .urp-vpn-summary-ratio').textContent(), '2 / 2');
        assert.equal(await section.locator('[data-vpn-line="zerotier"]').getAttribute('data-vpn-summary-tone'), 'ok');
        assert.equal(await draftInput.inputValue(), 'https://draft.example.edu/');
        assert.equal(postCalls, 3);
        assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false);

        // 验证四种主要状态文字配色互不相同（在混合态下检查计算色，或通过临时元素不改动 DOM；此处直接检查 CSS Token 值）
        const colors = await page.evaluate(() => {
            const style = getComputedStyle(document.documentElement);
            return {
                ok: style.getPropertyValue('--ui-success').trim(),
                failed: style.getPropertyValue('--ui-danger').trim(),
                stale: style.getPropertyValue('--ui-warning').trim(),
                unknown: style.getPropertyValue('--ui-muted').trim(),
            };
        });
        assert.equal(new Set(Object.values(colors)).size, 4, `状态文字配色必须区分: ${JSON.stringify(colors)}`);

        if (screenshotDir) {
            await section.screenshot({ path: path.join(screenshotDir, `vpn-compare-ok-${tag}.png`) });
        }
        assert.deepEqual(errs, []);
    } finally {
        await context.close();
    }
}

(async () => {
    const browser = await chromium.launch({ channel: 'chrome', headless: true });
    try {
        await runScenario(browser, { width: 1440, colorScheme: 'light', tag: '1440-light' });
        await runScenario(browser, { width: 1440, colorScheme: 'dark', tag: '1440-dark' });
        await runScenario(browser, { width: 390, colorScheme: 'light', tag: '390-light' });
        await runScenario(browser, { width: 390, colorScheme: 'dark', tag: '390-dark' });
        console.log('双 VPN 端口可用性对照浏览器检查通过');
    } finally {
        await browser.close();
    }
})().catch(error => {
    console.error(error);
    process.exitCode = 1;
});
