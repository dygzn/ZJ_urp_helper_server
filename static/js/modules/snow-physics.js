// 坐标和半径按视口 CSS 像素计，时间按秒计。
const clamp = (value, low, high) => Math.min(high, Math.max(low, value));
const friction = 3.2;

export function createSnowPlay() {
    const balls = [], men = [];
    let bounds, held, grip;

    function fitX(x, r) {
        const margin = Math.min(r, (bounds.right - bounds.left) / 2);
        return clamp(x, bounds.left + margin, bounds.right - margin);
    }

    function confine(ball, dt = 0) {
        const x = fitX(ball.x, ball.r);
        const floor = bounds.floorAt(x) - ball.r;
        const y = clamp(ball.y, bounds.top + ball.r, floor);
        if (dt) {
            if (x !== ball.x) ball.vx *= -.52;
            if (y === floor && ball.vy >= 0) {
                ball.vy = ball.vy > 75 ? -.36 * ball.vy : 0;
                ball.vx *= Math.exp(-friction * dt);
                if (Math.abs(ball.vx) < 3) ball.vx = 0;
            } else if (y > ball.y) ball.vy *= -.45;
        }
        ball.x = x;
        ball.y = y;
    }

    function roll(ball, x, area, baseY) {
        if (!ball) {
            ball = { x, y: 0, r: 10, angle: 0, vx: 0, vy: 0 };
            balls.push(ball);
        }
        held = ball;
        grip = null;
        // 将扫开的薄雪压实后，按圆面积累加。
        ball.r = Math.min(22, Math.sqrt(ball.r ** 2 + area * .4 / Math.PI));
        // 只在滚雪球时为新球腾出地面，窄屏上至少保留一对。
        let width = balls.reduce((sum, b) => sum + 2 * b.r, 0);
        while (balls.length > 8 || (balls.length > 2 && width > bounds.right - bounds.left)) {
            width -= 2 * balls.shift().r;
        }
        const next = fitX(x, ball.r);
        ball.angle += (next - ball.x) / ball.r;
        ball.x = next;
        ball.y = (baseY ?? bounds.floorAt(next)) - ball.r;
        confine(ball);
        return ball;
    }

    function grab(ball, x, y) {
        held = ball;
        grip = { dx: ball.x - x, dy: ball.y - y, idle: 0 };
        ball.vx = ball.vy = 0;
    }

    function drag(x, y, dt) {
        if (!grip) return;
        const prevX = held.x, prevY = held.y;
        held.x = x + grip.dx;
        held.y = y + grip.dy;
        confine(held);
        grip.idle = 0;
        const seconds = Math.max(dt, 1 / 120);
        held.vx = clamp((held.x - prevX) / seconds, -850, 850);
        held.vy = clamp((held.y - prevY) / seconds, -850, 850);
        held.angle += (held.x - prevX) / held.r;
    }

    function placeMan(man) {
        man.x = fitX(man.x, 2 * man.r);
        man.y = bounds.floorAt(man.x);
    }

    function merge(a, b) {
        balls.splice(balls.indexOf(a), 1);
        balls.splice(balls.indexOf(b), 1);
        const man = { x: b.x, y: b.y, r: clamp(Math.max(a.r, b.r), 14, 22) };
        placeMan(man);
        if (men.length === 4) men.shift();
        men.push(man);
    }

    function release(cancelled = false) {
        if (!held) return;
        if (cancelled) held.vx = held.vy = 0;
        else if (grip) {
            const base = balls.find(b => {
                if (b === held) return false;
                const dx = Math.abs(b.x - held.x), dy = b.y - held.y, span = b.r + held.r;
                return Math.hypot(dx, dy) < .7 * span || (dx < .45 * span && dy > 0 && dy <= span + 4);
            });
            if (base) merge(held, base);
        }
        held = grip = null;
    }

    function collide() {
        for (let i = 0; i < balls.length; i++) {
            for (let j = i + 1; j < balls.length; j++) {
                const a = balls[i], b = balls[j];
                if (a === held || b === held) continue;
                const dx = b.x - a.x, dy = b.y - a.y, span = a.r + b.r;
                const distance = Math.hypot(dx, dy);
                if (distance >= span) continue;
                // 自由落体仅在下球着地、两球低速且上下对齐时合成。
                const base = dy > 0 ? b : a;
                if (Math.abs(dx) < .35 * span && Math.abs(dy) > .7 * span
                    && base.y + base.r >= bounds.floorAt(base.x) - 1
                    && Math.hypot(a.vx, a.vy, b.vx, b.vy) < 85) {
                    return merge(base === a ? b : a, base);
                }
                // 沿球心连线分开，两球等质量，仅交换靠近方向的速度。
                const nx = distance ? dx / distance : 1, ny = distance ? dy / distance : 0;
                const shift = (span - distance) / 2;
                const impulse = .74 * Math.max(0, (a.vx - b.vx) * nx + (a.vy - b.vy) * ny);
                a.x -= nx * shift;
                a.y -= ny * shift;
                b.x += nx * shift;
                b.y += ny * shift;
                a.vx -= nx * impulse;
                a.vy -= ny * impulse;
                b.vx += nx * impulse;
                b.vy += ny * impulse;
                confine(a);
                confine(b);
            }
        }
    }

    function step(dt, nextBounds) {
        bounds = nextBounds;
        for (const man of men) placeMan(man);
        if (grip && (grip.idle += dt) >= .1) held.vx = held.vy = 0;
        // 短步进避免低帧率下高速雪球穿透。零步长只刷新视口。
        const count = Math.max(1, Math.ceil(dt * 120));
        const h = dt / count;
        for (let i = 0; i < count; i++) {
            for (const ball of balls) {
                if (ball === held || !h) {
                    confine(ball);
                    continue;
                }
                const start = ball.x;
                ball.vy = Math.min(1200, ball.vy + 1500 * h);
                ball.x += ball.vx * h;
                ball.y += ball.vy * h;
                confine(ball, h);
                ball.angle += (ball.x - start) / ball.r;
            }
            if (h) collide();
        }
    }

    function clear() {
        balls.length = men.length = 0;
        held = grip = null;
    }

    // 按滚动阻尼反算初速度，让被控件挡住的球自然滚到空处。
    function rollAside(ball, distance) {
        ball.vx = distance * friction;
    }

    return { balls, men, roll, grab, drag, release, step, clear, rollAside };
}
