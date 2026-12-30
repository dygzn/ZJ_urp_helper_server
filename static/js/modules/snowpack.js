// 每约 2 CSS 像素保存一列真实雪深。横扫和回填的量都是截面积（CSS px²）。
const clamp = n => Math.max(0, Math.min(1, n));
const { sin, cos, PI } = Math;
const START = 30, FULL = 300, REFILL = 150;

function coverage(seconds, mobile) {
    const progress = clamp((seconds - START) / (FULL - START));
    return mobile ? Math.log1p(progress * 90) / Math.log(91) : progress ** .72;
}

export function createBank(width, mobile, ledge = false, previous = null, inset = false) {
    const cap = ledge ? 12 : 32;
    const last = Math.max(1, Math.ceil(width / 2));
    const step = width / last;
    const profile = new Float32Array(last + 1);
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
        for (let i = 0; i <= last; i++) {
            const natural = target * profile[i];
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

    function deposit(x, area) {
        // 三角形分布按离散列归一；越过边界和达到上限的碎雪自然散失。
        const center = Math.round(x / step);
        const radius = Math.ceil(14 / step);
        for (let i = Math.max(0, center - radius); i <= Math.min(last, center + radius); i++) {
            const weight = (radius - Math.abs(i - center)) / (radius * radius);
            heights[i] = Math.min(cap, heights[i] + weight * area / step);
        }
    }

    return { width, cap, mobile, inset, heights, heightAt, advance, consume, sweep, deposit,
        get elapsed() { return elapsed; } };
}
