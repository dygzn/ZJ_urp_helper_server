const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');

test('multipart uploads keep device and account headers without overriding the generated boundary', async () => {
    const sent = [];
    const client = vm.createContext({
        Headers, FormData, AbortController, setTimeout, clearTimeout,
        localStorage: { getItem: () => 'test-device' },
        fetch: async (url, options) => {
            sent.push(options);
            return Response.json({success:true});
        },
    });
    vm.runInContext(fs.readFileSync(path.join(__dirname, '../static/js/api.js'), 'utf8'), client);
    client.apiClient.configure({headers:{'Content-Type':'application/json', 'X-Other':'preserved'}});
    const body = new FormData();
    body.append('file', new Blob(['%PDF-1.4']), 'test.pdf');
    await client.apiClient.request('/api/papers', {method:'POST', body, headers:{'X-Paper-Account':'student'}});
    const options = sent[0];
    assert.equal(options.body, body);
    assert.equal(options.headers.get('X-Device-ID'), 'test-device');
    assert.equal(options.headers.get('X-Paper-Account'), 'student');
    assert.equal(options.headers.get('X-Other'), 'preserved');
    assert.equal(options.headers.has('Content-Type'), false);
    const encoded = new Request('https://urp.test/api/papers', options);
    assert.match(encoded.headers.get('Content-Type'), /^multipart\/form-data; boundary=/);
    assert.equal((await encoded.formData()).get('file').name, 'test.pdf');
    await client.apiClient.request('/api/papers/1/withdraw', {method:'POST',body:'{}'});
    assert.equal(sent[1].headers.get('Content-Type'), 'application/json');
});
