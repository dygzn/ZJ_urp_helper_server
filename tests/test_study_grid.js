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
    body.append = button => { body.button = button; };
    const document = {createElement: () => ({addEventListener() {}}), getElementById: id => id === 'course-detail-body' ? body : box()};
    const started = [];
    const context = vm.createContext({
        document, panel, window: {}, console, TextEncoder,
        currentSemesterStartValue: () => '2026-09-07', openUiModal() {},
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
    vm.runInContext(readAppSource(['schedule-time', 'schedule-gestures', 'schedule']), context);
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
    assert.match(body.innerHTML, /08:20–15:50.*仙林校区 教2 201/);
    assert.match(body.innerHTML, /15:50–17:45.*仙林校区 教2 202/);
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
