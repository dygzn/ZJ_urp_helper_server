const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

// 故意不响应 AbortSignal，模拟已收到响应、正在读取正文时切换查询或账号。
function workspace() {
    const fields = new Map(), pending = [];
    function field(id) {
        if (!fields.has(id)) fields.set(id, {
            classList: { add() {}, remove() {} }, value: '', textContent: '', listeners: {},
            querySelectorAll() { return []; }, replaceChildren() { this.textContent = ''; },
            addEventListener(event, callback) { this.listeners[event] = callback; },
        });
        return fields.get(id);
    }
    const context = vm.createContext({
        AbortController, AbortSignal, URLSearchParams, adminView: 'papers',
        adminHandleOverlayClick() {},
        document: { getElementById: field, querySelector: field },
        adminFetch(url, options) {
            return new Promise(resolve => pending.push({
                url, signal: options.signal,
                respond(count) {
                    resolve({ ok: true, json: async () => ({success: true, data: {
                        total: 0, page_size: 12, pending_count: count, reported_count: 0, items: [],
                    }}) });
                },
            }));
        },
    });
    const source = fs.readFileSync(path.resolve(__dirname, '../static/js/admin-papers.js'), 'utf8');
    const papers = vm.runInContext(source + '\nAdminPapers', context);
    return { papers, pending, field: name => field('admin-paper-' + name) };
}

test('新查询到达后，旧响应不会修改总数或空状态', async () => {
    const { papers, pending, field } = workspace();
    const previous = papers.refresh();
    const current = papers.refresh();
    assert.ok(pending[0].signal.aborted);
    pending[1].respond(0);
    await current;
    pending[0].respond(14);
    await previous;
    assert.equal(field('pending').textContent, 0);
    assert.match(field('status').textContent, /暂无待审核/);
});

test('带学号查询后退出栏目，清除搜索条件且旧响应不可写回', async () => {
    const { papers, pending, field } = workspace();
    field('query').value = ' 24000001 & 计算机 ';
    field('search').listeners.submit({ preventDefault() {} });
    const request = pending[0];
    assert.equal(new URL(request.url, 'https://urp.test').searchParams.get('q'), '24000001 & 计算机');
    papers.unmount();
    assert.ok(request.signal.aborted);
    request.respond(19);
    await new Promise(resolve => setImmediate(resolve));
    for (const name of ['pending', 'reported', 'status', 'list']) assert.equal(field(name).textContent, '');
    assert.equal(field('query').value, '');
    const next = papers.refresh();
    const params = new URL(pending[1].url, 'https://urp.test').searchParams;
    assert.equal(params.get('q'), '');
    assert.equal(params.get('status'), 'pending');
    pending[1].respond(0);
    await next;
});
