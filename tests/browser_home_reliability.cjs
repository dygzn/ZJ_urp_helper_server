// Real browser verification of integrated Home data reliability + UI/UX:
// normal/dark desktop, 390 light/dark, 375 WeChat UA (install/login equivalent),
// 320 narrow mobile, keyboard card navigation, ad collapse/restore, header account menu,
// manual refresh receipt, exam modal A101->B202 sync, weak-network retry, stale/partial/unsynced,
// event=null, background exams_syncing poll, cross-account guard, and 401 relogin.
const assert = require('node:assert/strict');
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const { execFileSync } = require('node:child_process');
const fs = require('node:fs');
const path = require('node:path');

const root = path.resolve(__dirname, '..');
const screenshotDir = process.env.HOME_SCREENSHOT_DIR || '';
if (screenshotDir) fs.mkdirSync(screenshotDir, { recursive: true });

const renderIndex = (adEnabled = false) => execFileSync(process.env.URP_PYTHON || path.join(root, '.venv/bin/python'), ['-c', `
from jinja2 import Environment, FileSystemLoader
env = Environment(loader=FileSystemLoader('templates'), autoescape=True)
env.globals['static_versioned'] = lambda file: '/static/' + file
ad = {'enabled': True, 'title': '校内自习室预约', 'summary': '支持实时查看空座与预约提醒', 'image_url': ''} if ${adEnabled ? 'True' : 'False'} else {'enabled': False}
print(env.get_template('index.html').render(ad=ad, chat_enabled=False, member_page_enabled=True, grades_require_member=True))
`], { cwd: root, encoding: 'utf8' });

const htmlWithAd = renderIndex(true);
const htmlPlain = renderIndex(false);

async function saveShot(page, filename) {
    if (!screenshotDir) return;
    await page.locator('#ui-toast-region .ui-toast').waitFor({ state: 'hidden' });
    await page.screenshot({ path: path.join(screenshotDir, filename), fullPage: true });
    if (page.viewportSize().width <= 390) {
        await page.screenshot({ path: path.join(screenshotDir, 'viewport-' + filename) });
    }
}

(async () => {
    const browser = await chromium.launch({ headless: true });
    try {
        // ==================== Part 1: Integrated Desktop & Mobile Home ====================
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

        const useFixtureDate = () => {
            const fixed = Date.parse('2026-09-30T09:30:00+08:00');
            const RealDate = Date;
            let start = performance.now();
            let base = fixed;
            window.advanceFixtureTo = timestamp => { base = RealDate.parse(timestamp); start = performance.now(); };
            class MockDate extends RealDate {
                constructor(...args) { super(...(args.length ? args : [MockDate.now()])); }
                static now() { return base + Math.floor(performance.now() - start); }
            }
            globalThis.Date = MockDate;
        };
        await page.addInitScript(useFixtureDate);

        await page.route('**/*', async route => {
            const req = route.request();
            const url = new URL(req.url());
            if (url.pathname === '/') {
                return route.fulfill({ contentType: 'text/html; charset=utf-8', body: htmlWithAd });
            }
            if (url.pathname.startsWith('/static/')) {
                return route.fulfill({ path: path.join(root, url.pathname) });
            }
            if (url.pathname === '/api/login') {
                const { username } = req.postDataJSON();
                return route.fulfill({ json: { success: true, bound: true, username } });
            }
            if (url.pathname === '/api/check_bind') {
                return route.fulfill({ json: { success: true, bound: true, username: '20240001' } });
            }
            if (url.pathname === '/api/member/status') {
                return route.fulfill({ json: { success: true, data: { is_member: true, member_type: 'basic', expire_time: '2027-03-01 00:00:00' } } });
            }
            if (url.pathname === '/api/announcements') {
                return route.fulfill({ json: { success: true, announcements: [], unread_count: 0 } });
            }
            if (url.pathname === '/api/ad/event') {
                return route.fulfill({ status: 204, body: '' });
            }
            if (url.pathname === '/api/schedule') {
                return route.fulfill({
                    json: {
                        success: true,
                        account: '20240001',
                        data: {
                            schedule: { 4: [{ '星期': 3, '节次': 5, '节数': 2, '课程名': '数据结构与算法', '位置': '仙林校区教C303' }] },
                            exams: [],
                            schedule_cached: true,
                            cache_stale: false,
                            exams_cache_stale: false,
                            semester_start: '2026-09-07',
                            revision: 1,
                        },
                    },
                });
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
                if (urgentMode === 'stale') {
                    return route.fulfill({
                        json: {
                            success: true,
                            account: '20240001',
                            event: {
                                current_week: 1,
                                schedule_cache_stale: true,
                                exams_cache_stale: true,
                                schedule_status: 'stale',
                                exams_status: 'stale',
                                schedule_cached_at: '2026-06-01T10:00+08:00',
                                exams_cached_at: '2026-06-01T10:05+08:00',
                                current: null,
                                next: null,
                                upcoming: [],
                                upcoming_exams: [],
                            },
                        },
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

        // 1. Desktop Light 1360x840: ongoing exam + next class + header account menu + ad popover collapse/restore
        await page.goto('http://urp.test/');
        await page.locator('#urgent-content .event-title', { hasText: '高等数学期中考试' }).waitFor({ state: 'visible' });
        const homeText = await page.locator('#page-home').innerText();
        assert.match(homeText, /正在考试/);
        assert.match(await page.locator('#home-source').innerText(), /08:10.*08:15/);
        await page.locator('#home-exams .home-agenda-link').click();
        await page.locator('#exams-content', { hasText: '教A101' }).waitFor();
        await page.keyboard.press('Escape');
        assert.match(homeText, /教A101/);
        assert.match(homeText, /座位号 18/);
        assert.match(homeText, /后结束/);
        assert.match(homeText, /数据结构与算法/);
        assert.match(homeText, /大学英语期末/);
        assert.equal(homeText.includes('·'), false, `Home must not contain middle dot: ${homeText}`);

        // Header ad popover & collapse check
        await page.locator('#header-ad-slot').waitFor({ state: 'visible' });
        await page.locator('.header-ad-options').click();
        await page.locator('#header-ad-detail').waitFor({ state: 'visible' });
        await page.locator('#header-ad-detail [data-ad-action="dismiss"]').click();
        assert.equal(await page.locator('#header-ad-slot').isHidden(), true);

        // Header account menu popover shows member status cleanly without middle dot
        await page.locator('#header-account-menu > summary').click();
        const popoverMemberText = await page.locator('#header-account-popover-member').innerText();
        assert.match(popoverMemberText, /基础会员.*2027-03-01/);
        assert.equal(popoverMemberText.includes('·'), false);
        await page.keyboard.press('Escape');

        await page.locator('#ui-toast-region .ui-toast').waitFor({ state: 'hidden' });
        // Manual refresh shows truthful local-cache receipt
        await page.locator('#page-home .refresh-btn').click();
        await page.locator('#home-refresh-status.is-success', { hasText: '已刷新本地缓存' }).waitFor({ state: 'visible' });
        assert.equal(await page.locator('#page-home .refresh-btn span').innerText(), '已刷新');
        await saveShot(page, 'desktop-1360-light.png');

        // Desktop Dark 1360x840 screenshot
        await page.evaluate(() => document.documentElement.setAttribute('data-color-scheme', 'dark'));
        await saveShot(page, 'desktop-1360-dark.png');
        await page.evaluate(() => document.documentElement.setAttribute('data-color-scheme', 'light'));

        await page.locator('#page-home .refresh-btn span', { hasText: '刷新提醒' }).waitFor({ state: 'visible' });

        // 2. Keyboard Enter on ongoing exam card opens exams modal; update A101 -> B202 reflects on Home
        const examCard = page.locator('#urgent-content .event-card[data-home-shortcut="exams"]').first();
        await examCard.click();
        await page.locator('#exams-modal.active').waitFor({ state: 'visible' });
        await page.locator('#exams-close-btn').click();
        await examCard.focus();
        await page.keyboard.press('Enter');
        await page.locator('#exams-modal.active').waitFor({ state: 'visible' });
        await page.locator('#update-exams-btn').click();
        await page.locator('#exams-content', { hasText: '教B202' }).waitFor({ state: 'visible' });
        await page.locator('#urgent-content', { hasText: '教B202' }).waitFor({ state: 'attached' });
        await page.keyboard.press('Escape');
        assert.ok(await examCard.evaluate(el => el === document.activeElement));
        await page.keyboard.press('Space');
        await page.locator('#exams-content', { hasText: '教B202' }).waitFor();
        await page.locator('#exams-close-btn').click();
        assert.ok(await examCard.evaluate(el => el === document.activeElement));
        assert.doesNotMatch(await page.locator('#urgent-content').innerText(), /教A101/);

        // Keyboard Enter on next class card switches to schedule page, then return home
        const classCard = page.locator('#urgent-content .event-card[data-home-shortcut="schedule"]').first();
        await classCard.focus();
        await page.keyboard.press('Enter');
        await page.locator('#page-schedule.active').waitFor({ state: 'visible' });
        await page.locator('#desktop-navigation .nav-item[data-page="home"]').click();
        await page.locator('#page-home.active').waitFor({ state: 'visible' });
        await page.locator('#urgent-content', { hasText: '教B202' }).waitFor({ state: 'visible' });

        // 3. Mobile 390x844 Light & Dark + 2-column feature grid + zero overflow
        await page.setViewportSize({ width: 390, height: 844 });
        assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth + 1), false, '390px must not overflow');
        const gridCols390 = await page.evaluate(() => getComputedStyle(document.querySelector('#page-home .home-feature-grid')).gridTemplateColumns.split(' ').length);
        assert.equal(gridCols390, 2, '390px mobile feature grid must be 2 columns');
        await saveShot(page, 'mobile-390-light.png');
        await page.evaluate(() => document.documentElement.setAttribute('data-color-scheme', 'dark'));
        await saveShot(page, 'mobile-390-dark.png');
        await page.evaluate(() => document.documentElement.setAttribute('data-color-scheme', 'light'));

        // 4. Mobile 320x568 ultra-narrow zero overflow
        await page.setViewportSize({ width: 320, height: 568 });
        assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth + 1), false, '320px must not overflow');
        await saveShot(page, 'mobile-320-light.png');
        await page.evaluate(() => document.documentElement.setAttribute('data-color-scheme', 'dark'));
        await saveShot(page, 'mobile-320-dark.png');
        await page.evaluate(() => document.documentElement.setAttribute('data-color-scheme', 'light'));
        await page.setViewportSize({ width: 1360, height: 840 });

        // 5. Actionable stale notice (both update buttons)
        urgentMode = 'stale';
        await page.locator('#page-home .refresh-btn').click();
        await page.locator('#urgent-content .calendar-cache-notice.is-actionable').waitFor({ state: 'visible' });
        const staleActions = await page.locator('#urgent-content .calendar-cache-actions button').allInnerTexts();
        assert.deepEqual(staleActions, ['去更新课表', '去更新考试']);
        await saveShot(page, 'desktop-1360-stale.png');

        // A direct POST stays pending while the same update is opened in the modal.
        let releasePost;
        let posts = 0;
        const barrier = new Promise(resolve => { releasePost = resolve; });
        await page.route('**/api/update_exams', async route => {
            posts++;
            assert.equal(route.request().headers()['x-account'], '20240001');
            await barrier;
            urgentMode = 'normal';
            examRoom = '教B202';
            await route.fulfill({ json: { success: true } });
        });
        await Promise.all([
            page.waitForRequest('**/api/update_exams'),
            page.locator('#home-source button', { hasText: '同步考试' }).click(),
        ]);
        await page.locator('.calendar-cache-actions button', { hasText: '去更新考试' }).click();
        assert.ok(await page.locator('#update-exams-btn').isDisabled());
        await page.evaluate(() => { window.updateExamsData(); });
        releasePost();
        await page.locator('#exams-content', { hasText: '教B202' }).waitFor();
        await page.locator('#urgent-content', { hasText: '教B202' }).waitFor({ state: 'attached' });
        await page.keyboard.press('Escape');
        assert.equal(posts, 1);
        await page.unroute('**/api/update_exams');
        urgentMode = 'stale';
        await page.evaluate(() => window.refreshUrgentEvent());

        // 6. Weak-network first-failure retry succeeds transparently
        urgentMode = 'normal';
        failFirstNetwork = true;
        const callsBeforeRetry = urgentCalls;
        await page.locator('#page-home .refresh-btn').click();
        await page.locator('#urgent-content .event-title', { hasText: '高等数学期中考试' }).waitFor({ state: 'visible' });
        assert.equal(urgentCalls, callsBeforeRetry + 2);

        // 7. Partial failure keeps valid schedule while surfacing exam cache error
        urgentMode = 'partial_error';
        await page.locator('#page-home .refresh-btn').click();
        await page.locator('#urgent-content', { hasText: '本地考试缓存损坏' }).waitFor({ state: 'visible' });
        assert.match(await page.locator('#urgent-content').innerText(), /数据结构与算法/);
        assert.match(await page.locator('#home-source').innerText(), /同步考试/);

        // 8. Unsynced -> direct sync updates Home immediately
        urgentMode = 'unsynced';
        await page.locator('#page-home .refresh-btn').click();
        await page.locator('#urgent-content', { hasText: '尚未同步课表与考试' }).waitFor({ state: 'visible' });
        await page.locator('#home-source button', { hasText: '同步课表' }).click();
        await page.locator('#urgent-content .event-title', { hasText: '高等数学期中考试' }).waitFor({ state: 'visible' });
        assert.equal(scheduleSynced, true);

        // 9. event=null keeps snapshot and reports error (never green receipt, never empty)
        urgentMode = 'null_event';
        await page.locator('#page-home .refresh-btn').click();
        await page.locator('#home-refresh-status', { hasText: '异常' }).waitFor({ state: 'visible' });
        assert.equal(await page.locator('#home-refresh-status').evaluate(el => el.classList.contains('is-success')), false);

        assert.match(await page.locator('#urgent-content').innerText(), /教B202/);
        assert.ok(await page.locator('#home-exams').isVisible());

        // 10. Background exams_syncing=true auto-reloads
        urgentMode = 'syncing';
        await page.locator('#page-home .refresh-btn').click();
        await page.locator('#home-source', { hasText: '正在同步' }).waitFor({ state: 'visible' });
        await page.locator('#urgent-content .event-title', { hasText: '高等数学期中考试' }).waitFor({ state: 'visible', timeout: 5000 });
        assert.ok(syncPollCalls >= 2);

        const reauthenticate = async (account = '20240001') => {
            await page.locator('#login-modal.active').waitFor();
            await page.fill('#username', account);
            await page.fill('#password', 'test-only');
            await page.locator('#login-form button[type=submit]').click();
            await page.locator('#urgent-content .event-title').first().waitFor();
            assert.equal(await page.evaluate(() => window.URP.store.getState().currentUsername), account);
        };

        // 11. Cross-account response rejected without displaying account B
        urgentMode = 'wrong_account';
        await page.locator('#page-home .refresh-btn').click();
        await page.locator('#login-modal.active #login-error', { hasText: '账号已变更' }).waitFor();
        assert.doesNotMatch(await page.locator('#urgent-content').textContent(), /他人课程不应显示/);
        urgentMode = 'normal';
        await reauthenticate();

        // 12. 401 after valid snapshot clears residue & offers relogin without green receipt
        urgentMode = 'normal';
        await page.locator('#page-home .refresh-btn').click();
        await page.locator('#urgent-content .event-title', { hasText: '高等数学期中考试' }).waitFor({ state: 'visible' });
        urgentMode = 'auth_expired';
        await page.locator('#page-home .refresh-btn').click();
        await page.locator('#urgent-content', { hasText: '重新登录' }).waitFor({ state: 'visible' });
        assert.doesNotMatch(await page.locator('#urgent-content').innerText(), /高等数学期中考试/);
        assert.equal(await page.locator('#home-refresh-status').evaluate(el => el.classList.contains('is-success')), false);

        assert.ok(await page.locator('#home-exams').isHidden());
        assert.equal(await page.locator('#home-exams-list').textContent(), '');
        assert.ok(await page.locator('#home-source').isHidden());

        // Mixed cache states, genuine empty results and storage recovery.
        const refresh = () => page.evaluate(() => window.refreshUrgentEvent());
        const empty = { current: null, next: null, upcoming: [], upcoming_exams: [],
            schedule_status: 'unsynced', exams_status: 'empty', exams_cached_at: '2026-09-30T08:15+08:00' };
        await page.route('**/api/urgent_event', route => route.fulfill({ json: { success: true, account: '20240001', event: empty } }));
        await refresh();
        assert.match(await page.locator('#urgent-content').innerText(), /尚未同步课表(?!与考试)/);
        assert.match(await page.locator('#home-source').innerText(), /08:15/);
        Object.assign(empty, { schedule_status: 'error', exams_status: 'error', schedule_error: '课表异常', exams_error: '考试异常' });
        await refresh();
        assert.doesNotMatch(await page.locator('#urgent-content').innerText(), /暂无后续安排/);
        assert.equal(await page.locator('#home-refresh-status.is-success').count(), 0);
        assert.equal(await page.locator('#page-home .refresh-btn').getAttribute('aria-label'), '刷新提醒');
        await saveShot(page, 'desktop-double-error.png');
        Object.assign(empty, { schedule_status: 'empty', exams_status: 'ready', schedule_error: null, exams_error: null, unplaced_exams_count: 2 });
        await refresh();
        assert.match(await page.locator('#urgent-content').innerText(), /2 场考试暂未排定时间/);
        await page.setViewportSize({ width: 320, height: 568 });
        await saveShot(page, 'mobile-320-pending.png');
        await page.setViewportSize({ width: 1360, height: 840 });
        Object.assign(empty, { exams_status: 'empty', unplaced_exams_count: 0 });
        await refresh();
        assert.match(await page.locator('#urgent-content').innerText(), /暂无后续安排/);
        await page.evaluate(() => {
            window.originalGetItem = Storage.prototype.getItem;
            Storage.prototype.getItem = () => { throw new Error('storage disabled'); };
        });
        await refresh();
        assert.equal(await page.locator('#page-home .refresh-btn').getAttribute('aria-busy'), 'false');
        assert.match(await page.locator('#home-refresh-status').innerText(), /本地存储/);
        await page.evaluate(() => { Storage.prototype.getItem = window.originalGetItem; });
        await refresh();
        assert.ok(await page.locator('#home-refresh-status.is-success').isVisible());
        await page.unroute('**/api/urgent_event');

        // A different account's exam response must never change identity or reveal either timetable.
        urgentMode = 'normal';
        await refresh();
        await page.route('**/api/exams', route => route.fulfill({ json: {
            success: true, account: '20240002', exams: [{ course: '他人考试', location: 'C999' }],
        } }));
        await examCard.click();
        await page.locator('#login-modal.active #login-error', { hasText: '账号已变更' }).waitFor();
        assert.doesNotMatch(await page.locator('#exams-content').textContent(), /C999|他人考试/);
        await page.keyboard.press('Escape');
        assert.equal(await page.evaluate(() => window.URP.store.getState().currentUsername), null);
        assert.doesNotMatch(await page.locator('#page-home').textContent(), /教B202|座位号 18|操作系统|大学英语期末|数据结构与算法/);
        assert.ok(await page.locator('#login-modal.active').isVisible());
        await page.unroute('**/api/exams');
        await reauthenticate();

        // A committed update invalidates the old room before either follow-up GET settles.
        let writes = 0;
        let reads = 0;
        let failReminder = false;
        let listMode = 'failure';
        await page.route('**/api/update_exams', route => {
            writes++;
            if (listMode === 'unsynced') listMode = 'empty';
            examRoom = '教B202';
            return route.fulfill({ json: { success: true } });
        });
        await page.route('**/api/exams', route => listMode === 'failure' ? route.abort('failed')
            : route.fulfill({ json: { success: true, account: '20240001', exams: [], exams_status: listMode } }));
        await page.route('**/api/urgent_event', route => {
            reads++;
            if (failReminder) return route.abort('failed');
            const event = buildNormalEvent();
            if (examRoom === '教A101') event.exams_sync_error = '自动同步失败';
            return route.fulfill({ json: { success: true, account: '20240001', event } });
        });
        examRoom = '教A101';
        await refresh();
        await page.locator('#home-source button', { hasText: '同步考试' }).click();
        await page.locator('#urgent-content', { hasText: '教B202' }).waitFor();
        await page.locator('#ui-toast-region', { hasText: '网络连接失败' }).waitFor();
        assert.deepEqual([writes, reads], [1, 2]);
        assert.doesNotMatch(await page.locator('#urgent-content').innerText(), /教A101/);
        await saveShot(page, 'desktop-list-failed-home-fresh.png');
        for (const mode of ['failure', 'empty']) {
            listMode = mode;
            examRoom = '教A101';
            await refresh();
            failReminder = true;
            await page.evaluate(() => window.syncHomeExams());
            assert.doesNotMatch(await page.locator('#page-home').innerText(), /教A101|正在考试/);
            assert.match(await page.locator('#urgent-content').innerText(), /重试/);
            assert.ok(await page.locator('#home-exams').isHidden());
            failReminder = false;
            await page.locator('#urgent-content button', { hasText: '重试' }).click();
            await page.locator('#urgent-content', { hasText: '教B202' }).waitFor();
        }
        assert.equal(writes, 3);
        await page.locator('#home-exams .home-agenda-link').click();
        await page.locator('#exams-content', { hasText: '暂无考试安排' }).waitFor();
        assert.equal(writes, 3);
        await page.keyboard.press('Escape');
        listMode = 'unsynced';
        await page.locator('#home-exams .home-agenda-link').click();
        await page.locator('#exams-content', { hasText: '暂无考试安排' }).waitFor();
        assert.equal(writes, 4);
        await page.keyboard.press('Escape');
        await page.unroute('**/api/update_exams');
        await page.unroute('**/api/exams');
        await page.unroute('**/api/urgent_event');

        // Real browser timers must cross the 11:00 boundary without waiting a rounded minute.
        let boundaryReads = 0;
        await page.route('**/api/urgent_event', route => {
            const event = buildNormalEvent();
            if (++boundaryReads === 1) event.current.remaining = 1;
            else event.current = null;
            return route.fulfill({ json: { success: true, account: '20240001', event } });
        });
        await page.evaluate(() => {
            window.advanceFixtureTo('2026-09-30T10:59:59+08:00');
            return window.refreshUrgentEvent();
        });
        assert.match(await page.locator('#urgent-content').innerText(), /正在考试/);
        await page.locator('.event-card-current').waitFor({ state: 'detached', timeout: 2500 });
        await page.locator('#urgent-content .event-title', { hasText: '数据结构与算法' }).waitFor();
        assert.equal(boundaryReads, 2);
        await page.unroute('**/api/urgent_event');
        await page.evaluate(() => window.advanceFixtureTo('2026-09-30T09:30:00+08:00'));
        await refresh();

        // Schedule-originated mismatch: verify the live DOM, cache and a late A response.
        const scheduleData = account => ({
            success: true, account,
            data: {
                semester_start: '2026-09-07', schedule_cached: true,
                schedule: { 4: [{ 星期: 1, 节次: 1, 节数: 2, 课程名: '账号课程', 位置: account === '20240001' ? 'A301' : 'B301' }] },
                exams: [{ week: 4, day: 3, course: '账号考试', time: '09:00-11:00', seat: '17', location: 'A101' }],
            },
        });
        const goSchedule = () => page.locator('#desktop-navigation [data-page="schedule"]').click();
        const mismatch = { success: false, code: 'ACCOUNT_MISMATCH', account: '20240002' };
        const assertSignedOut = async () => {
            await page.locator('#login-modal.active #login-error', { hasText: '账号已变更' }).waitFor();
            await page.keyboard.press('Escape');
            assert.ok(await page.locator('#login-modal.active').isVisible());
            assert.ok(await page.locator('#exams-modal').isHidden());
            assert.doesNotMatch(await page.locator('#page-schedule').textContent(), /账号课程|账号考试|A301|A101|座位号 17|B301/);
            assert.doesNotMatch(await page.locator('#exams-content').textContent(), /A101|座位号 17/);
            assert.deepEqual(await page.evaluate(() => {
                const s = window.URP.store.getState();
                return [s.currentUsername, s.isGuestMode, s.cachedSchedule, s.cachedExams,
                    s.cachedScheduleExams.length, s.currentScheduleMap.size, s.scheduleReference, s.scheduleOwnerToken];
            }), [null, true, null, null, 0, 0, null, null]);
        };
        let scheduleReads = 0;
        let scheduleAccount = '20240001';
        let unblockSchedule;
        let blockedRead;
        await page.route('**/api/schedule', async route => {
            scheduleReads++;
            assert.equal(route.request().headers()['x-account'], '20240001');
            const snapshot = scheduleData(scheduleAccount);
            if (blockedRead) await blockedRead;
            await route.fulfill({ json: snapshot });
        });
        await page.route('**/api/exams', route => {
            assert.equal(route.request().headers()['x-account'], '20240001');
            return route.fulfill({ status: 409, json: mismatch });
        });
        for (const delay of [false, true]) {
            await goSchedule();
            await page.locator('.is-current .course-card', { hasText: 'A301' }).waitFor();
            await page.locator('.is-current .course-card', { hasText: 'A101' }).waitFor();
            assert.match(await page.locator('#page-schedule').innerText(), /座位号 17/);
            if (delay) {
                blockedRead = new Promise(resolve => { unblockSchedule = resolve; });
                await Promise.all([page.waitForRequest('**/api/schedule'), page.evaluate(() => {
                    window.pendingSchedule = window.refreshScheduleDisplay(4);
                })]);
            }
            await page.locator('#schedule-more summary').click();
            await page.locator('#schedule-exams-btn').click();
            await assertSignedOut();
            if (delay) {
                unblockSchedule();
                blockedRead = null;
                await page.evaluate(() => window.pendingSchedule);
                await assertSignedOut();
            } else {
                await saveShot(page, 'desktop-schedule-account-mismatch.png');
            }
            const beforeReentry = scheduleReads;
            scheduleAccount = '20240002';
            await page.evaluate(() => { window.switchPage('home'); window.switchPage('schedule'); });
            await assertSignedOut();
            assert.equal(scheduleReads, beforeReentry);
            scheduleAccount = '20240001';
            await reauthenticate();
        }
        await page.unroute('**/api/exams');
        // Even a 200 response with a different account cannot authenticate the user.
        scheduleAccount = '20240002';
        await goSchedule();
        await assertSignedOut();
        await page.unroute('**/api/schedule');
        await page.route('**/api/urgent_event', route => {
            assert.equal(route.request().headers()['x-account'], '20240002');
            const event = buildNormalEvent();
            event.current.location = 'B401';
            return route.fulfill({ json: { success: true, account: '20240002', event } });
        });
        await reauthenticate('20240002');
        await page.locator('#urgent-content', { hasText: 'B401' }).waitFor();
        await page.unroute('**/api/urgent_event');
        await refresh();
        await assertSignedOut();
        await reauthenticate();

        // A delayed 401 must not invalidate an account that has since logged in.
        let releaseExpired;
        const expired = new Promise(resolve => { releaseExpired = resolve; });
        const expiredPost = async route => {
            await expired;
            await route.fulfill({ status: 401, json: { success: false, code: 'AUTH_EXPIRED', message: '旧会话过期' } });
        };
        await page.route('**/api/update_exams', expiredPost);
        await Promise.all([page.waitForRequest('**/api/update_exams'), page.evaluate(() => {
            window.oldJob = window.syncHomeExams();
        })]);
        await page.evaluate(() => {
            window.URP.store.setState({ currentUsername: '20240002' });
            window.rememberBoundUsername('20240002');
        });
        releaseExpired();
        await page.evaluate(() => window.oldJob);
        assert.ok(await page.locator('#login-modal').isHidden());
        assert.equal(await page.evaluate(() => window.URP.store.getState().currentUsername), '20240002');
        await page.unroute('**/api/update_exams', expiredPost);
        await refresh();
        await assertSignedOut();
        await reauthenticate();

        // An actual account change clears synchronous DOM state and cancels in-flight A responses.
        let releaseOld;
        const old = new Promise(resolve => { releaseOld = resolve; });
        await page.route('**/api/urgent_event', async route => {
            await old;
            await route.fulfill({ json: { success: true, account: '20240001', event: buildNormalEvent() } });
        });
        await page.route('**/api/exams', async route => {
            await old;
            await route.fulfill({ json: { success: true, account: '20240001', exams: [{ course: '旧账号考试', location: 'A101' }] } });
        });
        await page.route('**/api/update_exams', async route => {
            await old;
            await route.fulfill({ json: { success: true } });
        });
        await Promise.all([page.waitForRequest('**/api/urgent_event'), page.locator('#page-home .refresh-btn').click()]);
        await Promise.all([page.waitForRequest('**/api/exams'), examCard.click()]);
        await Promise.all([page.waitForRequest('**/api/update_exams'), page.locator('#update-exams-btn').click()]);
        const cleared = await page.evaluate(() => {
            window.URP.store.setState({ currentUsername: '20240002' });
            return ['urgent-content', 'home-followup', 'home-exams-list', 'home-source', 'exams-content']
                .map(id => document.getElementById(id).textContent);
        });
        assert.deepEqual(cleared, ['', '', '', '', '']);
        releaseOld();
        await page.unrouteAll({ behavior: 'wait' });
        assert.equal(await page.locator('#urgent-content').textContent(), '');
        assert.equal(await page.locator('#exams-content').textContent(), '');
        assert.equal(await page.evaluate(() => window.URP.store.getState().cachedExams), null);
        assert.ok(await page.locator('#update-exams-btn').isEnabled());
        await page.close();

        // ==================== Part 2: 375 WeChat UA & Install/Tip Equivalence (browser_install equivalent) ====================
        // 2a. 375x812 iPhone MicroMessenger (logged-in home + wechat tip + install guide + dismiss persistence)
        const wxHome = await browser.newPage({ viewport: { width: 375, height: 812 }, userAgent: 'iPhone MicroMessenger', reducedMotion: 'reduce' });
        await wxHome.addInitScript(useFixtureDate);
        wxHome.on('pageerror', err => pageErrors.push(err.message));
        await wxHome.route('**/*', route => {
            const url = new URL(route.request().url());
            if (url.pathname === '/') return route.fulfill({ contentType: 'text/html; charset=utf-8', body: htmlPlain });
            if (url.pathname.startsWith('/static/')) return route.fulfill({ path: path.join(root, url.pathname) });
            if (url.pathname === '/api/check_bind') return route.fulfill({ json: { success: true, bound: true, username: '20240001' } });
            if (url.pathname === '/api/urgent_event') return route.fulfill({ json: { success: true, account: '20240001', event: buildNormalEvent() } });
            return route.fulfill({ json: { success: true, data: {}, announcements: [], exams: [] } });
        });
        await wxHome.goto('http://urp.test/');
        await wxHome.locator('#urgent-content .event-title', { hasText: '高等数学期中考试' }).waitFor({ state: 'visible' });
        const tip = wxHome.locator('#page-home .wechat-tip');
        assert.equal(await tip.isVisible(), true, 'WeChat tip must be visible in 375 MicroMessenger');
        assert.equal(await wxHome.evaluate(() => document.documentElement.scrollWidth > window.innerWidth + 1), false, '375 WeChat must not overflow');
        await saveShot(wxHome, 'mobile-375-wechat-home.png');
        await wxHome.evaluate(() => document.documentElement.setAttribute('data-color-scheme', 'dark'));
        await saveShot(wxHome, 'mobile-375-wechat-home-dark.png');
        await wxHome.evaluate(() => document.documentElement.setAttribute('data-color-scheme', 'light'));
        await tip.locator('[data-install]').click();
        await wxHome.locator('.install-guide').waitFor({ state: 'visible' });
        assert.match(await wxHome.locator('.install-guide').innerText(), /Safari/);
        await wxHome.keyboard.press('Escape');
        assert.equal(await tip.locator('[data-install]').evaluate(el => el === document.activeElement), true);
        await tip.locator('[data-dismiss-tip]').click();
        assert.equal(await tip.isVisible(), false);
        await wxHome.close();

        // 2b. 375x812 Android MicroMessenger (login page: submit stays above fold, wechat tip below form)
        const wxLogin = await browser.newPage({ viewport: { width: 375, height: 812 }, userAgent: 'Android MicroMessenger', reducedMotion: 'reduce' });
        wxLogin.on('pageerror', err => pageErrors.push(err.message));
        await wxLogin.route('**/*', route => {
            const url = new URL(route.request().url());
            if (url.pathname === '/') return route.fulfill({ contentType: 'text/html; charset=utf-8', body: htmlPlain });
            if (url.pathname.startsWith('/static/')) return route.fulfill({ path: path.join(root, url.pathname) });
            if (url.pathname === '/api/check_bind') return route.fulfill({ json: { success: true, bound: false } });
            return route.fulfill({ json: { success: true, data: {} } });
        });
        await wxLogin.goto('http://urp.test/');
        await wxLogin.locator('#login-modal.active').waitFor({ state: 'visible' });
        const submitBox = await wxLogin.locator('#login-form button[type="submit"]').boundingBox();
        const tipBox = await wxLogin.locator('#login-modal.active .wechat-tip').boundingBox();
        assert.ok(submitBox && tipBox && submitBox.y + submitBox.height <= 812, 'Login submit must remain above fold on 375px WeChat');
        assert.ok(tipBox.y > submitBox.y, 'WeChat tip must sit below login submit button');
        await saveShot(wxLogin, 'mobile-375-wechat-login.png');
        await wxLogin.evaluate(() => document.documentElement.setAttribute('data-color-scheme', 'dark'));
        await saveShot(wxLogin, 'mobile-375-wechat-login-dark.png');
        await wxLogin.evaluate(() => document.documentElement.setAttribute('data-color-scheme', 'light'));
        await wxLogin.close();

        assert.deepEqual(pageErrors, [], `Unexpected page errors: ${pageErrors.join('; ')}`);
        console.log('Integrated browser Home reliability + UI/UX + 390/375-WeChat/320/dark verification passed');
    } finally {
        await browser.close();
    }
})();
