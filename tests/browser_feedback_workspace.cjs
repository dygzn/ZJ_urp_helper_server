// 只用本地模板、资源与模拟账号。可用 BROWSER=webkit 复查移动端交互。
const assert = require('node:assert/strict');
const path = require('node:path');
const playwright = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const { renderedIndex } = require('./browser_schedule_actions.cjs');
const root = path.resolve(__dirname, '..');
const created = '2026-12-29T08:25:00';
const shared = {
    id: 9, username: '2026000012', content: '更新课表后能否记住周次？', visibility: 'public',
    create_time: created, reply_count: 1,
    replies: [{id: 11, username: '管理员', content: '已收到建议。', create_time: created}],
};

async function holdRequest(page, pattern, action) {
    let release;
    const result = new Promise(resolve => { release = resolve; });
    await page.route(pattern, async route => route.fulfill({json: await result}), {times: 1});
    await Promise.all([page.waitForRequest(pattern), action()]);
    return data => release({success: true, ...data});
}

async function checkPendingActions(page) {
    const input = page.locator('#new-feedback-content');
    const submit = page.locator('.feedback-submit-btn');
    const count = page.locator('[data-feedback-scope="mine"] .feedback-count');
    const post = id => ({...shared, id, content: '留言' + id, is_own: true, replies: [], reply_count: 0});
    const submitPost = async id => {
        await input.fill(post(id).content);
        return holdRequest(page, '**/api/feedback?preview=1', () => submit.click());
    };
    // 列表重试时，服务器已保存新帖但 POST 回执尚未到达。
    const initial = await holdRequest(page, '**/api/feedback?page_size=20', () => page.evaluate(() => switchPage('feedback')));
    await page.locator('#feedback-list-content .loading').waitFor();
    initial({success: false, message: '读取失败'});
    const retry = page.locator('#feedback-list-content .ui-retry-state button');
    await retry.waitFor();
    const posted = await submitPost(20);
    const refreshed = await holdRequest(page, '**/api/feedback?page_size=20', () => retry.click());
    refreshed({my_feedbacks: [post(20)], public_feedbacks: []});
    await page.locator('#reply-toggle-20').waitFor();
    posted({feedback: post(20)});
    await page.locator('.feedback-submit-btn:enabled').waitFor();
    assert.equal(await input.inputValue(), '');
    assert.equal(await page.locator('#reply-toggle-20').count(), 1);
    assert.equal(await count.textContent(), '1');

    // 翻页与发帖可以按任意顺序返回。两条旧帖和一条新帖各显示一次。
    for (const postFirst of [true, false]) {
        await page.evaluate(row => displayFeedbackList([row], [], {mine: {total: 2, next: 'cursor'}}), post(20));
        const more = await holdRequest(page, '**/api/feedback?*scope=mine*', () => page.locator('.feedback-more').click());
        const created = await submitPost(21);
        const finishPost = async () => {
            created({feedback: post(21)});
            await page.locator('#reply-toggle-21').waitFor();
        };
        if (postFirst) await finishPost();
        more({my_feedbacks: [post(19)], pages: {mine: {total: postFirst ? 2 : 3, next: null}}});
        await page.locator('#reply-toggle-19').waitFor();
        if (!postFirst) await finishPost();
        assert.equal(await count.textContent(), '3');
        assert.equal(await page.locator('.feedback-card').count(), 3);
    }
    await page.locator('#reply-toggle-20').click();
    await page.locator('#reply-input-20').fill('失败后保留这段草稿');
    const reply = await holdRequest(page, '**/api/feedback/20/reply?preview=1', () => page.locator('#reply-box-20 button').click());
    const filter = page.locator('[data-feedback-scope="public"]');
    await filter.click();
    reply({success: false, message: '回复未发送'});
    await page.locator('#ui-toast-region .ui-toast-error').waitFor();
    assert.equal(await filter.evaluate(el => el === document.activeElement), true);
    await page.locator('[data-feedback-scope="mine"]').click();
    assert.equal(await page.locator('#reply-input-20').inputValue(), '失败后保留这段草稿');
    assert.match(await page.locator('#reply-status-20').innerText(), /回复未发送/);
}

async function check(browser) {
    const page = await browser.newPage({
        viewport: {width: 390, height: 844}, locale: 'zh-CN', reducedMotion: 'reduce', serviceWorkers: 'block',
    });
    page.setDefaultTimeout(5000);
    const errors = [], writes = [];
    let reads = 0, release;
    const wait = new Promise(resolve => { release = resolve; });
    page.on('pageerror', error => errors.push(error.message));
    await page.route('**/*', async route => {
        const request = route.request();
        const {origin, pathname, searchParams} = new URL(request.url());
        if (origin !== 'http://urp.test') return route.abort();
        if (pathname === '/') return route.fulfill({contentType: 'text/html', body: renderedIndex});
        if (pathname.startsWith('/static/')) return route.fulfill({path: path.join(root, pathname)});
        const respond = data => route.fulfill({json: {success: true, ...data}});
        if (!pathname.startsWith('/api/feedback')) {
            return respond({bound: true, username: 'student', account: 'student', announcements: [], event: null, data: []});
        }
        if (request.method() === 'GET') {
            if (++reads === 1) return respond({success: false, message: '暂时无法读取反馈'});
            return respond({my_feedbacks: [], public_feedbacks: [shared]});
        }
        assert.equal(searchParams.get('preview'), '1');
        const body = request.postDataJSON();
        writes.push({pathname, body});
        if (pathname.endsWith('/reply')) {
            if (writes.length === 1) return respond({success: false, message: '回复未发送'});
            return respond({replies: [...shared.replies, {...body, id: 12, username: 'student', create_time: created}], reply_count: 2});
        }
        if (writes.length === 3) return respond({success: false, message: '请修改内容后重试'});
        await wait;
        return respond({feedback: {...body, id: 10, is_own: true, replies: [], create_time: created}});
    });
    await page.goto('http://urp.test/');
    await page.locator('#page-home').waitFor();
    await page.locator('#mobile-nav-more').click();
    await page.locator('#page-more [data-page="feedback"]').click();
    const input = page.locator('#new-feedback-content');
    const submit = page.locator('.feedback-submit-btn');
    const toggle = page.locator('.feedback-compose-toggle');
    const list = page.locator('#feedback-list-content');
    const filter = value => list.locator(`[data-feedback-scope="${value}"]`);
    const activeId = () => page.evaluate(() => document.activeElement.id);
    await list.getByText('暂时无法读取反馈').waitFor();
    await list.getByRole('button', {name: '重新加载'}).click();
    await list.getByText(shared.content).waitFor();
    assert.equal(await filter('all').getAttribute('aria-pressed'), 'true');
    assert.match(await page.locator('#feedback-audience-hint').innerText(), /学号/);
    assert.ok((await list.locator('.feedback-floor-admin').boundingBox()).y < 780);
    await submit.click();
    assert.equal(await activeId(), 'new-feedback-content');
    assert.equal(await input.getAttribute('aria-invalid'), 'true');
    const draft = '周三的实验课未显示。\n<img src=x>';
    await input.fill(draft);
    assert.equal(await input.getAttribute('aria-invalid'), null);
    await page.locator('[name="feedback-visibility"][value="self"]').check();
    assert.match(await page.locator('#feedback-audience-hint').innerText(), /只有你和管理员/);
    await toggle.click();
    assert.ok(await input.isHidden());
    assert.match(await toggle.innerText(), /继续写反馈/);
    await filter('mine').click();
    await list.getByText('你还没有提交过反馈').waitFor();
    await filter('public').click();
    await page.locator('#reply-toggle-9').click();
    const reply = page.locator('#reply-input-9');
    assert.equal(await activeId(), 'reply-input-9');
    assert.match(await page.locator('#reply-box-9').innerText(), /显示你的学号/);
    await reply.fill('希望保留上次查看的周次。');
    await page.keyboard.press('Escape');
    assert.equal(await activeId(), 'reply-toggle-9');
    assert.ok(await reply.isHidden());
    assert.match(await page.locator('#reply-toggle-9').innerText(), /继续回复/);
    await page.locator('#reply-toggle-9').click();
    await filter('mine').click();
    await filter('public').click();
    assert.equal(await reply.inputValue(), '希望保留上次查看的周次。');
    assert.equal(reads, 2, '筛选不重读列表');
    const send = page.locator('#reply-box-9 button');
    await send.click();
    await list.getByText('回复未发送').waitFor();
    assert.equal(await reply.inputValue(), '希望保留上次查看的周次。');
    await send.click();
    await list.getByText('2 条回复').waitFor();
    assert.equal(await activeId(), 'reply-toggle-9');
    const sentNotice = await page.locator('#ui-toast-region').boundingBox();
    assert.ok(sentNotice.y + sentNotice.height <= (await page.locator('#mobile-bottom-nav').boundingBox()).y);
    await toggle.click();
    assert.equal(await activeId(), 'new-feedback-content');
    assert.equal(await input.inputValue(), draft);
    await submit.click();
    await page.getByText('请修改内容后重试').waitFor();
    assert.equal(await input.inputValue(), draft);
    await Promise.all([page.waitForRequest('**/api/feedback?preview=1'), submit.click()]);
    assert.ok(await submit.isDisabled());
    assert.equal(await input.evaluate(el => el.readOnly), true);
    assert.ok(await page.locator('[name="feedback-visibility"][value="public"]').isDisabled());
    await page.evaluate(() => { void submitNewFeedback(); });
    release();
    await list.getByText('周三的实验课未显示。', {exact: false}).waitFor();
    assert.equal(await list.locator('img').count(), 0);
    assert.deepEqual(writes[3], {pathname: '/api/feedback', body: {content: draft, visibility: 'self'}});
    assert.equal(writes.length, 4);
    assert.equal(reads, 2);
    assert.equal(await filter('mine').getAttribute('aria-pressed'), 'true');
    assert.equal(await filter('mine').locator('.feedback-count').textContent(), '1');
    assert.equal(await input.inputValue(), '');
    await page.locator('#reply-toggle-10').click();
    assert.match(await page.locator('#reply-box-10').innerText(), /只有你和管理员/);
    await filter('all').click();
    await checkPendingActions(page);

    // 不同外观保持原文、布局和触控目标。使用超长不换行账号和正文验证最窄宽度。
    await page.evaluate(post => displayFeedbackList([], [{...post, username: 'A'.repeat(80),
        content: 'X'.repeat(180), replies: [{...post.replies[0], content: 'Y'.repeat(180)}]}]), shared);
    for (const width of [320, 768, 820, 1024, 1440]) {
        await page.setViewportSize({width, height: 850});
        for (const theme of ['workspace', 'classic', 'glass', 'paper', 'garden', 'clay']) {
            for (const mode of ['light', 'dark']) {
                const problems = await page.evaluate(({theme, mode}) => {
                    const html = document.documentElement;
                    html.dataset.uiTemplate = theme;
                    html.dataset.colorScheme = mode;
                    const failures = [];
                    if (html.scrollWidth > innerWidth + 1) failures.push('页面溢出');
                    for (const node of document.querySelectorAll('.feedback-workspace :is(button, .feedback-option, .feedback-floor-content)')) {
                        if (!node.getClientRects().length) continue;
                        if (node.scrollWidth > node.clientWidth + 1) failures.push(node.className + ' 溢出');
                        if (!node.matches('.feedback-floor-content') && node.getBoundingClientRect().height < 44) failures.push(node.className + ' 触控高度');
                    }
                    const form = document.querySelector('#feedback-form').getBoundingClientRect();
                    const list = document.querySelector('#feedback-list-content').getBoundingClientRect();
                    if (innerWidth > 900 ? list.left <= form.right : list.top < form.bottom) failures.push('表单与列表布局');
                    return failures;
                }, {theme, mode});
                assert.deepEqual(problems, [], [width, theme, mode, ...problems].join(' / '));
            }
        }
    }
    // 已访问过反馈页后切回访客，旧内容和表单都不能穿过登录提示。
    await page.evaluate(() => { URP.store.setState({isGuestMode: true}); switchPage('feedback'); });
    await page.locator('#page-feedback [data-page-access-gate] button').waitFor();
    assert.ok(await input.isHidden());
    assert.ok(await list.isHidden());
    assert.deepEqual(errors, []);
    await page.close();
}

(async () => {
    const engine = process.env.BROWSER || 'chromium';
    const browser = await playwright[engine].launch({
        headless: true,
        executablePath: engine === 'webkit' ? process.env.WEBKIT_EXECUTABLE : undefined,
    });
    try {
        await check(browser);
        console.log(engine, '反馈表单、可见范围、筛选草稿、失败重试、防重、键盘焦点和 50 组布局通过');
    } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
