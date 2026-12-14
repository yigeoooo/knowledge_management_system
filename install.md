# 安装、初始化与基础配置

本文介绍本地初始化和 ONLYOFFICE 服务器部署。数据库和 MinIO 使用 Docker 单容器。文档编辑服务在本地使用 Podman，在 Linux 服务器使用 Docker Compose。已有环境可直接查看 [第 4.1 节](#41-部署-onlyoffice-docs)。

首次部署使用仓库中的模板、初始化脚本和部署文件。每个环境在自己的机器上生成 `knowledge_back/.env.local`。Git 忽略该文件和 `.runtime/`，其中可能包含密钥、存储数据或本机状态。请勿提交真实密码、API Key 和 MinIO 许可证。

## 0. 准备环境

需要 Docker、Node.js 22 LTS（或 20.19+）、Python 3.11+、Bash 和 uv：

```bash
docker --version
node --version
npm --version
python3 --version
uv --version
```

如果没有 uv，执行：

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
export PATH="$HOME/.local/bin:$PATH"
uv --version
```

进入仓库根目录：

```bash
cd /path/to/knowledge_management_system
export KBS_ROOT="$PWD"
test -f "$KBS_ROOT/init.sql"
```

将 /path/to/knowledge_management_system 替换成实际路径。下面所有命令都从该根目录执行。

## 1. 写入后端配置

新克隆的仓库从根目录进入 `knowledge_back`，按部署方式选择一条初始化命令。脚本使用 [本地模板](knowledge_back/.env.example) 或 [服务器模板](knowledge_back/.env.server.example)，首次运行会通过 uv 安装锁定的后端依赖。

**本机 Linux 与 Podman**

```bash
cd "$KBS_ROOT/knowledge_back"
uv run --locked python scripts/init_env.py local
```

**Linux 服务器与 Docker Compose**

```bash
cd "$KBS_ROOT/knowledge_back"
uv run --locked python scripts/init_env.py server
```

[初始化脚本](knowledge_back/scripts/init_env.py) 创建权限为 `600` 的 `.env.local`，分别为应用登录和 Docs 生成独立的 32 字节随机密钥。Docs 默认关闭，服务就绪后按 [第 4.1 节](#41-部署-onlyoffice-docs) 开启。已有 `.env.local` 时只补齐缺失或为空的 `ONLYOFFICE_*` 参数，不会切换部署方式、替换已有密钥或覆盖数据库配置。

**启动前请编辑 `knowledge_back/.env.local`**，替换所用服务的 `change-me`、`replace-me` 和 `replace-with-secret` 占位值。下文用 Bash 加载自己维护的配置，含空格或特殊字符的值请用单引号包裹。

- 设置 `POSTGRES_PASSWORD`、`MINIO_ACCESS_KEY` 和 `MINIO_SECRET_KEY`。已有服务请填入实际连接地址和凭据。服务器模板中的 `postgres` 和 `minio` 是服务名。后端直接运行在宿主机且使用下文的本机端口时，请改用 `POSTGRES_HOST=127.0.0.1` 和 `MINIO_ENDPOINT=127.0.0.1:9000`。
- 完整使用文档问答还需填写 `DEEPSEEK_API_KEY` 和 `DASHSCOPE_API_KEY`。使用其他百炼网关时调整 `DASHSCOPE_BASE_URL` 和模型。远程部署时 `MINIO_PUBLIC_ENDPOINT` 需使用 DashScope 可访问的地址。
- 已有数据库和对象存储的项目请保留原有数据，先确认连接正常，跳到 [第 4 节](#4-安装前后端依赖)。新库使用第 2 节的 `init.sql`，不要重复导入到业务库。

启动新容器前检查数据库和 MinIO 的必填凭据。若手动复制过服务器模板，还需为留空的 `JWT_SECRET_KEY` 配置至少 32 个字符的独立随机值。

```bash
cd "$KBS_ROOT/knowledge_back"
uv run --locked python - <<'PY'
from dotenv import dotenv_values

env = dotenv_values(".env.local")
for name in ("POSTGRES_PASSWORD", "MINIO_ACCESS_KEY", "MINIO_SECRET_KEY"):
    if env.get(name) in (None, "", "change-me", "replace-with-secret", "replace-me"):
        raise SystemExit(f"请先在 .env.local 配置 {name}")
if env.get("APP_ENV") == "server" and len(env.get("JWT_SECRET_KEY") or "") < 32:
    raise SystemExit("请先在 .env.local 配置 JWT_SECRET_KEY")
PY
```

## 2. 安装 PostgreSQL 16 和 pgvector

加载配置并启动 PostgreSQL。pgvector/pgvector:pg16 已经包含 pgvector 扩展。

```bash
. "$KBS_ROOT/knowledge_back/.env.local"

docker pull pgvector/pgvector:pg16
docker volume create kbs_postgres_data

if docker container inspect kbs-postgres >/dev/null 2>&1; then
  docker start kbs-postgres
else
  docker run -d \
    --name kbs-postgres \
    --restart unless-stopped \
    -e POSTGRES_DB="$POSTGRES_DB" \
    -e POSTGRES_USER="$POSTGRES_USER" \
    -e POSTGRES_PASSWORD="$POSTGRES_PASSWORD" \
    -p "$POSTGRES_PORT:5432" \
    -v kbs_postgres_data:/var/lib/postgresql/data \
    pgvector/pgvector:pg16
fi
```

旧容器可能仍将 `knowledge_back/docker/postgres/init` 挂载到
`/docker-entrypoint-initdb.d`。仓库保留该兼容目录；若启动提示该目录不存在，
先恢复它（`mkdir -p "$KBS_ROOT/knowledge_back/docker/postgres/init"`），再启动容器。
该修复不需要重建容器、删除数据卷或重新导入 `init.sql`。启动失败时应先处理错误，
不要直接进入下面的等待循环。

等待数据库就绪：

```bash
. "$KBS_ROOT/knowledge_back/.env.local"

until docker exec kbs-postgres pg_isready -U "$POSTGRES_USER" -d "$POSTGRES_DB" >/dev/null 2>&1; do
  sleep 2
done
```

在空数据库中导入根目录的 init.sql。脚本会创建 vector、pgcrypto、业务表、权限、默认知识库和 Root 管理员。

```bash
. "$KBS_ROOT/knowledge_back/.env.local"

SCHEMA_STATE="$(docker exec kbs-postgres psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -tAc \
  "SELECT to_regclass('public.alembic_version')" | tr -d '[:space:]')"

if [ "$SCHEMA_STATE" = "alembic_version" ]; then
  echo "数据库已经初始化，跳过 init.sql"
else
  docker exec -i kbs-postgres psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" \
    -v ON_ERROR_STOP=1 < "$KBS_ROOT/init.sql"
fi
```

验证扩展：

```bash
. "$KBS_ROOT/knowledge_back/.env.local"

docker exec kbs-postgres psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" \
  -c "SELECT extname FROM pg_extension WHERE extname IN ('vector', 'pgcrypto') ORDER BY extname;"
```

init.sql 只用于空数据库。已有业务数据库不要重复导入，也不要删除 kbs_postgres_data 数据卷来重试。

## 3. 安装并配置 MinIO AIStor

有效 AIStor 许可证必须提前保存到 knowledge_back/docs/minio.license。该文件已被 Git 忽略。如果许可证放在其他位置，将下面 MINIO_LICENSE 改成实际绝对路径。

```bash
. "$KBS_ROOT/knowledge_back/.env.local"

MINIO_LICENSE="$KBS_ROOT/knowledge_back/docs/minio.license"
test -s "$MINIO_LICENSE" || {
  echo "缺少 MinIO 许可证：请将有效许可证保存到 $MINIO_LICENSE"
  exit 1
}

docker pull quay.io/minio/aistor/minio:latest
mkdir -p "$KBS_ROOT/.runtime/minio-data"

if docker container inspect kbs-minio >/dev/null 2>&1; then
  docker start kbs-minio >/dev/null 2>&1 || true
else
  docker run -dt \
    --name kbs-minio \
    --restart unless-stopped \
    -e MINIO_ROOT_USER="$MINIO_ACCESS_KEY" \
    -e MINIO_ROOT_PASSWORD="$MINIO_SECRET_KEY" \
    -p 9000:9000 \
    -p 9001:9001 \
    -v "$MINIO_LICENSE:/minio.license:ro" \
    -v "$KBS_ROOT/.runtime/minio-data:/mnt/data" \
    quay.io/minio/aistor/minio:latest \
    server /mnt/data \
    --license /minio.license \
    --console-address ":9001"
fi
```

等待 MinIO API 就绪：

```bash
. "$KBS_ROOT/knowledge_back/.env.local"

until curl -fsS http://127.0.0.1:9000/minio/health/live >/dev/null; do
  sleep 2
done
docker logs --tail 40 kbs-minio
```

访问地址：

| 地址 | 用途 |
| --- | --- |
| http://127.0.0.1:9000 | S3 API，后端使用 |
| http://127.0.0.1:9001 | AIStor Console，浏览器管理 |

登录用户名和密码分别是 `.env.local` 中的 `MINIO_ACCESS_KEY` 和 `MINIO_SECRET_KEY`。后端会在创建知识库或上传文档时自动创建对应 Bucket，MINIO_BUCKET=knowledge-documents 用于历史对象兼容。

### MinIO 许可证管理

容器启动参数 --license /minio.license 会加载许可证。可以使用临时 MinIO Client 容器查看状态，Linux 主机执行：

```bash
. "$KBS_ROOT/knowledge_back/.env.local"

mc_kbs() {
  docker run --rm --network host minio/mc:latest "$@"
}

mc_kbs alias set kbs http://127.0.0.1:9000 "$MINIO_ACCESS_KEY" "$MINIO_SECRET_KEY"
mc_kbs mb --ignore-existing kbs/knowledge-documents
mc_kbs license info kbs
```

许可证注册、续期和恢复按官方文档执行：

```bash
mc_kbs() {
  docker run --rm --network host minio/mc:latest "$@"
}

mc_kbs license register kbs
mc_kbs license update kbs
mc_kbs admin config set kbs subnet "license=<LICENSE_TOKEN>"
mc_kbs license info kbs
```

将 <LICENSE_TOKEN> 换成实际 Token，不能把 Token 或许可证文件写入仓库。详见 [MinIO AIStor 许可证文档](https://docs.min.io/aistor/operations/licenses/)。

## 4. 安装前后端依赖

```bash
cd "$KBS_ROOT/knowledge_back"
uv sync --locked

cd "$KBS_ROOT/knowledge_front"
npm ci
```

## 4.1 部署 ONLYOFFICE Docs

Word、Excel 和 PDF 使用自托管 Docs，Markdown 和 TXT 沿用源码编辑器。浏览器通过知识库网站的 `/onlyoffice/` 访问编辑器，后端从 MinIO 提供签名取源，收到有效的保存回调才会发布新版本。未部署 Docs 时保持 `ONLYOFFICE_ENABLED=false`。

### 首次从 GitHub 克隆

按 [第 1 节](#1-写入后端配置) 生成本机配置，完成数据库、MinIO 和项目依赖安装。若已有基础环境，可直接在 `knowledge_back` 执行 `uv run --locked python scripts/init_env.py server`，本机 Podman 将 `server` 改为 `local`。请在新终端中启动服务，避免之前导出的同名变量覆盖文件。

- 服务器使用仓库内的 [Compose 文件](knowledge_back/docker/onlyoffice/compose.yaml) 和 [Nginx 片段](knowledge_back/docker/onlyoffice/nginx.conf)。本地开发使用下文的 Podman 命令和 Vite 代理。
- Docs 镜像由容器工具按模板中的摘要拉取，字体由宿主机提供。首次部署无需创建 `.runtime/onlyoffice.env`，也无需获取任何其他机器的密钥。
- Debian 或 Ubuntu 可使用 `sudo apt-get install fonts-noto-cjk` 安装中文字体。使用其他字体目录时，更新 `ONLYOFFICE_FONT_DIR` 并确认容器可读取字体文件。

### 配置和数据库

核对后端 `knowledge_back/.env.local` 中的六个参数。不要把密钥放入前端。

| 变量 | 本机 Linux Podman | Linux 服务器 Docker Compose |
| --- | --- | --- |
| `ONLYOFFICE_ENABLED` | 启用后为 `true` | 启用后为 `true` |
| `ONLYOFFICE_INTERNAL_URL` | `http://127.0.0.1:8088` | `http://172.30.33.2` |
| `ONLYOFFICE_API_URL` | `http://10.0.2.2:5000` | `http://172.30.33.1:5173` |
| `ONLYOFFICE_JWT_SECRET` | 独立随机密钥 | 服务器单独生成，后端和本机 Docs 共用 |
| `ONLYOFFICE_IMAGE` | 使用模板锁定的官方镜像 | 同版本镜像或已核验的本地镜像 |
| `ONLYOFFICE_FONT_DIR` | 中文字体目录的绝对路径 | 同左，容器按只读挂载 |

`ONLYOFFICE_INTERNAL_URL` 是后端访问 Docs 的地址。`ONLYOFFICE_API_URL` 是容器回访应用的根地址，不带 `/api/v1`。容器内的 `127.0.0.1` 指向容器自身。镜像默认锁定为 Docs 10.0.0.1（linux/amd64），部署前核对系统架构、发行许可和并发限制。

**旧环境升级**时先备份配置。仅早期部署可能存在 `knowledge_back/.runtime/onlyoffice.env`。初始化脚本会优先保留 `.env.local` 的非空配置，再从旧文件补齐缺失项，包括原 Docs 密钥。如果两处已有不同的值，应核对当前容器实际使用的配置后再重启。使用进程环境注入密钥的部署请继续沿用原密钥。初始化命令不会更改已运行的容器。

```bash
cd "$KBS_ROOT/knowledge_back"
uv run flask --app app db current
uv run flask --app app db heads
```

新库的 `init.sql` 已包含 `document_office_edits` 表。已有库先备份并核对待执行迁移，再运行 `uv run flask --app app db upgrade`。迁移 `c05d1e634f29` 在 `b94c0d523e18` 上新增编辑会话表。升级后再次执行 `db current` 核对，保留原库和 MinIO 数据。

### 本地开发

本节和服务器部署二选一。Linux rootless Podman 使用 `slirp4netns` 访问宿主机回环地址。以下命令适用于首次创建，只把 Docs 需要的独立密钥传入容器。已有同名容器时先检查 `podman ps -a`。

```bash
cd "$KBS_ROOT/knowledge_back"
uv run --env-file .env.local bash -eu -c '
  test -d "$ONLYOFFICE_FONT_DIR"
  export JWT_SECRET="${ONLYOFFICE_JWT_SECRET:?missing Docs secret}"
  podman run -d --name kbs-onlyoffice --restart=unless-stopped \
    --network slirp4netns:allow_host_loopback=true --memory 2200m --cpus=2 --shm-size=256m \
    --env JWT_SECRET --env JWT_ENABLED=true --env JWT_HEADER=Authorization \
    --env ALLOW_PRIVATE_IP_ADDRESS=true --env ALLOW_META_IP_ADDRESS=false --env GENERATE_FONTS=true \
    -v "$ONLYOFFICE_FONT_DIR:/var/www/onlyoffice/Data/custom-fonts/noto:ro" \
    -p 127.0.0.1:8088:80 "$ONLYOFFICE_IMAGE"
'
curl -fsS --retry 60 --retry-delay 3 --retry-connrefused http://127.0.0.1:8088/healthcheck
```

看到 `true` 后在 `.env.local` 中设置 `ONLYOFFICE_ENABLED=true`，按第 5 节启动或重启前后端。Vite 默认把 `/onlyoffice/` 和 WebSocket 代理到本机 8088，把 `/api` 代理到 5000。

### 服务器部署

Linux 服务器需要支持 `up --wait --wait-timeout` 的 Docker Compose v2 或更新版本及 Nginx。内网 `172.30.33.0/28` 不能与现有网络重叠。改动网段、站点端口或 API 端口时同步更新环境变量、Compose 和 Nginx。站点应能通过网关 `172.30.33.1:5173` 接收 Docs 回调。Docs 不向公网映射端口。

```bash
cd "$KBS_ROOT/knowledge_back"
uv run --env-file .env.local bash -eu -c 'test -d "$ONLYOFFICE_FONT_DIR"'
docker compose --env-file .env.local -f docker/onlyoffice/compose.yaml config --quiet
docker compose --env-file .env.local -f docker/onlyoffice/compose.yaml up -d --wait --wait-timeout 300
curl -fsS http://172.30.33.2/healthcheck
docker exec kbs-onlyoffice grep -o 'Noto Sans CJK SC' /var/www/onlyoffice/documentserver/sdkjs/common/AllFonts.js
sudo install -D -m 0644 docker/onlyoffice/nginx.conf /etc/nginx/snippets/knowledge-onlyoffice.conf
```

首次启动需要生成字体索引。将以下配置合并到知识库站点现有的 Nginx `server` 中。保留原有 SPA、`/api` 代理和上传大小限制，避免重复定义已有指令。片段已配置 WebSocket、虚拟路径及回调来源限制。普通 API 的 `proxy_read_timeout` 建议至少 210 秒，以覆盖文档转换和机器人同步请求。

```nginx
include /etc/nginx/snippets/knowledge-onlyoffice.conf;
gzip on;
gzip_types application/javascript application/json application/wasm text/css text/plain image/svg+xml;
```

设置 `ONLYOFFICE_ENABLED=true` 后重启后端及独立 Worker。文档转换需要后端并行处理取源和回调，生产进程可使用 `uv run gunicorn --bind 127.0.0.1:5000 --workers 1 --threads 6 --timeout 240 'app:create_app()'`。已由进程管理器托管时直接重启对应服务。构建前端后，将 `dist/` 的内容发布到站点根目录。建议公网使用 HTTPS，启用 `APP_ENV=server` 时登录 Cookie 需要 HTTPS。

```bash
cd "$KBS_ROOT/knowledge_front"
npm run build
sudo nginx -t && sudo systemctl reload nginx
docker exec kbs-onlyoffice curl -fsS http://172.30.33.1:5173/api/v1/health
```

### 验收与回滚

本机和服务器都可以在站点宿主机验证以下两个入口。站点端口不同请相应调整。

```bash
curl -fsS http://127.0.0.1:5173/api/v1/health
curl -fsS -o /dev/null -w 'Docs API HTTP %{http_code}\n' http://127.0.0.1:5173/onlyoffice/web-apps/apps/api/documents/api.js
```

确认数据库状态为 `ok`、Docs API 返回 200。Word 默认先显示由 Docs 生成的只读 PDF，点击“完整预览”或“在线编辑”才加载完整编辑器。编辑器首次下载脚本和中文字体需要时间，加载中可继续查看只读内容。使用测试知识库完成上传、预览、在线编辑、保存为新版本、重新打开和原件下载。打开大幅变慢时，在浏览器网络面板分别检查 `/office` 授权、`/onlyoffice/` 下的 `sdkjs`、`fonts` 和 WebSocket。带版本号的脚本和字体可以长期缓存。取源、回调、签名链接和文档内容不要配置公共缓存。

回滚前先完成正在进行的保存。将 `ONLYOFFICE_ENABLED=false` 并重启后端，刷新页面即可恢复原有入口。保留数据库表和已发布的文件版本。更多测试、草稿和权限说明见 [文档编辑服务部署与验证](knowledge_back/docs/onlyoffice.md)。

## 5. 启动服务

后端和前端各使用一个终端。

后端：

```bash
cd "$KBS_ROOT/knowledge_back"
uv run flask --app app run --host 127.0.0.1 --port 5000
```

前端：

```bash
cd "$KBS_ROOT/knowledge_front"
npm run dev -- --host 0.0.0.0
```

检查后端：

```bash
curl -fsS http://127.0.0.1:5000/api/v1/health
```

浏览器访问 http://127.0.0.1:5173/。Root 初始登录账号和密码由 init.sql 创建，登录后请立即修改初始密码。

### 已有安装升级到多轮会话

已有数据库使用迁移升级，不要重新执行 `init.sql` 或清空数据：

```bash
cd "$KBS_ROOT/knowledge_back"
uv sync --locked
uv run flask --app app db upgrade
```

升级后重启后端；前端重新安装锁定依赖并构建。迁移会将可确认归属的旧问答保留为单轮会话。历史机器人会话关闭，存量机器人需要在机器人管理中选择知识库后才可发起新问答。本次开发环境的旧问答清理及 `yibin` 绑定已单独完成，不包含在通用迁移中。

迁移 `9b4f62a710cd` 新增“机器人问答”菜单（`/robot-qa`），默认授权超级管理员，普通用户不可见。已有安装执行上述 `db upgrade` 即可注册页面；升级后刷新页面或重新登录，重新获取菜单权限。此页面沿用知识问答布局，可选择机器人、查看绑定知识库、开启或继续对话、重试和软删除历史；测试记录保存到对应机器人的问答日志中。机器人答案使用简洁纯文本提示词。

本地默认 `QA_WORKER_AUTOSTART=true`，提交问题或查看历史后启动后台消费。网页问题入库后立即返回，页面轮询最终答案。机器人首问、追问和重试均在原 HTTP 请求内等待最终结果，默认最长 180 秒（`ROBOT_ANSWER_WAIT_SECONDS`）；客户端读取超时及反向代理、应用服务超时应覆盖该等待时长，建议至少 210 秒。机器人任务会主动提交给执行器，不依赖 `QA_WORKER_AUTOSTART` 开关。生产部署建议设为 `false`，并由进程管理器独立运行：

```bash
cd "$KBS_ROOT/knowledge_back"
uv run flask --app app qa-worker
```

可同时运行多个 Worker，数据库行锁和租约防止重复写回答案；进程中断后，过期任务可重新领取。默认租约 300 秒、每 20 秒续租，最多自动尝试 3 次；最后一轮失败可在页面手动重试。`qa-worker --once` 最多处理一个任务，适合检查配置。

`LANGCHAIN_CHAT_ENABLED=true` 使用 LangChain 的 DeepSeek 适配器，LangGraph 执行固定问答流程；设为 `false` 仅切换回原 HTTP 模型适配器，仍使用会话流程。`QA_RECENT_TURNS` 默认 6（范围1–20），`QA_HISTORY_BUDGET` 默认 9000（范围1000–32000），为摘要和近期历史 JSON 的 UTF-8 字节预算，不是 token 数。长历史每轮最多更新一次摘要；截短信息保存在上下文诊断中，问答页面不展示内部摘要提示。网页会话超过200轮时建议开启新对话，仍可继续当前会话。

进程环境变量优先于 `knowledge_back/.env.local`。后端还会读取旧版 `.runtime/onlyoffice.env` 中未配置的值，最后使用代码默认值。`.env.example` 和 `.env.server.example` 只提供配置模板，不参与运行时加载；修改模板不会改变当前运行配置。修改 `.env.local` 后需重启后端及独立 worker；若进程环境中已有同名变量，需同时调整其来源。

机器人同步请求格式、等待超时及错误码见 [机器人会话接入](knowledge_back/docs/robot-conversation-api.md)。

## 6. 常用命令

```bash
docker ps --filter name=kbs-postgres --filter name=kbs-minio
docker logs --tail 100 kbs-postgres
docker logs --tail 100 kbs-minio
docker stop kbs-postgres kbs-minio
docker start kbs-postgres kbs-minio
```

删除 kbs_postgres_data 或 .runtime/minio-data 会清除对应数据，确认不再需要数据后再删除。

迁移 `b84d01e7f230` 新增 RAG 执行追踪和索引配置元数据。已有环境也需执行 `db upgrade` 并重启后端和独立 Worker。新增配置与问答日志流程详情见 [RAG 架构与运行](knowledge_back/docs/rag-architecture.md)。

### 提示词与评测升级

根目录 `init.sql` 已包含提示词和评测表（版本 `c92ea640d815`）。旧部署执行 `cd knowledge_back` 后运行 `uv run flask --app app db upgrade`，然后重启后端与 Worker。生产环境运行 `uv run flask --app app evaluation-worker` 常驻进程，可设置 `EVALUATION_WORKER_AUTOSTART=false` 关闭 Web 进程内调度。使用方法见 [提示词与质量评测](knowledge_back/docs/prompt-evaluation-guide.md)。
