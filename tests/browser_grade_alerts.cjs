const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright');

const root = path.resolve(__dirname, '..');
const { renderedIndex } = require('./browser_schedule_actions.cjs');
const rawHtml = renderedIndex
    .replace('<head>', '<head>\n    <meta name="csrf-token" content="mock-csrf-token-2026">');

const output = process.env.GRADE_SCREENSHOTS || path.join(root, 'artifacts/grade-alerts-preview');
const term = '2026-2027学年第一学期';

const gradeFixtures = {
    '/api/grades/latest_summary': {
        success: true,
        semester: term,
        passed: [
            { course: '数据结构与算法', credit: '4', score: '93' },
            { course: '操作系统原理', credit: '3.5', score: '88' },
            { course: '概率论与数理统计', credit: '3', score: '84' },
        ],
        failed: { current: [], past: [] },
    },
    '/api/grades/gpa': {
        success: true,
        gpa: {
            '学分绩点': '3.82',
            '学位绩点': '3.90',
            '加权学分学位绩点': '3.86',
            '学期绩点明细': [{ '学年学期': term, '学分绩点': '3.82', '总学分': '10.5' }],
        },
    },
    '/api/grades/latest_makeup': {
        success: true,
        latest_session: null,
        latest_published: null,
    },
};

function maskEmail(email) {
    const parts = String(email).split('@');
    if (parts.length !== 2) return email;
    const local = parts[0];
    const head = local.slice(0, Math.min(2, local.length));
    return `${head}***@${parts[1]}`;
}

async function assertTriggerLayoutAndA11y(page, viewportWidth, label) {
    const metrics = await page.evaluate(() => {
        const trigger = document.getElementById('grade-alerts-trigger');
        const overview = document.getElementById('grades-overview');
        const result = document.getElementById('grades-result');
        const triggerRect = trigger.getBoundingClientRect();
        const overviewRect = overview.getBoundingClientRect();
        const resultRect = result.getBoundingClientRect();
        return {
            overflow: document.documentElement.scrollWidth > innerWidth + 1,
            hasMiddot: /\u00b7/.test(trigger.innerText || ''),
            hasLegacyBox: Boolean(document.getElementById('grade-alerts-entry')),
            triggerHeight: Math.round(triggerRect.height * 10) / 10,
            triggerRight: Math.round(triggerRect.right * 10) / 10,
            overviewTop: Math.round(overviewRect.top),
            resultTop: Math.round(resultRect.top),
            viewportHeight: innerHeight,
        };
    });

    assert.equal(metrics.hasLegacyBox, false, `${label}: legacy big box removed`);
    assert.equal(metrics.overflow, false, `${label}: no horizontal overflow`);
    assert.equal(metrics.hasMiddot, false, `${label}: zero middots in trigger`);
    assert.ok(metrics.triggerHeight >= 44, `${label}: trigger height >= 44px (${metrics.triggerHeight})`);
    assert.ok(metrics.triggerRight <= viewportWidth + 1, `${label}: trigger fits viewport (${metrics.triggerRight} <= ${viewportWidth})`);
    assert.ok(metrics.overviewTop < metrics.viewportHeight * 0.55, `${label}: GPA overview sits cleanly in first screen (${metrics.overviewTop}px)`);
    assert.ok(metrics.resultTop < metrics.viewportHeight * 0.85, `${label}: grades table starts in first screen (${metrics.resultTop}px)`);
}

async function assertModalLayoutAndA11y(page, viewportWidth, label) {
    const metrics = await page.locator('#grade-alerts-modal').evaluate(modal => {
        const card = modal.querySelector('.grade-alerts-modal-card');
        const text = card.innerText || '';
        const modalZ = Number(getComputedStyle(modal).zIndex) || 0;
        const nav = document.getElementById('mobile-bottom-nav');
        const navZ = nav ? (Number(getComputedStyle(nav).zIndex) || 0) : 0;
        const controls = Array.from(card.querySelectorAll('button, input[type="email"], input[type="text"], label.grade-alerts-check'))
            .filter(node => {
                const style = getComputedStyle(node);
                const rect = node.getBoundingClientRect();
                return style.display !== 'none' && style.visibility !== 'hidden' && rect.width > 0 && rect.height > 0;
            })
            .map(node => {
                const rect = node.getBoundingClientRect();
                return {
                    tag: node.tagName.toLowerCase(),
                    text: (node.textContent || node.getAttribute('placeholder') || node.id || '').trim().slice(0, 24),
                    height: Math.round(rect.height * 10) / 10,
                    right: Math.round(rect.right * 10) / 10,
                };
            });
        return {
            role: modal.getAttribute('role'),
            ariaModal: modal.getAttribute('aria-modal'),
            overflow: document.documentElement.scrollWidth > innerWidth + 1,
            hasMiddot: /\u00b7/.test(text),
            modalZ,
            navZ,
            controls,
        };
    });

    assert.equal(metrics.role, 'dialog', `${label}: role="dialog"`);
    assert.equal(metrics.ariaModal, 'true', `${label}: aria-modal="true"`);
    assert.equal(metrics.overflow, false, `${label}: no horizontal overflow`);
    assert.equal(metrics.hasMiddot, false, `${label}: zero middots in modal`);
    assert.ok(metrics.modalZ > metrics.navZ, `${label}: modal z-index (${metrics.modalZ}) > bottom nav (${metrics.navZ})`);
    for (const control of metrics.controls) {
        assert.ok(control.height >= 44, `${label}: ${control.tag}(${control.text}) height >= 44px (${control.height})`);
        assert.ok(control.right <= viewportWidth + 1, `${label}: ${control.tag}(${control.text}) fits viewport (${control.right} <= ${viewportWidth})`);
    }
}

async function createMockContext(browser, { width, height, theme = 'workspace', dark = false, initialState }) {
    const context = await browser.newContext({
        viewport: { width, height },
        colorScheme: dark ? 'dark' : 'light',
        reducedMotion: 'reduce',
    });
    await context.addInitScript(({ theme, scheme }) => {
        localStorage.setItem('urp_ui_template', theme);
        localStorage.setItem('urp_ui_color_mode', scheme);
        localStorage.setItem('device_id', 'offline-grade-alerts-device');
    }, { theme, scheme: dark ? 'dark' : 'light' });

    const server = {
        alertState: { ...initialState },
        failNextGet: false,
        failNextEnable: false,
        log: [],
    };

    await context.route('**/*', async route => {
        const req = route.request();
        const url = new URL(req.url());
        const pathname = url.pathname;
        if (pathname === '/') return route.fulfill({ contentType: 'text/html; charset=utf-8', body: rawHtml });
        if (pathname.startsWith('/static/')) return route.fulfill({ path: root + pathname });
        if (pathname === '/api/check_bind') {
            return route.fulfill({ json: { success: true, bound: true, username: '2415108118' } });
        }
        if (pathname === '/api/check_login_status') {
            return route.fulfill({ json: { success: true, logged_in: true } });
        }
        if (pathname === '/api/member/status') {
            return route.fulfill({ json: { success: true, data: { is_member: true, member_type: 'basic', grades_require_member: true } } });
        }
        if (pathname === '/api/grade-alerts' && req.method() === 'GET') {
            server.log.push({ method: 'GET', pathname, headers: req.headers() });
            if (server.failNextGet) {
                server.failNextGet = false;
                return route.fulfill({ status: 503, json: { ok: false, message: '提醒服务暂时不可用，请点击重试。' } });
            }
            return route.fulfill({ json: server.alertState });
        }
        if (pathname === '/api/grade-alerts/send-code' && req.method() === 'POST') {
            const body = req.postDataJSON();
            server.log.push({ method: 'POST', pathname, body, headers: req.headers() });
            return route.fulfill({ json: { ok: true, message: `验证码已发送至 ${maskEmail(body.email)}，5 分钟内有效。`, cooldown_seconds: 3 } });
        }
        if (pathname === '/api/grade-alerts/enable' && req.method() === 'POST') {
            const body = req.postDataJSON();
            server.log.push({ method: 'POST', pathname, body, headers: req.headers() });
            if (server.failNextEnable) {
                server.failNextEnable = false;
                return route.fulfill({ status: 400, json: { ok: false, message: '验证码不正确，请核对后重试。' } });
            }
            server.alertState = {
                ok: true,
                state: 'active',
                masked_email: maskEmail(body.email),
                last_checked_at: '2026-12-23T14:35:00+08:00',
                include_scores: Boolean(body.include_scores),
                message: '',
            };
            return route.fulfill({ json: { ok: true, message: '出分邮箱提醒已开启并生效。' } });
        }
        if (pathname === '/api/grade-alerts/disable' && req.method() === 'POST') {
            const body = req.postDataJSON();
            server.log.push({ method: 'POST', pathname, body, headers: req.headers() });
            server.alertState = {
                ok: true,
                state: 'off',
                masked_email: '',
                last_checked_at: null,
                include_scores: false,
                message: '',
            };
            return route.fulfill({ json: { ok: true, message: '已关闭出分邮箱提醒。' } });
        }
        if (pathname.startsWith('/api/grades/')) {
            if (pathname === '/api/grades/gpa' && server.holdGpa) await server.holdGpa;
            return route.fulfill({ json: gradeFixtures[pathname] || { success: true, grades: [], semesters: [term] } });
        }
        return route.fulfill({ json: { success: true, announcements: [], unread_count: 0, event: null, data: {} } });
    });

    const page = await context.newPage();
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));

    await page.goto('http://urp.test/');
    await page.waitForFunction(() => window.URP?.store.getState().currentUsername === '2415108118');
    await page.evaluate(() => switchPage('grades'));
    await page.locator('#grades-content').getByText('数据结构与算法').waitFor({ state: 'visible' });

    return { context, page, server, errors };
}

async function runFullFlow(browser, { width, height, tag, theme = 'workspace', dark = false, takeScreenshots = true }) {
    const { context, page, server, errors } = await createMockContext(browser, {
        width,
        height,
        theme,
        dark,
        initialState: {
            ok: true,
            state: 'off',
            masked_email: '',
            last_checked_at: null,
            include_scores: false,
            message: '',
        },
    });

    try {
        // 1. Default clean first-screen grades + compact header trigger
        await page.waitForFunction(() => document.getElementById('grade-alerts-trigger')?.dataset.state === 'off');
        assert.equal(await page.locator('#grade-alerts-modal').isVisible(), false);
        await page.locator('#grades-reload[aria-busy="false"]').waitFor();
        assert.equal(await page.locator('#grades-kpi-gpa').innerText(), '3.82');
        await assertTriggerLayoutAndA11y(page, width, `${tag}-off`);
        if (takeScreenshots) {
            await page.screenshot({ path: path.join(output, `${tag}-01-off.png`), fullPage: false, animations: 'disabled' });
        }

        // 2. Open modal -> defaults unchecked -> Escape closes & restores focus to trigger
        await page.locator('#grade-alerts-trigger').click();
        await page.locator('#grade-alerts-modal.active').waitFor({ state: 'visible' });
        assert.equal(await page.locator('#grade-alerts-consent').isChecked(), false);
        assert.equal(await page.locator('#grade-alerts-include-scores').isChecked(), false);
        assert.equal(await page.evaluate(() => document.activeElement?.id), 'grade-alerts-email');

        await page.keyboard.press('Escape');
        await page.locator('#grade-alerts-modal').waitFor({ state: 'hidden' });
        assert.equal(await page.evaluate(() => document.activeElement?.id), 'grade-alerts-trigger');

        // Re-open for full setup
        await page.locator('#grade-alerts-trigger').click();
        await page.locator('#grade-alerts-modal.active').waitFor({ state: 'visible' });

        // 3. Send code + cooldown + CSRF header
        await page.locator('#grade-alerts-email').fill('alice@example.edu.cn');
        await page.locator('#grade-alerts-send-code').click();
        await page.locator('#grade-alerts-feedback').getByText(/验证码已发送/).waitFor({ state: 'visible' });
        assert.match(await page.locator('#grade-alerts-send-code').innerText(), /秒后重发/);
        assert.equal(await page.locator('#grade-alerts-send-code').isDisabled(), true);
        const sendCall = server.log.find(item => item.pathname === '/api/grade-alerts/send-code');
        assert.equal(sendCall.headers['x-device-id'], 'offline-grade-alerts-device');
        assert.equal(sendCall.headers['x-csrf-token'], 'mock-csrf-token-2026');
        await assertModalLayoutAndA11y(page, width, `${tag}-setup`);
        if (takeScreenshots) {
            await page.screenshot({ path: path.join(output, `${tag}-02-setup-cooldown.png`), fullPage: false, animations: 'disabled' });
        }

        // 4. Consent guard prevents submit without checking consent
        await page.locator('#grade-alerts-code').fill('482910');
        await page.locator('#grade-alerts-submit').click();
        await page.locator('#grade-alerts-consent-error').waitFor({ state: 'visible' });
        assert.equal(server.log.filter(item => item.pathname === '/api/grade-alerts/enable').length, 0);

        // 5. Server enable error preserves user input, then retry succeeds
        await page.locator('#grade-alerts-consent').check();
        server.failNextEnable = true;
        await page.locator('#grade-alerts-submit').click();
        await page.locator('#grade-alerts-form-error').getByText(/验证码不正确/).waitFor({ state: 'visible' });
        assert.equal(await page.locator('#grade-alerts-email').inputValue(), 'alice@example.edu.cn');
        assert.equal(await page.locator('#grade-alerts-code').inputValue(), '482910');

        await page.locator('#grade-alerts-submit').click();
        await page.locator('#grade-alerts-badge', { hasText: '已开启' }).waitFor({ state: 'visible' });
        assert.equal(await page.locator('#grade-alerts-form-section').isVisible(), false);
        const activeMeta = await page.locator('#grade-alerts-meta').innerText();
        assert.match(activeMeta, /al\*\*\*@example\.edu\.cn/);
        assert.match(activeMeta, /仅提示出分/);
        assert.match(activeMeta, /2026-12-23 14:35/);
        await assertModalLayoutAndA11y(page, width, `${tag}-active-modal`);
        if (takeScreenshots) {
            await page.screenshot({ path: path.join(output, `${tag}-03-active-modal.png`), fullPage: false, animations: 'disabled' });
        }

        // Close modal and verify trigger shows green active status
        await page.locator('#grade-alerts-close').click();
        await page.locator('#grade-alerts-modal').waitFor({ state: 'hidden' });
        assert.equal(await page.locator('#grade-alerts-trigger').getAttribute('data-indicator'), 'success');
        assert.equal(await page.locator('#grade-alerts-trigger-status').innerText(), '已开启');
        await assertTriggerLayoutAndA11y(page, width, `${tag}-active-trigger`);

        // 6. Rebind with include_scores = true, then inspect disable confirm & disable
        await page.locator('#grade-alerts-trigger').click();
        await page.locator('#grade-alerts-modal.active').waitFor({ state: 'visible' });
        await page.locator('#grade-alerts-edit-toggle').click();
        await page.locator('#grade-alerts-form-section').waitFor({ state: 'visible' });
        assert.equal(await page.locator('#grade-alerts-consent').isChecked(), false);
        await page.locator('#grade-alerts-email').fill('bob.chen@campus.edu.cn');
        await page.locator('#grade-alerts-code').fill('901234');
        await page.locator('#grade-alerts-include-scores').check();
        await page.locator('#grade-alerts-consent').check();
        await page.locator('#grade-alerts-submit').click();
        await page.locator('#grade-alerts-meta').getByText(/bo\*\*\*@campus\.edu\.cn/).waitFor({ state: 'visible' });
        assert.match(await page.locator('#grade-alerts-meta').innerText(), /含具体分数/);

        // Disable trigger -> confirm box -> Escape cancels confirm without closing modal -> click trigger again -> confirm disable
        await page.locator('#grade-alerts-disable-trigger').click();
        await page.locator('#grade-alerts-disable-confirm-box').waitFor({ state: 'visible' });
        await assertModalLayoutAndA11y(page, width, `${tag}-disable-confirm`);
        if (takeScreenshots) {
            await page.screenshot({ path: path.join(output, `${tag}-04-disable-confirm.png`), fullPage: false, animations: 'disabled' });
        }
        await page.keyboard.press('Escape');
        await page.locator('#grade-alerts-disable-confirm-box').waitFor({ state: 'hidden' });
        assert.equal(await page.locator('#grade-alerts-modal.active').isVisible(), true);

        await page.locator('#grade-alerts-disable-trigger').click();
        await page.locator('#grade-alerts-disable-confirm').click();
        await page.locator('#grade-alerts-badge', { hasText: '未开启' }).waitFor({ state: 'visible' });
        await page.locator('#grade-alerts-close').click();
        await page.locator('#grade-alerts-modal').waitFor({ state: 'hidden' });

        // 7. Verify ordinary grade query toolbar still works normally
        await page.locator('.gw-nav [data-grade-query="gpa"]').click();
        await page.locator('#grades-content .grade-trend-total .gpa-value', { hasText: '3.82' }).waitFor({ state: 'visible' });
        assert.match(await page.locator('#grades-content').innerText(), /累计学分绩点\s*3\.82/);
        await page.locator('.gw-nav [data-grade-query="summary"]').click();
        await page.locator('#grades-content').getByText('数据结构与算法').waitFor({ state: 'visible' });

        // 8. Verify error -> retry -> recovery + nonmember / unbound guidance
        // 提醒状态、成绩概览和绩点是独立请求。刻意让提醒先失败、绩点最后到达。
        let releaseGpa;
        server.holdGpa = new Promise(resolve => { releaseGpa = resolve; });
        server.failNextGet = true;
        try {
            await page.evaluate(() => switchPage('grades'));
            await page.waitForFunction(() => document.getElementById('grade-alerts-trigger')?.dataset.state === 'load_error');
            await page.locator('#grades-content').getByText('数据结构与算法').waitFor();
            assert.equal(await page.locator('#grades-gpa-note').innerText(), '查询中');
        } finally {
            releaseGpa();
            server.holdGpa = null;
        }
        await page.locator('#grades-reload[aria-busy="false"]').waitFor();
        assert.equal(await page.locator('#grades-kpi-gpa').innerText(), '3.82');

        server.alertState = {
            ok: true,
            state: 'nonmember',
            masked_email: '',
            last_checked_at: null,
            include_scores: false,
            message: '出分邮箱提醒仅限有效会员使用，开通后可在新成绩发布时自动邮件通知。',
        };
        await page.locator('#grade-alerts-trigger').click();
        await page.locator('#grade-alerts-modal.active').waitFor({ state: 'visible' });
        await page.locator('#grade-alerts-badge', { hasText: '会员专享' }).waitFor({ state: 'visible' });
        await assertModalLayoutAndA11y(page, width, `${tag}-nonmember`);
        if (takeScreenshots) {
            await page.screenshot({ path: path.join(output, `${tag}-05-nonmember.png`), fullPage: false, animations: 'disabled' });
        }
        await page.locator('#grade-alerts-summary-actions [data-grade-alerts-action="member"]').click();
        await page.waitForFunction(() => document.getElementById('page-member')?.classList.contains('active'));

        // Switch back to grades with unbound state and verify login guidance
        server.alertState = {
            ok: true,
            state: 'unbound',
            masked_email: '',
            last_checked_at: null,
            include_scores: false,
            message: '当前为临时登录，请先绑定教务账号后再开启出分提醒。',
        };
        await page.evaluate(() => switchPage('grades'));
        await page.waitForFunction(() => document.getElementById('grade-alerts-trigger')?.dataset.state === 'unbound');
        await page.locator('#grade-alerts-trigger').click();
        await page.locator('#grade-alerts-badge', { hasText: '未绑定账号' }).waitFor({ state: 'visible' });
        await assertModalLayoutAndA11y(page, width, `${tag}-unbound`);
        await page.locator('#grade-alerts-summary-actions [data-grade-alerts-action="login"]').click();
        await page.locator('#login-modal.active').waitFor({ state: 'visible' });

        assert.deepEqual(errors, []);
        console.log(`PASS ${tag} (${theme}, ${dark ? 'dark' : 'light'}, ${width}x${height})`);
    } finally {
        await context.close();
    }
}

(async () => {
    fs.mkdirSync(output, { recursive: true });
    const browser = await chromium.launch({ channel: 'chrome', headless: true });
    try {
        await runFullFlow(browser, { width: 1440, height: 900, tag: 'desktop-1440-light', theme: 'workspace', dark: false, takeScreenshots: true });
        await runFullFlow(browser, { width: 390, height: 844, tag: 'mobile-390-light', theme: 'workspace', dark: false, takeScreenshots: true });
        await runFullFlow(browser, { width: 1440, height: 900, tag: 'desktop-1440-dark', theme: 'workspace', dark: true, takeScreenshots: true });
        await runFullFlow(browser, { width: 320, height: 568, tag: 'mobile-320-dark', theme: 'workspace', dark: true, takeScreenshots: true });
        await runFullFlow(browser, { width: 390, height: 844, tag: 'mobile-390-glass', theme: 'glass', dark: false, takeScreenshots: true });
        await runFullFlow(browser, { width: 390, height: 844, tag: 'mobile-390-paper', theme: 'paper', dark: false, takeScreenshots: false });
        await runFullFlow(browser, { width: 390, height: 844, tag: 'mobile-390-garden-dark', theme: 'garden', dark: true, takeScreenshots: false });
        await runFullFlow(browser, { width: 390, height: 844, tag: 'mobile-390-clay', theme: 'clay', dark: false, takeScreenshots: false });
    } finally {
        await browser.close();
    }
})().catch(error => {
    console.error(error);
    process.exitCode = 1;
});
