// 用真实共享 API 客户端和延迟的本地 HTTP 响应验证首屏启动。
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const {installApi} = require('./helpers/browser-api');

function setup({enabled=true, prerendering=false, unavailable=false}={}) {
    const store = new Map([['device_id','a']]);
    const calls = [];
    const context = vm.createContext({
        document:{currentScript:{hasAttribute:name=>enabled && name==='data-check-bind'},
            prerendering,addEventListener() {}},
        localStorage:{ getItem(key) {
            if (unavailable) throw new Error('storage unavailable');
            return store.get(key) || null;
        }},
        fetch(url, options) {
            const work = Promise.withResolvers();
            calls.push({url,options,...work});
            return work.promise;
        },
    });
    const api = installApi(context);
    return {api, store, calls};
}
const reply = (username,extra={}) => Response.json({success:true, bound:true, username, ...extra});

test('只有首页标记的脚本提前检查绑定，不在预渲染或存储不可用时发请求', async () => {
    for (const options of [{enabled:false},{prerendering:true},{unavailable:true}]) {
        const {api,calls} = setup(options);
        assert.equal(calls.length,0);
        assert.equal(await api.takeInitialBinding(),null);
    }
    const index=fs.readFileSync(path.join(__dirname,'../templates/index.html'),'utf8');
    assert.equal(index.match(/static_versioned\('js\/api.js'\)/g)?.length,1);
    assert.ok(index.indexOf('js/api.js')<index.indexOf('js/main.js'));
});

test('首屏共享正在进行或已结束的检查，设备标识一致，结果仅可消费一次', async () => {
    for (const early of [false,true]) {
        const {api,calls} = setup();
        assert.equal(calls.length,1);
        const {url,options,resolve} = calls[0];
        assert.equal(url,'/api/check_bind');
        assert.equal(options.headers.get('X-Device-ID'),'a');
        assert.equal(options.cache,'no-store');
        if (early) {
            resolve(reply('A'));
            await new Promise(done=>setImmediate(done));
        }
        const pending=api.takeInitialBinding();
        if (!early) resolve(reply('A'));
        assert.equal((await pending).username,'A');
        assert.equal(await api.takeInitialBinding(),null);
        assert.equal(calls.length,1);
    }
});

test('模块加载前或会话恢复期间换号、解绑、设备替换都丢弃旧响应', async () => {
    for (const event of ['device_id','urp_chat_session_change','reset']) {
        for (const before of [false,true]) {
            const {api,store,calls}=setup();
            const pending=before ? null : api.takeInitialBinding();
            if (event==='reset') api.resetAuthState();
            else store.set(event,'changed');
            calls[0].resolve(reply('A'));
            assert.equal(await (pending || api.takeInitialBinding()),null);
        }
    }
});

test('已过期临时会话不能从早期响应恢复', async () => {
    const {api,calls}=setup();
    calls[0].resolve(reply('A',{temporary:true,expires_at:1}));
    assert.equal(await api.takeInitialBinding(),null);
});

test('检查失败在启动时交给登录页处理，提前拒绝不会产生额外请求', async () => {
    const {api,calls}=setup();
    calls[0].reject(new TypeError('offline'));
    await new Promise(done=>setImmediate(done));
    await assert.rejects(api.takeInitialBinding(),error=>error.code==='NETWORK_ERROR');
    assert.equal(calls.length,1);
});

test('离页取消仍会中止分配给页面的早期请求', async () => {
    const {api,calls}=setup();
    const controller = new AbortController();
    const pending=api.takeInitialBinding(controller.signal);
    controller.abort();
    await assert.rejects(pending,{name:'AbortError'});
    assert.equal(calls[0].options.signal.aborted,true);
});
