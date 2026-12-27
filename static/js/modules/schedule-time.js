// 按北京时间展示教务课程，按实际起止时间判断重叠。
export function chinaDateTime(value) {
    const date = new Date(value);
    if (!Number.isFinite(date.getTime())) return '';
    return new Date(date.getTime() + 8 * 3600000).toISOString().slice(0, 16);
}

export function slotDate(week, day, semesterStart) {
    const date = new Date(`${semesterStart}T00:00:00Z`);
    if (!Number.isFinite(date.getTime())) return '';
    date.setUTCDate(date.getUTCDate() + (week - 1) * 7 + day - 1);
    return date.toISOString().slice(0, 10);
}

function clockMinutes(clock) {
    const [hour, minute] = clock.split(':');
    return Number(hour) * 60 + Number(minute);
}

export function splitCourseByDay(course) {
    const begin = chinaDateTime(course.start_at);
    const finish = chinaDateTime(course.end_at);
    if (!begin || !finish || finish <= begin) return [];
    const parts = [];
    const startDate = begin.slice(0, 10);
    const endDate = finish.slice(0, 10);
    let date = startDate;
    for (let i = 0; date <= endDate && i < 183; i++) {
        const startMinute = date === startDate ? clockMinutes(begin.slice(11)) : 0;
        const endMinute = date === endDate ? clockMinutes(finish.slice(11)) : 1440;
        if (endMinute > startMinute) parts.push({ date, startMinute, endMinute, raw: course });
        const next = new Date(`${date}T00:00:00Z`);
        next.setUTCDate(next.getUTCDate() + 1);
        date = next.toISOString().slice(0, 10);
    }
    return parts;
}

export function exactCoursesForWeek(source, week, semesterStart, periodTimes) {
    const lower = slotDate(week, 1, semesterStart);
    const upper = slotDate(week, 7, semesterStart);
    const result = [];
    for (const courses of Object.values(source || {})) {
        for (const course of courses || []) {
            if (!course.start_at || !course.end_at) continue;
            for (const segment of splitCourseByDay(course)) {
                if (segment.date < lower || segment.date > upper) continue;
                const rows = [];
                periodTimes.forEach((time, i) => {
                    if (segment.startMinute < clockMinutes(time.end) && segment.endMinute > clockMinutes(time.start)) {
                        rows.push(i + 1);
                    }
                });
                result.push({
                    raw: course, start: segment.startMinute, end: segment.endMinute,
                    day: new Date(`${segment.date}T00:00:00Z`).getUTCDay() || 7,
                    section: rows[0] || null,
                    duration: rows.length ? rows.at(-1) - rows[0] + 1 : 0,
                    date: segment.date,
                });
            }
        }
    }
    return result;
}

export function courseClockLabel(course) {
    const start = chinaDateTime(course.start_at);
    const end = chinaDateTime(course.end_at);
    if (!start || !end) return '';
    return start.slice(0, 10) === end.slice(0, 10)
        ? `${start.slice(11)}–${end.slice(11)}`
        : `${start.slice(5, 10)} ${start.slice(11)} 至 ${end.slice(5, 10)} ${end.slice(11)}`;
}

export function hasCourseTimeConflict(course, courses, date, periodTimes) {
    function interval(item) {
        const raw = item.raw || {};
        if (raw.start_at && raw.end_at) return [Date.parse(raw.start_at), Date.parse(raw.end_at)];
        const parts = item.kind === 'exam'
            ? item.time?.split('-')
            : [periodTimes[item.section - 1]?.start, periodTimes[item.section + item.duration - 2]?.end];
        if (!parts?.[0] || !parts[1]) return null;
        return [Date.parse(`${date}T${parts[0]}:00+08:00`), Date.parse(`${date}T${parts[1]}:00+08:00`)];
    }
    const own = interval(course);
    return !!own && courses.some(other => {
        if (other === course || (course.raw && other.raw === course.raw)) return false;
        const span = interval(other);
        return span && own[0] < span[1] && own[1] > span[0];
    });
}
