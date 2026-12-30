import { state, store } from './modules/store.js';
import { pageResources } from './modules/lifecycle.js';
import * as auth from './modules/auth.js';
import * as router from './modules/router.js';
import * as schedule from './modules/schedule.js';
import * as scheduleGestures from './modules/schedule-gestures.js';
import * as gradeFormat from './modules/grade-format.js';
import { buildFeedbackCard, displayFeedbackList, formatFeedbackContent, formatFeedbackTime, renderRetryState, toggleReplyBox } from './modules/feedback-format.js';
import * as home from './modules/home.js?v=3';
import * as exams from './modules/exams.js';
import * as calendar from './modules/calendar.js';
import { initializeWakeup } from './modules/wakeup.js';
import * as ui from './modules/ui.js';
import * as navigation from './modules/navigation.js';
import * as announcements from './modules/announcements.js';
import * as miniapp from './modules/miniapp.js?v=2';
import * as service from './modules/service.js';
import * as ad from './modules/ad.js';
import { initializeChatIndicators } from './modules/chat-indicators.js';

// 模板中的链接不会在首页下载。首次进入时按原位置插入，保留样式层和主题覆盖顺序。
const pageStyles = new WeakMap();
function loadPageStyles(name) {
    const pending = [];
    for (const slot of document.querySelectorAll(`template[data-page-styles~="${name}"]`)) {
        for (const source of slot.content.querySelectorAll('link[rel="stylesheet"]')) {
            if (!pageStyles.has(source)) {
                const link = source.cloneNode();
                pageStyles.set(source, new Promise((resolve, reject) => {
                    link.onload = () => resolve();
                    link.onerror = () => {
                        pageStyles.delete(source);
                        link.remove();
                        reject(new Error('无法加载页面样式 ' + link.href));
                    };
                }));
                slot.before(link);
            }
            pending.push(pageStyles.get(source));
        }
    }
    return Promise.all(pending);
}

// Keep the existing global entry points. Once imported, calls (including cleanup)
// go straight to the module so subsequent mounts keep their synchronous setup.
function lazyPage(name, load, mount, actions = [], cleanup = []) {
    let loaded, loading, script;
    function prepare() {
        // 预取、快速切页和实际进入共享同一批请求。下载模块本身不查询用户数据。
        script ??= load();
        loading ??= Promise.all([script, loadPageStyles(name)]).then(([module]) => {
            loaded = module;
        }, error => {
            loading = null; // 预取失败后，进入页面时重试缺失的资源。
            throw error;
        });
        return loading;
    }
    for (const entry of document.querySelectorAll(`[data-preload-page="${name}"]`)) {
        const warm = () => {
            if (loading || state.isGuestMode || !state.currentUsername || navigator.connection?.saveData) return;
            prepare().catch(() => {}); // 真正进入时展示失败与重新加载入口。
        };
        entry.addEventListener('pointerenter', warm);
        entry.addEventListener('focus', warm);
    }
    async function startAction(action, args) {
        const { currentPage, currentUsername, academicCacheGeneration } = state;
        const scope = pageResources(currentPage || name).capture();
        if (!scope.isActive()) return;

        const pending = action === mount && currentPage === name
            ? showPageLoading(document.getElementById('page-' + name), scope) : null;
        const current = () => {
            if (!scope.isActive() || state.currentPage !== currentPage) return false;
            if (!state.isGuestMode && state.currentUsername === currentUsername
                && state.academicCacheGeneration === academicCacheGeneration) return true;
            pending?.failed('账号已切换，请重新进入此页面。');
            return false;
        };
        try {
            await prepare();
        } catch (error) {
            if (!current()) return;
            console.error('页面模块加载失败', error);
            if (pending) pending.failed('页面加载失败，请检查网络后重试。');
            else ui.showUiToast('页面加载失败，请刷新网页后重试。', 'error');
            return;
        }
        if (!current()) return;
        pending?.finish();
        return loaded[action](...args);
    }

    const domain = {};
    for (const action of [mount, ...actions]) {
        domain[action] = (...args) => {
            if (state.isGuestMode) return;
            return loaded ? loaded[action](...args) : startAction(action, args);
        };
    }
    // Account changes can reset lab state even before the first visit.
    for (const action of cleanup) domain[action] = (...args) => loaded?.[action](...args);
    return domain;
}

function showPageLoading(page, scope) {
    const body = page.querySelector(':scope > :not([data-page-access-gate], .chat-back)');
    const status = document.createElement('div');
    status.className = 'loading';
    status.setAttribute('role', 'status');
    status.textContent = '加载中...';
    body.hidden = true;
    page.append(status);
    const restore = () => {
        status.remove();
        body.hidden = false;
    };
    const detach = scope.addCleanup(restore);
    return {
        finish() {
            detach();
            restore();
            if (document.activeElement === page) router.focusCurrentPage(page.id.slice(5));
        },
        failed(message) {
            // A failed transitive import can remain cached until a new document loads.
            status.className = 'error-message';
            status.textContent = message;
            const reload = document.createElement('button');
            reload.type = 'button';
            reload.className = 'btn-secondary';
            reload.textContent = '重新加载网页';
            reload.addEventListener('click', () => window.location.reload());
            status.append(reload);
        },
    };
}

// 并行准备成绩页依赖。避免同时从入口和子模块 import 同一文件，WebKit 可能重复下载。
const grades = lazyPage('grades', () => {
    for (const file of ['grade-alerts.js', 'grade-trend.js', 'notices.js']) {
        const link = document.createElement('link');
        link.rel = 'modulepreload';
        link.href = new URL('./modules/' + file, import.meta.url).href;
        document.head.append(link);
    }
    return import('./modules/grades.js?v=10');
}, 'mountGrades', [
    'syncGradesHolidayNotice', 'gradesBackToMenu', 'gradesSelectQuery', 'gradesShowResult',
    'gradesGoToEvaluation', 'gradesRetryEvaluationBlockedQuery', 'gradesRetrySection', 'renderGradesDashboard',
    'gradesLoadDashboard', 'gradesChangeView', 'gradesCloseRecords',
    'gradesLoadLatestSummary', 'gradesShowCurrentSemester', 'gradesShowSemesterPicker',
    'closeSemesterPicker', 'gradesPickSemester', 'gradesLoadFailed', 'gradesLoadGpa',
    'examBackToSemesters', 'gradesShowExamPicker', 'examPickSemester', 'examPickExam',
    'closeExamPicker', 'loadGrades', 'displayGrades',
], ['unmountGrades', 'releaseGradeRecords', 'cancelGradePicker']);
// 这些函数已有同步调用者。只公开原有接口，内部排序和学期匹配不放进 window。
for (const key of Object.keys(gradeFormat)) {
    if (key.startsWith('grades')) grades[key] = gradeFormat[key];
}
const member = lazyPage('member', () => import('./modules/member.js?v=3'), 'mountMember', [
    'loadMemberPage', 'loadMemberStatus', 'renderInvitationLink', 'generateInvitationLink',
    'copyInvitationLink', 'loadInvitationEarnings', 'loadMemberOrders', 'updatePayTypeUI',
    'showPayDialog', 'closePayDialog', 'resumeMemberPay', 'confirmPay', 'showWithdrawDialog',
    'closeWithdrawDialog', 'handleWithdraw',
], ['unmountMember']);
// 同步渲染接口在访客和首页也可用，反馈请求、收件箱和样式随页面加载。
const feedback = {
    buildFeedbackCard, displayFeedbackList, formatFeedbackContent, formatFeedbackTime, renderRetryState, toggleReplyBox,
    ...lazyPage('feedback', () => import('./modules/feedback.js?v=4'), 'mountFeedback',
        ['loadFeedbackPage', 'submitNewFeedback', 'submitFeedbackReply'], ['unmountFeedback']),
};
const evaluation = lazyPage('evaluation', () => import('./modules/evaluation.js?v=20261229'),
    'mountEvaluation', ['doFullEvaluation', 'checkUnevaluatedCourses', 'displayUnevaluatedCourses',
        'doEvaluation', 'oneClickEvaluation'], ['unmountEvaluation']);
const { mountChat, unmountChat } = lazyPage('chat', () => import('./modules/chat.js?v=3'),
    'mountChat', [], ['unmountChat']);
const lab = lazyPage('lab', () => import('./modules/lab.js?v=13'), 'mountLab',
    ['initializeLab', 'loadLabPage'], ['unmountLab', 'resetLabState']);
const courseSelection = lazyPage('course-selection', () => import('./modules/course-selection.js?v=20261229'), 'mountCourseSelection',
    ['switchCourseSelectionView', 'loadCourseSelectionOverview', 'runServerFilter', 'submitSelectedCourses',
        'loadSelectedCourses', 'dropSelectedCourse'], ['unmountCourseSelection']);
const { mountClassrooms } = lazyPage('classrooms', () => import('./modules/classrooms.js?v=20261229'), 'mountClassrooms');
const { mountPapers } = lazyPage('papers', () => import('./modules/papers.js'), 'mountPapers');
const { mountWebpages } = lazyPage('webpages', () => import('./modules/webpages.js'), 'mountWebpages');
// 首屏和考试弹窗共享课表计算函数，只有日程工作台需要网格、自习和导出面板样式。
const schedulePage = lazyPage('schedule', () => schedule, 'mountSchedule', [], ['unmountSchedule']);

const domains = { auth, router, schedule: { ...scheduleGestures, ...schedule }, grades, home, exams, calendar, ui, navigation,
    announcements, miniapp, feedback, member, evaluation, service, lab, courseSelection, ad };

// Modules communicate through imports. This bridge serves existing HTML attributes
// and integrations; new HTML may use URP.auth.openLogin(), URP.router.switchPage(), etc.
window.URP = { ...domains, store, auth: { ...auth, openLogin: auth.showLoginModal } };
for (const domain of Object.values(domains)) {
    for (const [name, action] of Object.entries(domain)) {
        if (typeof action !== 'function' || /^(mount|unmount|initialize|register)/.test(name)) continue;
        window[name] = (...args) => {
            const result = action(...args);
            return result?.catch ? result.catch(error => {
                if (error.name !== 'AbortError') throw error;
            }) : result;
        };
    }
}

router.registerPage('home', { mount: home.mountHome, unmount: home.unmountHome });
router.registerPage('schedule', { mount: schedulePage.mountSchedule, unmount: schedulePage.unmountSchedule });
router.registerPage('grades', { mount: grades.mountGrades, unmount: grades.unmountGrades });
router.registerPage('evaluation', { mount: evaluation.mountEvaluation, unmount: evaluation.unmountEvaluation });
router.registerPage('service-status', { mount: service.mountService, unmount: service.unmountService });
router.registerPage('classrooms', { mount: mountClassrooms });
router.registerPage('papers', { mount: mountPapers });
router.registerPage('webpages', { mount: mountWebpages });
router.registerPage('feedback', { mount: feedback.mountFeedback, unmount: feedback.unmountFeedback });
router.registerPage('member', { mount: member.mountMember, unmount: member.unmountMember });
router.registerPage('lab', { mount: lab.mountLab, unmount: lab.unmountLab });
router.registerPage('course-selection', { mount: courseSelection.mountCourseSelection, unmount: courseSelection.unmountCourseSelection });
router.registerPage('chat', { mount: mountChat, unmount: unmountChat });

ui.registerModalCleanup('exams-modal', exams.unmountExams);
ui.registerModalCleanup('announcement-dialog', announcements.cancelAnnouncementDialogLoad);
ui.registerModalCleanup('grade-record-modal', grades.releaseGradeRecords);
ui.registerModalCleanup('semester-picker-modal', grades.cancelGradePicker);
ui.registerModalCleanup('exam-picker-modal', grades.cancelGradePicker);
ui.registerModalCleanup('calendar-export-modal', calendar.unmountCalendar);

function start() {
    ui.initializeUI();
    initializeWakeup();
    auth.initializeAuth();
    auth.initializeLoginPage();
    navigation.initializeNavigation();
    // checkBindStatus handles missing browser storage. Count ad views only
    // once a signed-in user can actually see the header.
    const stopWatchingLogin = store.subscribe((current, key) => {
        if (key !== 'isGuestMode' || current.isGuestMode) return;
        stopWatchingLogin();
        ad.initializeHeaderAd();
    });
    auth.capturePendingInvitationToken();
    auth.sanitizeIndexUrl();
    state.isGuestMode = true;
    const binding = auth.checkBindStatus();
    announcements.initializeAnnouncements(binding);
    initializeChatIndicators();
    binding.finally(() => miniapp.initializeMiniAppPromo());
}

function startWhenReady() {
    if (document.prerendering) {
        document.addEventListener('prerenderingchange', startWhenReady, { once: true });
        return;
    }
    if (window.apiClient) return start();
    const retry = document.createElement('button');
    retry.className = 'btn-secondary';
    retry.type = 'button';
    retry.textContent = '加载失败，重新加载网页';
    retry.addEventListener('click', () => window.location.reload());
    document.querySelector('.login-pending')?.replaceChildren(retry);
}

if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', startWhenReady, { once: true });
else startWhenReady();
