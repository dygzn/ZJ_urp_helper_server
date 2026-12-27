import { state } from './store.js';
import { getDeviceId } from './auth.js';

async function sendStudy(scope, url, method, payload, signal) {
    const account = state.currentUsername;
    const device = getDeviceId();
    const response = await scope.fetch(url, {
        method, signal, cache: 'no-store',
        headers: { 'X-Device-ID': device, ...(payload && { 'Content-Type': 'application/json' }) },
        body: payload ? JSON.stringify(payload) : undefined,
    });
    const result = await response.json();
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

export function saveStudyPlan(scope, plan, slots) {
    const { first, revision, week } = plan;
    return sendStudy(scope, '/api/study-plan', 'PUT', {account: state.currentUsername, first, revision, week, slots});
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
    const data = await fetchStudyPlan(scope, first, week);
    if ((data.schedule_verified === false || data.exams_verified === false)
            && (data.slots?.length || data.entries?.length)) {
        const source = data.schedule_verified === false
            ? data.exams_verified === false ? '课表和考试' : '课表'
            : '考试';
        const error = new Error('尚未核对' + source + '，已暂时隐藏本周自习。请更新' + source + '。');
        error.code = 'STUDY_UNVERIFIED';
        throw error;
    }
    return data.entries.map(item => ({...item, revision:data.revision, first:data.first}));
}
