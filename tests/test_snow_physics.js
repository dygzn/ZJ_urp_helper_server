const assert = require('node:assert/strict');
const test = require('node:test');

const bounds = { left: 20, right: 500, top: 10, floorAt: () => 400 };

async function scene(options) {
    const { createSnowPlay } = await import('../static/js/modules/snow-physics.js');
    const play = createSnowPlay(options);
    play.step(0, bounds);
    return play;
}

function place(play, x) {
    const ball = play.roll(null, x, 150);
    play.release();
    return ball;
}

test('扫开的面积让同一雪球长大并沿雪面转动，停手后原地静止', async () => {
    const play = await scene();
    const ball = play.roll(null, 80, 150);
    const start = ball.r;
    assert.equal(start, 10);
    assert.equal(ball.collected, 150);
    assert.equal(play.roll(ball, 130, 450), ball);
    assert.ok(ball.angle > 0 && ball.r > start);
    assert.equal(ball.collected, 600);
    assert.equal(ball.r, Math.sqrt(600 * .6 / Math.PI));
    play.roll(ball, 200, 10000);
    assert.equal(ball.r, 22);
    const full = ball.collected;
    play.roll(ball, 200, 1000);
    assert.equal(ball.collected, full);
    play.release();
    play.step(.1, bounds);
    assert.equal(ball.x, 200);
    assert.equal(ball.y + ball.r, 400);
    assert.equal(play.balls.length, 1);
});

test('日程卡上滚出的雪球只在松手后离开卡边', async () => {
    const play = await scene();
    const ball = play.roll(null, 300, 300, 160);
    play.step(.1, bounds);
    assert.equal(ball.y + ball.r, 160);
    play.release();
    play.step(.1, bounds);
    assert.ok(ball.y + ball.r > 160 && ball.vy > 0);
    for (let i = 0; i < 20; i++) play.step(.1, bounds);
    assert.equal(ball.x, 300);
    assert.equal(ball.y + ball.r, 400);
});

test('拖动保持抓取偏移，甩出后受重力、墙壁、反弹与滚动阻尼影响', async () => {
    const play = await scene();
    const ball = place(play, 320);
    play.grab(ball, ball.x + 5, ball.y - 3);
    play.drag(445, 287, .3);
    assert.equal(ball.x, 440);
    assert.equal(ball.y, 290);
    play.release();
    play.step(.05, bounds);
    assert.ok(ball.x > 440 && ball.y < 290);
    let wall = false, bounce = false;
    for (let i = 0; i < 80; i++) {
        const vy = ball.vy;
        play.step(.1, bounds);
        wall ||= ball.vx < 0;
        bounce ||= vy > 0 && ball.vy < 0;
        assert.ok(ball.x >= bounds.left + ball.r && ball.x <= bounds.right - ball.r);
        assert.ok(ball.y >= bounds.top + ball.r && ball.y <= 400 - ball.r);
    }
    assert.ok(wall && bounce);
    assert.deepEqual(play.balls, [ball]);
    assert.equal(ball.y + ball.r, 400);
    assert.equal(ball.vx, 0);
    assert.equal(ball.vy, 0);
});

test('高处松手或低处用力下砸只碎一次，回调拿到落点和反弹前的速度', async () => {
    for (const releaseY of [65, 370, 400]) {
        const pieces = [];
        const play = await scene({ onBreak: hit => pieces.push(hit) });
        const ball = place(play, 200);
        play.grab(ball, ball.x, ball.y);
        play.drag(200, Math.min(300, releaseY), .1);
        play.step(.12, bounds);
        if (releaseY > 300) play.drag(200, releaseY, .04);
        play.release();
        assert.equal(play.balls.length, 1);
        for (let i = 0; i < 20; i++) play.step(.1, bounds);
        assert.equal(play.balls.length, 0);
        assert.equal(pieces.length, 1);
        const [{ vy, ...position }] = pieces;
        assert.ok(vy > 850);
        assert.deepEqual(position, { x: 200, y: 400 - ball.r, r: ball.r, vx: 0, collected: 150 });
    }
});

test('大力向上斜抛撞墙后仍会反弹，随后从高处坠落摔碎', async () => {
    const play = await scene();
    const ball = place(play, 320);
    play.grab(ball, ball.x + 5, ball.y - 3);
    play.drag(445, 207, .2);
    play.release();
    play.step(.1, bounds);
    assert.ok(ball.vx < 0 && ball.vy < 0);
    for (let i = 0; i < 20; i++) play.step(.1, bounds);
    assert.equal(play.balls.length, 0);
    assert.equal(ball.y + ball.r, 400);
});

test('日程卡首次滚落不会直接摔碎，之后抓起可重撞侧墙', async () => {
    const pieces = [];
    const play = await scene({ onBreak: hit => pieces.push(hit) });
    const ball = play.roll(null, 250, 150, 50);
    play.release();
    for (let i = 0; i < 20; i++) play.step(.1, bounds);
    assert.deepEqual(play.balls, [ball]);
    assert.equal(ball.y + ball.r, 400);
    play.grab(ball, ball.x, ball.y);
    play.drag(465, 310, .04);
    play.release();
    play.step(.1, bounds);
    assert.equal(play.balls.length, 0);
    assert.equal(pieces.length, 1);
    assert.equal(pieces[0].x, bounds.right - ball.r);
    assert.equal(pieces[0].vx, 850);
    assert.ok(pieces[0].vy < 0);
});

test('相向猛撞时两球各碎一次，不误合成，也不影响旁边的球', async () => {
    const pieces = [];
    const play = await scene({ onBreak: hit => pieces.push(hit) });
    const left = place(play, 100), right = place(play, 350), spare = place(play, 420);
    for (const [ball, x] of [[left, 190], [right, 260]]) {
        play.grab(ball, ball.x, ball.y);
        play.drag(x, ball.y, .05);
        play.release();
    }
    play.step(.1, bounds);
    play.step(.1, bounds);
    assert.deepEqual(play.balls, [spare]);
    assert.equal(play.men.length, 0);
    assert.equal(pieces.length, 2);
    assert.ok(pieces.some(hit => hit.vx > 700));
    assert.ok(pieces.some(hit => hit.vx < -700));
});

test('窄屏夹紧和视口高度恢复不会被当成撞墙或高处摔落', async () => {
    for (const dt of [0, .03]) {
        const pieces = [];
        const play = await scene({ onBreak: hit => pieces.push(hit) });
        const ball = place(play, 270);
        play.grab(ball, ball.x, ball.y);
        play.drag(320, 120, .05);
        play.drag(395, 220, .04);
        play.release();
        const small = { ...bounds, right: 300, floorAt: () => 145 };
        play.step(dt, small);
        play.step(.1, small);
        assert.equal(ball.x + ball.r, small.right);
        assert.equal(ball.y + ball.r, 145);
        for (let i = 0; i < 20; i++) play.step(.1, bounds);
        assert.deepEqual(play.balls, [ball]);
        assert.equal(ball.y + ball.r, 400);
        assert.deepEqual(pieces, []);
    }
});

test('快滑能轻抛雪球，反向滑动逐渐改变速度，手持和缓慢滑动不受影响', async () => {
    const play = await scene();
    const ball = place(play, 70), held = place(play, 200);
    const floor = ball.y;
    play.grab(held, held.x, held.y);
    play.drag(220, 230, .2);
    play.step(.12, bounds);
    play.shake(-80);
    play.step(.05, bounds);
    assert.equal(ball.y, floor);
    play.shake(-1600);
    assert.equal(ball.y, floor);
    play.step(.04, bounds);
    assert.ok(ball.y < floor && ball.vy < 0);
    const before = ball.vy;
    play.shake(1600);
    assert.ok(ball.vy > before && ball.vy < 0);
    assert.deepEqual([held.x, held.y, held.vy], [220, 230, 0]);
    for (let i = 0; i < 20; i++) play.step(.1, bounds);
    assert.equal(ball.y, floor);
    assert.equal(ball.vy, 0);
    assert.equal(play.balls.length, 2);
});

test('连续快滑只轻抛地面上的球，不会在空中不断叠加升力', async () => {
    const play = await scene();
    const ball = place(play, 200);
    const floor = ball.y;
    for (let i = 0; i < 120; i++) {
        play.shake(-5000);
        play.step(1 / 60, bounds);
        assert.ok(ball.y > floor - 25);
    }
    for (let i = 0; i < 10; i++) play.step(.1, bounds);
    assert.equal(ball.y, floor);
});

test('取消拖动或停手再松开都不会把雪球甩出', async () => {
    for (const cancelled of [true, false]) {
        const play = await scene();
        const ball = place(play, 130);
        play.grab(ball, ball.x, ball.y);
        play.drag(230, 180, .03);
        if (!cancelled) {
            play.step(.1, bounds);
            play.step(.1, bounds);
            assert.equal(ball.y, 180);
        }
        play.release(cancelled);
        play.step(.05, bounds);
        assert.equal(ball.x, 230);
        assert.ok(ball.y > 180);
    }
});

test('经过另一个球时不合成，拖到球心或球顶松手才合成', async () => {
    for (const overlap of [true, false]) {
        const play = await scene();
        const ball = place(play, 60), base = place(play, 160);
        play.grab(ball, ball.x, ball.y);
        play.drag(base.x, base.y, .04);
        play.step(.1, bounds);
        assert.equal(play.balls.length, 2);
        play.drag(base.x, overlap ? base.y : base.y - base.r - ball.r, .05);
        play.release();
        assert.equal(play.balls.length, 0);
        assert.equal(play.men.length, 1);
        const man = play.men[0];
        assert.ok(man.r >= 14 && man.r <= 22);
        assert.equal(man.x, base.x);
        assert.equal(man.y, 400);
    }
});

test('高速侧撞传递动量，互相分开而不合成', async () => {
    const play = await scene();
    const ball = place(play, 80), other = place(play, 180);
    play.grab(ball, ball.x, ball.y);
    play.drag(130, ball.y, .03);
    play.release();
    play.step(.1, bounds);
    assert.ok(other.vx > ball.vx && other.x > 180);
    assert.equal(play.balls.length, 2);
    assert.ok(other.x - ball.x >= ball.r + other.r - .01);
    assert.equal(play.men.length, 0);
});

test('同一位置滚出的多个雪球能分开，窄屏留得下刚滚好的大球', async () => {
    const play = await scene();
    const narrow = { ...bounds, right: 260 };
    play.step(0, narrow);
    for (let i = 0; i < 8; i++) place(play, narrow.right);
    for (let i = 0; i < 60; i++) play.step(.1, narrow);
    const ordered = [...play.balls].sort((a, b) => a.x - b.x);
    assert.equal(ordered.length, 8);
    assert.ok(ordered[0].x >= narrow.left + ordered[0].r);
    assert.ok(ordered.at(-1).x <= narrow.right - ordered.at(-1).r);
    for (let i = 1; i < ordered.length; i++) {
        const a = ordered[i - 1], b = ordered[i];
        assert.ok(b.x - a.x >= a.r + b.r - .1);
    }
    for (let i = 0; i < 8; i++) {
        play.roll(null, 210, 10000);
        play.release();
    }
    assert.equal(play.balls.length, 5);
    assert.ok(play.balls.every(ball => ball.r === 22));
});

test('正上方松手，自然下落并稳定堆叠后合成', async () => {
    const play = await scene();
    const ball = place(play, 90), base = place(play, 200);
    play.grab(ball, ball.x, ball.y);
    play.drag(base.x, 140, .1);
    play.step(.1, bounds);
    play.step(.1, bounds);
    play.release();
    assert.equal(play.men.length, 0);
    for (let i = 0; i < 20; i++) play.step(.1, bounds);
    assert.equal(play.men.length, 1);
    assert.equal(play.balls.length, 0);
});

test('限制数量、适配视口变化并在清空时保留数组引用', async () => {
    const play = await scene();
    const { balls, men } = play;
    for (let i = 0; i < 6; i++) {
        const a = place(play, 80), b = place(play, 220 + 40 * i);
        play.grab(a, a.x, a.y);
        play.drag(b.x, b.y, .1);
        play.release();
    }
    assert.equal(men.length, 4);
    for (let i = 0; i < 12; i++) place(play, 40 + i * 35);
    assert.equal(balls.length, 8);
    const next = { left: 40, right: 300, top: 30, floorAt: x => 310 - x / 10 };
    play.step(0, next);
    for (const item of [...balls, ...men]) {
        assert.ok(item.x >= next.left + item.r && item.x <= next.right - item.r);
        assert.ok(item.y <= next.floorAt(item.x));
    }
    play.grab(balls[0], 80, 280);
    play.clear();
    play.release();
    assert.equal(balls.length + men.length, 0);
    assert.equal(play.balls, balls);
    assert.equal(play.men, men);
    assert.equal(place(play, 100).x, 100);
});
