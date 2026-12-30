const assert = require('node:assert/strict');
const test = require('node:test');
const vm = require('node:vm');
const { readAppSource } = require('./helpers/app-source');
const { installApi } = require('./helpers/browser-api');

const source = readAppSource(['announcements', 'chat']);
const settle = () => new Promise(resolve => setImmediate(resolve));
const chat = '/api/chat/unread';
const news = '/api/announcements';
const summary = { success: true, unread_count: 1, preview: { id: 7, title: '已公布' } };
const combined = { success: true, data: { enabled: true, latest_id: 9, viewer_key: 'a' }, announcement_summary: summary };

async function page({ guest = false, enabled = true, binding } = {}) {
    const requests = [];
    const timers = [];
    const nodes = new Map();
    const node = id => {
        if (!nodes.has(id)) nodes.set(id, {
            id, classList: { toggle() {} }, contains: () => true, querySelector: node,
            setAttribute(name, value) { this[name] = value; },
        });
        return nodes.get(id);
    };
    const document = Object.assign(new EventTarget(), {
        hidden: false,
        getElementById: id => id === 'page-chat' && !enabled ? null : node(id),
        querySelectorAll: () => [node('more-chat-entry')],
    });
    const window = new EventTarget();
    const view = {
        handle: () => combined,
        node, document, window, requests, headers: [],
        async tick() {
            for (const callback of timers) callback();
            await settle();
        },
    };
    const ctx = vm.createContext({
        document, window, getDeviceId: () => 'dev', localStorage: { getItem: key => key === 'device_id' ? 'dev' : null },
        setInterval(fn, ms) { assert.equal(ms, 60_000); timers.push(fn); return fn; },
        clearInterval() {},
        async fetch(url, options) {
            const headers = new Headers(options.headers);
            assert.equal(headers.get('X-Device-ID'), 'dev');
            assert.equal(headers.has('X-Announcement-Summary') && headers.get('X-Announcement-Summary') !== '1', false);
            requests.push([url, headers.has('X-Announcement-Summary')]);
            view.headers.push(headers);
            const { status = 200, ...payload } = await view.handle(url, options);
            return { status, json: async () => payload };
        },
    });
    installApi(ctx);
    vm.runInContext(source, ctx);
    ctx.isGuestMode = guest;
    ctx.currentUsername = guest ? null : 'a';
    ctx.currentPage = 'more';
    ctx.initializeChatIndicators();
    view.initialPoll = ctx.initializeAnnouncements(binding);
    if (!binding) await view.initialPoll;
    assert.equal(timers.length, 1);
    view.ctx = ctx;
    return view;
}

test('startup waits for binding and sends one combined poll even with pageshow and chat state changes', async () => {
    for (const enabled of [true, false]) {
        const binding = Promise.withResolvers();
        const { ctx, window, requests, headers, initialPoll } = await page({guest:true, enabled, binding:binding.promise});
        const show = persisted => window.dispatchEvent(Object.assign(new Event('pageshow'), {persisted}));
        show(false);
        window.dispatchEvent(new Event('online'));
        ctx.currentUsername = 'student';
        ctx.isGuestMode = false;
        ctx.loadAnnouncementIndicator();
        assert.deepEqual(requests, []);
        binding.resolve();
        await initialPoll;
        show(false);
        await settle();
        assert.deepEqual(requests, [[enabled ? chat : news, true]]);
        assert.equal(headers[0].get('X-Feedback-Account'), 'student');
        assert.equal(headers[0].get('X-Feedback-Summary'), '1');
        show(true);
        await settle();
        assert.equal(requests.length, 2);
    }
});

test('unbound and failed binding checks both fall back to one public announcement poll', async () => {
    for (const failed of [false, true]) {
        const binding = Promise.withResolvers();
        const view = await page({guest:true, binding:binding.promise});
        assert.deepEqual(view.requests, []);
        if (failed) binding.reject(new Error('offline'));
        else binding.resolve();
        await view.initialPoll;
        assert.deepEqual(view.requests, [[news, true]]);
        assert.equal(view.headers[0].has('X-Feedback-Summary'), false);
    }
});

test('an account switch polls once with the new identity even when chat is unavailable', async () => {
    for (const enabled of [true, false]) {
        const view = await page({enabled});
        const {ctx, requests, headers, node} = view;
        const reply = (account, count) => ({
            ...combined, feedback_summary: { success:true, account, unread_count:count, latest_reply_id:count },
        });
        view.handle = () => reply('a', 1);
        ctx.academicCacheUsername = 'a';
        await ctx.loadAnnouncementIndicator();
        assert.equal(ctx.getFeedbackBadge().count, 1);
        const before = requests.length;
        view.handle = () => reply('b', 3);
        ctx.currentUsername = 'b';
        ctx.academicCacheGeneration++;
        ctx.academicCacheUsername = 'b';
        assert.equal(ctx.getFeedbackBadge().count, 0);
        await settle();
        assert.deepEqual(requests.slice(before), [[enabled ? chat : news, true]]);
        assert.equal(headers.at(-1).get('X-Feedback-Account'), 'b');
        assert.equal(ctx.getFeedbackBadge().count, 3);
        assert.match(node('mobile-nav-more')['aria-label'], /反馈有 3 条新回复/);
    }
});

test('in-flight replies cannot merge across generations of the same account', async () => {
    const view = await page({enabled:false});
    const {ctx, requests} = view;
    const pending = Promise.withResolvers();
    view.handle = () => pending.promise;
    const old = ctx.loadAnnouncementIndicator();
    const before = requests.length;
    ctx.academicCacheGeneration++;
    const reply = count => ({...combined, feedback_summary:{
        account:'a', success:true, unread_count:count, latest_reply_id:count,
    }});
    view.handle = () => reply(2);
    const fresh = ctx.loadAnnouncementIndicator();
    pending.resolve(reply(7));
    await Promise.all([old, fresh]);
    assert.equal(requests.length, before + 1);
    assert.equal(ctx.getFeedbackBadge().count, 2);
});

test('one visible poll updates both badges, hidden and restored pages resume on demand', async () => {
    const { node, tick, document, window, requests, ctx } = await page();
    assert.deepEqual(requests, [[chat, true]]);
    assert.equal(node('mobile-announcement-preview').textContent, '已公布');
    assert.match(node('mobile-nav-more')['aria-label'], /1 条未读公告，聊天室有新消息/);
    assert.equal(ctx.announcementItems.length, 0);
    document.hidden = true;
    document.dispatchEvent(new Event('visibilitychange'));
    await tick();
    assert.equal(requests.length, 1);
    document.hidden = false;
    document.dispatchEvent(new Event('visibilitychange'));
    window.dispatchEvent(new Event('pageshow'));
    await settle();
    await tick();
    assert.deepEqual(requests.slice(1), [[chat, true], [chat, true]]);
    ctx.currentPage = 'chat';
    await tick();
    assert.deepEqual(requests.at(-1), [news, true]);
    ctx.currentPage = 'more';
    ctx.uiModalState.activeModal = { id: 'announcement-dialog' };
    await tick();
    assert.deepEqual(requests.at(-1), [chat, false]);
});

test('guest, absent chat markup and expired sessions only check announcements', async () => {
    const { ctx, requests, tick } = await page({ guest: true });
    assert.deepEqual(requests, [[news, true]]);
    ctx.currentUsername = 'a';
    ctx.isGuestMode = false;
    await ctx.loadAnnouncementIndicator();
    assert.deepEqual(requests.slice(1), [[chat, true]]);
    ctx.temporarySessionExpiresAt = Date.now() - 1;
    await tick();
    assert.deepEqual(requests.at(-1), [news, true]);
    assert.deepEqual((await page({ enabled: false })).requests, [[news, true]]);
});

test('401 and disabled chat remain local while announcements update independently', async () => {
    const view = await page();
    const { document, node, tick, requests } = view;
    let expirations = 0;
    document.addEventListener('api:auth-expired', () => expirations++);
    view.handle = () => ({ status: 401, success: false, code: 'AUTH_EXPIRED',
        announcement_summary: { ...summary, unread_count: 2 } });
    await tick();
    assert.equal(expirations, 0);
    assert.equal(node('mobile-nav-more')['aria-label'], '更多功能与账号，2 条未读公告');
    view.handle = () => ({ ...combined, announcement_summary: { success: false } });
    await tick();
    assert.match(node('mobile-nav-more')['aria-label'], /2 条未读公告，聊天室有新消息/);
    view.handle = () => ({ status: 403, success: false, code: 'CHAT_DISABLED', announcement_summary: summary });
    await tick();
    assert.equal(node('more-chat-entry').hidden, true);
    assert.equal(node('mobile-nav-more')['aria-label'], '更多功能与账号，1 条未读公告');
    await tick();
    assert.deepEqual(requests.at(-1), [news, true]);
});

test('aborted replies cannot restore an earlier account or replace the next online poll', async () => {
    const view = await page();
    const { ctx, tick, node, window } = view;
    const pending = [];
    view.handle = (_, { signal }) => new Promise(resolve => pending.push({ resolve, signal }));
    await tick();
    ctx.currentUsername = 'b';
    assert.equal(pending[0].signal.aborted, true);
    window.dispatchEvent(new Event('offline'));
    assert.equal(pending[1].signal.aborted, true);
    window.dispatchEvent(new Event('online'));
    pending[2].resolve({ ...combined, data: { viewer_key: 'b', latest_id: 0 },
        announcement_summary: { ...summary, unread_count: 0 } });
    await settle();
    pending[0].resolve(combined);
    pending[1].resolve(combined);
    await settle();
    assert.equal(node('mobile-nav-more')['aria-label'], '更多功能与账号');
    assert.equal(node('mobile-announcement-preview').textContent, '已公布');
});

test('dialog opens the clicked preview, marks only that item, ignores stale read flags', async () => {
    const view = await page();
    const { node, ctx, requests, tick } = view;
    view.handle = url => url === news ? { success: true, announcements: [
        { ...summary.preview, content: '正文', create_time: '2026-11-01' },
        { id: 8, title: '刚发布', content: '新正文', create_time: '2026-11-02' },
    ] } : combined;
    ctx.uiModalState.activeModal = { id: 'announcement-dialog' };
    await ctx.loadAnnouncementsForDialog();
    assert.deepEqual(requests.slice(1), [[news, false], [news + '/7/read', false]]);
    assert.equal(node('announcement-dialog-content').textContent, '正文');
    assert.equal(node('mobile-announcement-preview').textContent, '刚发布');
    ctx.uiModalState.activeModal = null;
    ctx.cancelAnnouncementDialogLoad();
    await tick();
    assert.equal(node('mobile-announcement-preview').textContent, '刚发布');
});

test('old servers and chat transport errors fall back to an independent announcement check', async () => {
    const view = await page();
    const { tick, node, requests } = view;
    view.handle = url => url === chat ? { success: true, data: combined.data }
        : { success: true, announcements: [{ id: 1, title: '旧版' }] };
    await tick();
    assert.deepEqual(requests.slice(1), [[chat, true], [news, true]]);
    assert.equal(node('mobile-announcement-preview').textContent, '旧版');
    view.handle = url => {
        if (url === chat) throw new Error('chat unavailable');
        return { success: true, announcement_summary: summary };
    };
    await tick();
    assert.equal(node('mobile-announcement-preview').textContent, '已公布');
});

test('an acknowledgement after closing the dialog does not hide a new announcement', async () => {
    const view = await page();
    const { ctx, node, tick } = view;
    let markRead;
    view.handle = url => {
        if (url === news) return { success: true, announcements: [summary.preview] };
        if (url.endsWith('/read')) return new Promise(resolve => { markRead = resolve; });
        return { ...combined, announcement_summary: { ...summary, preview: { id: 8, title: '新公告' } } };
    };
    ctx.uiModalState.activeModal = { id: 'announcement-dialog' };
    const opening = ctx.loadAnnouncementsForDialog();
    await settle();
    ctx.uiModalState.activeModal = null;
    ctx.cancelAnnouncementDialogLoad();
    await tick();
    markRead({ success: true });
    await opening;
    assert.equal(node('mobile-announcement-preview').textContent, '新公告');
    assert.equal(node('mobile-announcement-count').textContent, '1 条未读');
});

test('mixed legacy offsets use the same order as full announcements', async () => {
    const view = await page();
    const items = [
        { id: 1, title: '较早', create_time: '2026-01-02T00:30:00+08:00' },
        { id: 2, title: '较晚', create_time: '2026-01-01T17:00:00Z' },
    ];
    view.handle = () => ({ ...combined, announcement_summary: { ...summary, items } });
    await view.tick();
    assert.equal(view.node('mobile-announcement-preview').textContent, '较晚');
});

test('a device change during dialog loading offers retry and never acknowledges the old reply', async () => {
    const view = await page();
    const { ctx, node, requests } = view;
    ctx.uiModalState.activeModal = { id: 'announcement-dialog' };
    view.handle = () => {
        ctx.getDeviceId = () => 'changed';
        return { success: true, announcements: [summary.preview] };
    };
    await ctx.loadAnnouncementsForDialog();
    assert.equal(node('announcement-retry').hidden, false);
    assert.equal(node('announcement-dialog-article').hidden, true);
    assert.deepEqual(requests.slice(1), [[news, false]]);
});
