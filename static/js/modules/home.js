import { chinaDateTime } from './schedule-editor-model.js';
import { pageResources } from './lifecycle.js';
import { state, store } from './store.js';
import { getDeviceId, rejectAccountMismatch } from './auth.js';
import { updateScheduleTimeline } from './schedule.js';
import { updateExamsData } from './exams.js';
const resources = pageResources('home');
const memberPreviewResources = pageResources('home-member-preview');
let memberPreviewInitialized = false;
let memberPreviewUsername = null;
let homeSessionWatcherInitialized = false;

const HOME_SYNC_POLL_DELAYS = [1200, 2000, 3000, 4000, 5000, 6000];
let homeRequestTimeoutMs = 8000;
let homeRequestSeq = 0;
let homeSyncPollTimer = null;
let homeSyncPollAttempts = 0;
let homeUnsyncedRecheckKey = null;
let homeRefreshResetTimer = null;
let homeScheduleSync = null;
let homeBoundaryTimer = null;

export function setHomeRequestTimeoutMs(ms) {
    if (Number.isFinite(ms) && ms > 0) homeRequestTimeoutMs = ms;
}

function scheduleHomeTimer(callback, delay) {
    if (typeof setTimeout !== 'function') return null;
    return resources.setTimeout(callback, delay);
}

function cancelHomeTimer(id) {
    if (id != null && typeof clearTimeout === 'function') resources.clearTimeout(id);
}

function cancelHomeSyncPoll() {
    if (homeSyncPollTimer != null) {
        cancelHomeTimer(homeSyncPollTimer);
        homeSyncPollTimer = null;
    }
}

function cancelHomeRefreshResetTimer() {
    if (homeRefreshResetTimer != null) {
        cancelHomeTimer(homeRefreshResetTimer);
        homeRefreshResetTimer = null;
    }
}

function dispatchHomeStateChange(detail) {
    if (typeof document?.dispatchEvent !== 'function' || typeof CustomEvent !== 'function') return;
    try {
        document.dispatchEvent(new CustomEvent('home:state-change', { detail }));
    } catch {
        // Non-browser test hosts may omit CustomEvent construction.
    }
}

export function invalidateHomeCache({ reload = false } = {}) {
    homeSyncPollAttempts = 0;
    homeUnsyncedRecheckKey = null;
    if (homeRequest?.controller) {
        try { homeRequest.controller.abort(); } catch {}
    }
    homeRequest = null;
    clearHomeReminder();
    const content = document.getElementById('urgent-content');
    if (content) content.innerHTML = '';
    setHomeRefreshing(false);
    if (reload && resources.capture().isActive()) {
        return loadUrgentEvent({ force: true, source: 'sync' });
    }
}

export function mountHome() {
    if (!memberPreviewInitialized) {
        // The account card remains available after leaving home.
        store.subscribe((_state, key) => {
            if (key === 'currentUsername' || key === 'isGuestMode') loadHomeMemberPreview();
        });
        memberPreviewInitialized = true;
    }
    if (!homeSessionWatcherInitialized) {
        store.subscribe((_state, key) => {
            if (['currentUsername', 'user', 'isGuestMode', 'academicCacheGeneration'].includes(key)) {
                homeScheduleSync = null;
                invalidateHomeCache({ reload: false });
            }
        });
        homeSessionWatcherInitialized = true;
    }
    loadHomeMemberPreview();
    resources.listen(document, 'visibilitychange', () => {
        if (document.visibilityState === 'visible') syncHomeClock();
    });
    return loadUrgentEvent();
}

export function unmountHome() {
    cancelHomeSyncPoll();
    cancelHomeRefreshResetTimer();
    homeSyncPollAttempts = 0;
    homeUnsyncedRecheckKey = null;
    if (homeRequest?.controller) {
        try { homeRequest.controller.abort(); } catch {}
    }
    resources.dispose();
    homeBoundaryTimer = null;
    homeRequest = homeSnapshot = null;
    syncHomeClock = () => {};
    setHomeRefreshing(false);
    state.countdownTimer = state.nextCountdownTimer = null;
}

export function homeIcon(name) {
    return `<svg class="home-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false"><use href="#home-icon-${name}"/></svg>`;
}

function renderHomeDate(eventData = {}) {
    const today = document.getElementById('home-today-date');
    if (!today) return;
    const date = getCalendarChinaToday();
    today.dateTime = date;
    const label = new Date(`${date}T00:00:00Z`).toLocaleDateString('zh-CN', {
        timeZone: 'UTC', month: 'long', day: 'numeric', weekday: 'long',
    });
    const week = eventData.current_week;
    const weekLabel = Number.isInteger(week) && week > 0 ? `第 ${week} 周`
        : week === 0 ? '未开学' : week === null ? '周次未设置' : '';
    today.textContent = weekLabel ? `${label} ${weekLabel}` : label;
}

export function renderHomeState(kind, message, stale = false) {
    const states = {
        empty: { title: '暂无后续安排', message: '暂未查询到后续课程或考试。课表有变动时，可前往日程表更新。', icon: 'calendar', action: "openHomeShortcut('schedule')", button: stale ? '去更新课表' : '查看课表' },
        unsynced: { title: '尚未同步课表与考试', message: '当前暂无本地缓存，请先同步课表或考试安排。', icon: 'calendar', action: "openHomeShortcut('schedule')", button: '去更新课表' },
        scheduleMissing: { title: '尚未同步课表', message: '同步课表后可查看课程安排。', icon: 'calendar', action: 'syncHomeSchedule()', button: '同步课表' },
        examsMissing: { title: '尚未同步考试', message: '同步后可查看考试安排。', icon: 'exam', action: 'syncHomeExams()', button: '同步考试' },
        pending: { title: '考试时间待确认', message: '请查看考试详情。', icon: 'exam', action: "openHomeShortcut('exams')", button: '查看考试' },
        guest: { title: '登录后查看你的安排', message: '课程、考试和上课地点会显示在这里。', icon: 'calendar', action: 'showLoginModal()', button: '登录教务账号' },
        relogin: { title: '登录已失效', message: '请重新登录教务账号后查看安排。', icon: 'warning', action: 'showLoginModal()', button: '重新登录' },
        error: { title: '安排暂时未能读取', message: '请检查网络后重试。', icon: 'warning', action: 'refreshUrgentEvent()', button: '重试' },
    };
    const spec = states[kind] || states.error;
    const isPrimary = kind === 'guest' || kind === 'relogin';
    const isAlert = kind === 'error' || kind === 'relogin';
    return `<div class="home-state home-state-${kind}"${isAlert ? ' role="alert"' : ''}>
        <span class="home-state-icon">${homeIcon(spec.icon)}</span>
        <div><strong>${spec.title}</strong><p>${escapeHtml(message || spec.message)}</p>
        <button class="${isPrimary ? 'btn-primary' : 'btn-secondary'}" type="button" onclick="${spec.action}">${spec.button}</button></div>
    </div>`;
}

export function formatHomeCourseClock(course, includeStartDate = true) {
    const start = chinaDateTime(course.start_at), end = chinaDateTime(course.end_at);
    if (!start || !end || start.slice(0, 10) === end.slice(0, 10)) return course.time_range || course.time || '';
    const date = value => `${start.slice(0, 4) !== end.slice(0, 4) ? value.slice(0, 4) + '年' : ''}${Number(value.slice(5, 7))}月${Number(value.slice(8, 10))}日`;
    return `${includeStartDate ? date(start) + ' ' : ''}${start.slice(11)} 至 ${date(end)} ${end.slice(11)}`;
}

function getBeijingDiffDays(datePart, todayStr = getCalendarChinaToday()) {
    if (!datePart || !/^\d{4}-\d{2}-\d{2}$/.test(datePart) || !todayStr) return null;
    const eventDate = new Date(`${datePart}T00:00:00Z`);
    const todayDate = new Date(`${todayStr}T00:00:00Z`);
    if (Number.isNaN(eventDate.getTime()) || Number.isNaN(todayDate.getTime())) return null;
    return Math.round((eventDate - todayDate) / 86400000);
}

function formatRelativeDayBadge(diffDays) {
    if (!Number.isInteger(diffDays) || diffDays < 0) return '';
    if (diffDays === 0) return '今天';
    if (diffDays === 1) return '明天';
    if (diffDays === 2) return '后天';
    return `${diffDays}天后`;
}

function homeDateLabel(date, today) {
    const value = new Date(date + 'T00:00:00Z');
    if (Number.isNaN(value.getTime())) return date;
    const year = date.slice(0, 4) === today.slice(0, 4) ? '' : date.slice(0, 4) + '年';
    return `${year}${value.getUTCMonth() + 1}月${value.getUTCDate()}日 周${'日一二三四五六'[value.getUTCDay()]}`;
}

function examPriority(days) {
    return days === 0 ? ' exam-today' : days === 1 ? ' exam-tomorrow' : '';
}

function courseProgress(item) {
    const minutes = (Date.parse(item.end_at) - Date.parse(item.start_at)) / 60000;
    if (!(minutes > 0) || !Number.isFinite(item.remaining)) return '';
    const label = item.type === 'exam' ? '本场考试进度' : '本节课进度';
    return `<progress id="home-course-progress" aria-label="${label}" max="${minutes}" value="${Math.max(0, minutes - item.remaining)}"></progress>`;
}

function updateHomeProgress(left) {
    const bar = document.getElementById('home-course-progress');
    if (bar) bar.value = Math.max(0, bar.max - left);
}

function isSameExam(a, b) {
    if (!a || !b || a.type !== 'exam') return false;
    return b.time === a.time && b.title === a.title && b.location === a.location;
}

function renderHomeExams({ current, next, upcoming_exams } = {}) {
    const section = document.getElementById('home-exams');
    const list = document.getElementById('home-exams-list');
    if (!section || !list) return;

    // Ongoing or nearest exam already has its own reminder above the list.
    const todayStr = getCalendarChinaToday();
    const exams = Array.isArray(upcoming_exams)
        ? upcoming_exams.filter(exam => !isSameExam(next, exam) && !isSameExam(current, exam))
        : [];
    section.hidden = exams.length === 0;
    list.innerHTML = exams.map(exam => {
        const time = exam.time || '';
        const date = time.slice(0, 10);
        const clock = time.slice(11);
        const days = getBeijingDiffDays(date, todayStr);
        const dayBadge = formatRelativeDayBadge(days);
        const seatHtml = exam.seat ? `<span class="home-exam-seat">座位号 ${escapeHtml(exam.seat)}</span>` : '';
        const weekAttr = exam.week ? ` data-event-week="${escapeHtml(String(exam.week))}"` : '';
        return `<li class="home-agenda-item home-exam-item${examPriority(days)}" data-event-type="exam"${weekAttr}>
            <button type="button" class="home-exam-trigger" onclick="openHomeShortcut('exams')">
                <time><strong>${escapeHtml(homeDateLabel(date, todayStr))}</strong>${escapeHtml(clock)}</time>
                <div class="home-exam-copy"><strong>${escapeHtml(exam.title)}</strong><span class="home-agenda-location">${escapeHtml(exam.location || '地点待确认')}${seatHtml}</span></div>
                ${dayBadge ? `<span class="home-exam-days">${escapeHtml(dayBadge)}</span>` : '<span class="home-exam-days" aria-hidden="true"></span>'}
                <span class="home-card-arrow" aria-hidden="true">›</span>
            </button>
        </li>`;
    }).join('');
}

let homeRequest = null;
let homeSnapshot = null;
let syncHomeClock = () => {};

function setHomeRefreshing(busy, { done = false } = {}) {
    const button = document.querySelector?.('#page-home .refresh-btn');
    if (!button) return;
    cancelHomeRefreshResetTimer();
    const label = busy ? '刷新中' : (done ? '已刷新' : '刷新提醒');
    button.setAttribute('aria-busy', String(busy));
    button.setAttribute('aria-disabled', String(busy));
    button.setAttribute('aria-label', label);
    button.classList?.toggle?.('is-refreshed', !busy && done);
    const text = button.querySelector('span');
    if (text) text.textContent = label;
    if (!busy && done) {
        homeRefreshResetTimer = scheduleHomeTimer(() => {
            homeRefreshResetTimer = null;
            setHomeRefreshing(false);
        }, 1800);
    }
}

function formatSyncTimeStamp(value, today) {
    if (!value) return '';
    const date = value.slice(0, 10);
    const label = date === today ? '今天' : homeDateLabel(date, today).split(' ')[0];
    return `${label} ${value.slice(11, 16)}`;
}

function describeSourceStatus(kind, status, cachedAt, stale, syncing, syncError, today) {
    const emptyLabel = kind === 'schedule' ? '暂无课程' : '暂无考试';
    const time = formatSyncTimeStamp(cachedAt, today);
    if (kind === 'exams' && syncing) return '正在同步…';
    if (status === 'error') return '缓存异常';
    if (stale || status === 'stale') return time ? `已过期（上次 ${time} 同步）` : '已过期，需更新';
    if (status === 'unsynced') return syncError ? '未同步（自动同步失败）' : '未同步';
    if (status === 'empty') return time ? `${time} 同步（${emptyLabel}）` : emptyLabel;
    if (time) return `${time} 同步`;
    return '暂无同步记录';
}

function formatCacheSummary(data) {
    if (!data) return '';
    const today = getCalendarChinaToday();
    const scheduleDesc = describeSourceStatus(
        'schedule', data.schedule_status, data.schedule_cached_at,
        data.schedule_cache_stale, false, null, today,
    );
    const examsDesc = describeSourceStatus(
        'exams', data.exams_status, data.exams_cached_at,
        data.exams_cache_stale, data.exams_syncing, data.exams_sync_error, today,
    );
    return scheduleDesc === examsDesc
        ? `课表与考试 ${scheduleDesc}`
        : `课表 ${scheduleDesc}  考试 ${examsDesc}`;
}

function showHomeRefreshReceipt(eventData) {
    const status = document.getElementById('home-refresh-status');
    if (!status) return;
    const summary = eventData ? formatCacheSummary(eventData) : '';
    status.classList?.add?.('is-success');
    status.textContent = summary
        ? `已刷新本地缓存（${summary}），如需同步教务请前往对应页面更新。`
        : '已刷新本地缓存，当前显示最新缓存安排。';
    status.hidden = false;
}

export function rejectExamSession(message) {
    // Invalidate older home, modal and schedule requests before clearing the DOM.
    state.academicCacheGeneration++;
    if (!homeSessionWatcherInitialized) invalidateHomeCache();
    const content = document.getElementById('urgent-content');
    if (content) content.innerHTML = renderHomeState('relogin', message);
    const modal = document.getElementById('exams-content');
    if (modal) modal.textContent = message;
}

function clearHomeReminder() {
    cancelHomeTimer(homeBoundaryTimer);
    homeBoundaryTimer = null;
    cancelHomeSyncPoll();
    cancelHomeRefreshResetTimer();
    homeSnapshot = null;
    syncHomeClock = () => {};
    if (state.countdownTimer) resources.clearInterval(state.countdownTimer);
    state.countdownTimer = null;
    const status = document.getElementById('home-refresh-status');
    if (status) {
        status.hidden = true;
        status.textContent = '';
        status.classList?.remove?.('is-success');
    }
    renderHomeDate();
    renderHomeExams();
    for (const id of ['home-followup', 'home-source']) {
        const block = document.getElementById(id);
        if (block) { block.hidden = true; block.textContent = ''; }
    }
}

function isHomeAuthExpired(response, data) {
    if (response?.status === 401) return true;
    if (!data || data.success !== false) return false;
    if (data.requires_relogin === true) return true;
    if (['EXPIRED', 'AUTH_EXPIRED', 'SESSION_EXPIRED', 'TOKEN_EXPIRED', 'UNAUTHORIZED', 'URP_LOGIN_REQUIRED'].includes(data.code)) {
        return true;
    }
    return /登录(?:已)?(?:失效|过期)|请先绑定账号|未绑定账号|设备未绑定/.test(data.message || '');
}

function makeHomeFetchError(name, code, message, retryable) {
    const error = new Error(message);
    error.name = name;
    error.code = code;
    error.retryable = retryable;
    return error;
}

async function fetchUrgentEventOnce(operation, headers, requestController) {
    const attemptController = new AbortController();
    let timedOut = false;
    const onRequestAbort = () => attemptController.abort(requestController.signal.reason);
    requestController.signal.addEventListener('abort', onRequestAbort, { once: true });
    if (requestController.signal.aborted) onRequestAbort();

    const timeoutId = scheduleHomeTimer(() => {
        timedOut = true;
        attemptController.abort();
    }, homeRequestTimeoutMs);

    try {
        const response = await operation.wait(resources.fetch('/api/urgent_event', {
            headers,
            cache: 'no-store',
            signal: attemptController.signal,
        }));
        const status = typeof response?.status === 'number' ? response.status : 200;
        if (status >= 500) {
            throw makeHomeFetchError('HomeHttpError', 'HTTP_ERROR', `服务暂不可用（HTTP ${status}），请稍后重试。`, true);
        }
        let data;
        try {
            data = await operation.wait(response.json());
        } catch (parseError) {
            if (timedOut) {
                throw makeHomeFetchError('HomeTimeoutError', 'TIMEOUT', '读取安排超时，请稍后重试。', true);
            }
            if (parseError?.name === 'AbortError') throw parseError;
            if (status === 401) {
                return { response, data: { success: false, code: 'AUTH_EXPIRED', requires_relogin: true, message: '登录已失效，请重新登录教务账号。' } };
            }
            throw makeHomeFetchError('HomeParseError', 'PARSE_ERROR', '安排数据格式异常，请稍后重试。', false);
        }
        if (timedOut) {
            throw makeHomeFetchError('HomeTimeoutError', 'TIMEOUT', '读取安排超时，请稍后重试。', true);
        }
        return { response, data };
    } catch (error) {
        if (timedOut) {
            throw makeHomeFetchError('HomeTimeoutError', 'TIMEOUT', '读取安排超时，请稍后重试。', true);
        }
        if (error?.name === 'AbortError') throw error;
        if (error?.code) throw error;
        throw makeHomeFetchError('HomeNetworkError', 'NETWORK_ERROR', '网络连接失败，请检查网络后重试。', true);
    } finally {
        cancelHomeTimer(timeoutId);
        requestController.signal.removeEventListener('abort', onRequestAbort);
    }
}

function scheduleHomeSyncPollIfNeeded(eventData, request) {
    cancelHomeSyncPoll();
    if (eventData?.exams_syncing) {
        if (homeSyncPollAttempts >= HOME_SYNC_POLL_DELAYS.length) return;
        const delay = HOME_SYNC_POLL_DELAYS[homeSyncPollAttempts++];
        homeSyncPollTimer = scheduleHomeTimer(() => {
            homeSyncPollTimer = null;
            if (state.isGuestMode || state.academicCacheGeneration !== request.generation
                || state.currentUsername !== request.username) return;
            return loadUrgentEvent({ force: true, source: 'sync' });
        }, delay);
        return;
    }
    homeSyncPollAttempts = 0;
    // 首次缺文件时，后端每日考试同步可能晚于首页首个 GET 启动，做一次轻量自动重读。
    const recheckKey = `${request.generation}:${request.username || ''}:${request.day}`;
    if (eventData?.exams_status === 'unsynced' && !eventData?.exams_sync_error && homeUnsyncedRecheckKey !== recheckKey) {
        homeUnsyncedRecheckKey = recheckKey;
        homeSyncPollTimer = scheduleHomeTimer(() => {
            homeSyncPollTimer = null;
            if (state.isGuestMode || state.academicCacheGeneration !== request.generation
                || state.currentUsername !== request.username) return;
            return loadUrgentEvent({ force: true, source: 'sync' });
        }, 1500);
    }
}

function collectHomeNoticeLines(eventData) {
    const notices = [];
    if (eventData.unplaced_exams_count > 0 && (eventData.current || eventData.next)) {
        notices.push(`另有 ${Number(eventData.unplaced_exams_count)} 场考试时间待确认，请查看全部考试。`);
    }
    const staleParts = [];
    if (eventData.semester_start_invalid) {
        notices.push('后台学期起始日期无效，请联系管理员校正后再查看或导出日程。');
    } else {
        if (eventData.schedule_cache_stale) staleParts.push('更新课程表');
        if (eventData.exams_cache_stale) staleParts.push('更新考试安排');
        if (staleParts.length) {
            notices.push(`后台已切换学期，请更新对应数据后查看本学期日程（${staleParts.join('、')}）。`);
        }
    }
    if (eventData.schedule_status === 'error' && eventData.schedule_error) {
        notices.push(eventData.schedule_error);
    }
    if (eventData.exams_status === 'error' && eventData.exams_error) {
        notices.push(eventData.exams_error);
    } else if (eventData.exams_sync_error) {
        notices.push(`考试自动同步未完成：${eventData.exams_sync_error}`);
    }
    return { notices, staleParts };
}

function prependHomeNotice(contentDiv, eventData) {
    const { notices, staleParts } = collectHomeNoticeLines(eventData);
    if (!notices.length || typeof document.createElement !== 'function' || typeof contentDiv?.prepend !== 'function') return;
    const actionable = !eventData.semester_start_invalid && staleParts.length > 0;
    const notice = document.createElement('div');
    notice.className = actionable ? 'calendar-cache-notice is-actionable' : 'calendar-cache-notice';
    notice.setAttribute('role', 'status');
    const copy = document.createElement('p');
    copy.textContent = notices.join(' ');
    notice.appendChild(copy);
    if (actionable) {
        const actions = document.createElement('div');
        actions.className = 'calendar-cache-actions';
        if (eventData.schedule_cache_stale) {
            const btn = document.createElement('button');
            btn.type = 'button';
            btn.className = 'btn-secondary';
            btn.textContent = '去更新课表';
            btn.setAttribute('onclick', "openHomeShortcut('schedule')");
            actions.appendChild(btn);
        }
        if (eventData.exams_cache_stale) {
            const btn = document.createElement('button');
            btn.type = 'button';
            btn.className = 'btn-secondary';
            btn.textContent = '去更新考试';
            btn.setAttribute('onclick', "openHomeShortcut('exams')");
            actions.appendChild(btn);
        }
        notice.appendChild(actions);
    }
    contentDiv.prepend(notice);
}

function buildFallbackNoticeHtml(eventData) {
    if (typeof document.createElement === 'function') return '';
    const { notices } = collectHomeNoticeLines(eventData);
    if (!notices.length) return '';
    return `<p class="calendar-cache-notice" role="status">${escapeHtml(notices.join(' '))}</p>`;
}

export async function loadUrgentEvent(options = {}) {
    const { manual = false, force = false, source = manual ? 'manual' : 'auto', _midnightRetries = 0 } = options || {};
    const operation = resources.capture();
    const generation = state.academicCacheGeneration;
    const username = state.currentUsername;
    const day = getCalendarChinaToday();
    // Never retain another account's reminders or yesterday's relative times.
    const matches = entry => entry && entry.generation === generation && entry.username === username
        && entry.day === day && !state.isGuestMode;
    if (!force && matches(homeRequest)) return;
    if (homeRequest?.controller) {
        try { homeRequest.controller.abort(); } catch {}
    }
    cancelHomeSyncPoll();
    cancelHomeRefreshResetTimer();

    const contentDiv = document.getElementById('urgent-content');
    const status = document.getElementById('home-refresh-status');
    if (status) {
        status.hidden = true;
        status.textContent = '';
        status.classList?.remove?.('is-success');
    }
    const retain = matches(homeSnapshot);
    if (!retain) clearHomeReminder();
    if (state.isGuestMode) {
        homeRequest = null;
        setHomeRefreshing(false);
        contentDiv.innerHTML = renderHomeState('guest');
        dispatchHomeStateChange({ phase: 'guest', source });
        return;
    }

    const request = { seq: ++homeRequestSeq, generation, username, day, startedAt: Date.now(), controller: new AbortController() };
    homeRequest = request;
    let refreshSucceeded = false;
    const isCurrent = () => homeRequest === request && request.seq === homeRequestSeq
        && generation === state.academicCacheGeneration
        && username === state.currentUsername && !state.isGuestMode;
    const reportError = message => {
        if (!matches(homeSnapshot)) {
            clearHomeReminder();
            contentDiv.innerHTML = renderHomeState('error', message);
        } else if (status) {
            status.classList?.remove?.('is-success');
            status.textContent = '刷新失败，当前显示上次读取的安排。' + message;
            status.hidden = false;
        }
        dispatchHomeStateChange({ phase: 'error', source, message, retained: matches(homeSnapshot) });
    };
    const reportRelogin = message => {
        rejectExamSession(message);
        dispatchHomeStateChange({ phase: 'relogin', source, message });
    };
    setHomeRefreshing(true);
    dispatchHomeStateChange({ phase: 'loading', source, retained: retain });
    if (!retain) {
        contentDiv.innerHTML = '<div class="home-events-loading" role="status" aria-label="正在读取课程和考试安排"><span></span><span></span><p>正在读取安排…</p></div>';
    }

    let response;
    let data;
    try {
        const headers = { 'X-Device-ID': getDeviceId() };
        if (username) headers['X-Account'] = username;
        for (let attempt = 0; attempt < 2; attempt++) {
            try {
                ({ response, data } = await fetchUrgentEventOnce(operation, headers, request.controller));
                break;
            } catch (error) {
                if (error?.name === 'AbortError') return;
                if (!isCurrent()) return;
                if (error?.retryable && attempt === 0) {
                    const backoffMs = Math.min(200, Math.max(10, Math.floor(homeRequestTimeoutMs / 4)));
                    if (typeof setTimeout === 'function') {
                        await operation.wait(new Promise(resolve => scheduleHomeTimer(resolve, backoffMs)));
                    } else {
                        await Promise.resolve();
                    }
                    if (!isCurrent()) return;
                    continue;
                }
                throw error;
            }
        }
        if (!isCurrent()) return;
        if (day !== getCalendarChinaToday()) {
            homeSnapshot = null;
            if (_midnightRetries < 2) {
                return loadUrgentEvent({ manual, force: true, source, _midnightRetries: _midnightRetries + 1 });
            }
            reportError('日期已变更，请重新读取安排。');
            return;
        }

        if (isHomeAuthExpired(response, data)) {
            reportRelogin(data?.message || '登录已失效，请重新登录教务账号。');
            return;
        }
        if (rejectAccountMismatch(data, username)) {
            reportRelogin(data?.message || '当前登录账号已变更，请重新登录教务账号。');
            return;
        }
        if (data?.success && data.event && typeof data.event === 'object' && !Array.isArray(data.event)) {
            updateScheduleTimeline(data.event.is_freshman);
            displayUrgentEvent(data.event);
            homeSnapshot = request;
            const incomplete = [data.event.schedule_status, data.event.exams_status]
                .some(value => ['error', 'unsynced', 'stale'].includes(value))
                || data.event.schedule_cache_stale || data.event.exams_cache_stale
                || data.event.exams_sync_error || data.event.exams_syncing;
            refreshSucceeded = !incomplete;
            prependHomeNotice(contentDiv, data.event);
            scheduleHomeSyncPollIfNeeded(data.event, request);
            if (manual && refreshSucceeded) showHomeRefreshReceipt(data.event);
            else if (manual && status) {
                status.textContent = formatCacheSummary(data.event);
                status.hidden = false;
            }
            dispatchHomeStateChange({
                phase: 'ready',
                source,
                event: data.event,
                refreshedAt: new Date().toISOString(),
            });
            return true;
        } else if (data?.success) {
            reportError('安排数据异常，请重试。');
        } else {
            reportError(data?.message || '查询失败，请重试。');
        }
    } catch (error) {
        if (error?.name === 'AbortError') return;
        if (!isCurrent()) return;
        if (day !== getCalendarChinaToday()) {
            homeSnapshot = null;
            if (_midnightRetries < 2) {
                return loadUrgentEvent({ manual, force: true, source, _midnightRetries: _midnightRetries + 1 });
            }
            reportError('日期已变更，请重新读取安排。');
            return;
        }
        console.error('加载紧急事件失败:', error);
        reportError(error?.message || '请检查网络后重试。');
    } finally {
        if (homeRequest === request) {
            const showDone = manual && refreshSucceeded && isCurrent();
            homeRequest = null;
            setHomeRefreshing(false, { done: showDone });
        }
    }
}

export function formatMinutes(minutes) {
    if (minutes >= 60) {
        const h = Math.floor(minutes / 60);
        const m = minutes % 60;
        return m > 0 ? `${h}小时${m}分钟` : `${h}小时`;
    }
    return `${minutes}分钟`;
}

function renderHomeFollowup(data) {
    const list = document.getElementById('home-followup');
    const source = document.getElementById('home-source');
    if (!list || !source) return;
    const later = (data.upcoming || []).filter(item => item.status === 'upcoming'
        && !(data.next?.type === 'class' && item.title === data.next.title
            && (item.start_at && data.next.start_at ? item.start_at === data.next.start_at : item.time === data.next.time_range)));
    list.hidden = !later.length;
    list.innerHTML = later.length ? `<h2>${escapeHtml(data.upcoming_label || '后续课程')}</h2>
        <ol class="home-agenda-list">${later.slice(0, 3).map(item => `<li class="followup-item" data-event-type="class"${item.week ? ` data-event-week="${escapeHtml(String(item.week))}"` : ''}>
            <time>${escapeHtml(item.time)}</time><strong>${escapeHtml(item.title)}</strong>
            <span>${escapeHtml(item.location || '地点待确认')}</span></li>`).join('')}</ol>` : '';

    const summary = formatCacheSummary(data);
    const scheduleNeedsSync = Boolean(data.schedule_cache_stale || ['unsynced', 'stale', 'error'].includes(data.schedule_status));
    const examsNeedsSync = Boolean(data.exams_cache_stale || data.exams_sync_error || ['unsynced', 'stale', 'error'].includes(data.exams_status));
    const actions = [];
    if (scheduleNeedsSync) {
        actions.push('<button type="button" onclick="syncHomeSchedule()">同步课表</button>');
    }
    if (examsNeedsSync && !data.exams_syncing) {
        actions.push('<button type="button" onclick="syncHomeExams()">同步考试</button>');
    }
    if (data.current || data.next) {
        actions.push(`<button type="button" onclick="openHomeShortcut('schedule')">${data.schedule_cache_stale ? '去更新课表' : '查看课表'}</button>`);
    }
    if (document.getElementById('home-exams')?.hidden && !examsNeedsSync) {
        actions.push('<button type="button" onclick="openHomeShortcut(\'exams\')">全部考试</button>');
    }

    source.hidden = false;
    source.innerHTML = `<span>${escapeHtml(summary)}</span>
        <div>${actions.join('')}</div>`;
}

export function displayUrgentEvent(eventData) {
    const contentDiv = document.getElementById('urgent-content');
    renderHomeDate(eventData);
    renderHomeExams(eventData);
    renderHomeFollowup(eventData);

    if (state.countdownTimer) {
        resources.clearInterval(state.countdownTimer);
        state.countdownTimer = null;
    }
    const current = eventData.current;
    const next = eventData.next;

    const now = new Date();
    const todayStr = getCalendarChinaToday(now);

    function parseDateStr(timeStr) {
        return timeStr ? timeStr.split(' ')[0] : null;
    }

    function getStartTime(timeStr) {
        if (!timeStr) return '';
        const t = timeStr.split(' ')[1] || '';
        return next?.start_at && next.end_at ? formatHomeCourseClock(next, false) : next?.time_range || t;
    }

    function getTimeLabel(timeStr) {
        const datePart = parseDateStr(timeStr);
        if (!datePart) return timeStr;
        const startTime = getStartTime(timeStr);
        const diffDays = getBeijingDiffDays(datePart, todayStr);
        if (next?.type !== 'exam') {
            if (diffDays === 0) return `今天 ${startTime}`;
            if (diffDays === 1) return `明天 ${startTime}`;
            if (diffDays === 2) return `后天 ${startTime}`;
        }
        if (diffDays === null) return timeStr;
        return `${homeDateLabel(datePart, todayStr)} ${startTime}`;
    }

    const nextDateStr = next ? parseDateStr(next.time) : null;
    const nextIsToday = nextDateStr === todayStr;
    let html = '';

    if (!current && next && !nextIsToday) {
        html += '<p class="rest-message">今天暂无后续安排</p>';
    }

    // 正在进行的课程或考试（保留倒计时）
    if (current) {
        const currentIsExam = current.type === 'exam';
        const currentTarget = currentIsExam ? 'exams' : 'schedule';
        const currentSeatHtml = currentIsExam && current.seat
            ? `<span class="event-seat">座位号 ${escapeHtml(current.seat)}</span>` : '';
        const currentWeekAttr = current.week ? ` data-event-week="${escapeHtml(String(current.week))}"` : '';
        html += `
            <div class="event-card event-card-current${currentIsExam ? ' event-card-exam exam-today' : ''} is-clickable" role="button" tabindex="0" data-home-shortcut="${currentTarget}" data-event-type="${currentIsExam ? 'exam' : 'class'}"${currentWeekAttr} onclick="openHomeShortcut('${currentTarget}')" onkeydown="if(event.key==='Enter'||event.key===' '){event.preventDefault();openHomeShortcut('${currentTarget}');}">
                <div class="event-main">
                    <div class="event-type"><span class="event-badge is-live${currentIsExam ? ' is-exam' : ''}"><span class="event-live-dot" aria-hidden="true"></span>${currentIsExam ? '正在考试' : '正在上课'}</span></div>
                    <div class="event-title">${escapeHtml(current.title)}</div>
                    <div class="event-facts">
                        <span class="event-location">${homeIcon('pin')}<span>${escapeHtml(current.location || '地点待确认')}</span></span>
                        ${currentSeatHtml}
                        <span class="event-time">${homeIcon('clock')}<span>${escapeHtml(formatHomeCourseClock(current))}</span></span>
                        <span class="event-card-hint" aria-hidden="true">${currentIsExam ? '查看考试 ›' : '查看日程 ›'}</span>
                    </div>
                </div>
                <div class="event-countdown-box is-live${currentIsExam ? ' is-exam' : ''}">
                    <div class="countdown" id="current-remaining">${escapeHtml(String(current.remaining))}分钟</div>
                    <div class="countdown-label">${currentIsExam ? '后结束' : '后下课'}</div>
                </div>
                ${courseProgress(current)}
            </div>
        `;
    }

    // 下一个事件
    if (next) {
        const isExam = next.type === 'exam';
        const targetPage = isExam ? 'exams' : 'schedule';
        const typeText = isExam ? '下一场考试' : '下一节课';
        const seatHtml = next.seat ? `<span class="event-seat">座位号 ${escapeHtml(next.seat)}</span>` : '';
        const timeLabel = getTimeLabel(next.time);
        const days = getBeijingDiffDays(nextDateStr, todayStr);
        const dayBadge = formatRelativeDayBadge(days);
        const nextWeekAttr = next.week ? ` data-event-week="${escapeHtml(String(next.week))}"` : '';
        let countdownBoxHtml = '';
        if (nextIsToday && next.countdown != null) {
            const urgent = next.countdown <= 10;
            countdownBoxHtml = `<div class="event-countdown-box${isExam ? ' is-exam' : ''}${urgent ? ' is-urgent' : ''}">
                <div class="countdown${urgent ? ' countdown-urgent' : ''}" id="next-remaining">${formatMinutes(next.countdown)}</div>
                <div class="countdown-label">${isExam ? '后考试' : '后上课'}</div>
            </div>`;
        } else if (dayBadge && (isExam || days > 2)) {
            countdownBoxHtml = `<div class="event-countdown-box is-future${isExam ? ' is-exam' : ''}">
                <div class="countdown">${escapeHtml(dayBadge)}</div>
                <div class="countdown-label">${isExam ? '考试' : '上课'}</div>
            </div>`;
        }

        html += `
            <div class="event-card${current ? ' event-card-next' : ' event-card-upcoming'}${isExam ? ' event-card-exam' + examPriority(days) : ''} is-clickable" role="button" tabindex="0" data-home-shortcut="${targetPage}" data-event-type="${isExam ? 'exam' : 'class'}"${nextWeekAttr} onclick="openHomeShortcut('${targetPage}')" onkeydown="if(event.key==='Enter'||event.key===' '){event.preventDefault();openHomeShortcut('${targetPage}');}">
                <div class="event-main">
                    <div class="event-type"><span class="event-badge${isExam ? ' is-exam' : ''}">${homeIcon(isExam ? 'exam' : 'calendar')}<span>${typeText}</span></span></div>
                    <div class="event-title">${escapeHtml(next.title)}</div>
                    <div class="event-facts">
                        <span class="event-location">${homeIcon('pin')}<span>${escapeHtml(next.location || '地点待确认')}</span></span>
                        ${seatHtml}
                        <span class="event-time-label">${homeIcon('clock')}<span>${escapeHtml(timeLabel)}</span></span>
                        <span class="event-card-hint" aria-hidden="true">${isExam ? '查看考试 ›' : '查看日程 ›'}</span>
                    </div>
                </div>
                ${countdownBoxHtml}
            </div>
        `;
    } else if (!current) {
        const bothUnsynced = eventData.schedule_status === 'unsynced' && eventData.exams_status === 'unsynced';
        if (eventData.unplaced_exams_count > 0) {
            html = renderHomeState('pending', `${Number(eventData.unplaced_exams_count)} 场考试暂未排定时间，请查看考试详情。`);
        } else if (eventData.schedule_status === 'error' || eventData.exams_status === 'error') {
            html = renderHomeState('error', '请使用下方的同步按钮重新获取异常的课表或考试安排。');
        } else if (bothUnsynced) {
            html = renderHomeState('unsynced');
        } else if (eventData.schedule_status === 'unsynced') {
            html = renderHomeState('scheduleMissing');
        } else if (eventData.exams_status === 'unsynced') {
            html = renderHomeState('examsMissing');
        } else {
            const emptyMsg = eventData.schedule_cache_stale
                ? '后台已切换学期，请更新本学期课表后查看日程。'
                : eventData.exams_status === 'empty' && eventData.schedule_status === 'empty'
                    ? '当前学期课表和考试已同步，暂无后续安排。'
                    : '';
            html = renderHomeState('empty', emptyMsg, eventData.schedule_cache_stale);
        }
    }

    contentDiv.innerHTML = buildFallbackNoticeHtml(eventData) + html;

    // A single clock handles both countdowns and day changes, even on empty days.
    cancelHomeTimer(homeBoundaryTimer);
    homeBoundaryTimer = null;
    const currentEnd = current ? Date.parse(current.end_at) || Date.now() + Number(current.remaining) * 60000 : null;
    const nextStart = nextIsToday ? Date.parse(next.start_at) || Date.now() + Number(next.countdown) * 60000 : null;
    syncHomeClock = () => {
        const now = Date.now();
        if (todayStr !== getCalendarChinaToday() || (currentEnd && now >= currentEnd) || (nextStart && now >= nextStart)) {
            cancelHomeTimer(homeBoundaryTimer);
            homeBoundaryTimer = null;
            resources.clearInterval(state.countdownTimer);
            state.countdownTimer = null;
            syncHomeClock = () => {};
            // Invalidate any refresh started before the transition.
            if (homeRequest?.controller) {
                try { homeRequest.controller.abort(); } catch {}
            }
            homeRequest = homeSnapshot = null;
            loadUrgentEvent({ force: true, source: 'auto' });
            return;
        }
        const currentLabel = document.getElementById('current-remaining');
        if (currentEnd && currentLabel) {
            const left = Math.ceil((currentEnd - now) / 60000);
            currentLabel.textContent = `${left}分钟`;
            updateHomeProgress(left);
        }
        const el = document.getElementById('next-remaining');
        if (nextStart && el) {
            const left = Math.ceil((nextStart - now) / 60000);
            el.textContent = formatMinutes(left);
            if (left <= 10) {
                el.classList.add('countdown-urgent');
                el.closest('.event-countdown-box')?.classList.add('is-urgent');
            }
        }
    };
    state.countdownTimer = resources.setInterval(syncHomeClock, 30000);
    const boundary = Math.min(...[currentEnd, nextStart].filter(Number.isFinite));
    // If the device clock is ahead, avoid repeatedly fetching the same expired event.
    if (Number.isFinite(boundary) && boundary > (homeRequest?.startedAt ?? Date.now())) {
        homeBoundaryTimer = scheduleHomeTimer(syncHomeClock, Math.max(0, boundary - Date.now()));
    }
}

export async function syncHomeSchedule() {
    if (state.isGuestMode || homeScheduleSync) return;
    const operation = resources.capture();
    const generation = state.academicCacheGeneration;
    const username = state.currentUsername;
    const endpoint = '/api/update_schedule';
    const label = '课表';
    const status = document.getElementById('home-refresh-status');

    const token = {};
    homeScheduleSync = token;
    if (status) {
        status.classList?.remove?.('is-success');
        status.textContent = `正在从教务系统同步${label}…`;
        status.hidden = false;
    }
    try {
        const headers = username ? { 'X-Account': username } : {};
        const fetcher = typeof globalThis.apiClient?.request === 'function'
            ? () => resources.api.request(endpoint, { method: 'POST', timeout: 60000, headers })
            : () => resources.fetch(endpoint, {
                method: 'POST',
                headers: { ...headers, 'X-Device-ID': getDeviceId() },
            });
        const response = await operation.wait(fetcher());
        const data = await operation.wait(response.json());
        if (token !== homeScheduleSync || username !== state.currentUsername || generation !== state.academicCacheGeneration || !operation.isActive()) return;
        if (rejectAccountMismatch(data, username)) return;
        if (isHomeAuthExpired(response, data)) {
            rejectExamSession(data?.message || '登录已失效，请重新登录教务账号。');
            dispatchHomeStateChange({ phase: 'relogin', source: 'sync', message: data?.message });
            return;
        }
        if (!data?.success) {
            throw new Error(data?.message || `同步${label}失败，请重试。`);
        }
        state.cachedSchedule = null;
        await invalidateHomeCache({ reload: true });
    } catch (error) {
        if (error?.name === 'AbortError' || token !== homeScheduleSync || generation !== state.academicCacheGeneration) return;
        if (status) {
            status.classList?.remove?.('is-success');
            status.textContent = error?.message || `同步${label}失败，请稍后重试。`;
            status.hidden = false;
        }
    } finally {
        if (token === homeScheduleSync) homeScheduleSync = null;
    }
}

export function syncHomeExams() {
    return updateExamsData();
}

export function applyMemberPreviewUi(memberData) {
    const isGuest = Boolean(state.isGuestMode || !state.currentUsername);
    const active = Boolean(!isGuest && memberData?.is_member);
    const expired = Boolean(!isGuest && !active && memberData?.is_expired && memberData?.expire_time);
    const typeMap = { basic: '基础会员', advanced: '支持版' };
    const typeName = typeMap[memberData?.member_type] || '会员';
    const expireDate = memberData?.expire_time ? String(memberData.expire_time).slice(0, 10) : '';

    const banner = document.getElementById('home-member-banner');
    const title = document.getElementById('home-member-title');
    const expiry = document.getElementById('home-member-expiry');
    const desc = document.getElementById('home-member-desc');
    const cta = document.getElementById('home-member-cta');
    const proGroup = document.querySelector('.home-pro-group');
    const morePage = document.getElementById('page-more');

    if (banner) banner.classList.toggle('is-active-member', active);
    if (proGroup) proGroup.classList.toggle('is-member-unlocked', active);
    const unlocked = document.getElementById('tools-unlocked');
    if (unlocked) unlocked.hidden = !active;
    if (morePage) morePage.classList.toggle('is-member-unlocked', active);

    document.querySelectorAll('.home-feature-badge').forEach(badge => {
        badge.textContent = active ? '已解锁' : '会员';
    });

    if (expiry) {
        const activeExpiry = active ? expireDate : '';
        expiry.hidden = !activeExpiry;
        expiry.dateTime = activeExpiry;
        expiry.textContent = activeExpiry ? `有效期至 ${activeExpiry}` : '';
    }

    if (title && desc && cta) {
        title.dataset.defaultCopy ??= title.textContent;
        desc.dataset.defaultCopy ??= desc.textContent;
        desc.textContent = active ? '邀请同学首次付费可获得返佣' : desc.dataset.defaultCopy;
        if (active) {
            title.textContent = `${typeName}生效中`;
            cta.textContent = '续费 / 返佣';
        } else if (expired) {
            title.textContent = `会员已于 ${expireDate} 到期`;
            cta.textContent = '立即续费';
        } else {
            title.textContent = title.dataset.defaultCopy;
            cta.textContent = '开通会员';
        }
        cta.classList.toggle('btn-primary', !active);
        cta.classList.toggle('btn-secondary', active);
    }

    const popoverMember = document.getElementById('header-account-popover-member');
    if (popoverMember) {
        if (active) {
            popoverMember.hidden = false;
            popoverMember.textContent = expireDate ? `${typeName} 有效期至 ${expireDate}` : `${typeName}生效中`;
        } else if (expired) {
            popoverMember.hidden = false;
            popoverMember.textContent = '会员已到期';
        } else if (!isGuest) {
            popoverMember.hidden = false;
            popoverMember.textContent = '普通用户';
        } else {
            popoverMember.hidden = true;
            popoverMember.textContent = '';
        }
    }

    const moreMember = document.getElementById('more-account-member');
    const stripTitle = document.getElementById('more-member-strip-title');
    const stripDesc = document.getElementById('more-member-strip-desc');
    if (moreMember) {
        moreMember.className = 'more-account-member';
        if (active) {
            moreMember.hidden = false;
            moreMember.classList.add('is-active');
            moreMember.textContent = expireDate ? `${typeName} 至 ${expireDate}` : typeName;
        } else if (expired) {
            moreMember.hidden = false;
            moreMember.classList.add('is-expired');
            moreMember.textContent = '会员已到期';
        } else if (!isGuest) {
            moreMember.hidden = false;
            moreMember.textContent = '普通用户';
        } else {
            moreMember.hidden = true;
            moreMember.textContent = '';
        }
    }
    if (stripTitle && stripDesc) {
        stripDesc.dataset.defaultCopy ??= stripDesc.textContent;
        if (active) {
            stripTitle.textContent = '会员与邀请返佣';
            stripDesc.textContent = '续费顺延有效期，邀请同学享返现';
        } else {
            stripTitle.textContent = expired ? '续费会员 3 元 / 180 天' : '开通会员 3 元 / 180 天';
            stripDesc.textContent = stripDesc.dataset.defaultCopy;
        }
    }
}

export async function loadHomeMemberPreview() {
    const operation = memberPreviewResources.activate();
    const username = state.isGuestMode ? null : state.currentUsername;
    if (memberPreviewUsername !== username) {
        memberPreviewUsername = username;
        state.currentMemberStatus = null;
        applyMemberPreviewUi(null);
    }
    if (!username) return;

    // Binding updates the account and cache generation in the same turn.
    await Promise.resolve();
    if (!operation.isActive()) return;
    const generation = state.academicCacheGeneration;
    try {
        const response = await operation.fetch('/api/member/status', {
            headers: { 'X-Device-ID': getDeviceId() },
        });
        if (!response.ok) return;
        const payload = await response.json();
        if (generation !== state.academicCacheGeneration || state.isGuestMode || username !== state.currentUsername) return;
        if (payload?.success && payload.data) {
            state.currentMemberStatus = payload.data;
            applyMemberPreviewUi(payload.data);
        }
    } catch {
        // 会员预览暂不可用时保留当前显示。
    }
}

export function refreshUrgentEvent() {
    if (homeRequest) return;
    loadHomeMemberPreview();
    return loadUrgentEvent({ manual: true, source: 'manual' });
}
