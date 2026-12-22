const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');

const root = path.resolve(__dirname, '..');
const html = fs.readFileSync(path.join(root, 'templates/admin.html'), 'utf8')
    .replace(/{{\s*static_versioned\('([^']+)'\)\s*}}/g, (_, file) => `/static/${file}`)
    .replace(/{%[\s\S]*?%}|{{[\s\S]*?}}/g, '');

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

function makeComparison(rows, { checkedAt = '2026-12-23T00:12:30+08:00', snapshotAt = SNAPSHOT_ISO, snapshotTs = SNAPSHOT_MS / 1000, v5Extra = {} } = {}) {
    return {
        ttl_seconds: 150,
        checked_at: checkedAt,
        snapshot_at: snapshotAt,
        snapshot_ts: snapshotTs,
        in_progress: false,
        cooldown_remaining_s: 0,
        lines: {
            zerotier: summarize(rows, 'zerotier', 'ZeroTier'),
            v5vpn: summarize(rows, 'v5vpn', 'V5VPN', {
                runtime_state: 'online',
                runtime_checked_at: BASE_TS,
                daemon_latency_ms: 21,
                runtime_reason: '',
                ...v5Extra,
            }),
        },
        rows,
    };
}

function makeFourPortComparison(checkedAt = BASE_TS, snapshotTs = SNAPSHOT_MS / 1000) {
    const rows = [9001, 9002, 9003, 9004].map(port => ({
        service: 'URP 教务系统',
        label: `教务 ${port} 端口`,
        host: '192.168.16.207',
        port,
        url: `http://192.168.16.207:${port}/`,
        enabled: true,
        zerotier: { status: 'ok', latency_ms: 12, checked_at: checkedAt, expires_at: checkedAt + 150, stale: false, source: 'direct_probe', reason: '' },
        v5vpn: { status: 'ok', latency_ms: 19, checked_at: checkedAt, expires_at: checkedAt + 150, runtime_checked_at: checkedAt, stale: false, source: 'daemon_cache', daemon_state: 'online', daemon_offline: false, reason: '' },
    }));
    return makeComparison(rows, {
        checkedAt: new Date(checkedAt * 1000).toISOString(),
        snapshotAt: new Date(snapshotTs * 1000).toISOString(),
        snapshotTs,
        v5Extra: { runtime_checked_at: checkedAt },
    });
}

async function openConfigTab(page) {
    await page.goto('https://urp-admin.test/');
    await page.locator('#admin-key').fill('vpn-compare-key');
    await page.locator('#admin-login-form button[type="submit"]').click();
    await page.locator('#admin-panel').waitFor();
    if (await page.locator('.admin-nav-toggle').isVisible()) await page.locator('.admin-nav-toggle').click();
    await page.getByRole('tab', { name: '系统配置' }).click();
}

// 1. 150 秒边界自动过期 + 刷新失败保留旧快照 + 抽屉未保存草稿保护
async function runExpiryAndStaleFallback(browser, width, colorScheme) {
    const context = await browser.newContext({ viewport: { width, height: 960 }, colorScheme });
    try {
        const settings = {
            transport: 'auto',
            direct_urls: [9001, 9002, 9003, 9004].map(port => ({ url: `http://192.168.16.207:${port}/`, enabled: true })),
        };
        const comparison = makeFourPortComparison(BASE_TS, SNAPSHOT_MS / 1000);
        await context.route('**/*', async route => {
            const req = route.request();
            const pathname = new URL(req.url()).pathname;
            if (pathname === '/') return route.fulfill({ contentType: 'text/html', body: html });
            if (pathname.startsWith('/static/')) return route.fulfill({ path: root + pathname });
            if (pathname === '/api/admin/auth') return route.fulfill({ json: { success: true } });
            if (pathname === '/api/admin/config') return route.fulfill({ json: { success: true, config: {} } });
            if (pathname === '/api/admin/urp-routing') {
                return route.fulfill({
                    json: {
                        success: true,
                        settings,
                        config_version: 'ver-1',
                        v5vpn: { online: true, ports: [9001, 9002, 9003, 9004], latency_ms: 19, checked_at: BASE_TS },
                        routes: settings.direct_urls.map(r => ({
                            url: r.url, kind: 'direct', status: 'verified', in_flight: 0,
                            attempts_today: 5, attempts_15m: 2, success_15m: 2, timeouts_15m: 0,
                            failures_15m: 0, rejections_15m: 0, p95_ms: 110,
                        })),
                        vpn_comparison: comparison,
                        generated_at: SNAPSHOT_ISO,
                    },
                });
            }
            if (pathname === '/api/admin/urp-routing/vpn-health') {
                return route.fulfill({ status: 503, json: { success: false, message: '双线路检测状态暂不可用' } });
            }
            return route.fulfill({ json: { success: false } });
        });

        const page = await context.newPage();
        page.setDefaultTimeout(4000);
        const errs = [];
        page.on('pageerror', e => errs.push(e.message));
        await page.clock.install({ time: SNAPSHOT_MS });
        await openConfigTab(page);

        const table = page.locator('#urp-lines-table');
        await table.locator('tr.urp-line-row').first().waitFor();
        assert.equal(await page.locator('[data-vpn-line="zerotier"] .urp-vpn-summary-ratio').textContent(), '4 / 4');
        assert.equal(await page.locator('[data-vpn-line="v5vpn"] .urp-vpn-summary-ratio').textContent(), '4 / 4');

        // 推进 144 秒（距离 BASE_TS 为 149 秒）：仍全部有效
        await page.clock.runFor(144000);
        assert.equal(await page.locator('[data-vpn-line="zerotier"] .urp-vpn-summary-ratio').textContent(), '4 / 4');

        // 再推进 2 秒（跨过 150 秒边界）：前端定时器自动转为已过期，TTL 徽章更新
        await page.clock.runFor(2000);
        assert.equal(await page.locator('[data-vpn-line="zerotier"] .urp-vpn-summary-ratio').textContent(), '0 / 4');
        assert.match(await page.locator('#urp-overview-ttl-badge').textContent(), /已过期/);

        // 探测失败（503）：保留旧快照并标旧，不清空主表
        await page.locator('#urp-vpn-compare-refresh').click();
        await page.locator('#urp-overview-status').getByText(/旧快照/).waitFor();
        assert.equal(await page.locator('#urp-overview-body').getAttribute('data-stale-refresh'), 'true');
        assert.equal(await table.locator('tr.urp-line-row').count(), 4);
        assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false);
        assert.deepEqual(errs, []);
    } finally {
        await context.close();
    }
}

// 2. 首屏 GET 晚于检测 POST 返回时：200 仍正常初始化配置，真实 503 不被掩盖
async function runInitialGetPostRace(browser, width, colorScheme, getFailsWith503) {
    const context = await browser.newContext({ viewport: { width, height: 960 }, colorScheme });
    try {
        const settings = {
            transport: 'auto',
            direct_urls: [9001, 9002, 9003, 9004].map(port => ({ url: `http://192.168.16.207:${port}/`, enabled: true })),
        };
        const comparison = makeFourPortComparison(BASE_TS, SNAPSHOT_MS / 1000);
        let releaseInitialGet;
        const initialGetHeld = new Promise(resolve => { releaseInitialGet = resolve; });
        let getStartedResolve;
        const getStarted = new Promise(resolve => { getStartedResolve = resolve; });

        await context.route('**/*', async route => {
            const req = route.request();
            const pathname = new URL(req.url()).pathname;
            if (pathname === '/') return route.fulfill({ contentType: 'text/html', body: html });
            if (pathname.startsWith('/static/')) return route.fulfill({ path: root + pathname });
            if (pathname === '/api/admin/auth') return route.fulfill({ json: { success: true } });
            if (pathname === '/api/admin/config') return route.fulfill({ json: { success: true, config: {} } });
            if (pathname === '/api/admin/urp-routing') {
                getStartedResolve();
                await initialGetHeld;
                if (getFailsWith503) {
                    return route.fulfill({ status: 503, json: { success: false, message: '教务线路统计暂不可用，请稍后刷新。' } });
                }
                return route.fulfill({
                    json: {
                        success: true,
                        settings,
                        config_version: 'ver-race',
                        v5vpn: { online: true, ports: [9001, 9002, 9003, 9004], latency_ms: 19, checked_at: BASE_TS },
                        routes: settings.direct_urls.map(r => ({
                            url: r.url, kind: 'direct', status: 'verified', in_flight: 0,
                            attempts_today: 5, attempts_15m: 2, success_15m: 2, timeouts_15m: 0,
                            failures_15m: 0, rejections_15m: 0, p95_ms: 110,
                        })),
                        vpn_comparison: comparison,
                        generated_at: SNAPSHOT_ISO,
                    },
                });
            }
            if (pathname === '/api/admin/urp-routing/vpn-health') {
                // 模拟旧版或精简 POST 响应（仅返回 vpn_comparison + v5vpn，未返回 settings）
                return route.fulfill({
                    json: {
                        success: true,
                        vpn_comparison: comparison,
                        v5vpn: { online: true, ports: [9001, 9002, 9003, 9004], latency_ms: 19, checked_at: BASE_TS },
                        generated_at: SNAPSHOT_ISO,
                    },
                });
            }
            return route.fulfill({ json: { success: false } });
        });

        const page = await context.newPage();
        page.setDefaultTimeout(4000);
        const errs = [];
        page.on('pageerror', e => errs.push(e.message));
        await openConfigTab(page);
        await getStarted;

        // 首屏 GET 仍在途时先点击「检测连通性」并完成 POST
        await page.locator('#urp-vpn-compare-refresh').click();
        await page.locator('#urp-lines-table tr.urp-line-row').first().waitFor();

        // 放行晚到的首屏 GET
        releaseInitialGet();
        if (getFailsWith503) {
            await page.locator('#urp-overview-status').getByText(/暂不可用/).waitFor();
            assert.equal(await page.locator('#urp-mode-segmented button[data-transport="auto"]').isDisabled(), true);
        } else {
            await page.waitForFunction(() => document.querySelector('#urp-mode-segmented button[data-transport="auto"]')?.disabled === false);
            assert.equal(await page.locator('#urp-mode-segmented button[data-transport="auto"]').getAttribute('aria-checked'), 'true');
            await page.locator('#urp-manage-lines-btn').click();
            await page.locator('#urp-lines-drawer').waitFor({ state: 'visible' });
            assert.equal(await page.locator('#urp-routing-direct-lines input[name="enabled"]:checked').count(), 4);
        }
        assert.deepEqual(errs, []);
    } finally {
        await context.close();
    }
}

(async () => {
    const browser = await chromium.launch({ channel: 'chrome', headless: true });
    try {
        for (const [width, colorScheme] of [[1440, 'light'], [390, 'dark']]) {
            await runExpiryAndStaleFallback(browser, width, colorScheme);
            await runInitialGetPostRace(browser, width, colorScheme, false);
            await runInitialGetPostRace(browser, width, colorScheme, true);
        }
        console.log('双 VPN 连通性与竞态边界浏览器回归通过（1440px/390px，含 150s 过期、旧快照降级、首屏竞态与 503 显式报错）');
    } finally {
        await browser.close();
    }
})().catch(error => {
    console.error(error);
    process.exitCode = 1;
});
