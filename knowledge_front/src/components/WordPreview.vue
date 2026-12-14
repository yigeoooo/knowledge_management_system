<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref } from 'vue'
import { api } from '../lib/session'

const props = defineProps<{ documentId: string; versionId: string }>()
const emit = defineEmits<{ unavailable: [] }>()
const url = ref('')
const abort = new AbortController()

onMounted(async () => {
  try {
    const pdf = await api<Blob>(`/documents/${props.documentId}/office/preview`, {
      method: 'POST',
      body: JSON.stringify({ version_id: props.versionId }),
      responseType: 'blob',
      timeoutMs: 30000,
      signal: abort.signal,
    })
    if (abort.signal.aborted) return
    if (pdf.type !== 'application/pdf' || !pdf.size) return emit('unavailable')
    url.value = URL.createObjectURL(pdf)
  } catch {
    if (!abort.signal.aborted) emit('unavailable')
  }
})

onBeforeUnmount(() => {
  abort.abort()
  if (url.value) URL.revokeObjectURL(url.value)
})
</script>

<template>
  <div v-loading="!url" element-loading-text="正在生成只读预览…" class="word-preview">
    <iframe v-if="url" title="Word 快速预览" :src="url" @error="emit('unavailable')" />
  </div>
</template>

<style scoped>
.word-preview {
  position: relative;
  z-index: 1;
  height: calc(100dvh - 168px);
  min-height: 440px;
  overflow: hidden;
  border: 1px solid var(--el-border-color-light);
  border-radius: 6px;
  background: var(--el-bg-color);
}
iframe { display: block; width: 100%; height: 100%; border: 0; }
</style>
