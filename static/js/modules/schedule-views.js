import { pageResources } from './lifecycle.js';
import { state, store } from './store.js';
import { currentSemesterStartValue } from './calendar.js';
import { closeUiModal, focusUiElement } from './ui.js';
import { setScheduleExamVisible } from './exams.js';
import { mountDayStrip } from './schedule-day-strip.js';
import { jumpToWeek, showCourseDetail, PERIOD_TIMES_DEFAULT, PERIOD_TIMES_FRESHMAN } from './schedule.js';
import { SCHEDULE_MIN_WEEK, SCHEDULE_MAX_WEEK, finishScheduleSwipeTransition } from './schedule-gestures.js';

const resources = pageResources('schedule');

function todayIndex() {
    return new Date(getCalendarChinaToday() + 'T00:00:00Z').getUTCDay() || 7;
}

function dayCaption(date) {
    return date ? Number(date.slice(5, 7)) + '月' + Number(date.slice(8)) + '日' : '';
}

function eventClock(course, times) {
    if (course.kind === 'exam') {
        const parsed = parseCalendarExamTime(course.time);
        return parsed ? [parsed.start, parsed.end] : [];
    }
    if (Number.isInteger(course.start) && Number.isInteger(course.end)) {
        return [course.start, course.end].map(m => [Math.floor(m / 60), m % 60].map(n => String(n).padStart(2, '0')).join(':'));
    }
    return [times[course.section - 1]?.start, times[course.section + course.duration - 2]?.end];
}

// 和周表共用课程引用。跨天课程按当天的片段排序，详情仍保留教务原始起止时间。
export function scheduleDayItems(map, week, day, times) {
    const items = [];
    for (const [id, course] of map) {
        if (course.week !== week || course.dayNumber !== day) continue;
        const [start, end] = eventClock(course, times);
        items.push({ id, course, start, end });
    }
    return items.sort((a, b) => (a.start || '99').localeCompare(b.start || '99'));
}

function agendaItem({id, course, start, end}, day, preview) {
    const exam = course.kind === 'exam';
    const title = exam && !course.name.endsWith('考试') ? course.name + '考试' : course.name;
    const place = course.location || [course.campus, course.building, course.room].filter(Boolean).join('') || '地点待确认';
    const seat = exam && course.seat ? ' · ' + course.seat + ' 号座位' : '';
    const subtitle = course.teacher ? place + ' · ' + course.teacher : place + seat;
    const tone = exam ? 'var(--ui-exam-ink)' : course.color || 'var(--ui-success)';
    const tag = preview ? 'div' : 'button';
    const control = preview ? '' : `type="button" data-course-id="${escapeHtml(id)}" data-day="${day}" aria-haspopup="dialog"`;
    return `<${tag} ${control} class="agenda-item${exam ? ' agenda-exam' : ''}" style="--course-color:${escapeHtml(tone)}">
        <span class="agenda-time"><strong>${escapeHtml(start || '待定')}</strong><span>${escapeHtml(end)}</span></span>
        <span class="agenda-info"><strong>${escapeHtml(title)}</strong><span>${escapeHtml(subtitle)}</span>${course.conflict ? '<span class="agenda-warning">时间重叠</span>' : ''}</span>
    </${tag}>`;
}

function mountScheduleTools(board) {
    const toggle = board.querySelector('#schedule-tools-toggle');
    const links = board.querySelector('#schedule-tools-list');
    const compact = window.matchMedia('(max-width: 768px), (max-height: 500px) and (pointer: coarse)');
    let lastAction;
    const expanded = () => toggle.getAttribute('aria-expanded') === 'true';
    const close = () => toggle.setAttribute('aria-expanded', 'false');
    const dismissOutside = event => {
        if (expanded() && !toggle.contains(event.target) && !links.contains(event.target)) close();
    };

    resources.listen(toggle, 'click', () => {
        if (expanded()) return close();
        toggle.setAttribute('aria-expanded', 'true');
        links.scrollTop = 0;
        focusUiElement(links.querySelector('button'));
    });
    resources.listen(document, 'pointerdown', dismissOutside);
    resources.listen(document, 'focusin', event => {
        // WebKit 轻点按钮时会先聚焦可聚焦的祖先，过早收起会让点击落到课表上。
        if (!event.target.contains(links)) dismissOutside(event);
    });
    resources.listen(document, 'keydown', event => {
        if (expanded() && event.key === 'Escape') {
            close();
            focusUiElement(toggle);
        }
    });
    // 在各按钮打开弹窗之前收起浮层，确保弹窗关闭时焦点回到可见入口。
    resources.listen(links, 'click', event => {
        const action = event.target.closest('button');
        if (!action) return;
        lastAction = action;
        const opener = expanded() ? toggle : action;
        close();
        focusUiElement(opener);
    }, true);
    resources.listen(compact, 'change', () => {
        close();
        const opener = state.uiModalState.returnFocus;
        if (compact.matches && links.contains(opener)) {
            state.uiModalState.returnFocus = toggle;
        } else if (!compact.matches && opener === toggle && lastAction) {
            state.uiModalState.returnFocus = lastAction;
        }
    });
    resources.addCleanup(close);
    return close;
}

export function mountScheduleViews({scheduleWeek, scheduleDay} = {}) {
    const page = document.getElementById('page-schedule');
    const board = page?.querySelector?.('.schedule-workbench');
    if (!board) return null;
    const closeTools = mountScheduleTools(board);
    const weekView = board.querySelector('#schedule-content');
    const dayView = board.querySelector('#schedule-day-view');
    const list = dayView.querySelector('.agenda-list');
    const hint = board.querySelector('#schedule-hint');
    const period = board.querySelector('.schedule-period');
    const goDay = document.getElementById('course-detail-day');
    const select = board.querySelector('#week-select');
    const picker = board.querySelector('#schedule-week-picker');
    const dialog = board.querySelector('#schedule-weeks');
    const usePicker = typeof dialog.showModal === 'function';
    picker.hidden = !usePicker;
    select.hidden = usePicker;
    const emptyWeek = document.createElement('p');
    emptyWeek.className = 'schedule-empty-week';
    emptyWeek.setAttribute('role', 'status');
    emptyWeek.hidden = true;
    weekView.append(emptyWeek);
    const openDay = Number.isInteger(scheduleDay) && scheduleDay >= 1 && scheduleDay <= 7;
    let selected = openDay ? scheduleDay : todayIndex();
    let view;
    let status = 'loading';
    let studyStatus = '';
    let renderedDate;
    let requestedWeek = scheduleWeek ?? undefined;
    const strip = mountDayStrip(dayView, resources.capture(), {
        minWeek: SCHEDULE_MIN_WEEK,
        maxWeek: SCHEDULE_MAX_WEEK,
        displayWeek,
        preview: (week, day) => dayContents(week, day, true),
        commit(week, day) {
            selected = day;
            // 课表请求返回的是整个学期。读取期间记住最后选择，避免重复请求和回跳。
            if (status === 'loading' && !state.cachedSchedule) {
                requestedWeek = week;
                select.value = String(week);
                render();
            } else if (week !== state.currentWeek) jumpToWeek(week);
            else render();
        },
    });

    resources.listen(picker, 'click', () => {
        if (view === 'day') strip.cancel();
        if (state.scheduleSwipeTransition) finishScheduleSwipeTransition();
        const start = currentSemesterStartValue();
        const today = getCalendarChinaToday();
        const thisWeek = start ? Math.floor((Date.parse(today) - Date.parse(start)) / 604800000) + 1 : 0;
        dialog.querySelector('.weeks-current').textContent = thisWeek >= SCHEDULE_MIN_WEEK && thisWeek <= SCHEDULE_MAX_WEEK
            ? '本周为第 ' + thisWeek + ' 周，' + dayCaption(getCalendarDate(start, thisWeek, 1)) + '至' + dayCaption(getCalendarDate(start, thisWeek, 7)) : '';
        const grid = dialog.querySelector('.weeks-grid');
        grid.replaceChildren(...Array.from(select.options, option => {
            const button = document.createElement('button');
            button.type = 'button';
            button.textContent = option.value;
            button.dataset.week = option.value;
            button.setAttribute('aria-label', option.textContent);
            button.setAttribute('aria-pressed', String(option.selected));
            if (Number(option.value) === thisWeek) button.setAttribute('aria-current', 'date');
            return button;
        }));
        dialog.showModal();
        grid.querySelector('[aria-pressed="true"]')?.focus();
    });
    resources.listen(dialog, 'click', event => {
        const week = event.target.dataset.week;
        if (event.target === dialog) {
            const rect = dialog.getBoundingClientRect();
            if (event.clientX >= rect.left && event.clientX <= rect.right && event.clientY >= rect.top && event.clientY <= rect.bottom) return;
        } else if (!week && !event.target.hasAttribute('data-weeks-close')) return;
        dialog.close();
        if (week && Number(week) !== state.currentWeek) jumpToWeek(Number(week));
    });

    function displayWeek(week) {
        const monday = currentSemesterStartValue();
        const date = d => monday ? getCalendarDate(monday, week, d) : '';
        const today = getCalendarChinaToday();
        const first = date(1), last = date(7);
        const current = first && today >= first && today <= last;
        const inTerm = monday && today >= getCalendarDate(monday, SCHEDULE_MIN_WEEK, 1)
            && today <= getCalendarDate(monday, SCHEDULE_MAX_WEEK, 7);
        board.querySelector('#schedule-week-caption').textContent = (current ? '本周 · ' : '') + '第 ' + week + ' 周';
        board.querySelector('#schedule-date-range').textContent = first && last
            ? first.slice(5).replace('-', '/') + ' – ' + last.slice(5).replace('-', '/') : '学期日期待确认';
        board.querySelector('#schedule-this-week').hidden = view === 'day' || !inTerm || current;
        board.querySelector('#schedule-prev-week').disabled = week <= SCHEDULE_MIN_WEEK;
        board.querySelector('#schedule-next-week').disabled = week >= SCHEDULE_MAX_WEEK;
    }

    function dates(week) {
        if (view === 'day') {
            strip.sync(requestedWeek ?? week, selected, currentSemesterStartValue(), getCalendarChinaToday());
            displayWeek(strip.week);
        } else displayWeek(week);
    }

    function dayContents(week, day, preview = false) {
        // 从找教室直达其他周时，旧周的数据可能仍在内存里，不能让用户点到旧卡片。
        if (status === 'loading') return '<p>正在读取日程…</p>';
        const times = state.userIsFreshman ? PERIOD_TIMES_FRESHMAN : PERIOD_TIMES_DEFAULT;
        const rows = scheduleDayItems(state.currentScheduleMap, week, day, times);
        let message = '';
        if (status === 'error') message = '课表暂时无法读取';
        else if (state.scheduleReference) message = '历年参考课程仅在周课表中显示';
        else if (!rows.length && state.scheduleExamsStale) message = '考试安排待更新，请在「考试安排」中更新考试。';
        // 相邻周的课和考试已读入，未读取自习前不能断言全天为空。
        const study = week === state.currentWeek ? studyStatus : rows.length ? '' : '正在切换日程…';
        const empty = !rows.length && !message && !study && status === 'ready' && state.cachedSchedule;
        return rows.map(row => agendaItem(row, day, preview)).join('')
            + (message ? '<p>' + message + '</p>' : '')
            + (study ? '<p>' + study + '</p>' : '')
            + (empty ? '<p>这天没有安排</p>' : '');
    }

    function render() {
        const week = requestedWeek ?? state.currentWeek;
        hint.textContent = view === 'exams' ? '' : view === 'week' ? '点课程看详情' : '左右滑动或点选日期';
        const loading = status === 'loading' && !state.cachedSchedule;
        // 只有课程与自习均读取完成，才可以将空白网格标为无安排。
        const settled = status === 'ready' && !studyStatus && state.cachedSchedule
            && !state.scheduleReference && !state.scheduleExamsStale;
        emptyWeek.hidden = !loading && (!settled || Array.from(state.currentScheduleMap.values()).some(item => item.week === week));
        if (!emptyWeek.hidden) emptyWeek.textContent = loading ? '正在读取日程…' : '第 ' + week + ' 周暂无安排';
        if (view !== 'day') return;
        strip.sync(week, selected, currentSemesterStartValue(), getCalendarChinaToday());
        const html = dayContents(week, selected);
        const active = document.activeElement;
        const opener = state.uiModalState.returnFocus;
        const focused = list.contains(active) ? active.dataset.courseId : null;
        const returnId = list.contains(opener) ? opener.dataset.courseId : null;
        list.innerHTML = html;
        if (focused) focusUiElement(list.querySelector('[data-course-id="' + focused + '"]') || strip.activeButton);
        if (returnId) state.uiModalState.returnFocus = list.querySelector('[data-course-id="' + returnId + '"]') || strip.activeButton;
        const key = week + ':' + selected;
        if (renderedDate !== key) list.scrollTop = 0;
        renderedDate = key;
    }

    function choose(next, day) {
        closeTools();
        strip.cancel();
        if (state.scheduleSwipeTransition) finishScheduleSwipeTransition();
        if (day) {
            selected = day;
            list.scrollTop = 0;
        }
        const wasExams = view === 'exams';
        const exams = next === 'exams';
        if (view !== next) board.scrollTop = 0;
        view = next;
        board.dataset.view = next;
        board.querySelectorAll('[data-schedule-view]').forEach(button =>
            button.setAttribute('aria-pressed', String(button.dataset.scheduleView === next)));
        weekView.hidden = next !== 'week';
        dayView.hidden = next !== 'day';
        period.hidden = exams;
        board.querySelector('#update-schedule-btn').hidden = exams;
        board.querySelector('#schedule-update-exams').hidden = !exams;
        board.querySelector('[data-schedule-action="history"]').hidden = exams;
        displayWeek(requestedWeek ?? state.currentWeek);
        if (exams !== wasExams) setScheduleExamVisible(exams);
        render();
        if (day) focusUiElement(strip.activeButton);
    }

    resources.listen(board, 'click', event => {
        const button = event.target.closest('button');
        if (!button) return;
        const {scheduleView, scheduleDay, courseId} = button.dataset;
        if (scheduleView && view !== scheduleView) choose(scheduleView);
        else if (scheduleDay) choose('day', Number(scheduleDay));
        else if (courseId && dayView.contains(button) && !strip.moving) showCourseDetail(button);
    });
    resources.listen(goDay, 'click', () => {
        const week = Number(goDay.dataset.week);
        closeUiModal(document.getElementById('course-detail-modal'), {restoreFocus:false, animate:false});
        if (week !== state.currentWeek) jumpToWeek(week);
        choose('day', Number(goDay.dataset.day));
    });
    resources.listen(board.querySelector('#schedule-this-week'), 'click', () => {
        selected = todayIndex();
        render();
        focusUiElement(usePicker ? picker : select);
    });

    resources.addCleanup(store.subscribe((_, key) => {
        if (key === 'academicCacheGeneration') {
            strip.cancel();
            closeTools();
            if (state.uiModalState.activeModal?.id === 'course-detail-modal') {
                closeUiModal(state.uiModalState.activeModal, {restoreFocus:false, animate:false});
            }
            emptyWeek.hidden = true;
            list.replaceChildren();
            status = 'loading';
            studyStatus = '';
            requestedWeek = undefined;
            selected = todayIndex();
        }
    }));
    resources.addCleanup(() => {
        if (dialog.open) dialog.close();
        emptyWeek.remove();
        list.replaceChildren();
    });
    choose(openDay ? 'day' : 'week');
    return {
        dates, shiftDayWeek: strip.shiftWeek, get view() { return view; },
        focusDate(day) {
            if (view === 'day') return focusUiElement(strip.activeButton);
            const header = weekView.querySelector(`.is-current [data-schedule-day="${day}"]`);
            focusUiElement(header?.getClientRects().length ? header : usePicker ? picker : select);
        },
        get requestedWeek() { return requestedWeek; },
        setStatus(value) {
            if (value !== 'loading') requestedWeek = undefined;
            status = value;
            studyStatus = '';
            render();
        },
        study(message) { studyStatus = message; render(); },
    };
}
