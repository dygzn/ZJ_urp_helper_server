import { pageResources } from './lifecycle.js';
import { state, store } from './store.js';
import { currentSemesterStartValue } from './calendar.js';
import { closeUiModal, focusUiElement } from './ui.js';
import { setScheduleExamVisible } from './exams.js';
import { changeWeek, jumpToWeek, showCourseDetail, PERIOD_TIMES_DEFAULT, PERIOD_TIMES_FRESHMAN } from './schedule.js';
import { SCHEDULE_MIN_WEEK, SCHEDULE_MAX_WEEK, finishScheduleSwipeTransition } from './schedule-gestures.js';

const resources = pageResources('schedule');
const weekdayNames = ['周一', '周二', '周三', '周四', '周五', '周六', '周日'];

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

function agendaItem({id, course, start, end}, day) {
    const exam = course.kind === 'exam';
    const title = exam && !course.name.endsWith('考试') ? course.name + '考试' : course.name;
    const place = course.location || [course.campus, course.building, course.room].filter(Boolean).join('') || '地点待确认';
    const seat = exam && course.seat ? ' · ' + course.seat + ' 号座位' : '';
    const subtitle = course.teacher ? place + ' · ' + course.teacher : place + seat;
    const tone = exam ? 'var(--ui-exam-ink)' : course.color || 'var(--ui-success)';
    return `<button type="button" class="agenda-item${exam ? ' agenda-exam' : ''}" data-course-id="${escapeHtml(id)}" data-day="${day}" aria-haspopup="dialog" style="--course-color:${escapeHtml(tone)}">
        <span class="agenda-time"><strong>${escapeHtml(start || '待定')}</strong><span>${escapeHtml(end)}</span></span>
        <span class="agenda-info"><strong>${escapeHtml(title)}</strong><span>${escapeHtml(subtitle)}</span>${course.conflict ? '<span class="agenda-warning">时间重叠</span>' : ''}</span>
    </button>`;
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
        if (compact.matches && board.dataset.view !== 'exams' && links.contains(opener)) {
            state.uiModalState.returnFocus = toggle;
        } else if (!compact.matches && opener === toggle && lastAction) {
            state.uiModalState.returnFocus = lastAction;
        }
    });
    resources.addCleanup(close);
    return close;
}

export function mountScheduleViews() {
    const page = document.getElementById('page-schedule');
    const board = page?.querySelector?.('.schedule-workbench');
    if (!board) return null;
    const closeTools = mountScheduleTools(board);
    const weekView = board.querySelector('#schedule-content');
    const dayView = board.querySelector('#schedule-day-view');
    const days = dayView.querySelector('.agenda-days');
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
    let selected = todayIndex();
    let view;
    let status = 'loading';
    let studyStatus = '';
    let renderedWeek;
    const strip = weekdayNames.map((label, i) => {
        const button = document.createElement('button');
        button.type = 'button';
        button.dataset.agendaDay = i + 1;
        button.innerHTML = '<span>' + label + '</span><strong></strong>';
        return button;
    });
    days.replaceChildren(...strip);

    resources.listen(picker, 'click', () => {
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

    function dates(week) {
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
        board.querySelector('#schedule-this-week').hidden = !inTerm || current;
        board.querySelector('#schedule-prev-week').disabled = week <= SCHEDULE_MIN_WEEK;
        board.querySelector('#schedule-next-week').disabled = week >= SCHEDULE_MAX_WEEK;
        strip.forEach((btn, i) => {
            const value = date(i + 1);
            btn.firstElementChild.textContent = value === today ? '今天' : weekdayNames[i];
            btn.lastElementChild.textContent = value ? Number(value.slice(8)) : '';
            btn.setAttribute('aria-label', dayCaption(value) + weekdayNames[i]);
        });
    }

    function render() {
        const week = state.currentWeek;
        hint.textContent = view === 'exams' ? '' : view === 'week' ? '点课程看详情' : '点日期切换';
        const loading = status === 'loading' && !state.cachedSchedule;
        // 只有课程与自习均读取完成，才可以将空白网格标为无安排。
        const settled = status === 'ready' && !studyStatus && state.cachedSchedule
            && !state.scheduleReference && !state.scheduleExamsStale;
        emptyWeek.hidden = !loading && (!settled || Array.from(state.currentScheduleMap.values()).some(item => item.week === week));
        if (!emptyWeek.hidden) emptyWeek.textContent = loading ? '正在读取日程…' : '第 ' + week + ' 周暂无安排';
        if (view !== 'day') return;
        strip.forEach((btn, i) => btn.setAttribute('aria-pressed', String(selected === i + 1)));
        const times = state.userIsFreshman ? PERIOD_TIMES_FRESHMAN : PERIOD_TIMES_DEFAULT;
        const rows = scheduleDayItems(state.currentScheduleMap, week, selected, times);
        const date = dayCaption(getCalendarDate(currentSemesterStartValue(), week, selected));
        const message = loading ? '正在读取日程…' : status === 'error' ? '课表暂时无法读取'
            : state.scheduleReference ? '历年参考课程仅在周课表中显示'
            : !rows.length && state.scheduleExamsStale ? '考试安排待更新，请在「考试安排」中更新考试。' : '';
        const empty = !rows.length && settled;
        const html = `<h3>${date} ${weekdayNames[selected - 1]}</h3>`
            + rows.map(row => agendaItem(row, selected)).join('')
            + (message ? '<p>' + message + '</p>' : '')
            + (studyStatus ? '<p>' + studyStatus + '</p>' : '')
            + (empty ? '<p>这天没有安排</p>' : '');
        const active = document.activeElement;
        const opener = state.uiModalState.returnFocus;
        const focused = list.contains(active) ? active.dataset.courseId : null;
        const returnId = list.contains(opener) ? opener.dataset.courseId : null;
        list.innerHTML = html;
        if (focused) focusUiElement(list.querySelector('[data-course-id="' + focused + '"]'));
        if (returnId) state.uiModalState.returnFocus = list.querySelector('[data-course-id="' + returnId + '"]') || strip[selected - 1];
        if (renderedWeek !== week) list.scrollTop = 0;
        renderedWeek = week;
    }

    function choose(next, day) {
        closeTools();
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
        if (exams !== wasExams) setScheduleExamVisible(exams);
        render();
        if (day) focusUiElement(strip[day - 1]);
    }

    resources.listen(board, 'click', event => {
        const button = event.target.closest('button');
        if (!button) return;
        const {scheduleView, scheduleDay, agendaDay, courseId} = button.dataset;
        if (scheduleView && view !== scheduleView) choose(scheduleView);
        else if (scheduleDay || agendaDay) choose('day', Number(scheduleDay || agendaDay));
        else if (courseId && dayView.contains(button)) showCourseDetail(button);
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

    // 单日列表仍可纵向滚动，只有明确的水平滑动才切周。
    let start;
    resources.listen(dayView, 'touchstart', e => {
        start = e.touches.length === 1 ? e.touches[0] : null;
    }, {passive:true});
    resources.listen(dayView, 'touchcancel', () => { start = null; });
    resources.listen(dayView, 'touchend', e => {
        if (!start) return;
        const dx = e.changedTouches[0].clientX - start.clientX;
        const dy = e.changedTouches[0].clientY - start.clientY;
        start = null;
        if (Math.abs(dx) > Math.max(55, Math.abs(dy) * 1.8)) {
            if (e.cancelable) e.preventDefault();
            changeWeek(dx > 0 ? -1 : 1);
        }
    }, {passive:false});

    resources.addCleanup(store.subscribe((_, key) => {
        if (key === 'academicCacheGeneration') {
            closeTools();
            if (state.uiModalState.activeModal?.id === 'course-detail-modal') {
                closeUiModal(state.uiModalState.activeModal, {restoreFocus:false, animate:false});
            }
            emptyWeek.hidden = true;
            list.replaceChildren();
            status = 'loading';
            studyStatus = '';
            selected = todayIndex();
        }
    }));
    resources.addCleanup(() => {
        if (dialog.open) dialog.close();
        emptyWeek.remove();
        list.replaceChildren();
        days.replaceChildren();
    });
    dates(state.currentWeek);
    choose('week');
    return {
        dates, get view() { return view; },
        setStatus(value) { status = value; studyStatus = ''; render(); },
        study(message) { studyStatus = message; render(); },
    };
}
