const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

test('late responses cannot replace member details or edit a renewal', async () => {
    const fields = {
        'grant-username': { value: 'first' },
        'grant-type': { value: 'basic' },
        'grant-days': { value: '28' },
        'members-list': {},
    };
    const pending = [];
    const context = vm.createContext({
        document: {
            addEventListener() {},
            getElementById: id => fields[id],
            createElement: () => ({ get innerHTML() { return this.textContent; } }),
        },
        window: {},
        fetch: () => new Promise(resolve => pending.push(resolve)),
    });
    vm.runInContext(fs.readFileSync(path.join(__dirname, '../static/js/admin.js'), 'utf8'), context);
    const response = username => ({
        json: async () => ({ success: true, data: {
            username, membership: { username, member_type: 'advanced', status: { is_member: true } },
        } }),
    });
    const first = context.loadAdminMembers();
    fields['grant-username'].value = 'second';
    const second = context.loadAdminMembers();
    pending[1](response('second'));
    await second;
    pending[0](response('first'));
    await first;
    assert.match(fields['members-list'].innerHTML, /second/);
    assert.equal(fields['grant-username'].value, 'second');
    assert.equal(fields['grant-days'].value, '28');
    assert.equal(fields['grant-type'].value, 'basic');
});

test('权限加载失败时开关保持禁用，保存成功不会弹出错误', async () => {
    const html = fs.readFileSync(path.join(__dirname, '../templates/admin.html'), 'utf8');
    assert.doesNotMatch(html, /member-page-enabled|显示前端充值页面/);
    const fields = Object.fromEntries(['grades-member-required','grades-member-status',
        'permissions-status'].map(id=>[id,{}]));
    const controls = [fields['grades-member-required']];
    const alerts = [];
    const context = vm.createContext({
        document: {
            addEventListener() {},
            getElementById:id=>fields[id],
            querySelectorAll:()=>controls
        },
        window:{},
        fetch:async()=>({ ok:false,json:async()=>({success:false}) })
    });
    vm.runInContext(fs.readFileSync(path.join(__dirname, '../static/js/admin.js'), 'utf8'), context);
    vm.runInContext("adminView='permissions'",context);
    context.showAdminToast=message=>alerts.push(message);
    await context.loadConfig();
    assert.ok(controls.every(input=>input.disabled));
    assert.match(fields['permissions-status'].textContent,/加载失败/);
    context.fetch=async()=>({ok:true,json:async()=>({success:true,config:{grades_require_member:false}})});
    await context.loadConfig();
    assert.ok(controls.every(input=>!input.disabled));
    assert.equal(controls[0].checked,false);
    controls[0].checked=true;
    await context.handleUpdateGradesMemberRequired();
    assert.deepEqual(alerts,[]);
    assert.match(fields['grades-member-status'].textContent,/需要基础会员/);
});
