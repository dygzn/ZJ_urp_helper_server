const test = require('node:test');
const assert = require('node:assert/strict');
const { File } = require('node:buffer');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '../static/js/admin-webpages.js'), 'utf8');
const categories = [{ value: 'scenery', label: '观景' }, { value: 'game', label: '小游戏' }];
const item = {
    id: 17, title: '<img src=x onerror="alert(1)">', description: '<a>试用</a>', filename: '笔记.htm',
    category: 'game', published: true, revision: 3, updated_at: 1783930012, size_bytes: 122,
};
const response = (data, status = 200, message = '') => ({
    status, ok: status < 400, json: async () => ({ success: status < 400, message, data }),
});

function workspace() {
    const fields = new Map(), requests = [], replies = [];
    let pages;
    class Element {
        listeners = {};
        children = [];
        classList = { toggle() {} };
        value = '';
        textContent = '';
        get firstElementChild() { return this.children[0]; }
        set innerHTML(_) { throw new Error('网页信息不能作为 HTML 写入后台'); }
        setAttribute() {}
        addEventListener(event, action) { this.listeners[event] = action; }
        append(...children) { this.children.push(...children); }
        replaceChildren(...children) { this.children = children; }
        querySelectorAll() { return []; }
        scrollIntoView() {}
        focus() { document.activeElement = this; }
    }
    const refreshButton = new Element();
    const document = {
        createElement: () => new Element(), querySelector: () => refreshButton,
        getElementById(id) {
            if (!fields.has(id)) fields.set(id, new Element());
            return fields.get(id);
        },
    };
    const field = name => document.getElementById('admin-webpage-' + name);
    field('category').append(new Element());
    field('form').reset = () => {
        field('file').files = [];
        field('title').value = field('category').value = field('description').value = '';
    };
    field('form').reset();
    field('modal').querySelectorAll = selector => [
        'submit', 'file', 'title', 'description', ...(selector.includes('select') ? ['category'] : []),
    ].map(field);
    const context = vm.createContext({
        document, AbortController, AbortSignal, FormData, adminView: 'webpages',
        adminFetch(url, options) {
            requests.push({ url, ...options });
            return replies.shift() ?? response({ items: [item], categories });
        },
        adminHandleOverlayClick() {}, adminOpenModal() {},
        adminCloseModal(modal, restore, options) { return pages.clearEditor(options?.force); },
        adminRecordTable(label, className, headings, items, rowFor) { return items.map(rowFor); },
        formatBeijingTimestamp: String,
    });
    pages = vm.runInContext(source + '\nAdminWebpages', context);
    function select(file) {
        field('file').files = [file];
        field('file').listeners.change();
    }
    function rowAction(label) {
        return field('list').children[0][0].at(-1).children
            .find(button => button.textContent === label).listeners.click();
    }
    const submit = () => field('form').listeners.submit({ preventDefault() {} });
    return { pages, field, select, submit, rowAction, requests, replies, document, refreshButton };
}

test('上传只保存草稿，按文件名预填空标题，校验后仅发送一次 multipart', async () => {
    const { pages, field, select, submit, requests, document } = workspace();
    await pages.refresh();
    requests.length = 0;
    field('add').listeners.click();
    for (const file of [new File([], '空.html'), new File(['text'], 'demo.html.exe'),
        new File([new Uint8Array(2 * 1024 * 1024 + 1)], '大文件.htm')]) {
        select(file);
        await submit();
        assert.ok(field('message').textContent);
        assert.equal(requests.length, 0);
    }
    select(new File(['<div>test</div>'], '试用.HTML'));
    assert.equal(field('title').value, '试用');
    assert.equal(field('category').value, '');
    await submit();
    assert.equal(document.activeElement, field('category'));
    assert.match(field('message').textContent, /分类/);
    assert.equal(requests.length, 0);
    field('category').value = 'scenery';
    field('category').listeners.change();
    assert.equal(field('message').textContent, '');
    field('title').value = '  自定义标题  ';
    field('description').value = '  演示  ';
    const file = new File(['<p>文本</p>'], '第二版.htm');
    select(file);
    assert.equal(field('category').value, 'scenery');
    const pending = submit();
    assert.equal(field('submit').disabled, true);
    assert.equal(field('category').disabled, true);
    await submit();
    await pending;
    assert.equal(requests.length, 2);
    const [upload, reload] = requests;
    assert.equal(upload.url, '/api/admin/webpages');
    assert.equal(upload.method, 'POST');
    assert.equal(upload.headers, undefined);
    assert.deepEqual([...upload.body.keys()], ['title', 'category', 'description', 'file']);
    assert.equal(upload.body.get('title'), '自定义标题');
    assert.equal(upload.body.get('category'), 'scenery');
    assert.equal(upload.body.get('description'), '演示');
    assert.equal(upload.body.get('file').name, file.name);
    assert.equal(reload.url, upload.url);
    assert.equal(field('file').files.length, 0);
    assert.equal(field('category').value, '');
    assert.equal(field('category').disabled, false);
});

test('网页信息按文本展示，编辑带版本号，只有选择新文件才提交 file', async () => {
    const { pages, field, rowAction, select, submit, requests } = workspace();
    await pages.refresh();
    const [info, file, status] = field('list').children[0][0];
    assert.deepEqual(info.children.map(el => el.textContent), [item.title, '小游戏', item.description]);
    assert.equal(file.textContent, item.filename);
    assert.equal(status.textContent, '已发布');
    rowAction('编辑');
    assert.equal(field('category').value, 'game');
    field('category').value = 'scenery';
    assert.match(field('note').textContent, /分类.*立即生效/);
    await submit();
    assert.equal(requests[1].url, '/api/admin/webpages/17');
    assert.equal(requests[1].body.get('revision'), '3');
    assert.equal(requests[1].body.get('category'), 'scenery');
    assert.equal(requests[1].body.has('published'), false);
    assert.equal(requests[1].body.has('file'), false);
    rowAction('编辑');
    select(new File(['<div>hi</div>'], 'demo.html'));
    assert.match(field('submit').textContent, /转为草稿/);
    await submit();
    assert.equal(requests[3].body.get('file').name, 'demo.html');
    assert.equal(requests[3].body.get('title'), item.title);
    assert.equal(requests[3].body.get('category'), 'game');
});

test('上传使用接口返回的分类和顺序，报错保留选择，重开不沿用上次分类', async () => {
    const { pages, field, rowAction, submit, replies, requests } = workspace();
    const custom = { value: 'new-category', label: '<b>新类别</b>' };
    replies.push(response({ items: [item], categories: [custom, ...categories] }));
    await pages.refresh();
    const options = field('category').children;
    assert.deepEqual(options.map(option => option.value), ['', custom.value, 'scenery', 'game']);
    assert.equal(options[1].textContent, custom.label);
    rowAction('编辑');
    field('category').value = 'unknown';
    await submit();
    assert.equal(requests.length, 1);
    field('category').value = custom.value;
    replies.push(response(null, 400, '请核对标题。'));
    await submit();
    assert.equal(requests[1].body.get('category'), custom.value);
    assert.equal(field('category').value, custom.value);
    assert.equal(field('category').disabled, false);
    field('category').value = 'game';
    field('category').listeners.change();
    assert.equal(field('message').textContent, '请核对标题。');
    field('cancel').listeners.click();
    field('add').listeners.click();
    assert.equal(field('category').value, '');
});

test('分类缺失或损坏时禁用上传，允许刷新，重读成功后无重复选项', async () => {
    const { pages, field, replies, refreshButton } = workspace();
    await pages.refresh();
    for (const invalid of [undefined, [], [{value: '', label: '无效'}], [null]]) {
        replies.push(response({ items: [], categories: invalid }));
        await pages.refresh();
        assert.match(field('status').textContent, /分类加载失败.*刷新/);
        assert.equal(field('add').disabled, true);
        assert.equal(refreshButton.disabled, false);
        assert.equal(field('category').children.length, 1);
    }
    replies.push(response({ items: [], categories }));
    await pages.refresh();
    assert.equal(field('add').disabled, false);
    assert.equal(field('category').children.length, 3);
});

test('下架和删除按原版本提交，未二次确认不删除，冲突后不会重复提交', async () => {
    const { pages, field, rowAction, submit, requests, replies } = workspace();
    await pages.refresh();
    await rowAction('下架');
    assert.equal(requests[1].url, '/api/admin/webpages/17/visibility');
    assert.deepEqual(JSON.parse(requests[1].body), { published: false, revision: 3 });
    rowAction('删除');
    assert.ok(field('delete-note').textContent.includes(item.title));
    field('cancel').listeners.click();
    assert.equal(requests.length, 3);
    rowAction('删除');
    replies.push(response(null, 409, '已有新版本，请刷新列表。'));
    await submit();
    assert.equal(requests[3].method, 'DELETE');
    assert.deepEqual(JSON.parse(requests[3].body), { revision: 3 });
    assert.match(field('message').textContent, /新版本/);
    assert.equal(field('reload').hidden, false);
    await submit();
    assert.equal(requests.length, 4);
});

test('切页时取消未完成的读写并清空表单，迟到的响应不能重画列表', async () => {
    const { pages, field, submit, rowAction, requests, replies } = workspace();
    let resolve;
    replies.push(new Promise(done => { resolve = done; }));
    const first = pages.refresh();
    pages.unmount();
    assert.ok(requests[0].signal.aborted);
    resolve(response({ items: [item] }));
    await first;
    assert.equal(field('list').children.length, 0);
    await pages.refresh();
    rowAction('编辑');
    replies.push(new Promise(done => { resolve = done; }));
    const saving = submit();
    assert.equal(pages.clearEditor(false), false);
    pages.unmount();
    assert.ok(requests[2].signal.aborted);
    assert.equal(field('title').value, '');
    resolve(response(item));
    await saving;
    assert.equal(requests.length, 3);
    assert.equal(field('status').textContent, '');
});
