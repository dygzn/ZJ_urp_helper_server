const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const { readAppSource } = require('./helpers/app-source');
const calendar = require('../static/js/calendar-export');

const monday = '2026-09-07';
const entries = [
    {week: 2, day: 1, start: 500, end: 950, name: 'A 201'},
    {week: 2, day: 1, start: 950, end: 1065, name: 'A 202'},
];

test('study export preserves exact transfer times and stable IDs without allowing ICS injection', () => {
    const { events, skipped } = calendar.buildStudyCalendarEvents([
        ...entries, null, {...entries[0], day: 8}, {...entries[0], week: 26},
        {...entries[0], name: ''}, {...entries[0], start: 950}, {...entries[0], start: '500'},
    ], monday);
    assert.equal(skipped, 6);
    assert.equal(events.length, 2);
    assert.notEqual(events[0].id, events[1].id);
    const changed = calendar.buildStudyCalendarEvents([
        {...entries[0], name: '教楼,101;\r\nBEGIN:VEVENT'},
    ], monday).events;
    assert.equal(changed[0].id, events[0].id);
    const ics = calendar.serializeCalendar(changed, '自习').replace(/\r\n /g, '');
    assert.equal(ics.split('\r\n').filter(line => line === 'BEGIN:VEVENT').length, 1);
    assert.ok(ics.includes('LOCATION:教楼\\,101\\;\\nBEGIN:VEVENT'));
});

function calendarPage({ hasSchedule = true, hasExam = true, stale = false, examWeek = 3, scheduleExams = [] } = {}) {
    const nodes = {};
    const requests = [];
    const files = [];
    const context = vm.createContext({
        ...calendar, TextEncoder, AbortController, console,
        showUiToast() {}, closeUiModal() {}, openUiModal() {}, getDeviceId: () => 'device',
        PERIOD_TIMES_DEFAULT: [{start: '08:20', end: '09:05'}],
        document: {
            getElementById: id => nodes[id] ||= {}, body: {appendChild() {}},
            createElement: () => ({ click() {}, remove() {} }),
        },
        window: { setTimeout: fn => fn() },
        Blob: class { constructor(parts) { files.push(parts.join('').replace(/\r\n /g, '')); } },
        URL: {createObjectURL() { return 'blob:study'; }, revokeObjectURL() {}},
        fetch: async (path, {headers}) => {
            requests.push([path, headers['X-Include-Study']]);
            const reply = path === '/api/schedule' ? { data: {
                semester_start: monday, cache_stale: stale, study_entries: entries, exams:scheduleExams,
                schedule: hasSchedule ? {1: [{课程名:'数学', 星期:1, 节次:1, 节数:1}]} : {},
            }} : { semester_start: monday, exams: hasExam ?
                [{week: examWeek, day: 1, course: '英语', time: '09:00-10:00', seat: 'A2'}] : [] };
            return { ok:true, json: async () => ({success:true, account:'student', ...reply}) };
        },
    });
    vm.runInContext(readAppSource(['calendar']), context);
    context.currentUsername = 'student';
    return {
        context, requests, nodes, files,
        async download(kind) {
            await context.openCalendarExport(kind);
            nodes['calendar-export-start'].value = monday;
            context.downloadCalendarExport({preventDefault() {}});
            return files.at(-1);
        },
    };
}

test('combined calendar has classes, two study rooms and exams; exam-only never requests or exports study', async () => {
    const page = calendarPage();
    const all = await page.download('all');
    assert.deepEqual(page.requests, [['/api/schedule','1'], ['/api/exams',undefined]]);
    assert.equal((all.match(/BEGIN:VEVENT/g) || []).length, 4);
    assert.match(all, /SUMMARY:数学/);
    assert.match(all, /SUMMARY:英语考试/);
    assert.match(all, /DTSTART:20260914T002000Z\r\nDTEND:20260914T075000Z\r\nSUMMARY:自习\r\nLOCATION:A 201/);
    assert.match(all, /DTSTART:20260914T075000Z\r\nDTEND:20260914T094500Z\r\nSUMMARY:自习\r\nLOCATION:A 202/);
    assert.equal(page.context.cachedSchedule[1].length, 1);
    const exams = await page.download('exams');
    assert.equal(page.requests.length, 3);
    assert.deepEqual(page.requests[2], ['/api/exams',undefined]);
    assert.doesNotMatch(exams, /自习|数学/);
});

test('only confirmed study can be exported when school courses are absent or stale', async () => {
    for (const kind of ['schedule','all']) {
        for (const stale of [false,true]) {
            const page = calendarPage({hasSchedule: stale, hasExam:false, stale});
            const ics = await page.download(kind);
            assert.equal((ics.match(/SUMMARY:自习/g) || []).length, 2);
            assert.doesNotMatch(ics, /数学/);
            assert.match(page.nodes['calendar-export-description'].textContent, /2 段/);
        }
    }
});

test('changing account after opening the modal blocks a stale study export', async () => {
    const page = calendarPage();
    await page.context.openCalendarExport('all');
    page.nodes['calendar-export-start'].value = monday;
    page.context.currentUsername = 'other';
    page.context.downloadCalendarExport({preventDefault() {}});
    assert.equal(page.files.length,0);
    assert.match(page.nodes['calendar-export-error'].textContent,/账号已切换/);
});

test('combined export keeps an updated exam and splits study into distinct dated events', async () => {
    const page = calendarPage({examWeek:2});
    const ics = await page.download('all');
    assert.match(ics, /SUMMARY:数学/);
    assert.match(ics, /SUMMARY:英语考试/);
    assert.equal((ics.match(/SUMMARY:自习/g) || []).length,3);
    assert.match(ics, /DTSTART:20260914T002000Z\r\nDTEND:20260914T010000Z\r\nSUMMARY:自习\r\nLOCATION:A 201/);
    assert.match(ics, /DTSTART:20260914T020000Z\r\nDTEND:20260914T075000Z\r\nSUMMARY:自习\r\nLOCATION:A 201/);
    assert.equal(new Set(ics.match(/^UID:.+$/gm)).size,5);
    assert.match(ics, /LOCATION:A 202/);
});

test('cross-day courses, overlapping exams and short breaks never produce extra study', () => {
    const periods = [{start:'08:20',end:'09:05'},{start:'09:15',end:'10:00'}];
    const busy = [
        {date:'2026-09-14',start:'11:05',end:'11:45'},
        {date:'2026-09-13',endDate:'2026-09-14',start:'23:30',end:'09:10'},
        {date:'2026-09-14',start:'10:00',end:'11:00'},
        {date:'2026-09-14',start:'10:45',end:'11:10'},
    ];
    const slots = [entries[0], {...entries[0],start:550,end:555}];
    const {events} = calendar.buildStudyCalendarEvents(slots, monday, busy, periods);
    assert.deepEqual(events.map(e => [e.start,e.end]),[['09:10','10:00'],['11:45','15:50']]);
    assert.ok(events.every(e => e.description.includes(e.start+'–'+e.end)));
});

test('a schedule-only export uses the embedded exam list without adding exam events', async () => {
    const page = calendarPage({scheduleExams:[{week:2,day:1,course:'数学',time:'09：30至10：00'}]});
    const ics = await page.download('schedule');
    assert.doesNotMatch(ics,/SUMMARY:数学考试/);
    assert.match(ics,/DTEND:20260914T013000Z\r\nSUMMARY:自习/);
    assert.match(ics,/DTSTART:20260914T020000Z\r\nDTEND:20260914T075000Z\r\nSUMMARY:自习/);
    assert.equal(page.requests.length,1);
});
