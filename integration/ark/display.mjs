import assert from 'node:assert/strict';
import { mkdir, readFile } from 'node:fs/promises';
import { chromium } from 'playwright';

const output = 'output/playwright';
await mkdir(output, { recursive: true });
const browser = await chromium.launch();
try {
    for (const [width, height, dpr] of [[1200, 540, 2], [1440, 900, 1], [390, 844, 3]]) {
        const page = await browser.newPage({ viewport: { width, height }, deviceScaleFactor: dpr, hasTouch: true, locale: 'zh-CN' });
        page.setDefaultTimeout(8000);
        page.on('pageerror', e => console.error(e.message));
        const origin = 'https://console.test';
        await page.route('**/*', async route => {
            const url = new URL(route.request().url());
            if (['fonts.googleapis.com', 'fonts.gstatic.com'].includes(url.hostname)) return route.continue();
            if (url.origin !== origin) return route.abort();
            const path = url.pathname;
            if (path === '/api/device/list') return route.fulfill({ json: { devices: [{
                ark_adaptive: true, device_id: 'test', device_uuid: 'test', device_type: 'android', device_availability: 'online',
            }] } });
            if (path === '/api/device/configDescription' && url.searchParams.get('device_type') === 'universal') {
                return route.fulfill({ json: [{ name: 'protocol_transport', type: 'select', default: 'webrtc', options: ['webrtc', 'websocket'] }] });
            }
            if (path === '/api/device/configDescription') return route.fulfill({ json: [
                { name: 'video_bit_rate', type: 'slider', default: 8, min: 1, max: 100 },
                { name: 'video_quality', type: 'select', options: ['1080p'] },
            ] });
            if (path.startsWith('/api/')) return route.fulfill({ json: {} });
            if (path === '/screen/test') {
                assert(!url.searchParams.has('video_quality'));
                assert.equal(url.searchParams.get('video_bit_rate'), '8');
                const html = await readFile('public/screen.html', 'utf8');
                const fixture = html.replace(/import \{ StartSession \}[^;]+;\s*StartSession\(\);/, `
                    import { preparePhoneStretch, renderSize } from '/static/phone-stretch.js';
                    window.__SCRMUX_STRETCH__ = {device_id: 'test'};
                    window.config = Object.fromEntries(new URLSearchParams(location.search));
                    window.updates = [];
                    window.renderSize = renderSize;
                    window.control = await preparePhoneStretch(config, size => updates.push(size));
                    const canvas = document.querySelector('#canvas-2d');
                    const context = canvas.getContext('2d');
                    const frame = control.frame;
                    control.frame = (w, h) => {
                        canvas.width = w;
                        canvas.height = h;
                        context.fillStyle = '#23444a';
                        context.fillRect(0, 0, w, h);
                        context.strokeStyle = '#70c6bf';
                        context.lineWidth = 6;
                        context.strokeRect(3, 3, w-6, h-6);
                        frame(w, h);
                    };
                    control.permission(7);
                    control.frame(...config.new_display_resolution.split('x').map(Number));
                `);
                return route.fulfill({ contentType: 'text/html', body: fixture });
            }
            const file = path === '/console' ? 'public/console/index.html' : path.startsWith('/static/') ? 'public' + path : 'public/console' + path;
            try { await route.fulfill({ path: file }); } catch { await route.abort(); }
        });
        try {
            await page.goto(origin + '/console');
            await page.locator('.gear-btn').click();
            await page.locator('#param-video_bit_rate').waitFor();
            assert.equal(await page.locator('#param-video_quality').count(), 0);
            const protocol = page.getByLabel('传输协议', { exact: true });
            assert.equal(await protocol.inputValue(), 'websocket');
            await page.screenshot({ path: `${output}/settings-${width}.png` });
            if (width !== 1200) {
                await protocol.selectOption('webrtc');
                await page.locator('.btn-primary').filter({ hasText: '保存' }).click();
                await page.reload();
                await page.locator('.gear-btn').click();
                assert.equal(await protocol.inputValue(), 'webrtc');
                if (width === 390) {
                    await page.locator('.btn-ghost').click();
                    assert.equal(await protocol.inputValue(), 'websocket');
                }
            }
            await page.reload();
            await page.locator('.btn-start').tap();
            await page.waitForFunction(() => document.fullscreenElement?.classList.contains('ark-player'));
            const frame = page.frameLocator('.ark-player iframe');
            await frame.locator('#ark-display [role=status]').waitFor({state:'attached'});
            const child = page.frames().find(f => f.url().includes('/screen/test'));
            await child.waitForFunction(() => Boolean(window.control));
            assert.equal(await child.evaluate(() => config.protocol_transport), width === 1440 ? 'webrtc' : 'websocket');
            await frame.locator('#ark-display summary').tap();
            assert.equal(await child.evaluate(() => config.new_display_resolution), `${width*dpr}x${height*dpr}`);
            assert.equal(await child.evaluate(() => renderSize(2400,1080,80,0)), '2320x1080');
            await assert.rejects(child.evaluate(() => renderSize(3841,2160,0,0)), /3840/);
            const slider = frame.locator('input').first();
            const r = await slider.boundingBox();
            await page.mouse.move(r.x + 8, r.y + r.height / 2);
            await page.mouse.down();
            await page.mouse.move(r.x + r.width / 4, r.y + r.height / 2, {steps: 6});
            await page.mouse.up();
            await child.waitForFunction(() => updates.length === 1);
            const left = Number(await slider.inputValue());
            assert(left > 0);
            assert.equal(await child.evaluate(() => updates[0]), `${width*dpr-left}x${height*dpr}`);
            await child.evaluate(() => control.frame(...updates[0].split('x').map(Number)));
            const canvas = await frame.locator('#canvas-2d').boundingBox();
            assert.deepEqual(await child.evaluate(() => Array.from(document.querySelector('#canvas-2d')
                .getContext('2d').getImageData(24, 24, 1, 1).data)), [35,68,74,255]);
            assert(Math.abs(canvas.x - left / dpr) < 0.02);
            assert.deepEqual(await frame.locator('#input-surface').boundingBox(), canvas);
            await page.screenshot({ path: `${output}/display-${width}.png` });
            await frame.locator('#ark-display button').tap();
            await child.waitForFunction(() => updates.length === 2);
            await child.evaluate(() => {
                control.frame(...updates[1].split('x').map(Number));
                control.permission(6);
            });
            await frame.locator('input').last().press('ArrowRight');
            assert.equal(await slider.inputValue(), '0');
            await child.evaluate(() => new Promise(resolve => setTimeout(resolve, 300)));
            assert.equal(await child.evaluate(() => updates.length), 2);
            assert.equal(await frame.locator('input').last().inputValue(), '2');
            await page.locator('.leave').tap();
            await page.locator('.ark-player iframe').waitFor({state:'detached'});
        } catch (e) {
            await page.screenshot({ path: `${output}/failure-${width}.png` });
            throw e;
        } finally { await page.close(); }
    }
} finally { await browser.close(); }
