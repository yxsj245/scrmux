import assert from 'node:assert/strict';
import { mkdir } from 'node:fs/promises';
import { chromium } from 'playwright';

const output = 'output/playwright';
await mkdir(output, { recursive: true });

const devices = [
    { device_id: '127.0.0.1:5557', device_type: 'android', device_uuid: 'alpha', ark_adaptive: true, device_display_name: 'Alpha-Android12' },
    { device_id: '127.0.0.1:5558', device_type: 'android', device_uuid: 'beta', ark_adaptive: true, device_display_name: 'Beta-Android12' },
    { device_id: '127.0.0.1:5559', device_type: 'android', device_uuid: 'gamma', ark_adaptive: true, device_display_name: 'Gamma-Android16' },
    { device_id: '127.0.0.1:5560', device_type: 'android', device_uuid: 'ignored', ark_adaptive: true, device_display_name: 'Ignored-Android12' },
    { device_id: '127.0.0.1:5561', device_type: 'android', device_uuid: 'stopped', ark_adaptive: true, device_display_name: 'Stopped-Android12' },
    { device_id: '127.0.0.1:5562', device_type: 'android', device_uuid: 'blocked', ark_adaptive: true, device_display_name: 'Blocked-Android12' },
    { device_id: '127.0.0.1:5563', device_type: 'android', device_uuid: 'unregistered', ark_adaptive: true, device_display_name: 'Unregistered-Android12' },
];
const rows = [
    { name: 'Alpha-Android12', port: 5557, state: 'running', registered: true },
    { name: 'Beta-Android12', port: 5558, state: 'running', registered: true },
    { name: 'Gamma-Android16', port: 5559, state: 'running', registered: true },
    { name: 'Ignored-Android12', port: 5560, state: 'running', registered: true },
    { name: 'Stopped-Android12', port: 5561, state: 'exited', registered: true },
    { name: 'Blocked-Android12', port: 5562, state: 'running', registered: true, reason: '数据挂载与实例配置不符，请修复后刷新。' },
    { name: 'Unregistered-Android12', port: 5563, state: 'running', registered: false },
    { name: 'Orphan-Android12', port: 5564, state: 'running', registered: true },
];

async function installMocks(page, { codecs = true } = {}) {
    await page.addInitScript(({ codecs }) => {
        try {
            localStorage.setItem('scrmux_ignored_devices', JSON.stringify(['ignored']));
            localStorage.setItem('scrmux_lang', 'zh');
        } catch { /* 非页面上下文 */ }

        const mock = window.__mosaicMock = {
            requests: [], responseMode: 'normal',
            aborted: 0, cancels: 0, created: 0, closed: 0, framesClosed: 0,
            configs: [], chunks: [], painted: [], pending: [], outputs: [], enqueueErrors: 0,
            holdDecode: false, controller: null,
        };
        window.__mosaicReleaseDecode = () => {
            mock.holdDecode = false;
            for (const emit of mock.pending.splice(0)) emit();
        };

        if (codecs) {
            window.EncodedVideoChunk = class {
                constructor(init) {
                    this.type = init.type;
                    this.timestamp = init.timestamp;
                    this.data = init.data;
                }
            };
            window.VideoDecoder = class {
                constructor(init) {
                    this.output = init.output;
                    this.error = init.error;
                    this.state = 'unconfigured';
                    this.decoded = 0;
                    mock.created += 1;
                }
                configure(config) {
                    this.state = 'configured';
                    mock.configs.push(config);
                }
                decode(chunk) {
                    mock.chunks.push({
                        type: chunk.type, timestamp: chunk.timestamp,
                        bytes: Array.from(chunk.data),
                    });
                    const color = this.decoded++ === 0 ? '#ff0000' : '#00ff00';
                    const emit = () => {
                        if (this.state === 'closed') return;
                        const canvas = document.querySelector('.player canvas');
                        if (!canvas) return;
                        const frame = {
                            displayWidth: canvas.width,
                            displayHeight: canvas.height,
                            __mosaic: { color },
                            close: () => { mock.framesClosed += 1; },
                        };
                        mock.outputs.push(color);
                        this.output(frame);
                    };
                    if (mock.holdDecode) mock.pending.push(emit);
                    else setTimeout(emit, 0);
                }
                close() {
                    if (this.state === 'closed') return;
                    this.state = 'closed';
                    mock.closed += 1;
                }
            };
        } else {
            Object.defineProperty(window, 'VideoDecoder', { value: undefined, configurable: true });
            Object.defineProperty(window, 'EncodedVideoChunk', { value: undefined, configurable: true });
        }

        const drawImage = CanvasRenderingContext2D.prototype.drawImage;
        CanvasRenderingContext2D.prototype.drawImage = function (source, ...args) {
            if (source?.__mosaic) {
                this.fillStyle = source.__mosaic.color;
                this.fillRect(0, 0, this.canvas.width, this.canvas.height);
                mock.painted.push(source.__mosaic.color);
                return;
            }
            return drawImage.call(this, source, ...args);
        };

        const realFetch = window.fetch.bind(window);
        window.fetch = (input, init = {}) => {
            const raw = typeof input === 'string' ? input : input instanceof Request ? input.url : String(input);
            const url = new URL(raw, location.href);
            if (url.pathname !== '/api/device/local-android/mosaic') return realFetch(input, init);
            mock.requests.push({
                method: init.method || 'GET',
                body: init.body ? JSON.parse(init.body) : null,
            });
            if (mock.responseMode === 'httpError') {
                return Promise.resolve(new Response(JSON.stringify({ error: '所选端口不可用，请重试。' }), {
                    status: 409, headers: { 'Content-Type': 'application/json' },
                }));
            }

            const encoder = new TextEncoder();
            let controller;
            let stopped = false;
            const stream = new ReadableStream({
                start(value) { controller = value; mock.controller = value; },
                cancel() { stopped = true; mock.cancels += 1; },
            });
            init.signal?.addEventListener('abort', () => { mock.aborted += 1; }, { once: true });

            const lengthPrefixed = payload => {
                const packet = new Uint8Array(payload.length + 4);
                new DataView(packet.buffer).setUint32(0, payload.length, false);
                packet.set(payload, 4);
                return packet;
            };
            const concatenate = parts => {
                const out = new Uint8Array(parts.reduce((sum, part) => sum + part.length, 0));
                let offset = 0;
                for (const part of parts) { out.set(part, offset); offset += part.length; }
                return out;
            };
            const firstFrame = concatenate([
                new Uint8Array([0, 0, 0, 1, 0x67, 0x64, 0x00, 0x28, 0xaa]),
                new Uint8Array([0, 0, 0, 1, 0x68, 0xee, 0x3c, 0x80]),
                new Uint8Array([0, 0, 0, 1, 0x65, 0x88, 0x84, 0x21, 0xa0]),
            ]);
            const secondFrame = new Uint8Array([0, 0, 0, 1, 0x41, 0x9a, 0x22, 0x11]);
            const send = payload => {
                if (stopped) return;
                const packet = lengthPrefixed(payload);
                const cut = Math.min(3, packet.length);
                try {
                    controller.enqueue(packet.subarray(0, cut));
                    if (cut < packet.length) controller.enqueue(packet.subarray(cut));
                } catch { mock.enqueueErrors += 1; }
            };
            const sendError = text => {
                if (stopped) return;
                const bytes = encoder.encode(text);
                const packet = new Uint8Array(4 + bytes.length);
                packet.set(bytes, 4);
                try {
                    controller.enqueue(packet.subarray(0, 5));
                    controller.enqueue(packet.subarray(5));
                } catch { mock.enqueueErrors += 1; }
            };
            setTimeout(() => {
                send(firstFrame);
                setTimeout(() => {
                    if (stopped) return;
                    if (mock.responseMode === 'streamError') {
                        sendError('板端采集失败，请检查端口');
                        stopped = true;
                        controller.close();
                    } else {
                        send(secondFrame);
                    }
                }, 45);
            }, 0);
            return Promise.resolve(new Response(stream, {
                status: 200, headers: { 'Content-Type': 'application/octet-stream' },
            }));
        };
    }, { codecs });
}

async function setupRoutes(page, origin) {
    await page.route('**/*', async route => {
        const req = route.request();
        const url = new URL(req.url());
        if (url.origin !== origin) return route.abort();
        const path = url.pathname;
        if (path === '/api/console/bootstrap') return route.fulfill({ json: { role: 'admin', login_method: 'password' } });
        if (path === '/api/device/list') return route.fulfill({ json: { devices } });
        if (path === '/api/device/local-android' && req.method() === 'GET') return route.fulfill({ json: { devices: rows } });
        if (path === '/api/device/local-android/mosaic') return route.fulfill({ status: 500, json: { error: '测试未拦截多屏请求' } });
        if (path.startsWith('/api/')) return route.fulfill({ json: path.includes('configDescription') ? [] : {} });
        if (path.startsWith('/screen/')) return route.fulfill({ contentType: 'text/html', body: '<div id="toolbar-container"></div>' });
        const file = path === '/console' ? 'public/console/index.html' : path.startsWith('/static/') ? 'public' + path : 'public/console' + path;
        try { await route.fulfill({ path: file }); } catch { await route.abort(); }
    });
}

async function newMockPage(browser, origin, options = {}) {
    const context = await browser.newContext({ viewport: { width: 1280, height: 800 }, locale: 'zh-CN' });
    const page = await context.newPage();
    page.setDefaultTimeout(5000);
    await installMocks(page, options);
    await setupRoutes(page, origin);
    return { context, page };
}

async function openPicker(page) {
    await page.getByRole('button', { name: '多屏预览' }).click();
    const dialog = page.locator('.dialog[aria-label="多屏预览"]');
    await dialog.getByRole('checkbox').first().waitFor();
    return dialog;
}

async function chooseAndStart(page, names) {
    const dialog = await openPicker(page);
    for (const name of names) await dialog.getByRole('checkbox', { name: new RegExp(name) }).check();
    await dialog.getByRole('button', { name: /开始预览/ }).click();
    await dialog.waitFor({ state: 'hidden' });
}

async function waitReady(page) {
    await page.locator('.player canvas.ready').waitFor();
}

async function mockState(page) {
    return page.evaluate(() => {
        const mock = window.__mosaicMock;
        return {
            requests: mock.requests, aborted: mock.aborted, cancels: mock.cancels,
            created: mock.created, closed: mock.closed, framesClosed: mock.framesClosed,
            configs: mock.configs, chunks: mock.chunks, painted: [...mock.painted],
            outputs: [...mock.outputs], enqueueErrors: mock.enqueueErrors,
        };
    });
}

async function testHappyPath(browser, origin, width) {
    const { context, page } = await newMockPage(browser, origin);
    await page.setViewportSize({ width, height: 800 });
    await page.goto(origin + '/console');
    const dialog = await openPicker(page);
    assert.equal(await dialog.getByRole('checkbox').count(), 3, '只应列出已登记、运行中、无禁用原因且与可用设备匹配的本机安卓');
    for (const absent of ['Ignored-Android12', 'Stopped-Android12', 'Blocked-Android12', 'Unregistered-Android12', 'Orphan-Android12']) {
        assert.equal(await dialog.getByText(absent).count(), 0, `${absent} 不应可选`);
    }
    assert(await dialog.getByRole('button', { name: /开始预览/ }).isDisabled(), '未选满 2 台时不能开始');
    for (const name of ['Alpha-Android12', 'Beta-Android12', 'Gamma-Android16']) {
        await dialog.getByRole('checkbox', { name: new RegExp(name) }).check();
    }
    assert(await dialog.getByRole('button', { name: /开始预览/ }).isEnabled());
    await page.screenshot({ path: `${output}/mosaic-picker-${width}.png`, animations: 'disabled' });

    await page.evaluate(() => { window.__mosaicMock.holdDecode = true; });
    await dialog.getByRole('button', { name: /开始预览/ }).click();
    await dialog.waitFor({ state: 'hidden' });
    await page.getByText(/正在连接并等待首帧/).waitFor();
    await page.waitForFunction(() => window.__mosaicMock.configs.length === 1);

    const canvas = page.locator('.player canvas');
    const box = await canvas.boundingBox();
    assert(box && box.width > 0 && box.height > 0);
    assert(Math.abs(box.width / box.height - 288 / 480) < 0.02, '画布应保持每格 288×480 的比例');
    assert(box.x >= 0 && box.x + box.width <= width + 1 && box.y >= 0 && box.y + box.height <= 801, '画布应在视口内');
    assert.equal(await canvas.getAttribute('width'), '576');
    assert.equal(await canvas.getAttribute('height'), '960');
    assert.equal(await canvas.evaluate(el => el.classList.contains('ready')), false);
    assert.equal(await page.locator('.player').getByRole('button', { name: '退出预览' }).count(), 1);

    if (width > 500) {
        await page.mouse.click(box.x + box.width * 0.25, box.y + box.height * 0.75);
        await page.waitForTimeout(80);
        assert.equal((await mockState(page)).aborted, 0, '首帧到达前点击不应退出或抢占串流');
        assert.equal(await page.locator('.ark-player iframe').count(), 0);
    }

    let state = await mockState(page);
    assert.deepEqual(state.requests[0], { method: 'POST', body: { ports: [5557, 5558, 5559] } });
    assert.deepEqual(state.configs[0], {
        codec: 'avc1.640028', hardwareAcceleration: 'prefer-hardware', optimizeForLatency: true,
    });
    assert.equal(state.chunks[0].type, 'key');
    assert.equal(state.chunks[1].type, 'delta');
    assert.deepEqual(state.chunks.map(chunk => chunk.timestamp), [0, 100000], '预览时间戳应固定为 10fps');
    assert(state.chunks[0].bytes.some((byte, index, all) => byte === 0x67 && all[index - 3] === 0 && all[index - 2] === 0 && all[index - 1] === 1));
    assert.equal(state.painted.length, 0, '解码输出尚未到达前不应绘制');

    await page.evaluate(() => window.__mosaicReleaseDecode());
    await page.waitForFunction(() => window.__mosaicMock.painted.length >= 2);
    state = await mockState(page);
    assert.deepEqual(state.painted, ['#ff0000', '#00ff00']);
    assert.equal(state.outputs.length, 2);
    assert.equal(state.framesClosed, 2);
    assert.equal(await page.locator('.ark-player iframe').count(), 0);
    const pixel = await canvas.evaluate(c => Array.from(c.getContext('2d').getImageData(0, 0, 1, 1).data));
    assert.deepEqual(pixel, [0, 255, 0, 255], '第二帧应已绘制到唯一画布');
    assert.equal(await page.locator('.player canvas').count(), 1);
    await page.screenshot({ path: `${output}/mosaic-${width}.png`, animations: 'disabled' });

    const readyBox = await canvas.boundingBox();
    await page.mouse.click(readyBox.x + readyBox.width * 0.25, readyBox.y + readyBox.height * 0.75);
    await page.waitForFunction(() => document.querySelector('.ark-player iframe')?.getAttribute('src')?.startsWith('/screen/gamma'));
    state = await mockState(page);
    assert.equal(state.aborted, 1);
    assert.equal(state.cancels, 1);
    assert.equal(state.created, 1);
    assert.equal(state.closed, 1);
    assert.equal(await page.locator('.player').count(), 0, '进入单机串流后应关闭预览层');
    await context.close();
}

async function testErrorsAndCancellation(browser, origin) {
    const { context, page } = await newMockPage(browser, origin);
    await page.goto(origin + '/console');

    await page.evaluate(() => { window.__mosaicMock.responseMode = 'httpError'; });
    await chooseAndStart(page, ['Alpha-Android12', 'Beta-Android12']);
    await page.getByRole('alert').filter({ hasText: '所选端口不可用' }).waitFor();
    let state = await mockState(page);
    assert.equal(state.created, 0, '非 200 JSON 错误时不应创建解码器');
    assert.deepEqual(state.requests[0], { method: 'POST', body: { ports: [5557, 5558] } });
    await page.getByRole('button', { name: '退出预览' }).click();
    await page.locator('.player').waitFor({ state: 'detached' });
    await page.evaluate(() => Object.assign(window.__mosaicMock, { aborted: 0, cancels: 0, created: 0, closed: 0 }));

    await page.evaluate(() => { window.__mosaicMock.responseMode = 'normal'; });
    await chooseAndStart(page, ['Alpha-Android12', 'Beta-Android12']);
    await waitReady(page);
    state = await mockState(page);
    assert.equal(state.created, 1);
    await page.screenshot({ path: `${output}/mosaic-two-1280.png`, animations: 'disabled' });
    await page.getByRole('button', { name: '退出预览' }).click();
    await page.locator('.player').waitFor({ state: 'detached' });
    state = await mockState(page);
    assert.equal(state.aborted, 1);
    assert.equal(state.cancels, 1);
    assert.equal(state.closed, 1, '退出预览应关闭解码器');

    await chooseAndStart(page, ['Alpha-Android12', 'Beta-Android12']);
    await waitReady(page);
    await page.evaluate(() => {
        Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => 'hidden' });
        document.dispatchEvent(new Event('visibilitychange'));
    });
    await page.locator('.player').waitFor({ state: 'detached' });
    state = await mockState(page);
    assert.equal(state.aborted, 2);
    assert.equal(state.closed, 2, '隐藏标签页应中止流并关闭解码器');
    await page.evaluate(() => {
        delete document.visibilityState;
        document.dispatchEvent(new Event('visibilitychange'));
    });

    await chooseAndStart(page, ['Alpha-Android12', 'Beta-Android12']);
    await waitReady(page);
    await page.evaluate(() => window.dispatchEvent(new PageTransitionEvent('pagehide')));
    await page.locator('.player').waitFor({ state: 'detached' });
    state = await mockState(page);
    assert.equal(state.aborted, 3);
    assert.equal(state.closed, 3, '离开页面应中止流并关闭解码器');

    await page.evaluate(() => { window.__mosaicMock.responseMode = 'streamError'; });
    await chooseAndStart(page, ['Alpha-Android12', 'Beta-Android12']);
    await page.getByRole('alert').filter({ hasText: '板端采集失败，请检查端口' }).waitFor();
    await page.getByRole('button', { name: '退出预览' }).click();
    await page.locator('.player').waitFor({ state: 'detached' });
    state = await mockState(page);
    assert.equal(state.aborted, 4);
    assert.equal(state.closed, 4, '零长度帧后的 UTF8 错误应完整显示并释放解码器');
    assert.equal(state.enqueueErrors, 0);

    await page.evaluate(() => { window.__mosaicMock.responseMode = 'normal'; });
    await chooseAndStart(page, ['Alpha-Android12', 'Beta-Android12']);
    await waitReady(page);
    await page.evaluate(() => {
        history.pushState(null, '', '/console/store');
        dispatchEvent(new PopStateEvent('popstate'));
    });
    await page.locator('.player').waitFor({ state: 'detached' });
    state = await mockState(page);
    assert.equal(state.aborted, 5);
    assert.equal(state.closed, 5, '设备页卸载应中止流并关闭解码器');
    await context.close();
}

async function testUnsupported(browser, origin, mode) {
    const { context, page } = await newMockPage(browser, origin, { codecs: mode !== 'codecs' });
    await page.goto(origin + '/console');
    const dialog = await openPicker(page);
    await dialog.getByRole('checkbox', { name: /Alpha-Android12/ }).check();
    await dialog.getByRole('checkbox', { name: /Beta-Android12/ }).check();
    await dialog.getByRole('button', { name: /开始预览/ }).click();
    const expected = mode === 'https' ? /HTTPS/ : /WebCodecs/;
    await dialog.getByRole('alert').filter({ hasText: expected }).waitFor();
    assert.equal((await mockState(page)).requests.length, 0, '不支持时不应请求多屏接口');
    assert.equal(await page.locator('.player').count(), 0);
    await context.close();
}

const browser = await chromium.launch();
try {
    const secureOrigin = 'https://console.test';
    for (const width of [1280, 390]) await testHappyPath(browser, secureOrigin, width);
    await testErrorsAndCancellation(browser, secureOrigin);
    await testUnsupported(browser, secureOrigin, 'codecs');
    await testUnsupported(browser, 'http://console.test', 'https');
} finally {
    await browser.close();
}
