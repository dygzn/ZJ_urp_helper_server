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
    return loadUrgentEvent();
}

export function unmountHome() {
    resources.dispose();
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

export function renderHomeState(kind, message) {
    const states = {
        empty: { title: '暂无后续安排', message: '暂未查询到后续课程或考试。课表有变动时，可前往日程表更新。', icon: 'calendar', action: "openHomeShortcut('schedule')", button: '查看课表' },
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

export function renderHomeOverviewSummary(eventData = null, mode = 'ready') {
    const container = document.getElementById('home-overview-summary');
    if (!container) return;

    if (mode === 'guest') {
        container.innerHTML = '<span class="overview-pill">登录后同步今日课表与考试提醒</span>';
        return;
    }
    if (mode === 'loading') {
        container.innerHTML = '<span class="overview-pill">正在读取课务安排…</span>';
        return;
    }
    if (mode === 'error') {
        container.innerHTML = '<span class="overview-pill is-warning">安排暂时未能读取</span>';
        return;
    }
    if (mode === 'empty') {
        container.innerHTML = '<span class="overview-pill">近期暂无课程或考试安排</span>';
        return;
    }

    const pills = [];
    if (eventData?.current) {
        pills.push('<span class="overview-pill is-live">正在上课</span>');
    }
    const courses = Array.isArray(eventData?.upcoming) ? eventData.upcoming : [];
    const label = eventData?.upcoming_label || '今日安排';
    if (courses.length > 0) {
        pills.push(label.includes('今日')
            ? `<span class="overview-pill">今日剩余 ${courses.length} 节课</span>`
            : `<span class="overview-pill">${escapeHtml(label)} ${courses.length} 节课</span>`);
    } else if (!eventData?.current) {
        pills.push('<span class="overview-pill">今日暂无剩余课程</span>');
    }

    const rawExams = Array.isArray(eventData?.upcoming_exams) ? eventData.upcoming_exams : [];
    const nextExam = eventData?.next?.type === 'exam' ? eventData.next : null;
    const hasNextInList = nextExam && rawExams.some(exam =>
        exam.time === nextExam.time && exam.title === nextExam.title && exam.location === nextExam.location);
    const examCount = rawExams.length + (nextExam && !hasNextInList ? 1 : 0);
    if (examCount > 0) {
        pills.push(`<button type="button" class="overview-pill is-exam" onclick="openHomeShortcut('exams')">近期 ${examCount} 场考试 ›</button>`);
    }

    container.innerHTML = pills.length ? pills.join('') : '<span class="overview-pill">近期暂无课程或考试安排</span>';
}

export function renderHomeAgenda(eventData) {
    const content = document.getElementById('home-agenda-content');
    const title = document.getElementById('home-agenda-title');
    if (!content) return;
    if (title) title.textContent = eventData.upcoming_label || '今日安排';
    const courses = Array.isArray(eventData.upcoming) ? eventData.upcoming : [];
    content.innerHTML = courses.length
        ? '<ol class="home-agenda-list">' + courses.map(course => `<li class="home-agenda-item${course.status === 'current' ? ' is-current' : ''}">
            <time>${escapeHtml(formatHomeCourseClock(course) || '时间待定')}</time>
            <div><strong>${escapeHtml(course.title || '课程')}</strong><span class="home-agenda-location">${escapeHtml(course.location || '上课地点待确认')}</span></div>
            <span class="home-agenda-status">${course.status === 'current' ? '进行中' : '待上课'}</span>
        </li>`).join('') + '</ol>'
        : '<div class="home-agenda-empty"><p>暂无后续课程。考试时间和考场可从「考试安排」查看。</p></div>';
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
        const dayBadge = formatRelativeDayBadge(getBeijingDiffDays(date, todayStr));
        const seatHtml = exam.seat ? `<span class="home-exam-seat">座位号 ${escapeHtml(exam.seat)}</span>` : '';
        return `<li class="home-agenda-item home-exam-item">
            <time>${escapeHtml(date)}${clock ? `<br>${escapeHtml(clock)}` : ''}${dayBadge ? `<span class="home-exam-days">${escapeHtml(dayBadge)}</span>` : ''}</time>
            <div><strong>${escapeHtml(exam.title)}</strong>${exam.location ? `<span class="home-agenda-location">${escapeHtml(exam.location)}</span>` : ''}</div>
            ${seatHtml}
        </li>`;
    }).join('');
}

export async function loadUrgentEvent() {
    const operation = resources.capture();
    const generation = state.academicCacheGeneration;

    const contentDiv = document.getElementById('urgent-content');
    const agenda = document.getElementById('home-agenda-content');
    renderHomeDate();
    renderHomeExams();
    if (state.countdownTimer) resources.clearInterval(state.countdownTimer);
    if (state.nextCountdownTimer) resources.clearInterval(state.nextCountdownTimer);
    state.countdownTimer = state.nextCountdownTimer = null;

    if (state.isGuestMode) {
        renderHomeOverviewSummary(null, 'guest');
        contentDiv.innerHTML = renderHomeState('guest');
        if (agenda) agenda.innerHTML = '<div class="home-agenda-empty"><p>登录后，这里会展示当天剩余课程或下一个有课日的课程。</p></div>';
        return;
    }

    renderHomeOverviewSummary(null, 'loading');
    contentDiv.innerHTML = '<div class="home-events-loading" role="status" aria-label="正在读取课程和考试安排"><span></span><span></span><p>正在读取安排…</p></div>';
    if (agenda) agenda.innerHTML = '<div class="loading">正在读取课程安排…</div>';

    try {
        const response = await operation.wait(resources.fetch('/api/urgent_event', {
            headers: {
                'X-Device-ID': getDeviceId()
            }
        }));
        const data = await operation.wait(response.json());
        if (generation !== state.academicCacheGeneration || state.isGuestMode) return;

        if (data.success && data.event) {
            updateScheduleTimeline(data.event.is_freshman);
            displayUrgentEvent(data.event);
            const staleParts = [];
            if (data.event.schedule_cache_stale) staleParts.push('更新课程表');
            if (data.event.exams_cache_stale) staleParts.push('更新考试安排');
            if (data.event.semester_start_invalid) staleParts.push('联系管理员校正学期起始日期');
            if (staleParts.length) {
                const notice = document.createElement('p');
                notice.className = 'calendar-cache-notice';
                notice.textContent = data.event.semester_start_invalid
                    ? '后台学期起始日期无效，请联系管理员校正后再查看或导出日程。'
                    : `后台已切换学期，请到对应页面${staleParts.join('、')}后查看日程。`;
                contentDiv.prepend(notice);
            }
        } else if (data.success) {
            updateScheduleTimeline(data.is_freshman);
            renderHomeOverviewSummary(null, 'empty');
            contentDiv.innerHTML = renderHomeState('empty');
            renderHomeAgenda({});
        } else {
            renderHomeOverviewSummary(null, 'error');
            contentDiv.innerHTML = renderHomeState('error', data.message || '查询失败，请重试。');
            if (agenda) agenda.innerHTML = '<div class="home-agenda-empty"><p class="home-query-error">课程安排未能读取。</p><button class="btn-secondary" type="button" onclick="refreshUrgentEvent()" style="margin-top:10px;">重试</button></div>';
        }
    } catch (error) {
        if (error?.name === 'AbortError') return;
        if (generation !== state.academicCacheGeneration || state.isGuestMode) return;
        console.error('加载紧急事件失败:', error);
        renderHomeOverviewSummary(null, 'error');
        contentDiv.innerHTML = renderHomeState('error', '加载失败，请检查网络后重试。');
        if (agenda) agenda.innerHTML = '<div class="home-agenda-empty"><p class="home-query-error">课程安排未能读取，请检查网络后重试。</p><button class="btn-secondary" type="button" onclick="refreshUrgentEvent()" style="margin-top:10px;">重试</button></div>';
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

export function displayUrgentEvent(eventData) {
    const contentDiv = document.getElementById('urgent-content');
    renderHomeDate(eventData);
    renderHomeAgenda(eventData);
    renderHomeExams(eventData);
    const hasAnyOverview = Boolean(eventData?.current || eventData?.next || eventData?.upcoming?.length || eventData?.upcoming_exams?.length);
    renderHomeOverviewSummary(eventData, hasAnyOverview ? 'ready' : 'empty');

    if (state.countdownTimer) {
        resources.clearInterval(state.countdownTimer);
        state.countdownTimer = null;
    }
    if (state.nextCountdownTimer) {
        resources.clearInterval(state.nextCountdownTimer);
        state.nextCountdownTimer = null;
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
        const eventDate = new Date(datePart + 'T00:00:00Z');
        const diffDays = getBeijingDiffDays(datePart, todayStr);
        const dayNames = ['周日', '周一', '周二', '周三', '周四', '周五', '周六'];
        const dayName = dayNames[eventDate.getUTCDay()];

        if (diffDays === 0) return `今天 ${startTime}`;
        if (diffDays === 1) return `明天 ${startTime}`;
        if (diffDays === 2) return `后天 ${startTime}`;
        if (diffDays != null && diffDays <= 6) return `${dayName} ${startTime}`;
        if (diffDays != null && diffDays <= 13) return `下周${dayName.slice(1)} ${startTime}`;
        const m = eventDate.getUTCMonth() + 1;
        const d = eventDate.getUTCDate();
        return `${m}月${d}日 ${startTime}`;
    }

    const nextDateStr = next ? parseDateStr(next.time) : null;
    const nextIsToday = nextDateStr === todayStr;
    let html = '';

    if (!current && next && !nextIsToday) {
        html += '<p class="rest-message">今天暂无后续安排，下面是下一项提醒。</p>';
    }

    // 正在进行的课程（保留倒计时）
    if (current) {
        html += `
            <div class="event-card event-card-current">
                <div class="event-main">
                    <div class="event-type"><span class="event-badge is-live"><span class="event-live-dot" aria-hidden="true"></span>正在上课</span></div>
                    <div class="event-title">${escapeHtml(current.title)}</div>
                    <div class="event-facts">
                        <span class="event-location">${homeIcon('pin')}<span>${escapeHtml(current.location || '地点待确认')}</span></span>
                        <span class="event-time">${homeIcon('clock')}<span>${escapeHtml(formatHomeCourseClock(current))}</span></span>
                    </div>
                </div>
                <div class="event-countdown-box is-live">
                    <div class="countdown" id="current-remaining">${current.remaining}分钟</div>
                    <div class="countdown-label">后下课</div>
                </div>
            </div>
        `;
    }

    // 下一个事件
    if (next) {
        const isExam = next.type === 'exam';
        const typeText = isExam ? '下一场考试' : '下一节课';
        const seatHtml = next.seat ? `<span class="event-seat">座位号 ${escapeHtml(next.seat)}</span>` : '';
        const timeLabel = getTimeLabel(next.time);
        const dayBadge = formatRelativeDayBadge(getBeijingDiffDays(nextDateStr, todayStr));
        let countdownBoxHtml = '';
        if (nextIsToday && next.countdown != null) {
            const urgent = next.countdown <= 10;
            countdownBoxHtml = `<div class="event-countdown-box${isExam ? ' is-exam' : ''}${urgent ? ' is-urgent' : ''}">
                <div class="countdown${urgent ? ' countdown-urgent' : ''}" id="next-remaining">${formatMinutes(next.countdown)}</div>
                <div class="countdown-label">${isExam ? '后考试' : '后上课'}</div>
            </div>`;
        } else if (dayBadge) {
            countdownBoxHtml = `<div class="event-countdown-box is-future${isExam ? ' is-exam' : ''}">
                <div class="countdown">${escapeHtml(dayBadge)}</div>
                <div class="countdown-label">${isExam ? '考试' : '上课'}</div>
            </div>`;
        }

        html += `
            <div class="event-card${current ? ' event-card-next' : ' event-card-upcoming'}${isExam ? ' event-card-exam' : ''}">
                <div class="event-main">
                    <div class="event-type"><span class="event-badge${isExam ? ' is-exam' : ''}">${homeIcon(isExam ? 'exam' : 'calendar')}<span>${typeText}</span></span></div>
                    <div class="event-title">${escapeHtml(next.title)}</div>
                    <div class="event-facts">
                        <span class="event-location">${homeIcon('pin')}<span>${escapeHtml(next.location || '地点待确认')}</span></span>
                        ${seatHtml}
                        <span class="event-time-label">${homeIcon('clock')}<span>${escapeHtml(timeLabel)}</span></span>
                    </div>
                </div>
                ${countdownBoxHtml}
            </div>
        `;
    } else if (!current) {
        html = renderHomeState('empty');
    }

    contentDiv.innerHTML = html;

    // 正在进行中的课程倒计时（按真实截止时间校准，避免后台休眠漂移）
    if (current) {
        const currentEndAt = Date.now() + Number(current.remaining) * 60000;
        const syncCurrentRemaining = () => {
            const left = Math.ceil((currentEndAt - Date.now()) / 60000);
            const el = document.getElementById('current-remaining');
            if (!el || left <= 0) {
                resources.clearInterval(state.countdownTimer);
                state.countdownTimer = null;
                loadUrgentEvent();
                return;
            }
            el.textContent = `${left}分钟`;
        };
        state.countdownTimer = resources.setInterval(syncCurrentRemaining, 30000);
        if (typeof document.addEventListener === 'function') {
            resources.listen(document, 'visibilitychange', () => {
                if (document.visibilityState === 'visible') syncCurrentRemaining();
            });
        }
    }

    // 下一节课倒计时（按真实开始时间校准）
    if (next && nextIsToday && next.countdown != null) {
        const nextStartAt = Date.now() + Number(next.countdown) * 60000;
        const syncNextRemaining = () => {
            const left = Math.ceil((nextStartAt - Date.now()) / 60000);
            const el = document.getElementById('next-remaining');
            if (!el || left <= 0) {
                resources.clearInterval(state.nextCountdownTimer);
                state.nextCountdownTimer = null;
                loadUrgentEvent();
                return;
            }
            el.textContent = formatMinutes(left);
            if (left <= 10) {
                el.classList.add('countdown-urgent');
                el.closest('.event-countdown-box')?.classList.add('is-urgent');
            }
        };
        state.nextCountdownTimer = resources.setInterval(syncNextRemaining, 30000);
        if (typeof document.addEventListener === 'function') {
            resources.listen(document, 'visibilitychange', () => {
                if (document.visibilityState === 'visible') syncNextRemaining();
            });
        }
    }
}

export function applyMemberPreviewUi(memberData) {
    const isGuest = Boolean(state.isGuestMode || !state.currentUsername);
    const active = Boolean(!isGuest && memberData?.is_member);
    const expired = Boolean(!isGuest && !active && memberData?.is_expired && memberData?.expire_time);
    const typeMap = { basic: '初级会员', advanced: '高级会员' };
    const typeName = typeMap[memberData?.member_type] || '会员';
    const expireDate = memberData?.expire_time ? String(memberData.expire_time).slice(0, 10) : '';

    const banner = document.getElementById('home-member-banner');
    const title = document.getElementById('home-member-title');
    const desc = document.getElementById('home-member-desc');
    const cta = document.getElementById('home-member-cta');
    const proGroup = document.querySelector('.home-pro-group');
    const morePage = document.getElementById('page-more');

    if (banner) banner.classList.toggle('is-active-member', active);
    if (proGroup) proGroup.classList.toggle('is-member-unlocked', active);
    if (morePage) morePage.classList.toggle('is-member-unlocked', active);

    document.querySelectorAll('.home-feature-badge').forEach(badge => {
        badge.textContent = active ? '已解锁' : '会员';
    });

    if (title && desc && cta) {
        if (active) {
            title.textContent = expireDate ? `${typeName}生效中 · 有效期至 ${expireDate}` : `${typeName}生效中`;
            desc.textContent = '会员功能已解锁，邀请同学可享返佣';
            cta.textContent = '续费 / 返佣';
        } else if (expired) {
            title.textContent = `会员已于 ${expireDate} 到期`;
            desc.textContent = '续费后可继续使用会员功能';
            cta.textContent = '立即续费';
        } else {
            title.textContent = '初级会员 3 元 / 半年，解锁以上实用功能';
            desc.textContent = '开通即用、续费顺延，邀请同学还可赚返佣';
            cta.textContent = '开通会员';
        }
        cta.classList.toggle('btn-primary', !active);
        cta.classList.toggle('btn-secondary', active);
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
            stripTitle.textContent = expired ? '续费会员 · 3 元 / 半年' : '开通会员 · 3 元 / 半年';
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
    loadHomeMemberPreview();
    loadUrgentEvent();
}
