<script setup lang="ts">
import { computed } from 'vue'
const props = defineProps<{ text: string, keyword: string }>()
// 与 SQLite 内置 lower 一致，仅折叠 ASCII 大小写。长正文只标出首处，避免生成海量节点。
const fold = (value: string) => value.replace(/[A-Z]/g, c => c.toLowerCase())
const at = computed(() => props.keyword ? fold(props.text).indexOf(fold(props.keyword)) : -1)
const end = computed(() => at.value + props.keyword.length)
</script>

<template>
  <template v-if="at < 0">{{ text }}</template>
  <template v-else>{{ text.slice(0, at) }}<mark>{{ text.slice(at, end) }}</mark>{{ text.slice(end) }}</template>
</template>

<style scoped>
mark { background: #ffedab; color: inherit; border-radius: 3px; }
</style>
