import { state } from './store.js';
import { getDeviceId } from './auth.js';

async function sendStudy(scope, url, method, payload, signal) {
    const account = state.currentUsername;
    const device = getDeviceId();
    // 写入时确认按钮暂时锁定。超时或断线后不能假定服务器没有收到请求。
    const timeout = method === 'PUT' ? new AbortController() : null;
    const timer = timeout && scope.setTimeout?.(() => timeout.abort(), 30000);
    let response, result;
    try {
        response = await scope.fetch(url, {
            method, signal:timeout?.signal || signal, cache: 'no-store',
            headers: { 'X-Device-ID': device, ...(payload && { 'Content-Type': 'application/json' }) },
            body: payload ? JSON.stringify(payload) : undefined,
        });
        result = await response.json();
    } catch (error) {
        if (error.name === 'AbortError' && !timeout?.signal.aborted) throw error;
        if (timeout) {
            throw Object.assign(new Error('未收到保存结果，请刷新日程表核对。'), {code:'STUDY_WRITE_UNKNOWN'});
        }
        throw new Error('无法读取自习安排，请检查网络后重试。');
    } finally {
        if (timer != null) scope.clearTimeout(timer);
    }
    if (account !== state.currentUsername || device !== getDeviceId() || (result.success && result.account !== account)) {
        throw new Error('账号已切换，请重新进入。');
    }
    if (!response.ok || !result.success) {
        const error = new Error(result.message || (result.code === 'EXAMS_UNVERIFIED'
            ? '考试安排未能更新，无法保证避开考试。请稍后重试。' : '无法同步自习计划，请重试。'));
        error.code = result.code;
        error.status = response.status;
        throw error;
    }
    return result.data;
}

export const overlap = (a,b) => a.day === b.day && a.start < b.end && b.start < a.end;
// 对原自习只扣去本次选择的分钟，保留未重叠部分及原教室。
export function remainingSlots(original, selected) {
    return selected.reduce((slots, added) => slots.flatMap(slot => {
        if (!overlap(slot, added)) return [slot];
        const parts = [];
        if (slot.start < added.start) parts.push({...slot, end:added.start});
        if (added.end < slot.end) parts.push({...slot, start:added.end});
        return parts;
    }), original);
}

export function requestClassrooms(scope, selection, signal) {
    const params = new URLSearchParams({mode:'once', ...selection});
    return sendStudy(scope, '/api/classrooms?' + params, 'GET', null, signal);
}

export function findStudyRooms(scope, options, signal) {
    return sendStudy(scope, '/api/classrooms/find', 'POST', {...options, account:state.currentUsername}, signal);
}

export function previewStudyPlan(scope, plan, options) {
    const {first, revision, week} = plan;
    return sendStudy(scope, '/api/study-plan/preview', 'POST',
        {...options, first, revision, week, account:state.currentUsername});
}

function writeStudyPlan(scope, plan, changes) {
    const { first, revision, week } = plan;
    return sendStudy(scope, '/api/study-plan', 'PUT', {account:state.currentUsername, first, revision, week, ...changes});
}

// 只合并本次预览。未操作的行沿用原对象，避免课表变化让其他自习也成为待保存的修改。
export function editStudyPreview(plan, target, preview) {
    const keep = item => !overlap(target, item);
    const order = (a, b) => a.day - b.day || a.start - b.start;
    const entries = preview?.entries || [];
    const slots = (preview?.slots || []).filter(slot => entries.some(item => overlap(slot, item)));
    return {...plan,
        slots:[...plan.slots.filter(keep), ...slots].sort(order),
        entries:[...plan.entries.filter(keep), ...entries].sort(order),
        skipped:(plan.skipped || []).filter(keep)};
}

export function saveStudyPlan(scope, plan, slots, replace = false) {
    if (!plan.week) return writeStudyPlan(scope, plan, {slots});
    if (replace || !plan.confirmed) return writeStudyPlan(scope, plan, {slots, replace:true});
    const targets = plan.slots.filter(slot => !slots.includes(slot))
        .map(({day, start, end}) => ({day, start, end}));
    const replacements = slots.filter(slot => !plan.slots.includes(slot));
    return writeStudyPlan(scope, plan, {changes:{targets, replacements}});
}

export function addStudySessions(scope, plan, additions) {
    return writeStudyPlan(scope, plan, {additions});
}

// 单次变更只提交用户核对过的区间，不能用读取时已避开冲突的整周结果覆盖原计划。
export function changeStudySession(scope, plan, target, replacements) {
    const { day, start, end } = target;
    return writeStudyPlan(scope, plan, {change:{target:{day, start, end}, replacements}});
}

export async function fetchStudyPlan(scope, first, week, signal) {
    const params = new URLSearchParams({first, week: String(week)});
    const url = '/api/study-plan?' + params;
    return sendStudy(scope, url, 'GET', null, signal);
}

// 旧版浏览器偏好只允许主动载入预览，读取课表绝不提交计划。
export function legacyStudySlots(first) {
    if (!state.currentUsername || state.temporarySessionExpiresAt) return [];
    const key = JSON.stringify(['urp-study-v1', state.currentUsername, first, null]);
    try {
        const slots = JSON.parse(localStorage.getItem(key));
        return Array.isArray(slots) ? slots : [];
    } catch { return []; }
}

export async function loadStudyWeek(week, first, scope) {
    return studySegments(await fetchStudyPlan(scope, first, week));
}

export function studySegments(data) {
    if ((data.schedule_verified === false || data.exams_verified === false)
            && (data.slots?.length || data.entries?.length)) {
        const source = data.schedule_verified === false
            ? data.exams_verified === false ? '课表和考试' : '课表'
            : '考试';
        const error = new Error('尚未核对' + source + '，已暂时隐藏本周自习。请更新' + source + '。');
        error.code = 'STUDY_UNVERIFIED';
        throw error;
    }
    const slots = data.slots || [];
    return data.entries.map(item => ({
        ...item, revision:data.revision, first:data.first, slots,
        slot:slots.find(s => s.day === item.day && s.start <= item.start && s.end >= item.end),
    }));
}
