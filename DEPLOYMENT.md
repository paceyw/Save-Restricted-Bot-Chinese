# 部署指南

本文档介绍如何部署 **Save Restricted Content Bot v3 · 中文优化版**。推荐使用 Docker Compose，开箱即用且包含 MongoDB。

---

## 1. 前置准备

部署前请准备好以下凭证：

### 1.1 Telegram API 凭证

1. 浏览器打开 [my.telegram.org](https://my.telegram.org)，用手机号登录。
2. 进入 **API development tools** → [my.telegram.org/apps](https://my.telegram.org/apps)。
3. 创建应用，记录页面上显示的：
   - `api_id`（数字）
   - `api_hash`（字母数字字符串）

官方说明：<https://core.telegram.org/api/obtaining_api_id>

### 1.2 机器人 Token

1. 在 Telegram 打开有蓝色认证标记的 [@BotFather](https://t.me/botfather)。
2. 发送 `/newbot`，按提示填写名称和 username（须以 `bot` 结尾）。
3. BotFather 返回一串 Token，格式如 `1234567890:AAxxxx...`。

> Token 等同密码，切勿泄露或提交到 Git。若泄露立即在 BotFather 用 `/revoke` 重置。

### 1.3 你的用户 ID（OWNER_ID）

向 [@userinfobot](https://t.me/userinfobot) 发送任意消息，它会返回你的数字用户 ID。多个管理员用空格分隔。

### 1.4 日志群组（可选）

- `LOG_GROUP`：默认投递频道的 Chat ID（通常是 `-100...` 负数）。提取的文件会发到该频道；须把主 Bot 和（如使用）`/setbot` 自定义机器人加入该频道并授予发帖权限。目标为论坛话题时，可在 `/settings` 中填写 `-100频道ID/话题ID`。

获取 Chat ID：把目标群组/频道转发一条消息给 @userinfobot 即可。

---

## 2. 方式一：Docker Compose 部署（推荐）

此方式自带 MongoDB，一条命令启动全部服务。

### 2.1 克隆与配置

```bash
git clone https://github.com/paceyw/Save-Restricted-Bot-Chinese.git
cd Save-Restricted-Bot-Chinese
cp .env.example .env
```

编辑 `.env`，至少填写以下项：

```dotenv
# 必填
API_ID=你的api_id
API_HASH=你的api_hash
BOT_TOKEN=你的BotFather_token
OWNER_ID=你的数字用户ID

# MongoDB（示例：使用本仓库自带的 compose 中的 mongo 服务）
MONGO_DB=mongodb://savebot_app:你的应用密码@mongo:27017/telegram_downloader?authSource=admin
DB_NAME=telegram_downloader

# 加密密钥——务必改成随机值，勿用源码默认值！
MASTER_KEY=用openssl生成的32字节十六进制
IV_KEY=用openssl生成的16字节十六进制

# 可选
LOG_GROUP=-100你的投递频道ID
```

生成加密密钥：

```bash
openssl rand -hex 32   # → 填入 MASTER_KEY
openssl rand -hex 16   # → 填入 IV_KEY
```

### 2.2 启动

```bash
docker compose up -d --build
```

### 2.3 查看状态与日志

```bash
docker compose ps
docker compose logs -f --tail=200 bot
```

启动成功后，日志中应出现 `Pyro App Started...`。在 Telegram 私聊你的机器人发送 `/start`、`/status`、`/myplan` 验证响应。

### 2.4 停止与更新

```bash
# 停止（保留数据）
docker compose stop

# 安全停止并删除容器（保留数据库卷）
docker compose down

# 更新到最新版本
git pull
docker compose up -d --build
```

> ⚠️ **切勿** 使用 `docker compose down -v`，`-v` 会删除 MongoDB 数据卷，清空全部用户数据。

---

## 3. 方式二：VPS 直接部署

适合不用 Docker 的环境。

### 3.1 安装依赖

```bash
sudo apt update
sudo apt install -y ffmpeg git python3-pip python3-venv
```

### 3.2 克隆并安装

```bash
git clone https://github.com/paceyw/Save-Restricted-Bot-Chinese.git
cd Save-Restricted-Bot-Chinese
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

### 3.3 配置环境变量

创建 `.env` 文件（参考 `.env.example`），或直接导出：

```bash
export API_ID=你的api_id
export API_HASH=你的api_hash
export BOT_TOKEN=你的BotFather_token
export OWNER_ID=你的用户ID
export MONGO_DB=mongodb://用户:密码@localhost:27017/telegram_downloader
export MASTER_KEY=$(openssl rand -hex 32)
export IV_KEY=$(openssl rand -hex 16)
```

> VPS 直接部署需要**自行准备 MongoDB**，可安装本地 MongoDB 或使用云数据库（如 MongoDB Atlas）。

### 3.4 后台运行（screen）

```bash
screen -S bot
python3 main.py
# 按 Ctrl+A 然后按 D 脱离
# 重新进入：screen -r bot
# 停止：screen -S bot -X quit
```

---

## 4. 环境变量完整参考

| 变量 | 必填 | 默认值 | 说明 |
|---|---|---|---|
| `API_ID` | ✅ | — | Telegram API ID（my.telegram.org 申请） |
| `API_HASH` | ✅ | — | Telegram API Hash |
| `BOT_TOKEN` | ✅ | — | BotFather 下发的机器人 Token |
| `OWNER_ID` | ✅ | — | 管理员数字用户 ID，多个用空格分隔 |
| `MONGO_DB` | ✅ | — | MongoDB 连接 URI |
| `MASTER_KEY` | ✅ | —（硬必填） | 会话加密密钥，`openssl rand -hex 32`；未设置启动即报错 |
| `IV_KEY` | ✅ | —（硬必填） | 解密密钥，`openssl rand -hex 16`；未设置启动即报错 |
| `DB_NAME` | — | `telegram_downloader` | 数据库名 |
| `STRING` | — | 空 | 高级账号 Pyrogram 会话字符串，启用 4GB 上传 |
| `LOG_GROUP` | — | `0` | 投递/日志频道 Chat ID（`-100...`），提取文件发到该频道，须将机器人加入并授予发帖权限；`0` 不启用 |
| `YT_COOKIES` | — | 空 | YouTube 下载 cookie（Netscape 格式文本） |
| `INSTA_COOKIES` | — | 空 | Instagram 下载 cookie |
| `X_COOKIES` | — | 空 | X/Twitter 登录 cookie（Netscape 格式文本）；公开推文可留空，敏感内容/受保护账号需含 `auth_token` 与 `ct0` |
| `X_MAX_HEIGHT` | — | `1080` | X 视频清晰度上限；`0` = 不限制（4K 可能触发大文件分片） |
| `FREEMIUM_LIMIT` | — | `0` | 免费用户单批链接数上限；`0` = 关闭免费使用（提示联系管理员订阅） |
| `PREMIUM_LIMIT` | — | `500` | 付费用户单批链接数上限 |
| `BATCH_INTERVAL` | — | `10` | `/batch` `/single` 循环的自适应间隔上限（秒） |
| `BATCH_MIN_INTERVAL` | — | `2` | `/batch` `/single` 循环的自适应间隔下限（秒） |
| `PROGRESS_MIN_INTERVAL` | — | `3` | 进度消息编辑节流间隔（秒） |
| `MERGE_INTERVAL` | — | `5` | `/merge` 相邻链接处理间隔（秒） |
| `CHANNEL_INTERVAL` | — | `5` | `/merge` 相邻频道处理间隔（秒） |
| `UPLOAD_INTERVAL` | — | `2` | 每个媒体上传完成后的间隔（秒） |
| `MAX_FLOOD_RETRIES` | — | `3` | Telegram FloodWait 自动重试次数 |
| `MISSAV_MIRRORS` | — | 空（内置列表） | missav 镜像域名，逗号分隔；留空用 missav.ai / .ws / .live / missav123.com |
| `MISSAV_SEGMENT_CONCURRENCY` | — | `8` | missav HLS 分段下载并发数（自动限制在 1–32） |
| `MISSAV_MAX_JOBS` | — | `2` | 全局同时进行的 missav/getav 任务数上限（最小 1） |
| `GETAV_MIRRORS` | — | 空（内置 getav.net） | getav 镜像域名，逗号分隔；分段并发与任务上限复用 `MISSAV_SEGMENT_CONCURRENCY` / `MISSAV_MAX_JOBS` |
| `BURN_CONCURRENCY` | — | `1` | 字幕烧录（ffmpeg 全量重编码）并发数 |
| `FFMPEG_BURN_THREADS` | — | `0` | 烧录编码线程数；`0` = 自动（按 CPU 数，限制在 2–8） |
| `BURN_TIMEOUT_S` | — | `10800` | 单次烧录墙钟超时（秒）；`0` = 不限时，超时自动回退无字幕封装 |
| `DISK_FREE_MIN_GB` | — | `10` | 运行卷剩余空间水位（GB），低于该值拒绝新任务 |
| `ADMIN_CONTACT` | — | 空 | 管理员联系方式；为空时 `/terms` 不显示联系按钮 |
| `PAY_NOTICE` | — | 内置默认文案 | 统一付费提示文案（`/start` `/pay` `/plan` 等入口） |
| `PLAN_D_*` / `PLAN_W_*` / `PLAN_M_*` | — | 见 `config.py` | 日/周/月套餐：`_S` 价格、`_DU` 时长数、`_U` 单位、`_L` 显示标签 |
| `BURN_PRESET`（即将加入） | — | `superfast` | 烧录 x264 preset；MISSAV 方案 §8 定稿（superfast + CRF19 + 源分辨率）即将合入，合入前配置不生效 |
| `BURN_CRF`（即将加入） | — | `19` | 烧录 CRF；同上，§8 定稿即将合入 |

\* `MASTER_KEY`/`IV_KEY` 为硬必填：未设置时启动直接抛 `RuntimeError`，无默认值。生成方式：`openssl rand -hex 32` → `MASTER_KEY`，`openssl rand -hex 16` → `IV_KEY`。

### Cookie 获取方法

下载 YouTube、Instagram、X/Twitter cookie 都可用浏览器扩展（如 Chrome 的 "Get cookies.txt LOCALLY"）导出 Netscape 格式 cookie 文件，再把文件内容粘贴到对应环境变量。X 的登录态至少需要 `auth_token` 与 `ct0` 两项；Cookie 等同账号凭据，不要提交到 Git。

---

## 5. 常见问题

### Q: 机器人启动了但命令无反应？

确认日志中 `Pyro App Started...` 已出现。本 Fork 已修复原版命令失效问题；若仍无反应，检查是否误装了原版代码。

### Q: `/status` 显示"未激活"？

`/status` 的"登录状态"显示用户会话是否已配置。使用 `/login` 登录后会变为活跃。

### Q: 如何修改付费提示文案？

`PAY_NOTICE` 支持环境变量覆盖（`config.py` 读取该变量，见第 4 节表格），不填使用内置默认文案；修改后重启容器生效。

### Q: MongoDB 连接失败？

- Docker Compose 部署：确认 `MONGO_DB` 中的用户名/密码与 `mongo-init` 创建的一致。
- VPS 部署：确认 MongoDB 服务已启动、认证配置正确、`MONGO_DB` URI 格式无误。

### Q: 如何备份数据？

```bash
# Docker 部署备份
docker compose exec -T mongo mongodump --archive --gzip \
  --username <root用户> --password <root密码> --authenticationDatabase admin \
  > backup_$(date +%Y%m%d).archive.gz
```

---

## 6. 部署后验证清单

启动后依次验证：

- [ ] 日志出现 `Pyro App Started...`
- [ ] 私聊机器人 `/start` 有响应（显示付费提示）
- [ ] `/status` 返回状态信息
- [ ] `/myplan` 返回套餐或提示
- [ ] `/help` 显示分页帮助
- [ ] `/settings` 弹出设置按钮面板
- [ ] （管理员）`/add <ID> <时长> <单位>` 可添加会员

## 中文资料与字幕升级

1. 在 Compose 使用的 .env 中配置 README 的可选项。FANZA 与 DeepL 默认关闭，密钥仅写入部署环境。默认转发会把识别出的番号发往外部资料站点。需要关闭时设置 `CATALOG_ENABLED=0`。
2. 应用前运行 `docker compose config --quiet`，再运行 `docker compose up -d --build`。更新会中断内存中的任务，先等待队列清空。
3. 容器内访问 `/healthz` 检查进程，访问 `/readyz` 检查插件启动、Telegram 连接状态及 MongoDB ping。未就绪返回 503。
4. 用自己的测试媒体检查私聊 X 直发、单条及相册说明、手写覆盖和多番号跳过。软字幕需在实际客户端上验证显示、分片和同步，必要时改回 `SUBTITLE_MODE=burn`。

同番号查询共享一个运行中的任务。内存最多缓存 512 项，完整结果保留 1 小时，部分结果或空结果保留 90 秒。MongoDB 复用 av_code 快照。外部来源并行等待最多 3 秒，整次资料查询等待最多 9 秒，超时后保留原转发流程。已启动的同步网络请求可能在后台继续到各自超时。

从仓库根目录运行 `python -m pytest tests -q`。Windows 上运行清理脚本测试需 Git Bash。真实字幕测试需要 FFmpeg 和 FFprobe。查询合并回归可单独运行 `python -m pytest tests/test_catalog.py -k thousand -q`。
