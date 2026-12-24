// Real browser verification of Home data reliability, sync semantics, auth expiry,
// weak-network retry, stale/unsynced/partial-failure states, and desktop/mobile rendering.
const assert = require('node:assert/strict');
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const { execFileSync } = require('node:child_process');
const fs = require('node:fs');
const path = require('node:path');

const root = path.resolve(__dirname, '..');
const screenshotDir = process.env.HOME_SCREENSHOT_DIR || '';
if (screenshotDir) fs.mkdirSync(screenshotDir, { recursive: true });

const html = execFileSync(process.env.URP_PYTHON || path.join(root, '.venv/bin/python'), ['-c', `
from jinja2 import Environment, FileSystemLoader
env = Environment(loader=FileSystemLoader('templates'), autoescape=True)
env.globals['static_versioned'] = lambda file: '/static/' + file
print(env.get_template('index.html').render(ad={'enabled': False}, chat_enabled=False, member_page_enabled=True, grades_require_member=True))
`], { cwd: root, encoding: 'utf8' });

async function saveShot(page, filename) {
    if (!screenshotDir) return;
    await page.screenshot({ path: path.join(screenshotDir, filename), fullPage: true });
}

(async () => {
    const browser = await chromium.launch({ headless: true });
    try {
        const page = await browser.newPage({ viewport: { width: 1360, height: 840 }, reducedMotion: 'reduce' });
        page.setDefaultTimeout(6000);
        const pageErrors = [];
        page.on('pageerror', err => pageErrors.push(err.message));

        let urgentMode = 'normal';
        let urgentCalls = 0;
        let examRoom = '教A101';
        let failFirstNetwork = false;
        let syncPollCalls = 0;
        let scheduleSynced = false;

        const buildNormalEvent = () => ({
            current_week: 4,
            is_freshman: false,
            semester_start_invalid: false,
            schedule_cache_stale: false,
            exams_cache_stale: false,
            schedule_status: 'ready',
            exams_status: 'ready',
            schedule_cached_at: '2026-09-30T08:10+08:00',
            exams_cached_at: '2026-09-30T08:15+08:00',
            schedule_error: null,
            exams_error: null,
            exams_syncing: false,
            exams_sync_error: null,
            exams_total_count: 2,
            unplaced_exams_count: 0,
            current: {
                type: 'exam',
                status: 'current',
                title: '高等数学期中考试',
                location: examRoom,
                seat: '18',
                time: '2026-09-30 09:00-11:00',
                time_range: '09:00-11:00',
                remaining: 90,
                start_at: '2026-09-30T09:00:00+08:00',
                end_at: '2026-09-30T11:00:00+08:00',
                week: 4,
                day: 3,
            },
            next: {
                type: 'class',
                title: '数据结构与算法',
                location: '仙林校区教C303',
                time: '2026-09-30 14:10-15:50',
                time_range: '14:10-15:50',
                countdown: 180,
                start_at: '2026-09-30T14:10:00+08:00',
                end_at: '2026-09-30T15:50:00+08:00',
                week: 4,
                day: 3,
            },
            upcoming: [
                {
                    type: 'class',
                    status: 'upcoming',
                    title: '数据结构与算法',
                    location: '仙林校区教C303',
                    time: '14:10-15:50',
                    start_at: '2026-09-30T14:10:00+08:00',
                    end_at: '2026-09-30T15:50:00+08:00',
                    week: 4,
                },
                {
                    type: 'class',
                    status: 'upcoming',
                    title: '操作系统',
                    location: '仙林校区实验楼205',
                    time: '16:05-17:45',
                    start_at: '2026-09-30T16:05:00+08:00',
                    end_at: '2026-09-30T17:45:00+08:00',
                    week: 4,
                },
            ],
            upcoming_label: '今日安排',
            upcoming_date: '2026-09-30',
            upcoming_exams: [
                {
                    type: 'exam',
                    title: '大学英语期末',
                    location: '仙林校区教D104',
                    time: '2026-10-02 14:00-16:00',
                    seat: '07',
                    countdown: 3100,
                    week: 4,
                },
            ],
        });

        await page.addInitScript(() => {
            // Freeze Beijing clock to 2026-09-30 09:30 +08:00 for deterministic date badges
            const fixed = Date.parse('2026-09-30T09:30:00+08:00');
            const RealDate = Date;
            class MockDate extends RealDate {
                constructor(...args) { super(...(args.length ? args : [fixed])); }
                static now() { return fixed; }
            }
            globalThis.Date = MockDate;
        });

        await page.route('**/*', async route => {
            const req = route.request();
            const url = new URL(req.url());
            if (url.pathname === '/') {
                return route.fulfill({ contentType: 'text/html; charset=utf-8', body: html });
            }
            if (url.pathname.startsWith('/static/')) {
                return route.fulfill({ path: path.join(root, url.pathname) });
            }
            if (url.pathname === '/api/check_bind') {
                return route.fulfill({ json: { success: true, bound: true, username: '20240001' } });
            }
            if (url.pathname === '/api/member/status') {
                return route.fulfill({ json: { success: true, data: { is_member: false } } });
            }
            if (url.pathname === '/api/announcements') {
                return route.fulfill({ json: { success: true, announcements: [], unread_count: 0 } });
            }
            if (url.pathname === '/api/update_exams' && req.method() === 'POST') {
                examRoom = '教B202';
                return route.fulfill({ json: { success: true, message: '考试安排更新成功' } });
            }
            if (url.pathname === '/api/update_schedule' && req.method() === 'POST') {
                scheduleSynced = true;
                urgentMode = 'normal';
                return route.fulfill({ json: { success: true, message: '课程表更新成功' } });
            }
            if (url.pathname === '/api/exams') {
                return route.fulfill({
                    json: {
                        success: true,
                        account: '20240001',
                        cache_stale: false,
                        semester_start: '2026-09-07',
                        exams: [{
                            exam_name: '期中考试',
                            course: '高等数学期中考试',
                            week: '4',
                            day: '3',
                            time: '09:00-11:00',
                            location: examRoom,
                            seat: '18',
                        }],
                    },
                });
            }
            if (url.pathname === '/api/urgent_event') {
                urgentCalls++;
                if (failFirstNetwork) {
                    failFirstNetwork = false;
                    return route.abort('failed');
                }
                if (urgentMode === 'normal') {
                    return route.fulfill({
                        headers: { 'Cache-Control': 'no-store' },
                        json: { success: true, account: '20240001', event: buildNormalEvent() },
                    });
                }
                if (urgentMode === 'syncing') {
                    syncPollCalls++;
                    if (syncPollCalls === 1) {
                        return route.fulfill({
                            json: {
                                success: true,
                                account: '20240001',
                                event: {
                                    ...buildNormalEvent(),
                                    current: null,
                                    next: null,
                                    upcoming: [],
                                    upcoming_exams: [],
                                    schedule_status: 'empty',
                                    exams_status: 'unsynced',
                                    exams_syncing: true,
                                    exams_cached_at: null,
                                },
                            },
                        });
                    }
                    urgentMode = 'normal';
                    return route.fulfill({
                        json: { success: true, account: '20240001', event: buildNormalEvent() },
                    });
                }
                if (urgentMode === 'unsynced') {
                    return route.fulfill({
                        json: {
                            success: true,
                            account: '20240001',
                            event: {
                                current_week: 4,
                                schedule_status: 'unsynced',
                                exams_status: 'unsynced',
                                schedule_cached_at: null,
                                exams_cached_at: null,
                                exams_syncing: false,
                                current: null,
                                next: null,
                                upcoming: [],
                                upcoming_exams: [],
                            },
                        },
                    });
                }
                if (urgentMode === 'partial_error') {
                    return route.fulfill({
                        json: {
                            success: true,
                            account: '20240001',
                            event: {
                                ...buildNormalEvent(),
                                current: null,
                                exams_status: 'error',
                                exams_error: '本地考试缓存损坏，请重新同步考试安排',
                                exams_cached_at: null,
                                upcoming_exams: [],
                            },
                        },
                    });
                }
                if (urgentMode === 'null_event') {
                    return route.fulfill({ json: { success: true, account: '20240001', event: null } });
                }
                if (urgentMode === 'wrong_account') {
                    return route.fulfill({
                        json: {
                            success: true,
                            account: '99999999',
                            event: {
                                ...buildNormalEvent(),
                                current: { ...buildNormalEvent().current, title: '他人课程不应显示' },
                            },
                        },
                    });
                }
                if (urgentMode === 'auth_expired') {
                    return route.fulfill({
                        status: 401,
                        json: { success: false, code: 'AUTH_EXPIRED', requires_relogin: true, message: '登录已失效，请重新登录教务账号。' },
                    });
                }
            }
            return route.fulfill({ json: { success: true } });
        });

        // 1. Normal Desktop view with ongoing exam + next class + upcoming exam
        await page.goto('http://urp.test/');
        await page.locator('#urgent-content .event-title', { hasText: '高等数学期中考试' }).waitFor({ state: 'visible' });
        const homeText = await page.locator('#page-home').innerText();
        assert.match(homeText, /正在考试/);
        assert.match(homeText, /教A101/);
        assert.match(homeText, /座位号 18/);
        assert.match(homeText, /后结束/);
        assert.match(homeText, /数据结构与算法/);
        assert.match(homeText, /大学英语期末/);
        assert.match(homeText, /08:10/);
        assert.match(homeText, /08:15/);
        assert.equal(homeText.includes('·'), false, `Home must not contain middle dot (·), got: ${homeText}`);
        await saveShot(page, 'home-desktop-normal.png');

        // 2. Open exams modal from Home, update exams A101 -> B202, verify Home updates immediately
        await page.locator('#home-exams .home-agenda-link').click();
        await page.locator('#exams-modal.active').waitFor({ state: 'visible' });
        await page.locator('#update-exams-btn').click();
        await page.locator('#exams-content', { hasText: '教B202' }).waitFor({ state: 'visible' });
        await page.locator('#exams-close-btn').click();
        await page.locator('#urgent-content', { hasText: '教B202' }).waitFor({ state: 'visible' });
        const updatedText = await page.locator('#urgent-content').innerText();
        assert.doesNotMatch(updatedText, /教A101/);

        // 3. Mobile viewport (390x844) normal screenshot + overflow check
        await page.setViewportSize({ width: 390, height: 844 });
        const hasHorizontalOverflow = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth + 1);
        assert.equal(hasHorizontalOverflow, false, 'Mobile home must not overflow horizontally');
        await saveShot(page, 'home-mobile-normal.png');
        await page.setViewportSize({ width: 1360, height: 840 });

        // 4. First-failure network retry on refresh succeeds transparently
        failFirstNetwork = true;
        const callsBeforeRetry = urgentCalls;
        await page.locator('#page-home .refresh-btn').click();
        await page.waitForFunction(prev => document.querySelector('#page-home .refresh-btn')?.getAttribute('aria-busy') === 'false', callsBeforeRetry);
        assert.equal(urgentCalls, callsBeforeRetry + 2, 'First network failure must retry once automatically');
        assert.match(await page.locator('#urgent-content').innerText(), /教B202/);

        // 5. Partial failure: valid schedule remains visible while exam cache error is surfaced
        urgentMode = 'partial_error';
        await page.locator('#page-home .refresh-btn').click();
        await page.locator('#urgent-content', { hasText: '本地考试缓存损坏' }).waitFor({ state: 'visible' });
        assert.match(await page.locator('#urgent-content').innerText(), /数据结构与算法/);
        assert.match(await page.locator('#home-source').innerText(), /同步考试/);
        await saveShot(page, 'home-desktop-partial-error.png');

        // 6. Unsynced state -> click direct sync button -> updates Home immediately
        urgentMode = 'unsynced';
        await page.locator('#page-home .refresh-btn').click();
        await page.locator('#urgent-content', { hasText: '尚未同步课表与考试' }).waitFor({ state: 'visible' });
        await saveShot(page, 'home-desktop-unsynced.png');
        await page.locator('#home-source button', { hasText: '同步课表' }).click();
        await page.locator('#urgent-content .event-title', { hasText: '高等数学期中考试' }).waitFor({ state: 'visible' });
        assert.equal(scheduleSynced, true);

        // 7. event=null keeps valid same-day snapshot and reports error in place (never claims empty)
        urgentMode = 'null_event';
        await page.locator('#page-home .refresh-btn').click();
        await page.locator('#home-refresh-status', { hasText: '异常' }).waitFor({ state: 'visible' });
        assert.match(await page.locator('#urgent-content').innerText(), /高等数学期中考试/);

        // 8. Background exams_syncing=true auto-reloads into fresh exams
        urgentMode = 'syncing';
        await page.locator('#page-home .refresh-btn').click();
        await page.locator('#home-source', { hasText: '正在同步' }).waitFor({ state: 'visible' });
        await page.locator('#urgent-content .event-title', { hasText: '高等数学期中考试' }).waitFor({ state: 'visible', timeout: 5000 });
        assert.ok(syncPollCalls >= 2, 'Should auto-reload when exams_syncing is true');

        // 9. Cross-account response (account B while logged in as A) is rejected & clears stale DOM
        urgentMode = 'wrong_account';
        await page.locator('#page-home .refresh-btn').click();
        await page.locator('#urgent-content', { hasText: '重新登录' }).waitFor({ state: 'visible' });
        assert.doesNotMatch(await page.locator('#urgent-content').innerText(), /他人课程不应显示/);

        // 10. Restore normal snapshot then hit 401 -> must clear snapshot completely and offer relogin
        urgentMode = 'normal';
        await page.locator('#page-home .refresh-btn').click();
        await page.locator('#urgent-content .event-title', { hasText: '高等数学期中考试' }).waitFor({ state: 'visible' });
        urgentMode = 'auth_expired';
        await page.locator('#page-home .refresh-btn').click();
        await page.locator('#urgent-content', { hasText: '重新登录' }).waitFor({ state: 'visible' });
        assert.doesNotMatch(await page.locator('#urgent-content').innerText(), /高等数学期中考试/);
        assert.equal(await page.locator('#home-exams').isHidden(), true);

        assert.deepEqual(pageErrors, [], `Unexpected page errors: ${pageErrors.join('; ')}`);
        console.log('Browser Home reliability verification passed (normal, mobile, exam modal sync, weak-network retry, partial error, unsynced sync, null event, background poll, cross-account guard, 401 relogin)');
    } finally {
        await browser.close();
    }
})();
