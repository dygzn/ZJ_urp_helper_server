const { readAppSource } = require('./helpers/app-source');
const { installApi } = require('./helpers/browser-api');
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

test('removed cross-major schedule has no modal, state or callable entry', () => {
    const context = vm.createContext({ document: { addEventListener() {} }, window: {}, console, TextEncoder,
        localStorage: { getItem() { return null; } } });
    vm.runInContext(readAppSource(), context);
    for (const name of ['showOtherMajorModal', 'loadOtherMajorSchedule', 'closeOtherMajorModal', 'backToMySchedule']) {
        assert.equal(vm.runInContext(`typeof ${name}`, context), 'undefined');
    }
    assert.equal(vm.runInContext("'otherMajorScheduleData' in state", context), false);
    assert.doesNotMatch(fs.readFileSync(path.join(__dirname, '../templates/index.html'), 'utf8'), /other-major-modal/);
});

test('mobile schedule keeps the update action in the menu', () => {
    let externalUpdates = 0;
    const controls = { querySelector:()=>null, append(){} };
    const week = { querySelector:()=>controls };
    const toolbar = { prepend(){} };
    const container = { querySelector:s=>s==='.schedule-toolbar'?toolbar:week, prepend(){} };
    const nodes = { 'schedule-mobile-gesture':{append(){}},
        'schedule-mobile-actions':{prepend(){externalUpdates++}}, 'update-schedule-btn':{} };
    const document = { addEventListener(){}, getElementById:id=>nodes[id]||null,
        querySelector:s=>s==='#page-schedule .schedule-container'?container:null };
    const context = vm.createContext({document,window:{},console,TextEncoder,localStorage:{getItem(){return null}}});
    vm.runInContext(readAppSource(),context);
    context.createMobileScheduleLayout()(true);
    assert.equal(externalUpdates,0);
});

test('desktop schedule puts every action including update in the more menu', () => {
    const update={id:'update-schedule-btn'}, add={id:'schedule-add-course'}, moved=[];
    const nav={children:[],querySelectorAll:()=>[]};
    const menu={querySelector:()=>({append:button=>moved.push(button)})};
    const nodes={sidebar:{querySelector:()=>nav},'desktop-navigation':{append(){}},'desktop-nav-more':menu,'schedule-more':menu};
    const document={addEventListener(){},getElementById:id=>nodes[id]||null,
        querySelector:()=>({querySelectorAll:()=>[update,add],insertBefore(){throw Error('unexpected exposed action')}})};
    const context=vm.createContext({document,window:{},console,TextEncoder,localStorage:{getItem(){return null}}});
    vm.runInContext(readAppSource(),context);
    context.createDesktopWorkspaceLayout({listen(){}})(true);
    assert.deepEqual(moved,[update,add]);
});

test('switching to an empty week hides the header message and retains the grid', async () => {
    const message = { style: {} };
    const document = { addEventListener() {}, getElementById: id => id === 'schedule-message' ? message : null };
    const context = vm.createContext({ document, window: {}, console, localStorage: { setItem() {} } });
    installApi(context);
    vm.runInContext(readAppSource(['schedule']), context);
    vm.runInContext(`
        state.cachedSchedule = { 14: [{ 课程名: '高等数学' }], 16: [] };
        state.scheduleExamsStale = true;
        currentSemesterStartValue = () => '2026-09-07';
        updateScheduleDates = () => {};
        displaySchedule = data => { window.renderedWeeks = Object.keys(data); };
    `, context);
    await context.loadSchedule(14);
    assert.match(message.textContent, /考试缓存属于旧学期/);
    assert.equal(message.style.display, 'block');
    for (const week of [15, 16]) {
        await context.loadSchedule(week);
        assert.equal(message.style.display, 'none');
        assert.equal(context.window.renderedWeeks.length, 0);
    }
});
