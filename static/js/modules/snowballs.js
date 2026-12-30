import { createSnowPlay } from './snow-physics.js';

// 画布始终可穿透，雪球各自持有一个可聚焦的触控目标。
export function createSnowballs() {
    const world = createSnowPlay();
    const buttons = new Map();
    let grip = null;

    function grab(ball, id, x, y) {
        const button = buttons.get(ball);
        world.grab(ball, x, y);
        grip = { ball, button, id, x, y, time: performance.now() };
        button.setAttribute('aria-pressed', 'true');
    }

    function release(cancelled = false) {
        if (!grip) return;
        const { button, id } = grip;
        grip = null;
        world.release(cancelled);
        button.setAttribute('aria-pressed', 'false');
        if (id !== 'keyboard' && button.hasPointerCapture(id)) button.releasePointerCapture(id);
    }

    function move(x, y) {
        if (x === grip.x && y === grip.y) return;
        const time = performance.now();
        world.drag(x, y, (time - grip.time) / 1000);
        Object.assign(grip, { x, y, time });
        position(grip.button, grip.ball);
    }

    function createButton(ball) {
        const button = document.createElement('button');
        button.className = 'snowball';
        button.type = 'button';
        button.setAttribute('aria-label', '雪球');
        button.setAttribute('aria-description', '拖到另一颗雪球上堆雪人。可用方向键移动，按回车放下。');
        button.setAttribute('aria-pressed', 'false');
        button.addEventListener('pointerdown', event => {
            if (!event.isPrimary || event.button !== 0) return;
            release(true);
            button.setPointerCapture(event.pointerId);
            grab(ball, event.pointerId, event.clientX, event.clientY);
        });
        button.addEventListener('pointermove', event => {
            if (grip?.id === event.pointerId) move(event.clientX, event.clientY);
        });
        button.addEventListener('pointerup', event => {
            if (grip?.id !== event.pointerId) return;
            move(event.clientX, event.clientY);
            release();
        });
        button.addEventListener('lostpointercapture', event => {
            if (grip?.id === event.pointerId) release(true);
        });
        button.addEventListener('keydown', event => {
            if (grip && grip.id !== 'keyboard') return;
            if (event.key === 'Escape') return release(true);
            const direction = { ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1] }[event.key];
            if (!direction) return;
            event.preventDefault();
            if (!grip) grab(ball, 'keyboard', ball.x, ball.y);
            move(ball.x + 10 * direction[0], ball.y + 10 * direction[1]);
        });
        button.addEventListener('click', event => {
            if (event.detail !== 0) return;
            if (grip) release();
            else grab(ball, 'keyboard', ball.x, ball.y);
        });
        button.addEventListener('blur', () => {
            if (grip?.ball === ball) release(true);
        });
        document.body.append(button);
        buttons.set(ball, button);
        return button;
    }

    function position(button, ball) {
        button.style.transform = `translate3d(${ball.x - 22}px, ${ball.y - 22}px, 0)`;
        button.style.setProperty('--ball-size', ball.r * 2 + 'px');
        button.style.setProperty('--ball-angle', ball.angle + 'rad');
    }

    function render(obstacles, rolling, bounds) {
        for (const [ball, button] of buttons) {
            if (world.balls.includes(ball)) continue;
            button.remove();
            buttons.delete(ball);
        }
        for (const ball of world.balls) {
            const button = buttons.get(ball) || createButton(ball);
            // 手指抓住的球始终可见。经过页面控件时仅让出重合的触控区域。
            const cuts = [0, 0, 0, 0];
            if (grip?.ball !== ball && ball !== rolling) {
                for (const rect of obstacles) {
                    if (ball.x + 22 <= rect.left || ball.x - 22 >= rect.right
                        || ball.y + 22 <= rect.top || ball.y - 22 >= rect.bottom) continue;
                    const edges = [rect.bottom - ball.y, ball.x - rect.left, ball.y - rect.top, rect.right - ball.x];
                    const distance = Math.min(...edges);
                    const side = edges.indexOf(distance);
                    cuts[side] = Math.max(cuts[side], 22 + distance);
                }
            }
            const cut = Math.max(...cuts);
            const blocked = cut > 16;
            if (blocked && !ball.vx && !ball.vy) {
                // 雪堆抬高或页面滚动后，停在控件上的球向最近的空隙滚开。
                const open = x => {
                    if (x < bounds.left + ball.r || x > bounds.right - ball.r) return false;
                    const y = bounds.floorAt(x) - ball.r;
                    return !obstacles.some(rect => x + 16 > rect.left && x - 16 < rect.right
                        && y + 16 > rect.top && y - 16 < rect.bottom);
                };
                for (let dx = 12; dx <= 144; dx += 12) {
                    const sign = open(ball.x - dx) ? -1 : open(ball.x + dx) ? 1 : 0;
                    if (!sign) continue;
                    world.rollAside(ball, sign * (dx + 4));
                    break;
                }
            }
            button.style.clipPath = cut && !blocked ? `inset(${cuts.join('px ')}px)` : '';
            button.style.pointerEvents = blocked || rolling === ball ? 'none' : '';
            button.style.opacity = blocked ? '.25' : '';
            position(button, ball);
        }
    }

    function clear() {
        release(true);
        world.clear();
        for (const button of buttons.values()) button.remove();
        buttons.clear();
    }

    return { world, render, clear, cancel: () => release(true), get dragging() { return !!grip; } };
}
