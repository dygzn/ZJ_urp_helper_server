import { state, store } from './modules/store.js';
import * as auth from './modules/auth.js';
import * as router from './modules/router.js';
import * as schedule from './modules/schedule.js';
import * as scheduleGestures from './modules/schedule-gestures.js';
import * as grades from './modules/grades.js?v=8';
import * as home from './modules/home.js?v=3';
import * as exams from './modules/exams.js';
import * as calendar from './modules/calendar.js';
import { initializeWakeup } from './modules/wakeup.js';
import * as ui from './modules/ui.js';
import * as navigation from './modules/navigation.js';
import * as announcements from './modules/announcements.js';
import * as miniapp from './modules/miniapp.js';
import * as feedback from './modules/feedback.js';
import * as member from './modules/member.js';
import * as evaluation from './modules/evaluation.js';
import * as service from './modules/service.js';
import * as lab from './modules/lab.js?v=9';
import { mountClassrooms } from './modules/classrooms.js';
import * as courseSelection from './modules/course-selection.js';
import * as ad from './modules/ad.js';
import { initializeChatIndicators, mountChat, unmountChat } from './modules/chat.js';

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
