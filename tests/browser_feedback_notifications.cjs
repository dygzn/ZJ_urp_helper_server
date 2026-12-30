// 真实页面配合模拟 HTTP 响应，覆盖不同导航、延迟响应与只确认所见回复。
const assert = require('node:assert/strict');
const path = require('node:path');
const {execFileSync} = require('node:child_process');
const playwright = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const root = path.resolve(__dirname, '..');
const python = process.env.URP_PYTHON || path.join(root, '.venv/bin/python');
const date = '2026-12-29T08:15:00';
const reply = (id, content, username = '管理员') => ({id, username, content, create_time: date});
const post = (id, content, replies = []) => ({id, username: '2026000088', is_own: true,
    content, visibility: 'self', create_time: date, reply_count: replies.length, replies});
const old = post(1, '周三下午的实验课没有显示，更新课表后还是这样。');
const recent = post(28, '日程表切换周次后能否保留上次查看的日期？');
const answer = reply(51, '已修复实验课的显示问题。请在日程表里更新一次课表，再看看周三下午的安排。');
const other = reply(50, '已经记下建议，谢谢反馈。');
old.replies = [answer];
old.reply_count = 1;
recent.replies = [other];
recent.reply_count = 1;

function render(chat) {
    return execFileSync(python, ['-c', `
from jinja2 import Environment, FileSystemLoader
env = Environment(loader=FileSystemLoader('templates'), autoescape=True)
env.globals['static_versioned'] = lambda file: '/static/' + file
print(env.get_template('index.html').render(ad={'enabled': False}, chat_enabled=${chat ? 'True' : 'False'}))
`], {cwd: root, encoding: 'utf8'});
}

async function check(browser, width, chat) {
    const html = render(chat);
    const page = await browser.newPage({viewport: {width, height: 844}, reducedMotion:'reduce',
        locale:'zh-CN', serviceWorkers:'block', hasTouch: width < 769});
    const rows = new Map(), receipts = [], errors = [], polls = [], summaries = [];
    let failRead = false, delayDetails, delayPoll, delayList, delayRead, overrideSummary, news = 0;
    page.setDefaultTimeout(5500);
    page.on('pageerror', e => errors.push(e.message));
    const badge = () => ({success:true, account:old.username, unread_count:rows.size,
        latest_reply_id:Math.max(0,...rows.keys())});
    const add = (feedback, reply) => rows.set(reply.id, {feedback, reply});
    const poll = () => page.evaluate(() => URP.announcements.loadAnnouncementIndicator());
    const shot = async name => {
        if (process.env.FEEDBACK_OUTPUT) await page.screenshot({
            path:path.join(process.env.FEEDBACK_OUTPUT, name + '-' + width + '.png'), animations:'disabled',
        });
    };
    async function checkThemes(selector) {
        if (width !== 390) return;
        await page.setViewportSize({width:320,height:680});
        for (const theme of ['workspace','glass','paper','garden','clay']) {
            for (const mode of ['light','dark']) {
                const overflow = await page.evaluate(({selector,theme,mode}) => {
                    const root = document.documentElement;
                    root.dataset.uiTemplate = theme;
                    root.dataset.colorScheme = mode;
                    const area = document.querySelector(selector);
                    const rect = area.getBoundingClientRect();
                    return root.scrollWidth > innerWidth || area.scrollWidth > area.clientWidth + 1
                        || rect.left < 0 || rect.right > innerWidth || rect.height < 44
                        || [...area.querySelectorAll('button:not([hidden])')].some(el => el.offsetHeight < 44);
                },{selector,theme,mode});
                assert.equal(overflow,false, selector + '/' + theme + '/' + mode);
                if (theme === 'workspace' && mode === 'dark') await shot(selector === '#feedback-inbox' ? 'inbox-dark' : 'home-dark');
            }
        }
        await page.evaluate(() => {
            document.documentElement.dataset.uiTemplate = 'workspace';
            document.documentElement.dataset.colorScheme = 'light';
        });
        await page.setViewportSize({width,height:844});
    }
    await page.route('**/*', async route => {
        const req = route.request();
        const {origin, pathname, searchParams} = new URL(req.url());
        if (origin !== 'http://urp.test') return route.abort();
        if (pathname === '/') return route.fulfill({contentType:'text/html', body:html});
        if (pathname.startsWith('/static/')) return route.fulfill({path:path.join(root, pathname)});
        const send = data => route.fulfill({json:{success:true, ...data}});
        const headers = req.headers();
        if (pathname.startsWith('/api/feedback') || headers['x-feedback-summary'] === '1') {
            assert.equal(headers['x-feedback-account'], encodeURIComponent(old.username));
        }
        if (['/api/chat/unread','/api/announcements'].includes(pathname)) {
            if (headers['x-announcement-summary'] === '1') summaries.push(pathname);
            const payload = {data:{enabled:true, viewer_key:'offline', latest_id:chat ? 3 : 0},
                announcement_summary:{success:true, unread_count:news, preview:null}};
            if (headers['x-feedback-summary'] === '1') {
                polls.push(pathname);
                payload.feedback_summary = overrideSummary || badge();
                await delayPoll;
            }
            return send(payload);
        }
        if (pathname === '/api/feedback/unread') {
            const summary = badge();
            const item = rows.get(summary.latest_reply_id) || {feedback:null, reply:null};
            await delayDetails;
            return send({...item, feedback_summary:summary});
        }
        if (pathname === '/api/feedback') {
            assert.equal(headers['x-device-id']?.length > 0, true);
            if (searchParams.has('cursor')) return send({my_feedbacks:[old], pages:{mine:{total:2,next:null}}});
            assert.equal(headers['x-feedback-summary'],'1');
            await delayList;
            return send({my_feedbacks:[recent], public_feedbacks:[], feedback_summary:badge(),
                pages:{mine:{total:2, next:'older'}, public:{total:0, next:null}}});
        }
        if (pathname.endsWith('/read') && pathname.startsWith('/api/feedback/')) {
            assert.equal(req.method(), 'POST');
            const {reply_id} = req.postDataJSON();
            receipts.push(reply_id);
            assert.equal(pathname, `/api/feedback/${rows.get(reply_id)?.feedback.id}/read`);
            if (failRead) return send({success:false});
            rows.delete(reply_id);
            const summary = badge();
            await delayRead;
            return send({feedback_summary:summary});
        }
        if (pathname === '/api/urgent_event') {
            return send({event:{current:{title:'计算机网络',location:'第一教学楼 A201',time:'08:20-10:00',remaining:35},
                next:{title:'大学英语',location:'第二教学楼 B305',time:'10:20-12:00',type:'class',countdown:55},
                upcoming:[]}});
        }
        if (pathname === '/api/member/status') return send({data:{is_member:true,member_type:'basic',expire_time:'2027-06-01'}});
        return send({bound:true,username:old.username,account:old.username,announcements:[],event:null,data:{}});
    });
    await page.addInitScript(() => {localStorage.setItem('urp_miniapp_notice_dismissed_v1','1');});
    const initialSummary = page.waitForResponse(response =>
        response.request().headers()['x-feedback-summary'] === '1');
    await page.goto('http://urp.test/');
    await page.waitForFunction(() => window.URP?.store.getState().currentPage === 'home');
    await initialSummary;
    assert.deepEqual(summaries,[chat ? '/api/chat/unread' : '/api/announcements']);
    assert.deepEqual(polls, summaries);
    const home = page.locator('#home-feedback-alert');
    const menu = page.locator('#mobile-nav-more');
    const inbox = page.locator('#feedback-inbox');
    const toggle = page.locator('#feedback-inbox-toggle');
    const message = page.locator('#feedback-inbox-message');
    assert.ok(await home.isHidden());
    add(recent, other);
    add(old, answer);
    const before = polls.length;
    await poll();
    assert.deepEqual(polls.slice(before),[chat ? '/api/chat/unread' : '/api/announcements']);
    await home.waitFor();
    assert.match(await home.innerText(),/2 条新回复/);
    assert.ok(!(await page.locator('body').innerText()).includes(answer.content));
    assert.match(await menu.getAttribute('aria-label'), /反馈有 2 条新回复/);
    assert.equal(await page.locator('#nav-feedback-count').textContent(),'2 条新回复');
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth),true);
    await shot('home');
    await checkThemes('#home-feedback-alert');
    if (width < 769) {
        await menu.click();
        await page.locator('#mobile-feedback-count').getByText('2 条新回复').waitFor();
        await shot('more');
        await page.locator('#mobile-bottom-nav [data-page="home"]').click();
    } else if (width >= 1100) {
        await page.locator('#desktop-more-trigger.has-feedback-unread').click();
        await page.locator('#nav-feedback-count').waitFor();
        await shot('menu');
        await page.keyboard.press('Escape');
    } else {
        await page.locator('#menu-trigger.has-feedback-unread').click();
        await page.locator('#sidebar #nav-feedback-count').waitFor();
        await shot('menu');
        await page.keyboard.press('Escape');
    }
    assert.deepEqual(receipts, []);
    let release;
    delayDetails = new Promise(resolve => { release = resolve; });
    await Promise.all([page.waitForRequest('**/api/feedback/unread'),home.click()]);
    await toggle.click();
    release();
    delayDetails = null;
    await page.waitForTimeout(450);
    assert.ok(await message.isHidden());
    assert.deepEqual(receipts, [], '关闭后到达的正文不能标记已读');

    // 在旧的轮询尚未返回时查看回复。回执后晚到的摘要不能重新点亮提醒。
    delayPoll = new Promise(resolve => { release = resolve; });
    const oldRequest = page.waitForRequest(req => req.headers()['x-feedback-summary'] === '1');
    const pending = poll();
    await oldRequest;
    await toggle.click();
    await message.getByText(answer.content).waitFor();
    await page.locator('#feedback-inbox-next').waitFor();
    await shot('inbox');
    await checkThemes('#feedback-inbox');
    release();
    delayPoll = null;
    await pending;
    assert.deepEqual(receipts,[51]);
    assert.match(await menu.getAttribute('aria-label'), /反馈有 1 条新回复/);
    await page.locator('#reply-toggle-28').click();
    await page.locator('#reply-input-28').fill('要保留的输入');
    await page.locator('#feedback-inbox-conversation').click();
    await page.locator('[data-feedback-id="1"]').waitFor();
    assert.equal(await page.evaluate(() => document.activeElement.dataset.feedbackId),'1');
    const box = await page.locator('[data-feedback-id="1"]').boundingBox();
    const header = await page.locator('.header').boundingBox();
    assert.ok(box.y >= (header?.height || 0) - 1 && box.y < 760, '定位到的原帖应在页头和底栏之间');
    assert.equal(await page.locator('#reply-input-28').inputValue(),'要保留的输入');
    await page.getByText('加载更多我的反馈').click();
    await page.waitForFunction(()=>!document.querySelector('[data-scope="mine"]'));
    assert.equal(await page.locator('#reply-toggle-1').count(),1);
    failRead = true;
    await toggle.click();
    await inbox.getByText(other.content).waitFor();
    await page.locator('#feedback-inbox-retry').waitFor();
    assert.equal(rows.size,1);
    failRead = false;
    news = 1;
    await poll();
    await page.locator('#feedback-inbox-retry').click();
    await page.locator('#feedback-inbox-title').getByText(/已读/).waitFor();
    assert.deepEqual(receipts,[51,50,50]);
    assert.equal(await page.locator('#mobile-feedback-count').innerText(), '我的反馈');
    assert.match(await menu.getAttribute('aria-label'),/未读公告/);
    assert.doesNotMatch(await menu.getAttribute('aria-label'),/新回复/);
    if (chat) assert.match(await menu.getAttribute('aria-label'),/聊天室有新消息/);
    await toggle.click();
    assert.ok(await inbox.isHidden());

    if (width >= 1100) {
        // 首屏和新回复互不等待。收起后，迟到的首屏不得把用户拉回旧帖。
        add(recent, reply(53,'另一条回复'));
        add(old, reply(54,'第一条回复'));
        await poll();
        delayList = new Promise(resolve => { release = resolve; });
        await page.evaluate(() => openHomeShortcut('feedback'));
        await message.getByText('第一条回复').waitFor();
        await page.locator('#feedback-inbox-next').waitFor();
        await page.locator('#feedback-inbox-conversation').click();
        await toggle.click();
        await toggle.click();
        await inbox.getByText('另一条回复').waitFor();
        release();
        delayList = null;
        await page.locator('#reply-toggle-28').waitFor();
        assert.ok(await message.isVisible());
        assert.equal(await page.locator('#reply-toggle-1').count(),0);
        await page.locator('#feedback-inbox-title').getByText(/已读/).waitFor();
        await toggle.click();

        // 原生模态框覆盖页面时不确认正文，关闭并看到内容后再确认。
        add(old, reply(55,'弹窗下面的回复'));
        await poll();
        delayDetails = new Promise(resolve => { release = resolve; });
        await toggle.click();
        await page.locator('.appearance-trigger-header').click();
        await page.locator('#appearance-dialog[open]').waitFor();
        release();
        delayDetails = null;
        await message.getByText('弹窗下面的回复').waitFor();
        await page.waitForTimeout(450);
        assert.ok(rows.has(55));
        await page.keyboard.press('Escape');
        await page.locator('#feedback-inbox-title').getByText(/已读/).waitFor();
        await toggle.click();

        // 已读回包乱序，后到的回包不能恢复旧数量。
        add(old, reply(56,'回执乙'));
        add(recent, reply(57,'回执甲'));
        await poll();
        delayRead = new Promise(resolve => { release = resolve; });
        await Promise.all([page.waitForRequest('**/api/feedback/28/read'),toggle.click()]);
        await toggle.click();
        delayRead = null;
        await toggle.click();
        await message.getByText('回执乙').waitFor();
        await page.locator('#feedback-inbox-title').getByText(/已读/).waitFor();
        await Promise.all([page.waitForResponse('**/api/chat/unread'), Promise.resolve().then(release)]);
        await page.waitForFunction(() => !document.querySelector('#mobile-nav-more').getAttribute('aria-label').includes('新回复'));
        assert.equal(rows.size,0);
        await toggle.click();
    }
    const previousReceipts = [...receipts];
    add(old,reply(52,'<img src=x>\n一条新回复'));
    await poll();
    await toggle.click();
    await inbox.getByText(/<img src=x>/).waitFor();
    assert.equal(await inbox.locator('img').count(),0);
    if (width === 390) {
        await page.evaluate(() => URP.store.setState({currentUsername:'changed'}));
    } else {
        overrideSummary = width === 820 ? {success:false,code:'AUTH_EXPIRED'} : {...badge(),account:'changed'};
        await poll();
        assert.ok(await page.locator('#feedback-form').isHidden());
        assert.equal(await page.locator('.feedback-card').count(),0);
    }
    assert.ok(await inbox.isHidden());
    assert.equal(await page.locator('#feedback-inbox-text').textContent(),'');
    assert.doesNotMatch(await menu.getAttribute('aria-label'),/反馈/);
    await page.waitForTimeout(400);
    assert.deepEqual(receipts,previousReceipts);
    assert.deepEqual(errors,[]);
    await page.close();
}

(async () => {
    const engine = process.env.BROWSER || 'chromium';
    const browser = await playwright[engine].launch({headless:true,
        executablePath:engine === 'webkit' ? process.env.WEBKIT_EXECUTABLE : undefined});
    try {
        for (const [width, chat] of [[390,false],[1360,true],[820,false]]) await check(browser, width, chat);
        console.log(engine, '首页与导航提醒、隐私、旧帖、逐条确认、跨账号和迟到回包通过');
    } finally { await browser.close(); }
})().catch(error => {console.error(error); process.exitCode=1;});
