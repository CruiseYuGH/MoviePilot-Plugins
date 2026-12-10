<script setup lang="ts">
import { ref, watch } from 'vue';
import type { PluginConfig } from '../types';
import { cloneConfig } from '../api';
const props = defineProps<{ config: PluginConfig; saving?: boolean }>();
const emit = defineEmits<{ save: [config: PluginConfig]; reset: [] }>();
const draft = ref<PluginConfig>(cloneConfig(props.config));
const error = ref('');
const revealed = ref(false);
watch(() => props.config, (value) => { draft.value = cloneConfig(value); error.value = ''; }, { deep: true });
function submit() {
  const timeout = Number(draft.value.timeout);
  const days = Number(draft.value.history_days);
  if (!Number.isFinite(timeout) || timeout < 5 || timeout > 120) { error.value = '请求超时必须是 5–120 秒'; return; }
  if (!Number.isInteger(days) || days < 1 || days > 365) { error.value = '历史保留天数必须是 1–365'; return; }
  if (String(draft.value.cron || '').trim().split(/\s+/).length !== 5) { error.value = 'Cron 必须包含 5 段'; return; }
  error.value = '';
  emit('save', { ...draft.value, timeout, history_days: days });
}
</script>
<template>
  <form class="settings-form" @submit.prevent="submit">
    <section class="panel settings-card">
      <div class="section-head"><div><span class="kicker">GENERAL</span><h2>基础设置</h2><p>控制定时签到、通知和一次性执行。</p></div></div>
      <div class="form-grid">
        <label class="switch-row"><span><strong>启用定时签到</strong><small>按 Cron 自动运行。</small></span><input v-model="draft.enabled" type="checkbox" role="switch" /><i class="switch" /></label>
        <label class="switch-row"><span><strong>发送通知</strong><small>成功、已签到和失败都会通知。</small></span><input v-model="draft.notify" type="checkbox" role="switch" /><i class="switch" /></label>
        <label class="switch-row"><span><strong>保存后立即签到一次</strong><small>仅本次保存触发，执行后后端复位。</small></span><input v-model="draft.onlyonce" type="checkbox" role="switch" /><i class="switch" /></label>
        <div class="field"><label for="nl-cron">执行周期（Cron）</label><input id="nl-cron" v-model="draft.cron" placeholder="0 8 * * *" /><small>默认每天 08:00，时区 Asia/Shanghai。</small></div>
        <div class="field"><label for="nl-timeout">请求超时（秒）</label><input id="nl-timeout" v-model.number="draft.timeout" type="number" min="5" max="120" /></div>
        <div class="field"><label for="nl-days">历史保留天数</label><input id="nl-days" v-model.number="draft.history_days" type="number" min="1" max="365" /></div>
      </div>
    </section>
    <section class="panel settings-card">
      <div class="section-head"><div><span class="kicker">NODELOC.COM</span><h2>账号与网络</h2><p>Cookie 留空自动读取 MoviePilot 站点管理。</p></div></div>
      <div class="form-grid">
        <div class="field wide"><label for="nl-cookie">NodeLoc Cookie</label><div class="password-control"><input id="nl-cookie" v-model="draft.cookie" :type="revealed ? 'text' : 'password'" placeholder="留空自动读取站点管理" autocomplete="new-password" /><button type="button" class="reveal-btn" @click="revealed = !revealed">{{ revealed ? '隐藏' : '显示' }}</button></div><small>支持整段 Cookie；只保存在插件配置中。</small></div>
        <div class="field wide"><label for="nl-ua">User-Agent</label><input id="nl-ua" v-model="draft.user_agent" placeholder="留空使用内置 Chrome UA" /></div>
        <div class="field"><label for="nl-zone">时区请求头</label><input id="nl-zone" v-model="draft.time_zone" placeholder="Asia/Shanghai" /></div>
        <label class="switch-row"><span><strong>使用系统代理</strong><small>读取 MoviePilot PROXY 配置。</small></span><input v-model="draft.use_proxy" type="checkbox" role="switch" /><i class="switch" /></label>
      </div>
    </section>
    <div v-if="error" class="form-error">{{ error }}</div>
    <div class="savebar"><button type="button" class="btn ghost" @click="emit('reset')">重新读取</button><button class="btn primary" :disabled="saving">{{ saving ? '保存中…' : '保存配置' }}</button></div>
  </form>
</template>
