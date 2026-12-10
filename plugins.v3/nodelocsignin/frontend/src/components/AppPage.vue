<script setup lang="ts">
import { computed, getCurrentInstance, onMounted, ref } from 'vue';
import SettingsEditor from './SettingsEditor.vue';
import iconUrl from '../assets/icon.png';
import { useHostEnvironment } from '../hostEnv';
import { cloneConfig, errorMessage, loadConfig, loadWorkbench, runSignin, saveConfig } from '../api';
import type { PluginConfig, Workbench } from '../types';
const props = withDefaults(defineProps<{ api?: any; pluginId?: string; initialConfig?: PluginConfig; initialView?: 'status'|'settings' }>(), { api: () => ({}), pluginId: '', initialConfig: () => ({}), initialView: 'status' });
const view = ref<'status'|'settings'>(props.initialView);
const instance = getCurrentInstance();
const canClose = computed(() => typeof instance?.vnode.props?.onClose === 'function');
const { host } = useHostEnvironment();
const hostAttributes = computed(() => ({ 'data-host': host.value.isShell ? 'app' : 'web', 'data-platform': host.value.platform }));
const emit = defineEmits<{ close: [] }>();
const theme = ref<'dark'|'light'>('dark');
const config = ref<PluginConfig>(cloneConfig(props.initialConfig));
const workbench = ref<Workbench>({});
const loading = ref(false);
const refreshing = ref(false);
const saving = ref(false);
const error = ref('');
const notice = ref('');
const status = computed(() => workbench.value.signed_today ? '今日已签到' : workbench.value.last?.status === 'failure' ? '签到失败' : '今日未签到');
const statusTone = computed(() => workbench.value.signed_today ? 'success' : workbench.value.last?.status === 'failure' ? 'error' : 'warning');
const history = computed(() => [...(workbench.value.history || [])].reverse());
const historyFilter = ref('all');
const filteredHistory = computed(() => history.value.filter((row) => historyFilter.value === 'all' || row.status === historyFilter.value));
const cumulative = computed(() => {
  const rows = history.value.filter((row) => row.status === 'success' || row.status === 'already');
  const days = new Set(rows.map((row) => String(row.date || '').slice(0, 10)).filter(Boolean)).size;
  const points = rows.reduce((sum, row) => sum + (typeof row.today_points === 'number' ? row.today_points : 0), 0);
  return { days, points, streak: workbench.value.last?.streak ?? '—', last: workbench.value.last?.time || '—' };
});
const display = (value: unknown) => value === null || value === undefined || value === '' ? '—' : String(value);
const points = (value: unknown) => typeof value === 'number' ? new Intl.NumberFormat('zh-CN').format(value) : display(value);
const updated = computed(() => workbench.value.updated_at || '尚未更新');
async function refresh() {
  if (refreshing.value) return;
  refreshing.value = true;
  loading.value = true;
  notice.value = '';
  error.value = '';
  try {
    workbench.value = await loadWorkbench(props.api, props.pluginId);
    notice.value = `数据已刷新 · ${new Date().toLocaleTimeString('zh-CN', { hour12: false })}`;
  } catch (e) {
    error.value = errorMessage(e);
  } finally {
    loading.value = false;
    refreshing.value = false;
  }
}
async function loadAll() { loading.value = true; error.value = ''; try { const [cfg, wb] = await Promise.all([loadConfig(props.api, props.pluginId), loadWorkbench(props.api, props.pluginId)]); config.value = cfg; workbench.value = wb; } catch (e) { error.value = errorMessage(e); } finally { loading.value = false; } }
async function save(next: PluginConfig) { saving.value = true; error.value = ''; try { await saveConfig(props.api, props.pluginId, next); config.value = next; notice.value = '配置已保存'; await refresh(); } catch (e) { error.value = errorMessage(e); } finally { saving.value = false; } }
function switchView(next: 'status'|'settings') { view.value = next; notice.value = ''; }
onMounted(loadAll);
</script>
<template>
  <div class="nodeloc-root" :data-theme="theme" v-bind="hostAttributes">
    <div class="shell">
      <header class="topbar">
        <div class="brand"><img :src="workbench.icon || iconUrl" alt="" /><div><strong>NodeLoc</strong><small>每日签到</small></div></div>
        <nav class="tabs" aria-label="页面切换">
          <button :class="{ active: view === 'status' }" @click="switchView('status')"><span>✓</span>签到数据</button>
          <button :class="{ active: view === 'settings' }" @click="switchView('settings')"><span>⚙</span>设置</button>
        </nav>
        <div class="top-actions">
          <span class="live">只读缓存</span>
          <button class="theme-toggle" :aria-label="theme === 'dark' ? '切换浅色' : '切换深色'" @click="theme = theme === 'dark' ? 'light' : 'dark'">{{ theme === 'dark' ? '☾' : '☀' }}</button>
          <button v-if="canClose" class="close-button" type="button" aria-label="关闭" @click="emit('close')">×</button>
        </div>
      </header>
      <main class="main">
        <div v-if="error" class="alert error">{{ error }}</div><div v-if="notice" class="alert notice">{{ notice }}</div>
        <template v-if="view === 'status'">
          <div class="heading"><div><span class="kicker">NODELOC · DAILY CHECK-IN</span><h1>签到数据</h1><p>每天一次，记录你的能量与连续签到。</p></div><div class="heading-actions"><button class="btn ghost" :class="{ loading: refreshing }" :disabled="refreshing" @click="refresh">{{ refreshing ? '刷新中…' : '刷新数据' }}</button><span class="status-chip" :class="statusTone">{{ status }}</span></div></div>
          <div class="summary-chips"><span class="summary-chip"><i :class="{ on: workbench.enabled }"></i>{{ workbench.enabled ? '定时签到已启用' : '定时签到未启用' }}</span><span class="summary-chip">今日已签到 <b>{{ workbench.signed_today ? 1 : 0 }}</b> / 1</span><span class="summary-chip">账号就绪 <b>{{ workbench.configured ? 1 : 0 }}</b> / 1</span><span class="summary-time">更新于 {{ updated }}</span></div>
          <section class="stats"><article class="stat"><span>⚡</span><small>今日积分</small><strong>{{ points(workbench.last?.today_points) }}</strong><em>{{ workbench.last?.time || '尚未执行' }}</em></article><article class="stat"><span>🔥</span><small>连续签到</small><strong>{{ workbench.last?.streak ?? '—' }}<b> 天</b></strong><em>连续天数</em></article><article class="stat"><span>🏅</span><small>累计积分</small><strong>{{ points(workbench.last?.total) }}</strong><em>{{ workbench.username || 'NodeLoc 账户' }}</em></article><article class="stat"><span>✓</span><small>定时任务</small><strong>{{ workbench.enabled ? '已启用' : '未启用' }}</strong><em>{{ workbench.cron || '—' }} · {{ updated }}</em></article></section>
          <section class="panel message-panel"><div><span class="kicker">LATEST RESULT</span><p>{{ workbench.last?.message || '配置 Cookie 后运行一次签到。' }}</p></div><small>{{ workbench.last?.status || '等待首次执行' }}</small></section>
          <section class="panel cumulative-panel"><div class="panel-head"><div><span class="kicker">CUMULATIVE</span><h2>累积数据</h2></div></div><div class="cumulative-grid"><div><small>累计签到</small><strong>{{ cumulative.days }}</strong><em>天</em></div><div><small>累计获得</small><strong>{{ cumulative.points }}</strong><em>积分</em></div><div><small>当前连续</small><strong>{{ cumulative.streak }}</strong><em>天</em></div><div><small>最近执行</small><strong class="small-value">{{ cumulative.last }}</strong><em>本地记录</em></div></div></section>
          <section class="panel history-panel"><div class="panel-head"><div><span class="kicker">HISTORY</span><h2>签到记录</h2><span class="count">共 {{ filteredHistory.length }} 条</span></div><select v-model="historyFilter" class="filter-select" aria-label="筛选签到状态"><option value="all">全部状态</option><option value="success">成功</option><option value="already">已签到</option><option value="failure">失败</option></select></div><div class="table-wrap"><table><thead><tr><th>时间</th><th>状态</th><th>结果</th><th class="right">积分</th></tr></thead><tbody><tr v-for="(row, i) in filteredHistory" :key="i"><td>{{ row.time || '—' }}</td><td><span class="row-status" :class="row.status">{{ row.status === 'success' ? '成功' : row.status === 'already' ? '已签到' : '失败' }}</span></td><td>{{ row.message || '—' }}</td><td class="right points">{{ points(row.today_points) }}</td></tr><tr v-if="!filteredHistory.length"><td colspan="4" class="empty">暂无签到记录</td></tr></tbody></table></div></section>
          <section class="rule-grid"><article class="panel rule"><span class="kicker">RULE</span><h3>自动防重复</h3><p>先查询今日状态；已签到不会重复提交 POST。失败会在下一次定时任务重试。</p></article><article class="panel rule"><span class="kicker">RESET</span><h3>北京时间重置</h3><p>每天 0 点后进入新的一天；签到记录按 Asia/Shanghai 计算。</p></article></section>
        </template>
        <template v-else><div class="heading"><div><span class="kicker">CONFIGURATION</span><h1>设置</h1><p>修改后保存，不会覆盖未修改的字段。</p></div></div><SettingsEditor :config="config" :saving="saving" @save="save" @reset="loadAll" /></template>
      </main>
    </div>
  </div>
</template>
<style src="../styles.css"></style>
