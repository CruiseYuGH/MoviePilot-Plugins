<script setup lang="ts">
import AppPage from './AppPage.vue';
defineOptions({ inheritAttrs: false });
defineProps<{ api?: any; pluginId?: string; initialConfig?: any }>();
</script>
<template><AppPage v-bind="$attrs" :api="api" :plugin-id="pluginId" :initial-config="initialConfig" initial-view="settings" /></template>
