import { createScope } from './lifecycle.js';
import { createSnowballs } from './snowballs.js';

const START = 30, FULL = 300, SNOWMAN = 180; // 当前页面的前台秒数
const clamp = value => Math.max(0, Math.min(1, value));
function depth(seconds, mobile) {
    const progress = clamp((seconds - START) / (FULL - START));
    // 手机上先形成能看清轮廓的薄雪，随后放慢，仍在第 5 分钟达到上限。
    return mobile ? Math.log1p(progress * 90) / Math.log(91) : progress ** .72;
}
const figure = seconds => clamp((seconds - SNOWMAN) / 75);
const { sin, cos, PI, random } = Math;
const light = { sky: '#719cc5', shade: '#84aace', ice: '#d2e6f8', base: '#bad6ed', snow: '#fff' };
const dark = { sky: '#eef8ff', shade: '#516f94', ice: '#9fc7e9', base: '#6e98bd', snow: '#f1f9ff' };

function dot(ctx, x, y, radius, color) {
    ctx.fillStyle = color;
    ctx.beginPath();
    ctx.arc(x, y, radius, 0, 2 * PI);
    ctx.fill();
}

function drawSnowman(ctx, x, floor, amount, colors, scale = 1) {
    if (!x || amount <= 0) return;
    ctx.save();
    ctx.translate(x, floor - 10 * scale + 30 * (1 - amount));
    ctx.scale(scale, scale);
    ctx.scale(.86 + .25 * amount, .86 + .25 * amount);
    ctx.lineCap = ctx.lineJoin = 'round';
    function line(color, width, ...points) {
        ctx.strokeStyle = color;
        ctx.lineWidth = width;
        ctx.beginPath();
        for (let i = 0; i < points.length; i += 2) ctx.lineTo(points[i], points[i + 1]);
        ctx.stroke();
    }
    function ball(cx, cy, r) {
        const glow = ctx.createRadialGradient(cx - r * .4, cy - r * .5, 0, cx, cy, r);
        glow.addColorStop(.6, colors.snow);
        glow.addColorStop(1, colors.ice);
        dot(ctx, cx, cy, r + .65, colors.shade);
        dot(ctx, cx, cy, r, glow);
    }
    const twig = '#875e40', coal = '#202534', scarf = '#e84a24';
    line(twig, 1.5, -9,-10, -21,-18, -24,-23);
    line(twig, 1.5, -21,-18, -27,-19);
    line(twig, 1.5, 10,-11, 20,-15, 23,-20);
    line(twig, 1.5, 20,-15, 25,-14);
    ball(0, -9, 13);
    ball(-1, -26, 10);
    line('#c33820', 4, 5,-19, 8,-14, 8,-9);
    line(scarf, 4, -10,-19, -3,-17, 5,-18, 9,-19);
    dot(ctx, -4, -27, 1.1, coal);
    dot(ctx, 2, -27, 1.1, coal);
    line('#fc8623', 2, -6,-24, -1,-25);
    dot(ctx, -1, -12, 1.3, coal);
    dot(ctx, -1, -6, 1.3, coal);
    ctx.translate(-1, -33);
    ctx.rotate(.14);
    ctx.fillStyle = '#c33820';
    ctx.beginPath();
    ctx.ellipse(0, 0, 9.5, 8, 0, PI, 2 * PI);
    ctx.fill();
    line(scarf, 4, -9,1, -4,0, 3,0, 9,1);
    dot(ctx, 0, -9, 3.5, colors.ice);
    dot(ctx, -.4, -9.5, 3, colors.snow);
    ctx.restore();
}

// 每两像素一个采样点。每点独立记录扫开的时刻，约五秒后重新落满。
function placeBank(bank, left, floor, width, { mobile, ledge = false, clearance = 28 }) {
    if (bank?.width === width && bank.mobile === mobile && bank.clearance === clearance) {
        bank.left = left;
        bank.floor = floor;
        return bank;
    }
    const count = Math.ceil(width / 2) + 1;
    const profile = new Float32Array(count);
    const swept = bank?.width === width ? bank.swept : new Float32Array(count).fill(-5);
    const peak = ledge ? 10 : 26;
    const limit = Math.max(0, Math.min(peak, clearance - 1));
    // 受限的底栏空隙中按比例保留雪堆起伏，避免所有波峰都被裁成直线。
    const base = Math.min(ledge ? 3.5 : 7, limit * .6);
    for (let i = 0; i < count; i++) {
        const t = i / (count - 1), x = t * width;
        const wave = .08 * sin(x * .065) + .04 * sin(x * .137) + .02 * cos(x * .35);
        const shape = ledge
            ? .53 + .17 * cos(10 * t) + .12 * sin(19 * t) + wave
            : Math.max(.23, .47 + .17 * cos(2 * PI * t) + .1 * cos(23 * t) + .1 * cos(8 * t) + wave);
        const height = mobile ? base + (limit - base) * clamp(shape) : peak * shape;
        const edge = left ? Math.min(1, x / 24, (width - x) / 24) : 1;
        profile[i] = height * edge * (2 - edge);
    }
    return { left, floor, width, profile, swept, mobile, clearance };
}

function snowHeight(bank, i, amount, seconds) {
    const height = Math.max(0, Math.min(bank.profile[i], bank.clearance - 1));
    return height * amount * clamp((seconds - bank.swept[i]) / 5);
}

function drawBank(ctx, bank, amount, seconds, colors) {
    if (amount <= 0 || bank.clearance < 1) return;
    const { left, floor, width, profile } = bank;
    const ridge = new Path2D();
    for (let i = 0; i < profile.length; i++) {
        const height = snowHeight(bank, i, amount, seconds);
        ridge.lineTo(left + i * width / (profile.length - 1), floor - height);
    }
    const fill = ctx.createLinearGradient(0, floor - amount * 17, 0, floor);
    fill.addColorStop(0, colors.snow);
    fill.addColorStop(.72, colors.ice);
    fill.addColorStop(1, colors.base);
    ctx.globalAlpha = clamp(amount * 4);
    ctx.strokeStyle = colors.shade;
    ctx.lineWidth = 1.3;
    ctx.stroke(ridge);
    ridge.lineTo(left + width, floor);
    ridge.lineTo(left, floor);
    ctx.fillStyle = fill;
    ctx.fill(ridge);
    ctx.globalAlpha = 1;
}

function flake(width, height) {
    const size = random();
    return {
        x: random() * width, y: height ? random() * height : -6,
        radius: .65 + size * 1.7, speed: 16 + size * 33, phase: random() * PI * 2,
        star: size > .73 && random() < .24,
    };
}

function drawFlake(ctx, p, time, colors) {
    ctx.globalAlpha = .21 + p.radius * .22;
    if (!p.star) {
        dot(ctx, p.x, p.y, p.radius, colors.sky);
        if (p.radius > 1.3) dot(ctx, p.x - .22, p.y - .3, p.radius * .72, colors.snow);
        return;
    }
    ctx.save();
    ctx.translate(p.x, p.y);
    ctx.rotate(p.phase + time * .23);
    ctx.beginPath();
    for (let arm = 0; arm < 6; arm++) {
        ctx.moveTo(0, 0);
        ctx.lineTo(0, -5);
        ctx.moveTo(-1.45, -3.76);
        ctx.lineTo(0, -2.5);
        ctx.lineTo(1.45, -3.76);
        ctx.rotate(PI / 3);
    }
    ctx.strokeStyle = colors.sky;
    ctx.lineWidth = .9;
    ctx.stroke();
    ctx.restore();
}

// 只在内容或位置变化时测量。避开可见文字、表单和图表，不读取输入值。
function measureContent(page, floor, width) {
    const mask = new Path2D();
    const obstacles = [];
    const range = document.createRange();
    const corners = [width - 55, 55, width * .7, width * .3, width / 2];
    function protect(rect) {
        if (rect.bottom < 0 || rect.top >= floor || !rect.width) return;
        mask.rect(rect.left - 2, rect.top - 1, rect.width + 4, rect.height + 2);
        if (rect.bottom < floor - 62) return;
        for (let i = corners.length - 1; i >= 0; i--) {
            if (rect.right > corners[i] - 31 && rect.left < corners[i] + 31) corners.splice(i, 1);
        }
    }
    function visit(node) {
        if (node.nodeType === Node.TEXT_NODE) {
            if (!node.data.trim()) return;
            range.selectNodeContents(node);
            for (const rect of range.getClientRects()) protect(rect);
            return;
        }
        if (node.nodeType !== Node.ELEMENT_NODE || node.hidden || node.classList.contains('chat-sr-only')) return;
        const rect = node.getBoundingClientRect();
        if (rect.bottom < 0 || rect.top >= floor || rect.right < 0 || rect.left >= width) return;
        if (!rect.width && !rect.height && getComputedStyle(node).display === 'none') return;
        if (node.matches('button, a, summary, input, textarea, select, [contenteditable], .schedule-swipe-viewport, .agenda-pages')) {
            obstacles.push(rect);
        }
        if (node.matches('input, textarea, select, svg, img, canvas, progress, [contenteditable]')) {
            protect(rect);
            return;
        }
        for (const child of node.childNodes) visit(child);
    }
    visit(page);
    return { mask, snowmanX: corners[0], obstacles };
}

export function mountSnowfall() {
    const canvas = document.createElement('canvas');
    canvas.className = 'snowfall-canvas';
    canvas.setAttribute('aria-hidden', 'true');
    const ctx = canvas.getContext('2d');
    if (!ctx) return;
    const scope = createScope();
    const snowballs = createSnowballs();
    const { world } = snowballs;
    const root = document.documentElement;
    const nav = document.getElementById('mobile-bottom-nav');
    const { body } = document;
    let page, frame, lastFrame, dirty = true, colors, mask, snowmanX, obstacles, bounds;
    let width, height, mobile, ground, ledge, brush, flakes = [], dust = [], nextScan = 0;
    let seconds = 0, melting = 0, previousDepth = 0, previousFigure = 0;
    body.append(canvas);

    function measure() {
        dirty = false;
        nextScan = performance.now() + 100;
        colors = root.dataset.colorScheme === 'dark' ? dark : light;
        width = Math.max(1, canvas.clientWidth);
        height = Math.max(1, canvas.clientHeight);
        mobile = width <= 768;
        const ratio = Math.min(devicePixelRatio || 1, 2, Math.sqrt(2400000 / (width * height)));
        const w = Math.round(width * ratio), h = Math.round(height * ratio);
        if (canvas.width !== w || canvas.height !== h) {
            canvas.width = w;
            canvas.height = h;
            ctx.setTransform(w / width, 0, 0, h / height, 0, 0);
            const count = Math.min(180, Math.ceil(width * height / 3800));
            flakes = Array.from({ length: count }, () => flake(width, height));
        }
        const bar = nav.getBoundingClientRect();
        const floor = bar.height ? bar.top : height;
        // 玻璃导航与画布两侧有留白，雪沿胶囊上沿收口。
        const inset = bar.left > 0 ? Math.min(bar.left + 19, width / 4) : 0;
        // 聊天表单外框与底栏相接，输入控件下方的内边距仍能积雪。
        let clearance = 28;
        for (const target of page.querySelectorAll('.schedule-swipe-viewport, .agenda-pages, .chat-composer')) {
            const bounds = target.getBoundingClientRect();
            if (!bounds.height) continue;
            const padding = bar.height && target.matches('.chat-composer')
                ? parseFloat(getComputedStyle(target).paddingBottom) : 0;
            clearance = Math.min(clearance, floor - bounds.bottom + padding);
        }
        ground = placeBank(ground, inset, floor, width - inset * 2, { mobile, clearance });
        const card = page.querySelector('.home-day-plan, .home-state-empty')?.getBoundingClientRect();
        ledge = card?.width > 32
            ? placeBank(ledge, card.left + 9, card.top + 1, card.width - 18, { mobile, ledge: true, clearance: 16 }) : null;
        ({ mask, snowmanX, obstacles } = measureContent(page, floor, width));
        if (ground.clearance < 28) snowmanX = null;
        // 手机底部的通栏入口可能不给雪球留下任何横向空位。让球落在入口上沿，保留入口的触控区域。
        const shelf = mobile && obstacles.find(rect => rect.top > floor - 128 && rect.bottom > floor - 44
            && rect.left <= inset + 22 && rect.right >= width - inset - 22);
        bounds = {
            left: inset, right: width - inset, top: Math.max(0, document.querySelector('.header').getBoundingClientRect().bottom),
            floorAt(x) {
                if (shelf) return shelf.top - 1;
                const index = Math.round(clamp((x - inset) / ground.width) * (ground.profile.length - 1));
                return floor - snowHeight(ground, index, depth(seconds, mobile), seconds);
            },
        };
    }

    function draw(dt) {
        if (dirty && performance.now() >= nextScan) measure();
        const amount = Math.max(depth(seconds, mobile), previousDepth * melting);
        const floor = ground.floor;
        world.step(dt, bounds);
        snowballs.render(obstacles, brush?.ball, bounds);
        ctx.clearRect(0, 0, width, height);
        ctx.save();
        ctx.beginPath();
        ctx.rect(0, 0, width, floor);
        ctx.clip();
        for (const p of flakes) {
            const oldY = p.y;
            p.y += dt * p.speed;
            p.x += dt * (sin(seconds * .59) * 5 + cos(seconds * .81 + p.phase) * 11 + 2);
            if (p.x > width + 5) p.x = -4;
            if (p.x < -5) p.x = width + 4;
            const landed = ledge && oldY < ledge.floor && p.y >= ledge.floor
                && p.x > ledge.left && p.x < ledge.left + ledge.width && random() < .22;
            if (landed || p.y > floor) Object.assign(p, flake(width, 0));
            else drawFlake(ctx, p, seconds, colors);
        }
        ctx.globalAlpha = 1;
        if (ledge && ledge.floor > 0 && ledge.floor < floor - 25) drawBank(ctx, ledge, amount, seconds, colors);
        if (!world.men.some(man => Math.abs(man.x - snowmanX) < 60)) {
            drawSnowman(ctx, snowmanX, floor, Math.max(figure(seconds), previousFigure * melting), colors);
        }
        for (const man of world.men) {
            if (man.born === undefined) {
                man.born = seconds;
                scatter(man.x, man.y - 24, 20);
            }
            const age = clamp((seconds - man.born) / .45);
            const scale = Math.min(1.27, man.r / 14) * (1 - .4 * (1 - age) ** 2 * cos(age * 3 * PI));
            drawSnowman(ctx, man.x, man.y + 6, 1, colors, scale);
        }
        drawBank(ctx, ground, amount, seconds, colors);
        dust = dust.filter(p => (p.life -= dt) > 0);
        for (const p of dust) {
            p.x += p.vx * dt;
            p.y += p.vy * dt;
            p.vy += 215 * dt;
            ctx.globalAlpha = clamp(p.life * 4);
            dot(ctx, p.x, p.y, p.radius, colors.sky);
        }
        ctx.globalAlpha = 1;
        ctx.globalCompositeOperation = 'destination-out';
        ctx.fill(mask);
        ctx.restore();
    }

    function tick() {
        const now = performance.now();
        if (now - lastFrame >= 32) {
            // 飘落位移要限制步长，积雪则按真实前台时间累加。
            const delta = (now - lastFrame) / 1000;
            lastFrame = now;
            seconds += delta;
            melting = Math.max(0, melting - delta / .55);
            draw(Math.min(delta, .1));
        }
        frame = requestAnimationFrame(tick);
    }

    function pause() {
        cancelAnimationFrame(frame);
        frame = null;
        cancelGesture();
    }

    function invalidate() { dirty = true; nextScan = 0; }
    const content = scope.observe(new MutationObserver(invalidate));
    function sync() {
        const current = body.hasAttribute('data-auth-view')
            ? document.querySelector('.login-page.active') : document.querySelector('.page.active');
        if (current !== page) {
            page = current;
            previousDepth = depth(seconds, mobile);
            previousFigure = figure(seconds);
            melting = 1;
            seconds = 0;
            lastFrame = performance.now();
            dust = [];
            snowballs.clear();
            brush = ground = ledge = null;
            content.disconnect();
            if (page) content.observe(page, { subtree: true, childList: true, attributes: true, attributeFilter: ['hidden'] });
        }
        invalidate();
        if (!page || document.hidden || body.classList.contains('ui-locked') || document.querySelector('dialog[open]')) {
            pause();
            if (!page) ctx.clearRect(0, 0, width, height);
        } else if (frame == null) {
            lastFrame = performance.now();
            draw(0);
            frame = requestAnimationFrame(tick);
        }
    }

    function scatter(x, y, count, direction = 0) {
        for (let i = 0; i < count && dust.length < 96; i++) {
            dust.push({ x, y: y - random() * 8, radius: .6 + random() * 1.45,
                vx: (direction || (random() < .5 ? -1 : 1)) * random() * 70,
                vy: -30 - random() * 62, life: .3 + random() * .35 });
        }
    }
    function endSweep() {
        if (brush?.ball) world.release();
        brush = null;
    }
    function cancelGesture() {
        snowballs.cancel();
        endSweep();
    }
    function sweep(point, pressed = false) {
        if (!ground || frame == null || seconds <= START || snowballs.dragging) return;
        const { clientX: x, clientY: y } = point;
        const bank = [ground, ledge].find(b => b && y < b.floor && y > b.floor - b.clearance
            && x >= b.left && x <= b.left + b.width);
        if (!bank) return endSweep();
        if (brush?.bank !== bank || brush.pressed !== pressed) {
            endSweep();
            brush = { bank, pressed, start: x, area: 0, ball: null };
        }
        const start = brush.x ?? x;
        if (brush.x !== undefined && Math.abs(x - start) < 3) return;
        brush.x = x;
        const from = Math.min(start, x) - bank.left, to = Math.max(start, x) - bank.left;
        const step = bank.width / (bank.swept.length - 1);
        const amount = depth(seconds, mobile);
        for (let i = Math.max(0, Math.floor((from - 23) / step)); i < bank.swept.length && i * step < to + 23; i++) {
            const gap = Math.max(from - i * step, i * step - to, 0);
            const before = snowHeight(bank, i, amount, seconds);
            bank.swept[i] = Math.max(bank.swept[i], seconds - 5 * (gap / 23) ** 2);
            brush.area += Math.max(0, before - snowHeight(bank, i, amount, seconds)) * step;
        }
        // 轻触或悬停只扫开雪。按住横扫时，仅用这次真正推开的雪量增大雪球。
        if (pressed && ground.clearance >= 28 && (brush.ball || (Math.abs(x - brush.start) >= 26 && brush.area > 20))) {
            brush.ball = world.roll(brush.ball, x, brush.area, bank.floor);
            brush.area = 0;
        }
        scatter(x, bank.floor, 6, x < start ? -1 : 1);
    }

    // 原生触摸滚动可能中止 Pointer Events。被动监听触摸轨迹，不捕获指针、不取消默认行为。
    const passive = { passive: true, capture: true };
    for (const type of ['pointerdown', 'pointermove']) {
        scope.listen(document, type, e => {
            if (e.pointerType !== 'touch' && !e.target.closest('.snowball')) sweep(e, Boolean(e.buttons & 1));
        }, passive);
    }
    scope.listen(document, 'pointerup', endSweep, passive);
    scope.listen(document, 'pointerleave', e => { if (e.pointerType !== 'touch') endSweep(); });
    for (const type of ['touchstart', 'touchmove']) {
        scope.listen(document, type, e => {
            // 移动浏览器会把底栏上方数像素的触摸也分派给导航，按实际坐标判断。
            if (e.touches.length === 1) sweep(e.touches[0], true);
            else cancelGesture();
        }, passive);
    }
    for (const type of ['touchend', 'touchcancel']) scope.listen(document, type, endSweep, passive);
    // 长列表滚动期间最多每 100ms 测量一次，停止后补上最后的位置。
    scope.listen(document, 'scroll', () => { dirty = true; }, passive);
    scope.listen(document, 'animationend', event => { if (event.target === page) invalidate(); });
    scope.listen(window, 'resize', invalidate);
    scope.listen(window.visualViewport, 'resize', invalidate);
    scope.listen(window, 'blur', cancelGesture);
    scope.listen(document, 'visibilitychange', sync);
    scope.listen(document, 'close', sync, true);
    scope.listen(window, 'pagehide', pause);
    scope.listen(window, 'pageshow', sync);
    const views = scope.observe(new MutationObserver(sync));
    views.observe(root, { attributeFilter: ['data-ui-template', 'data-color-scheme'] });
    views.observe(body, { attributeFilter: ['data-auth-view', 'class'] });
    for (const el of document.querySelectorAll('.page, dialog')) {
        views.observe(el, { attributeFilter: ['class', 'open'] });
    }
    const resize = scope.observe(new ResizeObserver(invalidate));
    resize.observe(canvas);
    resize.observe(nav);
    resize.observe(document.getElementById('main-content'));
    sync();
    return () => {
        pause();
        snowballs.clear();
        scope.dispose();
        canvas.remove();
    };
}
