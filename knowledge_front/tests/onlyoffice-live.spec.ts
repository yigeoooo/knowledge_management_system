import { test, expect, type Page } from '@playwright/test'
import { execFileSync } from 'node:child_process'
import { resolve } from 'node:path'

const origin = process.env.KBS_OFFICE_TEST_URL
const username = process.env.KBS_OFFICE_TEST_USER
const password = process.env.KBS_OFFICE_TEST_PASSWORD
const kb = process.env.KBS_OFFICE_TEST_KB
const python = resolve('../knowledge_back/.venv/bin/python')

test.skip(!origin || !username || !password || !kb, 'Requires an isolated test knowledge base with ONLYOFFICE enabled')
test.use({ viewport: { width: 1500, height: 970 } })
test.describe.configure({ timeout: 420000 })

async function ready(page: Page) {
  const iframe = page.locator('.office-panel[aria-busy="false"] iframe')
  await iframe.waitFor({ state: 'visible', timeout: 120000 })
  const frame = iframe.contentFrame()
  await frame.locator('#id_main_view, #ws-canvas-outer').first().waitFor({ state: 'visible' })
  // The editor paints its canvas before it starts receiving keyboard events.
  await page.waitForTimeout(650)
  return frame
}

// Docs 10 loads the dialogs and their base classes in separate requests.
// A warm browser cache can make the dialog code arrive before its base class.
test.describe('spreadsheet startup', () => {
  test.use({ serviceWorkers: 'block' })
  for (const dependency of ['component/BaseView', 'component/Window', 'mods/tooltip']) {
    test(`open the spreadsheet when ${dependency}.js loads late`, async ({ page }) => {
      const login = await page.request.post(origin + '/api/v1/auth/login', { data: { username, password } })
      expect(login.ok()).toBeTruthy()
      let delayed = false
      await page.route(new RegExp(`/onlyoffice/.*/${dependency}[.]js(?:[?]|$)`), async route => {
        delayed = true
        await new Promise(resolve => setTimeout(resolve, 650))
        await route.continue()
      })
      await page.goto(origin + '/create-document')
      const error = page.waitForEvent('pageerror', { timeout: 0 }).then(reason => { throw reason })
      await page.getByText('Excel 表格', { exact: true }).last().click()
      await Promise.race([ready(page), error])
      expect(delayed).toBe(true)
    })
  }
})

test('recover an existing Word draft stored with the Excel selection', async ({ page }) => {
  const login = await page.request.post(origin + '/api/v1/auth/login', { data: { username, password } })
  const identity = (await login.json()).data
  const draft = await page.request.post(origin + '/api/v1/office/drafts', {
    headers: { Authorization: 'Bearer ' + identity.access_token }, data: { format: 'docx' },
  })
  expect(draft.ok()).toBeTruthy()
  const id = (await draft.json()).data.edit_id
  const key = 'kbs-document-draft:' + identity.user.id
  await page.addInitScript(({ key, id }) => {
    if (window !== window.top || sessionStorage.getItem(key)) return
    sessionStorage.setItem(key, JSON.stringify({
      title: '保留草稿', format: 'xlsx', officeId: id, officeDirty: true,
    }))
  }, { key, id })
  await page.goto(origin + '/create-document')
  const selection = page.locator('.authoring-form .el-radio-button.is-active')
  await expect(selection).toHaveText('Word', { timeout: 8000 })
  await expect((await ready(page)).locator('#id_main_view')).toBeVisible()
  const restored = await page.evaluate(key => JSON.parse(sessionStorage.getItem(key)!), key)
  expect(restored).toMatchObject({ format: 'docx', officeId: id, officeDirty: true })
  await page.getByText('Excel 表格', { exact: true }).last().click()
  await page.getByRole('button', { name: '继续编辑', exact: true }).click()
  await expect(selection).toHaveText('Word')
  await page.getByText('Excel 表格', { exact: true }).last().click()
  const next = page.waitForResponse(r => r.url().endsWith('/office/drafts'))
  await page.getByRole('button', { name: '切换格式', exact: true }).click()
  expect((await next).request().postDataJSON()).toEqual({ format: 'xlsx' })
  await expect((await ready(page)).locator('#ws-canvas-outer')).toBeVisible()
  await expect(selection).toHaveText('Excel 表格')
  await expect(page.getByRole('textbox', { name: '文档标题', exact: true })).toHaveValue('保留草稿')
})

for (const format of ['docx', 'xlsx', 'md'] as const) {
  test(`create, edit and download a ${format} file through the live services`, async ({ page }) => {
    page.setDefaultTimeout(25000)
    const api = origin + '/api/v1'
    const login = await page.request.post(api + '/auth/login', { data: { username, password } })
    expect(login.ok()).toBeTruthy()
    const identity = (await login.json()).data
    expect(identity.onlyoffice_enabled).toBe(true)
    const headers = { Authorization: 'Bearer ' + identity.access_token }
    const base = await page.request.get(api + '/knowledge-bases/' + kb, { headers })
    const baseName = (await base.json()).data.name
    const title = 'Office回归-' + format + '-' + Date.now()
    await page.goto(origin + '/create-document')
    await page.getByRole('textbox', { name: '文档标题', exact: true }).fill(title)
    await page.getByRole('combobox', { name: '保存到知识库' }).click()
    await page.getByRole('option', { name: baseName, exact: true }).click()
    const save = page.getByRole('button', { name: '保存到知识库', exact: true })
    const markdown = '# 原文\n\n- [x] 完成\n- [ ] 待办\n\n```python\nprint(1)\n```\n'
    if (format === 'md') {
      await page.getByRole('textbox', { name: 'Markdown 文档正文' }).fill(markdown)
    } else {
      const word = page.getByText('Word', { exact: true }).last()
      const excel = page.getByText('Excel 表格', { exact: true }).last()
      await (format === 'xlsx' ? word : excel).click()
      await ready(page)
      const opened = page.waitForResponse(r => r.url() === api + '/office/drafts')
      await (format === 'xlsx' ? excel : word).click()
      const draft = await opened
      expect(draft.request().postDataJSON()).toEqual({ format })
      expect((await draft.json()).data.config.document).toMatchObject({ fileType: format, title: '未命名.' + format })
      const frame = await ready(page)
      await expect(save).toBeDisabled()
      const canvas = frame.locator(format === 'docx' ? '#id_main_view' : '#ws-canvas-outer')
      await expect(canvas).toBeVisible()
      await canvas.click({ position: format === 'docx' ? { x: 510, y: 130 } : { x: 85, y: 80 }, force: true })
      await page.keyboard.press(format === 'docx' ? 'Control+End' : 'Control+Home')
      await page.keyboard.type('ORIGINAL-OFFICE', { delay: 40 })
      if (format === 'docx') await page.keyboard.press('Enter')
      await expect(save).toBeEnabled({ timeout: 9000 })
    }
    await expect(save).toBeEnabled()
    const creation = page.waitForResponse(response => {
      const path = new URL(response.url()).pathname
      return path.endsWith('/documents/create') || path.includes('/documents/created/')
    }, { timeout: 145000 })
    await save.click({ timeout: 15000 })
    const initial = (await (await creation).json()).data
    expect(initial.document.knowledge_base_id).toBe(kb)
    const endpoint = api + '/documents/' + initial.document.id
    const download = async (versionId: string) => {
      const response = await page.request.get(endpoint + '/download-url?version_id=' + versionId, { headers })
      const url = (await response.json()).data.download_url
      const file = await page.request.get(new URL(url, origin).href)
      expect(file.ok()).toBeTruthy()
      return file.body()
    }
    const original = await download(initial.version.id)
    if (format === 'md') expect(original.toString('utf8')).toBe(markdown)
    await page.goto(origin + '/documents?knowledge_base_id=' + kb)
    const row = page.getByRole('row').filter({ hasText: title }).first()
    const preview = page.locator('iframe[title="Word 快速预览"]')
    const previewRequests: string[] = []
    page.on('request', request => {
      if (new URL(request.url()).pathname.startsWith('/onlyoffice/')) previewRequests.push(request.url())
    })
    const pdf = format === 'docx'
      ? page.waitForResponse(r => r.url() === endpoint + '/office/preview')
      : undefined
    await row.getByRole('button', { name: '预览', exact: true }).click()
    if (pdf) {
      const response = await pdf
      expect(response.ok()).toBeTruthy()
      expect(response.headers()['content-type']).toBe('application/pdf')
      expect((await response.body()).subarray(0, 5).toString()).toBe('%PDF-')
      await expect(preview).toBeVisible()
      expect(previewRequests).toHaveLength(0)
    } else if (format === 'xlsx') await ready(page)
    await page.getByRole('button', { name: '在线编辑', exact: true }).click()
    if (format === 'md') {
      await page.locator('.document-dialog textarea').first().fill(markdown + 'SECOND-EDIT')
    } else {
      const frame = await ready(page)
      await expect(preview).toHaveCount(0)
      if (format === 'docx') {
        await frame.locator('#id_main_view').click({ position: { x: 500, y: 140 }, force: true })
        await page.keyboard.press('Control+End')
      } else {
        await frame.locator('#ws-canvas-outer').click({ position: { x: 85, y: 80 }, force: true })
        await page.keyboard.press('Control+Home')
        await page.keyboard.press('ArrowDown')
      }
      await page.keyboard.type('SECOND-EDIT', { delay: 40 })
      if (format === 'docx') await page.keyboard.press('Enter')
      await expect(page.locator('.office-status').last()).toContainText('修改')
    }
    const updated = page.waitForResponse(response => response.url() === endpoint && response.request().method() === 'GET', { timeout: 145000 })
    await page.getByRole('button', { name: '保存为新版本', exact: true }).click()
    const versions = (await (await updated).json()).data.versions
    expect(versions).toHaveLength(2)
    if (format === 'docx') {
      await expect(preview).toBeVisible({ timeout: 35000 })
      await page.getByRole('button', { name: '完整预览', exact: true }).click()
      await ready(page)
      await expect(preview).toHaveCount(0)
      await page.locator('.el-dialog:has(.document-dialog) .el-dialog__headerbtn').click()
      await page.route(endpoint + '/office/preview', route => route.fulfill({ status: 503 }))
      await row.getByRole('button', { name: '预览', exact: true }).click()
      await ready(page)
      await expect(preview).toHaveCount(0)
    } else if (format === 'xlsx') await ready(page)
    expect((await download(initial.version.id)).equals(original)).toBe(true)
    const result = await download(versions[0].id)
    if (format === 'md') expect(result.toString('utf8')).toBe(markdown + 'SECOND-EDIT')
    else {
      const text = execFileSync(python, ['-c', `
import io, sys
data = io.BytesIO(sys.stdin.buffer.read())
if sys.argv[1] == "docx":
    from docx import Document
    print(" ".join(p.text for p in Document(data).paragraphs))
else:
    from openpyxl import load_workbook
    print(" ".join(str(c.value) for row in load_workbook(data).active for c in row))
`, format], { input: result, encoding: 'utf8' })
      expect(text).toContain('ORIGINAL-OFFICE')
      expect(text).toContain('SECOND-EDIT')
    }
  })
}
