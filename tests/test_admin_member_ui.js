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
