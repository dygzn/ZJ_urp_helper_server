function readCurrentWeek() {
    try { return parseInt((globalThis.window?.localStorage || (typeof document === 'undefined' ? null : globalThis.localStorage))?.getItem('current_week')) || 1; }
    catch { return 1; }
}

const listeners = new Set();
const initialState = {
    currentWeek: readCurrentWeek(),
    currentUsername: null,
    adminEntryAccount: null,
    currentMemberStatus: null,
    loginStatusPromise: null,
    loginStatusResult: null,
    cachedSchedule: null,
    scheduleReference: null,
    currentScheduleMap: new Map(),
    scheduleCourseId: 0,
    cachedExams: null,
    cachedScheduleExams: [],
    scheduleExamsStale: false,
    semesterStart: null,
    academicCacheUsername: null,
    academicCacheGeneration: 0,
    calendarExportKind: null,
    calendarExportData: null,
    calendarExportAccount: '',
    isGuestMode: false,
    chatSessionStale: false,
    temporarySessionExpiresAt: null,
    temporarySessionTimer: null,
    temporaryReloginPromptShown: false,
    headerAdImpressionTracked: false,
    uiModalState: {
    activeModal: null,
    returnFocus: null,
    confirmationResolve: null,
},
    countdownTimer: null,
    nextCountdownTimer: null,
    userIsFreshman: false,
    scheduleSwipeTransition: null,
    scheduleSwipeTransitionTimer: null,
    scheduleHeightAnimation: null,
    suppressScheduleSwipeClick: false,
    scheduleSwipeFrame: null,
    scheduleSwipePendingEvent: null,
    scheduleQueuedSwipe: 0,
    historicalScheduleRequestId: 0,
    gradesReturnFocus: null,
    _examSessions: null,
    unevaluatedCoursesData: [],
    announcementItems: [],
    announcementDialogIndex: 0,
    _currentPayMemberType: null,
    _withdrawAvailable: 0,
    currentPage: null,
    user: null,
};
export const state = new Proxy(initialState, {
    set(target, key, value) {
        if (Object.is(target[key], value)) return true;
        target[key] = value;
        if (key === 'currentUsername') target.user = value ? { ...(target.user || {}), username: value } : null;
        if (key === 'user') target.currentUsername = value?.username || null;
        for (const listener of listeners) listener(state, key);
        return true;
    },
});
export const store = {
    getState: () => state,
    setState(patch) { Object.assign(state, patch); },
    subscribe(listener) { listeners.add(listener); return () => listeners.delete(listener); },
};

// 用户名先切换，rememberBoundUsername 再重置缓存与版本。此后才可为新账号发请求。
export function watchBoundAccount(listener) {
    return store.subscribe((current, key) => {
        if (key === 'academicCacheUsername' && current.currentUsername
            && current.academicCacheUsername === current.currentUsername
            && !current.isGuestMode && !current.chatSessionStale) listener();
    });
}
