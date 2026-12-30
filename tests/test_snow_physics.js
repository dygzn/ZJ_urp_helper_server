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
    assert.ok(start >= 10 && start < 11);
    assert.equal(ball.collected, 150);
    assert.equal(play.roll(ball, 130, 450), ball);
    assert.ok(ball.angle > 0 && ball.r > start);
    assert.equal(ball.collected, 600);
    assert.ok(ball.r > start + 1);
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

test('小雪球沿地面拖动时收集真实雪量，反向经过缺口和静止时不再长大', async () => {
    const play = await scene();
    const track = [];
    let depth = 5;
    const snow = {
        ...bounds, floorAt: x => x < 120 ? 400 - depth : 400,
        collect(from, to, radius, remaining) {
            track.push([from, to]);
            assert.ok(radius >= 10 && remaining > 0);
            const area = depth * Math.abs(to - from);
            depth = 0;
            return area;
        }
    };
    play.step(0, snow);
    const ball = place(play, 80);
    const start = ball.r, y = ball.y;
    play.grab(ball, 80, y);
    play.drag(140, y, .2);
    assert.ok(ball.r > start + 1);
    assert.equal(ball.collected, 450);
    assert.equal(ball.y + ball.r, 400);
    const grown = ball.r;
    play.drag(80, y, .2);
    play.drag(80, y, .1);
    play.release(true);
    play.step(.1, snow);
    assert.equal(ball.r, grown);
    assert.deepEqual(track, [[80, 140], [140, 80]]);
});

test('松手后沿起伏雪面惯性滚动，连续路段只收集一次，到上限时停止扣雪', async () => {
    const play = await scene();
    let next = 80, remaining, calls = 0;
    const snow = {
        ...bounds, floorAt: x => 390 + Math.sin(x / 8) * 8,
        collect(from, to, radius, capacity) {
            assert.equal(from, next);
            assert.ok(to > from && radius < 22);
            if (calls++) assert.ok(Math.abs(capacity - remaining) < 1e-8);
            next = to;
            const taken = Math.min((to - from) * 10, capacity);
            remaining = capacity - taken;
            return taken;
        }
    };
    play.step(0, snow);
    const ball = play.roll(null, 80, 4200);
    play.release();
    play.grab(ball, 80, ball.y);
    play.drag(110, ball.y, .08);
    const size = ball.r;
    play.release();
    play.step(.1, snow);
    assert.ok(ball.r > size);
    assert.equal(ball.y + ball.r, snow.floorAt(ball.x));
    assert.equal(next, ball.x);
    play.step(.3, snow);
    assert.equal(ball.r, 22);
    assert.equal(remaining, 0);
    assert.ok(next < ball.x);
});

test('提起、空中移动、落地和缩小视口都不会隔空收集雪', async () => {
    const play = await scene();
    const snow = { ...bounds, collect: () => assert.fail('没有贴地滚动') };
    play.step(0, snow);
    const ball = place(play, 80);
    play.grab(ball, 80, ball.y);
    play.drag(180, 280, .25);
    play.drag(240, 280, .3);
    play.release();
    play.step(.1, snow);
    play.grab(ball, ball.x, ball.y);
    play.drag(350, 400, .5);
    play.release(true);
    play.step(.1, { ...snow, right: 300 });
    assert.equal(ball.collected, 150);
});

test('按下时松雪消耗使地面略微降低，仍可从当前落点继续滚动', async () => {
    const play = await scene();
    let floor = 370;
    const snow = { ...bounds, floorAt: () => floor, collect: () => 100 };
    play.step(0, snow);
    const ball = place(play, 80);
    floor += 1.5;
    play.grab(ball, 80, ball.y);
    play.drag(100, ball.y, .1);
    assert.equal(ball.collected, 250);
    assert.equal(ball.y + ball.r, floor);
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
        assert.deepEqual(position, { x: 200, y: 400 - ball.r, r: ball.r, vx: 0, collected: 150, side: 'floor' });
    }
});

test('横甩撞墙、惯性滚到墙边和向上撞顶按撞击方向只碎一次', async () => {
    for (const [x, y, dt, side] of [
        [410, 295, .32, 'right'], [90, 390, .3, 'left'], [250, 38, .1, 'top']
    ]) {
        const pieces = [];
        const play = await scene({ onBreak: hit => pieces.push(hit) });
        const ball = place(play, 250);
        play.grab(ball, ball.x, ball.y);
        play.drag(x, y, dt);
        play.release();
        play.step(.5, bounds);
        assert.deepEqual(play.balls, []);
        assert.deepEqual(pieces.map(hit => hit.side), [side]);
    }
});

test('快速拖至侧墙后立刻松手会碎，停手、慢拖和取消不会碎', async () => {
    for (const action of ['throw', 'pause', 'slow', 'cancel']) {
        const pieces = [];
        const play = await scene({ onBreak: hit => pieces.push(hit) });
        const ball = place(play, 380);
        play.grab(ball, ball.x, ball.y);
        play.drag(498, ball.y, action === 'slow' ? .8 : .1);
        // 指针还在往外移动，球心已经被墙限制。
        play.drag(500, ball.y, .01);
        if (action === 'pause') play.step(.15, bounds);
        play.release(action === 'cancel');
        play.step(.1, bounds);
        assert.deepEqual(pieces.map(hit => hit.side), action === 'throw' ? ['right'] : []);
        assert.equal(play.balls.length, action === 'throw' ? 0 : 1);
    }
});

test('停在墙边后沿墙竖直拖动不会产生横向撞击', async () => {
    const play = await scene();
    const ball = place(play, 380);
    play.grab(ball, ball.x, ball.y);
    play.drag(500, 330, .1);
    play.step(.12, bounds);
    play.drag(500, 329, .01);
    play.release();
    play.step(.1, bounds);
    assert.equal(ball.vx, 0);
    assert.deepEqual(play.balls, [ball]);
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
    assert.ok(pieces.every(hit => hit.side === 'pair'));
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
