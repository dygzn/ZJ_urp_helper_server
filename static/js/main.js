import { state, store } from './modules/store.js';
import { pageResources } from './modules/lifecycle.js';
import * as auth from './modules/auth.js';
import * as router from './modules/router.js';
import * as schedule from './modules/schedule.js';
import * as scheduleGestures from './modules/schedule-gestures.js';
import * as grades from './modules/grades.js?v=9';
import * as home from './modules/home.js?v=3';
import * as exams from './modules/exams.js';
import * as calendar from './modules/calendar.js';
import { initializeWakeup } from './modules/wakeup.js';
import * as ui from './modules/ui.js';
import * as navigation from './modules/navigation.js';
import * as announcements from './modules/announcements.js';
import * as miniapp from './modules/miniapp.js?v=2';
import * as feedback from './modules/feedback.js?v=3';
import * as member from './modules/member.js?v=3';
import * as evaluation from './modules/evaluation.js?v=20261228';
import * as service from './modules/service.js';
import * as ad from './modules/ad.js';
import { initializeChatIndicators, mountChat, unmountChat } from './modules/chat.js?v=2';

// Keep the existing global entry points. Once imported, calls (including cleanup)
// go straight to the module so subsequent mounts keep their synchronous setup.
function lazyPage(name, load, mount, actions = [], cleanup = []) {
    let loaded;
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
            loaded = await load();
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
    const body = page.querySelector(':scope > :not([data-page-access-gate])');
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

const lab = lazyPage('lab', () => import('./modules/lab.js?v=13'), 'mountLab',
    ['initializeLab', 'loadLabPage'], ['unmountLab', 'resetLabState']);
const courseSelection = lazyPage('course-selection', () => import('./modules/course-selection.js'), 'mountCourseSelection',
    ['switchCourseSelectionView', 'loadCourseSelectionOverview', 'runServerFilter', 'submitSelectedCourses',
        'loadSelectedCourses', 'dropSelectedCourse'], ['unmountCourseSelection']);
const { mountClassrooms } = lazyPage('classrooms', () => import('./modules/classrooms.js?v=20261229'), 'mountClassrooms');
const { mountPapers } = lazyPage('papers', () => import('./modules/papers.js'), 'mountPapers');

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
router.registerPage('schedule', { mount: schedule.mountSchedule, unmount: schedule.unmountSchedule });
router.registerPage('grades', { mount: grades.mountGrades, unmount: grades.unmountGrades });
router.registerPage('evaluation', { mount: evaluation.mountEvaluation, unmount: evaluation.unmountEvaluation });
router.registerPage('service-status', { mount: service.mountService, unmount: service.unmountService });
router.registerPage('classrooms', { mount: mountClassrooms });
router.registerPage('papers', { mount: mountPapers });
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
    announcements.initializeAnnouncements();
    initializeChatIndicators();
    auth.checkBindStatus().finally(() => miniapp.initializeMiniAppPromo());
}

if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start, { once: true });
else start();
