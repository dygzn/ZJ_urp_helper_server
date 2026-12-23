const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');

const root = path.resolve(__dirname, '..');
const html = fs.readFileSync(path.join(root, 'templates/admin.html'), 'utf8')
    .replace(/{{\s*static_versioned\('([^']+)'\)\s*}}/g, (_, file) => `/static/${file}`)
    .replace(/{%[\s\S]*?%}|{{[\s\S]*?}}/g, '');

const URLS = [
    'http://192.168.16.207:9001/',
    'http://192.168.16.207:9002/',
    'http://192.168.16.207:9003/',
    'http://192.168.16.207:9004/',
];
const BASE_TS = 1797955950;
const SNAPSHOT_ISO = '2026-12-23T00:12:35+08:00';
const screenshotDir = process.env.SYSCONFIG_SCREENSHOT_DIR || '';

function makeSnapshot({ settings, version, v5vpn, channelState, ztHealth, v5Health, metricsByUrl }) {
    const rows = settings.direct_urls.map(item => {
        const port = Number(new URL(item.url).port || 80);
        const zt = !item.enabled
            ? { status: 'disabled', latency_ms: null, checked_at: null, expires_at: null, stale: false, source: 'none', reason: '该线路已在配置中停用' }
            : (ztHealth[item.url] || { status: 'ok', latency_ms: 14, checked_at: BASE_TS, expires_at: BASE_TS + 150, stale: false, source: 'direct_probe', reason: '' });
        const v5 = !item.enabled
            ? { status: 'disabled', latency_ms: null, checked_at: null, expires_at: null, stale: false, source: 'none', daemon_state: v5vpn.online ? 'online' : 'offline', daemon_offline: !v5vpn.online, reason: '该线路已在配置中停用' }
            : (!v5vpn.online
                ? { status: 'failed', latency_ms: null, checked_at: null, expires_at: null, runtime_checked_at: v5vpn.checked_at, stale: false, source: 'daemon_status', daemon_state: 'offline', daemon_offline: true, reason: 'V5VPN 服务离线' }
                : (v5Health[item.url] || { status: 'ok', latency_ms: 21, checked_at: BASE_TS, expires_at: BASE_TS + 150, runtime_checked_at: BASE_TS, stale: false, source: 'daemon_cache', daemon_state: 'online', daemon_offline: false, reason: '' }));
        return {
            service: 'URP 教务系统',
            label: `教务 ${port} 端口`,
            host: '192.168.16.207',
            port,
            url: item.url,
            enabled: item.enabled,
            zerotier: zt,
            v5vpn: v5,
        };
    });

    const summarize = (key, label, extra = {}) => {
        const counts = { available: 0, total: 0, failed: 0, unknown: 0, stale: 0, unsupported: 0, disabled: 0 };
        for (const r of rows) {
            const st = r[key].status;
            if (st === 'disabled') counts.disabled += 1;
            else if (st === 'unsupported') counts.unsupported += 1;
            else {
                counts.total += 1;
                if (st === 'ok') counts.available += 1;
                else if (st === 'failed') counts.failed += 1;
                else if (st === 'stale') counts.stale += 1;
                else counts.unknown += 1;
            }
        }
        return { label, ...counts, ...extra };
    };

    const mode = settings.transport;
    const routes = [];
    const lines = rows.map(row => {
        const ch = channelState[row.url] || {
            zerotier: { status: 'verified', checked_at: BASE_TS, reason: '' },
            v5vpn: { status: 'verified', checked_at: BASE_TS, reason: '' },
            recovery: 'manual',
        };
        const m = metricsByUrl[row.url] || {
            in_flight: 1, attempts_today: 48, attempts_15m: 12,
            success_15m: 11, timeouts_15m: 0, failures_15m: 0, rejections_15m: 1, p95_ms: 190,
        };
        let status = 'disabled';
        let quarantined = false;
        let recoveryTransport = null;
        let degraded = [];
        let quarantineReason = '';
        if (row.enabled) {
            if (mode === 'zerotier') {
                status = ch.zerotier.status;
                quarantined = status === 'quarantined';
                recoveryTransport = quarantined ? 'zerotier' : null;
                quarantineReason = quarantined ? (ch.zerotier.reason || '登录超时触发隔离') : '';
            } else if (mode === 'v5vpn') {
                status = ch.v5vpn.status;
                quarantined = status === 'quarantined';
                recoveryTransport = quarantined ? 'v5vpn' : null;
                quarantineReason = quarantined ? (ch.v5vpn.reason || '上游连接失败触发隔离') : '';
            } else {
                if (ch.zerotier.status === 'quarantined') degraded.push('zerotier');
                if (ch.v5vpn.status === 'quarantined') degraded.push('v5vpn');
                if (ch.zerotier.status === 'verified') status = 'verified';
                else if (v5vpn.online && ch.v5vpn.status === 'verified') status = 'verified';
                else if (ch.zerotier.status === 'unverified') status = 'unverified';
                else if (v5vpn.online && ch.v5vpn.status === 'unverified') status = 'unverified';
                else {
                    status = 'quarantined';
                    quarantined = true;
                    quarantineReason = ch.zerotier.reason || '生产登录异常已隔离';
                }
                recoveryTransport = ch.zerotier.status === 'quarantined' ? 'zerotier' : (ch.v5vpn.status === 'quarantined' ? 'v5vpn' : null);
            }
        }
        const reachableButQuarantined = row.enabled && quarantined && (
            (mode === 'zerotier' && row.zerotier.status === 'ok')
            || (mode === 'v5vpn' && row.v5vpn.status === 'ok')
            || (mode === 'auto' && (row.zerotier.status === 'ok' || row.v5vpn.status === 'ok'))
        );
        const statusLabels = {
            verified: '登录已验证', unverified: '待验证登录', quarantined: '已隔离',
            ready: '可分流', disabled: '已停用',
        };
        routes.push({
            url: row.url, kind: 'direct', status,
            recovery: quarantined ? (ch.recovery || 'manual') : undefined,
            ...m,
        });
        return {
            url: row.url,
            service: row.service,
            label: row.label,
            host: row.host,
            port: row.port,
            enabled: row.enabled,
            zerotier: row.zerotier,
            v5vpn: row.v5vpn,
            runtime: {
                transport_mode: mode,
                effective_transport: mode === 'v5vpn' || (mode === 'auto' && degraded.includes('zerotier')) ? 'v5vpn' : 'zerotier',
                status,
                status_label: reachableButQuarantined ? '可达但已隔离' : (statusLabels[status] || status),
                quarantined,
                reachable_but_quarantined: reachableButQuarantined,
                can_recover: Boolean(row.enabled && recoveryTransport !== null),
                recovery: row.enabled && recoveryTransport ? (ch.recovery || 'manual') : null,
                recovery_transport: row.enabled ? recoveryTransport : null,
                degraded_transports: degraded,
                quarantine_reason: quarantineReason,
                channels: { zerotier: ch.zerotier, v5vpn: ch.v5vpn },
                in_flight: m.in_flight,
                today_attempts: m.attempts_today,
                attempts_today: m.attempts_today,
                attempts_15m: m.attempts_15m,
                success_15m: m.success_15m,
                timeouts_15m: m.timeouts_15m,
                failures_15m: m.failures_15m,
                rejections_15m: m.rejections_15m,
                p95_ms: m.p95_ms,
            },
        };
    });

    return {
        success: true,
        settings,
        config_version: version,
        v5vpn,
        routes,
        lines,
        vpn_comparison: {
            ttl_seconds: 150,
            checked_at: '2026-12-23T00:12:30+08:00',
            snapshot_at: SNAPSHOT_ISO,
            snapshot_ts: BASE_TS + 5,
            in_progress: false,
            cooldown_remaining_s: 0,
            lines: {
                zerotier: summarize('zerotier', 'ZeroTier'),
                v5vpn: summarize('v5vpn', 'V5VPN', {
                    runtime_state: v5vpn.online ? 'online' : 'offline',
                    runtime_checked_at: v5vpn.checked_at,
                    daemon_latency_ms: v5vpn.latency_ms,
                }),
            },
            rows,
        },
        generated_at: SNAPSHOT_ISO,
    };
}

async function runScenario(browser, width, colorScheme, captureScreenshots = false) {
    const context = await browser.newContext({ viewport: { width, height: 900 }, colorScheme });
    try {
        let versionSeq = 1;
        let settings = {
            transport: 'zerotier',
            direct_urls: [
                { url: URLS[0], enabled: true },
                { url: URLS[1], enabled: true },
                { url: URLS[2], enabled: true },
                { url: URLS[3], enabled: false },
            ],
        };
        const v5vpn = { online: true, ports: [9001, 9002, 9003, 9004], latency_ms: 19, checked_at: BASE_TS };
        // 9002 在 ZeroTier 上处于「可达但已隔离」，在 V5VPN 上已验证正常
        const channelState = {
            [URLS[0]]: { zerotier: { status: 'verified', checked_at: BASE_TS, reason: '' }, v5vpn: { status: 'verified', checked_at: BASE_TS, reason: '' }, recovery: 'server' },
            [URLS[1]]: { zerotier: { status: 'quarantined', checked_at: BASE_TS, reason: '登录超时触发隔离' }, v5vpn: { status: 'verified', checked_at: BASE_TS, reason: '' }, recovery: 'manual' },
            [URLS[2]]: { zerotier: { status: 'verified', checked_at: BASE_TS, reason: '' }, v5vpn: { status: 'unverified', checked_at: null, reason: '' }, recovery: 'server' },
            [URLS[3]]: { zerotier: { status: 'unverified', checked_at: null, reason: '' }, v5vpn: { status: 'unverified', checked_at: null, reason: '' }, recovery: 'manual' },
        };
        const ztHealth = {
            [URLS[0]]: { status: 'ok', latency_ms: 12, checked_at: BASE_TS, expires_at: BASE_TS + 150, stale: false, source: 'direct_probe', reason: '' },
            [URLS[1]]: { status: 'ok', latency_ms: 15, checked_at: BASE_TS, expires_at: BASE_TS + 150, stale: false, source: 'direct_probe', reason: '' },
            [URLS[2]]: { status: 'failed', latency_ms: null, checked_at: BASE_TS, expires_at: BASE_TS + 150, stale: false, source: 'direct_probe', reason: '连接超时' },
        };
        const v5Health = {
            [URLS[0]]: { status: 'ok', latency_ms: 18, checked_at: BASE_TS, expires_at: BASE_TS + 150, runtime_checked_at: BASE_TS, stale: false, source: 'daemon_cache', daemon_state: 'online', daemon_offline: false, reason: '' },
            [URLS[1]]: { status: 'ok', latency_ms: 21, checked_at: BASE_TS, expires_at: BASE_TS + 150, runtime_checked_at: BASE_TS, stale: false, source: 'daemon_cache', daemon_state: 'online', daemon_offline: false, reason: '' },
            [URLS[2]]: { status: 'ok', latency_ms: 24, checked_at: BASE_TS, expires_at: BASE_TS + 150, runtime_checked_at: BASE_TS, stale: false, source: 'daemon_cache', daemon_state: 'online', daemon_offline: false, reason: '' },
        };
        const metricsByUrl = {
            [URLS[0]]: { in_flight: 2, attempts_today: 124, attempts_15m: 18, success_15m: 18, timeouts_15m: 0, failures_15m: 0, rejections_15m: 0, p95_ms: 165 },
            [URLS[1]]: { in_flight: 0, attempts_today: 72, attempts_15m: 9, success_15m: 6, timeouts_15m: 2, failures_15m: 1, rejections_15m: 0, p95_ms: 420 },
            [URLS[2]]: { in_flight: 1, attempts_today: 35, attempts_15m: 5, success_15m: 4, timeouts_15m: 0, failures_15m: 0, rejections_15m: 1, p95_ms: 240 },
        };

        let probePosts = 0;
        const patchCalls = [];
        const recoverCalls = [];
        let getRoutingCount = 0;

        await context.route('**/*', async route => {
            const req = route.request();
            const pathname = new URL(req.url()).pathname;
            if (pathname === '/') return route.fulfill({ contentType: 'text/html', body: html });
            if (pathname.startsWith('/static/')) return route.fulfill({ path: root + pathname });
            if (pathname === '/api/admin/auth') return route.fulfill({ json: { success: true } });
            if (pathname === '/api/admin/config') {
                return route.fulfill({
                    json: {
                        success: true,
                        config: {
                            semester_start: '2026-09-07',
                            database: { type: 'sqlite', sqlite_path: 'data/urp_helper.db', mysql: {} },
                        },
                    },
                });
            }
            if (pathname === '/api/admin/urp-routing') {
                if (req.method() === 'GET') {
                    getRoutingCount += 1;
                    return route.fulfill({ json: makeSnapshot({ settings, version: `v${versionSeq}`, v5vpn, channelState, ztHealth, v5Health, metricsByUrl }) });
                }
                if (req.method() === 'PATCH') {
                    const body = req.postDataJSON();
                    patchCalls.push(body);
                    if (body.transport !== undefined) settings = { ...settings, transport: body.transport };
                    if (body.direct_urls !== undefined) settings = { ...settings, direct_urls: body.direct_urls };
                    versionSeq += 1;
                    return route.fulfill({ json: makeSnapshot({ settings, version: `v${versionSeq}`, v5vpn, channelState, ztHealth, v5Health, metricsByUrl }) });
                }
            }
            if (pathname === '/api/admin/urp-routing/vpn-health') {
                assert.equal(req.method(), 'POST');
                probePosts += 1;
                const snap = makeSnapshot({ settings, version: `v${versionSeq}`, v5vpn, channelState, ztHealth, v5Health, metricsByUrl });
                // 无凭据探活绝不解除隔离
                return route.fulfill({
                    json: {
                        ...snap,
                        reused_cached: probePosts > 1,
                        in_progress: false,
                        cooldown_remaining_s: probePosts > 1 ? 26 : 30,
                    },
                });
            }
            if (pathname === '/api/admin/urp-routing/recover') {
                const body = req.postDataJSON();
                recoverCalls.push(body);
                const ch = channelState[body.url];
                if (ch) {
                    const targetCh = body.transport || 'zerotier';
                    ch[targetCh] = { status: 'verified', checked_at: BASE_TS + 20, reason: '' };
                }
                return route.fulfill({ json: { success: true, message: '教务登录成功，线路已恢复。' } });
            }
            return route.fulfill({ json: { success: true } });
        });

        const page = await context.newPage();
        page.setDefaultTimeout(5000);
        const errs = [];
        page.on('pageerror', e => errs.push(e.message));

        await page.goto('https://urp-admin.test/');
        await page.locator('#admin-key').fill('sysconfig-test-key');
        await page.locator('#admin-login-form button[type="submit"]').click();
        await page.locator('#admin-panel').waitFor();
        if (await page.locator('.admin-nav-toggle').isVisible()) {
            await page.locator('.admin-nav-toggle').click();
        }
        await page.getByRole('tab', { name: '系统配置' }).click();

        // 1. 首屏直接看到「教务线路状态总览」，无 URL 编辑表单，每条启用 URL 全页仅出现 1 次
        const table = page.locator('#urp-lines-table');
        await table.locator('tr.urp-line-row').first().waitFor();
        assert.equal(await table.locator('tr.urp-line-row').count(), 3, '主表仅显示 3 条启用线路');
        assert.equal(await page.locator('#urp-lines-drawer').isVisible(), false, 'URL 编辑抽屉默认关闭');
        for (const enabledUrl of URLS.slice(0, 3)) {
            assert.equal(await page.locator('#tab-config').getByText(enabledUrl, { exact: true }).count(), 1, `启用线路 ${enabledUrl} 全页仅出现 1 次`);
        }
        // 停用线路 9004 不出现在主表，但表尾显示极简提示
        assert.equal(await table.getByText(URLS[3], { exact: true }).count(), 0);
        assert.match(await page.locator('#urp-disabled-lines-hint').textContent(), /另有 1 条已停用线路/);
        assert.equal(await page.locator('#urp-manage-lines-count').textContent(), '4');

        // 2. 390px/1440px 绝对零横向滚动溢出
        assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false, `${width}px 首屏不得出现横向溢出`);

        // 3. 「本学期第一周」常驻可见，数据库配置与归档旧绑定默认折叠且可展开
        assert.equal(await page.locator('#semester-section').isVisible(), true);
        assert.equal(await page.locator('#semester-start').inputValue(), '2026-09-07');
        assert.equal(await page.locator('#advanced-database-details').evaluate(el => el.open), false);
        assert.equal(await page.locator('#advanced-archive-details').evaluate(el => el.open), false);
        assert.match(await page.locator('#database-summary-badge').textContent(), /当前：SQLite 本机/);

        // 4. 9002 明确展示「可达但已隔离」
        const row9002 = table.locator(`tr.urp-line-row[data-line-url="${URLS[1]}"]`);
        assert.equal(await row9002.getByText('可达但已隔离', { exact: true }).count(), 1);

        if (captureScreenshots && screenshotDir) {
            fs.mkdirSync(screenshotDir, { recursive: true });
            const tag = width >= 1000 ? `desktop-${width}-${colorScheme}` : `mobile-${width}-${colorScheme}`;
            await page.screenshot({ path: path.join(screenshotDir, `sysconfig-${tag}.png`), fullPage: false });
        }

        // 5. 展开「数据库配置」和「归档旧绑定」手风琴
        await page.locator('#advanced-database-details summary').click();
        assert.equal(await page.locator('#advanced-database-details').evaluate(el => el.open), true);
        assert.equal(await page.locator('#database-sqlite-path').isVisible(), true);
        await page.locator('#advanced-database-details summary').click();

        await page.locator('#advanced-archive-details summary').click();
        assert.equal(await page.locator('#advanced-archive-details').evaluate(el => el.open), true);
        assert.equal(await page.locator('#archive-preview-button').isVisible(), true);
        await page.locator('#advanced-archive-details summary').click();

        // 6. 行展开显示完整指标（进行中、今日尝试、超时、其他连接失败、拒登、通道验证详情）
        await row9002.locator('.urp-expand-btn').click();
        const detail9002 = table.locator(`tr.urp-line-detail-row[data-detail-for="${URLS[1]}"]`);
        await detail9002.waitFor();
        const detailText = await detail9002.textContent();
        assert.match(detailText, /今日尝试.*72/);
        assert.match(detailText, /近 15m 超时.*2/);
        assert.match(detailText, /近 15m 其他连接失败.*1/);
        assert.match(detailText, /ZeroTier 验证态：已隔离/);
        assert.match(detailText, /V5VPN 验证态：登录已验证/);
        assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false);

        // 7. 「刷新快照」只发只读 GET，不发主动探测 POST
        const beforeGet = getRoutingCount;
        await page.locator('#sysconfig-refresh-snapshot').click();
        await page.waitForFunction((prev) => window.__dummy || true);
        await page.waitForTimeout(80);
        assert.ok(getRoutingCount > beforeGet, '刷新快照应发起 GET 请求');
        assert.equal(probePosts, 0, '刷新快照绝不得发起主动探测 POST');

        // 8. 「检测连通性」发 POST .../vpn-health 但绝不解除 9002 生产隔离，且触发冷却复用提示
        await page.locator('#urp-vpn-compare-refresh').click();
        await page.waitForFunction(() => document.getElementById('urp-vpn-compare-refresh')?.textContent.includes('冷却中'));
        assert.equal(probePosts, 1);
        assert.equal(await row9002.getByText('可达但已隔离', { exact: true }).count(), 1, '无凭据检测绝不解除隔离');
        await page.locator('#urp-vpn-compare-refresh').click();
        await page.locator('#urp-overview-status').getByText(/冷却期内已复用最近缓存/).waitFor();
        assert.equal(probePosts, 2);

        // 9. 顶栏直接切换生效模式到 V5VPN -> 走 PATCH，且 ZeroTier 隔离的 9002 切至 V5VPN 不再误标红
        await page.locator('#urp-mode-segmented button[data-transport="v5vpn"]').click();
        await page.locator('#urp-overview-status').getByText(/生效模式已切换为「V5VPN 客户端」/).waitFor();
        assert.equal(patchCalls.at(-1).transport, 'v5vpn');
        assert.equal(patchCalls.at(-1).direct_urls, undefined, '切模式与编辑 URL 彻底解耦');
        assert.equal(await row9002.getByText('登录已验证', { exact: true }).count(), 1, '切至 V5VPN 后 9002 不再被 ZeroTier 隔离误标红');
        assert.equal(await row9002.getByText('可达但已隔离').count(), 0);

        // 切回 ZeroTier，9002 仍保留 ZeroTier 隔离态并可点击「验证并恢复」
        await page.locator('#urp-mode-segmented button[data-transport="zerotier"]').click();
        await page.locator('#urp-overview-status').getByText(/生效模式已切换为「ZeroTier 直连」/).waitFor();
        assert.equal(await row9002.getByText('可达但已隔离', { exact: true }).count(), 1);

        // 10. 仅「验证并恢复」触发恢复流程（手动弹窗含 HTTP 同意）
        await row9002.getByRole('button', { name: /验证并恢复/ }).click();
        const recoveryModal = page.locator('#urp-recovery-modal');
        await recoveryModal.waitFor({ state: 'visible' });
        assert.match(await recoveryModal.locator('#urp-recovery-channel').textContent(), /ZeroTier/);
        await recoveryModal.locator('[name="username"]').fill('probe-user');
        await recoveryModal.locator('[name="password"]').fill('probe-pass');
        await recoveryModal.locator('[name="allow_http"]').check();
        await recoveryModal.locator('button[type="submit"]').click();
        await page.locator('#urp-overview-status').getByText(/教务登录成功，线路已恢复/).waitFor();
        assert.equal(recoverCalls.length, 1);
        assert.equal(recoverCalls[0].url, URLS[1]);
        assert.equal(recoverCalls[0].transport, 'zerotier');
        assert.equal(await row9002.getByText('登录已验证', { exact: true }).count(), 1);

        // 11. 「管理线路」抽屉：未保存修改关闭拦截 + 停用/新增保存退出主表
        await page.locator('#urp-manage-lines-btn').click();
        const drawer = page.locator('#urp-lines-drawer');
        await drawer.waitFor({ state: 'visible' });
        assert.equal(await drawer.locator('#urp-drawer-dirty-badge').isVisible(), false, '刚打开抽屉未编辑时不应显示未保存修改徽章');
        if (captureScreenshots && screenshotDir && width >= 1000 && colorScheme === 'light') {
            await page.screenshot({ path: path.join(screenshotDir, `sysconfig-desktop-${width}-drawer.png`), fullPage: false });
        }

        // 停用第 3 条线路（9003）触发 dirty 状态
        await drawer.locator('.urp-routing-direct-line').nth(2).locator('input[name="enabled"]').uncheck();
        assert.equal(await drawer.locator('#urp-drawer-dirty-badge').isVisible(), true);

        // 拦截关闭确认：选取消时保持抽屉打开且保留修改
        page.once('dialog', d => d.dismiss());
        await drawer.locator('#urp-drawer-close').click();
        assert.equal(await drawer.isVisible(), true, '取消关闭确认后抽屉应保持打开');
        assert.equal(await drawer.locator('.urp-routing-direct-line').nth(2).locator('input[name="enabled"]').isChecked(), false);

        // 点击「保存地址列表」-> 走 PATCH direct_urls，9003 退出主表且抽屉自动关闭
        await drawer.locator('#urp-drawer-save').click();
        await drawer.waitFor({ state: 'hidden' });
        assert.equal(patchCalls.at(-1).transport, undefined);
        assert.equal(patchCalls.at(-1).direct_urls[2].enabled, false);
        assert.equal(await table.locator('tr.urp-line-row').count(), 2, '停用 9003 后主表仅剩 2 条活跃线路');
        assert.match(await page.locator('#urp-disabled-lines-hint').textContent(), /另有 2 条已停用线路/);
        assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false);

        // 12. 离开「系统配置」Tab 清理定时器，切回正常恢复
        if (await page.locator('.admin-nav-toggle').isVisible()) await page.locator('.admin-nav-toggle').click();
        await page.getByRole('tab', { name: '个人状态' }).click();
        const timersStopped = await page.evaluate(() => (
            urpVpnCompareState.expiryTimer === null
            && urpVpnCompareState.ttlTickTimer === null
            && urpVpnCompareState.cooldownTimer === null
        ));
        assert.equal(timersStopped, true, '离开系统配置 Tab 后必须清理所有定时器');

        assert.deepEqual(errs, [], '页面不得产生运行时 JS 错误');
    } finally {
        await context.close();
    }
}

// 回归 P1-1 与 P1-2：
// 1. 首次 GET 未完成或 503 失败时打开「管理线路」，增/删/保存全部禁用且强拦截提交（不取消在途 GET，不发空列表 PATCH）；
// 2. 草稿绑定初始 draftBaseVersion，后台刷新带回版本 B 时不借用 B 覆盖他人修改，409 冲突后必须显式点击「重新加载最新配置」才能重新编辑保存。
async function runDrawerSafetyAndOptimisticLockRegression(browser, width, colorScheme) {
    const context = await browser.newContext({ viewport: { width, height: 900 }, colorScheme });
    try {
        let serverVersion = 'ver-A';
        let serverSettings = {
            transport: 'zerotier',
            direct_urls: [
                { url: URLS[0], enabled: true },
                { url: URLS[1], enabled: true },
            ],
        };
        const v5vpn = { online: true, ports: [9001, 9002, 9003, 9004], latency_ms: 19, checked_at: BASE_TS };
        const channelState = {};
        const ztHealth = {};
        const v5Health = {};
        const metricsByUrl = {};

        let getCount = 0;
        let releaseInitialGet;
        const initialGetHeld = new Promise(resolve => { releaseInitialGet = resolve; });
        let initialGetStartedResolve;
        const initialGetStarted = new Promise(resolve => { initialGetStartedResolve = resolve; });
        let initialGetAborted = false;
        const patchRequests = [];

        await context.route('**/*', async route => {
            const req = route.request();
            const pathname = new URL(req.url()).pathname;
            if (pathname === '/') return route.fulfill({ contentType: 'text/html', body: html });
            if (pathname.startsWith('/static/')) return route.fulfill({ path: root + pathname });
            if (pathname === '/api/admin/auth') return route.fulfill({ json: { success: true } });
            if (pathname === '/api/admin/config') {
                return route.fulfill({ json: { success: true, config: { semester_start: '2026-09-07' } } });
            }
            if (pathname === '/api/admin/urp-routing') {
                if (req.method() === 'GET') {
                    getCount += 1;
                    if (getCount === 1) {
                        initialGetStartedResolve();
                        await initialGetHeld;
                        return route.fulfill({ status: 503, json: { success: false, message: '首次加载 503 暂不可用' } });
                    }
                    return route.fulfill({
                        json: makeSnapshot({
                            settings: serverSettings, version: serverVersion, v5vpn, channelState, ztHealth, v5Health, metricsByUrl,
                        }),
                    });
                }
                if (req.method() === 'PATCH') {
                    const body = req.postDataJSON();
                    patchRequests.push(body);
                    if (!body.config_version) {
                        return route.fulfill({ status: 400, json: { success: false, message: '缺少配置版本' } });
                    }
                    if (body.config_version !== serverVersion) {
                        const latest = makeSnapshot({
                            settings: serverSettings, version: serverVersion, v5vpn, channelState, ztHealth, v5Health, metricsByUrl,
                        });
                        return route.fulfill({
                            status: 409,
                            json: { ...latest, success: false, code: 'config_version_conflict', message: '线路配置已被其他会话修改，请刷新后重试。' },
                        });
                    }
                    if (body.direct_urls !== undefined) {
                        serverSettings = { ...serverSettings, direct_urls: body.direct_urls };
                        serverVersion = 'ver-C';
                    }
                    return route.fulfill({
                        json: makeSnapshot({
                            settings: serverSettings, version: serverVersion, v5vpn, channelState, ztHealth, v5Health, metricsByUrl,
                        }),
                    });
                }
            }
            if (pathname === '/api/admin/urp-routing/vpn-health') {
                // 模拟另一会话已把配置更新到 ver-B（新增 9003）
                return route.fulfill({
                    json: {
                        ...makeSnapshot({
                            settings: serverSettings, version: serverVersion, v5vpn, channelState, ztHealth, v5Health, metricsByUrl,
                        }),
                        reused_cached: false,
                        in_progress: false,
                        cooldown_remaining_s: 0,
                    },
                });
            }
            return route.fulfill({ json: { success: true } });
        });

        const page = await context.newPage();
        page.setDefaultTimeout(5000);
        const errs = [];
        page.on('pageerror', e => errs.push(e.message));
        page.on('requestfailed', req => {
            if (new URL(req.url()).pathname === '/api/admin/urp-routing') initialGetAborted = true;
        });

        await page.goto('https://urp-admin.test/');
        await page.locator('#admin-key').fill('sysconfig-test-key');
        await page.locator('#admin-login-form button[type="submit"]').click();
        await page.locator('#admin-panel').waitFor();
        if (await page.locator('.admin-nav-toggle').isVisible()) await page.locator('.admin-nav-toggle').click();
        await page.getByRole('tab', { name: '系统配置' }).click();
        await initialGetStarted;

        // P1-1a: 首次 GET 在途时打开抽屉 -> 全部控件禁用，且脚本强行触发表单提交也不得取消 GET 或发空列表 PATCH
        await page.locator('#urp-manage-lines-btn').click();
        const drawer = page.locator('#urp-lines-drawer');
        await drawer.waitFor({ state: 'visible' });
        assert.equal(await drawer.locator('fieldset').evaluate(el => el.disabled), true);
        assert.equal(await drawer.locator('#urp-routing-add').isDisabled(), true);
        assert.equal(await drawer.locator('#urp-drawer-save').isDisabled(), true);
        await page.evaluate(() => {
            document.getElementById('urp-routing-form')?.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
            requestUrpRouting({ patchDirectUrls: [] });
        });
        await page.waitForTimeout(80);
        assert.equal(patchRequests.length, 0, '未加载完成前绝不能发送 PATCH 清空直连线路');
        assert.equal(initialGetAborted, false, '未加载态提交拦截绝不能取消在途 GET');

        // P1-1b: 放行首次 GET 返回 503 -> 抽屉内控件仍全部禁用，仍拦截提交
        releaseInitialGet();
        await page.locator('#urp-overview-status').getByText(/503/).waitFor();
        assert.equal(await drawer.locator('#urp-routing-add').isDisabled(), true);
        assert.equal(await drawer.locator('#urp-drawer-save').isDisabled(), true);
        await page.evaluate(() => requestUrpRouting({ patchDirectUrls: [] }));
        await page.waitForTimeout(50);
        assert.equal(patchRequests.length, 0, '503 未加载态绝不能发送 PATCH');
        await drawer.locator('#urp-drawer-close').click();

        // 正常刷新拿到 ver-A，打开抽屉编辑（产生基于 ver-A 的脏草稿）
        await page.locator('#sysconfig-refresh-snapshot').click();
        await page.locator('#urp-lines-table tr.urp-line-row').first().waitFor();
        await page.locator('#urp-manage-lines-btn').click();
        await drawer.waitFor({ state: 'visible' });
        assert.equal(await drawer.locator('#urp-drawer-save').isDisabled(), false);
        await drawer.locator('.urp-routing-direct-line').nth(1).locator('input[name="enabled"]').uncheck();
        assert.equal(await drawer.locator('#urp-drawer-dirty-badge').isVisible(), true);

        // P1-2a: 另一会话把服务端配置更新为 ver-B（新增 9003），后台刷新返回 ver-B
        serverVersion = 'ver-B';
        serverSettings = {
            transport: 'zerotier',
            direct_urls: [
                { url: URLS[0], enabled: true },
                { url: URLS[1], enabled: true },
                { url: URLS[2], enabled: true },
            ],
        };
        await page.evaluate(() => refreshUrpVpnComparison());
        await page.waitForFunction(() => urpRoutingState.configVersion === 'ver-B');
        // 草稿仍绑定初始版本 ver-A，不得借用全局 ver-B
        assert.equal(await page.evaluate(() => urpRoutingState.draftBaseVersion), 'ver-A');

        // 点击保存 -> 必须携带 ver-A，命中服务端 409 冲突
        await drawer.locator('#urp-drawer-save').click();
        await drawer.locator('#urp-routing-config-status').getByText(/重新加载最新配置/).waitFor();
        assert.equal(patchRequests.length, 1);
        assert.equal(patchRequests[0].config_version, 'ver-A', '草稿提交必须携带初始版本 ver-A 而非借用 ver-B');

        // P1-2b: 409 后保存按钮禁用且强拦截直接重试，「重新加载最新配置」按钮显示
        assert.equal(await drawer.locator('#urp-drawer-save').isDisabled(), true);
        assert.equal(await drawer.locator('#urp-drawer-reload').isVisible(), true);
        await page.evaluate(() => requestUrpRouting({ patchDirectUrls: [{ url: 'http://192.168.16.207:9001/', enabled: true }] }));
        await page.waitForTimeout(60);
        assert.equal(patchRequests.length, 1, '409 冲突未显式重载前禁止直接沿用新版本重发旧草稿');

        // 点击「重新加载最新配置」-> 载入 ver-B 的 3 条线路，解除冲突锁定后编辑并成功提交 ver-B
        await drawer.locator('#urp-drawer-reload').click();
        assert.equal(await drawer.locator('#urp-drawer-reload').isVisible(), false);
        assert.equal(await drawer.locator('.urp-routing-direct-line').count(), 3);
        assert.equal(await page.evaluate(() => urpRoutingState.draftBaseVersion), 'ver-B');
        await drawer.locator('.urp-routing-direct-line').nth(2).locator('input[name="enabled"]').uncheck();
        await drawer.locator('#urp-drawer-save').click();
        await drawer.waitFor({ state: 'hidden' });
        assert.equal(patchRequests.length, 2);
        assert.equal(patchRequests[1].config_version, 'ver-B');
        assert.equal(patchRequests[1].direct_urls.length, 3);
        assert.equal(patchRequests[1].direct_urls[2].enabled, false);
        assert.deepEqual(errs, []);
    } finally {
        await context.close();
    }
}

(async () => {
    const browser = await chromium.launch({ channel: 'chrome', headless: true });
    try {
        await runScenario(browser, 1440, 'light', true);
        await runScenario(browser, 1440, 'dark', true);
        await runScenario(browser, 390, 'light', true);
        await runScenario(browser, 390, 'dark', true);
        for (const [width, colorScheme] of [[1440, 'light'], [390, 'dark']]) {
            await runDrawerSafetyAndOptimisticLockRegression(browser, width, colorScheme);
        }
        console.log('系统配置重构浏览器全量回归通过（1440px/390px 浅色与深色，含未加载防清空与乐观锁草稿保护）');
    } finally {
        await browser.close();
    }
})().catch(error => {
    console.error(error);
    process.exitCode = 1;
});
