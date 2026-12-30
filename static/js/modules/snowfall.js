import { createScope } from './lifecycle.js';
import { createSnowballs } from './snowballs.js';
import { createBank } from './snowpack.js';

const clamp = n => Math.max(0, Math.min(1, n));
const figure = seconds => clamp((seconds - 180) / 75);
const MAX_POWDER = 128;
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

function drawBank(ctx, bank, left, floor, colors) {
    const { heights, width, cap } = bank;
    const ridge = new Path2D();
    let peak = 0;
    for (let i = 0; i < heights.length; i++) {
        const height = heights[i];
        peak = Math.max(peak, height);
        ridge.lineTo(left + i * width / (heights.length - 1), floor - height);
    }
    if (!peak) return;
    const fill = ctx.createLinearGradient(0, floor - Math.min(peak, cap * .7), 0, floor);
    fill.addColorStop(0, colors.snow);
    fill.addColorStop(.72, colors.ice);
    fill.addColorStop(1, colors.base);
    ctx.globalAlpha = clamp(peak / 1.5);
    ctx.strokeStyle = colors.shade;
    ctx.lineWidth = Math.min(1.3, peak * .5);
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
        drift: 0, x: random() * width, y: height ? random() * height : -6,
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

function resizeCanvas(ctx, width, height, ratio) {
    const w = Math.round(width * ratio), h = Math.round(height * ratio);
    if (ctx.canvas.width === w && ctx.canvas.height === h) return;
    ctx.canvas.width = w;
    ctx.canvas.height = h;
    ctx.setTransform(w / width, 0, 0, h / height, 0, 0);
}

export function mountSnowfall() {
    const canvas = document.createElement('canvas');
    canvas.className = 'snowfall-canvas';
    canvas.setAttribute('aria-hidden', 'true');
    const ctx = canvas.getContext('2d');
    if (!ctx) return;

    const strip = document.createElement('canvas');
    strip.className = 'snowfall-ledge';
    strip.setAttribute('aria-hidden', 'true');
    strip.hidden = true;
    const stripCtx = strip.getContext('2d');
    const home = document.getElementById('urgent-content');
    const host = home.closest('.urgent-card');
    const nav = document.getElementById('mobile-bottom-nav');
    const root = document.documentElement;
    const { body } = document;
    host.append(strip);
    body.append(canvas);
    const scope = createScope();
    const snowballs = createSnowballs({
        onBreak: shatter,
        onDrag: distance => consume(1 - Math.exp(-distance / 5000)),
    });
    const { world } = snowballs;
    let page, frame, lastFrame, colors, dirty = true;
    let width = 0, height = 0, ground, ledge, brush, finger, bounds;
    let floor, inset, cardLeft, cardY, seconds = 0;
    let movement = 0, travel = 0, gesture = 0, wind = 0, powderDistance = 0;
    const flakes = [], dust = [];
    let scrollPositions = new WeakMap();

    // 卡沿独立于固定画布。仅在布局变化时测一次，滚动由浏览器同步合成。
    function measure() {
        dirty = false;
        colors = root.dataset.colorScheme === 'dark' ? dark : light;
        const oldWidth = width;
        width = Math.max(1, canvas.clientWidth);
        height = Math.max(1, canvas.clientHeight);
        const mobile = width <= 768;
        const ratio = Math.min(devicePixelRatio || 1, 2, Math.sqrt(2400000 / (width * height)));
        resizeCanvas(ctx, width, height, ratio);

        const bar = nav.getBoundingClientRect();
        floor = bar.height ? bar.top : height;
        inset = bar.left > 0 ? Math.min(bar.left + 19, width / 4) : 0;
        const span = width - inset * 2;
        if (ground?.width !== span || ground.mobile !== mobile || ground.inset !== !!inset) {
            endSweep();
            ground = createBank(span, mobile, false, ground, !!inset);
        }
        bounds = {
            left: 0, right: width, top: 0,
            floorAt: x => floor - ground.heightAt(x - inset),
            collect: (from, to, radius, remaining) => ground.collect(from - inset, to - inset, remaining, radius),
        };

        // 收展地址栏时保留原有雪花和速度，避免整个画面闪烁。
        const count = Math.min(180, Math.ceil(width * height / 3800));
        if (oldWidth && oldWidth !== width) for (const p of flakes) p.x *= width / oldWidth;
        while (flakes.length < count) flakes.push(flake(width, floor));
        flakes.length = count;

        const card = page.id === 'page-home' && home.querySelector('.home-day-plan, .home-state-empty');
        const rect = card && card.getBoundingClientRect();
        strip.hidden = !stripCtx || !rect || rect.width <= 32;
        if (strip.hidden) return;
        const origin = host.getBoundingClientRect();
        cardLeft = rect.left + 9;
        cardY = rect.top + window.scrollY + 1;
        const cardWidth = rect.width - 18;
        if (ledge?.width !== cardWidth || ledge.mobile !== mobile) {
            endSweep();
            ledge = createBank(cardWidth, mobile, true, ledge);
        }
        const stripHeight = ledge.cap + 2;
        strip.style.left = (cardLeft - origin.left - host.clientLeft) + 'px';
        strip.style.top = (rect.top + 1 - origin.top - host.clientTop - stripHeight) + 'px';
        strip.style.width = cardWidth + 'px';
        resizeCanvas(stripCtx, cardWidth, stripHeight, ratio);
    }

    function scatter(x, y, count, direction = 0) {
        for (let i = 0; i < count && dust.length < MAX_POWDER; i++) {
            dust.push({ x, y: y - random() * 5, radius: .6 + random() * 1.45,
                vx: (direction || (random() < .5 ? -1 : 1)) * random() * 70,
                vy: -38 - random() * 78, life: .38 + random() * .37, area: 0 });
        }
    }

    function shatter({ x, y, r, vx, vy, collected, side }) {
        // 碎块沿撞击切线扇形飞散。最多 35% 的原雪量在落地时堆回，不能凭最小显示半径造雪。
        const count = Math.ceil(r * 1.8);
        const area = collected * .35 / count;
        const inward = side === 'left' ? 1 : side === 'right' ? -1 : 0;
        if (dust.length + count > MAX_POWDER) dust.splice(0, dust.length + count - MAX_POWDER);
        for (let i = 0; i < count; i++) {
            const angle = PI * (i + random()) / count;
            const speed = 90 + random() * 195;
            // 侧墙碰撞从接触面向屏内散开，保留部分切向速度，随后受重力下落。
            const normal = inward * (55 + speed * sin(angle) * .8);
            const tangent = speed * cos(angle) * .8 + vy * .15;
            dust.push({
                x: inward ? x - inward * r * random() * .8 : x + cos(angle) * r * .7,
                y: y + (random() - .5) * r,
                vx: inward ? normal : cos(angle) * speed + vx * .12,
                vy: inward ? tangent - (floor - y < 55 ? 170 : 40) : side === 'top' ? sin(angle) * speed : -sin(angle) * speed,
                radius: 1 + random() * r * .16, life: 2.5, area,
            });
        }
    }

    function drawPowder(dt) {
        for (let i = dust.length - 1; i >= 0; i--) {
            const p = dust[i];
            p.life -= dt;
            p.x += dt * p.vx;
            p.y += dt * (p.vy + wind * .05);
            p.vy += dt * (p.area ? 930 : 250);
            const landed = p.y + p.radius >= bounds.floorAt(p.x) && p.vy > 0;
            if (landed && p.area) ground.deposit(p.x - inset, p.area);
            if (landed || p.life <= 0 || p.x < 0 || p.x > width) {
                dust[i] = dust[dust.length - 1];
                dust.pop();
                continue;
            }
            ctx.globalAlpha = clamp(p.life * 4);
            dot(ctx, p.x, p.y, p.radius, colors.sky);
            if (p.radius > 1.5) dot(ctx, p.x, p.y - .4, p.radius * .79, colors.snow);
        }
        ctx.globalAlpha = 1;
    }

    function consume(fraction) {
        if (!ground || document.hidden) return;
        ground.consume(fraction);
        ledge?.consume(fraction);
    }

    function onScroll(event) {
        const node = event.target === document ? document.scrollingElement : event.target;
        const top = node.scrollTop;
        const delta = (scrollPositions.get(node) ?? top) - top;
        scrollPositions.set(node, top);
        if (frame == null || !delta || (node !== document.scrollingElement && !page.contains(node))) return;
        movement += delta;
        travel += Math.abs(delta);
    }

    function applyMotion(dt, cardTop) {
        // 同一帧优先取真实滚动量，页面到头或不足一屏时才用手指位移。
        const delta = movement || gesture;
        const distance = travel || Math.abs(gesture);
        movement = travel = gesture = 0;
        const speed = Math.max(-2400, Math.min(2400, delta / Math.max(dt, 1 / 60)));
        wind += (speed - wind) * (1 - Math.exp(-dt * (speed ? 14 : 5)));
        if (!distance) return;
        world.shake(speed);
        consume(1 - Math.exp(-distance / 1700));
        powderDistance += distance;
        if (powderDistance > 38) {
            const count = Math.min(5, Math.floor(powderDistance / 38));
            powderDistance %= 38;
            for (let i = 0; i < count; i++) {
                const onCard = cardTop > 0 && cardTop < floor && random() < .5;
                const bank = onCard ? ledge : ground;
                const x = random() * bank.width, depth = bank.heightAt(x);
                if (depth > 1) scatter(x + (onCard ? cardLeft : inset), (onCard ? cardTop : floor) - depth, 3);
            }
        }
    }

    function draw(dt) {
        if (dirty) measure();
        const cardTop = strip.hidden ? -1 : cardY - window.scrollY;
        ground.advance(seconds);
        ledge?.advance(seconds);
        applyMotion(dt, cardTop);
        world.step(dt, bounds);
        snowballs.render(brush?.ball);

        if (!strip.hidden) {
            stripCtx.clearRect(0, 0, ledge.width, ledge.cap + 2);
            drawBank(stripCtx, ledge, 0, ledge.cap + 2, colors);
        }
        ctx.clearRect(0, 0, width, height);
        ctx.save();
        ctx.beginPath();
        ctx.rect(0, 0, width, floor);
        ctx.clip();
        for (const p of flakes) {
            // 远处小雪花晚一点跟上，近景大雪花随气流先动。松手后速度逐渐回落。
            p.drift += (wind * (.06 + .09 * p.radius) - p.drift) * (1 - Math.exp(-(5 + 4 * p.radius) * dt));
            const oldY = p.y;
            p.y += dt * (p.speed + p.drift);
            p.x += dt * (sin(seconds * .59) * 5 + cos(seconds * .81 + p.phase) * (11 + Math.abs(p.drift) * .09) + 2);
            if (p.x > width + 5) p.x = -4;
            if (p.x < -5) p.x = width + 4;
            const landed = oldY < cardTop && p.y >= cardTop && cardTop >= 0
                && p.x > cardLeft && p.x < cardLeft + ledge.width && random() < .22;
            if (p.y < -8) p.y = floor - 1;
            if (landed || p.y > floor) Object.assign(p, flake(width, 0));
            else drawFlake(ctx, p, seconds, colors);
        }
        ctx.globalAlpha = 1;
        const snowmanX = width - 55;
        if (!world.men.some(man => Math.abs(man.x - snowmanX) < 60)) {
            const amount = figure(seconds) * clamp(ground.heightAt(snowmanX - inset) / 8);
            drawSnowman(ctx, snowmanX, floor, amount, colors);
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
        drawBank(ctx, ground, inset, floor, colors);
        drawPowder(dt);
        ctx.restore();
    }

    function tick() {
        const now = performance.now();
        const moving = travel || gesture || Math.abs(wind) > 10 || dust.length || snowballs.dragging
            || world.balls.some(b => b.vx || b.vy);
        if (now - lastFrame >= (moving ? 15 : 32)) {
            const delta = (now - lastFrame) / 1000;
            lastFrame = now;
            seconds += delta;
            draw(Math.min(delta, .1));
        }
        frame = requestAnimationFrame(tick);
    }

    function invalidate() { dirty = true; }

    function endSweep() {
        if (brush?.ball) world.release();
        brush = null;
    }

    function cancelGesture() {
        snowballs.cancel();
        endSweep();
        finger = null;
    }

    function resetMotion() {
        movement = travel = gesture = wind = powderDistance = 0;
        scrollPositions = new WeakMap();
        scrollPositions.set(document.scrollingElement, window.scrollY);
        for (const p of flakes) p.drift = 0;
    }

    function pause() {
        cancelAnimationFrame(frame);
        frame = null;
        cancelGesture();
        resetMotion();
    }

    function sync() {
        const current = body.hasAttribute('data-auth-view')
            ? document.querySelector('.login-page.active') : document.querySelector('.page.active');
        if (current !== page) {
            cancelGesture();
            resetMotion();
            // 工作区共用一片雪景，换栏目只结束手势。离开或重新进入工作区才清空。
            if (!page?.classList.contains('page') || !current?.classList.contains('page')) {
                seconds = 0;
                dust.length = 0;
                snowballs.clear();
                ground = ledge = null;
            }
            page = current;
            lastFrame = performance.now();
            strip.hidden = true;
        }
        invalidate();
        if (!page || document.hidden || body.classList.contains('ui-locked') || document.querySelector('dialog[open]')) {
            pause();
            if (!page) ctx.clearRect(0, 0, width, height);
        } else if (frame == null) {
            lastFrame = performance.now();
            resetMotion();
            draw(0);
            frame = requestAnimationFrame(tick);
        }
    }

    function sweep(point, pressed = false) {
        if (!ground || frame == null || snowballs.dragging) return;
        const { clientX: x, clientY: y } = point;
        const cardTop = strip.hidden ? -1 : cardY - window.scrollY;
        const onCard = y < cardTop && y > cardTop - 16;
        const bank = onCard ? ledge : ground;
        const left = onCard ? cardLeft : inset;
        const bottom = onCard ? cardTop : floor;
        if (x < left || x > left + bank.width || y >= bottom || y < bottom - bank.cap) return endSweep();
        if (brush?.bank !== bank || brush.pressed !== pressed) {
            endSweep();
            brush = { bank, pressed, start: x, area: 0, ball: null };
        }
        const start = brush.x ?? x;
        if (brush.x !== undefined && Math.abs(x - start) < 3) return;
        brush.x = x;
        const taken = bank.sweep(start - left, x - left);
        brush.area += taken;
        if (pressed && (brush.ball || (Math.abs(x - brush.start) >= 26 && brush.area >= 80))) {
            brush.ball = world.roll(brush.ball, x, brush.area, bottom);
            brush.area = 0;
        }
        if (taken > 1) scatter(x, bottom, 5, x < start ? -1 : 1);
    }

    // 点击、键盘、扫动和滚动都从现有积雪扣除。点击只记按下，避免触屏合成的 click 重复扣雪。
    const passive = { passive: true, capture: true };
    const hasOwnGesture = target => target.closest?.('.snowball, .schedule-swipe-viewport, .agenda-pages, .chat-composer, input, textarea, select');
    scope.listen(document, 'pointerdown', e => {
        if (!e.isPrimary) return;
        consume(.05);
        if (e.pointerType !== 'touch' && e.button === 0 && !hasOwnGesture(e.target)) sweep(e, true);
    }, passive);
    scope.listen(document, 'pointermove', e => {
        if (e.pointerType !== 'touch' && !hasOwnGesture(e.target)) sweep(e, Boolean(e.buttons & 1));
    }, passive);
    scope.listen(document, 'pointerup', endSweep, passive);
    scope.listen(document, 'pointerleave', e => { if (e.pointerType !== 'touch') endSweep(); });
    scope.listen(document, 'keydown', e => { if (!e.repeat) consume(.04); }, passive);
    scope.listen(document, 'scroll', onScroll, passive);
    scope.listen(document, 'wheel', e => {
        if (frame == null || e.ctrlKey) return;
        // 滚轮没有推动页面时仍会拂动雪花，有真实滚动时只按实际位移计算。
        const units = e.deltaMode === 1 ? 16 : e.deltaMode === 2 ? height : 1;
        gesture -= Math.max(-height, Math.min(height, (e.deltaY || e.deltaX) * units));
    }, passive);
    scope.listen(document, 'touchstart', e => {
        if (e.touches.length !== 1) return cancelGesture();
        const touch = e.touches[0];
        if (snowballs.dragging || frame == null || touch.clientY >= floor || hasOwnGesture(e.target)) return;
        finger = { x: touch.clientX, y: touch.clientY, last: touch.clientY };
        sweep(touch, true);
    }, passive);
    scope.listen(document, 'touchmove', e => {
        if (!finger || e.touches.length !== 1) return;
        const touch = e.touches[0];
        const dx = touch.clientX - finger.x, dy = touch.clientY - finger.y;
        if (!finger.axis && Math.max(Math.abs(dx), Math.abs(dy)) > 7) {
            finger.axis = Math.abs(dy) > Math.abs(dx) ? 'y' : 'x';
        }
        if (finger.axis === 'y') {
            gesture += touch.clientY - finger.last;
            endSweep();
        } else sweep(touch, true);
        finger.last = touch.clientY;
    }, passive);
    for (const type of ['touchend', 'touchcancel']) {
        scope.listen(document, type, () => { finger = null; endSweep(); }, passive);
    }

    scope.listen(window, 'resize', invalidate);
    scope.listen(document, 'animationend', e => { if (e.target === page) invalidate(); });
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
    // 只观察日程容器的直接替换。倒计时更新、其他页面滚动都不必遍历整页。
    scope.observe(new MutationObserver(invalidate)).observe(home, { childList: true });
    const resize = scope.observe(new ResizeObserver(invalidate));
    for (const el of [canvas, nav, home, host, document.getElementById('main-content')]) resize.observe(el);
    sync();
    return () => {
        pause();
        snowballs.clear();
        scope.dispose();
        strip.remove();
        canvas.remove();
    };
}
