import { state, store } from './store.js';

// 每个接口仅保留当前绑定的一份完整结果，独立于视图缓存及自习计划。
const calendarSnapshots = new Map();
let calendarSession = 0;
store.subscribe((_, key) => {
    if (['academicCacheGeneration', 'currentUsername', 'user', 'temporarySessionExpiresAt'].includes(key)) {
        calendarSnapshots.clear();
        calendarSession++;
    }
});

function copyCalendar(data) {
    return typeof structuredClone === 'function' ? structuredClone(data) : JSON.parse(JSON.stringify(data));
}

export async function readCalendarSnapshot(owner, request, path, afterUpdate) {
    const session = calendarSession;
    const account = state.currentUsername;
    const eligible = account && !state.temporarySessionExpiresAt && !afterUpdate;
    const saved = eligible && calendarSnapshots.get(path);

    async function read(version) {
        const response = await owner.api.request(path, {
            signal: request.signal, cache: 'no-store',
            headers: version ? { 'X-Calendar-Version': version } : {},
        });
        const data = await response.json();
        if (!request.isCurrent() || session !== calendarSession) throw new DOMException('', 'AbortError');
        calendarSnapshots.delete(path);
        if (!response.ok || !data.success) return data;
        if (data.unchanged === true) {
            if (version && saved && data.account === account && data.version === saved.version) {
                calendarSnapshots.set(path, saved);
                return copyCalendar(saved);
            }
            // 本地没有对应的完整结果时，只重试一次普通读取。
            return version ? read(null) : { success: false };
        }
        const full = path === '/api/schedule'
            ? data.data?.schedule && Array.isArray(data.data.exams)
            : Array.isArray(data.exams);
        if (version && full && data.account === account && /^[a-f0-9]{64}$/.test(data.version)) {
            calendarSnapshots.set(path, copyCalendar(data));
        }
        return data;
    }
    return read(eligible ? saved?.version || '1' : null);
}
