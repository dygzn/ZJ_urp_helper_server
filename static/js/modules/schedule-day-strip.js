// 按学期连续编号。拖动时只有浮点位置变化，落定后才同步周表和自习请求。
const weekday = day => '周' + '一二三四五六日'[day - 1];
const DAY_MS = 86400000;

export function mountDayStrip(view, scope, { minWeek, maxWeek, preview, commit, displayWeek }) {
    const days = view.querySelector('.agenda-days');
    const track = days.querySelector('.agenda-track');
    const pages = view.querySelector('.agenda-pages');
    const list = pages.querySelector('.agenda-list');
    const caption = view.querySelector('#schedule-day-caption');
    const picker = view.querySelector('#schedule-day-date');
    const todayButton = view.querySelector('#schedule-day-today');
    const reduced = window.matchMedia('(prefers-reduced-motion: reduce)');
    const last = (maxWeek - minWeek + 1) * 7 - 1;
    const clamp = value => Math.max(0, Math.min(last, value));
    const weekAt = i => minWeek + Math.floor(i / 7);
    const dayAt = i => i % 7 + 1;
    const toIndex = (week, day) => (week - minWeek) * 7 + day - 1;
    const dateIndex = date => (Date.parse(date) - Date.parse(picker.min)) / DAY_MS;
    const buttons = [];
    const previews = new Map();
    let semester, today, todayIndex;
    let pitch = 0, half = 0, width = 0;
    let selected = 0, position = 0, highlighted = -1;
    let pointer = null, frame = null, timer = null, destination = null;
    let suppressClick = false;

    function fillDates() {
        picker.min = semester ? getCalendarDate(semester, minWeek, 1) : '';
        picker.max = semester ? getCalendarDate(semester, maxWeek, 7) : '';
        picker.hidden = !semester;
        todayIndex = dateIndex(today);
        for (let i = 0; i <= last; i++) {
            const week = weekAt(i), day = dayAt(i);
            const date = semester ? getCalendarDate(semester, week, day) : '';
            const button = document.createElement('button');
            button.type = 'button';
            button.dataset.agendaWeek = week;
            button.dataset.agendaDay = day;
            button.dataset.date = date;
            button.tabIndex = -1;
            button.inert = true;
            button.setAttribute('aria-pressed', 'false');
            const label = document.createElement('span');
            label.textContent = date === today ? '今天' : weekday(day);
            if (date === today) button.setAttribute('aria-current', 'date');
            button.append(label);
            if (date) {
                const number = document.createElement('strong');
                number.textContent = date.endsWith('-01') ? Number(date.slice(5, 7)) + '/1' : Number(date.slice(8));
                button.append(number);
            }
            button.setAttribute('aria-label', (date || '第 ' + week + ' 周') + ' ' + weekday(day));
            buttons[i] = button;
        }
        track.replaceChildren(...buttons);
        highlighted = -1;
    }

    function highlight(index) {
        const before = buttons[highlighted];
        const followFocus = track.contains(document.activeElement);
        if (before) {
            before.tabIndex = -1;
            before.setAttribute('aria-pressed', 'false');
        }
        for (let i = Math.max(0, highlighted - half); i <= highlighted + half && i <= last; i++) {
            if (Math.abs(index - i) > half) buttons[i].inert = true;
        }
        for (let i = Math.max(0, index - half); i <= Math.min(last, index + half); i++) buttons[i].inert = false;
        const current = buttons[index];
        current.tabIndex = 0;
        current.setAttribute('aria-pressed', 'true');
        if (followFocus && current !== document.activeElement) current.focus({ preventScroll: true });
        const date = current.dataset.date;
        const year = date.slice(0, 4) !== today.slice(0, 4) ? date.slice(0, 4) + '年' : '';
        caption.textContent = (date ? year + Number(date.slice(5, 7)) + '月' + Number(date.slice(8)) + '日 ' : '')
            + weekday(dayAt(index));
        picker.value = date;
        todayButton.hidden = !(todayIndex >= 0 && todayIndex <= last) || todayIndex === index;
        if (weekAt(highlighted) !== weekAt(index)) displayWeek(weekAt(index));
        highlighted = index;
    }

    // 正式列表始终只有一个，保留滚动位置、详情引用和焦点。相邻页只用于跟手预览。
    function movePage(page, delta) {
        page.style.transform = delta ? 'translate3d(' + (delta * 100) + '%,0,0)' : '';
        page.style.opacity = delta ? String(Math.max(0, 1 - Math.abs(delta) * 0.76)) : '';
    }

    function draw(value) {
        position = clamp(value);
        const index = Math.round(position);
        // WebKit 会取整百分比位移的参考宽度，按实际格宽计算避免学期末累计偏移。
        track.style.transform = 'translate3d(' + (-position * pitch) + 'px,0,0)';
        if (highlighted !== index) highlight(index);
        const pagePosition = reduced.matches ? index : position;
        const left = Math.floor(pagePosition), right = Math.ceil(pagePosition);
        movePage(list, Math.max(-1, Math.min(1, selected - pagePosition)));
        for (const [key, page] of previews) {
            if (key < left || key > right || key === selected) {
                page.remove();
                previews.delete(key);
            }
        }
        for (let i = left; i <= right; i++) {
            if (i === selected) continue;
            if (!previews.has(i)) {
                const page = document.createElement('div');
                page.className = 'agenda-preview';
                page.inert = true;
                page.setAttribute('aria-hidden', 'true');
                page.innerHTML = preview(weekAt(i), dayAt(i));
                pages.append(page);
                previews.set(i, page);
            }
            movePage(previews.get(i), i - pagePosition);
        }
    }

    function measure() {
        if (view.hidden || !buttons.length) return;
        width = days.clientWidth;
        pitch = track.getBoundingClientRect().width;
        if (!pitch) return;
        const count = Math.round((width / pitch - 1) / 2);
        if (half !== count) {
            half = count;
            buttons.forEach((button, i) => { button.inert = Math.abs(i - highlighted) > half; });
        }
        draw(position);
    }

    function stop() {
        if (frame !== null) scope.cancelAnimationFrame(frame);
        if (timer !== null) scope.clearTimeout(timer);
        frame = timer = destination = null;
        view.classList.remove('is-browsing');
    }

    function cancel() {
        const drag = pointer;
        pointer = null;
        if (drag && view.hasPointerCapture(drag.id)) view.releasePointerCapture(drag.id);
        stop();
        if (buttons.length) draw(selected);
    }

    function settle(index, opener) {
        const keepFocus = opener && (document.activeElement === opener || track.contains(document.activeElement)
            || (opener === todayButton && document.activeElement === document.body));
        stop();
        const changed = selected !== index;
        selected = index;
        draw(index);
        if (changed) commit(weekAt(index), dayAt(index));
        if (keepFocus) buttons[index].focus({ preventScroll: true });
    }

    function glide(value, velocity = 0, focus = false) {
        stop();
        const target = clamp(Math.round(value));
        const opener = focus && document.activeElement;
        const start = position, delta = target - start, distance = Math.abs(delta);
        if (reduced.matches || distance < .001 || distance > 8) return settle(target, opener);
        view.classList.add('is-browsing');
        destination = target;
        const duration = Math.min(435, 155 + Math.sqrt(distance) * 74);
        // 以松手速度进入曲线，速度最终归零，且不越过目标日期。
        const slope = velocity ? Math.max(0, Math.min(2.95, velocity * duration / delta)) : 1.5;
        const began = performance.now();
        const tick = now => {
            const t = Math.max(0, (now - began) / duration);
            if (t >= 1) return settle(target, opener);
            draw(start + delta * (t * t * (3 - 2 * t) + slope * t * (1 - t) ** 2));
            frame = scope.requestAnimationFrame(tick);
        };
        frame = scope.requestAnimationFrame(tick);
    }

    function pointerDown(event) {
        suppressClick = false;
        if (!event.isPrimary || event.button !== 0 || !pitch) return;
        const strip = days.contains(event.target);
        if (!strip && !pages.contains(event.target)) {
            cancel();
            return;
        }
        const interrupted = destination !== null || timer !== null;
        stop();
        pointer = { id:event.pointerId, x:event.clientX, y:event.clientY, start:position,
            strip, interrupted, samples:[[event.timeStamp, event.clientX]] };
    }

    function pointerMove(event) {
        const drag = pointer;
        if (!drag || event.pointerId !== drag.id) return;
        if (event.pointerType === 'mouse' && !event.buttons) return cancel();
        const dx = event.clientX - drag.x, dy = event.clientY - drag.y;
        if (!drag.moving) {
            if (Math.max(Math.abs(dx), Math.abs(dy)) < 5) return;
            if (Math.abs(dx) <= Math.abs(dy) * 1.2) {
                pointer = null;
                if (drag.interrupted) glide(position);
                return;
            }
            drag.moving = true;
            view.setPointerCapture(drag.id);
            view.classList.add('is-browsing');
        }
        drag.samples.push([event.timeStamp, event.clientX]);
        while (drag.samples.length > 2 && drag.samples[1][0] < event.timeStamp - 85) drag.samples.shift();
        drag.value = drag.start - (drag.strip ? dx / pitch : Math.max(-1, Math.min(1, dx / width)));
        if (frame === null) frame = scope.requestAnimationFrame(() => {
            frame = null;
            draw(drag.value);
        });
    }

    function release(event) {
        const drag = pointer;
        if (!drag || event.pointerId !== drag.id) return;
        pointer = null;
        if (!drag.moving && !drag.interrupted) return;
        suppressClick = true;
        stop();
        if (event.type !== 'pointerup') return draw(selected);
        if (!drag.moving) return glide(position);
        draw(drag.value);
        const first = drag.samples[0], end = drag.samples.at(-1);
        const speed = reduced.matches || event.timeStamp - end[0] > 65 ? 0
            : (first[1] - end[1]) / Math.max(16, end[0] - first[0]);
        if (!drag.strip) {
            const delta = drag.x - end[1];
            const step = Math.abs(delta) > 44 || Math.abs(speed) > .36 ? Math.sign(delta) : 0;
            return glide(Math.round(drag.start) + step, speed / width);
        }
        const velocity = Math.abs(speed) < .2 ? 0 : speed / pitch;
        glide(position + Math.max(-4.8, Math.min(4.8, velocity * 115)), velocity);
    }

    scope.listen(view, 'pointerdown', pointerDown);
    scope.listen(view, 'pointermove', pointerMove);
    scope.listen(window, 'pointerup', release, true);
    scope.listen(window, 'pointercancel', release, true);
    scope.listen(window, 'blur', () => {
        if (pointer || frame !== null || timer !== null) cancel();
    });
    scope.listen(view, 'lostpointercapture', event => { if (event.target === view) release(event); });
    scope.listen(view, 'click', event => {
        if (suppressClick && event.detail) {
            suppressClick = false;
            event.preventDefault();
            event.stopPropagation();
        }
    }, true);
    scope.listen(track, 'click', event => {
        const button = event.target.closest('[data-agenda-day]');
        if (!button) return;
        glide(toIndex(Number(button.dataset.agendaWeek), Number(button.dataset.agendaDay)), 0, true);
    });
    scope.listen(track, 'keydown', event => {
        if (!['ArrowLeft', 'ArrowRight'].includes(event.key)) return;
        event.preventDefault();
        glide((destination ?? highlighted) + (event.key === 'ArrowLeft' ? -1 : 1), 0, true);
    });
    scope.listen(days, 'wheel', event => {
        const dx = event.shiftKey && !event.deltaX ? event.deltaY : event.deltaX;
        if (!pitch || pointer || event.ctrlKey || !dx || (!event.shiftKey && Math.abs(dx) < Math.abs(event.deltaY))) return;
        event.preventDefault();
        stop();
        view.classList.add('is-browsing');
        draw(position + dx * (event.deltaMode === 1 ? 16 : 1) / pitch);
        timer = scope.setTimeout(() => glide(position), 85);
    }, { passive:false });
    scope.listen(todayButton, 'click', () => glide(todayIndex, 0, true));
    scope.listen(picker, 'change', () => {
        if (picker.value && picker.validity.valid) glide(dateIndex(picker.value), 0, true);
        else picker.value = buttons[selected].dataset.date;
    });
    if (typeof ResizeObserver === 'function') {
        const observer = scope.observe(new ResizeObserver(measure));
        observer.observe(track);
    } else scope.listen(window, 'resize', measure);
    scope.addCleanup(() => {
        cancel();
        track.replaceChildren();
    });

    return {
        cancel,
        get activeButton() { return buttons[selected]; },
        get week() { return weekAt(highlighted); },
        get moving() { return pointer?.moving || destination !== null || timer !== null; },
        sync(week, day, start, now) {
            const index = clamp(toIndex(week, day));
            const rebuild = start !== semester || today !== now;
            if (rebuild || selected !== index) cancel();
            // 自习等异步结果在手指按住期间也可能返回。
            for (const [i, page] of previews) page.innerHTML = preview(weekAt(i), dayAt(i));
            if (rebuild) {
                semester = start;
                today = now;
                fillDates();
            }
            if (rebuild || selected !== index) position = selected = index;
            measure();
        },
        shiftWeek(delta) {
            const target = (destination ?? highlighted) + delta * 7;
            if (target >= 0 && target <= last) glide(target);
        },
    };
}
