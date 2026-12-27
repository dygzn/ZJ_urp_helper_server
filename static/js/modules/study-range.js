const MIN = 6 * 60;
const MAX = 23 * 60;
const STEP = 5;
const pad = n => String(n).padStart(2, '0');
const clock = minutes => `${pad(Math.floor(minutes / 60))}:${pad(minutes % 60)}`;

function parseClock(input) {
    const value = input.trim().normalize('NFKC');
    const match = /^(\d{1,2})(?::?(\d{2}))?$/.exec(value);
    if (!match || Number(match[2]) > 59) return NaN;
    return Number(match[1]) * 60 + Number(match[2] || 0);
}

function valid(start, end) {
    return Number.isInteger(start) && Number.isInteger(end) && MIN <= start && start < end && end <= MAX;
}

export function mountStudyRange(root, scope, onChange) {
    root.classList.add('study-range');
    root.innerHTML = `
        <div class="study-range-fields">
            <label>开始时间<input type="text" inputmode="numeric" autocomplete="off" enterkeyhint="done" maxlength="5"></label>
            <span aria-hidden="true">至</span>
            <label>结束时间<input type="text" inputmode="numeric" autocomplete="off" enterkeyhint="done" maxlength="5"></label>
            <output aria-label="自习时长"></output>
        </div>
        <div class="study-range-error" role="alert"></div>
        <div class="study-track">
            <div class="study-track-line"></div>
            <input type="range" min="360" max="1380" step="1" aria-label="调整开始时间">
            <input type="range" min="360" max="1380" step="1" aria-label="调整结束时间">
        </div>
        <div class="study-range-scale" aria-hidden="true">
            <span>06:00</span><span>12:00</span><span>18:00</span><span>23:00</span>
        </div>
        <div class="study-range-presets" role="group" aria-label="按作息选择时段">
            <button type="button">上午</button><button type="button">下午</button>
            <button type="button">晚上</button><button type="button">全天</button>
        </div>
        <details class="study-periods" hidden>
            <summary>按节次选择</summary>
            <div class="study-place">
                <label>开始节次<select></select></label>
                <label>结束节次<select></select></label>
            </div>
        </details>`;

    const fields = root.querySelectorAll('input[type="text"]');
    const sliders = root.querySelectorAll('input[type="range"]');
    const presets = root.querySelectorAll('button');
    const lessonFields = root.querySelectorAll('select');
    const duration = root.querySelector('output');
    const error = root.querySelector('.study-range-error');
    let ranges = [[500, 715], [850, 1065], [1140, 1240], [500, 1240]];
    let values = ranges[0].slice();
    let committed = values.slice();

    const get = () => ({ start: values[0], end: values[1] });

    function render() {
        const [start, end] = values;
        const hours = Math.floor((end - start) / 60);
        const minutes = (end - start) % 60;
        duration.textContent = (hours ? `${hours}小时` : '') + (minutes ? `${minutes}分` : '');
        error.textContent = '';
        values.forEach((value, i) => {
            fields[i].value = clock(value);
            lessonFields[i].value = String(value);
            if (lessonFields[i].selectedIndex < 0) lessonFields[i].selectedIndex = 0;
            sliders[i].value = value;
            sliders[i].setAttribute('aria-valuetext', clock(value));
        });
        sliders[0].setAttribute('aria-valuemax', end - 1);
        sliders[1].setAttribute('aria-valuemin', start + 1);
        const position = value => `${100 * (value - MIN) / (MAX - MIN)}%`;
        root.style.setProperty('--study-start', position(start));
        root.style.setProperty('--study-end', position(end));
        // Native thumb centers travel from 12px to width - 12px.
        const middle = ((start + end) / 2 - MIN) / (MAX - MIN);
        root.style.setProperty('--study-middle', `calc(${100 * middle}% + ${12 - 24 * middle}px)`);
        presets.forEach((button, i) => {
            const [from, to] = ranges[i];
            button.title = `${clock(from)} 至 ${clock(to)}`;
            button.setAttribute('aria-pressed', String(start === from && end === to));
        });
    }

    function set(start, end) {
        if (!valid(start, end)) return;
        values = [start, end];
        committed = values.slice();
        render();
    }

    function commit() {
        if (values.every((v, i) => v === committed[i])) return;
        committed = values.slice();
        onChange(get());
    }

    function setPeriods(periods) {
        if (!Array.isArray(periods)) return;
        const next = [[0, 3], [4, 7], [8, 9], [0, 9]].map(([a, b]) => [periods[a]?.[0], periods[b]?.[1]]);
        if (!next.every(([a, b]) => valid(a, b))) return;
        ranges = next;
        root.querySelector('details').hidden = false;
        lessonFields.forEach((select, i) => {
            const custom = new Option('自选时间', '');
            custom.disabled = true;
            select.replaceChildren(custom, ...periods.map((pair, index) =>
                new Option('第 ' + (index + 1) + ' 节', String(pair[i]))));
        });
        render();
    }

    lessonFields.forEach((select, i) => scope.listen(select, 'change', () => {
        const index = select.selectedIndex;
        if (index < 1) return;
        values[i] = Number(select.value);
        if (values[0] >= values[1]) values[1 - i] = Number(lessonFields[1 - i].options[index].value);
        render();
        commit();
    }));

    fields.forEach((field, i) => {
        scope.listen(field, 'focus', () => field.select());
        scope.listen(field, 'input', () => { error.textContent = ''; });
        scope.listen(field, 'keydown', event => {
            if (event.key === 'Enter') {
                event.preventDefault();
                field.blur();
            }
        });
        scope.listen(field, 'change', () => {
            const next = values.slice();
            next[i] = parseClock(field.value);
            // 先输入较晚的开始时间或较早的结束时间时，另一端随动，避免要求特定输入顺序。
            if (next[0] >= next[1]) {
                const length = values[1] - values[0];
                if (i === 0) next[1] = Math.min(MAX, next[0] + length);
                else next[0] = Math.max(MIN, next[1] - length);
            }
            if (!valid(...next)) {
                render();
                error.textContent = !Number.isFinite(next[i]) || next[i] < MIN || next[i] > MAX
                    ? '请输入 06:00 至 23:00 的时间，如 0820。'
                    : '结束时间须晚于开始时间。';
                return;
            }
            values = next;
            render();
            commit();
        });
    });

    sliders.forEach((slider, i) => {
        const move = value => {
            values[i] = i === 0 ? Math.min(values[1] - 1, value) : Math.max(values[0] + 1, value);
            render();
        };
        scope.listen(slider, 'input', () => move(Math.round(Number(slider.value) / STEP) * STEP));
        scope.listen(slider, 'change', commit);
        scope.listen(slider, 'keydown', event => {
            const step = event.shiftKey ? 1 : STEP;
            const delta = { ArrowRight: step, ArrowUp: step, ArrowLeft: -step, ArrowDown: -step }[event.key];
            if (!delta) return;
            event.preventDefault();
            move(Math.min(MAX, Math.max(MIN, values[i] + delta)));
            commit();
        });
    });

    presets.forEach((button, index) => scope.listen(button, 'click', () => {
        values = ranges[index].slice();
        render();
        commit();
    }));

    render();
    return { get, set, setPeriods };
}
