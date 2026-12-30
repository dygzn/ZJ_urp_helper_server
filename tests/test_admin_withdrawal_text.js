const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const payload = '<img src=x onerror="globalThis.injected=true"> & "收款"';
const escaped = '&lt;img src=x onerror="globalThis.injected=true"&gt; &amp; "收款"';
const withdrawal = { id: 7, username: payload, real_name: payload, alipay_account: payload,
    amount: '2.98', earned: '8.00', withdrawn: '3.00', available_after: '2.02', status: 'pending',
    create_time: '2026-10-18T01:00:00', review_time: null };
function adminPage(response) {
    const nodes = new Map();
    const requests = [], toasts = [], prompts = [];
    function field(id) {
        if (!nodes.has(id)) nodes.set(id, {
            value: id === 'withdrawal-filter' ? 'all' : '', innerHTML: '', textContent: '',
            classList: { add() {}, remove() {} }, querySelectorAll: () => [],
            replaceChildren() { this.innerHTML = ''; },
            setAttribute(name, value) { this[name] = value; },
            focus() { context.document.activeElement = this; }, closest() { return null; },
        });
        return nodes.get(id);
    }
    const context = vm.createContext({ window: {}, console, URLSearchParams, AbortController, AbortSignal,
        document: { addEventListener() {}, getElementById: field,
            // Native text-node serialization only; real browser coverage accompanies this adapter.
            createElement() { return { textContent: '', get innerHTML() {
                return String(this.textContent ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
            } }; },
        },
        fetch: async (path, options) => {
            const url = new URL(path, 'https://admin.test');
            const request = { path: url.pathname, query: Object.fromEntries(url.searchParams), options };
            requests.push(request);
            const result = typeof response === 'function' ? await response(request) : response;
            if (result instanceof Error) throw result;
            const status = result.httpStatus || 200;
            return { ok: status === 200, status, json: async () => result };
        },
        confirm(message) { prompts.push(message); return true; },
    });
    vm.runInContext(fs.readFileSync(path.join(__dirname, '../static/js/admin.js'), 'utf8'), context);
    vm.runInContext("adminView = 'withdrawals'; adminSession = { headers: { 'X-Admin-Key': 'offline' } }", context);
    context.showAdminToast = message => toasts.push(message);
    return { context, node: field('withdrawals-list'), field: name => field('withdrawal-' + name),
        requests, toasts, prompts };
}
test('后台提现申请将用户姓名、收款账号和学号作为文本展示', async () => {
    const { context, node } = adminPage({ success: true, data: [withdrawal] });
    await context.loadAdminWithdrawals();
    assert.doesNotMatch(node.innerHTML, /<img\b/);
    assert.equal(node.innerHTML.split(escaped).length - 1, 3);
    assert.match(node.innerHTML, /¥2\.98/);
    assert.match(node.innerHTML, /¥8\.00/);
    assert.match(node.innerHTML, /当前可提现 ¥2\.02/);
    assert.match(node.innerHTML, /onclick="approveWithdrawal\(7\)"/);
    assert.match(node.innerHTML, /onclick="rejectWithdrawal\(7\)"/);
});
test('未知提现状态和返回时间也不能插入页面标记', async () => {
    const { context, node } = adminPage({ success: true, data: [{ ...withdrawal,
        username: 'offline-student', real_name: '离线姓名', alipay_account: 'offline-account',
        status: payload, create_time: '<img src=x>', review_time: '<svg onload=x>' }] });
    await context.loadAdminWithdrawals();
    assert.doesNotMatch(node.innerHTML, /<img\b|<svg\b/);
    assert.ok(node.innerHTML.includes(escaped));
    assert.match(node.innerHTML, /&lt;img src=x&gt;/);
    assert.match(node.innerHTML, /&lt;svg onload=x&gt;/);
    assert.doesNotMatch(node.innerHTML, /approveWithdrawal\(/);
});
for (const [name, response] of [['接口错误', { success: false, message: payload }], ['请求异常', new Error(payload)]]) {
    test(`后台提现${name}显示纯文本`, async () => {
        const { context, node, field } = adminPage(response);
        await context.loadAdminWithdrawals();
        assert.doesNotMatch(node.innerHTML, /<img\b/);
        assert.equal(field('summary').textContent, payload);
        assert.equal(field('retry').hidden, false);
    });
}

const cursor1 = 'opening/+?=',
    cursor2 = 'cont&inue/+?=';
const rows = Array.from({ length: 21 }, (_, i) => ({
    ...withdrawal, id: i + 1, username: 'student-' + (i + 1), real_name: '离线姓名', alipay_account: 'offline',
}));
function page(data, cursor = cursor1, next = null, total = data.length) {
    return { success: true, page_size: 20, data, cursor, next, total };
}
const first = page(rows.slice(0, 20), cursor1, cursor2, 21);
const last = page(rows.slice(20), cursor2, null, 21);

test('后台提现按状态和游标翻页，回到第一页保留本轮入口，手动刷新开启新一轮', async () => {
    const { context, node, field, requests } = adminPage(({ query }) => query.cursor === cursor2 ? last : first);
    field('filter').value = 'pending';
    await context.loadAdminWithdrawals();
    assert.equal(field('summary').textContent, '共 21 笔申请 · 第 1 页');
    assert.equal(field('prev').disabled, true);
    assert.equal(field('next').disabled, false);
    assert.equal(node.innerHTML.match(/class="withdraw-payee"/g).length, 20);
    await context.changeWithdrawalPage(-1);
    const loading = context.changeWithdrawalPage(1);
    assert.equal(field('next').disabled, true);
    assert.equal(context.document.activeElement, field('summary'));
    context.changeWithdrawalPage(1);
    await loading;
    assert.equal(field('prev').disabled, false);
    assert.equal(field('next').disabled, true);
    assert.match(node.innerHTML, /student-21/);
    assert.doesNotMatch(node.innerHTML, /student-20/);
    assert.equal(field('page').textContent, '第 2 页');
    await context.changeWithdrawalPage(1);
    await context.changeWithdrawalPage(-1);
    await context.changeWithdrawalPage(1);
    await context.refreshAdminView();
    assert.equal(field('page').textContent, '第 1 页');
    assert.deepEqual(requests.map(r => r.query.cursor), [undefined, cursor2, cursor1, cursor2, undefined]);
    for (const { path, query, options } of requests) {
        assert.equal(path, '/api/admin/withdrawals');
        assert.equal(query.status, 'pending');
        assert.equal(query.page_size, '20');
        assert.equal(options.headers['X-Admin-Key'], 'offline');
        assert.equal(options.cache, 'no-store');
    }
});

test('切换筛选取消旧请求，迟到的响应不能覆盖新页面或污染下一次进入', async () => {
    const stale = Promise.withResolvers(), leave = Promise.withResolvers();
    const { context, field, node, requests } = adminPage(({ query }) => {
        if (query.status === 'approved') return page([{ ...rows[0], status: 'approved' }]);
        if (query.status === 'rejected') return leave.promise;
        return query.cursor ? stale.promise : first;
    });
    await context.loadAdminWithdrawals();
    const older = context.changeWithdrawalPage(1);
    field('filter').value = 'approved';
    await context.loadAdminWithdrawals();
    assert.equal(requests[1].options.signal.aborted, true);
    assert.deepEqual(requests[2].query, { status: 'approved', page_size: '20' });
    stale.resolve(last);
    await older;
    assert.match(node.innerHTML, /已通过/);
    assert.doesNotMatch(node.innerHTML, /student-21/);
    assert.equal(field('page').textContent, '第 1 页');
    assert.equal(field('pages').hidden, true);
    field('filter').value = 'rejected';
    const abandoned = context.loadAdminWithdrawals();
    context.leaveWithdrawals();
    leave.resolve(new Error('迟到的错误'));
    await abandoned;
    assert.equal(requests.at(-1).options.signal.aborted, true);
    assert.equal(node.innerHTML, '');
    assert.equal(field('summary').textContent, '');
    assert.equal(field('retry').hidden, true);
});

test('翻页失败保留当前记录与页码，重试成功后才更新游标栈', async () => {
    let offline = true;
    const { context, node, field, requests } = adminPage(({ query }) => !query.cursor ? first
        : offline ? { success: false, message: payload, httpStatus: 503 } : last);
    await context.loadAdminWithdrawals();
    await context.changeWithdrawalPage(1);
    assert.match(node.innerHTML, /student-20/);
    assert.ok(field('summary').textContent.includes(payload));
    assert.equal(field('retry').hidden, false);
    assert.equal(field('prev').disabled, true);
    offline = false;
    await vm.runInContext('loadAdminWithdrawals(withdrawalRetry, true)', context);
    assert.equal(field('retry').hidden, true);
    assert.equal(field('page').textContent, '第 2 页');
    assert.deepEqual(requests.map(r => r.query.cursor), [undefined, cursor2, cursor2]);
});

test('旧游标失效时在同一筛选下回到最新第一页，保留新游标并提示', async () => {
    const failed = { httpStatus: 400, success: false, message: '游标已失效' };
    const results = [first, failed, page(rows.slice(1), 'new-round')];
    const { context, node, field, requests } = adminPage(() => results.shift());
    field('filter').value = 'pending';
    await context.loadAdminWithdrawals();
    await context.changeWithdrawalPage(1);
    assert.deepEqual(requests.map(r => r.query.cursor), [undefined, cursor2, undefined]);
    assert.ok(requests.every(r => r.query.status === 'pending'));
    assert.match(field('summary').textContent, /列表已变化，已返回第一页。共 20 笔申请 · 第 1 页/);
    assert.equal(field('pages').hidden, true);
    assert.equal(field('retry').hidden, true);
    assert.match(node.innerHTML, /student-21/);
    assert.doesNotMatch(node.innerHTML, /student-1</);
});

test('首屏也报 400 时不循环重试，手动重试不再带失效的游标', async () => {
    const failed = { httpStatus: 400, success: false, message: '请求无效' };
    const results = [first, failed, failed, page([])];
    const { context, field, requests } = adminPage(() => results.shift());
    await context.loadAdminWithdrawals();
    await context.changeWithdrawalPage(1);
    assert.equal(field('retry').hidden, false);
    assert.equal(requests.length, 3);
    assert.match(field('summary').textContent, /请求无效/);
    await vm.runInContext('loadAdminWithdrawals(withdrawalRetry, true)', context);
    assert.deepEqual(requests.map(r => r.query.cursor), [undefined, cursor2, undefined, undefined]);
    assert.equal(field('summary').textContent, '共 0 笔申请 · 第 1 页');
});

for (const [action, result] of [['approve', { success: true }], ['reject', { httpStatus: 409, success: false, message: '已审核' }]]) {
    test('末页审核 ' + action + ' 防重复，原游标重读，空页退回上一页', async () => {
        const review = Promise.withResolvers();
        let reviewed = false;
        const { context, field, prompts, requests, node } = adminPage(({ options, query }) => {
            if (options.method === 'POST') return review.promise;
            if (!reviewed) return query.cursor === cursor2 ? last : first;
            return query.cursor === cursor2 ? page([], cursor2, null, 20) : page(rows.slice(0, 20));
        });
        field('filter').value = 'pending';
        await context.loadAdminWithdrawals();
        await context.changeWithdrawalPage(1);
        await context.approveWithdrawal(1);
        const processing = context[action + 'Withdrawal'](21);
        await context.approveWithdrawal(21);
        await context.rejectWithdrawal(21);
        assert.equal(prompts.length, 1);
        assert.match(prompts[0], /student-21[\s\S]*离线姓名[\s\S]*offline[\s\S]*¥2\.98/);
        assert.equal(requests.length, 3);
        assert.equal(requests[2].path, '/api/admin/withdrawals/21/' + action);
        reviewed = true;
        review.resolve(result);
        await processing;
        assert.deepEqual(requests.slice(3).map(r => r.query.cursor), [cursor2, cursor1]);
        assert.equal(field('summary').textContent, '共 20 笔申请 · 第 1 页');
        assert.equal(field('pages').hidden, true);
        assert.doesNotMatch(node.innerHTML, /student-21/);
    });
}

test('审核期间转到另一页或退出，不因迟到的 POST 跳回原页或在新会话提示', async () => {
    const other = Promise.withResolvers(), logout = Promise.withResolvers();
    const { context, requests, toasts, field } = adminPage(({ options, query, path }) => {
        if (options.method === 'POST') return path.endsWith('/1/approve') ? other.promise : logout.promise;
        return query.cursor === cursor2 ? last : first;
    });
    await context.loadAdminWithdrawals();
    const processing = context.approveWithdrawal(1);
    await context.changeWithdrawalPage(1);
    other.resolve({ success: true });
    await processing;
    assert.equal(field('page').textContent, '第 2 页');
    assert.deepEqual(requests.filter(r => !r.options.method).map(r => r.query.cursor), [undefined, cursor2, cursor2]);
    const exiting = context.rejectWithdrawal(21);
    vm.runInContext('leaveWithdrawals(); adminSession = null', context);
    logout.resolve({ success: true });
    await exiting;
    assert.equal(requests.length, 5);
    assert.deepEqual(toasts, []);
});

test('多笔审核和翻页交叠，下一页即使没有已审记录也要合并重读总数和余额', async () => {
    const delayed = Promise.withResolvers(), write = Promise.withResolvers();
    let reads = 0;
    const updated = page([{ ...rows[20], available_after: '17.60' }], cursor2, null, 21);
    const { context, field, requests, node } = adminPage(({ options }) => {
        if (options.method === 'POST') return write.promise;
        return [{ ...first, total: 23 }, delayed.promise, updated][reads++];
    });
    field('filter').value = 'pending';
    await context.loadAdminWithdrawals();
    const decisions = [context.approveWithdrawal(1), context.rejectWithdrawal(2)];
    const next = context.changeWithdrawalPage(1);
    write.resolve({ success: true });
    await Promise.all(decisions);
    delayed.resolve({ ...last, total: 23 });
    await next;
    assert.equal(field('summary').textContent, '共 21 笔申请 · 第 2 页');
    assert.match(node.innerHTML, /当前可提现 ¥17\.60/);
    assert.deepEqual(requests.filter(r => !r.options.method).map(r => r.query.cursor), [undefined, cursor2, cursor2]);
});

test('前页审核使待审总数从 21 降到 20 时，旧游标仍能读到的第 21 笔应回归第一页', async () => {
    const delayed = Promise.withResolvers(), write = Promise.withResolvers();
    const results = [first, delayed.promise, { ...last, total: 20 }, page(rows.slice(1))];
    const { context, field, node, requests } = adminPage(({ options }) =>
        options.method === 'POST' ? write.promise : results.shift());
    field('filter').value = 'pending';
    await context.loadAdminWithdrawals();
    const decision = context.approveWithdrawal(1);
    const next = context.changeWithdrawalPage(1);
    write.resolve({ success: true });
    await decision;
    delayed.resolve(last);
    await next;
    assert.equal(field('summary').textContent, '共 20 笔申请 · 第 1 页');
    assert.equal(field('pages').hidden, true);
    assert.equal(node.innerHTML.match(/class="withdraw-payee"/g).length, 20);
    assert.match(node.innerHTML, /student-21/);
    assert.doesNotMatch(node.innerHTML, /student-1</);
    await context.changeWithdrawalPage(-1);
    assert.deepEqual(requests.filter(r => !r.options.method).map(r => r.query.cursor),
        [undefined, cursor2, cursor2, cursor1]);
});

test('切到已通过后再收到审核完成，旧空结果必须重读', async () => {
    const delayed = Promise.withResolvers(), write = Promise.withResolvers();
    const results = [first, delayed.promise, page([{ ...rows[0], status: 'approved' }])];
    const { context, field, requests, node } = adminPage(({ options }) =>
        options.method === 'POST' ? write.promise : results.shift());
    await context.loadAdminWithdrawals();
    const decision = context.approveWithdrawal(1);
    field('filter').value = 'approved';
    const next = context.loadAdminWithdrawals();
    write.resolve({ success: true });
    await decision;
    delayed.resolve(page([]));
    await next;
    assert.match(node.innerHTML, /已通过/);
    assert.equal(field('summary').textContent, '共 1 笔申请 · 第 1 页');
    assert.deepEqual(requests.filter(r => !r.options.method).map(r => r.query.status), ['all', 'approved', 'approved']);
});

test('审核回读失败后旧记录不可重复提交，刷新等待中的迟到审核会拦截旧待审数据', async () => {
    const review = Promise.withResolvers(), stale = Promise.withResolvers();
    let reads = 0;
    const { context, field, requests, node } = adminPage(({ options }) => {
        if (options.method === 'POST') return review.promise;
        return [first, stale.promise, new Error('离线'), page([{ ...rows[0], status: 'approved' }])][reads++];
    });
    await context.loadAdminWithdrawals();
    const processing = context.approveWithdrawal(1);
    const refresh = context.refreshAdminView();
    review.resolve({ success: true });
    await processing;
    stale.resolve(first);
    await refresh;
    assert.equal(field('retry').hidden, false);
    await context.rejectWithdrawal(1);
    assert.equal(requests.filter(r => r.options.method === 'POST').length, 1);
    await context.refreshAdminView();
    assert.match(node.innerHTML, /已通过/);
});

test('兼容未分页服务端，先按状态筛选，再每页显示 20 笔，不发送本地偏移', async () => {
    const { context, node, requests, field } = adminPage({ success: true,
        data: [{ ...rows[0], status: 'approved', id: 30 }, ...rows] });
    field('filter').value = 'pending';
    await context.loadAdminWithdrawals();
    assert.doesNotMatch(node.innerHTML, /已通过|student-21/);
    assert.equal(field('summary').textContent, '共 21 笔申请 · 第 1 页');
    await context.changeWithdrawalPage(1);
    assert.match(node.innerHTML, /student-21/);
    assert.equal(field('next').disabled, true);
    assert.ok(requests.every(r => r.query.cursor === undefined));
});
