<script lang="ts">
  import { onDestroy, tick } from 'svelte';
  import Modal from './Modal.svelte';
  import { listLocalAndroid, type LocalAndroid } from '../api/devices';
  import { authedFetch, extractErrorMessage, readResponseBody } from '../api/http';
  import { devicesStore } from '../stores/devices.svelte';
  import { app } from '../stores/app.svelte';
  import type { Device } from '../types/device';

  const MOSAIC_PATH = '/api/device/local-android/mosaic';
  const CELL_WIDTH = 288;
  const CELL_HEIGHT = 480;
  const MIN_PORTS = 2;
  const MAX_PORTS = 16;
  const MAX_FRAME_BYTES = 32 * 1024 * 1024;
  const MAX_ERROR_BYTES = 64 * 1024;
  const FRAME_INTERVAL_US = 100_000;

  type Eligible = { row: LocalAndroid; device: Device };
  type Preview = { ports: number[]; devices: Device[]; columns: number; rows: number };
  type PreviewSession = {
    controller: AbortController;
    decoder: VideoDecoder | null;
    reader: ReadableStreamDefaultReader<Uint8Array> | null;
    task: Promise<void> | null;
    stopped: boolean;
    firstFrame: boolean;
    timestamp: number;
  };

  let { open, onClose, onStream }: {
    open: boolean;
    onClose: () => void;
    onStream: (device: Device) => void;
  } = $props();

  let rows = $state<LocalAndroid[]>([]);
  let selected = $state<number[]>([]);
  let loading = $state(false);
  let pickerError = $state('');
  let loadSequence = 0;

  let preview = $state<Preview | null>(null);
  let previewError = $state('');
  let ready = $state(false);
  let activeCell = $state(0);
  let canvasEl: HTMLCanvasElement | undefined = $state();
  let session: PreviewSession | null = null;
  let switching = false;

  const eligible = $derived.by<Eligible[]>(() => {
    if (!app.isAdmin) {
      if (!devicesStore.devices.length) return [];
      return devicesStore.devices.flatMap((device) => {
        if (device.device_type !== 'android' || !device.ark_adaptive) return [];
        if (device.local_android_state !== 'running') return [];
        if (devicesStore.ignoredIds.has(device.device_uuid)) return [];
        const port = Number(device.device_port);
        if (!Number.isInteger(port) || port <= 0) return [];
        return [{
          row: {
            name: device.device_display_name || device.device_id || device.device_uuid,
            port,
            state: device.local_android_state,
            registered: true,
          },
          device,
        }];
      });
    }

    const available = new Map<string, Device>();
    for (const device of devicesStore.devices) {
      if (device.device_type !== 'android' || !device.ark_adaptive || !device.device_id) continue;
      if (devicesStore.ignoredIds.has(device.device_uuid)) continue;
      available.set(device.device_id, device);
    }
    return rows.flatMap((row) => {
      if (!row.registered || row.state !== 'running' || row.reason) return [];
      const device = available.get(`127.0.0.1:${row.port}`);
      return device ? [{ row, device }] : [];
    });
  });

  $effect(() => {
    if (open) void load();
  });

  function message(err: unknown): string {
    return err instanceof Error ? err.message : '未知错误';
  }

  function deviceLabel(device: Device): string {
    return device.device_display_name || device.device_id || device.device_uuid;
  }

  async function load() {
    const sequence = ++loadSequence;
    loading = true;
    pickerError = '';
    rows = [];
    selected = [];
    try {
      if (app.isAdmin) {
        const [local] = await Promise.all([listLocalAndroid(), devicesStore.refresh(true)]);
        if (sequence !== loadSequence) return;
        if (devicesStore.error) {
          pickerError = `读取设备列表失败：${devicesStore.error}。请关闭后重试。`;
          return;
        }
        rows = local;
      } else {
        await devicesStore.refresh(true);
        if (sequence !== loadSequence) return;
        if (devicesStore.error) {
          pickerError = `读取设备列表失败：${devicesStore.error}。请关闭后重试。`;
          return;
        }
        rows = [];
      }
    } catch (err) {
      if (sequence !== loadSequence) return;
      pickerError = `${app.isAdmin ? '读取本机安卓失败' : '读取设备列表失败'}：${message(err)}。请关闭后重试。`;
    } finally {
      if (sequence === loadSequence) loading = false;
    }
  }

  function togglePort(port: number) {
    pickerError = '';
    if (selected.includes(port)) selected = selected.filter((item) => item !== port);
    else if (selected.length < MAX_PORTS) selected = [...selected, port];
  }

  function unsupportedReason(): string {
    if (!window.isSecureContext) {
      return '多屏预览需要 HTTPS 安全连接，请通过 HTTPS（或本机 localhost）打开控制台后重试。';
    }
    if (typeof window.VideoDecoder !== 'function' || typeof window.EncodedVideoChunk !== 'function') {
      return '当前浏览器缺少 WebCodecs 视频解码能力，请升级浏览器或改用支持 WebCodecs 的浏览器后重试。';
    }
    return '';
  }

  function concatBytes(a: Uint8Array, b: Uint8Array): Uint8Array {
    if (!a.length) return b;
    if (!b.length) return a;
    const out = new Uint8Array(a.length + b.length);
    out.set(a);
    out.set(b, a.length);
    return out;
  }

  function annexBNals(data: Uint8Array) {
    const starts: number[] = [];
    for (let i = 0; i + 3 < data.length; ) {
      if (data[i] === 0 && data[i + 1] === 0 && data[i + 2] === 1) {
        starts.push(i + 3);
        i += 3;
      } else {
        i += 1;
      }
    }
    return starts.flatMap((start, index) => {
      let end = index + 1 < starts.length ? starts[index + 1] - 3 : data.length;
      while (end > start && data[end - 1] === 0) end -= 1;
      if (end <= start) return [];
      const payload = data.subarray(start, end);
      return [{ type: payload[0] & 0x1f, data: payload }];
    });
  }

  function avcCodec(sps: Uint8Array): string {
    if (sps.length < 4) throw new Error('首帧 SPS 不完整');
    const hex = (value: number) => value.toString(16).padStart(2, '0');
    return `avc1.${hex(sps[1])}${hex(sps[2])}${hex(sps[3])}`;
  }

  function abortSession(target: PreviewSession | null) {
    if (!target || target.stopped) return;
    target.stopped = true;
    target.controller.abort();
    const reader = target.reader;
    target.reader = null;
    if (reader) void reader.cancel().catch(() => {});
    const decoder = target.decoder;
    target.decoder = null;
    if (decoder && decoder.state !== 'closed') {
      try {
        decoder.close();
      } catch {
        // 浏览器可能已在内部关闭解码器。
      }
    }
    if (session === target) session = null;
  }

  function failSession(target: PreviewSession, text: string) {
    if (target !== session || target.stopped) return;
    abortSession(target);
    ready = false;
    previewError = text;
  }

  function drawFrame(target: PreviewSession, frame: VideoFrame) {
    try {
      if (target.stopped || session !== target || !canvasEl) return;
      const canvas = canvasEl;
      if (frame.displayWidth !== canvas.width || frame.displayHeight !== canvas.height) {
        failSession(target, `多屏预览画面尺寸 ${frame.displayWidth}×${frame.displayHeight} 与网格 ${canvas.width}×${canvas.height} 不一致。`);
        return;
      }
      const context = canvas.getContext('2d');
      if (!context) {
        failSession(target, '当前浏览器无法创建画布，请升级浏览器后重试。');
        return;
      }
      context.drawImage(frame, 0, 0, canvas.width, canvas.height);
      if (!target.stopped && session === target) ready = true;
    } finally {
      frame.close();
    }
  }

  function decodeFrame(target: PreviewSession, data: Uint8Array) {
    const nals = annexBNals(data);
    if (!nals.length) throw new Error('视频帧缺少 Annex B 起始码');
    if (target.firstFrame) {
      const sps = nals.find((nal) => nal.type === 7);
      if (!sps || !nals.some((nal) => nal.type === 8) || !nals.some((nal) => nal.type === 5)) {
        throw new Error('首帧缺少 SPS/PPS/IDR');
      }
      target.decoder!.configure({
        codec: avcCodec(sps.data),
        hardwareAcceleration: 'prefer-hardware',
        optimizeForLatency: true,
      });
      target.firstFrame = false;
    }
    target.decoder!.decode(new EncodedVideoChunk({
      type: nals.some((nal) => nal.type === 5) ? 'key' : 'delta',
      timestamp: target.timestamp,
      data,
    }));
    target.timestamp += FRAME_INTERVAL_US;
  }

  async function consume(target: PreviewSession, reader: ReadableStreamDefaultReader<Uint8Array>) {
    let pending: Uint8Array = new Uint8Array(0);
    let errorText: Uint8Array = new Uint8Array(0);
    let rejecting = false;
    const appendError = (bytes: Uint8Array) => {
      const room = MAX_ERROR_BYTES - errorText.length;
      if (room > 0) errorText = concatBytes(errorText, bytes.subarray(0, room));
    };

    try {
      while (!target.stopped) {
        const { value, done } = await reader.read();
        if (target.stopped) return;
        if (done) break;
        if (!value?.byteLength) continue;
        if (rejecting) {
          appendError(value);
          continue;
        }

        pending = concatBytes(pending, value);
        while (pending.length >= 4) {
          const length = new DataView(pending.buffer, pending.byteOffset, 4).getUint32(0, false);
          if (length === 0) {
            appendError(pending.subarray(4));
            pending = new Uint8Array(0);
            rejecting = true;
            break;
          }
          if (length > MAX_FRAME_BYTES) throw new Error(`单帧长度 ${length} 超过 ${MAX_FRAME_BYTES} 字节上限`);
          if (pending.length < length + 4) break;
          const frame = pending.slice(4, length + 4);
          pending = pending.slice(length + 4);
          decodeFrame(target, frame);
          if (target.stopped) return;
        }
      }

      if (target.stopped) return;
      if (rejecting) {
        const text = new TextDecoder().decode(errorText).trim();
        failSession(target, `多屏预览已停止：${text || '服务端未返回错误原因，请重试。'}`);
      } else {
        failSession(target, pending.length
          ? '多屏预览连接在视频帧中途结束，请重试。'
          : '多屏预览连接已结束，请重新打开预览。');
      }
    } catch (err) {
      if (!target.stopped) failSession(target, `读取多屏预览视频流失败：${message(err)}。请重试。`);
    }
  }

  async function openStream(current: Preview, controller: AbortController) {
    const target: PreviewSession = {
      controller,
      decoder: null,
      reader: null,
      task: null,
      stopped: false,
      firstFrame: true,
      timestamp: 0,
    };
    session = target;
    try {
      const res = await authedFetch(MOSAIC_PATH, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ports: current.ports }),
        cache: 'no-store',
        signal: controller.signal,
      });
      if (target.stopped) {
        void res.body?.cancel().catch(() => {});
        return;
      }
      if (res.status !== 200) {
        const body = await readResponseBody(res);
        if (!target.stopped) {
          failSession(target, `启动多屏预览失败：${extractErrorMessage(body, `服务返回 HTTP ${res.status}`)}`);
        }
        return;
      }
      if (!(res.headers.get('content-type') || '').toLowerCase().startsWith('application/octet-stream')) {
        failSession(target, '多屏预览接口未返回 application/octet-stream 视频流，请检查服务端版本。');
        return;
      }
      if (!res.body) {
        failSession(target, '多屏预览接口未返回可读取的视频流，请重试。');
        return;
      }
      target.reader = res.body.getReader();
      target.decoder = new VideoDecoder({
        output: (frame) => drawFrame(target, frame),
        error: (error) => failSession(target, `多屏预览解码失败：${error.message || '浏览器解码器异常'}。请重试。`),
      });
      target.task = consume(target, target.reader);
    } catch (err) {
      if (!target.stopped) failSession(target, `连接多屏预览失败：${message(err)}。请检查网络和服务后重试。`);
    }
  }

  async function startPreview() {
    if (selected.length < MIN_PORTS || selected.length > MAX_PORTS) {
      pickerError = `请选择 ${MIN_PORTS} 至 ${MAX_PORTS} 台设备。`;
      return;
    }
    const unsupported = unsupportedReason();
    if (unsupported) {
      pickerError = unsupported;
      return;
    }
    const picked = eligible.filter((item) => selected.includes(item.row.port));
    if (picked.length !== selected.length) {
      pickerError = '设备状态已变化，请关闭后重新打开并刷新列表。';
      return;
    }

    const ports = picked.map((item) => item.row.port);
    const columns = Math.ceil(Math.sqrt(ports.length));
    const current: Preview = {
      ports,
      devices: picked.map((item) => item.device),
      columns,
      rows: Math.ceil(ports.length / columns),
    };
    onClose();
    preview = current;
    previewError = '';
    ready = false;
    activeCell = 0;
    await tick();
    void openStream(current, new AbortController());
  }

  async function closePreview() {
    const target = session;
    abortSession(target);
    preview = null;
    previewError = '';
    ready = false;
    activeCell = 0;
    if (target?.task) await target.task.catch(() => {});
  }

  async function enterCell(index: number) {
    if (switching || previewError || !ready || !session) return;
    const device = preview?.devices[index];
    if (!device) return;
    switching = true;
    try {
      await closePreview();
      onStream(device);
    } finally {
      switching = false;
    }
  }

  function cellAt(clientX: number, clientY: number): number {
    const current = preview;
    if (!current || !canvasEl) return -1;
    const rect = canvasEl.getBoundingClientRect();
    if (clientX < rect.left || clientX >= rect.right || clientY < rect.top || clientY >= rect.bottom) return -1;
    const column = Math.min(current.columns - 1, Math.floor(((clientX - rect.left) / rect.width) * current.columns));
    const row = Math.min(current.rows - 1, Math.floor(((clientY - rect.top) / rect.height) * current.rows));
    const index = row * current.columns + column;
    return index < current.ports.length ? index : -1;
  }

  function handleCanvasClick(event: MouseEvent) {
    if (!ready || previewError) return;
    const index = cellAt(event.clientX, event.clientY);
    if (index >= 0) void enterCell(index);
  }

  function handleCanvasKeydown(event: KeyboardEvent) {
    const current = preview;
    if (!current || !ready || previewError || event.repeat) return;
    if (event.key === 'Enter' || event.key === ' ') {
      event.preventDefault();
      void enterCell(activeCell);
      return;
    }
    let next = activeCell;
    const row = Math.floor(activeCell / current.columns);
    const column = activeCell % current.columns;
    if (event.key === 'ArrowLeft' && column > 0) next -= 1;
    else if (event.key === 'ArrowRight' && column + 1 < current.columns) next += 1;
    else if (event.key === 'ArrowUp' && row > 0) next -= current.columns;
    else if (event.key === 'ArrowDown' && next + current.columns < current.ports.length) next += current.columns;
    else return;
    event.preventDefault();
    activeCell = next;
  }

  function cancelOnHide() {
    if (document.visibilityState === 'hidden' && preview) void closePreview();
  }

  function cancelOnUnload() {
    if (preview) void closePreview();
  }

  function handleWindowKeydown(event: KeyboardEvent) {
    if (event.key === 'Escape' && preview) {
      event.preventDefault();
      void closePreview();
    }
  }

  onDestroy(() => {
    loadSequence += 1;
    abortSession(session);
    session = null;
  });
</script>

<svelte:document onvisibilitychange={cancelOnHide} />
<svelte:window onbeforeunload={cancelOnUnload} onpagehide={cancelOnUnload} onkeydown={handleWindowKeydown} />

<Modal {open} title="多屏预览" width="520px" {onClose}>
  <div class="picker">
    <p>选择 {MIN_PORTS}–{MAX_PORTS} 台已登记且正在运行的本机安卓，点击预览画面中的格子进入对应设备的单机串流。</p>
    {#if loading}
      <p role="status">正在读取本机安卓…</p>
    {:else if !pickerError && eligible.length === 0}
      <p role="status">没有可预览的设备。请确认本机安卓已登记、正在运行，并且出现在当前可用设备列表中。</p>
    {:else if eligible.length > 0}
      <p class="count">
        已选 {selected.length} / {MAX_PORTS}
        {eligible.length < MIN_PORTS ? `；至少需要 ${MIN_PORTS} 台可预览设备` : ''}
      </p>
      <ul>
        {#each eligible as item (item.row.port)}
          <li>
            <label class={{ disabled: !selected.includes(item.row.port) && selected.length >= MAX_PORTS }}>
              <input
                type="checkbox"
                checked={selected.includes(item.row.port)}
                disabled={!selected.includes(item.row.port) && selected.length >= MAX_PORTS}
                onchange={() => togglePort(item.row.port)}
              />
              <span>{item.row.name}</span>
              <small>端口 {item.row.port}</small>
            </label>
          </li>
        {/each}
      </ul>
    {/if}
    {#if pickerError}
      <p class="error" role="alert">{pickerError}</p>
    {/if}
  </div>
  {#snippet footer()}
    <button type="button" class="button" onclick={onClose}>取消</button>
    <button
      type="button"
      class="button primary"
      disabled={loading || selected.length < MIN_PORTS || selected.length > MAX_PORTS}
      onclick={() => void startPreview()}
    >
      开始预览（{selected.length}）
    </button>
  {/snippet}
</Modal>

{#if preview}
  <div class="player" role="dialog" aria-modal="true" aria-label="多屏预览">
    <header>
      <div>
        <strong>多屏预览</strong>
        {#if previewError}
          <span class="error" role="alert">{previewError}</span>
        {:else if !ready}
          <span role="status">正在连接并等待首帧…</span>
        {:else}
          <span>
            点击格子进入单机串流；方向键选择第 {activeCell + 1} / {preview.ports.length} 台
            {deviceLabel(preview.devices[activeCell])}，Enter 确认
          </span>
        {/if}
      </div>
      <button type="button" onclick={() => void closePreview()}>退出预览</button>
    </header>
    <div class="stage">
      <canvas
        bind:this={canvasEl}
        class={{ ready: ready && !previewError }}
        width={preview.columns * CELL_WIDTH}
        height={preview.rows * CELL_HEIGHT}
        tabindex={previewError ? -1 : 0}
        aria-label={`多屏预览，共 ${preview.ports.length} 台设备，当前选择 {deviceLabel(preview.devices[activeCell])}。点击格子进入单机串流，方向键选择，Enter 确认。`}
        onclick={handleCanvasClick}
        onkeydown={handleCanvasKeydown}
      >当前浏览器不支持画布。</canvas>
    </div>
  </div>
{/if}

<style>
  .picker { display: flex; flex-direction: column; gap: 10px; color: var(--text-secondary); font-size: 13px; line-height: 1.6; }
  .picker p { margin: 0; overflow-wrap: anywhere; }
  .picker .error, .player .error { color: var(--danger); }
  .picker .count { font-size: 12px; color: var(--text-muted); }
  .picker ul { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 8px; max-height: min(44vh, 360px); overflow-y: auto; }
  .picker label { display: flex; align-items: center; gap: 10px; padding: 10px 12px; border: 1px solid var(--border); border-radius: 10px; cursor: pointer; }
  .picker label:hover { border-color: var(--border-strong); }
  .picker label.disabled { opacity: 0.5; cursor: not-allowed; }
  .picker input { width: 16px; height: 16px; margin: 0; accent-color: var(--accent); flex: none; }
  .picker label span { color: var(--text-primary); font-size: 14px; font-weight: 600; overflow-wrap: anywhere; }
  .picker small { margin-left: auto; color: var(--text-muted); font-family: ui-monospace, SFMono-Regular, monospace; }
  .button { height: 34px; padding: 0 13px; border-radius: 9px; border: 1px solid var(--border); background: var(--bg-canvas); color: var(--text-primary); font-size: 13px; font-weight: 500; }
  .button.primary { background: var(--accent); color: var(--accent-fg); border-color: transparent; }
  .button:disabled { opacity: 0.55; cursor: not-allowed; }
  .player { position: fixed; inset: 0; z-index: 10001; background: #000; color: #fff; display: flex; flex-direction: column; }
  .player header { flex: none; display: flex; align-items: center; justify-content: space-between; gap: 12px; padding: 10px 14px; background: #111; font-size: 12px; line-height: 1.45; }
  .player header div { min-width: 0; display: flex; flex-direction: column; gap: 2px; color: #cbd5e1; }
  .player header strong { font-size: 14px; color: #fff; }
  .player header span { overflow-wrap: anywhere; }
  .player header .error { color: #fca5a5; }
  .player header button { flex: none; min-height: 36px; padding: 0 13px; border-radius: 9px; border: 1px solid rgba(255, 255, 255, 0.3); background: rgba(255, 255, 255, 0.08); color: #fff; font-size: 13px; }
  .stage { flex: 1; min-height: 0; display: flex; align-items: center; justify-content: center; padding: 12px; overflow: hidden; }
  .stage canvas { display: block; width: auto; height: auto; max-width: 100%; max-height: 100%; background: #000; outline: none; touch-action: manipulation; }
  .stage canvas.ready { cursor: pointer; }
  .stage canvas:focus-visible { outline: 2px solid var(--accent); outline-offset: 4px; }
  @media (max-width: 520px) { .player header { padding: 8px 10px; } .stage { padding: 8px; } }
</style>
