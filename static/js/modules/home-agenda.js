import { chinaDateTime } from './schedule-time.js';

export function getBeijingDiffDays(datePart, todayStr = getCalendarChinaToday()) {
    if (!datePart || !/^\d{4}-\d{2}-\d{2}$/.test(datePart) || !todayStr) return null;
    const eventDate = new Date(`${datePart}T00:00:00Z`);
    const todayDate = new Date(`${todayStr}T00:00:00Z`);
    if (Number.isNaN(eventDate.getTime()) || Number.isNaN(todayDate.getTime())) return null;
    return Math.round((eventDate - todayDate) / 86400000);
}

// next.time 只有日期与开始时刻，upcoming.time 通常只有时间段。
// 统一为北京时间再比较，避免把相同地点的连续自习或同名的不同场次合并。
function homeAgendaItem(item, fallbackDate, kind = item.type, status = item.status) {
    const type = kind === 'exam' || kind === 'study' ? kind : 'class';
    const startAt = item.start_at && chinaDateTime(item.start_at);
    const endAt = item.end_at && chinaDateTime(item.end_at);
    const date = startAt?.slice(0, 10) || item.date || String(item.time || '').match(/^\d{4}-\d{2}-\d{2}/)?.[0] || fallbackDate;
    const clocks = String(item.time_range || item.time || '').match(/\d{1,2}:\d{2}/g) || [];
    const start = startAt?.slice(11) || clocks[0]?.padStart(5, '0');
    const end = endAt?.slice(11) || clocks[1]?.padStart(5, '0');
    const endDate = endAt?.slice(0, 10) || date;
    const seat = String(item.seat ?? '').trim();
    const title = String(item.title || { class: '课程', study: '自习', exam: '考试' }[type]).trim();
    const location = String(item.location || '').trim();
    const key = JSON.stringify([type, date, start, endDate, end, title, location, seat]);
    return { ...item, type, status, date, endDate, start, end, title, location, seat, key };
}

function compareHomeTimes(a, b) {
    return a.date.localeCompare(b.date) || (a.start || '99').localeCompare(b.start || '99')
        || Number(b.type === 'exam') - Number(a.type === 'exam');
}

export function buildHomeAgenda(data, today) {
    const events = new Map();
    const add = entry => {
        if (!events.has(entry.key)) events.set(entry.key, entry);
    };
    if (data.current) add(homeAgendaItem(data.current, today, data.current.type, 'current'));
    for (const exam of data.current_exams || []) add(homeAgendaItem(exam, today, 'exam', 'current'));
    if (data.next) add(homeAgendaItem(data.next, today, data.next.type, 'upcoming'));
    for (const item of data.upcoming || []) add(homeAgendaItem(item, data.upcoming_date || today));
    for (const exam of data.upcoming_exams || []) add(homeAgendaItem(exam, today, 'exam', 'upcoming'));

    const all = Array.from(events.values()).sort(compareHomeTimes);
    const live = all.filter(item => item.status === 'current');
    // 兼容旧响应中单独指向其他教学日的 next，筛选后再决定高亮和倒计时。
    const hasClassToday = all.some(item => item.type === 'class' && (item.status === 'current' || item.date === today));
    const future = all.filter(item => {
        if (item.status === 'current' || item.date < today) return false;
        if (item.type !== 'class' || item.date === today) return true;
        return !hasClassToday && getBeijingDiffDays(item.date, today) === 1;
    });
    const current = live.find(item => item.type === 'exam')
        || live.find(item => item.start_at === data.current?.start_at) || live[0];
    const next = future[0];
    // 只把实际显示的课程和自习所在日期的考试并入时间轴。
    const previewDates = new Set(future.filter(item => item.type !== 'exam').map(item => item.date));
    const rows = [...live];
    const exams = [];
    for (const item of future) {
        if (item.type === 'exam' && item.date !== today && !previewDates.has(item.date) && item !== next) exams.push(item);
        else rows.push(item);
    }
    const completed = new Map();
    for (const item of data.completed || []) {
        const entry = homeAgendaItem(item, today, item.type, 'completed');
        if (!events.has(entry.key) && entry.endDate === today) completed.set(entry.key, entry);
    }
    const transfer = current?.type === 'study' && next?.type === 'study'
        && current.end_at && current.end_at === next.start_at && current.location !== next.location;
    return { today, current, next, transfer, live, rows, exams, completed: [...completed.values()].sort(compareHomeTimes) };
}
