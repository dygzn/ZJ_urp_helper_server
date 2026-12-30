const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const { installApi } = require('./helpers/browser-api');
const { readAppSource } = require('./helpers/app-source');

const rootDir = path.join(__dirname, '..');

test('ui-ux provides guest access copy for course-selection', () => {
    const uiUx = require(path.join(rootDir, 'static/js/ui-ux.js'));
    const copy = uiUx.getGuestAccessCopy('course-selection');
    assert.match(copy.title, /网上选课/);
    assert.equal(copy.button, '立即登录');
});

test('index.html exposes course-selection and selected/drop views cleanly', () => {
    const html = fs.readFileSync(path.join(rootDir, 'templates/index.html'), 'utf8');
    assert.match(html, /id="page-course-selection"/);
    assert.match(html, /data-page="course-selection" data-desktop-slot="primary"/);
    assert.match(html, /openHomeShortcut\('course-selection'\)/);
    assert.match(html, /css\/course-selection\.css/);
    assert.match(html, /id="cs-view-available"/);
    assert.match(html, /id="cs-view-selected"/);
    assert.match(html, /在线选课与退课/);
});

test('router selects the primary course-selection link and shows the guest lock', () => {
    const nodes = new Map();
    let document;
    function element(id, page) {
        const attributes = new Map(page ? [['data-page', page]] : []);
        const classes = new Set();
        const node = {
            id, textContent: '', innerHTML: '', hidden: false, isConnected: true,
            classList: {
                contains: name => classes.has(name),
                add: name => classes.add(name),
                remove: name => classes.delete(name),
                toggle(name, enabled) { if (enabled) classes.add(name); else classes.delete(name); },
            },
            setAttribute: (name, value) => attributes.set(name, String(value)),
            getAttribute: name => attributes.get(name) ?? null,
            removeAttribute: name => attributes.delete(name),
            querySelector: () => null,
            focus() { document.activeElement = this; },
        };
        return node;
    }

    const pages = ['home', 'schedule', 'grades', 'more', 'evaluation', 'lab', 'course-selection', 'feedback'];
    pages.forEach(p => {
        const el = element(`page-${p}`);
        const gate = element(`gate-${p}`);
        el.querySelector = sel => sel === '[data-page-access-gate]' ? gate : null;
        nodes.set(`page-${p}`, el);
        nodes.set(`gate-${p}`, gate);
    });
    const links = pages.map(p => element(`nav-${p}`, p));
    for (const id of ['page-title', 'sidebar', 'menu-trigger', 'desktop-nav-more', 'mobile-nav-more', 'overlay']) {
        nodes.set(id, element(id));
    }

    document = {
        readyState: 'complete',
        title: '',
        activeElement: null,
        body: element('body'),
        addEventListener() {},
        getElementById: id => nodes.get(id) || null,
        querySelector: () => null,
        querySelectorAll: sel => sel === '.nav-item' ? links
            : sel === '.page' ? pages.map(p => nodes.get(`page-${p}`)) : [],
    };

    const uiUx = require(path.join(rootDir, 'static/js/ui-ux.js'));
    const context = vm.createContext({
        document,
        console,
        TextEncoder,
        URPUI: uiUx,
        escapeHtml: s => String(s || ''),
        window: { matchMedia: query => ({ matches: query.includes('1100') }) },
        localStorage: { getItem: () => null, setItem() {} },
    });
    installApi(context);
    vm.runInContext(readAppSource(), context);
    vm.runInContext('isGuestMode = true;', context);

    context.switchPage('course-selection');
    assert.equal(nodes.get('page-title').textContent, '网上选课');
    assert.equal(document.title, '网上选课 - URP教务助手');
    const selectedLink = links.find(link => link.getAttribute('data-page') === 'course-selection');
    assert.equal(selectedLink.classList.contains('active'), true);
    assert.equal(selectedLink.getAttribute('aria-current'), 'page');
    assert.equal(nodes.get('desktop-nav-more').classList.contains('has-active-child'), false);
    assert.equal(nodes.get('mobile-nav-more').classList.contains('active'), true);
    assert.equal(nodes.get('page-course-selection').classList.contains('is-access-locked'), true);
    assert.equal(nodes.get('gate-course-selection').hidden, false);
    assert.match(nodes.get('gate-course-selection').innerHTML, /网上选课需要登录教务账号/);
});

function selectionPage() {
    const nodes = new Map();
    const calls = [];
    function element() {
        return {
            textContent:'', hidden:false, disabled:false, children:[],
            classList:{ add() {}, toggle() {} }, querySelectorAll() { return []; },
            replaceChildren(...children) { this.children = children; },
            append(...items) { this.children.push(...items); },
            addEventListener() {}, setAttribute() {}, scrollIntoView() {},
        };
    }
    for (const id of ['cs-submit-btn','cs-feedback','cs-view-selected','cs-selected-panel','cs-selected-content']) {
        nodes.set(id, element());
    }
    const context = vm.createContext({
        document:{getElementById:id=>nodes.get(id)||null,createElement:element,addEventListener() {}},
        localStorage:{getItem:()=> 'device'}, console, URLSearchParams,
        getDeviceId:()=> 'device', requestUiConfirmation:async()=>true,
        fetch:async(url,options)=>{
            calls.push({url, options});
            return Response.json(context.reply);
        },
    });
    installApi(context);
    vm.runInContext(readAppSource(['course-selection']), context);
    vm.runInContext(`
        state.currentUsername='student';
        viewState.overview={available:true,submit:{},courses:[{kc_id:'aa'}]};
        viewState.selectedKcIds.add('aa');
    `, context);
    return {context, nodes, calls};
}

test('选课结果不明时禁止新提交，仅核对成功后才恢复', async () => {
    const {context, nodes, calls} = selectionPage();
    context.reply={success:false,needs_verification:true,message:'待核对'};
    await context.submitSelectedCourses();
    assert.equal(nodes.get('cs-submit-btn').disabled,true);
    assert.equal(new Headers(calls[0].options.headers).get('X-Academic-Account'),'student');
    await context.submitSelectedCourses();
    assert.equal(calls.length,1);
    context.reply={success:false,message:'教务不可用'};
    await context.switchCourseSelectionView('selected');
    assert.equal(nodes.get('cs-submit-btn').disabled,true);
    context.reply={success:true,data:{verified:true, sections:[]}};
    await context.loadSelectedCourses();
    assert.equal(nodes.get('cs-submit-btn').disabled,false);
    assert.deepEqual(calls.map(x=>x.url),['/api/course_selection/submit','/api/course_selection/selected','/api/course_selection/selected']);
});

test('退课断连后提示核对，刷新前不能再次退课', async () => {
    const {context, nodes} = selectionPage();
    let calls=0;
    context.fetch=async()=>{ calls++; throw new TypeError('Failed to fetch'); };
    const course={droppable:true, drop_href:'xkAction.do?actionType=10&kcId=AA', course_id:'AA'};
    vm.runInContext("viewState.mode='selected'",context);
    await context.dropSelectedCourse(course);
    await context.dropSelectedCourse(course);
    assert.equal(calls,1);
    assert.match(nodes.get('cs-feedback').children[0].textContent,/核对/);
    assert.equal(nodes.get('cs-feedback').children[1].children[0].textContent,'刷新已选课程');
});

test('提交核对的是选中的筛选结果页，退课携带原始课序号', async () => {
    const {context, calls} = selectionPage();
    context.reply={success:true,data:{available:true,submit:{},courses:[{kc_id:'AA_01'}]}};
    await context.runServerFilter({page:2});
    vm.runInContext("viewState.selectedKcIds.add('AA_01')",context);
    context.reply={success:true,selected_ok:true,messages:['选课成功']};
    await context.submitSelectedCourses();
    const submitted=JSON.parse(calls[1].options.body);
    assert.equal(submitted.page,2);
    assert.deepEqual(submitted.form_values,{});
    context.reply={success:true,dropped_ok:true,messages:['退课成功']};
    await context.dropSelectedCourse({droppable:true,drop_href:'xkAction.do?actionType=10&kcId=AA',course_id:'AA',course_seq:'01'});
    assert.equal(JSON.parse(calls[2].options.body).course_seq,'01');
});

test('服务器内部错误和残缺成功回执都不能直接重交', async () => {
    for (const [data,status] of [[{success:false,message:'内部错误，请稍后重试'},500],[{success:true},200]]) {
        const {context, nodes} = selectionPage();
        let sent=0;
        context.fetch=async()=>{sent++;return Response.json(data,{status});};
        await context.submitSelectedCourses();
        assert.equal(nodes.get('cs-submit-btn').disabled,true);
        assert.match(nodes.get('cs-feedback').children[0].textContent,/核对/);
        await context.submitSelectedCourses();
        assert.equal(sent,1);
    }
});

test('选课写入在等待响应时超时，停止等待且只允许核对', async () => {
    const {context, nodes} = selectionPage();
    let writes=0, signal, budget;
    context.setTimeout=(fn, delay)=>{budget=delay;return setTimeout(fn,1);};
    context.fetch=async(url,options)=>{
        writes++;
        signal=options.signal;
        return new Promise((resolve,reject)=>signal.addEventListener('abort',()=>reject(new DOMException('','AbortError'))));
    };
    await context.submitSelectedCourses();
    assert.equal(budget,30000);
    assert.equal(signal.aborted,true);
    assert.equal(nodes.get('cs-submit-btn').disabled,true);
    assert.match(nodes.get('cs-feedback').children[0].textContent,/核对/);
    await context.submitSelectedCourses();
    assert.equal(writes,1);
});
