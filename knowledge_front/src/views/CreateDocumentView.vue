<script setup lang="ts">
import { computed, defineAsyncComponent, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { onBeforeRouteLeave, useRouter } from "vue-router";
import { ElMessage, ElMessageBox } from "element-plus";
import { Upload, Refresh, Plus, FullScreen } from "@element-plus/icons-vue";
import type { JSONContent } from "@tiptap/core";
const OfficeDocument = defineAsyncComponent(() => import("../components/OfficeDocument.vue"));
const WordEditor = defineAsyncComponent(() => import("../components/WordEditor.vue"));
const ExcelEditor = defineAsyncComponent(() => import("../components/ExcelEditor.vue"));
import type { ExcelWorkbook } from "../components/ExcelEditor.vue";
import MarkdownContent from "../components/MarkdownContent.vue";
import { api, ApiError, session } from "../lib/session";
import { createUuid as requestId } from "../lib/uuid";

interface Base { id: string; name: string; status: string }
interface SavedDocument {
  document: { id: string; title: string; knowledge_base_id: string };
  version: { filename: string; status: string; error_message: string | null; task: { status: string; error_message: string | null } | null };
}
const router = useRouter();
const format = ref<"md" | "docx" | "xlsx">("md");
const title = ref("");
const office = ref<InstanceType<typeof OfficeDocument>>();
const officeId = ref("");
const officeDirty = ref(false);
const officeReady = ref(false);
const officeGeneration = ref(0);
const resetting = ref(false);
const legacyDraft = ref(false);
const useOffice = computed(() => session.onlyoffice && format.value !== "md" && !legacyDraft.value);
const markdown = ref("");
const wordContent = ref<JSONContent>({ type: "doc", content: [{ type: "paragraph" }] });
const wordText = ref("");
const emptyWorkbook = (): ExcelWorkbook => ({
  sheets: [{ id: "sheet1", name: "Sheet1", row_count: 100, column_count: 26, cells: {} }],
  active_sheet: "sheet1",
});
const excelWorkbook = ref<ExcelWorkbook>(emptyWorkbook());
const excelLatest = ref<ExcelWorkbook>(excelWorkbook.value);
const selectedBase = ref("");
const bases = ref<Base[]>([]);
const basesLoading = ref(false);
const basesError = ref("");
const saving = ref(false);
const error = ref("");
const draftError = ref("");
const saved = ref<SavedDocument | null>(null);
const statusLoading = ref(false);
const statusError = ref("");
let disposed = false;
let pollTimer: number | undefined;
let pollAttempts = 0;
let statusGeneration = 0;
let attempt: { signature: string; id: string } | null = null;
const draftKey = `kbs-document-draft:${session.user?.id}`;

try {
  const stored = sessionStorage.getItem(draftKey);
  if (stored) {
    const draft = JSON.parse(stored);
    if (draft.format === "md" || draft.format === "docx" || draft.format === "xlsx") format.value = draft.format;
    if (typeof draft.officeId === "string") officeId.value = draft.officeId;
    officeDirty.value = !!draft.officeDirty;
    if (!officeId.value && format.value !== "md") {
      legacyDraft.value = format.value === "docx"
        ? !!draft.wordContent?.content?.some((node: JSONContent) => node.type !== "paragraph" || node.content?.length)
        : !!draft.excelWorkbook?.sheets?.some((sheet: ExcelWorkbook["sheets"][number]) => Object.keys(sheet.cells || {}).length);
    }
    if (typeof draft.title === "string") title.value = draft.title;
    if (typeof draft.markdown === "string") markdown.value = draft.markdown;
    if (draft.wordContent?.type === "doc") wordContent.value = draft.wordContent;
    if (draft.excelWorkbook?.sheets?.length) {
      excelWorkbook.value = draft.excelWorkbook;
      excelLatest.value = draft.excelWorkbook;
    }
    if (typeof draft.selectedBase === "string") selectedBase.value = draft.selectedBase;
  }
} catch { draftError.value = "无法恢复浏览器草稿，请重新填写内容。"; }

const wordEditor = ref<{ reset(content: JSONContent): void; fullscreen(): void } | null>(null);
const excelEditor = ref<{ fullscreen(): void; snapshotForSave(): Promise<ExcelWorkbook> } | null>(null);
function updateWord(content: JSONContent, text: string) {
  wordContent.value = content;
  wordText.value = text;
}
function updateExcel(workbook: ExcelWorkbook) { excelLatest.value = workbook; }
const contentLength = computed(() => {
  if (format.value === "md") return markdown.value.length;
  if (format.value === "docx") return wordText.value.length;
  return excelLatest.value.sheets.reduce((count, sheet) => count + Object.keys(sheet.cells || {}).length, 0);
});
const hasContent = computed(() => {
  if (useOffice.value) return officeDirty.value;
  if (format.value === "md") return !!markdown.value.trim();
  if (format.value === "docx") return !!wordText.value.trim();
  return excelLatest.value.sheets.some(sheet => Object.values(sheet.cells || {}).some(cell => (cell.value !== null && cell.value !== "") || !!cell.formula));
});
const dirty = computed(() => !saved.value && (!!title.value.trim() || hasContent.value));
const canSave = computed(() => !!title.value.trim() && hasContent.value && !!selectedBase.value && !saving.value && !resetting.value && !saved.value && (useOffice.value ? officeReady.value : contentLength.value <= 200000));
const processing = computed(() => !!saved.value && ["UPLOADED", "PROCESSING", "EMBEDDING"].includes(saved.value.version.status) && saved.value.version.task?.status !== "FAILED");
const indexFailed = computed(() => saved.value?.version.status === "FAILED" || saved.value?.version.task?.status === "FAILED");
const documentLink = computed(() => session.pages.some(page => page.route_path === "/documents" && router.hasRoute(`page:${page.code}`)));

watch([format, title, markdown, wordContent, excelWorkbook, excelLatest, selectedBase, officeId, officeDirty], () => {
  if (saved.value) return;
  try {
    sessionStorage.setItem(draftKey, JSON.stringify({ format: format.value, officeId: officeId.value, officeDirty: officeDirty.value, title: title.value, markdown: markdown.value, wordContent: wordContent.value, excelWorkbook: excelLatest.value, selectedBase: selectedBase.value }));
    draftError.value = "";
  } catch { draftError.value = "浏览器草稿空间不足，请及时保存到知识库。"; }
}, { deep: true });

async function loadBases() {
  basesLoading.value = true;
  basesError.value = "";
  try {
    const all: Base[] = [];
    let page = 1;
    while (true) {
      const result = await api<{ items: Base[]; total?: number }>(`/knowledge-bases?status=active&page=${page}&page_size=100`);
      if (disposed) return;
      all.push(...result.items.filter(base => base.status === "active"));
      if (result.total == null || page * 100 >= result.total || !result.items.length) break;
      page += 1;
    }
    bases.value = all;
    if (!all.some(base => base.id === selectedBase.value)) selectedBase.value = "";
  } catch (value) { if (!disposed) basesError.value = (value as Error).message; }
  finally { if (!disposed) basesLoading.value = false; }
}
function openedDraft(id: string, actualFormat: "docx" | "xlsx") {
  officeId.value = id;
  if (format.value !== actualFormat) {
    format.value = actualFormat;
    ElMessage.warning(`已按原草稿恢复为 ${actualFormat === "docx" ? "Word" : "Excel"} 格式`);
  }
}
async function resetContent(nextFormat = format.value) {
  if (resetting.value || saving.value) return false;
  if (useOffice.value && !saved.value) {
    resetting.value = true;
    try { await office.value?.cancel(); }
    catch (value) { error.value = (value as Error).message; return false; }
    finally { resetting.value = false; }
  }
  if (disposed) return false;
  // Vue must see the new format in the same render that mounts the next editor.
  format.value = nextFormat;
  officeReady.value = false;
  officeDirty.value = false;
  officeId.value = "";
  officeGeneration.value++;
  legacyDraft.value = false;
  markdown.value = "";
  wordContent.value = { type: "doc", content: [{ type: "paragraph" }] };
  wordText.value = "";
  excelWorkbook.value = emptyWorkbook();
  excelLatest.value = excelWorkbook.value;
  wordEditor.value?.reset(wordContent.value);
  error.value = "";
  return true;
}
async function changeFormat(value: string | number | boolean | undefined) {
  if (value !== "md" && value !== "docx" && value !== "xlsx" || value === format.value || saving.value || resetting.value || saved.value) return;
  if (hasContent.value) {
    try { await ElMessageBox.confirm("切换格式会清空当前正文，标题和知识库选择会保留。", "切换文档格式", { confirmButtonText: "切换格式", cancelButtonText: "继续编辑", type: "warning" }); }
    catch { return; }
  }
  await resetContent(value);
}
async function refreshStatus() {
  if (!saved.value || disposed || statusLoading.value) return;
  window.clearTimeout(pollTimer);
  const generation = statusGeneration;
  statusLoading.value = true;
  statusError.value = "";
  try {
    const result = await api<SavedDocument>(`/documents/created/${saved.value.document.id}`);
    if (!disposed && generation === statusGeneration) saved.value = result;
  } catch (value) { if (!disposed && generation === statusGeneration) statusError.value = (value as Error).message; }
  finally {
    if (!disposed && generation === statusGeneration) {
      statusLoading.value = false;
      if (processing.value && !statusError.value && ++pollAttempts < 60) pollTimer = window.setTimeout(refreshStatus, 2000);
    }
  }
}
async function finishSave(result: SavedDocument) {
  if (disposed) return false;
  saved.value = result;
  try { sessionStorage.removeItem(draftKey); } catch { /* The document is already saved. */ }
  ElMessage.success("文档已保存到知识库");
  pollAttempts = 0;
  pollTimer = window.setTimeout(refreshStatus, 2000);
  return true;
}
async function loadPublished(id: string) {
  try {
    return await finishSave(await api<SavedDocument>(`/documents/created/${id}`));
  } catch (value) {
    error.value = "已保存，查询文档状态失败，请刷新重试。" + (value as Error).message;
    return false;
  }
}
async function save() {
  if (!canSave.value) {
    if (!saved.value && !saving.value) error.value = "请填写文档标题和正文，并选择知识库。";
    return false;
  }
  saving.value = true;
  error.value = "";
  try {
    if (useOffice.value) {
      if (!office.value) throw new Error("文档正在加载，请稍后保存");
      const id = await office.value.save({ title: title.value.trim(), knowledge_base_id: selectedBase.value });
      return await loadPublished(id);
    }
    if (format.value === "xlsx") {
      if (!excelEditor.value) throw new Error("表格正在加载，请稍后保存");
      excelLatest.value = await excelEditor.value.snapshotForSave();
    }
    const body = {
      knowledge_base_id: selectedBase.value,
      title: title.value.trim(),
      format: format.value,
      content: format.value === "md" ? markdown.value : format.value === "docx" ? wordContent.value : excelLatest.value,
    };
    const signature = JSON.stringify(body);
    if (attempt?.signature !== signature) attempt = { signature, id: requestId() };
    const result = await api<SavedDocument>("/documents/create", { method: "POST", body: JSON.stringify({ ...body, request_id: attempt.id }), timeoutMs: 120000 });
    return await finishSave(result);
  } catch (value) {
    if (!disposed) error.value = (value as Error).message;
    if (value instanceof ApiError && value.code === 40901) attempt = null;
    return false;
  }
  finally { if (!disposed) saving.value = false; }
}
async function newDocument() {
  if (saving.value) return;
  if (dirty.value) {
    try { await ElMessageBox.confirm("当前草稿尚未保存，确定清空并新建文档？", "新建文档", { type: "warning", confirmButtonText: "新建文档", cancelButtonText: "继续编辑" }); }
    catch { return; }
  }
  if (!await resetContent()) return;
  window.clearTimeout(pollTimer);
  ++statusGeneration;
  statusLoading.value = false;
  saved.value = null;
  title.value = "";
  statusError.value = "";
  attempt = null;
}
function beforeUnload(event: BeforeUnloadEvent) {
  if (dirty.value || saving.value) { event.preventDefault(); event.returnValue = ""; }
}
onBeforeRouteLeave(async () => {
  if (saving.value) { ElMessage.warning("正在保存，请稍候再离开"); return false; }
  if (!dirty.value) return true;
  try { await ElMessageBox.confirm(useOffice.value ? "文档尚未保存到知识库。离开后仅保留已同步的草稿，确定离开？" : "文档尚未保存到知识库，确定离开？草稿会保留在当前浏览器标签页。", "离开编辑页面", { confirmButtonText: "离开", cancelButtonText: "继续编辑" }); return true; }
  catch { return false; }
});
onMounted(() => { void loadBases(); window.addEventListener("beforeunload", beforeUnload); });
onBeforeUnmount(() => { disposed = true; window.clearTimeout(pollTimer); window.removeEventListener("beforeunload", beforeUnload); });
</script>

<template>
  <div class="page-heading">
    <div><div class="page-eyebrow">CREATE A DOCUMENT</div><h1>创建文档</h1><p>从空白开始记录知识，编写完成后保存到知识库。</p></div>
    <div class="authoring-actions">
      <el-button v-if="useOffice && !saved" :icon="FullScreen" :disabled="!officeReady" @click="office?.fullscreen()">全屏编辑</el-button>
      <el-button v-if="!useOffice && format === 'docx'" :icon="FullScreen" @click="wordEditor?.fullscreen()">全屏编辑</el-button>
      <el-button v-if="!useOffice && format === 'xlsx'" :icon="FullScreen" @click="excelEditor?.fullscreen()">全屏编辑</el-button>
      <el-button :icon="Plus" :disabled="saving || resetting" @click="newDocument">新建文档</el-button>
    </div>
  </div>
  <el-alert v-if="draftError" :title="draftError" type="warning" :closable="false" class="phase-notice" />
  <el-alert v-if="saved" :type="indexFailed ? 'warning' : 'success'" :closable="false" class="phase-notice" show-icon>
    <template #title>{{ saved.version.filename }} 已保存{{ saved.version.status === 'INDEXED' ? '，可用于知识问答' : indexFailed ? '，内容处理失败' : '，正在处理内容' }}</template>
    <p v-if="indexFailed">{{ saved.version.error_message || saved.version.task?.error_message }}</p>
    <p v-else-if="processing">处理完成后，知识库问答即可引用这份文档。</p>
    <el-button text :icon="Refresh" :loading="statusLoading" @click="refreshStatus">刷新状态</el-button>
    <el-button v-if="documentLink" text @click="router.push({ path: '/documents', query: { knowledge_base_id: saved.document.knowledge_base_id } })">查看知识库文档</el-button>
    <el-button text @click="newDocument">继续创建下一篇</el-button>
  </el-alert>
  <el-alert v-if="statusError" :title="statusError" type="error" :closable="false" class="phase-notice" />
  <el-card shadow="never" class="authoring-card">
    <div class="authoring-settings">
      <el-form label-position="top" class="authoring-form" @submit.prevent="save">
        <el-form-item label="文档标题" required><el-input v-model="title" aria-label="文档标题" placeholder="为文档起一个清晰的标题" maxlength="200" show-word-limit :disabled="saving || !!saved" /></el-form-item>
        <el-form-item label="保存到知识库" required>
          <el-select v-model="selectedBase" aria-label="保存到知识库" placeholder="选择知识库" filterable :loading="basesLoading" :disabled="saving || !!saved" no-data-text="暂无可用知识库">
            <el-option v-for="base in bases" :key="base.id" :value="base.id" :label="base.name" />
          </el-select>
        </el-form-item>
        <el-form-item label="文档格式"><el-radio-group :model-value="format" :disabled="saving || resetting || !!saved" @change="changeFormat"><el-radio-button value="md">Markdown</el-radio-button><el-radio-button value="docx">Word</el-radio-button><el-radio-button value="xlsx">Excel 表格</el-radio-button></el-radio-group></el-form-item>
      </el-form>
      <el-alert v-if="basesError || (!basesLoading && !bases.length)" :title="basesError || '暂无可用知识库，请联系管理员创建并启用知识库。'" :type="basesError ? 'error' : 'info'" :closable="false"><el-button text @click="loadBases">重新加载</el-button></el-alert>
    </div>
    <div v-if="format === 'md'" class="markdown-editor-grid">
      <section><div class="editor-caption">Markdown 正文</div><el-input v-model="markdown" class="markdown-input" type="textarea" aria-label="Markdown 文档正文" :rows="22" placeholder="# 文档标题&#10;&#10;开始编写你的内容…" :disabled="saving || !!saved" resize="vertical" /></section>
      <section class="authoring-preview"><div class="editor-caption">实时预览</div><MarkdownContent v-if="markdown.trim()" :content="markdown" /><el-empty v-else description="编写内容后，在这里预览排版" :image-size="80" /></section>
    </div>
    <section v-else-if="useOffice" class="word-editor-section" :inert="resetting">
      <OfficeDocument
        v-if="!saved"
        :key="officeGeneration"
        ref="office"
        :draft-format="format"
        :draft-id="officeId || undefined"
        :filename="(title || '未命名') + '.' + format"
        :editing="true"
        :busy="saving"
        @opened="openedDraft"
        @ready="officeReady = $event"
        @changed="officeDirty = true"
        @published="loadPublished"
      />
    </section>
    <section v-else class="word-editor-section">
      <div class="word-save-note">草稿自动保留在当前标签页；点击“保存到知识库”后上传并入库。</div>
      <WordEditor v-if="format === 'docx'" ref="wordEditor" :content="wordContent" :title="title" :disabled="saving || !!saved" :save-document="save" @change="updateWord" />
      <ExcelEditor v-else ref="excelEditor" :workbook="excelWorkbook" :title="title" :disabled="saving || !!saved" @change="updateExcel" />
    </section>
    <div class="authoring-footer"><span v-if="useOffice">{{ saved ? "已保存" : officeDirty ? "草稿尚未保存到知识库" : "新文档" }}</span><span v-else>{{ contentLength.toLocaleString() }} / 200,000 字符 · {{ saved ? '已保存' : '草稿保留在当前标签页' }}</span><el-button type="primary" :icon="Upload" :loading="saving" :disabled="!canSave" @click="save">保存到知识库</el-button></div>
    <el-alert v-if="error" :title="error" type="error" show-icon :closable="false" />
  </el-card>
</template>

<style scoped>
.authoring-card :deep(.el-card__body) { padding: 0; }
.authoring-settings { padding: 24px; border-bottom: 1px solid #edf0f3; }
.authoring-form { display: grid; grid-template-columns: minmax(220px, 1.5fr) minmax(180px, 1fr) auto; gap: 20px; }
.authoring-form .el-form-item { margin-bottom: 0; }
.authoring-form .el-select { width: 100%; }
.authoring-settings .el-alert { margin-top: 16px; }
.markdown-editor-grid { display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); }
.markdown-editor-grid > section { min-width: 0; padding: 20px 24px; }
.markdown-editor-grid > section + section { border-left: 1px solid #edf0f3; }
.editor-caption { color: #8a909b; font-size: 12px; margin-bottom: 16px; }
.markdown-input :deep(textarea) { font-family: ui-monospace, monospace; line-height: 1.8; min-height: 480px; }
.authoring-preview { max-height: 720px; overflow: auto; }
.authoring-actions { display: flex; gap: 8px; flex-wrap: wrap; }
.authoring-actions .el-button { margin-left: 0; }
.word-save-note { padding: 10px 24px; font-size: 12px; color: #777f8b; background: #fafbfc; border-bottom: 1px solid #edf0f3; }
.word-editor-section { min-width: 0; }
.word-editor-section :deep(.office-frame) { height: calc(100dvh - 360px); min-height: 440px; }
.word-editor-section :deep(.office-panel:fullscreen .office-frame) { height: 100dvh; }
.authoring-footer { display: flex; align-items: center; justify-content: space-between; gap: 16px; border-top: 1px solid #edf0f3; padding: 18px 24px; }
.authoring-footer span { font-size: 12px; color: #9097a1; }
@media (max-width: 1100px) { .authoring-form { grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); } .markdown-editor-grid { grid-template-columns: minmax(0, 1fr); } .markdown-editor-grid > section + section { border-left: 0; border-top: 1px solid #edf0f3; } }
@media (max-width: 600px) { .authoring-form { grid-template-columns: minmax(0, 1fr); } .authoring-footer { align-items: stretch; flex-direction: column; } }
</style>
