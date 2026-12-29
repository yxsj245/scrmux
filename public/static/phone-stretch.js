// 留白按设备像素保存，画布布局使用 CSS 像素。尺寸上限按长短边判断，允许竖屏。
export function renderSize(width, height, left, right) {
    const w = Math.round(width) - left - right;
    const h = Math.round(height);
    if (Math.max(w, h) > 3840 || Math.min(w, h) > 2160) {
        throw Error('可用画面超过 3840 × 2160，请缩小窗口或调整留白后重试。');
    }
    if (Math.min(w, h) < 200) throw Error('可用画面不足 200 像素，请扩大窗口或减少留白。');
    return `${w & ~1}x${h & ~1}`;
}

export async function preparePhoneStretch(config, send) {
    const device = window.__SCRMUX_STRETCH__?.device_id;
    if (!device || config.device_id !== device) return;
    const box = document.getElementById('screen-container');
    box.classList.add('scrmux-phone-stretch');
    const panel = document.createElement('details');
    panel.id = 'ark-display';
    panel.innerHTML = `<summary title="调整左右留白">显示调整</summary>
        <section>
          <label>左侧留白<input type="range" min="0" step="2" value="0"><output></output></label>
          <label>右侧留白<input type="range" min="0" step="2" value="0"><output></output></label>
          <footer><span role="status"></span><button type="button">恢复默认</button></footer>
          <div role="alert"></div>
        </section>`;
    box.append(panel);
    const sliders = [...panel.querySelectorAll('input')];
    const status = panel.querySelector('[role=status]');
    const warning = panel.querySelector('[role=alert]');
    const key = `scrmux.insets:${device}`;
    let gaps = [0, 0];
    try {
        const saved = JSON.parse(localStorage.getItem(key));
        if (Array.isArray(saved) && saved.length === 2 && saved.every(n => Number.isInteger(n) && n >= 0)) gaps = saved;
    } catch { /* 禁用本地存储时仅在当前页面保留 */ }

    let master = false, stopped = false;
    let actual = '', desired = '', pending = '', requested = '';
    let timer, timeout;
    function error(message) {
        warning.textContent = message;
        panel.open = true;
    }
    function sync() {
        if (stopped || !master || !actual || !desired || pending || desired === requested) return;
        requested = desired;
        if (desired === actual) return;
        // 仅交换长短边时，强制横屏的应用可能保持原输出，不会再触发尺寸事件。
        if (desired === actual.split('x').reverse().join('x')) {
            send(desired);
            return;
        }
        pending = desired;
        box.toggleAttribute('data-switching', true);
        status.textContent = '切换中…';
        send(pending);
        timeout = setTimeout(() => error('未收到新尺寸的画面，请检查硬件后重连。'), 15000);
    }
    function measure() {
        if (stopped || !box.clientWidth || !box.clientHeight) return;
        const ratio = window.devicePixelRatio || 1;
        const width = Math.round(box.clientWidth * ratio);
        const max = Math.max(0, Math.floor((width - 200) / 4) * 2);
        const values = sliders.map((slider, i) => {
            slider.max = String(max);
            slider.value = String(Math.min(max, gaps[i]));
            slider.nextElementSibling.textContent = `${slider.value} px`;
            box.style.setProperty(i ? '--gap-r' : '--gap-l', `${slider.valueAsNumber / ratio}px`);
            return slider.valueAsNumber;
        });
        clearTimeout(timer);
        try {
            desired = renderSize(width, box.clientHeight * ratio, ...values);
            warning.textContent = '';
        } catch (e) {
            desired = '';
            error(e.message);
            return;
        }
        timer = setTimeout(sync, 220);
    }
    function save() {
        try { localStorage.setItem(key, JSON.stringify(gaps)); } catch { /* 仅本次有效 */ }
        measure();
    }
    sliders.forEach((slider, i) => {
        slider.oninput = () => { gaps[i] = slider.valueAsNumber; save(); };
    });
    panel.querySelector('button').onclick = () => { gaps = [0, 0]; save(); };
    // 等待外层全屏元素布局，不能在新标签页里消耗已过期的用户手势。
    await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
    measure();
    if (config.join !== 'true') {
        if (!desired) throw Error(warning.textContent || '暂时无法读取画面尺寸，请重试。');
        config.new_display = 'true';
        requested = config.new_display_resolution = desired;
    } else {
        delete config.new_display;
        delete config.new_display_resolution;
    }
    const observer = new ResizeObserver(measure);
    observer.observe(box);
    window.addEventListener('resize', measure);
    return {
        permission(value) {
            master = value === 7 && config.join !== 'true';
            sync();
        },
        frame(width, height) {
            actual = `${width}x${height}`;
            if (pending && actual !== pending && `${height}x${width}` !== pending) return;
            clearTimeout(timeout);
            pending = '';
            box.removeAttribute('data-switching');
            status.textContent = `${width} × ${height}`;
            sync();
        },
        error,
        stop() {
            stopped = true;
            clearTimeout(timer);
            clearTimeout(timeout);
            observer.disconnect();
            window.removeEventListener('resize', measure);
        },
    };
}
