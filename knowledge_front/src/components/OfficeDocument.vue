<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref, shallowRef } from 'vue'
import { DocumentEditor } from '@onlyoffice/document-editor-vue'
import type { Config } from '@onlyoffice/doceditor-types'
import { api, ApiError } from '../lib/session'

const props = defineProps<{
  documentId?: string
  versionId?: string
  draftFormat?: 'docx' | 'xlsx'
  draftId?: string
  filename: string
  editing: boolean
  busy: boolean
}>()
const emit = defineEmits<{ changed: []; ready: [ready: boolean]; opened: [id: string, format: 'docx' | 'xlsx']; published: [id: string] }>()
const config = shallowRef<Config>()
const failure = ref('')
const ready = ref(false)
const appLoaded = ref(false)
const loadingText = ref('正在打开文档…')
const serverUrl = new URL('/onlyoffice/', window.location.origin).href
const abort = new AbortController()
let editId: string | null = null
let syncing = false
let timeout: number | undefined
let slowLoad: number | undefined
let cellObserver: MutationObserver | undefined

function stopLoading() {
  window.clearTimeout(timeout)
  window.clearTimeout(slowLoad)
}

interface SaveResult {
  status: 'OPEN' | 'SAVING' | 'FAILED' | 'SAVED' | 'CANCELLED'
  version_id: string | null
  document_id: string | null
  message: string | null
}

function failed(message: string) {
  stopLoading()
  failure.value = message
  if (!ready.value) emit('ready', false)
}

async function openSession() {
  const { draftFormat, draftId } = props
  const url = draftFormat ? '/office/drafts' : `/documents/${props.documentId}/office`
  function open(params: object) {
    return api<{ config: Config; edit_id: string | null } | SaveResult>(url, {
      method: 'POST', body: JSON.stringify(params), timeoutMs: 105000, signal: abort.signal,
    })
  }
  if (!draftFormat) return open({ version_id: props.versionId, mode: props.editing ? 'edit' : 'view' })
  try {
    return await open({ format: draftFormat, edit_id: draftId })
  } catch (error) {
    // Older tabs could store the new selection alongside the previous format's draft.
    if (!draftId || !(error instanceof ApiError) || error.code !== 40901 || abort.signal.aborted) throw error
    const format = draftFormat === 'docx' ? 'xlsx' : 'docx'
    return open({ format, edit_id: draftId }).catch(() => { throw error })
  }
}

onMounted(async () => {
  try {
    slowLoad = window.setTimeout(() => { loadingText.value = '正在加载编辑器和字体，首次打开可能需要一些时间…' }, 15000)
    const session = await openSession()
    if (abort.signal.aborted) return
    if ('status' in session && props.draftId) {
      const result = await waitForSave('/office/edits/' + props.draftId, session)
      if (result.document_id) emit('published', result.document_id)
      return
    }
    if (!('config' in session)) throw new Error('无法恢复草稿')
    editId = session.edit_id
    if (editId && props.draftFormat) {
      const format = session.config.document?.fileType
      if (format !== 'docx' && format !== 'xlsx') throw new Error('无法识别草稿格式')
      emit('opened', editId, format)
    }
    timeout = window.setTimeout(() => failed('文档加载超时，请检查文档服务或下载原文件。'), 300000)
    config.value = {
      ...session.config, width: '100%', height: '100%',
      events: {
        onDocumentReady() {
          stopLoading()
          failure.value = ''
          ready.value = true
          watchCellInput()
          emit('ready', true)
        },
        onDocumentStateChange(event) {
          syncing = event.data === true
          if (syncing && props.editing) emit('changed')
        },
        onError() { failed('Office 无法打开或同步此文档，请检查连接及文件格式。') },
      },
    }
  } catch (error) {
    if (!abort.signal.aborted) failed((error as Error).message)
  }
})

onBeforeUnmount(() => {
  cellObserver?.disconnect()
  abort.abort()
  stopLoading()
})

const panel = ref<HTMLElement>()

// Docs 10 omits these RequireJS dependencies. Partial caches can load a
// field, dialog or tooltip before the component it extends.
function configureOfficeModules(event: Event) {
  const frame = event.target
  if (!(frame instanceof HTMLIFrameElement) || !frame.contentDocument) return
  if (frame.contentDocument.getElementById('loading-mask')) appLoaded.value = true
  const win = frame.contentWindow as (Window & {
    requirejs?: { config(options: { shim: Record<string, string[]> }): void }
  }) | null
  const lib = 'common/main/lib/'
  const base = lib + 'component/BaseView'
  win?.requirejs?.config({
    shim: {
      [lib + 'component/TextareaField']: [base],
      [lib + 'component/HSBColorPicker']: [base],
      [lib + 'component/MaskedField']: [base],
      [lib + 'view/ExtendedColorDialog']: [lib + 'component/Window'],
      tip: [lib + 'mods/tooltip'],
    },
  })
}

// Docs 10 reports a spreadsheet change only after the active cell is committed.
// The editor is served on our own origin. Keep the version-specific bridge here.
function sheetFrame() {
  if (!props.editing || !/\.xlsx?$/i.test(props.filename)) return
  return panel.value?.querySelector('iframe')
}

function watchCellInput() {
  const cell = sheetFrame()?.contentDocument?.getElementById('ce-canvas-outer')
  if (!cell) return
  cellObserver?.disconnect()
  cellObserver = new MutationObserver(() => {
    if (cell.offsetWidth) emit('changed')
  })
  cellObserver.observe(cell, { attributes: true, attributeFilter: ['style'] })
}

async function finishCellInput() {
  const frame = sheetFrame()
  if (!frame) return
  const field = frame.contentDocument?.getElementById('ce-canvas-outer')
  const win = frame.contentWindow as (Window & {
    Asc?: { editor?: { asc_closeCellEditor?: () => boolean } }
  }) | null
  const editor = win?.Asc?.editor
  if (!field?.offsetWidth) return
  const message = '单元格仍在编辑，请确认输入并按回车后再保存。'
  if (!editor?.asc_closeCellEditor || !editor.asc_closeCellEditor()) throw new Error(message)
  await pause(100)
  if (field.offsetWidth) throw new Error(message)
}

async function fullscreen() {
  if (document.fullscreenElement) await document.exitFullscreen()
  else await panel.value?.requestFullscreen()
}

function pause(ms: number) {
  return new Promise(resolve => window.setTimeout(resolve, ms))
}

async function save(target?: { knowledge_base_id: string; title: string }) {
  if (!editId || !ready.value) throw new Error('编辑器尚未就绪')
  await finishCellInput()
  // Wait for the editor's own autosave to deliver the last keystrokes to Docs.
  const isPDF = props.filename.toLowerCase().endsWith('.pdf')
  const deadline = Date.now() + (isPDF ? 6000 : 20000)
  await pause(250)
  while (syncing && Date.now() < deadline) await pause(200)
  if (syncing) throw new Error(isPDF
    ? '批注或文字尚未同步，请点击 PDF 页面空白处结束输入，再次保存。'
    : '修改仍在同步，请结束单元格或文字输入后再次保存。')
  const path = `/office/edits/${editId}`
  const result = await waitForSave(path, await api<SaveResult>(path + '/save', {
    method: 'POST', body: JSON.stringify(target || {}), timeoutMs: 25000, signal: abort.signal,
  }))
  return result.document_id || result.version_id!
}

async function waitForSave(path: string, result: SaveResult) {
  const stop = Date.now() + 125000
  while (result.status === 'SAVING' && Date.now() < stop) {
    await pause(750)
    result = await api<SaveResult>(path, { signal: abort.signal })
  }
  if (result.status !== 'SAVED' || !result.version_id) {
    throw new Error(result.message || '尚未确认保存结果，请保留编辑页面并重试')
  }
  return result
}

async function cancel() {
  if (editId) await api(`/office/edits/${editId}`, { method: 'DELETE' })
}

defineExpose({ save, cancel, fullscreen })
</script>

<template>
  <section ref="panel" class="office-panel" :aria-label="filename" :aria-busy="busy || !ready">
    <el-alert v-if="failure" :title="failure" type="error" :closable="false" show-icon />
    <div
      v-loading="(!failure && !ready && !appLoaded) || busy"
      :element-loading-text="busy ? '正在保存…' : loadingText"
      class="office-frame"
      :inert="busy"
      @load.capture="configureOfficeModules"
    >
      <DocumentEditor
        v-if="config"
        :id="'office-' + config.document?.key"
        :config="config"
        :document-server-url="serverUrl"
        :on-load-component-error="() => failed('文档服务连接失败，请稍后重试。')"
      />
    </div>
  </section>
</template>

<style scoped>
.office-panel:fullscreen { background: white; }
.office-panel:fullscreen .office-frame { height: 100dvh; }
.office-frame {
  height: calc(100dvh - 168px);
  min-height: 440px;
  overflow: hidden;
  border: 1px solid var(--el-border-color-light);
  border-radius: 6px;
}
.office-frame :deep(iframe) { display: block; width: 100%; height: 100%; border: 0; }
</style>
