import { chinaDateTime } from './schedule-editor-model.js';
import { pageResources } from './lifecycle.js';
import { state, store } from './store.js';
import { getDeviceId } from './auth.js';
import { updateScheduleTimeline } from './schedule.js';
const resources = pageResources('home');
const memberPreviewResources = pageResources('home-member-preview');
let memberPreviewInitialized = false;
let memberPreviewUsername = null;

export function mountHome() {
    if (!memberPreviewInitialized) {
        // The account card remains available after leaving home.
        store.subscribe((_state, key) => {
            if (key === 'currentUsername' || key === 'isGuestMode') loadHomeMemberPreview();
        });
        memberPreviewInitialized = true;
    }
    loadHomeMemberPreview();
    resources.listen(document, 'visibilitychange', () => {
        if (document.visibilityState === 'visible') syncHomeClock();
    });
    return loadUrgentEvent();
}

export function unmountHome() {
    resources.dispose();
    homeRequest = homeSnapshot = null;
    homeRefreshResetTimer = null;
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
    today.textContent = weekLabel ? `${label} · ${weekLabel}` : label;
}

export function renderHomeState(kind, message, stale = false) {
    const states = {
        empty: { title: '暂无后续安排', message: '暂未查询到后续课程或考试。课表有变动时，可前往日程表更新。', icon: 'calendar', action: "openHomeShortcut('schedule')", button: stale ? '去更新课表' : '查看课表' },
        guest: { title: '登录后查看你的安排', message: '课程、考试和上课地点会显示在这里。', icon: 'calendar', action: 'showLoginModal()', button: '登录教务账号' },
        error: { title: '安排暂时未能读取', message: '请检查网络后重试。', icon: 'warning', action: 'refreshUrgentEvent()', button: '重试' },
    };
    const state = states[kind];
    return `<div class="home-state home-state-${kind}"${kind === 'error' ? ' role="alert"' : ''}>
        <span class="home-state-icon">${homeIcon(state.icon)}</span>
        <div><strong>${state.title}</strong><p>${escapeHtml(message || state.message)}</p>
        <button class="${kind === 'guest' ? 'btn-primary' : 'btn-secondary'}" type="button" onclick="${state.action}">${state.button}</button></div>
    </div>`;
}

export function formatHomeCourseClock(course,includeStartDate=true) {
    const start=chinaDateTime(course.start_at),end=chinaDateTime(course.end_at);
    if(!start || !end || start.slice(0,10)===end.slice(0,10))return course.time_range || course.time || '';
    const date=value=>`${start.slice(0,4)!==end.slice(0,4)?value.slice(0,4)+'年':''}${Number(value.slice(5,7))}月${Number(value.slice(8,10))}日`;
    return `${includeStartDate?date(start)+' ':''}${start.slice(11)} 至 ${date(end)} ${end.slice(11)}`;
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

function courseProgress(course) {
    const minutes = (Date.parse(course.end_at) - Date.parse(course.start_at)) / 60000;
    if (!(minutes > 0) || !Number.isFinite(course.remaining)) return '';
    return `<progress id="home-course-progress" aria-label="本节课进度" max="${minutes}" value="${Math.max(0, minutes - course.remaining)}"></progress>`;
}

function updateHomeProgress(left) {
    const bar = document.getElementById('home-course-progress');
    if (bar) bar.value = Math.max(0, bar.max - left);
}

function renderHomeExams({ next, upcoming_exams } = {}) {
    const section = document.getElementById('home-exams');
    const list = document.getElementById('home-exams-list');
    if (!section || !list) return;

    // The nearest exam already has its own reminder above the list.
    const todayStr = getCalendarChinaToday();
    const exams = Array.isArray(upcoming_exams) ? upcoming_exams.filter(exam => !(next?.type === 'exam'
        && exam.time === next.time && exam.title === next.title && exam.location === next.location)) : [];
    section.hidden = exams.length === 0;
    list.innerHTML = exams.map(exam => {
        const time = exam.time || '';
        const date = time.slice(0, 10);
        const clock = time.slice(11);
        const days = getBeijingDiffDays(date, todayStr);
        const dayBadge = formatRelativeDayBadge(days);
        const seatHtml = exam.seat ? `<span class="home-exam-seat">座位号 ${escapeHtml(exam.seat)}</span>` : '';
        return `<li class="home-agenda-item home-exam-item${examPriority(days)}">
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
let homeRefreshResetTimer = null;

function setHomeRefreshing(busy, { done = false } = {}) {
    const button = document.querySelector?.('#page-home .refresh-btn');
    if (!button) return;
    if (homeRefreshResetTimer) {
        resources.clearTimeout(homeRefreshResetTimer);
        homeRefreshResetTimer = null;
    }
    const label = busy ? '刷新中' : (done ? '已刷新' : '刷新提醒');
    button.setAttribute('aria-busy', String(busy));
    button.setAttribute('aria-disabled', String(busy));
    button.setAttribute('aria-label', label);
    button.classList?.toggle?.('is-refreshed', !busy && done);
    const text = button.querySelector('span');
    if (text) text.textContent = label;
    if (!busy && done) {
        homeRefreshResetTimer = resources.setTimeout(() => {
            homeRefreshResetTimer = null;
            setHomeRefreshing(false);
        }, 1800);
    }
}

function formatCacheSummary(data) {
    if (!data) return '';
    const today = getCalendarChinaToday();
    const stamp = value => {
        if (!value) return '暂无更新记录';
        const date = value.slice(0, 10);
        const label = date === today ? '今天' : homeDateLabel(date, today).split(' ')[0];
        return `${label} ${value.slice(11, 16)} 更新`;
    };
    const schedule = data.schedule_cache_stale ? '需更新' : stamp(data.schedule_cached_at);
    const exams = data.exams_cache_stale ? '需更新' : stamp(data.exams_cached_at);
    return schedule === exams ? `课表与考试 ${schedule}` : `课表 ${schedule} · 考试 ${exams}`;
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

function clearHomeReminder() {
    homeSnapshot = null;
    syncHomeClock = () => {};
    if (state.countdownTimer) resources.clearInterval(state.countdownTimer);
    state.countdownTimer = null;
    renderHomeDate();
    renderHomeExams();
    for (const id of ['home-followup', 'home-source']) {
        const block = document.getElementById(id);
        if (block) { block.hidden = true; block.textContent = ''; }
    }
}

export async function loadUrgentEvent({ manual = false } = {}) {
    const operation = resources.capture();
    const generation = state.academicCacheGeneration;
    const username = state.currentUsername;
    const day = getCalendarChinaToday();
    // Never retain another account's reminders or yesterday's relative times.
    const matches = entry => entry && entry.generation === generation && entry.username === username
        && entry.day === day && !state.isGuestMode;
    if (matches(homeRequest)) return;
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
        return;
    }

    const request = { generation, username, day };
    homeRequest = request;
    let refreshSucceeded = false;
    const isCurrent = () => homeRequest === request && generation === state.academicCacheGeneration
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
    };
    setHomeRefreshing(true);
    if (!retain) contentDiv.innerHTML = '<div class="home-events-loading" role="status" aria-label="正在读取课程和考试安排"><span></span><span></span><p>正在读取安排…</p></div>';

    try {
        const response = await operation.wait(resources.fetch('/api/urgent_event', {
            headers: {
                'X-Device-ID': getDeviceId()
            }
        }));
        const data = await operation.wait(response.json());
        if (!isCurrent()) return;
        if (day !== getCalendarChinaToday()) return loadUrgentEvent({ manual });

        if (data.success && data.event) {
            updateScheduleTimeline(data.event.is_freshman);
            displayUrgentEvent(data.event);
            homeSnapshot = request;
            refreshSucceeded = true;
            const staleParts = [];
            if (data.event.schedule_cache_stale) staleParts.push('更新课程表');
            if (data.event.exams_cache_stale) staleParts.push('更新考试安排');
            if (data.event.semester_start_invalid) staleParts.push('联系管理员校正学期起始日期');
            if (staleParts.length && typeof document.createElement === 'function') {
                const notice = document.createElement('div');
                notice.className = data.event.semester_start_invalid
                    ? 'calendar-cache-notice'
                    : 'calendar-cache-notice is-actionable';
                notice.setAttribute('role', 'status');
                const copy = document.createElement('p');
                copy.textContent = data.event.semester_start_invalid
                    ? '后台学期起始日期无效，请联系管理员校正后再查看或导出日程。'
                    : `后台已切换学期，请更新对应数据后查看本学期日程（${staleParts.join('、')}）。`;
                notice.appendChild(copy);
                if (!data.event.semester_start_invalid) {
                    const actions = document.createElement('div');
                    actions.className = 'calendar-cache-actions';
                    if (data.event.schedule_cache_stale) {
                        const btn = document.createElement('button');
                        btn.type = 'button';
                        btn.className = 'btn-secondary';
                        btn.textContent = '去更新课表';
                        btn.setAttribute('onclick', "openHomeShortcut('schedule')");
                        actions.appendChild(btn);
                    }
                    if (data.event.exams_cache_stale) {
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
            if (manual) showHomeRefreshReceipt(data.event);
        } else if (data.success) {
            clearHomeReminder();
            updateScheduleTimeline(data.is_freshman);
            contentDiv.innerHTML = renderHomeState('empty');
            refreshSucceeded = true;
            if (manual) showHomeRefreshReceipt(null);
        } else {
            reportError(data.message || '查询失败，请重试。');
        }
    } catch (error) {
        if (error?.name === 'AbortError') return;
        if (!isCurrent()) return;
        if (day !== getCalendarChinaToday()) return loadUrgentEvent({ manual });
        console.error('加载紧急事件失败:', error);
        reportError('请检查网络后重试。');
    } finally {
        if (homeRequest === request) {
            homeRequest = null;
            setHomeRefreshing(false, { done: manual && refreshSucceeded });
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
        && !(data.next?.type === 'class' && item.start_at === data.next.start_at && item.title === data.next.title));
    list.hidden = !later.length;
    list.innerHTML = later.length ? `<h2>${escapeHtml(data.upcoming_label || '后续课程')}</h2>
        <ol class="home-agenda-list">${later.slice(0, 3).map(item => `<li class="followup-item">
            <time>${escapeHtml(item.time)}</time><strong>${escapeHtml(item.title)}</strong>
            <span>${escapeHtml(item.location || '地点待确认')}</span></li>`).join('')}</ol>` : '';
    const summary = formatCacheSummary(data);
    source.hidden = false;
    source.innerHTML = `<span>${escapeHtml(summary)}</span>
        <div>${data.current || data.next ? `<button type="button" onclick="openHomeShortcut('schedule')">${data.schedule_cache_stale ? '去更新课表' : '查看课表'}</button>` : ''}
        ${document.getElementById('home-exams')?.hidden ? `<button type="button" onclick="openHomeShortcut('exams')">${data.exams_cache_stale ? '去更新考试' : '全部考试'}</button>` : ''}</div>`;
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
        return next?.start_at && next.end_at ? formatHomeCourseClock(next,false) : next?.time_range || t;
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

    // 正在进行的课程（保留倒计时）
    if (current) {
        html += `
            <div class="event-card event-card-current is-clickable" role="button" tabindex="0" data-home-shortcut="schedule" onclick="openHomeShortcut('schedule')" onkeydown="if(event.key==='Enter'||event.key===' '){event.preventDefault();openHomeShortcut('schedule');}">
                <div class="event-main">
                    <div class="event-type"><span class="event-badge is-live"><span class="event-live-dot" aria-hidden="true"></span>正在上课</span></div>
                    <div class="event-title">${escapeHtml(current.title)}</div>
                    <div class="event-facts">
                        <span class="event-location">${homeIcon('pin')}<span>${escapeHtml(current.location || '地点待确认')}</span></span>
                        <span class="event-time">${homeIcon('clock')}<span>${escapeHtml(formatHomeCourseClock(current))}</span></span>
                        <span class="event-card-hint" aria-hidden="true">查看日程 ›</span>
                    </div>
                </div>
                <div class="event-countdown-box is-live">
                    <div class="countdown" id="current-remaining">${escapeHtml(String(current.remaining))}分钟</div>
                    <div class="countdown-label">后下课</div>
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
            <div class="event-card${current ? ' event-card-next' : ' event-card-upcoming'}${isExam ? ' event-card-exam' + examPriority(days) : ''} is-clickable" role="button" tabindex="0" data-home-shortcut="${targetPage}" onclick="openHomeShortcut('${targetPage}')" onkeydown="if(event.key==='Enter'||event.key===' '){event.preventDefault();openHomeShortcut('${targetPage}');}">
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
        html = renderHomeState('empty', '', eventData.schedule_cache_stale);
    }

    contentDiv.innerHTML = html;

    // A single clock handles both countdowns and day changes, even on empty days.
    const currentEnd = current ? Date.now() + Number(current.remaining) * 60000 : null;
    const nextStart = nextIsToday && next.countdown != null ? Date.now() + Number(next.countdown) * 60000 : null;
    syncHomeClock = () => {
        const now = Date.now();
        if (todayStr !== getCalendarChinaToday() || (currentEnd && now >= currentEnd) || (nextStart && now >= nextStart)) {
            resources.clearInterval(state.countdownTimer);
            state.countdownTimer = null;
            syncHomeClock = () => {};
            // Invalidate any refresh started before the transition.
            homeRequest = homeSnapshot = null;
            loadUrgentEvent();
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
            popoverMember.textContent = expireDate ? `${typeName} · 有效期至 ${expireDate}` : `${typeName}生效中`;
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
            moreMember.textContent = expireDate ? `${typeName} · 至 ${expireDate}` : typeName;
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
            stripTitle.textContent = expired ? '续费会员 · 3 元 / 180 天' : '开通会员 · 3 元 / 180 天';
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
    return loadUrgentEvent({ manual: true });
}
