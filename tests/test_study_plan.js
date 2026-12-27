const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const {readAppSource} = require('./helpers/app-source');
const first = '2026-09-07';
const slot = {day:2,start:500,end:715,campus:'',building:''};
const key = JSON.stringify(['urp-study-v1','student',first,null]);

function setup(revision=0) {
    const memory = new Map([[key, JSON.stringify([slot])]]);
    const localStorage = {getItem:k=>memory.get(k),removeItem:k=>memory.delete(k)};
    const app = vm.createContext({localStorage,URLSearchParams,getDeviceId:()=> 'device'});
    vm.runInContext(readAppSource(['study-plan']), app);
    app.currentUsername = 'student';
    const writes = [];
    const scope = {fetch: async(url, opts) => {
        if (opts.method === 'PUT') {
            const payload = JSON.parse(opts.body);
            assert.equal(payload.revision,revision);
            writes.push(payload);
            revision++;
        }
        return {ok:true, json:async()=>({success:true,account:'student',data:{revision,first,entries:[]}})};
    }};
    return {app,memory,writes,scope};
}

test('legacy preferences never save automatically on opening a timetable', async () => {
    const {app,memory,writes,scope} = setup();
    await app.loadStudyWeek(1,first,scope);
    assert.equal(writes.length,0);
    assert.equal(memory.size,1);
    assert.equal(app.legacyStudySlots(first).length,1);
    assert.equal(app.legacyStudySlots('2027-03-01').length,0);
    app.currentUsername = 'other';
    assert.equal(app.legacyStudySlots(first).length,0);
});

test('old binding and old semester never overwrite a different plan', async () => {
    const {app,scope,writes} = setup();
    const pending = app.loadStudyWeek(1,first,scope);
    app.currentUsername = 'another';
    await assert.rejects(pending,/账号已切换/);
    app.currentUsername = 'student';
    await app.loadStudyWeek(1,'2027-03-01',scope);
    assert.equal(writes.length,0);
});

test('temporary login uses server and stale saves surface a conflict', async () => {
    const {app,scope,writes} = setup();
    app.temporarySessionExpiresAt = '2026-09-08';
    await app.saveStudyPlan(scope, {first,revision:0}, [slot]);
    assert.equal(writes.length,1);
    const bad = {fetch:async()=>({ok:false,status:409,json:async()=>({success:false,message:'刷新计划'})})};
    await assert.rejects(app.saveStudyPlan(bad, {first,revision:0}, []), {status:409});
});

test('unverified calendars never publish a study card or change saved preferences', async () => {
    const {app,writes} = setup();
    const data = {first,revision:2,week:1,slots:[slot],entries:[{...slot,name:'A201'}]};
    const scope = {fetch:async()=>({ok:true,json:async()=>({success:true,account:'student',data})})};
    for (const key of ['exams_verified','schedule_verified']) {
        data[key] = false;
        await assert.rejects(app.loadStudyWeek(1,first,scope), {code:'STUDY_UNVERIFIED'});
        assert.equal((await app.fetchStudyPlan(scope,first,1)).slots[0],slot);
        data[key] = true;
    }
    assert.equal((await app.loadStudyWeek(1,first,scope))[0].name,'A201');
    data.entries = [];
    data.exams_verified = false;
    await assert.rejects(app.loadStudyWeek(1,first,scope), {code:'STUDY_UNVERIFIED'});
    data.slots = [];
    assert.equal((await app.loadStudyWeek(1,first,scope)).length,0);
    assert.equal(writes.length,0);
});

test('extending a study past another preserves both sides and the original room', () => {
    const {app} = setup();
    const before = {...slot,room:'B201',start:500,end:900};
    const occupied = {...slot,room:'B202',start:620,end:700};
    const result = app.remainingSlots([before],[occupied,{...slot,day:4}]);
    assert.deepEqual(JSON.parse(JSON.stringify(result)), [{...before,end:620},{...before,start:700}]);
    assert.equal(before.end,900);
    assert.equal(occupied.start,620);
});

test('a timetable change targets the visible session and never submits other days', async () => {
    const {app,scope,writes} = setup(3);
    const data = {first, revision:3, week:5, slots:[slot, {...slot, day:3}],
        entries:[{day:2,start:500,end:600,name:'A101'}, {day:2,start:600,end:715,name:'A102'}]};
    const segments = app.studySegments(data);
    assert.equal(segments[0].slot, slot);
    assert.equal(segments[1].slot, slot);
    await app.changeStudySession(scope, data, slot, []);
    assert.deepEqual(writes, [{account:'student', first, week:5, revision:3,
        change:{target:{day:2,start:500,end:715}, replacements:[]}}]);
});
