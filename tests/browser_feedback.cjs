// 真实模板和脚本，所有请求均由离线 fixtures 响应。
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const { renderedIndex } = require('./browser_schedule_actions.cjs');
const root = path.resolve(__dirname, '..');
const adminHTML = fs.readFileSync(path.join(root, 'templates/admin.html'), 'utf8')
    .replace(/{{\s*static_versioned\('([^']+)'\)\s*}}/g, (_, file) => '/static/' + file);
const time = '2026-12-22T12:00:00';
const reply = id => ({ id, username: '同学', content: '回复' + id + '<img src=x>', create_time: time });
const post = id => ({ id, username: '学生', is_own: id === 1, content: '原文' + id + 'x'.repeat(80),
    visibility: id === 1 ? 'self' : 'public', create_time: time, needs_reply: id === 3,
    reply_count: id === 1 ? 5 : 0, replies: id === 1 ? [3, 4, 5].map(reply) : [] });

async function check(browser, admin, width, colorScheme) {
    const page = await browser.newPage({ viewport: {width, height: 850}, colorScheme, reducedMotion: 'reduce',
        serviceWorkers: 'block' });
    page.setDefaultTimeout(5000);
    const errors = [], urls = [];
    let sent = false, release, hold;
    page.on('pageerror', e => errors.push(e.message));
    await page.route('**/*', async route => {
        const { origin, pathname, searchParams: query } = new URL(route.request().url());
        if (origin !== 'http://urp.test') return route.abort();
        if (pathname === '/') return route.fulfill({contentType:'text/html', body:admin ? adminHTML : renderedIndex});
        if (pathname.startsWith('/static/')) return route.fulfill({path:path.join(root, pathname)});
        const ok = json => route.fulfill({json:{success:true, ...json}});
        if (!pathname.includes('/feedback')) {
            return ok({bound:true, username:'student', account:'student', announcements:[], event:null, data:[]});
        }
        urls.push([pathname, Object.fromEntries(query)]);
        if (pathname.endsWith('/replies')) {
            assert.equal(query.get('before'), '3');
            return ok({replies:[1, 2].map(reply), reply_count:2});
        }
        if (pathname.endsWith('/reply')) {
            sent = true;
            return ok({replies:[4, 5, 6].map(reply), reply_count:6});
        }
        if (route.request().method() === 'POST') return ok({feedback:post(5)});
        assert.equal(query.get('page_size'), '20');
        if (admin) {
            if (query.get('filter') === 'pending') {
                return ok({feedbacks: sent ? [] : [post(3)], next:null});
            }
            return ok(query.has('cursor') ? {feedbacks:[post(2)], next:null} : {feedbacks:[post(1)], next:'next'});
        }
        if (query.has('cursor')) {
            const mine = query.get('scope') === 'mine';
            if (mine) await hold;
            return ok(mine
                ? {my_feedbacks:[post(4)], pages:{mine:{total:2, next:null}}}
                : {public_feedbacks:[post(3)], pages:{public:{total:2, next:null}}});
        }
        return ok({my_feedbacks:[post(1)], public_feedbacks:[post(2)],
            pages:{mine:{total:2, next:'my-next'}, public:{total:2, next:'public-next'}}});
    });
    await page.goto('http://urp.test/');
    if (admin) {
        await page.locator('#admin-key').fill('offline');
        await page.locator('#admin-login-form button[type="submit"]').click();
        await page.locator('#tab-content-button').click();
    } else {
        await page.waitForFunction(() => window.URP?.store.getState().currentPage === 'home');
        await page.evaluate(() => switchPage('feedback'));
    }
    const list = page.locator(admin ? '#feedback-list' : '#feedback-list-content');
    await list.getByText('查看更早回复（2 条）').click();
    await list.getByText('回复1<img src=x>').waitFor();
    const floors = list.locator(admin ? '.reply-floor' : '.feedback-floor-num');
    assert.deepEqual((await floors.allTextContents()).slice(0,6), ['1楼','2楼','3楼','4楼','5楼','6楼']);
    assert.equal(await list.locator('img').count(), 0);
    await list.getByText(admin ? '加载更多反馈' : '加载更多公开讨论').click();
    await list.getByText(admin ? /原文2/ : /原文3/).waitFor();
    assert.equal(await page.evaluate(() => document.activeElement.matches('.feedback-card,.announcement-card')), true);
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false);
    if (admin) {
        await page.locator('#feedback-filter').selectOption('pending');
        await list.getByText(/原文3/).waitFor();
        assert.equal(await list.locator('.announcement-card').count(), 1);
        await list.locator('.edit-btn').click();
        await page.locator('#feedback-reply-content').fill('答复');
        await page.locator('#feedback-reply-modal [type=submit]').click();
        await list.getByText('暂无待跟进反馈').waitFor();
        assert.equal(urls.at(-1)[1].filter, 'pending');
    } else {
        await page.locator('#reply-toggle-1').click();
        await page.locator('#reply-input-1').fill('回复6');
        await page.locator('#reply-box-1 button').click();
        await list.getByText('回复6<img src=x>').waitFor();
        assert.equal(urls.at(-1)[1].preview, '1');
        assert.equal(await list.locator('.feedback-card').count(), 3);
        await list.getByText('回复1<img src=x>').waitFor();
        await page.locator('#new-feedback-content').fill('新帖');
        await page.locator('.feedback-submit-btn').click();
        await list.getByText(/原文5/).waitFor();
        assert.equal(await list.locator('.feedback-card').count(), 4);
        await list.getByText('回复1<img src=x>').waitFor();
        hold = new Promise(resolve => { release = resolve; });
        await Promise.all([page.waitForRequest(/scope=mine/), list.getByText('加载更多我的反馈').click()]);
        await page.evaluate(() => URP.store.setState({currentUsername:'switched'}));
        release();
        await page.waitForFunction(() => !document.querySelector('[data-scope="mine"]').disabled);
        assert.equal(await list.getByText(/原文4/).count(), 0);
    }
    assert.deepEqual(errors, []);
    await page.close();
}

(async () => {
    const browser = await chromium.launch({headless:true});
    try {
        for (const admin of [false, true]) {
            for (const [width, scheme] of [[1440, 'light'], [390, 'dark']]) {
                await check(browser, admin, width, scheme);
            }
        }
        console.log('反馈分页、回复、换号和焦点回归通过');
    } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
