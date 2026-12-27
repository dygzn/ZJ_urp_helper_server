import { pageResources } from './lifecycle.js';
import { state } from './store.js';
import { getDeviceId, rememberBoundUsername } from './auth.js';
import { closeUiModal, openUiModal, showUiToast } from './ui.js';
import { PERIOD_TIMES_DEFAULT, PERIOD_TIMES_FRESHMAN } from './schedule.js';
const resources = pageResources('calendar');
// 自习与教务缓存分离，只跟随本次导出弹窗。
let exportStudyEntries = [];
let studyExamSnapshot = [];

export function currentSemesterStartValue() {
    if (!(state.semesterStart instanceof Date) || Number.isNaN(state.semesterStart.getTime())) return '';
    const year = state.semesterStart.getFullYear();
    const month = String(state.semesterStart.getMonth() + 1).padStart(2, '0');
    const day = String(state.semesterStart.getDate()).padStart(2, '0');
    return getCurrentCalendarSemesterStart(`${year}-${month}-${day}`) || '';
}

export async function openCalendarExport(kind) {
    if (kind !== 'schedule' && kind !== 'exams' && kind !== 'all') return;
    const operation = resources.activate();
    if (state.currentPage) pageResources(state.currentPage).addCleanup(() => operation.dispose());
    let generation = state.academicCacheGeneration;
    try {
        const endpoints = kind === 'all' ? ['/api/schedule', '/api/exams']
            : [kind === 'schedule' ? '/api/schedule' : '/api/exams'];
        const replies = await operation.wait(Promise.all(endpoints.map(async url => {
            const headers = { 'X-Device-ID': getDeviceId() };
            if (url === '/api/schedule') headers['X-Include-Study'] = '1';
            const response = await operation.wait(resources.fetch(url, { headers, cache: 'no-store' }));
            return { url, response, payload: await operation.wait(response.json()) };
        })));
        if (generation !== state.academicCacheGeneration) return;
        for (const { response, payload } of replies) {
            if (!response.ok || !payload.success) throw new Error(payload.message || '读取日程数据失败');
        }
        const schedulePayload = replies.find(reply => reply.url === '/api/schedule')?.payload;
        const examPayload = replies.find(reply => reply.url === '/api/exams')?.payload;
        if (schedulePayload?.account && examPayload?.account && schedulePayload.account !== examPayload.account) {
            throw new Error('课表与考试不属于同一账号，请重新登录后重试。');
        }
        const account = String(schedulePayload?.account || examPayload?.account || state.currentUsername || '').trim();
        if (account && account !== state.currentUsername) {
            state.currentUsername = account;
            rememberBoundUsername(account);
            generation = state.academicCacheGeneration;
            document.getElementById('sidebar-username').textContent = account;
        }
        const scheduleStale = !!schedulePayload?.data?.cache_stale;
        const examStale = !!examPayload?.cache_stale;
        const studyEntries = schedulePayload?.data?.study_entries;
        const useStudy = Array.isArray(studyEntries) && studyEntries.length > 0;
        if (kind === 'schedule' && scheduleStale && !useStudy) {
            throw new Error('后台已切换学期，请先更新课程表再导出。');
        }
        if (kind === 'exams' && examStale) {
            throw new Error('后台已切换学期，请先更新考试安排再导出。');
        }
        const scheduleSource = schedulePayload?.data?.schedule;
        const examSource = examPayload?.exams;
        const scheduleStart = schedulePayload?.data?.semester_start;
        const examStart = examPayload?.semester_start;
        const hasSchedule = !!scheduleSource && Object.values(scheduleSource)
            .some(courses => Array.isArray(courses) && courses.length);
        const hasExams = Array.isArray(examSource) && examSource.length > 0;
        const useSchedule = kind !== 'exams' && hasSchedule && !scheduleStale;
        const useExams = kind !== 'schedule' && hasExams && !examStale;
        if (!useSchedule && !useExams && !useStudy) {
            if (scheduleStale || examStale) {
                throw new Error('后台已切换学期，请先更新课程表或考试安排后再导出。');
            }
            throw new Error('暂无可导出的课程、自习或考试安排');
        }
        if (scheduleStart && examStart && scheduleStart !== examStart) {
            throw new Error('课表与考试的学期日期不一致，请重试。');
        }
        const schedule = useSchedule ? scheduleSource : {};
        const exams = useExams ? examSource : [];
        const source = kind === 'all' ? { schedule, exams } : kind === 'schedule' ? schedule : exams;
        const start = useSchedule || useStudy ? scheduleStart : examStart;
        state.semesterStart = start ? new Date(`${start}T00:00:00`) : null;
        if (typeof schedulePayload?.data?.is_freshman === 'boolean') {
            state.userIsFreshman = schedulePayload.data.is_freshman;
        }
        if (schedulePayload) state.cachedSchedule = scheduleStale ? null : scheduleSource;
        if (examPayload) state.cachedExams = examStale ? null : examSource;

        exportStudyEntries = useStudy ? studyEntries : [];
        // 仅导出课表时也保留同一响应内的考试占用，考试本身不写入该文件。
        studyExamSnapshot = useStudy && !schedulePayload.data.exams_cache_stale ? schedulePayload.data.exams || [] : [];
        state.calendarExportKind = kind;
        state.calendarExportData = source;
        state.calendarExportAccount = account;
        const categories = [useSchedule && '课表', useStudy && '自习', useExams && '考试'].filter(Boolean);
        document.getElementById('calendar-export-title').textContent = `导出${categories.join('、')}到日历`;
        const description = [
            useSchedule && '课程附教师、教室和课程详情。',
            useStudy && `包含 ${studyEntries.length} 段已匹配教室的自习，换教室时分段写入。调整计划后需重新导出。`,
            useStudy && !useSchedule && '未读取到有效课表，无法核对自习与课程是否冲突。',
            useExams && '考试附考场、座位号等详情。',
            scheduleStale && '课程表需更新后才能导出。',
            examStale && '考试安排需更新后才能导出。',
        ].filter(Boolean).join('');
        const currentStart = currentSemesterStartValue();
        document.getElementById('calendar-export-description').textContent = currentStart
            ? description
            : `${description} 后台学期日期已过期或未设置，请联系管理员校正；本次导出也可手动输入实际首周星期一。`;
        document.getElementById('calendar-export-start').value = currentStart;
        const error = document.getElementById('calendar-export-error');
        error.textContent = '';
        error.hidden = true;
        if (state.uiModalState.activeModal?.id === 'exams-modal') {
            closeUiModal(state.uiModalState.activeModal);
        }
        openUiModal(document.getElementById('calendar-export-modal'), { initialFocusSelector: '#calendar-export-start' });
    } catch (error) {
        if (error?.name === 'AbortError') return;
        if (generation !== state.academicCacheGeneration) return;
        showUiToast(error.message || '读取日程数据失败', 'error');
    }
}

export function closeCalendarExport() {
    closeUiModal(document.getElementById('calendar-export-modal'));
    exportStudyEntries = [];
    studyExamSnapshot = [];
    state.calendarExportKind = null;
    state.calendarExportData = null;
    state.calendarExportAccount = '';
}

export function unmountCalendar() {
    resources.dispose();
    exportStudyEntries = [];
    studyExamSnapshot = [];
    state.calendarExportKind = null;
    state.calendarExportData = null;
    state.calendarExportAccount = '';
}

export function downloadCalendarExport(event) {
    event.preventDefault();
    const start = document.getElementById('calendar-export-start').value;
    const error = document.getElementById('calendar-export-error');
    const showError = message => {
        error.textContent = message;
        error.hidden = false;
    };
    if (!getCalendarDate(start, 1, 1)) {
        showError('请选择有效的学期首周星期一。');
        return;
    }
    const kind = state.calendarExportKind;
    const data = state.calendarExportData;
    if (!kind || !data || state.calendarExportAccount !== state.currentUsername) {
        showError('账号已切换，请重新打开导出窗口。');
        return;
    }
    const periodTimes = state.userIsFreshman ? PERIOD_TIMES_FRESHMAN : PERIOD_TIMES_DEFAULT;
    const schedule = kind === 'all' ? data.schedule : kind === 'schedule' ? data : {};
    const examList = kind === 'all' ? data.exams : kind === 'exams' ? data : [];
    const courses = buildScheduleCalendarEvents(schedule, start, periodTimes);
    const exams = buildExamCalendarEvents(examList, start);
    // 两个接口的返回版本可能不同，课程和考试保持原样，自习仅保留实际空档。
    const school = [...courses.events, ...exams.events, ...buildExamCalendarEvents(studyExamSnapshot, start).events];
    const study = buildStudyCalendarEvents(exportStudyEntries, start, school, periodTimes);
    const result = {
        events: [...courses.events, ...study.events, ...exams.events]
            .sort((a, b) => `${a.date}${a.start}${a.summary}`.localeCompare(`${b.date}${b.start}${b.summary}`)),
        skipped: courses.skipped + study.skipped + exams.skipped,
    };
    const name = study.events.length
        ? [courses.events.length && '课表', '自习', exams.events.length && '考试'].filter(Boolean).join('、')
        : courses.events.length && exams.events.length ? '课表与考试' : courses.events.length ? '课程表' : '考试安排';
    if (!result.events.length) {
        showError('没有可导出的日程，请检查记录中的日期、节次或时间。');
        return;
    }

    const ics = serializeCalendar(result.events, name, new Date(), state.calendarExportAccount);
    const url = URL.createObjectURL(new Blob([ics], { type: 'text/calendar;charset=utf-8' }));
    const link = document.createElement('a');
    link.href = url;
    link.download = `${name}-${start}.ics`;
    document.body.appendChild(link);
    link.click();
    link.remove();
    window.setTimeout(() => URL.revokeObjectURL(url), 1000);
    closeCalendarExport();
    const skipped = result.skipped ? `，另有 ${result.skipped} 条时间不完整的记录未导出` : '';
    const adjusted = study.adjusted ? '，自习已避开课程、考试和短课间' : '';
    showUiToast(`已生成 ${result.events.length} 条日程${skipped}${adjusted}`, 'success');
}
