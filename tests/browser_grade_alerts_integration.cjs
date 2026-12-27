/**
 * Standalone end-to-end integration test against the real local Flask server,
 * isolated temporary SQLite database, real session/device auth, real CSRF guards,
 * and real /api/grade-alerts routes + scheduler.
 *
 * Only upstream URP HTTP calls and outbound SMTP transport are mocked locally;
 * no real school URP traffic or outbound emails are ever sent.
 */
const assert = require('node:assert/strict');
const { spawn, execFileSync } = require('node:child_process');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright');

const root = path.resolve(__dirname, '..');
const screenshotDir = process.env.GRADE_ALERTS_INTEGRATION_SHOTS
    || path.join(root, 'artifacts/grade-alerts-integration-preview');

function resolvePythonExecutable() {
    if (process.env.URP_PYTHON && fs.existsSync(process.env.URP_PYTHON)) {
        return process.env.URP_PYTHON;
    }
    const localVenv = path.join(root, '.venv/bin/python');
    if (fs.existsSync(localVenv)) return localVenv;
    try {
        const commonGitDir = execFileSync('git', ['rev-parse', '--git-common-dir'], {
            cwd: root,
            encoding: 'utf8',
        }).trim();
        const mainRepoRoot = path.resolve(root, commonGitDir, '..');
        const sharedVenv = path.join(mainRepoRoot, '.venv/bin/python');
        if (fs.existsSync(sharedVenv)) return sharedVenv;
    } catch {
        // Fallback to system python3 if git common dir lookup fails.
    }
    return 'python3';
}

async function startLocalFlaskServer() {
    const python = resolvePythonExecutable();
    const child = spawn(python, ['-u', path.join(__dirname, 'grade_alerts_flask_fixture.py')], {
        cwd: root,
        env: { PATH: process.env.PATH, HOME: process.env.HOME, URP_INTEGRATION_REPO: root },
        stdio: ['ignore', 'pipe', 'pipe'],
    });

    let stderr = '';
    child.stderr.on('data', chunk => { stderr += chunk.toString('utf8'); });

    const info = await new Promise((resolve, reject) => {
        let buffer = '';
        const timer = setTimeout(() => {
            child.kill('SIGTERM');
            reject(new Error(`Timed out starting local Flask integration server.\nstderr:\n${stderr}`));
        }, 20000);

        child.once('exit', code => {
            clearTimeout(timer);
            reject(new Error(`Flask integration server exited prematurely (${code}).\nstderr:\n${stderr}`));
        });

        child.stdout.on('data', chunk => {
            buffer += chunk.toString('utf8');
            for (const line of buffer.split('\n')) {
                const trimmed = line.trim();
                if (!trimmed.startsWith('{')) continue;
                try {
                    const parsed = JSON.parse(trimmed);
                    if (parsed.ready && parsed.port) {
                        clearTimeout(timer);
                        resolve(parsed);
                        return;
                    }
                } catch {
                    // Ignore non-JSON log lines.
                }
            }
        });
    });

    return {
        baseUrl: `http://127.0.0.1:${info.port}`,
        dbFile: info.db_file,
        stop() {
            return new Promise(resolve => {
                if (child.killed || child.exitCode !== null) return resolve();
                child.once('exit', () => resolve());
                child.kill('SIGTERM');
                setTimeout(() => {
                    try { child.kill('SIGKILL'); } catch {}
                    resolve();
                }, 3000).unref();
            });
        },
        getStderr: () => stderr,
    };
}

async function apiJson(baseUrl, pathname, { method = 'GET', headers = {}, body = null } = {}) {
    const options = { method, headers: { ...headers } };
    if (body !== null) {
        options.headers['Content-Type'] ||= 'application/json';
        options.body = typeof body === 'string' ? body : JSON.stringify(body);
    }
    const res = await fetch(`${baseUrl}${pathname}`, options);
    const data = await res.json().catch(() => null);
    if (pathname.startsWith('/__test__') && !res.ok) throw Error(pathname + ' HTTP ' + res.status);
    return { status: res.status, headers: res.headers, data };
}

async function assertCleanTrigger(page, viewportWidth, label) {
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
    assert.equal(metrics.hasLegacyBox, false, `${label}: legacy big card must be removed`);
    assert.equal(metrics.overflow, false, `${label}: no horizontal overflow`);
    assert.equal(metrics.hasMiddot, false, `${label}: no middot in trigger`);
    assert.ok(metrics.triggerHeight >= 44, `${label}: trigger >= 44px (${metrics.triggerHeight})`);
    assert.ok(metrics.triggerRight <= viewportWidth + 1, `${label}: trigger fits viewport (${metrics.triggerRight} <= ${viewportWidth})`);
    assert.ok(metrics.overviewTop < metrics.viewportHeight * 0.55, `${label}: GPA overview visible in first screen (${metrics.overviewTop}px)`);
    assert.ok(metrics.resultTop < metrics.viewportHeight * 0.85, `${label}: grades table visible in first screen (${metrics.resultTop}px)`);
}

async function assertCleanModal(page, viewportWidth, label) {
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
                    text: (node.textContent || node.id || '').trim().slice(0, 24),
                    height: Math.round(rect.height * 10) / 10,
                    right: Math.round(rect.right * 10) / 10,
                    bottom: Math.round(rect.bottom * 10) / 10,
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
    assert.equal(metrics.hasMiddot, false, `${label}: no middot in modal`);
    assert.ok(metrics.modalZ > metrics.navZ, `${label}: modal z-index (${metrics.modalZ}) > bottom nav (${metrics.navZ})`);
    for (const control of metrics.controls) {
        assert.ok(control.height >= 44, `${label}: ${control.tag}(${control.text}) >= 44px (${control.height})`);
        assert.ok(control.right <= viewportWidth + 1, `${label}: ${control.tag}(${control.text}) fits viewport (${control.right} <= ${viewportWidth})`);
    }
}

async function openGradesPage(browser, { baseUrl, deviceId, width, height, dark = false }) {
    const context = await browser.newContext({
        viewport: { width, height },
        colorScheme: dark ? 'dark' : 'light',
        reducedMotion: 'reduce',
    });
    await context.addInitScript(({ deviceId, scheme }) => {
        localStorage.setItem('device_id', deviceId);
        localStorage.setItem('urp_ui_template', 'workspace');
        localStorage.setItem('urp_ui_color_mode', scheme);
    }, { deviceId, scheme: dark ? 'dark' : 'light' });

    await context.route('**/*', route => new URL(route.request().url()).origin === baseUrl
        ? route.continue() : route.abort());
    const page = await context.newPage();
    page.setDefaultTimeout(10000);
    const pageErrors = [];
    page.on('pageerror', err => pageErrors.push(err.message));
    page.on('response', res => {
        if (res.status() >= 400 && !res.url().includes('/__test__/')) {
            console.error(`HTTP ${res.status()} ${res.request().method()} ${res.url()}`);
        }
    });

    await page.goto(`${baseUrl}/`);
    await page.waitForFunction(() => Boolean(window.URP?.store.getState().currentUsername));
    await page.evaluate(() => switchPage('grades'));
    await page.locator('#grades-content').getByText('数据结构与算法').waitFor({ state: 'visible' });
    await page.locator('#grades-kpi-gpa', { hasText: '3.84' }).waitFor();
    assert.doesNotMatch(await page.locator('body').innerText(), /connection forbidden/i);
    return { context, page, pageErrors };
}

(async () => {
    fs.mkdirSync(screenshotDir, { recursive: true });
    const server = await startLocalFlaskServer();
    let browser;
    try {
        browser = await chromium.launch({ channel: 'chrome', headless: true });
        const memberDevice = 'dev-it-member-001';
        const memberUser = '2415108801';
        const nonMemberDevice = 'dev-it-nonmember-002';
        const nonMemberUser = '2415108802';

        const baselineGrades = [
            { course_no: 'CS101', course_seq: '01', course: '数据结构与算法', credit: '4', score: '93' },
            { course_no: 'CS102', course_seq: '01', course: '操作系统原理', credit: '3.5', score: '88' },
        ];

        await apiJson(server.baseUrl, '/__test__/seed-user', {
            method: 'POST',
            body: { device_id: memberDevice, username: memberUser, is_member: true },
        });
        await apiJson(server.baseUrl, '/__test__/seed-user', {
            method: 'POST',
            body: { device_id: nonMemberDevice, username: nonMemberUser, is_member: false },
        });
        await apiJson(server.baseUrl, '/__test__/set-grades', {
            method: 'POST',
            body: { username: memberUser, grades: baselineGrades },
        });
        await apiJson(server.baseUrl, '/__test__/set-grades', {
            method: 'POST',
            body: { username: nonMemberUser, grades: baselineGrades },
        });

        const temporaryDevice = 'dev-it-temporary';
        await apiJson(server.baseUrl, '/__test__/seed-user', {
            method: 'POST', body: { device_id: temporaryDevice, username: memberUser, temporary: true },
        });
        const temporary = await apiJson(server.baseUrl, '/api/grade-alerts', {
            headers: { 'X-Device-ID': temporaryDevice },
        });
        assert.equal(temporary.data.state, 'unbound');
        assert.match(temporary.data.message, /临时登录/);
        for (const device of [temporaryDevice, nonMemberDevice]) {
            const denied = await apiJson(server.baseUrl, '/api/grade-alerts/send-code', {
                method: 'POST', headers: { 'X-Device-ID': device }, body: { email: 'alice@campus.test' },
            });
            assert.equal(denied.status, 403);
        }

        // 1) Verify real Flask CSRF & Content-Type guards directly
        const csrfCrossOrigin = await apiJson(server.baseUrl, '/api/grade-alerts/send-code', {
            method: 'POST',
            headers: {
                'X-Device-ID': memberDevice,
                'Origin': 'https://evil.example',
            },
            body: { email: 'alice@campus.test' },
        });
        assert.equal(csrfCrossOrigin.status, 403, 'cross-origin Origin must be rejected with 403');
        assert.equal(csrfCrossOrigin.data?.ok, false);

        const csrfSecFetch = await apiJson(server.baseUrl, '/api/grade-alerts/disable', {
            method: 'POST',
            headers: {
                'X-Device-ID': memberDevice,
                'Sec-Fetch-Site': 'cross-site',
            },
            body: {},
        });
        assert.equal(csrfSecFetch.status, 403, 'Sec-Fetch-Site: cross-site must be rejected with 403');

        const badContentType = await fetch(`${server.baseUrl}/api/grade-alerts/enable`, {
            method: 'POST',
            headers: { 'X-Device-ID': memberDevice, 'Content-Type': 'text/plain' },
            body: 'email=alice@campus.test',
        });
        assert.equal(badContentType.status, 415, 'non-JSON Content-Type must be rejected with 415');
        console.log('PASS 1/7: Real Flask CSRF (Origin, Sec-Fetch-Site) and Content-Type guards');

        // 2) Non-member flow on real Flask + Playwright (Desktop 1440px): clean first-screen grades, NO banner, modal opens for member prompt
        {
            const { context, page, pageErrors } = await openGradesPage(browser, {
                baseUrl: server.baseUrl,
                deviceId: nonMemberDevice,
                width: 1440,
                height: 900,
            });
            await page.waitForFunction(() => document.getElementById('grade-alerts-trigger')?.dataset.state === 'nonmember');
            assert.equal(await page.locator('#grade-alerts-trigger').innerText(), '出分提醒');
            await assertCleanTrigger(page, 1440, 'desktop-nonmember-default');

            await page.locator('#grade-alerts-trigger').click();
            await page.locator('#grade-alerts-modal.active').waitFor({ state: 'visible' });
            await page.locator('#grade-alerts-badge', { hasText: '会员专享' }).waitFor({ state: 'visible' });
            await assertCleanModal(page, 1440, 'desktop-nonmember-modal');
            await page.screenshot({
                path: path.join(screenshotDir, 'desktop-1440-02-modal-nonmember.png'),
                fullPage: false,
                animations: 'disabled',
            });
            await page.locator('#grade-alerts-summary-actions [data-grade-alerts-action="member"]').click();
            await page.waitForFunction(() => document.getElementById('page-member')?.classList.contains('active'));
            assert.deepEqual(pageErrors, []);
            await context.close();
        }
        console.log('PASS 2/7: Non-member real Flask status and member page guidance');

        // 3) Member full flow on Desktop 1440px
        {
            const { context, page, pageErrors } = await openGradesPage(browser, {
                baseUrl: server.baseUrl,
                deviceId: memberDevice,
                width: 1440,
                height: 900,
            });
            await page.waitForFunction(() => document.getElementById('grade-alerts-trigger')?.dataset.state === 'off');
            await assertCleanTrigger(page, 1440, 'desktop-member-default');
            await page.evaluate(() => window.scrollTo({ top: 0, behavior: 'instant' }));
            await page.screenshot({
                path: path.join(screenshotDir, 'desktop-1440-01-default-grades.png'),
                fullPage: false,
                animations: 'disabled',
            });

            // Open modal -> setup form immediately visible
            await page.locator('#grade-alerts-trigger').click();
            await page.locator('#grade-alerts-modal.active').waitFor({ state: 'visible' });
            await page.locator('#grade-alerts-form-section').waitFor({ state: 'visible' });
            assert.equal(await page.locator('#grade-alerts-consent').isChecked(), false);
            assert.equal(await page.locator('#grade-alerts-include-scores').isChecked(), false);

            // Send verification code to alice@campus.test
            await page.locator('#grade-alerts-email').fill('alice@campus.test');
            await page.locator('#grade-alerts-send-code').click();
            await page.locator('#grade-alerts-feedback').getByText(/验证码已发送/).waitFor({ state: 'visible' });
            assert.equal(await page.locator('#grade-alerts-send-code').isDisabled(), true);
            assert.match(await page.locator('#grade-alerts-send-code').innerText(), /秒后重发/);
            await assertCleanModal(page, 1440, 'desktop-setup-cooldown');
            await page.screenshot({
                path: path.join(screenshotDir, 'desktop-1440-03-modal-setup-cooldown.png'),
                fullPage: false,
                animations: 'disabled',
            });

            // Real backend 429 rate-limit check during cooldown
            const rateLimited = await apiJson(server.baseUrl, '/api/grade-alerts/send-code', {
                method: 'POST',
                headers: { 'X-Device-ID': memberDevice },
                body: { email: 'alice@campus.test' },
            });
            assert.equal(rateLimited.status, 429, 'real backend must enforce 60s send-code cooldown');
            assert.ok(Number(rateLimited.headers.get('retry-after')) > 0);

            // Extract real 6-digit verification code from mocked mailbox
            const mailAfterSend = (await apiJson(server.baseUrl, '/__test__/emails')).data.emails;
            assert.equal(mailAfterSend.length, 1);
            assert.equal(mailAfterSend[0].kind, 'verification');
            assert.match(mailAfterSend[0].to, /alice@campus\.test/);
            const firstCode = mailAfterSend[0].code;
            assert.match(firstCode, /^\d{6}$/);

            // Consent must block enable if unchecked
            await page.locator('#grade-alerts-code').fill(firstCode);
            await page.locator('#grade-alerts-submit').click();
            await page.locator('#grade-alerts-consent-error').waitFor({ state: 'visible' });

            // Check consent (keep include_scores unchecked -> notify-only) and enable
            await page.locator('#grade-alerts-consent').check();
            await page.locator('#grade-alerts-submit').click();
            await page.locator('#grade-alerts-badge', { hasText: '已开启' }).waitFor({ state: 'visible' });
            assert.equal(await page.locator('#grade-alerts-form-section').isVisible(), false);
            const activeMeta = await page.locator('#grade-alerts-meta').innerText();
            assert.match(activeMeta, /al\*\*\*@campus\.test/);
            assert.match(activeMeta, /仅提示出分/);
            assert.match(activeMeta, /202\d-\d{2}-\d{2} \d{2}:\d{2}/);
            await assertCleanModal(page, 1440, 'desktop-active-modal');
            await page.screenshot({
                path: path.join(screenshotDir, 'desktop-1440-04-modal-active.png'),
                fullPage: false,
                animations: 'disabled',
            });

            // Close modal and verify header trigger reflects active state cleanly
            await page.locator('#grade-alerts-close').click();
            await page.locator('#grade-alerts-modal').waitFor({ state: 'hidden' });
            assert.equal(await page.locator('#grade-alerts-trigger').getAttribute('data-indicator'), 'success');
            assert.equal(await page.locator('#grade-alerts-trigger-status').innerText(), '已开启');

            // 4) 首开无历史邮件: baseline stored 2 courses, running scheduler with unchanged grades sends 0 grade alert emails!
            const dbAfterEnable = (await apiJson(server.baseUrl, `/__test__/db-snapshot?username=${memberUser}`)).data;
            assert.equal(dbAfterEnable.subscription.state, 'active');
            assert.equal(dbAfterEnable.subscription.baseline_ready, 1);
            assert.equal(dbAfterEnable.baseline.length, 2, 'baseline must record the 2 initial courses');

            const baselineTick = await apiJson(server.baseUrl, '/__test__/run-scheduler', {
                method: 'POST',
                body: { offset_seconds: 3600 },
            });
            assert.ok(baselineTick.data.summary.personal_checks + baselineTick.data.summary.sentinel_checks > 0);
            assert.equal(baselineTick.data.summary.detected_items, 0, 'first enable must not treat baseline grades as new');
            const mailAfterBaselineTick = (await apiJson(server.baseUrl, '/__test__/emails')).data.emails
                .filter(item => item.kind === 'grade_alert');
            assert.equal(mailAfterBaselineTick.length, 0, 'zero historical grade emails after first enable');
            console.log('PASS 3/7 & 4/7: Verification code, cooldown/429, explicit enable, and zero historical emails');

            // 5) 新成绩通知（默认仅提示，不含分数）
            await apiJson(server.baseUrl, '/__test__/set-grades', {
                method: 'POST',
                body: {
                    username: memberUser,
                    grades: [
                        ...baselineGrades,
                        { course_no: 'CS201', course_seq: '01', course: '计算机网络', credit: '3', score: '95' },
                    ],
                },
            });
            const newGradeTick = await apiJson(server.baseUrl, '/__test__/run-scheduler', {
                method: 'POST',
                body: { offset_seconds: 7200 },
            });
            assert.equal(newGradeTick.data.summary.detected_items, 1);
            assert.equal(newGradeTick.data.summary.deliveries.sent, 1);

            const alertMails1 = (await apiJson(server.baseUrl, '/__test__/emails')).data.emails
                .filter(item => item.kind === 'grade_alert');
            assert.equal(alertMails1.length, 1);
            assert.match(alertMails1[0].to, /alice@campus\.test/);
            assert.match(alertMails1[0].body, /计算机网络.*新成绩已发布/);
            assert.doesNotMatch(alertMails1[0].body.split('查看成绩：')[0], /95/, 'notify-only email must NOT leak numeric score');
            assert.match(alertMails1[0].list_unsubscribe, /\/api\/grade-alerts\/unsubscribe\?token=/);
            console.log('PASS 5/7: New grade notification delivered (notify-only, score withheld)');

            assert.deepEqual(pageErrors, []);
            await context.close();
        }

        // 6) Mobile 390px flow on real Flask: clean first-screen grades -> bottom sheet active -> rebind -> relogin recovery -> SMTP outage -> disable confirm -> off
        await apiJson(server.baseUrl, '/__test__/advance-cooldown', { method: 'POST', body: { seconds: 120 } });
        {
            const { context, page, pageErrors } = await openGradesPage(browser, {
                baseUrl: server.baseUrl,
                deviceId: memberDevice,
                width: 390,
                height: 844,
            });
            await page.waitForFunction(() => document.getElementById('grade-alerts-trigger')?.dataset.state === 'active');
            assert.equal(await page.locator('#grade-alerts-trigger').getAttribute('data-indicator'), 'success');
            assert.equal(await page.locator('#grade-alerts-trigger-status').innerText(), '已开启');
            await assertCleanTrigger(page, 390, 'mobile-default-grades');
            await page.evaluate(() => window.scrollTo({ top: 0, behavior: 'instant' }));
            await page.screenshot({
                path: path.join(screenshotDir, 'mobile-390-01-default-grades.png'),
                fullPage: false,
                animations: 'disabled',
            });

            // Open bottom sheet -> active state
            await page.locator('#grade-alerts-trigger').click();
            await page.locator('#grade-alerts-modal.active').waitFor({ state: 'visible' });
            await page.locator('#grade-alerts-badge', { hasText: '已开启' }).waitFor({ state: 'visible' });
            await assertCleanModal(page, 390, 'mobile-sheet-active');
            await page.screenshot({
                path: path.join(screenshotDir, 'mobile-390-02-sheet-active.png'),
                fullPage: false,
                animations: 'disabled',
            });

            // Expand edit form -> consent must start unchecked -> send code to bob@campus.test
            await page.locator('#grade-alerts-edit-toggle').click();
            await page.locator('#grade-alerts-form-section').waitFor({ state: 'visible' });
            assert.equal(await page.locator('#grade-alerts-consent').isChecked(), false);

            await page.locator('#grade-alerts-email').fill('bob@campus.test');
            await page.locator('#grade-alerts-send-code').click();
            await page.locator('#grade-alerts-feedback').getByText(/验证码已发送/).waitFor({ state: 'visible' });

            const verifyMails = (await apiJson(server.baseUrl, '/__test__/emails')).data.emails
                .filter(item => item.kind === 'verification' && item.to.includes('bob@campus.test'));
            assert.equal(verifyMails.length, 1);
            const rebindCode = verifyMails[0].code;

            await page.locator('#grade-alerts-code').fill(rebindCode);
            await page.locator('#grade-alerts-include-scores').check();
            await page.locator('#grade-alerts-consent').check();
            await page.locator('#grade-alerts-submit').click();

            await page.locator('#grade-alerts-meta').getByText(/bo\*\*\*@campus\.test/).waitFor({ state: 'visible' });
            assert.match(await page.locator('#grade-alerts-meta').innerText(), /含具体分数/);
            await page.locator('#grade-alerts-close').click();
            await page.locator('#grade-alerts-modal').waitFor({ state: 'hidden' });

            // Publish another new grade -> must send ONLY to bob@campus.test and include score 92
            await apiJson(server.baseUrl, '/__test__/set-grades', {
                method: 'POST',
                body: {
                    username: memberUser,
                    grades: [
                        ...baselineGrades,
                        { course_no: 'CS201', course_seq: '01', course: '计算机网络', credit: '3', score: '95' },
                        { course_no: 'CS301', course_seq: '01', course: '编译原理', credit: '4', score: '92' },
                    ],
                },
            });
            const rebindTick = await apiJson(server.baseUrl, '/__test__/run-scheduler', {
                method: 'POST',
                body: { offset_seconds: 10800 },
            });
            assert.equal(rebindTick.data.summary.detected_items, 1);
            assert.equal(rebindTick.data.summary.deliveries.sent, 1);

            const alertMails2 = (await apiJson(server.baseUrl, '/__test__/emails')).data.emails
                .filter(item => item.kind === 'grade_alert');
            assert.equal(alertMails2.length, 2);
            const latestAlert = alertMails2[1];
            assert.match(latestAlert.to, /bob@campus\.test/, 'rebound alert must go to new email');
            assert.match(latestAlert.body, /编译原理/);
            assert.match(latestAlert.body, /成绩：92/, 'include_scores=true email must include numeric score');
            console.log('PASS 6/7: Rebind email on Mobile + new grade notification sent to new email with score');

            // The scheduler rejected the old credentials -> verify amber trigger + relogin recovery sheet
            const control = (name, body) => apiJson(server.baseUrl, '/__test__/' + name, { method: 'POST', body });
            await control('credentials-rejected', { username: memberUser });
            await page.evaluate(() => switchPage('grades'));
            await page.waitForFunction(() => document.getElementById('grade-alerts-trigger')?.dataset.state === 'relogin');
            assert.equal(await page.locator('#grade-alerts-trigger').getAttribute('data-indicator'), 'warning');
            assert.equal(await page.locator('#grade-alerts-trigger-status').innerText(), '需处理');

            await page.locator('#grade-alerts-trigger').click();
            await page.locator('#grade-alerts-modal.active').waitFor({ state: 'visible' });
            await page.locator('#grade-alerts-badge', { hasText: '需重新登录' }).waitFor();
            await page.locator('[data-grade-alerts-action="login"]').click();
            await page.locator('#login-modal.active').waitFor();

            await control('seed-user', {
                device_id: memberDevice, username: memberUser, is_member: true, password: 'updated-password',
            });
            await control('advance-cooldown', { seconds: 120 });
            await page.reload();
            await page.waitForFunction(() => Boolean(window.URP?.store.getState().currentUsername));
            await page.evaluate(() => switchPage('grades'));
            await page.waitForFunction(() => ['relogin', 'paused'].includes(document.getElementById('grade-alerts-trigger')?.dataset.state));
            await page.locator('#grade-alerts-trigger').click();
            await page.locator('#grade-alerts-modal.active').waitFor({ state: 'visible' });
            assert.equal(await page.locator('#grade-alerts-form-section').isVisible(), true, 'must allow recovery after rebind');
            assert.equal(await page.locator('#grade-alerts-consent').isChecked(), false);
            assert.equal(await page.locator('#grade-alerts-disable-trigger').isVisible(), true);
            await assertCleanModal(page, 390, 'mobile-sheet-recovery');
            await page.screenshot({
                path: path.join(screenshotDir, 'mobile-390-03-sheet-recovery.png'),
                fullPage: false,
                animations: 'disabled',
            });

            await page.locator('#grade-alerts-email').fill('bob@campus.test');
            await page.locator('#grade-alerts-send-code').click();
            await page.locator('#grade-alerts-feedback').getByText(/验证码已发送/).waitFor();
            const latestCode = (await apiJson(server.baseUrl, '/__test__/emails')).data.emails.at(-1);
            assert.equal(latestCode.kind, 'verification');
            await page.locator('#grade-alerts-code').fill(latestCode.code);
            await page.locator('#grade-alerts-consent').check();
            await page.locator('#grade-alerts-submit').click();
            await page.locator('#grade-alerts-badge', { hasText: '已开启' }).waitFor();
            await page.locator('#grade-alerts-close').click();
            await page.locator('#grade-alerts-modal').waitFor({ state: 'hidden' });
            console.log('PASS: Same-device recovery with new credentials, verification and consent');

            // SMTP outage -> trigger allows opening sheet -> form hidden, no duplicate title, disable allowed (can_disable=true)
            await control('smtp-outage', { down: true });
            const outageBeforeDisable = await apiJson(server.baseUrl, '/api/grade-alerts', {
                headers: { 'X-Device-ID': memberDevice },
            });
            assert.equal(outageBeforeDisable.data.state, 'unavailable');
            assert.equal(outageBeforeDisable.data.can_disable, true, 'active sub during outage must return can_disable=true');
            await page.evaluate(() => switchPage('grades'));
            await page.waitForFunction(() => document.getElementById('grade-alerts-trigger')?.dataset.state === 'unavailable');
            assert.equal(await page.locator('#grade-alerts-trigger').getAttribute('data-indicator'), 'warning');
            await page.locator('#grade-alerts-trigger').click();
            await page.locator('#grade-alerts-modal.active').waitFor({ state: 'visible' });
            await page.locator('#grade-alerts-badge', { hasText: '暂不可用' }).waitFor();
            assert.equal(await page.locator('#grade-alerts-form-section').isVisible(), false);
            assert.equal(await page.locator('#grade-alerts-panel-head').isVisible(), false);
            assert.equal(await page.locator('#grade-alerts-disable-trigger').isVisible(), true);
            await assertCleanModal(page, 390, 'mobile-sheet-outage');
            await page.screenshot({
                path: path.join(screenshotDir, 'mobile-390-04-sheet-outage.png'),
                fullPage: false,
                animations: 'disabled',
            });

            // 7) Disable flow on Mobile -> confirm box visible & unobstructed above bottom nav -> POST /disable -> can_disable flips to false immediately -> state off after recovery
            await page.locator('#grade-alerts-disable-trigger').click();
            await page.locator('#grade-alerts-disable-confirm-box').waitFor({ state: 'visible' });
            await assertCleanModal(page, 390, 'mobile-sheet-disable-confirm');
            await page.screenshot({
                path: path.join(screenshotDir, 'mobile-390-05-sheet-disable-confirm.png'),
                fullPage: false,
                animations: 'disabled',
            });

            await page.locator('#grade-alerts-disable-confirm').click();
            await page.locator('#grade-alerts-feedback').getByText(/已关闭/).waitFor();
            await page.locator('#grade-alerts-disable-zone').waitFor({ state: 'hidden' });
            assert.equal(await page.locator('#grade-alerts-trigger').getAttribute('data-indicator'), 'muted');
            const outageAfterDisable = await apiJson(server.baseUrl, '/api/grade-alerts', {
                headers: { 'X-Device-ID': memberDevice },
            });
            assert.equal(outageAfterDisable.data.state, 'unavailable');
            assert.equal(outageAfterDisable.data.can_disable, false, 'disabled sub during outage must return can_disable=false');
            await control('smtp-outage', { down: false });
            await page.locator('#grade-alerts-retry').click();
            await page.locator('#grade-alerts-badge', { hasText: '未开启' }).waitFor({ state: 'visible' });
            await page.locator('#grade-alerts-close').click();
            await page.locator('#grade-alerts-modal').waitFor({ state: 'hidden' });
            assert.equal(await page.locator('#grade-alerts-trigger').getAttribute('data-indicator'), 'neutral');

            // Publish a 5th grade after disable -> scheduler must send 0 new emails
            await apiJson(server.baseUrl, '/__test__/set-grades', {
                method: 'POST',
                body: {
                    username: memberUser,
                    grades: [
                        ...baselineGrades,
                        { course_no: 'CS201', course_seq: '01', course: '计算机网络', credit: '3', score: '95' },
                        { course_no: 'CS301', course_seq: '01', course: '编译原理', credit: '4', score: '92' },
                        { course_no: 'CS401', course_seq: '01', course: '软件工程', credit: '3', score: '96' },
                    ],
                },
            });
            const disabledTick = await apiJson(server.baseUrl, '/__test__/run-scheduler', {
                method: 'POST',
                body: { offset_seconds: 14400 },
            });
            assert.equal(disabledTick.data.summary.acquired_lease, true);
            assert.equal(disabledTick.data.summary.detected_items, 0);
            assert.equal(disabledTick.data.summary.deliveries.sent, 0);
            const alertMailsAfterDisable = (await apiJson(server.baseUrl, '/__test__/emails')).data.emails
                .filter(item => item.kind === 'grade_alert');
            assert.equal(alertMailsAfterDisable.length, 2, 'disabled subscription must not receive new emails');

            // Verify ordinary GPA query still works cleanly on real Flask
            await page.locator('.gw-nav [data-grade-query="gpa"]').click();
            await page.locator('#grades-content .grade-trend-total .gpa-value', { hasText: '3.84' }).waitFor({ state: 'visible' });
            assert.match(await page.locator('#grades-content').innerText(), /累计学分绩点\s*3\.84/);

            assert.deepEqual(pageErrors, []);
            await context.close();
        }
        console.log('PASS 7/7: Disable flow on Mobile + zero emails after disable + ordinary grades intact');
    } catch (error) {
        console.error(server.getStderr().slice(-2000));
        throw error;
    } finally {
        await Promise.all([browser?.close(), server.stop()]);
    }
})().catch(error => {
    console.error(error);
    process.exitCode = 1;
});
