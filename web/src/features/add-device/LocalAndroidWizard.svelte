<script lang="ts">
  import { onMount } from 'svelte';
  import { addLocalAndroid, listLocalAndroid, type LocalAndroid } from '../../lib/api/devices';
  import { devicesStore } from '../../lib/stores/devices.svelte';
  import { toast } from '../../lib/stores/toast.svelte';

  let { onClose }: { onClose: () => void } = $props();
  let rows = $state<LocalAndroid[]>([]);
  let loading = $state(true);
  let adding = $state('');
  let error = $state('');
  let closed = false;
  const addedIds = $derived(new Set(devicesStore.devices
    .filter(d => d.device_type === 'android' && d.ark_adaptive && !devicesStore.ignoredIds.has(d.device_uuid))
    .map(d => d.device_id)));
  const containers = $derived(rows.map(row => ({
    ...row, added: row.registered && addedIds.has(`127.0.0.1:${row.port}`),
  })));
  const states: Record<string, string> = {
    running: '运行中', exited: '已停止', created: '已停止', paused: '已暂停', restarting: '重启中',
  };

  onMount(() => {
    void refresh();
    return () => { closed = true; };
  });

  async function refresh() {
    loading = true;
    error = '';
    try {
      rows = await listLocalAndroid();
    } catch (err) {
      rows = [];
      error = `读取本机安卓失败：${err instanceof Error ? err.message : '请检查网络后重试。'}`;
    } finally {
      loading = false;
    }
  }

  async function add(row: LocalAndroid) {
    if (adding) return;
    adding = row.name;
    error = '';
    try {
      const id = await addLocalAndroid(row);
      await devicesStore.refresh(true);
      const device = devicesStore.devices.find(d => d.device_type === 'android' && d.device_id === id);
      if (!device || devicesStore.error) throw new Error('已登记，请刷新设备列表确认。');
      if (devicesStore.ignoredIds.has(device.device_uuid)) devicesStore.toggleIgnore(device.device_uuid);
      if (!closed) {
        devicesStore.filter = 'all';
        onClose();
      }
      toast.show(`已添加 ${row.name}`, 'success');
    } catch (err) {
      error = `${row.name}：${err instanceof Error ? err.message : '添加失败，请检查网络后重试。'}`;
      if (closed) toast.show(error, 'error');
    } finally {
      adding = '';
    }
  }
</script>

<div class="intro">
  <span>已停止的容器会在串流时自动启动。</span>
  <button type="button" onclick={refresh} disabled={loading || !!adding}>刷新</button>
</div>
{#if error}<p role="alert">{error}</p>{/if}
{#if loading}
  <p role="status">正在读取本机容器…</p>
{:else if !rows.length && !error}
  <p role="status">没有找到安卓容器。请先用服务器上的 reDroid 管理脚本创建实例，再刷新。</p>
{:else}
  {#each containers as row (row.name)}
    <div class="container-row">
      <div>
        <strong>{row.name}</strong>
        <div>{states[row.state] ?? row.state} · ADB {row.port}</div>
        {#if row.reason}<div class="reason">{row.reason}</div>{/if}
      </div>
      <button type="button" aria-label={`添加 ${row.name}`} disabled={!!adding || !!row.reason || row.added} onclick={() => add(row)}>
        {adding === row.name ? '添加中…' : row.added ? '已添加' : row.reason ? '不可用' : '添加'}
      </button>
    </div>
  {/each}
{/if}

<style>
  .intro, .container-row {
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 12px;
    color: var(--text-secondary);
    font-size: 13px;
    line-height: 1.6;
    overflow-wrap: anywhere;
  }
  .container-row { border-top: 1px solid var(--border); padding-top: 12px; margin-top: 12px; }
  strong { color: var(--text-primary); font-size: 14px; font-weight: 600; }
  p { font-size: 14px; line-height: 1.6; overflow-wrap: anywhere; }
  [role=alert], .reason { color: var(--danger); }
  button { flex: none; padding: 0 12px; min-height: 40px; color: var(--accent); border-radius: var(--radius-md); }
  .container-row button:enabled { background: var(--accent-soft); }
  button:enabled:hover { background: var(--bg-hover); }
  button:disabled { color: var(--text-secondary); cursor: default; }
</style>
