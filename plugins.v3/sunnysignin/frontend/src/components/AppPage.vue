<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { BRAND_LOGO_DARK, BRAND_LOGO_LIGHT } from '../brand'
import { useHostEnvironment } from '../hostEnv'
import { EMPTY, errorMessage, isRecord, loadWorkbench, pluginPath, refreshData, runNow, saveConfig, unwrap } from '../api'
import type { HistoryRow, Workbench } from '../types'

const props = defineProps<{ api?: any; pluginId?: string; initialConfig?: any; initialView?: 'overview' | 'history' | 'settings' }>()
const emit = defineEmits<{ close: [] }>()
const { host } = useHostEnvironment()
type View = 'overview' | 'history' | 'settings'
const view = ref<View>(props.initialView || 'overview')
const initialTheme = host.theme || (typeof window !== 'undefined' && window.matchMedia('(prefers-color-scheme: light)').matches ? 'light' : 'dark')
const theme = ref<'dark' | 'light'>(initialTheme)
const loading = ref(false), saving = ref(false), running = ref(false), refreshing = ref(false)
const error = ref(''), notice = ref('')
const workbench = ref<Workbench>({})
const config = ref<Record<string, any>>({})
const showSecret = ref(false)
const runAfterSave = ref(false)
const originalBodyBackground = typeof document !== 'undefined' ? document.body.style.background : ''

watch(() => host.theme, value => { if (value) theme.value = value })
watch([theme, () => host.isShell], ([value, isShell]) => {
  if (typeof document === 'undefined' || isShell) return
  const bg = value === 'light' ? '#fffdf5' : '#151009'
  document.body.style.background = bg
  document.documentElement.style.background = bg
}, { immediate: true })
onUnmounted(() => { if (typeof document !== 'undefined') { document.body.style.background = originalBodyBackground; document.documentElement.style.background = '' } })

const brandLogo = computed(() => theme.value === 'dark' ? BRAND_LOGO_DARK : BRAND_LOGO_LIGHT)
const checkinState = computed(() => workbench.value.checkin_state || {})
const isSilentToday = computed(() => Boolean(checkinState.value.completedDate) && checkinState.value.completedDate === workbench.value.today)
const retryWaitCount = computed(() => Number(checkinState.value.skipRemaining || 0))
const cronText = computed(() => String(workbench.value.cron || workbench.value.config?.cron || ''))
const lastRunText = computed(() => {
  const stamp = Number(checkinState.value.lastRunAt || 0)
  if (!stamp) return '尚未执行'
  const moment = new Date(stamp * 1000)
  const pad = (value: number) => String(value).padStart(2, '0')
  return `${moment.getFullYear()}-${pad(moment.getMonth() + 1)}-${pad(moment.getDate())} ${pad(moment.getHours())}:${pad(moment.getMinutes())}`
})
const session = computed(() => workbench.value.session || {})
const history = computed<HistoryRow[]>(() =>
  (workbench.value.history || []).slice().sort((a, b) => String(b.time || '').localeCompare(String(a.time || ''))))
const recent = computed(() => history.value.slice(0, 5))
const checkedToday = computed(() => Boolean(session.value.checkedToday))
const accountName = computed(() => String(session.value.username || '').trim())
const pointsValue = computed(() => session.value.points == null ? (EMPTY as any) : numberText(session.value.points))
const daysValue = computed(() => (session.value.days ?? EMPTY) as any)
const totalValue = computed(() => (session.value.totalDays ?? EMPTY) as any)
const cardsValue = computed(() => session.value.makeupCards ?? (EMPTY as any))
const todayValue = computed(() => {
  const today = session.value.todayPoints
  return today === null || today === undefined ? (EMPTY as any) : `+${today}`
})
function numberText(value: unknown, digits = 0) {
  const parsed = Number(value)
  if (!Number.isFinite(parsed)) return EMPTY
  return parsed.toLocaleString('zh-CN', { minimumFractionDigits: digits, maximumFractionDigits: digits })
}
function textOrEmpty(value: unknown) {
  const text = String(value ?? '').trim()
  return text || EMPTY
}
const profileGroups = computed(() => {
  const info = session.value
  const group = (title: string, rows: { label: string; value: string }[]) => ({ title, rows })
  return [
    group('账号', [
      { label: '用户 ID', value: textOrEmpty(info.uid) },
      { label: '等级', value: info.userClass != null ? `Lv${info.userClass}` : EMPTY },
      { label: '勋章', value: info.medalCount != null ? `${info.medalCount} 枚` : EMPTY },
      { label: '注册时间', value: textOrEmpty(info.addedAt) },
      { label: '最后登录', value: textOrEmpty(info.lastLogin) },
      { label: '邮箱', value: textOrEmpty(info.email) },
    ]),
    group('数据', [
      { label: '分享率', value: info.ratio != null ? numberText(info.ratio, 3) : EMPTY },
      { label: '上传量', value: textOrEmpty(info.uploaded) },
      { label: '下载量', value: textOrEmpty(info.downloaded) },
      { label: '真实上传', value: textOrEmpty(info.realUploaded) },
      { label: '真实下载', value: textOrEmpty(info.realDownloaded) },
      { label: '做种积分', value: info.seedPoints != null ? numberText(info.seedPoints) : EMPTY },
    ]),
    group('做种与特权', [
      { label: '做种数', value: info.seedingCount != null ? `${info.seedingCount} 个` : EMPTY },
      { label: '做种体积', value: textOrEmpty(info.seedingSize) },
      { label: '上/下载比', value: info.seedingRatio != null ? numberText(info.seedingRatio, 3) : EMPTY },
      { label: '做种时长', value: textOrEmpty(info.seedingTime) },
      { label: '下载时长', value: textOrEmpty(info.leechingTime) },
      { label: '药量', value: info.invites != null ? `${numberText(info.invites)} / ${numberText(info.temporaryInvites ?? 0)}` : EMPTY },
      { label: '彩虹 ID 到期', value: textOrEmpty(info.rainbowUntil) },
      { label: 'VIP 到期', value: textOrEmpty(info.vipUntil) },
    ]),
  ]
})
const statusText = computed(() => checkedToday.value ? '今日已签到' : '今日未签到')
const lastRun = computed(() => history.value[0] || null)
const updatedAt = computed(() => String(workbench.value.updated_at || ''))

function formatTime(value: unknown) { const text = String(value || ''); if (!text) return '—'; const d = new Date(text.replace(' ', 'T')); if (Number.isNaN(d.getTime())) return text; const p = (n: number) => String(n).padStart(2, '0'); return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}` }
function statusLabel(value: unknown) { return value === 'success' ? '签到成功' : value === 'already' ? '今日已签到' : value === 'failed' ? '失败' : String(value || '—') }
function statusClass(value: unknown) { return value === 'success' || value === 'already' ? 'pos' : 'neg' }
function toggleTheme() { theme.value = theme.value === 'dark' ? 'light' : 'dark' }

async function load() {
  if (!props.api) { error.value = '宿主未提供 API'; return }
  loading.value = true; error.value = ''
  try {
    workbench.value = await loadWorkbench(props.api, props.pluginId || '')
    config.value = { ...(workbench.value.config || {}) }
  } catch (err) { error.value = errorMessage(err) } finally { loading.value = false }
}
async function run() {
  if (!props.api) return
  running.value = true; error.value = ''; notice.value = ''
  try {
    await runNow(props.api, props.pluginId || '')
    notice.value = '签到任务已提交，正在刷新结果。'
    await load()
  } catch (err) { error.value = errorMessage(err) } finally { running.value = false }
}
async function refresh() {
  if (!props.api) return
  refreshing.value = true; error.value = ''; notice.value = ''
  try {
    await refreshData(props.api, props.pluginId || '')
    notice.value = '数据已刷新。'
    await load()
  } catch (err) { error.value = errorMessage(err) } finally { refreshing.value = false }
}
async function save() {
  if (!props.api) return
  saving.value = true; error.value = ''
  try {
    await saveConfig(props.api, props.pluginId || '', config.value)
    emit('close')
    const shouldRun = runAfterSave.value && Boolean(config.value.enabled)
    if (shouldRun) void runNow(props.api, props.pluginId || '').catch(() => {})
  } catch (err) { error.value = errorMessage(err) } finally { saving.value = false }
}
watch(view, value => { if (value === 'settings') runAfterSave.value = false })
onMounted(load)
</script>

<template>
  <div class="dz-root" :data-theme="theme" :data-host="host.isShell ? 'app' : 'web'">
    <header class="dz-topbar">
      <div class="dz-brand">
        <img class="dz-logo-mark dz-logo-img" :src="brandLogo" alt="SunnyPT" />
        <div><strong>SunnyPT <em>签到</em></strong><small>每日签到</small></div>
      </div>
      <nav class="dz-tabs">
        <button :class="{ active: view === 'overview' }" @click="view = 'overview'"><span class="dz-tab-icon">✓</span>总览</button>
        <button :class="{ active: view === 'history' }" @click="view = 'history'"><span class="dz-tab-icon">▤</span>记录</button>
        <button :class="{ active: view === 'settings' }" @click="view = 'settings'"><span class="dz-tab-icon">⚙</span>设置</button>
      </nav>
      <div class="dz-actions">
        <button class="dz-icon" :title="theme === 'dark' ? '切换浅色' : '切换深色'" @click="toggleTheme">{{ theme === 'dark' ? '☀' : '☾' }}</button>
        <button class="dz-icon" title="关闭" @click="emit('close')">×</button>
      </div>
    </header>

    <main class="dz-main">
      <div v-if="error" class="dz-alert">{{ error }}<button @click="load">重试</button></div>
      <div v-if="notice" class="dz-notice">{{ notice }}</div>

      <template v-if="view === 'overview'">
        <section class="dz-hero">
          <div>
            <div class="dz-kicker">SUNNYPT · DAILY CHECK-IN · v1.1.5</div>
            <h1>{{ accountName || '未读取账号' }}</h1>
            <p>{{ checkedToday ? '今日已完成签到，魔力与连续天数已更新。' : '还没有签到，点右侧按钮立即签到。' }}</p>
            <div class="dz-chips">
              <span class="dz-chip" :class="{ on: workbench.enabled }"><i />{{ workbench.enabled ? '插件已启用' : '未启用' }}</span>
              <span class="dz-chip" :class="{ on: checkedToday }"><i />{{ statusText }}</span>
              <span class="dz-chip"><i />Token {{ session.tokenValid ? '有效' : '待检查' }}</span>
              <span v-if="session.userClass" class="dz-chip"><i />Lv{{ session.userClass }}</span>
              <span v-if="isSilentToday" class="dz-chip"><i />静默中 · 不再请求接口</span>
              <span v-else-if="retryWaitCount > 0" class="dz-chip"><i />失败退避 · 剩余 {{ retryWaitCount }} 次触发</span>
              <span class="dz-chip dz-chip-time"><i />最近执行 {{ lastRunText }}</span>
            </div>
            <div class="dz-heading-actions">
              <button v-if="!checkedToday" class="dz-button" :disabled="running || loading" @click="run">{{ running ? '签到中…' : '立即签到' }}</button>
              <span v-else class="dz-done-hint">今日已签到</span>
              <button class="dz-button ghost" :disabled="refreshing || loading" @click="refresh">{{ refreshing ? '刷新中…' : '刷新数据' }}</button>
            </div>
          </div>
          <aside class="dz-hero-magic"><small>当前魔力</small><strong>{{ pointsValue }}</strong></aside>
        </section>

        <div v-if="loading" class="dz-loading"><span class="dz-spinner"></span>正在读取签到数据…</div>
        <template v-else>
          <div class="dz-metrics">
            <article class="dz-metric"><span>🔥</span><small>连续打卡</small><strong>{{ daysValue }}</strong><em>天</em></article>
            <article class="dz-metric"><span>📅</span><small>累计打卡</small><strong>{{ totalValue }}</strong><em>天</em></article>
            <article class="dz-metric"><span>✨</span><small>今日获取</small><strong>{{ todayValue }}</strong><em>今日签到魔力</em></article>
            <article class="dz-metric"><span>🎫</span><small>补签卡</small><strong>{{ cardsValue }}</strong><em>张</em></article>
          </div>

          <section class="dz-card">
            <div class="dz-section-head">
              <div><span class="dz-kicker">PROFILE</span><h2>账号信息</h2></div>
            </div>
            <div class="dz-info-groups">
              <section v-for="group in profileGroups" :key="group.title" class="dz-info-group">
                <h4>{{ group.title }}</h4>
                <dl class="dz-info-list">
                  <div v-for="row in group.rows" :key="row.label" class="dz-info-row">
                    <dt>{{ row.label }}</dt><dd>{{ row.value }}</dd>
                  </div>
                </dl>
              </section>
            </div>
          </section>

          <section class="dz-card records">
            <div class="dz-section-head">
              <div><span class="dz-kicker">RECENT</span><h2>最近签到</h2><p>共 {{ history.length }} 条</p></div>
              <button class="dz-link" @click="view = 'history'">查看全部 →</button>
            </div>
            <div v-if="recent.length" class="dz-recent-list">
              <article v-for="(row, index) in recent" :key="index" class="dz-recent">
                <div class="dz-recent-main"><strong>{{ statusLabel(row.status) }}</strong><small>{{ formatTime(row.time) }} · 魔力 {{ row.balance ?? '—' }}</small></div>
                <span :class="statusClass(row.status)">{{ row.points != null ? '+' + row.points : (row.status === 'already' ? '今日已签' : '—') }}</span>
              </article>
            </div>
            <div v-else class="dz-empty">暂无签到记录</div>
          </section>
        </template>
      </template>

      <template v-else-if="view === 'history'">
        <section class="dz-heading">
          <div><div class="dz-kicker">SUNNYPT · HISTORY</div><h1>签到记录</h1><p>共 {{ history.length }} 条</p></div>
          <div class="dz-heading-actions"><button class="dz-button ghost" :disabled="loading" @click="load">{{ loading ? '读取中…' : '刷新数据' }}</button></div>
        </section>
        <div v-if="history.length" class="dz-table-wrap">
          <table class="dz-table">
            <thead><tr><th>时间</th><th>状态</th><th>魔力</th><th>连续</th><th>累计</th></tr></thead>
            <tbody>
              <tr v-for="(row, index) in history" :key="index">
                <td>{{ formatTime(row.time) }}</td>
                <td :class="statusClass(row.status)">{{ statusLabel(row.status) }}</td>
                <td>{{ row.points != null ? '+' + row.points : '—' }}</td>
                <td>{{ row.days ?? '—' }}</td>
                <td>{{ row.totalDays ?? '—' }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <div v-else class="dz-empty">暂无签到记录</div>
      </template>

      <template v-else>
        <section class="dz-heading">
          <div><div class="dz-kicker">SUNNYPT · SETTINGS</div><h1>设置</h1><p>Token 优先；未填写或失效时用账号密码自动登录换取。</p></div>
        </section>
        <section class="dz-settings">
          <div class="dz-setting-group">
            <h3>功能开关</h3>
            <div class="dz-form-grid">
              <label class="dz-switch"><input v-model="config.enabled" type="checkbox" /><span>启用插件（按周期自动签到）</span></label>
              <label class="dz-switch"><input v-model="config.notify" type="checkbox" /><span>发送结果通知</span></label>
              <label class="dz-switch"><input v-model="config.use_proxy" type="checkbox" /><span>使用系统代理</span></label>
              <label class="dz-switch"><input v-model="runAfterSave" type="checkbox" /><span>保存后在后台执行一次</span></label>
            </div>
          </div>
          <div class="dz-setting-group">
            <h3>账号与周期</h3>
            <div class="dz-form-grid">
              <label class="dz-field"><span>用户名</span><input v-model="config.username" placeholder="SunnyPT 用户名" /></label>
              <label class="dz-field"><span>密码</span>
                <div class="dz-input-wrap">
                  <input v-model="config.password" :type="showSecret ? 'text' : 'password'" placeholder="SunnyPT 密码" />
                  <button type="button" @click="showSecret = !showSecret">{{ showSecret ? '隐藏' : '显示' }}</button>
                </div>
              </label>
              <label class="dz-field"><span>Token（可选）</span>
                <div class="dz-input-wrap">
                  <input v-model="config.token" :type="showSecret ? 'text' : 'password'" placeholder="留空则用账号密码自动登录" />
                  <button type="button" @click="showSecret = !showSecret">{{ showSecret ? '隐藏' : '显示' }}</button>
                </div>
              </label>
              <label class="dz-field"><span>2FA Secret（可选）</span>
                <div class="dz-input-wrap">
                  <input v-model="config.totp_secret" :type="showSecret ? 'text' : 'password'" placeholder="开启谷歌验证时填写，留空则登录不填 code" />
                  <button type="button" @click="showSecret = !showSecret">{{ showSecret ? '隐藏' : '显示' }}</button>
                </div>
                <small class="dz-field-help">站点开启 Google 二次验证时，把验证器的 Base32 密钥填到这里，插件每次登录自动生成 6 位 code；不填则登录请求不带 code。</small>
              </label>
              <label class="dz-field"><span>执行周期</span><input v-model="config.cron" placeholder="5 8 * * *" /><small class="dz-field-help">cron 表达式，默认每天 08:05 签到。</small></label>
              <label class="dz-field"><span>记录保留天数</span><input v-model.number="config.history_days" type="number" min="1" max="365" /></label>
            </div>
          </div>
        </section>
        <div class="dz-form-actions">
          <button class="dz-button" :disabled="saving" @click="save">{{ saving ? '保存中…' : '保存设置' }}</button>
          <button class="dz-button ghost" @click="view = 'overview'">返回总览</button>
        </div>
      </template>
    </main>
  </div>
</template>