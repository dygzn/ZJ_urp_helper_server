// Controlled, offline ordering of both requests from the production calendar dialog.
const assert = require('node:assert/strict');
const { execFileSync } = require('node:child_process');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const root = path.resolve(__dirname, '..');
const html = execFileSync(process.env.URP_PYTHON || path.join(root, '.venv/bin/python'),
    [path.join(__dirname, 'helpers/render-template.py'), 'index.html'], { encoding: 'utf8' });
const output = process.env.HOME_SCREENSHOT_DIR;
const A = '20240001', B = '20240002';
const semester_start = '2026-09-07';
const payload = account => {
    const exams = [{ course: '高等数学', week: 4, day: 3, time: '09:00-11:00',
        location: account === A ? 'A101' : 'B202', seat: '17' }];
    const schedule = { 4: [{ 课程名: '数据结构', 星期: 1, 节次: 1, 节数: 2, 位置: account === A ? 'A301' : 'B302' }] };
    return { success: true, bound: true, username: account, account, semester_start, exams,
        event: {}, announcements: [], data: { schedule, semester_start, exams } };
};

(async () => {
    const browser = await chromium.launch();
    try {
        const page = await browser.newPage({ viewport: { width: 1360, height: 840 }, reducedMotion: 'reduce' });
        page.setDefaultTimeout(5000);
        const errors = [], downloads = [];
        page.on('pageerror', e => errors.push(e.message));
        page.on('download', d => downloads.push(d));
        const capture = async name => {
            if (!output) return;
            fs.mkdirSync(output, { recursive: true });
            await page.screenshot({ path: path.join(output, 'calendar-' + name + '.png') });
        };
        let account = A;
        let intercept;
        await page.route('**/*', async route => {
            const req = route.request();
            const url = new URL(req.url());
            if (url.pathname === '/') return route.fulfill({ contentType: 'text/html; charset=utf-8', body: html });
            if (url.pathname.startsWith('/static/')) return route.fulfill({ path: path.join(root, url.pathname) });
            if (url.pathname === '/api/login') account = req.postDataJSON().username;
            if (intercept && ['/api/schedule', '/api/exams'].includes(url.pathname)) {
                assert.equal(req.headers()['x-account'], account);
                intercept(url.pathname.slice(5), route);
                return;
            }
            return route.fulfill({ json: payload(account) });
        });
        const enter = async () => {
            await page.locator('#page-home.active').waitFor();
            await page.evaluate(() => window.switchPage('schedule', { scheduleWeek: 4 }));
            await page.locator('.is-current .course-card', { hasText: account === A ? 'A101' : 'B202' }).waitFor();
        };
        const login = async username => {
            await page.fill('#username', username);
            await page.fill('#password', 'offline-only');
            await page.locator('#login-form button[type=submit]').click();
            await enter();
        };
        const start = async () => {
            await page.locator('#schedule-more summary').click();
            await page.locator('#schedule-more [data-schedule-action=export]').click();
        };
        const holdBoth = async () => {
            const pair = {};
            const ready = new Promise(resolve => {
                intercept = (key, route) => {
                    pair[key] = route;
                    if (pair.exams && pair.schedule) resolve(pair);
                };
            });
            await start();
            await ready;
            intercept = null;
            return pair;
        };
        const conflict = route => route.fulfill({ status: 409, json: { success: false, code: 'ACCOUNT_MISMATCH', account: B } });
        const expired = route => route.fulfill({ status: 401, body: 'expired' });
        const unbound = route => route.fulfill({ json: { success: false, code: 'AUTH_EXPIRED', requires_relogin: true } });
        const checkCleared = async () => {
            await page.locator('#login-modal.active #login-error', { hasText: /重新登录/ }).waitFor();
            assert.ok(await page.locator('#calendar-export-modal').isHidden());
            assert.equal(await page.locator('#ui-toast-region').textContent(), '');
            assert.doesNotMatch(await page.locator('#page-schedule').textContent(), /A301|A101|座位号 17/);
            assert.deepEqual(await page.evaluate(() => {
                const s = window.URP.store.getState();
                return [s.currentUsername, s.isGuestMode, s.currentScheduleMap.size, s.cachedSchedule,
                    s.cachedScheduleExams.length, s.cachedExams, s.calendarExportKind, s.calendarExportData];
            }), [null, true, 0, null, 0, null, null, null]);
            assert.equal(downloads.length, 0);
        };
        await page.goto('http://urp.test/');
        await enter();
        await capture('before-export');
        for (const [name, authKey, deny, order] of [
            ['exam-409-first', 'exams', conflict, 'auth-first'],
            ['network-first', 'exams', conflict, 'network-first'],
            ['schedule-409-first', 'schedule', conflict, 'auth-first'],
            ['malformed-first', 'schedule', expired, 'bad-json-first'],
            ['exam-expired-hung-peer', 'exams', unbound, 'hung'],
            ['schedule-expired-hung-peer', 'schedule', expired, 'hung'],
        ]) {
            const pair = await holdBoth();
            const peer = pair[authKey === 'exams' ? 'schedule' : 'exams'];
            if (order === 'network-first' || order === 'bad-json-first') {
                const failed = page.waitForEvent(order === 'network-first' ? 'requestfailed' : 'requestfinished',
                    request => request.url() === peer.request().url());
                if (order === 'network-first') await peer.abort('failed');
                else await peer.fulfill({ contentType: 'application/json', body: '{broken' });
                await failed;
                await page.locator('.ui-toast-error', {
                    hasText: order === 'network-first' ? '网络连接失败' : '日程数据格式异常',
                }).waitFor();
            }
            await deny(pair[authKey]);
            // Do not release a hanging sibling until the login screen has appeared.
            await checkCleared();
            if (name === 'exam-409-first') await capture('account-mismatch');
            if (order === 'auth-first') await peer.abort('failed');
            await login(A);
            if (order === 'hung') await peer.fulfill({ json: payload(B) });
            assert.ok(await page.locator('#login-modal').isHidden());
            assert.doesNotMatch(await page.locator('#page-schedule').textContent(), /B202|B302/);
            console.log('PASS', name);
        }
        const exportAndRead = async () => {
            await start();
            await page.locator('#calendar-export-modal.active').waitFor();
            await page.fill('#calendar-export-start', semester_start);
            if (account === A) await capture('recovered');
            const [file] = await Promise.all([
                page.waitForEvent('download'),
                page.locator('#calendar-export-modal button[type=submit]').click(),
            ]);
            const calendar = fs.readFileSync(await file.path(), 'utf8');
            assert.equal(calendar.match(/BEGIN:VEVENT/g)?.length, 2);
            return calendar;
        };
        const first = await exportAndRead();
        assert.match(first, /A101/);
        assert.match(first, /A301/);
        assert.doesNotMatch(first, /B202|B302/);
        console.log('PASS normal two-event ICS after explicit login');

        // A pending export may finish after the real binding bookkeeping switches accounts.
        const late = await holdBoth();
        await page.evaluate(user => {
            window.URP.store.setState({ currentUsername: user });
            window.rememberBoundUsername(user);
        }, B);
        account = B;
        await Promise.all([conflict(late.exams), expired(late.schedule)]);
        await page.evaluate(() => window.switchPage('schedule', { scheduleWeek: 4 }));
        await page.locator('.is-current .course-card', { hasText: 'B202' }).waitFor();
        assert.ok(await page.locator('#login-modal').isHidden());
        assert.equal(await page.evaluate(() => window.URP.store.getState().currentUsername), B);
        assert.equal(downloads.length, 1);
        const second = await exportAndRead();
        assert.match(second, /B202/);
        assert.match(second, /B302/);
        assert.doesNotMatch(second, /A101|A301/);
        assert.equal(downloads.length, 2);
        assert.deepEqual(errors, []);
        console.log('PASS stale responses and recovered two-event ICS');
    } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
