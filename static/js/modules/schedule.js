import { exactCoursesForWeek, courseClockLabel, slotDate, hasCourseTimeConflict } from './schedule-time.js';
import { loadStudyWeek, studySegments } from './study-plan.js';
import { mountStudyDetail } from './study-detail.js';
import { mountScheduleViews } from './schedule-views.js';
import { pageResources } from './lifecycle.js';
import { currentSemesterStartValue } from './calendar.js';
import { readCalendarSnapshot } from './calendar-snapshot.js';
import { closeUiModal, openUiModal, showUiToast } from './ui.js';
import { SCHEDULE_MAX_WEEK, SCHEDULE_MIN_WEEK, animateScheduleHeight, animateScheduleSwipeTo, cancelScheduleTransition, ensureScheduleSwipePanels, getScheduleDataSource, getSchedulePanelElements, getScheduleSwipeElements, getScheduleSwipeWidth, getScheduleWeekPayload, initScheduleSwipe, resetScheduleSwipeGesture, scheduleSwipeGesture, setScheduleSwipeTransform } from './schedule-gestures.js';
import { state } from './store.js';
import { getDeviceId, rememberBoundUsername } from './auth.js';
const resources = pageResources('schedule');
let studyRenderId = 0;
let scheduleViews = null;

export function returnToCurrentScheduleWeek() {
    const start = currentSemesterStartValue();
    if (!start) {
        showUiToast('学期日期待确认，暂时无法定位本周', 'info');
        return;
    }
    const elapsed = Date.parse(`${getCalendarChinaToday()}T00:00:00Z`) - Date.parse(`${start}T00:00:00Z`);
    const week = Math.floor(elapsed / (7 * 86400000)) + 1;
    if (week < SCHEDULE_MIN_WEEK || week > SCHEDULE_MAX_WEEK) {
        showUiToast('当前日期不在本学期课表范围内', 'info');
        return;
    }
    jumpToWeek(week);
}

export const PERIOD_TIMES_DEFAULT = [
    { start: '08:20', end: '09:05' }, { start: '09:15', end: '10:00' },
    { start: '10:15', end: '11:00' }, { start: '11:10', end: '11:55' },
    { start: '14:10', end: '14:55' }, { start: '15:05', end: '15:50' },
    { start: '16:05', end: '16:50' }, { start: '17:00', end: '17:45' },
    { start: '19:00', end: '19:45' }, { start: '19:55', end: '20:40' },
];

export const PERIOD_TIMES_FRESHMAN = [
    { start: '08:00', end: '08:45' }, { start: '08:55', end: '09:40' },
    { start: '09:55', end: '10:40' }, { start: '10:50', end: '11:35' },
    { start: '13:30', end: '14:15' }, { start: '14:25', end: '15:10' },
    { start: '15:25', end: '16:10' }, { start: '16:20', end: '17:05' },
    { start: '18:30', end: '19:15' }, { start: '19:25', end: '20:10' },
];

export function updateScheduleTimeline(isFreshman, root = document) {
    state.userIsFreshman = !!isFreshman;
    const times = isFreshman ? PERIOD_TIMES_FRESHMAN : PERIOD_TIMES_DEFAULT;
    root.querySelectorAll('.timeline-item').forEach((item, index) => {
        const i = index % times.length;
        item.querySelector('.timeline-time-start').textContent = times[i].start;
        item.querySelector('.timeline-time-end').textContent = times[i].end;
        if (i % 2) return;
        let pair = item.querySelector('.timeline-pair');
        if (!pair) {
            pair = document.createElement('span');
            pair.className = 'timeline-pair';
            item.append(pair);
        }
        pair.innerHTML = `<b>${i+1}–${i+2}</b><span>${times[i].start}</span><span>${times[i+1].end}</span>`;
    });
}

export async function showHistoricalSchedule() {
    const operation = resources.capture();
    const modal = document.getElementById('historical-schedule-modal');
    if (!modal) return;

    openUiModal(modal);
    await operation.wait(loadHistoricalSchedule());
}

export function closeHistoricalSchedule() {
    const modal = document.getElementById('historical-schedule-modal');
    closeUiModal(modal);
}

export async function loadHistoricalSchedule(semester = '') {
    const operation = resources.capture();
    const body = document.getElementById('historical-schedule-body');
    const select = document.getElementById('historical-semester-select');
    if (!body || !select) return;

    const requestId = ++state.historicalScheduleRequestId;
    body.innerHTML = '<div class="loading">加载中...</div>';
    select.disabled = true;

    const url = semester
        ? `/api/historical_schedule?semester=${encodeURIComponent(semester)}`
        : '/api/historical_schedule';

    try {
        const response = await operation.wait(resources.fetch(url, {
            headers: { 'X-Device-ID': getDeviceId() }
        }));
        const data = await operation.wait(response.json());
        if (requestId !== state.historicalScheduleRequestId) return;

        if (!data.success || !data.data) {
            body.innerHTML = `<p class="historical-schedule-empty">${escapeHtml(data.message || '历年课表加载失败')}</p>`;
            return;
        }

        const semesters = Array.isArray(data.data.semesters) ? data.data.semesters : [];
        select.innerHTML = semesters.length
            ? semesters.map(option => `<option value="${escapeHtml(option.value)}">${escapeHtml(option.label || option.value)}</option>`).join('')
            : '<option value="">暂无可选学期</option>';
        select.disabled = semesters.length === 0;
        if (data.data.semester && semesters.some(option => option.value === data.data.semester)) {
            select.value = data.data.semester;
        }

        renderHistoricalSchedule(data.data.courses || []);
    } catch (error) {
        if (error?.name === 'AbortError') return;
        if (requestId !== state.historicalScheduleRequestId) return;
        console.error('加载历年课表失败:', error);
        body.innerHTML = '<p class="historical-schedule-empty">加载失败，请检查网络连接</p>';
    }
}

export function renderHistoricalSchedule(courses) {
    const body = document.getElementById('historical-schedule-body');
    if (!body) return;

    if (!Array.isArray(courses) || courses.length === 0) {
        body.innerHTML = '<p class="historical-schedule-empty">该学期暂无课程</p>';
        return;
    }

    body.innerHTML = buildHistoricalScheduleGridHtml(courses);
}

export async function updateScheduleData(event) {
    const operation = resources.capture();
    const generation = state.academicCacheGeneration;
    const btn = event?.currentTarget || event?.target || document.getElementById('update-schedule-btn');
    if (!btn || btn.disabled) return;
    const label = btn.querySelector?.('span') || btn;
    const originalText = label.textContent;

    btn.disabled = true;
    label.textContent = '更新中…';
    showUiToast('正在更新课表…', 'info');

    try {
        const response = await operation.wait(resources.api.request('/api/update_schedule', { method: 'POST', timeout: 60000 }));
        const data = await operation.wait(response.json());
        if (generation !== state.academicCacheGeneration) return;

        if (data.success) {
            showUiToast('课程表更新成功', 'success');
            state.cachedSchedule = null;  // 清除缓存，重新拉取
            await loadSchedule(state.currentWeek, true);
        } else {
            showUiToast(data.message || '更新失败', 'error');
        }
    } catch (error) {
        if (error?.name === 'AbortError') return;
        if (generation !== state.academicCacheGeneration) return;
        console.error('更新课程表失败:', error);
        showUiToast('更新课程表失败，学校可能暂未开放查询', 'error');
    } finally {
        btn.disabled = false;
        label.textContent = originalText;
    }
}

export function resetScheduleDisplay() {
    studyRenderId++;
    state.currentScheduleMap.clear();
    scheduleViews?.setStatus('error');
    state.scheduleHeightAnimation?.cancel();
    state.scheduleHeightAnimation = null;
    resetScheduleSwipeGesture();
    const swipe = ensureScheduleSwipePanels();
    const panels = swipe?.panels || [document.querySelector('.schedule-week-panel')].filter(Boolean);

    panels.forEach(panel => {
        const { scheduleDays, scheduleGrid, scheduleHeader } = getSchedulePanelElements(panel);
        if (!scheduleDays || !scheduleGrid || !scheduleHeader) return;
        scheduleDays.innerHTML = '';
        const unplaced = panel.querySelector('.schedule-unplaced-exams');
        if (unplaced) { unplaced.innerHTML = ''; unplaced.hidden = true; }
        panel.querySelectorAll('[data-schedule-date]').forEach(el => { el.textContent = ''; });
        panel.querySelectorAll('.schedule-day-today').forEach(el => el.classList.remove('schedule-day-today'));
        scheduleGrid.classList.remove('has-evening');
        setScheduleWeekendVisibility(false, scheduleGrid, scheduleHeader);
    });
    if (swipe) {
        swipe.track.classList.remove('is-dragging', 'is-animating', 'is-changing');
        swipe.viewport.classList.remove('is-swiping', 'is-settling');
        swipe.panels.forEach(panel => panel.classList.remove('is-swipe-target'));
        setScheduleSwipeTransform(0);
    }
}

export function refreshScheduleDisplay(week = null) {
    state.cachedSchedule = null;
    return loadSchedule(week);
}

export async function loadSchedule(week = null, autoFetched = false) {
    const operation = resources.capture();
    const request = resources.api.beginRequest('schedule');
    let generation = state.academicCacheGeneration;
    const useActualWeek = week === null;
    const messageDiv = document.getElementById('schedule-message');

    // 根据学期开始日期算出实际当前周
    function calcActualWeek() {
        const activeStart = currentSemesterStartValue();
        if (!activeStart) return null;
        const today = getCalendarChinaToday();
        const diffDays = (Date.parse(`${today}T00:00:00Z`) - Date.parse(`${activeStart}T00:00:00Z`)) / 86400000;
        if (diffDays < 0) return 1;
        return Math.min(Math.floor(diffDays / 7) + 1, 25);
    }

    // 没有指定周次时：优先用实际当前周，否则降级到上次记录
    if (week === null) {
        week = calcActualWeek() ?? state.currentWeek;
    }

    // 辅助函数：显示提示消息
    function showMessage(text, isError = false) {
        messageDiv.textContent = text;
        messageDiv.className = 'schedule-message' + (isError ? ' schedule-message-error' : '');
        messageDiv.style.display = 'block';
    }

    function hideMessage() {
        messageDiv.style.display = 'none';
    }

    // 从缓存渲染指定周次
    function renderFromCache(allSchedule, w) {
        w = scheduleViews?.requestedWeek ?? w;
        state.currentWeek = w;
        try { localStorage.setItem('current_week', w); } catch {}

        const weekStr = String(w);
        const courses = allSchedule[weekStr];
        const weekData = courses?.length ? { [weekStr]: courses } : {};
        const hasExams = state.cachedScheduleExams.some(exam => Number(exam.week) === Number(w));
        hideMessage();
        displaySchedule(weekData);
        if (state.scheduleReference) {
            const { label, semester, reason } = state.scheduleReference;
            const term = label || semester;
            const note = reason === 'different_semester' ? '来源为其他学期'
                : reason === 'unknown_semester' ? '学期未确认' : '上课周次未提供';
            showMessage(`${term ? term + ' ' : ''}历年课表参考（${note}）${state.scheduleExamsStale ? '，考试安排待更新。' : ''}`);
        } else if (courses?.length || hasExams) {
            if (!currentSemesterStartValue()) {
                showMessage('学期起始日期待核对，请管理员在后台设置后刷新显示。');
            } else if (state.scheduleExamsStale) {
                showMessage('考试缓存属于旧学期，请在“考试安排”中点击“更新考试”。');
            }
        }
    }

    // 如果有缓存，直接从缓存渲染
    if (state.cachedSchedule) {
        renderFromCache(state.cachedSchedule, week);
        return;
    }

    // 重新进入页面时先向服务器确认当前绑定和整学期数据版本。
    scheduleViews?.setStatus('loading');
    try {
        const data = await operation.wait(readCalendarSnapshot(resources, request, '/api/schedule', autoFetched));
        if (!request.isCurrent() || generation !== state.academicCacheGeneration) return;

        if (data.success && data.account && data.account !== state.currentUsername) {
            state.currentUsername = data.account;
            rememberBoundUsername(state.currentUsername);
            generation = state.academicCacheGeneration;
            document.getElementById('sidebar-username').textContent = state.temporarySessionExpiresAt
                ? `${state.currentUsername} · 临时` : state.currentUsername;
        }
        if (data.success && data.data) {
            const reference = data.data?.schedule_reference;
            state.scheduleReference = reference?.courses?.length ? reference : null;
            // 教务的课表和考试各有自己的学期标记，不能互相覆盖。
            state.scheduleExamsStale = !!data.data.exams_cache_stale;
            state.cachedScheduleExams = !state.scheduleExamsStale && Array.isArray(data.data.exams) ? data.data.exams : [];
            if (typeof data.data.is_freshman === 'boolean') state.userIsFreshman = data.data.is_freshman;
        }
        if (data.success && data.data?.cache_stale && !state.scheduleReference) {
            resetScheduleDisplay();
            state.cachedSchedule = null;
            if (data.data.semester_start) state.semesterStart = new Date(data.data.semester_start + 'T00:00:00');
            state.currentWeek = useActualWeek ? calcActualWeek() ?? week : week;
            displaySchedule({});
            showMessage('后台已切换学期，请点击“更新课表”获取本学期课程后再查看或导出。', true);
            scheduleViews?.setStatus('error');
            return;
        }

        if (data.success && data.data) {
            const schedule = data.data.schedule || {};
            const hasData = Object.keys(schedule).length > 0;

            if (data.data.semester_start) {
                state.semesterStart = new Date(data.data.semester_start + 'T00:00:00');
                // API 返回后重新算一次，覆盖之前的降级值
                if (useActualWeek) {
                    week = calcActualWeek() ?? week;
                }
            }

            const scheduleCached = data.data.schedule_cached;
            const hasCachedSchedule = hasData || !!state.scheduleReference
                || scheduleCached === true
                || (scheduleCached !== false && state.cachedScheduleExams.length > 0);
            if (hasCachedSchedule || autoFetched) {
                state.cachedSchedule = schedule;
                renderFromCache(schedule, week);
            } else {
                // 没有缓存数据，自动从教务系统获取
                resetScheduleDisplay();
                renderFromCache({}, week);
                scheduleViews?.setStatus('loading');
                showMessage('正在从教务系统获取课表...');
                try {
                    const updateResp = await operation.wait(resources.api.request('/api/update_schedule', {
                        method: 'POST', signal: request.signal, timeout: 60000,
                    }));
                    const updateData = await operation.wait(updateResp.json());
                    if (!request.isCurrent() || generation !== state.academicCacheGeneration) return;
                    if (updateData.success) {
                        state.cachedSchedule = null;
                        return loadSchedule(week, true);
                    } else {
                        state.cachedSchedule = null;
                        scheduleViews?.setStatus('error');
                        showMessage(updateData.message || '获取课表失败', true);
                    }
                } catch (e) {
                    if (e?.name === 'AbortError') return;
                    if (!request.isCurrent() || generation !== state.academicCacheGeneration) return;
                    state.cachedSchedule = null;
                    scheduleViews?.setStatus('error');
                    showMessage(e.message || '获取课表失败，学校可能暂未开放查询', true);
                }
            }
        } else {
            resetScheduleDisplay();
            showMessage(data.message || '暂无课程数据');
        }
    } catch (error) {
        if (error?.name === 'AbortError') return;
        if (!request.isCurrent() || generation !== state.academicCacheGeneration) return;
        if (error.name === 'AbortError') return;
        console.error('加载课程表失败:', error);
        resetScheduleDisplay();
        showMessage(error.message || '加载失败，请检查网络连接', true);
    }
}

function studyTime(start, end) {
    const clock = minute => [Math.floor(minute / 60), minute % 60].map(n => String(n).padStart(2, '0')).join(':');
    return `${clock(start)}–${clock(end)}`;
}

// 先按实际分钟复核当前日程，包含不占网格行的考试、午间课和跨日片段。
function studyBusyTimes(week, slots) {
    const busy = new Map();
    for (const item of state.currentScheduleMap.values()) {
        if (item.week !== week || item.kind === 'study') continue;
        let { start, end } = item;
        if (item.kind === 'exam') {
            const time = parseCalendarExamTime(item.time.normalize('NFKC'));
            start = time && parseCalendarClock(time.start);
            end = time && parseCalendarClock(time.end);
        } else if (!Number.isInteger(start) || !Number.isInteger(end)) {
            start = slots[item.section - 1]?.[0];
            end = slots[item.section + item.duration - 2]?.[1];
        }
        if (!busy.has(item.dayNumber)) busy.set(item.dayNumber, []);
        // 时间待定时不把这一天推断为可自习。
        busy.get(item.dayNumber).push([start ?? 0, end ?? 1440]);
    }
    return busy;
}

// 课表只读。自习在独立的展示层中按实际钟点落格，不写回课表、考试或日历缓存。
async function renderStudyWeek(panel, week, times, daysCourses, registerCourse, savedPlan) {
    const renderId = ++studyRenderId;
    if (typeof loadStudyWeek !== 'function') return;
    const semester = currentSemesterStartValue();
    const { cachedSchedule, cachedScheduleExams } = state;
    if (!semester || !cachedSchedule || state.scheduleReference || state.scheduleExamsStale) return;
    const scope = resources.capture();
    const generation = state.academicCacheGeneration;
    const current = () => scope.isActive() && renderId === studyRenderId
        && generation === state.academicCacheGeneration && Number(state.currentWeek) === week;
    let segments;
    const useSaved = savedPlan?.week === week && savedPlan.first === semester;
    if (!useSaved) scheduleViews?.study('正在读取自习安排…');
    try {
        segments = useSaved ? studySegments(savedPlan) : await loadStudyWeek(week, semester, scope);
    } catch (error) {
        if (current() && error.name !== 'AbortError') {
            const message = error.code === 'STUDY_UNVERIFIED' ? error.message : '本周自习安排加载失败，请重新打开日程表。';
            scheduleViews?.study(message);
            showUiToast(message, 'error');
        }
        return;
    }
    if (!current()) return;
    if (!Array.isArray(segments) || !segments.length || state.scheduleExamsStale
            || cachedSchedule !== state.cachedSchedule || cachedScheduleExams !== state.cachedScheduleExams
            || semester !== currentSemesterStartValue()) {
        scheduleViews?.study('');
        return;
    }

    const { scheduleGrid, scheduleHeader } = getSchedulePanelElements(panel);
    const outside = panel.querySelector('.schedule-unplaced-exams');
    const minutes = time => Number(time.slice(0, 2)) * 60 + Number(time.slice(3));
    const slots = times.map(({ start, end }) => [minutes(start), minutes(end)]);
    const busy = studyBusyTimes(week, slots);
    const ordered = segments.filter(item => item && Number.isInteger(item.day) && daysCourses[item.day]
        && Number.isInteger(item.start) && Number.isInteger(item.end)
        && item.start >= 0 && item.end > item.start && item.end <= 1440
        && typeof item.name === 'string' && item.name.trim()
    ).flatMap(item => splitStudyAroundSchool(item, busy.get(item.day), slots))
        .sort((a, b) => a.day - b.day || a.start - b.start);
    // 同一自习中途换房仍算一次。不同选择或被课程隔开的时段各自操作。
    let itinerary = [];
    for (const segment of ordered) {
        const { day, start, end, name } = segment;
        const previous = itinerary.at(-1);
        if (previous?.day !== day || previous.end !== start || previous.slot !== segment.slot) itinerary = [];
        itinerary.push(segment);
        const rows = slots.flatMap(([from, to], index) => start < to && end > from ? [index + 1] : []);
        const occupied = daysCourses[day].some(item =>
            rows.some(row => row >= item.section && row < item.section + item.duration));
        const course = {
            kind: 'study', name: '自习', location: name, day: '周' + '一二三四五六日'[day - 1],
            start, end, section: rows[0], duration: rows.length, first:segment.first, revision:segment.revision,
            itinerary, slot:segment.slot, slots:segment.slots,
        };
        const id = registerCourse(course, day);
        const time = studyTime(start, end);
        const title = escapeHtml(`${course.day} 自习 ${time} ${name}`);
        const shortName = name.replace(/^\S+校区\s+/, '');
        const attrs = `data-course-id="${escapeHtml(id)}" data-day="${day}" title="${title}" aria-label="${title}" onclick="showCourseDetail(this)"`;
        // 午休等无对应行的安排，以及同一节内更换教室的第二段，显示在网格下方。
        if (!rows.length || occupied) {
            if (outside) {
                outside.hidden = false;
                outside.insertAdjacentHTML('beforeend', `<button type="button" class="schedule-unplaced-course study-overflow" ${attrs}>
                    <strong>${course.day} 自习</strong><span>${time}</span><span>${escapeHtml(name)}</span></button>`);
            }
            continue;
        }
        daysCourses[day].push(course);
        if (course.section % 2 === 0 || course.duration % 2) scheduleGrid.classList.add('has-split-periods');
        if (day >= 6) setScheduleWeekendVisibility(true, scheduleGrid, scheduleHeader);
        if (rows.at(-1) >= 9) scheduleGrid.classList.add('has-evening');
        const column = panel.querySelector(`[data-schedule-column-day="${day}"]`);
        const position = scheduleCourseGridPlacement(course.section, course.duration);
        column.insertAdjacentHTML('beforeend', `<button type="button" class="course-card study-card${rows.length === 1 ? ' is-single-period' : ''}" style="${position}" ${attrs}>
            <span class="course-card-name">自习</span>
            <span class="course-card-location">${escapeHtml(shortName)}</span>
            <span class="study-clock">${time}</span></button>`);
    }
    syncScheduleClock(panel);
    scheduleViews?.study('');
}

export function renderScheduleWeek(schedule, panel, courseColorMap = buildScheduleCourseColorMap(schedule), savedPlan) {
    const { scheduleDays, scheduleGrid, scheduleHeader } = getSchedulePanelElements(panel);
    if (!scheduleDays || !scheduleGrid || !scheduleHeader) return;
    const daysCourses = { 1: [], 2: [], 3: [], 4: [], 5: [], 6: [], 7: [] };
    let hasEvening = false;
    const week = Number(panel.dataset.week ?? state.currentWeek);
    if (week < 1 || week > 25) {
        scheduleDays.replaceChildren();
        const outside = panel.querySelector('.schedule-unplaced-exams');
        if (outside) { outside.replaceChildren(); outside.hidden = true; }
        return;
    }
    const times = state.userIsFreshman ? PERIOD_TIMES_FRESHMAN : PERIOD_TIMES_DEFAULT;
    const unplacedCourses = [];
    for (const raw of state.scheduleReference?.courses || []) {
        const day = Number(raw['星期']);
        const course = buildScheduleCourseCardData(raw, day);
        if (!daysCourses[day] || !Number.isInteger(course.section) || course.section < 1) continue;
        if (course.section + course.duration - 1 >= 9) hasEvening = true;
        daysCourses[day].push({ ...course, kind: 'reference' });
    }
    Object.values(schedule).forEach(weekCourses => {
        if (!Array.isArray(weekCourses)) return;
        weekCourses.forEach(course => {
            if (course.start_at && course.end_at) return;
            const day = Number(course['星期']);
            const section = Number.parseInt(course['节次'], 10);
            const duration = Number.parseInt(course['节数'], 10) || 1;
            if (!daysCourses[day] || section < 1 || !Number.isInteger(section)) return;
            if (section + duration - 1 >= 9) hasEvening = true;
            daysCourses[day].push(buildScheduleCourseCardData(course, day));
        });
    });

    for (const segment of exactCoursesForWeek(getScheduleDataSource(schedule), week, currentSemesterStartValue(), times)) {
        const course = buildScheduleCourseCardData(segment.raw, segment.day);
        course.start = segment.start; course.end = segment.end;
        course.section = segment.section; course.duration = segment.duration;
        if (!segment.section) { unplacedCourses.push(course); continue; }
        if (segment.section + segment.duration - 1 >= 9) hasEvening = true;
        daysCourses[segment.day].push(course);
    }
    // 每次注册使用新标识，避免重复课程、相邻周以及过期元素指向同一对象。
    const registerCourse = (course, day) => {
        const key = `${week}_${course.kind || 'course'}_${day}_${course.section ?? 'unplaced'}_${++state.scheduleCourseId}`;
        state.currentScheduleMap.set(key, { ...course, week, dayNumber: day });
        return key;
    };
    const weekExams = state.cachedScheduleExams
        .filter(exam => Number(exam.week) === week)
        .map(exam => buildScheduleExamCardData(exam, times));
    weekExams.forEach(exam => {
        if (!daysCourses[exam.dayNumber]) return;
        // 课间、午休等未落在任何节次中的考试仍可从按天视图查看。
        if (!exam.section) { registerCourse(exam, exam.dayNumber); return; }
        if (exam.section + exam.duration - 1 >= 9) hasEvening = true;
        daysCourses[exam.dayNumber].push(exam);
    });
    const hasWeekend = daysCourses[6].length > 0 || daysCourses[7].length > 0
        || unplacedCourses.some(course => ['星期六','星期日'].includes(course.day));

    scheduleGrid.classList.toggle('has-split-periods', Object.values(daysCourses).some(courses =>
        courses.some(course => course.section % 2 === 0 || course.duration % 2)));
    let html = '';
    for (let day = 1; day <= 7; day++) {
        html += `<div class="schedule-day-column${day >= 6 ? ' schedule-day-weekend' : ''}" data-schedule-column-day="${day}">`;
        buildScheduleDayCardLayout(daysCourses[day]).forEach(course => {
            const position = scheduleCourseGridPlacement(course.section, course.duration)
                + ` --schedule-event-lanes: ${course.lanes}; --schedule-event-lane: ${course.lane};`;
            const isExam = course.kind === 'exam';
            const cardName = isExam && !course.name.endsWith('考试') ? course.name + '考试' : course.name;
            const seatLabel = isExam && course.seat.trim() ? `座位号 ${course.seat.trim()}` : '';
            const color = courseColorMap.get(getScheduleCourseColorKey(course)) || '#2563eb';
            course.color = color;
            const contents = `
                <span class="course-card-name">${escapeHtml(cardName)}</span>
                ${isExam ? `<span class="course-card-clock">${escapeHtml(course.time.split('-')[0])}</span>` : ''}
                ${course.location ? `<span class="course-card-location">${escapeHtml(course.location)}</span>` : ''}
                ${seatLabel ? `<span class="course-card-location">${escapeHtml(course.seat.trim())}号座</span>` : ''}`;
            if (course.kind === 'reference') {
                html += `<article class="course-card is-reference" style="${position} --course-color: ${color};"
                    title="${escapeHtml([cardName, course.location].filter(Boolean).join(' · '))}">${contents}</article>`;
                return;
            }
            course.conflict = !isExam && hasCourseTimeConflict(course, daysCourses[day].filter(card => card.kind !== 'reference'), slotDate(week, day, currentSemesterStartValue()), times);
            const courseId = registerCourse(course, day);
            html += `<button type="button" class="course-card${isExam ? ' schedule-exam-card' : ''}${course.duration === 1 ? ' is-single-period' : ''}"
                style="${position} --course-color: ${isExam ? 'var(--ui-exam-ink)' : color};"
                title="${escapeHtml([cardName, course.location, seatLabel].filter(Boolean).join(' · '))}"
                data-course-id="${escapeHtml(courseId)}" data-day="${day}" tabindex="${panel.getAttribute?.('aria-hidden') === 'true' ? -1 : 0}" onclick="showCourseDetail(this)">
                ${contents}
            </button>`;
        });
        html += '</div>';
    }
    scheduleDays.innerHTML = html;
    const unplaced = panel.querySelector('.schedule-unplaced-exams');
    if (unplaced) {
        unplaced.hidden = unplacedCourses.length === 0;
        unplaced.innerHTML = unplacedCourses.map(course => `<button type="button" class="schedule-unplaced-course" data-day="${course.dayNumber}" data-course-id="${escapeHtml(registerCourse(course, course.dayNumber))}" onclick="showCourseDetail(this)" tabindex="${panel.getAttribute?.('aria-hidden') === 'true' ? -1 : 0}"><strong>${escapeHtml(course.name)}</strong><span>${escapeHtml(courseClockLabel(course.raw))}</span>${course.location ? `<span>${escapeHtml(course.location)}</span>` : ''}</button>`).join('');
    }
    scheduleGrid.classList.toggle('has-evening', hasEvening);
    setScheduleWeekendVisibility(hasWeekend, scheduleGrid, scheduleHeader);
    updateScheduleTimeline(state.userIsFreshman, panel);
    if (panel.dataset.schedulePanel === 'current') {
        scheduleViews?.setStatus('ready');
        void renderStudyWeek(panel, week, times, daysCourses, registerCourse, savedPlan);
    }
}

export function displaySchedule(schedule, savedPlan) {
    state.currentScheduleMap.clear();
    resetScheduleSwipeGesture();
    const source = getScheduleDataSource(schedule);
    const courseColorMap = buildScheduleCourseColorMap({ ...source, reference: state.scheduleReference?.courses });
    const swipe = ensureScheduleSwipePanels();
    if (!swipe) {
        renderScheduleWeek(schedule, document.querySelector?.('.schedule-week-panel'), courseColorMap, savedPlan);
        return;
    }

    const hadWeek = !!swipe.current.dataset.week;
    const previousHeight = swipe.track.getBoundingClientRect?.().height;
    state.scheduleHeightAnimation?.cancel();
    state.scheduleHeightAnimation = null;

    [
        [swipe.previous, state.currentWeek - 1],
        [swipe.current, state.currentWeek],
        [swipe.next, state.currentWeek + 1],
    ].forEach(([panel, week], index) => {
        panel.dataset.week = String(week);
        panel.classList.toggle('is-current', index === 1);
        panel.classList.toggle('is-swipe-adjacent', index !== 1);
        panel.classList.remove('is-swipe-target');
        panel.setAttribute('aria-hidden', index === 1 ? 'false' : 'true');
        panel.inert = index !== 1;
        renderScheduleWeek(getScheduleWeekPayload(source, week), panel, courseColorMap, savedPlan);
    });

    updateScheduleDates(state.currentWeek);
    if (hadWeek) {
        animateScheduleHeight(swipe.track, previousHeight, swipe.track.getBoundingClientRect?.().height);
    }
    swipe.track.classList.remove('is-dragging', 'is-animating', 'is-changing');
    swipe.viewport.classList.remove('is-swiping', 'is-settling');
    setScheduleSwipeTransform(0);
}

export function getScheduleCourseColorKey(course = {}) {
    const source = course || {};
    const courseCode = String(source['课程号'] ?? source.code ?? '').trim();
    const courseName = String(source['课程名'] ?? source.name ?? '').trim();
    const teacher = String(source['教师'] ?? source.teacher ?? '').trim();
    return JSON.stringify(courseCode ? [courseCode, courseName] : [courseName, teacher]);
}

export function buildScheduleCourseColorMap(schedule = {}) {
    const courseKeys = new Set();
    Object.values(schedule || {}).forEach(weekCourses => {
        if (!Array.isArray(weekCourses)) return;
        weekCourses.forEach(course => courseKeys.add(getScheduleCourseColorKey(course)));
    });

    const sortedCourseKeys = Array.from(courseKeys).sort();
    // 按 Oklab 感知距离预先排序：每个新颜色优先远离已使用的颜色。
    // 少量课程只取前几个反差最大的颜色，更多课程才使用后续补充色。
    const palette = [
        '#2563eb', '#cf5900', '#16834a', '#9333d5',
        '#80441b', '#393a94', '#a05a85', '#007d98',
        '#4b5563', '#b91c1c', '#d52b78', '#a77800',
    ];
    const colorMap = new Map();
    sortedCourseKeys.forEach((courseKey, index) => {
        const hue = (208 + (index - palette.length) * 137.508) % 360;
        const color = palette[index] || `hsl(${hue.toFixed(3)}, 72%, 27%)`;
        colorMap.set(courseKey, color);
    });
    return colorMap;
}

export function setDetailDayAction(week, day) {
    const button = document.getElementById('course-detail-day');
    if (!button?.dataset) return;
    const enabled = scheduleViews && scheduleViews.view !== 'day'
        && Number.isInteger(week) && week >= SCHEDULE_MIN_WEEK && week <= SCHEDULE_MAX_WEEK
        && Number.isInteger(day) && day >= 1 && day <= 7;
    button.hidden = !enabled;
    button.dataset.week = week;
    button.dataset.day = day;
    document.getElementById('course-detail-close-bottom').hidden = !!enabled;
}

export function showCourseDetail(el) {
    const course = state.currentScheduleMap.get(el?.dataset.courseId);
    if (!course) return;
    el.focus?.({ preventScroll: true });
    const modal = document.getElementById('course-detail-modal');
    const week = Number.parseInt(el.closest('.schedule-week-panel')?.dataset.week, 10) || state.currentWeek;
    const date = getCalendarDate(currentSemesterStartValue(), week, el.dataset.day);
    setDetailDayAction(week, Number(el.dataset.day));
    if (course.kind === 'study') {
        const scope = resources.capture();
        mountStudyDetail(modal, course, date, scope, (saved, message) => {
            closeUiModal(modal, {restoreFocus:false, animate:false});
            if (!saved) {
                // 冲突可能来自学期或绑定变更，不能继续使用当前页的旧缓存。
                const views = scheduleViews;
                views?.focusDate(course.dayNumber);
                const focus = document.activeElement;
                refreshScheduleDisplay(week).then(() => {
                    if (scope.isActive() && document.activeElement === focus) views?.focusDate(course.dayNumber);
                });
                return;
            }
            displaySchedule(getScheduleWeekPayload(state.cachedSchedule, state.currentWeek), saved);
            scheduleViews?.focusDate(course.dayNumber);
            const hidden = saved.slots?.length && (saved.schedule_verified === false || saved.exams_verified === false);
            showUiToast(hidden ? message + '。其余自习待核对课表和考试后显示。' : message, hidden ? 'info' : 'success');
        });
        openUiModal(modal);
        if (window.courseDetailTransition) window.courseDetailTransition.open(modal, el);
        return;
    }
    if (course.kind === 'exam') {
        document.getElementById('course-detail-name').textContent = `${course.name}（考试）`;
        document.getElementById('course-detail-body').innerHTML = buildScheduleExamDetailHtml({
            ...course, week, date: date || '学期起始日期或考试日期待核对',
        });
        openUiModal(modal);
        if (window.courseDetailTransition) window.courseDetailTransition.open(modal, el);
        return;
    }
    const times = state.userIsFreshman ? PERIOD_TIMES_FRESHMAN : PERIOD_TIMES_DEFAULT;
    const clock = getCalendarPeriodTime(course.section, course.duration, times);

    document.getElementById('course-detail-name').textContent = course.name;
    document.getElementById('course-detail-body').innerHTML = buildScheduleCourseDetailHtml({
        ...course,
        week,
        date: date || '学期起始日期待核对',
        clockTime: courseClockLabel(course.raw || {}) || (clock ? `${clock.start}–${clock.end}` : ''),
    });

    if (course.conflict) document.getElementById('course-detail-body').insertAdjacentHTML('afterbegin', '<p class="schedule-conflict-warning">此时段与其他课程或考试重叠，请核对安排。</p>');
    openUiModal(modal);
    if (window.courseDetailTransition) window.courseDetailTransition.open(modal, el);
}

export function closeCourseDetail() {
    closeUiModal(document.getElementById('course-detail-modal'));
}

export function changeWeek(delta, animate = false) {
    if (animate && scheduleViews?.view === 'day') {
        scheduleViews.shiftDayWeek(delta);
        return;
    }
    const buttonSwipe = resolveScheduleButtonSwipe({
        delta,
        currentWeek: state.currentWeek,
        minWeek: SCHEDULE_MIN_WEEK,
        maxWeek: SCHEDULE_MAX_WEEK,
    });
    const newWeek = state.currentWeek + delta;

    if (animate && !window.matchMedia?.('(prefers-reduced-motion: reduce)').matches) {
        const swipe = ensureScheduleSwipePanels();
        if (!buttonSwipe.shouldChange || !swipe || state.scheduleSwipeTransition || scheduleSwipeGesture.pointerId !== null) return;

        resetScheduleSwipeGesture();
        animateScheduleSwipeTo(buttonSwipe, getScheduleSwipeWidth(swipe.viewport));
        return;
    }

    if (newWeek >= SCHEDULE_MIN_WEEK && newWeek <= SCHEDULE_MAX_WEEK) {
        loadSchedule(newWeek);
    }
}

export function syncWeekSelectLabels() {
    const select = document.getElementById('week-select');
    if (!select) return;
    if (select.options.length) return;
    for (let w = SCHEDULE_MIN_WEEK; w <= SCHEDULE_MAX_WEEK; w++) {
        select.appendChild(new Option(`第 ${w} 周`, String(w)));
    }
}

function syncScheduleClock(panel) {
    const times = state.userIsFreshman ? PERIOD_TIMES_FRESHMAN : PERIOD_TIMES_DEFAULT;
    const now = Date.now();
    const local = new Date(now + 8 * 3600000);
    const minute = local.getUTCHours() * 60 + local.getUTCMinutes();
    const minutes = value => Number(value.slice(0, 2)) * 60 + Number(value.slice(3, 5));
    const slot = times.findIndex(time => minutes(time.start) <= minute && minute < minutes(time.end));
    const today = panel.querySelector('.schedule-column-today');
    panel.querySelectorAll('.course-live').forEach(card => card.classList.remove('course-live'));
    panel.querySelectorAll('.has-clock').forEach(item => item.classList.remove('has-clock'));
    if (!today) return;
    const rows = panel.querySelector('.schedule-grid')?.classList.contains('has-evening') ? 10 : 8;
    if (slot >= 0 && slot < rows) {
        const offset = (minute - minutes(times[slot].start)) / (minutes(times[slot].end) - minutes(times[slot].start));
        today.style.setProperty('--clock-position', (slot + offset) * 100 / rows + '%');
        today.classList.add('has-clock');
    }
    today.querySelectorAll('button[data-course-id]').forEach(card => {
        const course = state.currentScheduleMap.get(card.dataset.courseId);
        if (!course || course.kind === 'exam') return;
        if (course.kind === 'study') {
            card.classList.toggle('course-live', course.start <= minute && minute < course.end);
            return;
        }
        const raw = course.raw;
        const active = raw?.start_at && raw?.end_at
            ? Date.parse(raw.start_at) <= now && now < Date.parse(raw.end_at)
            : slot >= 0 && slot + 1 >= course.section && slot + 1 < course.section + course.duration;
        card.classList.toggle('course-live', active);
    });
}

export function updateScheduleDates(week) {
    // 同步下拉框
    const select = document.getElementById('week-select');
    if (select) {
        syncWeekSelectLabels();
        select.value = week;
    }

    const activeStart = currentSemesterStartValue();
    const today = getCalendarChinaToday();
    const compact = window.matchMedia?.('(max-width: 768px)')?.matches;
    scheduleViews?.dates(week);

    const swipe = ensureScheduleSwipePanels();
    const panels = swipe?.panels || [document.querySelector('.schedule-week-panel')].filter(Boolean);
    panels.forEach(panel => {
        const panelWeek = Number.parseInt(panel.dataset.week, 10);
        if (!Number.isInteger(panelWeek) || panelWeek < SCHEDULE_MIN_WEEK || panelWeek > SCHEDULE_MAX_WEEK) return;

        for (let day = 1; day <= 7; day++) {
            const dateEl = panel.querySelector(`[data-schedule-date="${day}"]`);
            const dayEl = panel.querySelector(`[data-schedule-day="${day}"]`);
            const column = panel.querySelector(`[data-schedule-column-day="${day}"]`);
            if (!dateEl) continue;
            const label = dayEl?.querySelector?.('.schedule-day-name');
            const weekday = '周' + '一二三四五六日'[day - 1];
            if (label) label.textContent = weekday;
            dayEl?.setAttribute('aria-label', `查看${weekday}的安排`);

            if (!activeStart) {
                dateEl.textContent = '';
                if (dayEl) dayEl.classList.remove('schedule-day-today');
                if (column) column.classList.remove('schedule-column-today');
                continue;
            }
            const date = getCalendarDate(activeStart, panelWeek, day);
            const [, month, dayOfMonth] = date.split('-');
            const m = Number(month);
            const d = Number(dayOfMonth);
            dateEl.textContent = compact ? String(d) : `${m}月${d}日`;
            if (label && date === today) label.textContent = '今天';
            dayEl?.setAttribute('aria-label', `查看${m}月${d}日${weekday}的安排`);
            dateEl.setAttribute('aria-label', `${m}月${d}日`);

            // 高亮今天
            if (dayEl) {
                dayEl.classList.toggle('schedule-day-today', date === today);
            }
            if (column) column.classList.toggle('schedule-column-today', date === today);
        }
        syncScheduleClock(panel);
    });
}

export function jumpToWeek(week) {
    cancelScheduleTransition();
    loadSchedule(week);
}

export function mountSchedule(container, { scheduleWeek = null, scheduleDay = null } = {}) {
    initScheduleSwipe();
    syncWeekSelectLabels();
    scheduleViews = mountScheduleViews({scheduleWeek, scheduleDay});
    let clockDate = getCalendarChinaToday();
    const tick = () => {
        if (!state.currentWeek || document.hidden) return;
        const today = getCalendarChinaToday();
        if (today !== clockDate) {
            clockDate = today;
            updateScheduleDates(state.currentWeek);
        } else {
            document.querySelectorAll('.schedule-week-panel.is-current').forEach(syncScheduleClock);
        }
    };
    resources.setInterval(tick, 30000);
    resources.listen(document, 'visibilitychange', () => {
        tick();
        if (!document.hidden && state.cachedSchedule && !state.scheduleSwipeTransition && !state.uiModalState.activeModal) {
            loadSchedule(state.currentWeek);
        }
    });
    const mobileQuery = typeof window !== 'undefined' ? window.matchMedia?.('(max-width: 768px)') : null;
    if (mobileQuery) resources.listen(mobileQuery, 'change', () => updateScheduleDates(state.currentWeek));
    return refreshScheduleDisplay(scheduleWeek);
}

export function unmountSchedule() {
    resources.dispose();
    // 返回后按最新偏好重算，等待课表期间不能短暂显示已移除的自习。
    document.querySelectorAll?.('.study-card, .study-overflow').forEach(card => {
        state.currentScheduleMap.delete(card.dataset.courseId);
        card.remove();
    });
    state.scheduleHeightAnimation?.cancel();
    state.scheduleHeightAnimation = null;
    const swipe = getScheduleSwipeElements();
    if (scheduleSwipeGesture.pointerId != null) {
        try { swipe?.viewport.releasePointerCapture?.(scheduleSwipeGesture.pointerId); } catch {}
    }
    cancelScheduleTransition();
    resetScheduleSwipeGesture();
    scheduleViews = null;
    if (swipe) {
        delete swipe.viewport.dataset.scheduleSwipeReady;
        swipe.track.classList.remove('is-animating', 'is-changing');
        swipe.track.style.transform = '';
        swipe.viewport.classList.remove('is-settling');
    }
}
