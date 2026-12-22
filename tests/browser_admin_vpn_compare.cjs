const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');

const root = path.resolve(__dirname, '..');
const html = fs.readFileSync(path.join(root, 'templates/admin.html'), 'utf8')
    .replace(/{{\s*static_versioned\('([^']+)'\)\s*}}/g, (_, file) => `/static/${file}`)
    .replace(/{%[\s\S]*?%}|{{[\s\S]*?}}/g, '');

const screenshotDir = process.env.VPN_COMPARE_SCREENSHOT_DIR || '';
const BASE_TS = 1797955950; // 2026-12-23T00:12:30+08:00
const SNAPSHOT_ISO = '2026-12-23T00:12:35+08:00';
const SNAPSHOT_MS = Date.parse(SNAPSHOT_ISO);

function summarize(rows, key, label, extra = {}) {
    const counts = { available: 0, total: 0, failed: 0, unknown: 0, stale: 0, unsupported: 0, disabled: 0 };
    for (const row of rows) {
        const status = row[key].status;
        if (status === 'disabled') counts.disabled += 1;
        else if (status === 'unsupported') counts.unsupported += 1;
        else {
            counts.total += 1;
            if (status === 'ok') counts.available += 1;
            else if (status === 'failed') counts.failed += 1;
            else if (status === 'stale') counts.stale += 1;
            else counts.unknown += 1;
        }
    }
    return { label, ...counts, ...extra };
}

function makeComparison(rows, { checkedAt = '2026-12-23T00:12:30+08:00', snapshotAt = SNAPSHOT_ISO, v5Extra = {} } = {}) {
    return {
        ttl_seconds: 150,
        checked_at: checkedAt,
        snapshot_at: snapshotAt,
        lines: {
            zerotier: summarize(rows, 'zerotier', 'ZeroTier', { note: '经服务器系统路由检测，未确认具体网卡' }),
            v5vpn: summarize(rows, 'v5vpn', 'V5VPN', {
                runtime_state: 'online',
                runtime_checked_at: BASE_TS,
                runtime_reason: '',
                note: '仅限校园 9001 至 9004 授权交集，经本地 Unix 套接字检测',
                ...v5Extra,
            }),
        },
        rows,
    };
}

function makeComparisonMixed() {
    const rows = [
        {
            service: 'URP 教务系统', host: '192.168.16.207', port: 9001,
            url: 'http://192.168.16.207:9001/', enabled: true,
            zerotier: { status: 'ok', latency_ms: 14, checked_at: BASE_TS, reason: '' },
            v5vpn: { status: 'ok', latency_ms: 22, checked_at: BASE_TS, runtime_checked_at: BASE_TS, reason: '' },
        },
        {
            service: 'URP 教务系统', host: '192.168.16.207', port: 9002,
            url: 'http://192.168.16.207:9002/', enabled: true,
            zerotier: { status: 'failed', latency_ms: null, checked_at: BASE_TS, reason: '连接超时' },
            v5vpn: { status: 'ok', latency_ms: 28, checked_at: BASE_TS, runtime_checked_at: BASE_TS, reason: '' },
        },
        {
            service: 'URP 教务系统', host: '192.168.16.207', port: 9003,
            url: 'http://192.168.16.207:9003/', enabled: true,
            zerotier: { status: 'ok', latency_ms: 19, checked_at: BASE_TS, reason: '' },
            v5vpn: { status: 'failed', latency_ms: null, checked_at: BASE_TS, runtime_checked_at: BASE_TS, reason: 'V5VPN 本地套接字拒绝连接' },
        },
        {
            service: 'URP 教务系统', host: '192.168.16.207', port: 9004,
            url: 'http://192.168.16.207:9004/', enabled: true,
            zerotier: { status: 'failed', latency_ms: null, checked_at: BASE_TS, reason: '无法建立直连连接' },
            v5vpn: { status: 'failed', latency_ms: null, checked_at: null, runtime_checked_at: BASE_TS, reason: 'V5VPN 未授权或该端口未就绪' },
        },
        {
            service: '教务直连服务', host: 'urp-backup.example.edu', port: 443,
            url: 'https://urp-backup.example.edu/', enabled: true,
            zerotier: { status: 'ok', latency_ms: 35, checked_at: BASE_TS, reason: '' },
            v5vpn: { status: 'unsupported', latency_ms: null, checked_at: null, runtime_checked_at: null, reason: 'V5VPN 仅支持校园 9001 至 9004 端口' },
        },
        {
            service: '教务直连服务', host: 'urp-legacy.example.edu', port: 8080,
            url: 'http://urp-legacy.example.edu:8080/', enabled: false,
            zerotier: { status: 'disabled', latency_ms: null, checked_at: null, reason: '该线路已在配置中停用' },
            v5vpn: { status: 'unsupported', latency_ms: null, checked_at: null, runtime_checked_at: null, reason: 'V5VPN 仅支持校园 9001 至 9004 端口' },
        },
    ];
    return makeComparison(rows);
}

function makeComparisonFourPort() {
    const rows = [
        {
            service: 'URP 教务系统', host: '192.168.16.207', port: 9001,
            url: 'http://192.168.16.207:9001/', enabled: true,
            zerotier: { status: 'ok', latency_ms: 14, checked_at: BASE_TS, reason: '' },
            v5vpn: { status: 'ok', latency_ms: 22, checked_at: BASE_TS, runtime_checked_at: BASE_TS, reason: '' },
        },
        {
            service: 'URP 教务系统', host: '192.168.16.207', port: 9002,
            url: 'http://192.168.16.207:9002/', enabled: true,
            zerotier: { status: 'failed', latency_ms: null, checked_at: BASE_TS, reason: '连接超时' },
            v5vpn: { status: 'ok', latency_ms: 28, checked_at: BASE_TS, runtime_checked_at: BASE_TS, reason: '' },
        },
        {
            service: 'URP 教务系统', host: '192.168.16.207', port: 9003,
            url: 'http://192.168.16.207:9003/', enabled: true,
            zerotier: { status: 'ok', latency_ms: 19, checked_at: BASE_TS, reason: '' },
            v5vpn: { status: 'failed', latency_ms: null, checked_at: BASE_TS, runtime_checked_at: BASE_TS, reason: 'V5VPN 本地套接字拒绝连接' },
        },
        {
            service: 'URP 教务系统', host: '192.168.16.207', port: 9004,
            url: 'http://192.168.16.207:9004/', enabled: true,
            zerotier: { status: 'failed', latency_ms: null, checked_at: BASE_TS, reason: '无法建立直连连接' },
            v5vpn: { status: 'failed', latency_ms: null, checked_at: null, runtime_checked_at: BASE_TS, reason: 'V5VPN 未授权或该端口未就绪' },
        },
    ];
    return makeComparison(rows);
}

function makeComparisonDisabled(directUrls) {
    const rows = directUrls.map(item => ({
        service: 'URP 教务系统',
        host: new URL(item.url).hostname,
        port: Number(new URL(item.url).port),
        url: item.url,
        enabled: false,
        zerotier: { status: 'disabled', latency_ms: null, checked_at: null, reason: '该线路已在配置中停用' },
        v5vpn: { status: 'disabled', latency_ms: null, checked_at: null, runtime_checked_at: null, reason: '该线路已在配置中停用' },
    }));
    return makeComparison(rows, { checkedAt: null });
}

function makeComparisonMissingAndStale() {
    const rows = [
        {
            service: 'URP 教务系统', host: '192.168.16.207', port: 9001,
            url: 'http://192.168.16.207:9001/', enabled: true,
            zerotier: { status: 'unknown', latency_ms: null, checked_at: null, reason: '尚未检测' },
            v5vpn: { status: 'unknown', latency_ms: null, checked_at: null, runtime_checked_at: null, reason: '未检测到 V5VPN 状态文件' },
        },
        {
            service: 'URP 教务系统', host: '192.168.16.207', port: 9002,
            url: 'http://192.168.16.207:9002/', enabled: true,
            zerotier: { status: 'stale', latency_ms: 85, checked_at: 1797955500, reason: '上次失败（连接超时），结果已过期' },
            v5vpn: { status: 'stale', latency_ms: 21, checked_at: 1797955400, runtime_checked_at: 1797955500, reason: 'V5VPN 状态已过期（超过 150 秒未更新）' },
        },
        {
            service: 'URP 教务系统', host: '192.168.16.207', port: 9003,
            url: 'http://192.168.16.207:9003/', enabled: false,
            zerotier: { status: 'disabled', latency_ms: null, checked_at: null, reason: '该线路已在配置中停用' },
            v5vpn: { status: 'disabled', latency_ms: null, checked_at: null, runtime_checked_at: null, reason: '该线路已在配置中停用' },
        },
    ];
    return makeComparison(rows, {
        checkedAt: '2026-12-23T00:05:00+08:00',
        v5Extra: { runtime_state: 'stale', runtime_checked_at: 1797955500, runtime_reason: 'V5VPN 状态已过期（超过 150 秒未更新）' },
    });
}

function makeComparisonAllOk() {
    const rows = [
        {
            service: 'URP 教务系统', host: '192.168.16.207', port: 9001,
            url: 'http://192.168.16.207:9001/', enabled: true,
            zerotier: { status: 'ok', latency_ms: 12, checked_at: 1797955990, reason: '' },
            v5vpn: { status: 'ok', latency_ms: 18, checked_at: 1797955990, runtime_checked_at: 1797955990, reason: '' },
        },
        {
            service: 'URP 教务系统', host: '192.168.16.207', port: 9002,
            url: 'http://192.168.16.207:9002/', enabled: true,
            zerotier: { status: 'ok', latency_ms: 15, checked_at: 1797955990, reason: '' },
            v5vpn: { status: 'ok', latency_ms: 21, checked_at: 1797955990, runtime_checked_at: 1797955990, reason: '' },
        },
    ];
    return makeComparison(rows, {
        checkedAt: '2026-12-23T00:13:10+08:00',
        snapshotAt: '2026-12-23T00:13:10+08:00',
        v5Extra: { runtime_checked_at: 1797955990 },
    });
}

async function openConfigTab(page, key = 'vpn-compare-key') {
    await page.goto('https://urp-admin.test/');
    await page.locator('#admin-key').fill(key);
    await page.locator('#admin-login-form button[type="submit"]').click();
    await page.locator('#admin-panel').waitFor();
    if (await page.locator('.admin-nav-toggle').isVisible()) await page.locator('.admin-nav-toggle').click();
    await page.getByRole('tab', { name: '系统配置' }).click();
}

async function runCoreScenarios(browser, { width, colorScheme, tag }) {
    const context = await browser.newContext({ viewport: { width, height: 960 }, colorScheme });
    try {
        const settings = {
            transport: 'auto',
            direct_urls: [
                { url: 'http://192.168.16.207:9001/', enabled: true },
                { url: 'http://192.168.16.207:9002/', enabled: true },
                { url: 'http://192.168.16.207:9003/', enabled: true },
                { url: 'http://192.168.16.207:9004/', enabled: true },
                { url: 'https://urp-backup.example.edu/', enabled: true },
                { url: 'http://urp-legacy.example.edu:8080/', enabled: false },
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
                        v5vpn: { online: true, ports: [9001, 9002, 9003], latency_ms: 22, checked_at: BASE_TS },
                        routes: settings.direct_urls.map(row => ({
                            url: row.url, kind: 'direct', status: row.enabled ? 'verified' : 'disabled', in_flight: 0,
                            attempts_15m: 2, attempts_today: 10, success_15m: 2, timeouts_15m: 0,
                            failures_15m: 0, rejections_15m: 0, p95_ms: 140,
                        })),
                        vpn_comparison: currentComparison,
                        generated_at: SNAPSHOT_ISO,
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
        await page.clock.install({ time: SNAPSHOT_MS });

        await openConfigTab(page);

        const section = page.locator('#urp-vpn-compare-section');
        const table = page.locator('#urp-vpn-compare-table');
        await table.locator('tbody tr').first().waitFor();

        // 1. 核对混合态汇总与行明细严格一致（V5：2/4、失败2、不支持2、已停用0）
        assert.match(await section.textContent(), /未确认具体网卡/);
        assert.equal((await section.textContent()).includes('\u00b7'), false, '对照区禁止出现中点 U+00B7');
        assert.equal((await page.locator('#urp-routing-health').textContent()).includes('\u00b7'), false);
        assert.equal(await section.locator('[data-vpn-line="zerotier"] .urp-vpn-summary-ratio').textContent(), '3 / 5');
        assert.equal(await section.locator('[data-vpn-line="v5vpn"] .urp-vpn-summary-ratio').textContent(), '2 / 4');
        assert.match(await section.locator('[data-vpn-line="v5vpn"]').textContent(), /不支持 2/);
        assert.equal(await table.locator('tbody tr[data-vpn-row-state="anomaly"]').count(), 3);
        assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false);

        if (screenshotDir) {
            fs.mkdirSync(screenshotDir, { recursive: true });
            await section.screenshot({ path: path.join(screenshotDir, `vpn-compare-mixed-${tag}.png`) });
        }

        // 2. 编辑表单草稿，验证刷新失败标旧且保留表单草稿与已有数据
        await page.getByLabel('登录模式').selectOption('v5vpn');
        await page.getByRole('button', { name: '添加直连地址' }).click();
        const draftInput = page.getByRole('textbox', { name: '直连地址 7' });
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

        // 3. 缺失与过期态（检验 V5 端口检测时间与服务状态时间分开展示）
        refreshMode = 'stale';
        // 允许非匹配配置演示场景：更新期望配置前先把表单还原为默认刷新路径，单独测试缺失过期态在下一个场景。
        // 这里保持 settings 匹配的 3 行对比需要先确认：因为 expectedConfigKey 会拦截不匹配配置的迟到响应！
        // 因此下面专门用独立场景验证缺失过期、自动过期和并发竞态！
        assert.equal(postCalls, 1);
        assert.deepEqual(errs, []);
    } finally {
        await context.close();
    }
}

async function runExpiryAndRaceScenarios(browser, { width, colorScheme, tag }) {
    const context = await browser.newContext({ viewport: { width, height: 960 }, colorScheme });
    try {
        let settings = {
            transport: 'zerotier',
            direct_urls: [
                { url: 'http://192.168.16.207:9001/', enabled: true },
                { url: 'http://192.168.16.207:9002/', enabled: true },
                { url: 'http://192.168.16.207:9003/', enabled: true },
                { url: 'http://192.168.16.207:9004/', enabled: true },
            ],
        };
        let currentComparison = makeComparisonFourPort();
        let saveNullComparison = false;
        let holdProbeResolve = null;
        let probeStartedResolve = null;
        const probeStarted = new Promise(resolve => { probeStartedResolve = resolve; });
        let routingGetCount = 0;
        let vpnHealthPostCount = 0;

        await context.route('**/*', async route => {
            const request = route.request();
            const pathname = new URL(request.url()).pathname;
            if (pathname === '/') return route.fulfill({ contentType: 'text/html', body: html });
            if (pathname.startsWith('/static/')) return route.fulfill({ path: root + pathname });
            if (pathname === '/api/admin/auth') return route.fulfill({ json: { success: true } });
            if (pathname === '/api/admin/config') return route.fulfill({ json: { success: true, config: {} } });
            if (pathname === '/api/admin/urp-routing') {
                if (request.method() === 'POST') {
                    settings = request.postDataJSON();
                    currentComparison = makeComparisonDisabled(settings.direct_urls);
                    return route.fulfill({
                        json: {
                            success: true,
                            settings,
                            v5vpn: { online: true, ports: [9001, 9002, 9003], latency_ms: 22, checked_at: BASE_TS },
                            routes: settings.direct_urls.map(row => ({
                                url: row.url, kind: 'direct', status: row.enabled ? 'verified' : 'disabled', in_flight: 0,
                                attempts_15m: 0, attempts_today: 0, success_15m: 0, timeouts_15m: 0,
                                failures_15m: 0, rejections_15m: 0, p95_ms: null,
                            })),
                            vpn_comparison: saveNullComparison ? null : currentComparison,
                            ...(saveNullComparison ? { vpn_comparison_error: '双线路对照状态暂不可用，请稍后刷新。' } : {}),
                            generated_at: SNAPSHOT_ISO,
                        },
                    });
                }
                routingGetCount += 1;
                return route.fulfill({
                    json: {
                        success: true,
                        settings,
                        v5vpn: { online: true, ports: [9001, 9002, 9003], latency_ms: 22, checked_at: BASE_TS },
                        routes: settings.direct_urls.map(row => ({
                            url: row.url, kind: 'direct', status: row.enabled ? 'verified' : 'disabled', in_flight: 0,
                            attempts_15m: 0, attempts_today: 0, success_15m: 0, timeouts_15m: 0,
                            failures_15m: 0, rejections_15m: 0, p95_ms: null,
                        })),
                        vpn_comparison: currentComparison,
                        generated_at: SNAPSHOT_ISO,
                    },
                });
            }
            if (pathname === '/api/admin/urp-routing/vpn-health') {
                vpnHealthPostCount += 1;
                probeStartedResolve?.();
                const staleProbePayload = makeComparisonFourPort();
                await new Promise(resolve => { holdProbeResolve = resolve; });
                return route.fulfill({
                    json: {
                        success: true,
                        vpn_comparison: staleProbePayload,
                        v5vpn: { online: true, ports: [9001, 9002, 9003], latency_ms: 22, checked_at: BASE_TS },
                        generated_at: SNAPSHOT_ISO,
                    },
                });
            }
            return route.fulfill({ json: { success: false } });
        });

        const page = await context.newPage();
        page.setDefaultTimeout(5000);
        const errs = [];
        page.on('pageerror', error => errs.push(error.message));
        await page.clock.install({ time: SNAPSHOT_MS });

        await openConfigTab(page);

        const section = page.locator('#urp-vpn-compare-section');
        const table = page.locator('#urp-vpn-compare-table');
        await table.locator('tbody tr').first().waitFor();

        // ===== 回归 1（P1）：页面不刷新经过 151 秒，4 格绿灯和两条 2/4 汇总必须自动过期 =====
        assert.equal(await table.locator('td[data-vpn-status="ok"]').count(), 4);
        assert.equal(await table.locator('td[data-vpn-status="stale"]').count(), 0);
        assert.equal(await section.locator('[data-vpn-line="zerotier"] .urp-vpn-summary-ratio').textContent(), '2 / 4');
        assert.equal(await section.locator('[data-vpn-line="v5vpn"] .urp-vpn-summary-ratio').textContent(), '2 / 4');

        const getsBefore = routingGetCount;
        const postsBefore = vpnHealthPostCount;
        await page.clock.fastForward(151_000);

        assert.equal(routingGetCount, getsBefore, '自动过期不应发起额外 GET');
        assert.equal(vpnHealthPostCount, postsBefore, '自动过期不应自动发起网络探测 POST');
        assert.equal(await table.locator('td[data-vpn-status="ok"]').count(), 0, '151 秒后不得残留绿灯');
        assert.equal(await table.locator('td[data-vpn-status="stale"]').count(), 8, '4 端口双线路均应转为已过期');
        assert.equal(await section.locator('[data-vpn-line="zerotier"] .urp-vpn-summary-ratio').textContent(), '0 / 4');
        assert.equal(await section.locator('[data-vpn-line="v5vpn"] .urp-vpn-summary-ratio').textContent(), '0 / 4');
        assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false);

        if (screenshotDir) {
            fs.mkdirSync(screenshotDir, { recursive: true });
            await section.screenshot({ path: path.join(screenshotDir, `vpn-compare-auto-expired-${tag}.png`) });
        }

        // ===== 回归 2（P1）：检测进行中保存全部停用，迟到旧响应不得覆盖 8 格已停用（含重载） =====
        await page.getByRole('button', { name: '刷新检测' }).click();
        await probeStarted;

        for (let i = 1; i <= 4; i += 1) {
            await page.getByRole('checkbox', { name: `启用直连地址 ${i}` }).uncheck();
        }
        await page.getByRole('button', { name: '保存线路配置' }).click();
        await page.getByText('线路配置已保存', { exact: true }).waitFor();

        assert.equal(await table.locator('td[data-vpn-status="disabled"]').count(), 8);
        assert.equal(await table.locator('td[data-vpn-status="ok"]').count(), 0);

        // 放行旧的迟到 POST 响应，确认 8 格仍为已停用且复选框仍为 0 勾选
        holdProbeResolve?.();
        await page.clock.runFor(100);
        assert.equal(await page.locator('#urp-routing-direct-lines input[name="enabled"]:checked').count(), 0);
        assert.equal(await table.locator('td[data-vpn-status="disabled"]').count(), 8);
        assert.equal(await table.locator('td[data-vpn-status="ok"]').count(), 0);
        assert.equal(await section.locator('[data-vpn-line="zerotier"] .urp-vpn-summary-ratio').textContent(), '0 / 0');
        assert.equal(await section.locator('[data-vpn-line="v5vpn"] .urp-vpn-summary-ratio').textContent(), '0 / 0');

        if (screenshotDir) {
            await section.screenshot({ path: path.join(screenshotDir, `vpn-compare-disabled-race-${tag}.png`) });
        }

        // 重载页面，验证 8 格仍保持已停用
        await page.reload();
        await page.locator('#admin-panel').waitFor();
        if (await page.locator('.admin-nav-toggle').isVisible()) await page.locator('.admin-nav-toggle').click();
        await page.getByRole('tab', { name: '系统配置' }).click();
        await table.locator('tbody tr').first().waitFor();
        assert.equal(await table.locator('td[data-vpn-status="disabled"]').count(), 8);
        assert.equal(await table.locator('td[data-vpn-status="ok"]').count(), 0);

        // ===== 回归 2b & 6：保存成功但返回 vpn_comparison=null 时清空旧对照表并保留路由用量 =====
        saveNullComparison = true;
        await page.getByRole('button', { name: '保存线路配置' }).click();
        await page.getByText('线路配置已保存', { exact: true }).waitFor();
        assert.equal(await table.isHidden(), true);
        assert.match(await page.locator('#urp-vpn-compare-status').textContent(), /暂不可用/);
        assert.equal(await page.locator('#urp-routing-table tbody tr').count(), 4);

        assert.deepEqual(errs, []);
    } finally {
        await context.close();
    }
}

async function runMissingAndStaleDisplay(browser, { width, colorScheme, tag }) {
    const context = await browser.newContext({ viewport: { width, height: 960 }, colorScheme });
    try {
        const settings = {
            transport: 'zerotier',
            direct_urls: [
                { url: 'http://192.168.16.207:9001/', enabled: true },
                { url: 'http://192.168.16.207:9002/', enabled: true },
                { url: 'http://192.168.16.207:9003/', enabled: false },
            ],
        };
        let comparison = makeComparisonMissingAndStale();
        await context.route('**/*', async route => {
            const pathname = new URL(route.request().url()).pathname;
            if (pathname === '/') return route.fulfill({ contentType: 'text/html', body: html });
            if (pathname.startsWith('/static/')) return route.fulfill({ path: root + pathname });
            if (pathname === '/api/admin/auth') return route.fulfill({ json: { success: true } });
            if (pathname === '/api/admin/config') return route.fulfill({ json: { success: true, config: {} } });
            if (pathname === '/api/admin/urp-routing') {
                return route.fulfill({
                    json: {
                        success: true,
                        settings,
                        v5vpn: { online: false, ports: [], latency_ms: null, checked_at: 1797955500 },
                        routes: [],
                        vpn_comparison: comparison,
                        generated_at: SNAPSHOT_ISO,
                    },
                });
            }
            if (pathname === '/api/admin/urp-routing/vpn-health') {
                comparison = makeComparisonAllOk();
                settings.direct_urls = settings.direct_urls.slice(0, 2);
                return route.fulfill({ json: { success: true, vpn_comparison: comparison, generated_at: '2026-12-23T00:13:10+08:00' } });
            }
            return route.fulfill({ json: { success: false } });
        });

        const page = await context.newPage();
        page.setDefaultTimeout(4000);
        const errs = [];
        page.on('pageerror', error => errs.push(error.message));
        await page.clock.install({ time: SNAPSHOT_MS });
        await openConfigTab(page);

        const section = page.locator('#urp-vpn-compare-section');
        const table = page.locator('#urp-vpn-compare-table');
        await table.getByText('已过期', { exact: true }).first().waitFor();
        // 验证 V5 格将端口检测时间 (00:03:20) 与服务状态时间 (00:05:00) 分开展示，不发生错配
        const v5Row2 = table.locator('tbody tr').nth(1).locator('td').nth(1);
        assert.match(await v5Row2.textContent(), /21 ms/);
        assert.match(await v5Row2.textContent(), /检测 .*00:03:20/);
        assert.match(await v5Row2.textContent(), /服务状态 .*00:05:00/);
        assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false);

        const colors = await page.evaluate(() => {
            const style = getComputedStyle(document.documentElement);
            return {
                ok: style.getPropertyValue('--ui-success').trim(),
                failed: style.getPropertyValue('--ui-danger').trim(),
                stale: style.getPropertyValue('--ui-warning').trim(),
                unknown: style.getPropertyValue('--ui-muted').trim(),
            };
        });
        assert.equal(new Set(Object.values(colors)).size, 4);

        if (screenshotDir) {
            fs.mkdirSync(screenshotDir, { recursive: true });
            await section.screenshot({ path: path.join(screenshotDir, `vpn-compare-missing-stale-${tag}.png`) });
        }
        assert.deepEqual(errs, []);
    } finally {
        await context.close();
    }
}

async function runCrossClientAndBoundaryScenarios(browser, { width, colorScheme, tag }) {
    // 1. 跨客户端全部停用后主动刷新：清旧绿、解除加载提示、同步表单（有草稿时保留草稿）
    {
        const context = await browser.newContext({ viewport: { width, height: 960 }, colorScheme });
        try {
            let serverSettings = {
                transport: 'zerotier',
                direct_urls: [
                    { url: 'http://192.168.16.207:9001/', enabled: true },
                    { url: 'http://192.168.16.207:9002/', enabled: true },
                    { url: 'http://192.168.16.207:9003/', enabled: true },
                    { url: 'http://192.168.16.207:9004/', enabled: true },
                ],
            };
            let serverComparison = makeComparisonFourPort();

            await context.route('**/*', async route => {
                const request = route.request();
                const pathname = new URL(request.url()).pathname;
                if (pathname === '/') return route.fulfill({ contentType: 'text/html', body: html });
                if (pathname.startsWith('/static/')) return route.fulfill({ path: root + pathname });
                if (pathname === '/api/admin/auth') return route.fulfill({ json: { success: true } });
                if (pathname === '/api/admin/config') return route.fulfill({ json: { success: true, config: {} } });
                if (pathname === '/api/admin/urp-routing') {
                    return route.fulfill({
                        json: {
                            success: true,
                            settings: serverSettings,
                            v5vpn: { online: true, ports: [9001, 9002, 9003], latency_ms: 22, checked_at: BASE_TS },
                            routes: serverSettings.direct_urls.map(row => ({
                                url: row.url, kind: 'direct', status: row.enabled ? 'verified' : 'disabled', in_flight: 0,
                                attempts_15m: 0, attempts_today: 0, success_15m: 0, timeouts_15m: 0,
                                failures_15m: 0, rejections_15m: 0, p95_ms: null,
                            })),
                            vpn_comparison: serverComparison,
                            generated_at: SNAPSHOT_ISO,
                        },
                    });
                }
                if (pathname === '/api/admin/urp-routing/vpn-health') {
                    return route.fulfill({
                        json: {
                            success: true,
                            vpn_comparison: serverComparison,
                            v5vpn: { online: true, ports: [9001, 9002, 9003], latency_ms: 22, checked_at: BASE_TS },
                            generated_at: SNAPSHOT_ISO,
                        },
                    });
                }
                return route.fulfill({ json: { success: false } });
            });

            const page = await context.newPage();
            page.setDefaultTimeout(5000);
            const errs = [];
            page.on('pageerror', error => errs.push(error.message));
            await page.clock.install({ time: SNAPSHOT_MS });
            await openConfigTab(page);

            const section = page.locator('#urp-vpn-compare-section');
            const table = page.locator('#urp-vpn-compare-table');
            await table.locator('tbody tr').first().waitFor();
            assert.equal(await table.locator('td[data-vpn-status="ok"]').count(), 4);

            // 客户端 B 在服务端把 4 个地址全部停用并保存
            serverSettings = {
                transport: 'zerotier',
                direct_urls: serverSettings.direct_urls.map(row => ({ ...row, enabled: false })),
            };
            serverComparison = makeComparisonDisabled(serverSettings.direct_urls);

            // 客户端 A 此时无草稿，主动点击“刷新检测” -> 必须清掉旧绿灯、解除“正在检测…”并同步 0 勾选
            await page.getByRole('button', { name: '刷新检测' }).click();
            await table.locator('td[data-vpn-status="disabled"]').nth(7).waitFor();
            await page.waitForFunction(() => document.querySelectorAll('#urp-routing-direct-lines input[name="enabled"]:checked').length === 0);
            assert.equal(await table.locator('td[data-vpn-status="ok"]').count(), 0);
            assert.equal(await table.locator('td[data-vpn-status="disabled"]').count(), 8);
            assert.doesNotMatch(await page.locator('#urp-vpn-compare-status').textContent(), /正在按/);
            assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false);

            if (screenshotDir) {
                fs.mkdirSync(screenshotDir, { recursive: true });
                await section.screenshot({ path: path.join(screenshotDir, `vpn-compare-cross-client-${tag}.png`) });
            }

            // 客户端 A 有未保存草稿时，客户端 B 改回全部启用 -> 主动刷新应更新对照表、解除加载提示并保留草稿
            await page.getByRole('button', { name: '添加直连地址' }).click();
            const draftInput = page.getByRole('textbox', { name: '直连地址 5' });
            await draftInput.fill('https://keep-my-draft.example.edu/');
            serverSettings = {
                transport: 'zerotier',
                direct_urls: serverSettings.direct_urls.map(row => ({ ...row, enabled: true })),
            };
            serverComparison = makeComparisonFourPort();

            await page.getByRole('button', { name: '刷新检测' }).click();
            await table.locator('td[data-vpn-status="ok"]').nth(3).waitFor();
            assert.equal(await draftInput.inputValue(), 'https://keep-my-draft.example.edu/');
            assert.match(await page.locator('#urp-vpn-compare-status').textContent(), /其他会话更新.*保留/);
            assert.doesNotMatch(await page.locator('#urp-vpn-compare-status').textContent(), /正在按/);
            assert.deepEqual(errs, []);
        } finally {
            await context.close();
        }
    }

    // 2. 边界 149 / 150 / 151 / 300 秒（含 149.2 秒取整恰好差 150 秒单一定时器边界）+ 同配置 GET 不丢弃在途 POST
    {
        const context = await browser.newContext({ viewport: { width, height: 960 }, colorScheme });
        try {
            const singleSettings = {
                transport: 'zerotier',
                direct_urls: [{ url: 'http://192.168.16.207:9001/', enabled: true }],
            };
            const emptySingle = makeComparison(
                [{
                    service: 'URP 教务系统', host: '192.168.16.207', port: 9001,
                    url: 'http://192.168.16.207:9001/', enabled: true,
                    zerotier: { status: 'unknown', latency_ms: null, checked_at: null, expires_at: null, reason: '尚未检测' },
                    v5vpn: { status: 'unknown', latency_ms: null, checked_at: null, expires_at: null, runtime_checked_at: null, reason: '未检测到 V5VPN 状态文件' },
                }],
                { checkedAt: null, snapshotAt: '2026-12-23T00:15:50.100+08:00', v5Extra: { runtime_state: 'missing', runtime_checked_at: null } },
            );
            emptySingle.snapshot_ts = 1797956150.1;

            // 模拟真实后端 1797956000.9 在 1797956150.1 时的响应（差值 149.2 秒，但整秒取整后恰好差 150 秒）
            const boundarySingle = makeComparison(
                [{
                    service: 'URP 教务系统', host: '192.168.16.207', port: 9001,
                    url: 'http://192.168.16.207:9001/', enabled: true,
                    zerotier: { status: 'ok', latency_ms: 14, checked_at: 1797956000, expires_at: 1797956150.9, reason: '' },
                    v5vpn: { status: 'unknown', latency_ms: null, checked_at: null, expires_at: null, runtime_checked_at: null, reason: '未检测到 V5VPN 状态文件' },
                }],
                { checkedAt: '2026-12-23T00:13:20+08:00', snapshotAt: '2026-12-23T00:15:50.100+08:00', v5Extra: { runtime_state: 'missing', runtime_checked_at: null } },
            );
            boundarySingle.snapshot_ts = 1797956150.1;

            let holdPostResolve = null;
            let postStartedResolve = null;
            const postStarted = new Promise(resolve => { postStartedResolve = resolve; });

            await context.route('**/*', async route => {
                const request = route.request();
                const pathname = new URL(request.url()).pathname;
                if (pathname === '/') return route.fulfill({ contentType: 'text/html', body: html });
                if (pathname.startsWith('/static/')) return route.fulfill({ path: root + pathname });
                if (pathname === '/api/admin/auth') return route.fulfill({ json: { success: true } });
                if (pathname === '/api/admin/config') return route.fulfill({ json: { success: true, config: {} } });
                if (pathname === '/api/admin/urp-routing') {
                    return route.fulfill({
                        json: {
                            success: true,
                            settings: singleSettings,
                            v5vpn: { online: false, ports: [], latency_ms: null, checked_at: null },
                            routes: [],
                            vpn_comparison: emptySingle,
                            generated_at: '2026-12-23T00:15:50+08:00',
                        },
                    });
                }
                if (pathname === '/api/admin/urp-routing/vpn-health') {
                    postStartedResolve?.();
                    await new Promise(resolve => { holdPostResolve = resolve; });
                    return route.fulfill({
                        json: {
                            success: true,
                            vpn_comparison: boundarySingle,
                            v5vpn: { online: false, ports: [], latency_ms: null, checked_at: null },
                            generated_at: '2026-12-23T00:15:50+08:00',
                        },
                    });
                }
                return route.fulfill({ json: { success: false } });
            });

            const page = await context.newPage();
            page.setDefaultTimeout(5000);
            const errs = [];
            page.on('pageerror', error => errs.push(error.message));
            await page.clock.install({ time: 1797956150100 });
            await openConfigTab(page);

            const section = page.locator('#urp-vpn-compare-section');
            const table = page.locator('#urp-vpn-compare-table');
            await table.locator('tbody tr').first().waitFor();

            // 同配置并发：先点“刷新检测”并暂缓 POST，再点“刷新线路用量”等待 GET 返回，然后放行 POST
            await page.getByRole('button', { name: '刷新检测' }).click();
            await postStarted;
            await page.getByRole('button', { name: '刷新线路用量' }).click();
            await page.getByText('暂无线路用量', { exact: true }).waitFor();

            holdPostResolve?.();
            await table.locator('td[data-vpn-status="ok"]').first().waitFor();
            // 149.2 秒时仍有效（1/1）
            assert.equal(await section.locator('[data-vpn-line="zerotier"] .urp-vpn-summary-ratio').textContent(), '1 / 1');
            assert.equal(await table.locator('td[data-vpn-status="stale"]').count(), 0);

            // 前进 900 ms（跨过 150.0 秒边界）-> 立即过期
            await page.clock.fastForward(900);
            assert.equal(await table.locator('td[data-vpn-status="ok"]').count(), 0);
            assert.equal(await table.locator('td[data-vpn-status="stale"]').count(), 1);
            assert.equal(await section.locator('[data-vpn-line="zerotier"] .urp-vpn-summary-ratio').textContent(), '0 / 1');

            // 再前进 300 秒 -> 持续过期，不回弹
            await page.clock.fastForward(300_000);
            assert.equal(await table.locator('td[data-vpn-status="ok"]').count(), 0);
            assert.equal(await table.locator('td[data-vpn-status="stale"]').count(), 1);
            assert.equal(await section.locator('[data-vpn-line="zerotier"] .urp-vpn-summary-ratio').textContent(), '0 / 1');
            assert.deepEqual(errs, []);
        } finally {
            await context.close();
        }
    }

    // 3. P1 交错回归：旧线路用量 GET 晚到，绝不能覆盖新检测 POST 已同步的停用状态、勾选、汇总或草稿（含重载）
    {
        const context = await browser.newContext({ viewport: { width, height: 960 }, colorScheme });
        try {
            const enabledSettings = {
                transport: 'zerotier',
                direct_urls: [
                    { url: 'http://192.168.16.207:9001/', enabled: true },
                    { url: 'http://192.168.16.207:9002/', enabled: true },
                    { url: 'http://192.168.16.207:9003/', enabled: true },
                    { url: 'http://192.168.16.207:9004/', enabled: true },
                ],
            };
            const disabledSettings = {
                transport: 'zerotier',
                direct_urls: enabledSettings.direct_urls.map(row => ({ ...row, enabled: false })),
            };
            let serverSettings = enabledSettings;
            let serverComparison = makeComparisonFourPort();
            let holdNextGet = false;
            let releaseOldGet = null;
            let oldGetStartedResolve = null;
            const oldGetStarted = new Promise(resolve => { oldGetStartedResolve = resolve; });

            await context.route('**/*', async route => {
                const request = route.request();
                const pathname = new URL(request.url()).pathname;
                if (pathname === '/') return route.fulfill({ contentType: 'text/html', body: html });
                if (pathname.startsWith('/static/')) return route.fulfill({ path: root + pathname });
                if (pathname === '/api/admin/auth') return route.fulfill({ json: { success: true } });
                if (pathname === '/api/admin/config') return route.fulfill({ json: { success: true, config: {} } });
                if (pathname === '/api/admin/urp-routing') {
                    const snapshotSettings = serverSettings;
                    const snapshotComparison = serverComparison;
                    if (holdNextGet) {
                        holdNextGet = false;
                        oldGetStartedResolve?.();
                        await new Promise(resolve => { releaseOldGet = resolve; });
                    }
                    return route.fulfill({
                        json: {
                            success: true,
                            settings: snapshotSettings,
                            v5vpn: { online: true, ports: [9001, 9002, 9003], latency_ms: 22, checked_at: BASE_TS },
                            routes: snapshotSettings.direct_urls.map(row => ({
                                url: row.url, kind: 'direct', status: row.enabled ? 'verified' : 'disabled', in_flight: 0,
                                attempts_15m: 0, attempts_today: 0, success_15m: 0, timeouts_15m: 0,
                                failures_15m: 0, rejections_15m: 0, p95_ms: null,
                            })),
                            vpn_comparison: snapshotComparison,
                            generated_at: SNAPSHOT_ISO,
                        },
                    });
                }
                if (pathname === '/api/admin/urp-routing/vpn-health') {
                    return route.fulfill({
                        json: {
                            success: true,
                            vpn_comparison: serverComparison,
                            v5vpn: { online: true, ports: [9001, 9002, 9003], latency_ms: 22, checked_at: BASE_TS },
                            generated_at: SNAPSHOT_ISO,
                        },
                    });
                }
                return route.fulfill({ json: { success: false } });
            });

            const page = await context.newPage();
            page.setDefaultTimeout(5000);
            const errs = [];
            page.on('pageerror', error => errs.push(error.message));
            await page.clock.install({ time: SNAPSHOT_MS });
            await openConfigTab(page);

            const section = page.locator('#urp-vpn-compare-section');
            const table = page.locator('#urp-vpn-compare-table');
            await table.locator('td[data-vpn-status="ok"]').nth(3).waitFor();
            assert.equal(await page.locator('#urp-routing-direct-lines input[name="enabled"]:checked').count(), 4);

            // 步骤 1：A 点击“刷新线路用量”，拦截服务端生成的旧 GET（4 启用、4 绿灯）
            holdNextGet = true;
            await page.getByRole('button', { name: '刷新线路用量' }).click();
            await oldGetStarted;

            // 步骤 2：B 在服务端保存停用四条线路；A 点“刷新检测”，POST 立即同步为 8 格停用、0 绿灯
            serverSettings = disabledSettings;
            serverComparison = makeComparisonDisabled(disabledSettings.direct_urls);
            await page.getByRole('button', { name: '刷新检测' }).click();
            await table.locator('td[data-vpn-status="disabled"]').nth(7).waitFor();
            assert.equal(await table.locator('td[data-vpn-status="ok"]').count(), 0);

            // 步骤 3：放行旧 GET -> 旧 GET 必须被丢弃并自动补读最新配置：表格仍 8 格停用、0 绿、双列 0/0、0 勾选
            releaseOldGet?.();
            await page.waitForFunction(() => document.querySelectorAll('#urp-routing-direct-lines input[name="enabled"]:checked').length === 0);
            await page.clock.runFor(100);
            assert.equal(await table.locator('td[data-vpn-status="ok"]').count(), 0);
            assert.equal(await table.locator('td[data-vpn-status="disabled"]').count(), 8);
            assert.equal(await section.locator('[data-vpn-line="zerotier"] .urp-vpn-summary-ratio').textContent(), '0 / 0');
            assert.equal(await section.locator('[data-vpn-line="v5vpn"] .urp-vpn-summary-ratio').textContent(), '0 / 0');
            assert.equal(await page.locator('#urp-routing-direct-lines input[name="enabled"]:checked').count(), 0);
            assert.doesNotMatch(await page.locator('#urp-vpn-compare-status').textContent(), /正在按/);
            assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false);

            if (screenshotDir) {
                fs.mkdirSync(screenshotDir, { recursive: true });
                await section.screenshot({ path: path.join(screenshotDir, `vpn-compare-late-get-${tag}.png`) });
            }

            // 步骤 4：重载后仍保持 8 格停用、0 勾选
            await page.reload();
            await page.locator('#admin-panel').waitFor();
            if (await page.locator('.admin-nav-toggle').isVisible()) await page.locator('.admin-nav-toggle').click();
            await page.getByRole('tab', { name: '系统配置' }).click();
            await table.locator('td[data-vpn-status="disabled"]').nth(7).waitFor();
            assert.equal(await page.locator('#urp-routing-direct-lines input[name="enabled"]:checked').count(), 0);
            assert.equal(await table.locator('td[data-vpn-status="ok"]').count(), 0);

            // 步骤 5：A 有未保存草稿时再次发生“旧 GET 晚到 + B 改回启用 + A 主动刷新检测”，确认草稿不丢失且表格不退回旧态
            await page.getByRole('button', { name: '添加直连地址' }).click();
            const draftInput = page.getByRole('textbox', { name: '直连地址 5' });
            await draftInput.fill('https://draft-survives-late-get.example.edu/');
            holdNextGet = true;
            let releaseOldGet2 = null;
            const oldGet2Started = new Promise(resolve => { oldGetStartedResolve = resolve; });
            // 复用原拦截变量：重置 releaseOldGet 引用
            await page.getByRole('button', { name: '刷新线路用量' }).click();
            await oldGet2Started;
            releaseOldGet2 = releaseOldGet;

            serverSettings = enabledSettings;
            serverComparison = makeComparisonFourPort();
            await page.getByRole('button', { name: '刷新检测' }).click();
            await table.locator('td[data-vpn-status="ok"]').nth(3).waitFor();

            releaseOldGet2?.();
            await page.clock.runFor(100);
            assert.equal(await table.locator('td[data-vpn-status="ok"]').count(), 4);
            assert.equal(await draftInput.inputValue(), 'https://draft-survives-late-get.example.edu/');
            assert.deepEqual(errs, []);
        } finally {
            await context.close();
        }
    }

    // 4. 首屏 P2 回归：首次配置 GET 晚于检测 POST 时正确初始化表单（含同配置、异配置补读及真正失败不掩盖）
    {
        // 4a. 首次 GET 延迟，期间点击“刷新检测”成功返回 2/4，再放行首次 GET -> 表单自动初始化且可编辑，无需手动刷新
        const context = await browser.newContext({ viewport: { width, height: 960 }, colorScheme });
        try {
            const initialSettings = {
                transport: 'auto',
                direct_urls: [
                    { url: 'http://192.168.16.207:9001/', enabled: true },
                    { url: 'http://192.168.16.207:9002/', enabled: true },
                    { url: 'http://192.168.16.207:9003/', enabled: true },
                    { url: 'http://192.168.16.207:9004/', enabled: true },
                ],
            };
            const initialFresh = makeComparisonFourPort();
            const initialEmpty = makeComparison(
                initialSettings.direct_urls.map(row => ({
                    service: 'URP 教务系统', host: '192.168.16.207', port: Number(new URL(row.url).port),
                    url: row.url, enabled: true,
                    zerotier: { status: 'unknown', latency_ms: null, checked_at: null, reason: '尚未检测' },
                    v5vpn: { status: 'unknown', latency_ms: null, checked_at: null, runtime_checked_at: BASE_TS, reason: '端口已授权，尚未验证本地套接字' },
                })),
                { checkedAt: null },
            );
            let releaseFirstGet = null;
            let firstGetStartedResolve = null;
            const firstGetStarted = new Promise(resolve => { firstGetStartedResolve = resolve; });
            let getCalls = 0;

            await context.route('**/*', async route => {
                const pathname = new URL(route.request().url()).pathname;
                if (pathname === '/') return route.fulfill({ contentType: 'text/html', body: html });
                if (pathname.startsWith('/static/')) return route.fulfill({ path: root + pathname });
                if (pathname === '/api/admin/auth') return route.fulfill({ json: { success: true } });
                if (pathname === '/api/admin/config') return route.fulfill({ json: { success: true, config: {} } });
                if (pathname === '/api/admin/urp-routing') {
                    getCalls += 1;
                    if (getCalls === 1) {
                        firstGetStartedResolve?.();
                        await new Promise(resolve => { releaseFirstGet = resolve; });
                    }
                    return route.fulfill({
                        json: {
                            success: true,
                            settings: initialSettings,
                            v5vpn: { online: true, ports: [9001, 9002, 9003], latency_ms: 22, checked_at: BASE_TS },
                            routes: initialSettings.direct_urls.map(row => ({
                                url: row.url, kind: 'direct', status: 'verified', in_flight: 0,
                                attempts_15m: 1, attempts_today: 4, success_15m: 1, timeouts_15m: 0,
                                failures_15m: 0, rejections_15m: 0, p95_ms: 120,
                            })),
                            vpn_comparison: initialEmpty,
                            generated_at: SNAPSHOT_ISO,
                        },
                    });
                }
                if (pathname === '/api/admin/urp-routing/vpn-health') {
                    return route.fulfill({
                        json: {
                            success: true,
                            vpn_comparison: initialFresh,
                            v5vpn: { online: true, ports: [9001, 9002, 9003], latency_ms: 22, checked_at: BASE_TS },
                            generated_at: SNAPSHOT_ISO,
                        },
                    });
                }
                return route.fulfill({ json: { success: false } });
            });

            const page = await context.newPage();
            page.setDefaultTimeout(5000);
            const errs = [];
            page.on('pageerror', error => errs.push(error.message));
            await page.clock.install({ time: SNAPSHOT_MS });
            await openConfigTab(page);

            await firstGetStarted;
            const section = page.locator('#urp-vpn-compare-section');
            const table = page.locator('#urp-vpn-compare-table');
            // 首次 GET 尚未返回时直接点击“刷新检测”
            await page.getByRole('button', { name: '刷新检测' }).click();
            await table.locator('td[data-vpn-status="ok"]').nth(3).waitFor();
            assert.equal(await section.locator('[data-vpn-line="zerotier"] .urp-vpn-summary-ratio').textContent(), '2 / 4');
            assert.equal(await section.locator('[data-vpn-line="v5vpn"] .urp-vpn-summary-ratio').textContent(), '2 / 4');

            // 放行首次配置 GET -> 表单应立即初始化出 4 个启用勾选且可编辑，保留 2/4 最新检测结果，无失败提示
            releaseFirstGet?.();
            await page.waitForFunction(() => document.querySelectorAll('#urp-routing-direct-lines input[name="enabled"]:checked').length === 4);
            assert.equal(await page.locator('#urp-routing-form fieldset').evaluate(el => el.disabled), false);
            assert.equal(await page.locator('#urp-routing-mode').isDisabled(), false);
            assert.equal(await page.locator('#urp-routing-config-status').textContent(), '');
            assert.equal(await table.locator('td[data-vpn-status="ok"]').count(), 4);
            assert.equal(await section.locator('[data-vpn-line="zerotier"] .urp-vpn-summary-ratio').textContent(), '2 / 4');
            assert.equal(await section.locator('[data-vpn-line="v5vpn"] .urp-vpn-summary-ratio').textContent(), '2 / 4');
            assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false);

            if (screenshotDir) {
                fs.mkdirSync(screenshotDir, { recursive: true });
                await page.evaluate(() => document.activeElement?.blur?.());
                await page.clock.runFor(200);
                await section.screenshot({ path: path.join(screenshotDir, `vpn-compare-asymmetric-${tag}.png`) });
            }
            assert.deepEqual(errs, []);
        } finally {
            await context.close();
        }

        // 4b. 首次 GET 真正返回 503 失败且晚于检测 POST：不得掩盖加载失败，表单应保持禁用并提示错误，同时保留检测结果
        const failCtx = await browser.newContext({ viewport: { width, height: 960 }, colorScheme });
        try {
            const initialFresh = makeComparisonFourPort();
            let releaseFailGet = null;
            let failGetStartedResolve = null;
            const failGetStarted = new Promise(resolve => { failGetStartedResolve = resolve; });

            await failCtx.route('**/*', async route => {
                const pathname = new URL(route.request().url()).pathname;
                if (pathname === '/') return route.fulfill({ contentType: 'text/html', body: html });
                if (pathname.startsWith('/static/')) return route.fulfill({ path: root + pathname });
                if (pathname === '/api/admin/auth') return route.fulfill({ json: { success: true } });
                if (pathname === '/api/admin/config') return route.fulfill({ json: { success: true, config: {} } });
                if (pathname === '/api/admin/urp-routing') {
                    failGetStartedResolve?.();
                    await new Promise(resolve => { releaseFailGet = resolve; });
                    return route.fulfill({ status: 503, json: { success: false, message: '教务线路统计暂不可用' } });
                }
                if (pathname === '/api/admin/urp-routing/vpn-health') {
                    return route.fulfill({
                        json: {
                            success: true,
                            vpn_comparison: initialFresh,
                            v5vpn: { online: true, ports: [9001, 9002, 9003], latency_ms: 22, checked_at: BASE_TS },
                            generated_at: SNAPSHOT_ISO,
                        },
                    });
                }
                return route.fulfill({ json: { success: false } });
            });

            const page = await failCtx.newPage();
            page.setDefaultTimeout(5000);
            const errs = [];
            page.on('pageerror', error => errs.push(error.message));
            await page.clock.install({ time: SNAPSHOT_MS });
            await openConfigTab(page);

            await failGetStarted;
            const table = page.locator('#urp-vpn-compare-table');
            await page.getByRole('button', { name: '刷新检测' }).click();
            await table.locator('td[data-vpn-status="ok"]').nth(3).waitFor();

            releaseFailGet?.();
            await page.locator('#urp-routing-config-status').getByText(/加载失败/).waitFor();
            assert.equal(await page.locator('#urp-routing-form fieldset').evaluate(el => el.disabled), true);
            assert.equal(await page.locator('#urp-routing-mode').isDisabled(), true);
            assert.equal(await table.locator('td[data-vpn-status="ok"]').count(), 4);
            assert.deepEqual(errs, []);
        } finally {
            await failCtx.close();
        }
    }
}

(async () => {
    const browser = await chromium.launch({ channel: 'chrome', headless: true });
    try {
        for (const cfg of [
            { width: 1440, colorScheme: 'light', tag: '1440-light' },
            { width: 1440, colorScheme: 'dark', tag: '1440-dark' },
            { width: 390, colorScheme: 'light', tag: '390-light' },
            { width: 390, colorScheme: 'dark', tag: '390-dark' },
        ]) {
            await runCoreScenarios(browser, cfg);
            await runExpiryAndRaceScenarios(browser, cfg);
            await runMissingAndStaleDisplay(browser, cfg);
            await runCrossClientAndBoundaryScenarios(browser, cfg);
        }
        console.log('双 VPN 端口可用性对照浏览器检查通过（含自动过期、跨客户端、边界及竞态回归）');
    } finally {
        await browser.close();
    }
})().catch(error => {
    console.error(error);
    process.exitCode = 1;
});
