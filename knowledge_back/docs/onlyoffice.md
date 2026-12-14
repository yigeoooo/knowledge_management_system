# 文档编辑服务部署与验证

## 支持范围

| 文件 | 打开方式 | 入库结果 |
| --- | --- | --- |
| DOCX、XLSX | ONLYOFFICE 预览、编辑和新建 | 保存完整二进制文件 |
| DOC、XLS | 原格式预览，编辑前由 Docs 转换 | 新版本为 DOCX、XLSX，保留原始版本 |
| PDF | ONLYOFFICE 预览、编辑和批注 | 新版本仍为 PDF |
| MD、Markdown、TXT | 源码编辑和实时预览 | UTF-8 文本 |

打开 DOC 或 DOCX 时，后端授权后让 Docs 将所选版本临时转成 PDF。浏览器直接显示只读内容，不用等完整编辑器和字体下载。预览不写入知识库，不发布版本，不触发索引。选择“完整预览”可查看编辑器原生视图。浏览器不支持内嵌 PDF 或转换失败时自动使用完整预览。点击“在线编辑”后可以继续阅读，编辑器就绪后才能修改和保存。

在文档管理中选择“保存为新版本”，或在创建页选择“保存到知识库”。Docs 工具栏的同步状态只代表编辑器与文档服务之间的数据传输。每次打开已有文件都使用独立的缓存键。只有当前最新版本可编辑，确认保存时会重新检查权限和版本，成功后沿用 MinIO、审计和异步索引流程。旧版本始终保留，索引成功后再切换问答使用的版本。

新建草稿通过当前浏览器标签页的会话编号恢复。编辑器正常关闭后的已同步内容暂存在默认私有 MinIO 桶的 `office-drafts/` 前缀，保存或取消时清理。超过登录有效期加一天的会话在后续打开编辑器时分批清理。浏览器崩溃或网络断开可能导致未同步内容丢失。新建页仍使用 `/create-document` 权限，已有文档使用 `/documents` 权限。升级前的本地编辑器草稿仍可在原编辑器中继续保存。

所用 Docs 版本将 Markdown 原样转换为 Markdown 时会删除任务列表的勾选状态，经过 DOCX 转回还可能更改标题和代码围栏。因此保留 Markdown 源码编辑。密码保护、数字签名、特殊字体和复杂版式请先用样本核对。修改带数字签名的文件可能导致签名失效。PDF 批注可见性与问答索引能否提取批注是两件事，索引仍由现有 PDF 解析器处理。

## 服务与网络

Vue 使用官方 `@onlyoffice/document-editor-vue` 组件加载同源的 `/onlyoffice/`。Docs 负责实际的渲染、转换、编辑与文件生成，Flask 负责授权、保存和版本管理。前端仅获取签名配置，不接收签名密钥。

升级 Docs 时，请复测 `OfficeDocument.vue` 中的两处版本相关逻辑。Docs 10 在部分脚本命中缓存时可能先初始化输入框、颜色对话框或工具提示，组件通过 RequireJS 指定这些模块的加载顺序。Excel 在用户未按回车时通过 `asc_closeCellEditor` 提交活动单元格。两处处理均依赖同源部署。真实浏览器测试会分别延迟三个基础脚本，并验证直接保存单元格及新版本预览。

以下命令在 `knowledge_back` 目录执行。首次部署在 Linux 服务器运行 `uv run --locked python scripts/init_env.py server`，在本地 Podman 环境运行 `uv run --locked python scripts/init_env.py local`。脚本从仓库中的模板创建私有 `.env.local`，自动生成独立密钥，不需要其他机器的 `.runtime`。已有安装先备份并沿用原 Docs 密钥。按 [安装说明第 4.1 节](../../install.md#41-部署-onlyoffice-docs) 核对地址，启动容器并配置代理。

| 配置 | 用途 |
| --- | --- |
| `ONLYOFFICE_ENABLED` | 默认关闭。应用进程环境和 `.env.local` 优先于 `.runtime/onlyoffice.env` |
| `ONLYOFFICE_INTERNAL_URL` | 后端访问 Docs 的地址。只从配置的内部服务读取已签名的缓存文件 |
| `ONLYOFFICE_API_URL` | Docs 容器能访问的应用根地址，无 `/api/v1` 后缀 |
| `ONLYOFFICE_JWT_SECRET` | 与 Docs 共用的独立随机密钥，至少 32 字符，禁止复用应用 JWT 密钥 |
| `ONLYOFFICE_IMAGE` | 可选。默认锁定官方 linux/amd64 镜像摘要，版本 10.0.0.1 |
| `ONLYOFFICE_FONT_DIR` | 可选。宿主机上的中文字体目录，默认使用 Noto CJK |

### Linux 服务器

1. 确认 `172.30.33.0/28` 没有与宿主机现有路由冲突，确保目标站点监听 5173。调整地址时同步修改 Compose、Nginx 和环境文件。部署自托管版本前应核对发行许可及并发限制。
2. 将有使用权的中文字体放在配置的字体目录下。当前版本从 `/var/www/onlyoffice/Data/custom-fonts` 生成字体列表。容器健康后仍可能需要数分钟完成字体和静态资源构建。
3. 启动服务并验证健康状态。容器只使用内部网络，不映射公网端口。

```bash
docker compose --env-file .env.local -f docker/onlyoffice/compose.yaml up -d --wait --wait-timeout 300
curl -fsS http://172.30.33.2/healthcheck
docker exec kbs-onlyoffice grep -o 'Noto Sans CJK SC' /var/www/onlyoffice/documentserver/sdkjs/common/AllFonts.js
```

4. 在现有知识库网站的 Nginx `server` 内包含 `docker/onlyoffice/nginx.conf`，将该文件复制到 Nginx 可读取的受控目录。保留 `/api` 和 SPA 路由，将普通 API 代理读取超时配置为至少 210 秒。建议使用 HTTPS，并为 JS、CSS 和 WASM 开启 gzip。保留虚拟路径的转发头和 WebSocket 升级头。取源和回调只允许容器地址访问，关闭含签名链接的访问日志。使用 `nginx -t` 校验后再加载配置。
5. 备份原程序、静态资源和站点配置，执行 `flask --app app db current`。本次升级从 `b94c0d523e18` 到 `c05d1e634f29`，仅新增 `document_office_edits` 表。已在前一版本的环境执行 `flask --app app db upgrade c05d1e634f29`。更早的数据库先核对中间迁移，已有业务库不可重复导入 `init.sql`。
6. 在 `.env.local` 设置 `ONLYOFFICE_ENABLED=true` 后重启后端。旧格式转换和保存回调需要并行 HTTP 请求，可使用 `gunicorn --workers 1 --threads 6 --timeout 240 --bind 127.0.0.1:5000 'app:create_app()'`。在 `knowledge_front` 中执行 `npm ci` 和 `npm run build`，将本次 `dist` 发布到站点根目录。

### 本机开发

本机 Vite 将 `/onlyoffice/` 和 WebSocket 代理到 `127.0.0.1:8088`。开发模板采用 Linux rootless Podman，容器从 `10.0.2.2:5000` 访问 Flask。按 [本地开发](../../install.md#本地开发) 的命令启动，只向容器传入专用密钥和 Docs 运行参数。不要把整个 `.env.local` 注入容器。

## 验证与回滚

- 使用 `python -m pytest tests/test_onlyoffice.py` 验证签名、权限、旧格式、重试、撤销、草稿和并发。设置 `KBS_POSTGRES_TESTS=1` 后可运行 `tests/test_init_postgres.py` 在临时 schema 验证建表和升级。
- 在 `knowledge_front` 目录设置 `KBS_OFFICE_TEST_URL`、`KBS_OFFICE_TEST_USER`、`KBS_OFFICE_TEST_PASSWORD` 和 `KBS_OFFICE_TEST_KB`（专用隔离站点的根地址、用户名、密码和知识库 UUID）。运行 `npx playwright test tests/onlyoffice-live.spec.ts --workers=1`。该测试会创建真实文档，需使用可丢弃的测试库和具备两个页面权限的账号。未设置环境变量时测试会跳过。
- 在隔离知识库中上传带图片、批注和表格的 DOCX，含公式、图表和冻结窗格的 XLSX，以及有中文正文的 PDF。分别修改并下载两个版本，比较原件哈希，回读新内容，确认只产生一个索引任务。Excel 输入完成后按回车，PDF 的文本框需要双击进入文字编辑，完成后点击页面空白处。
- 编辑冲突时保留当前页面，可从 Docs 文件菜单下载本地副本，再打开最新版本。若服务故障，先确认 `/healthcheck`、WebSocket、两个内部地址的连通性和双方密钥是否一致。避免把签名链接、登录信息和回调正文写入日志。
- 回滚前让用户完成保存，保留现有版本和新增表。设置 `ONLYOFFICE_ENABLED=false` 并重启后端，可恢复原有编辑入口。必要时一并恢复原程序、Nginx 和静态目录。关闭服务不会删除 MinIO 中已发布的版本。
