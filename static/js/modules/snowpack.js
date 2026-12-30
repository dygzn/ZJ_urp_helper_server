// 每约 2 CSS 像素保存一列真实雪深。横扫和回填的量都是截面积（CSS px²）。
const clamp = n => Math.max(0, Math.min(1, n));
const { sin, cos, PI } = Math;
const FULL = 300, REFILL = 150;

function coverage(seconds, mobile) {
    const rate = mobile ? 14 : 8;
    return Math.log1p(clamp(seconds / FULL) * rate) / Math.log1p(rate);
}

export function createBank(width, mobile, ledge = false, previous = null, inset = false) {
    const cap = ledge ? 12 : 32;
    const last = Math.max(1, Math.ceil(width / 2));
    const step = width / last;
    const profile = new Float32Array(last + 1);
    const hollows = new Float32Array(last + 1);
    const heights = new Float32Array(last + 1);
    let elapsed = previous?.elapsed ?? 0;
    for (let i = 0; i <= last; i++) {
        const t = i / last, x = t * width;
        const noise = .08 * sin(x * .065) + .04 * sin(x * .137) + .02 * cos(x * .35);
        const shape = ledge
            ? .53 + .17 * cos(10 * t) + .12 * sin(19 * t) + noise
            : .47 + .17 * cos(2 * PI * t) + .1 * cos(23 * t) + .1 * cos(8 * t) + noise;
        const edge = ledge || inset ? Math.min(1, x / 24, (width - x) / 24) : 1;
        const base = mobile ? (ledge ? 3.5 : 7) : 0;
        const peak = ledge ? 10 : 26;
        profile[i] = (base + (peak - base) * Math.max(.23, clamp(shape))) * edge * (2 - edge);
        // 最初是分散的小堆，低处稍晚填满，避免同时浮现一条整齐的边线。
        hollows[i] = .5 + .31 * sin(x * .17) + .18 * cos(x * .37);
        if (previous) heights[i] = previous.heightAt(t * previous.width);
    }

    function heightAt(x) {
        const index = clamp(x / width) * last;
        const i = Math.floor(index);
        return i === last ? heights[i] : heights[i] + (heights[i + 1] - heights[i]) * (index - i);
    }

    function advance(seconds) {
        if (seconds <= elapsed) return;
        const target = coverage(seconds, mobile);
        const fresh = target - coverage(elapsed, mobile) + (seconds - elapsed) / REFILL;
        elapsed = seconds;
        if (!target) return;
        const patchiness = clamp(1 - target / .25) ** 2;
        for (let i = 0; i <= last; i++) {
            const natural = target * profile[i] * (1 - patchiness * hollows[i]);
            if (heights[i] < natural) heights[i] = Math.min(natural, heights[i] + fresh * profile[i]);
        }
    }

    function consume(fraction) {
        const remaining = 1 - clamp(fraction);
        for (let i = 0; i <= last; i++) heights[i] *= remaining;
    }

    function sweep(from, to) {
        const left = Math.min(from, to), right = Math.max(from, to), radius = 23;
        let taken = 0;
        for (let i = Math.max(0, Math.floor((left - radius) / step)); i <= last && i * step <= right + radius; i++) {
            const gap = Math.max(left - i * step, i * step - right, 0);
            const cut = heights[i] * (1 - clamp(gap / radius) ** 2);
            heights[i] -= cut;
            taken += cut * step;
        }
        return taken;
    }

    // 接触带覆盖球心两侧，慢滚时不在已扫空和未扫空的采样点间颠簸。
    function collect(from, to, limit, radius = 0) {
        if (from === to || limit <= 0) return 0;
        const contact = Math.sign(to - from) * radius * .35;
        const start = Math.floor(clamp((from - contact) / width) * last);
        const end = Math.floor(clamp((to + contact) / width) * last);
        const direction = Math.sign(end - start);
        let taken = 0;
        for (let i = start; i !== end && taken < limit; i += direction) {
            const column = direction > 0 ? i + 1 : i;
            const area = Math.min(heights[column] * step, limit - taken);
            taken += area;
            heights[column] = Math.max(0, heights[column] - area / step);
        }
        return taken;
    }

    function deposit(x, area) {
        // 三角形分布按离散列归一；越过边界和达到上限的碎雪自然散失。
        const center = Math.round(x / step);
        const radius = Math.ceil(14 / step);
        for (let i = Math.max(0, center - radius); i <= Math.min(last, center + radius); i++) {
            const weight = (radius - Math.abs(i - center)) / (radius * radius);
            heights[i] = Math.min(cap, heights[i] + weight * area / step);
        }
    }

    return { width, cap, mobile, inset, heights, heightAt, advance, consume, sweep, collect, deposit,
        get elapsed() { return elapsed; } };
}
