const test = require('node:test');
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const vm = require('node:vm');
const { readAppSource } = require('./helpers/app-source');

function setup(loadStudyWeek) {
    function box() {
        const names = new Set();
        return {
            innerHTML: '',
            querySelector() { return {}; },
            setAttribute() {}, removeAttribute() {},
            insertAdjacentHTML(where, html) { assert.equal(where, 'beforeend'); this.innerHTML += html; },
            classList: {
                add: name => names.add(name),
                contains: name => names.has(name),
                toggle(name, on) { if (on) names.add(name); else names.delete(name); },
            },
        };
    }
    const days = box(), grid = box(), outside = box(), column = box(), body = box();
    const panel = {
        dataset: {week: '1', schedulePanel: 'current'},
        querySelectorAll: () => [],
        querySelector(selector) {
            if (selector.startsWith('[data-schedule-column-day=')) return column;
            return {'.schedule-grid': grid, '.schedule-days': days, '.schedule-header': box(),
                '.schedule-unplaced-exams': outside}[selector];
        },
    };
    body.button = {};
    body.content = {};
    body.querySelector = selector => selector === '.study-detail-content' ? body.content : {};
    body.querySelectorAll = () => [body.button, {}];
    body.setAttribute = () => {};
    const document = {createElement: () => ({addEventListener() {}}), getElementById: id => id === 'course-detail-body' ? body : box()};
    const started = [];
    const context = vm.createContext({
        document, panel, window: {}, console, TextEncoder,
        currentSemesterStartValue: () => '2026-09-07', openUiModal() {},
        registerModalCleanup() {}, focusUiElement() {},
        loadStudyWeek(week, semester, scope) {
            assert.equal(semester, '2026-09-07');
            assert.equal(scope.isActive(), true);
            started.push(week);
            return loadStudyWeek(week);
        },
    });
    for (const file of ['schedule-layout.js', 'calendar-export.js']) {
        vm.runInContext(readFileSync(join(__dirname, '../static/js', file), 'utf8'), context);
    }
    vm.runInContext(readAppSource(['schedule-time', 'schedule-gestures', 'study-detail', 'schedule']), context);
    context.cachedSchedule = {1: [{课程名: '数学', 星期: 1, 节次: 1, 节数: 2}]};
    const draw = async week => {
        context.currentWeek = week;
        panel.dataset.week = String(week);
        context.renderScheduleWeek({[week]: context.cachedSchedule[week]}, panel);
        await new Promise(resolve => setImmediate(resolve));
    };
    return {draw, context, days, grid, outside, column, body, panel, started};
}

test('study segments use actual minutes, retain room transfers and never enter the school cache', async () => {
    const {draw, context, column, days, body, panel, started} = setup(() => [
        {day: 2, start: 500, end: 950, name: '仙林校区 教2 201'},
        {day: 2, start: 950, end: 1065, name: '仙林校区 教2 202'},
    ]);
    await draw(1);
    assert.deepEqual(started, [1]);
    assert.match(days.innerHTML, /数学/);
    assert.equal(context.cachedSchedule[1].length, 1);
    assert.match(column.innerHTML, /grid-row: 1 \/ span 6/);
    assert.match(column.innerHTML, /grid-row: 7 \/ span 2/);
    const courseId = column.innerHTML.match(/data-course-id="([^"]+)"/)[1];
    context.showCourseDetail({dataset: {day: '2', courseId}, closest: () => panel});
    assert.match(body.content.innerHTML, /08:20–15:50.*仙林校区 教2 201/);
    assert.match(body.content.innerHTML, /15:50–17:45.*仙林校区 教2 202/);
    assert.doesNotMatch(body.innerHTML, /第1-6节/);
    assert.equal(body.button.textContent, '调整这次自习');
});

test('off-grid study uses a compact row, weekend evenings reveal the matching column and lesson', async () => {
    const {draw, outside, grid, column} = setup(() => [
        {day: 3, start: 720, end: 800, name: 'A <201>'},
        {day: 6, start: 1140, end: 1240, name: 'B 301'},
    ]);
    await draw(1);
    assert.equal(outside.hidden, false);
    assert.match(outside.innerHTML, /周三 自习.*12:00–13:20.*A &lt;201&gt;/);
    assert.match(column.innerHTML, /grid-row: 9 \/ span 2/);
    assert.equal(grid.classList.contains('has-evening'), true);
    assert.equal(grid.classList.contains('no-weekend'), false);
});

test('late weekly study response cannot replace the newly selected week', async () => {
    let resolve;
    const pending = new Promise(done => { resolve = done; });
    const {draw, column, started} = setup(week => week === 1 ? pending : []);
    await draw(1);
    await draw(2);
    resolve([{day: 3, start: 500, end: 600, name: 'A 201'}]);
    await new Promise(done => setImmediate(done));
    assert.deepEqual(started, [1, 2]);
    assert.equal(column.innerHTML, '');
});

test('study occupying the same grid row as an exam never covers the exam or edits it', async () => {
    const {draw, context, days, column, outside} = setup(() => [
        {day: 4, start: 525, end: 545, name: 'A 201'},
    ]);
    context.cachedScheduleExams = [{week: 1, day: 4, course: '英语', time: '08:20-08:40', location: 'B 203'}];
    await draw(1);
    assert.match(days.innerHTML, /英语考试/);
    assert.equal(column.innerHTML, '');
    assert.match(outside.innerHTML, /08:45–09:05/);
    assert.equal(context.cachedScheduleExams.length, 1);
});

test('only free portions reach cards, overflow, day agenda and other room details', async () => {
    const {draw,context,days,column,outside,body,panel} = setup(() => [
        {day:1,start:599,end:601,name:'冲突教室 A'},
        {day:2,start:515,end:520,name:'冲突教室 B'},
        {day:2,start:520,end:525,name:'空教室 C'},
        {day:3,start:728,end:749,name:'冲突教室 D'},
        {day:4,start:601,end:610,name:'冲突教室 E'},
        {day:5,start:740,end:785,name:'午间教室 F'},
        {day:6,start:750,end:820,name:'讲座教室 G'},
    ]);
    context.cachedSchedule[1].push(
        {课程名:'午间课',星期:5,start_at:'2026-09-11T12:19:00+08:00',end_at:'2026-09-11T12:40:00+08:00'},
        {课程名:'讲座',星期:6,start_at:'2026-09-12T13:35:00+08:00',end_at:'2026-09-12T14:30:00+08:00'},
    );
    context.cachedScheduleExams = [
        {week:1, day:2, course:'英语',time:'08:20—08:40'},
        {week:1, day:3, course:'政治',time:'12：00至12：30'},
        {week:1, day:4, course:'物理',time:'10:00-10:15'},
    ];
    await draw(1);
    assert.match(days.innerHTML,/数学/);
    assert.match(days.innerHTML,/英语考试/);
    assert.match(outside.innerHTML,/午间课/);
    assert.match(outside.innerHTML,/空教室 C/);
    assert.doesNotMatch(column.innerHTML + outside.innerHTML,/冲突教室/);
    const studies = [...context.currentScheduleMap].filter(([,v]) => v.kind === 'study');
    assert.deepEqual(studies.map(([,v]) => [v.location,v.start,v.end]),[
        ['空教室 C',520,525], ['午间教室 F',760,785], ['讲座教室 G',750,815],
    ]);
    context.showCourseDetail({dataset: {day:'2', courseId:studies[0][0]}, closest: () => panel});
    assert.doesNotMatch(body.content.innerHTML,/冲突教室/);
});

test('a replaced exam list invalidates a study response even within one week', async () => {
    let release;
    const pending = new Promise(done => { release = done; });
    const {draw,context,column,outside} = setup(() => pending);
    await draw(1);
    context.cachedScheduleExams = [{week:1,day:2,time:'08:45-10:00',course:'新考试'}];
    release([{day:2,start:500,end:560,name:'旧安排'}]);
    await new Promise(resolve => setImmediate(resolve));
    assert.doesNotMatch(column.innerHTML + outside.innerHTML,/旧安排/);
    assert.ok(![...context.currentScheduleMap.values()].some(c => c.kind === 'study'));
});

test('a study spanning classes and exams keeps the free minutes on each side', async () => {
    const source = {day:1,start:480,end:840,name:'教二 301'};
    const {draw,context,days,column,outside} = setup(() => [source]);
    context.cachedScheduleExams = [
        {week:1,day:1,time:'12:10-12:40',course:'英语'},
        {week:1,day:1,time:'10:15-11:15',course:'物理'},
    ];
    await draw(1);
    const studies = [...context.currentScheduleMap.values()].filter(v => v.kind === 'study');
    assert.deepEqual(studies.map(v => [v.start,v.end]),[[480,500],[675,730],[760,840]]);
    assert.match(days.innerHTML,/数学/);
    assert.match(days.innerHTML,/物理考试/);
    assert.equal(column.innerHTML,''); // 11:15 仍在考试占用的网格行，空余分钟在网格下方展示。
    assert.match(outside.innerHTML,/11:15–12:10/);
    assert.match(outside.innerHTML,/12:40–14:00/);
    for (const study of studies) assert.equal(study.itinerary.length, 1);
    assert.equal(source.start,480);
    assert.equal(source.end,840);
});

test('adjacent independent sessions never join a multi-room itinerary', async () => {
    const morning = {day:2,start:500,end:715}, next = {day:2,start:715,end:780};
    const {draw,context} = setup(() => [
        {...morning,end:600,name:'A101',slot:morning},
        {...morning,start:600,name:'A102',slot:morning},
        {...next,name:'A103',slot:next},
    ]);
    await draw(1);
    const cards = [...context.currentScheduleMap.values()].filter(v => v.kind === 'study');
    assert.deepEqual(cards.map(c => Array.from(c.itinerary, item => item.name)), [
        ['A101','A102'], ['A101','A102'], ['A103'],
    ]);
});
