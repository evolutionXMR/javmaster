# JavMaster / JAV 管理助手

[中文](#中文) | [English](#english)

---

<a id="中文"></a>

## 中文

JavMaster 是一个自托管的 FastAPI + Discord.py JAV 管理面板，用来管理番号关注列表、女优 / 演员新作检查、Sukebei 资源搜索、下载器任务，以及下载完成后的影片刮削整理。它可以只作为 Web GUI 运行，也可以在同一个容器里同时运行 Discord Bot。

> **法律 / 成人内容提示：** 本项目不包含、不托管、也不分发任何媒体文件。请仅用于合法的个人自动化，并遵守你所在地区适用的法律、版权规则和平台政策。

### 功能特性

- `METADATA_SOURCE_ORDER` 第一项为 `javlibrary` 时显示「最想要」和「高评价」两个榜单，各自按原站顺序显示前 20 条。打开时同步，缓存 1 小时，也可手动刷新；不会自动关注或下载。榜单卡片显示番号列表、Jellyfin 入库及下载器状态；尚未关注、入库或下载的作品可以一键加入番号列表。

- 带登录的 Web GUI：番号关注、女优 / 演员关注、下载任务、完成任务、系统设置。
- 可选 Discord Bot：支持关注、搜索、下载、任务查看和清理等工作流。
- 多下载器支持：Gopeed、qBittorrent、Aria2，可在设置页面切换和测试连接。
- Sukebei 资源搜索与定时检查：可配置番号资源搜索和女优 / 演员新作检查计划。
- JavBus 元数据与预览图代理：尽量减少浏览器热链 / 防盗链导致的图片加载失败。
- 下载完成列表支持一键刮削：识别完成任务中的视频文件，抓取元数据，生成 NFO 与图片，并移动到整理目录。
- 刮削成功后可选自动从下载完成列表删除任务记录；删除任务记录时不会删除已整理好的影片文件。
- 下载后清理工具：保护 `.part` 未完成文件，并排除 `JAV_Sorted`、`toBeSorted`、`Chinese_Sorted` 等已整理 / 中间目录。
- Docker Compose 部署，支持 `data` 与 `downloads` 持久化挂载。


### 界面预览 / 宣传图

JavMaster 提供暗色系 Web 控制台与 Discord Bot 自动化通知，把“关注 → 搜索 → 推送下载 → 下载管理 → 刮削整理”的流程集中到一个自托管面板里。

<p>
  <img src="assets/mainpage.png" alt="JavMaster 主页仪表盘" width="860">
</p>

- **统一仪表盘**：显示当前下载器状态、下载任务数量、番号关注数量、女优关注数量，以及最新资源更新提示。
- **番号资源监控**：批量维护番号列表，一键搜索 Sukebei 资源，按大小、做种 / 下载人数筛选后直接推送到下载器。
- **女优 / 演员新作追踪**：维护女优关注列表，查看最新作品、封面、发布日期，并可一键加入番号监控。
- **下载任务管理**：在 Web 页面查看进度、速度、Peers 和状态，支持暂停、恢复、删除，以及下载完成后的刮削入口。
- **Discord 自动报告**：Bot 可定时输出番号检查报告，把找到的资源和推送结果直接发到 Discord。
- **登录保护与自托管部署**：适合部署在 NAS / 家庭服务器上，通过反向代理或内网访问。

<p>
  <img src="assets/codemonitorpage.png" alt="番号资源搜索与推送页面" width="48%">
  <img src="assets/actressMonitorPage.png" alt="女优新作监控页面" width="48%">
</p>
<p>
  <img src="assets/downloadpage.png" alt="下载任务管理页面" width="48%">
  <img src="assets/discord.png" alt="Discord 自动番号检查报告" width="48%">
</p>
<p>
  <img src="assets/login.png" alt="JavMaster 登录页面" width="48%">
</p>


### 求赞助

这个项目为本人使用AI制作 token消耗巨大 请求路过的大哥大姐行行好。

如果 JavMaster 对你有帮助，欢迎随缘赞助。收款码中的个人头像 / ID 信息已做遮挡处理；Telegram 联系方式展示的是作者账号 @FOW_T。

<p>
  <img src="assets/sponsor/sponsor-wechat.png" alt="微信赞助二维码" width="220">
  <img src="assets/sponsor/sponsor-alipay.png" alt="支付宝赞助二维码" width="220">
  <img src="assets/sponsor/sponsor-paypal.png" alt="PayPal tip jar QR code" width="220">
</p>

- Telegram 联系作者：[t.me/FOW_T](https://t.me/FOW_T)
- 支付宝（手机直接打开）：[qr.alipay.com/tsx12924ku3uecvqg7nxp35](https://qr.alipay.com/tsx12924ku3uecvqg7nxp35)
- PayPal：[PayPal Tip Jar](https://www.paypal.com/qrcodes/managed/f1384a5e-3552-4acd-9922-9b5a6a9d07f7)
- 微信：请用另一台设备扫描上方二维码，或在微信中长按识别。

### 最新刮削整理规则

刮削目标目录默认为容器内：

```text
/downloads/JAV_Sorted
```

对应宿主机通常是：

```text
/mnt/Main/Himitsu/video/JAV_Sorted
```

整理后的目录结构：

```text
JAV_Sorted/
  <演员文件夹>/
    <基础番号>/
      <文件名番号>.<视频扩展名>
      <文件名番号>.nfo
      <文件名番号>-poster.jpg
      <文件名番号>-thumb.jpg
      extrafanart/
```

演员文件夹规则：

| 演员数量 | 文件夹名 |
| --- | --- |
| 0 个 | `未知女优` |
| 1 个 | `演员名` |
| 2-3 个 | 使用所有演员名，并用英文逗号 `,` 连接，例如 `美咲かんな,前田美波` |
| 超过 3 个 | `多人作品` |

普通影片示例：

```text
JAV_Sorted/
  美咲かんな,前田美波/
    ABCD-123/
      ABCD-123.mp4
      ABCD-123.nfo
      ABCD-123-poster.jpg
      ABCD-123-thumb.jpg
      extrafanart/
```

LTX 是独立本地版本：以 `ADN-796` 查询元数据，在同一作品目录另存 `ADN-796-LTX.mp4`，并写入 `ADN-796-LTX.nfo` 和带版本前缀的海报、缩略图；各版本共用 `extrafanart/`。不会覆盖原版；同时带中文字幕标记时使用 `ADN-796-LTX-C`。

中文字幕影片规则：文件名或目录名里的番号如果以 `ch` 结尾，例如 `PRWF-010ch.mp4`，表示这是 `PRWF-010` 的中文字幕版本。

处理方式：

- 元数据抓取使用基础番号：`PRWF-010`
- 文件夹使用基础番号：`PRWF-010/`
- 影片和 NFO 文件名使用：`PRWF-010-C`
- NFO 中自动加入：`中文字幕`，同时作为 `<genre>` 和 `<tag>`

中文字幕示例：

```text
JAV_Sorted/
  美咲かんな,前田美波/
    PRWF-010/
      PRWF-010-C.mp4
      PRWF-010-C.nfo
      PRWF-010-C-poster.jpg
      PRWF-010-C-thumb.jpg
      extrafanart/
```

NFO 关键字段示例：

```xml
<num>PRWF-010</num>
<id>PRWF-010</id>
<genre>中文字幕</genre>
<tag>中文字幕</tag>
```

### 网页和 NFO 标题翻译（可选）

**浏览网页：** 在「设置 → 网页标题翻译」选择简体中文、英语或日语并保存。两个榜单及女优作品页也有设置入口。仅当前视窗内、可识别为日文的作品原题会尝试翻译；目标为日语时保留原题，译文下方保留原题。适用于榜单、女优作品和新作提示，以及普通电影的元数据搜索结果与匹配的预览标题。不会发送下载任务名、文件名、路径、磁力资源或搜索框内容；浏览不会写 NFO 或修改文件。

**新刮削的 NFO：** 在「设置 → JAV 刮削设置」单独选择 NFO 标题语言。NFO 保留原题，不改番号、文件名或已有影片。两个目标默认都关闭，和界面语言互不影响。两者共用下面的服务商和凭据；启用在线翻译会把相应原题发送给所选服务商。密钥、额度或网络异常时保留原题，不会改用其他服务。

| 服务 | 如何使用 |
|---|---|
| Google V1（默认） | [LLPlayer 风格](https://github.com/umlx5h/LLPlayer/wiki/Translation-Engine)的非官方接口，无需注册或密钥，无 SLA；可能限流或失效。默认选择它不等于启用翻译。 |
| MyMemory | 匿名使用，无需密钥；有[匿名每日限额](https://mymemory.translated.net/doc/usagelimits.php)。 |
| DeepL | [注册 API Developer](https://www.deepl.com/en/signup?cta=checkout&is_api=true&productId=api-developer) 并输入 API 密钥。新方案免费额度为累计 **100 万字符，不重置**。旧 API Free 每月 50 万字符，不接受新注册。见[官方方案说明](https://support.deepl.com/hc/en-us/articles/360021200939-DeepL-API-plans)。 |
| Google Cloud | [注册 Google Cloud](https://cloud.google.com/free)，按[设置指南](https://docs.cloud.google.com/translate/docs/setup)启用结算和 Cloud Translation API，输入此项目的 API 密钥。可能收费，与 Google V1 无关。 |
| Azure | [注册 Azure](https://azure.microsoft.com/en-us/free/)、[创建 Translator 资源](https://learn.microsoft.com/en-us/azure/ai-services/translator/how-to/create-translator-resource)，输入该资源的密钥；区域资源还需填写匹配区域。费用取决于定价层级。 |
| 本地服务 | 仅适用于已有的兼容服务，通过 `JAVMASTER_TRANSLATE_URL` 配置。不会安装模型或引擎；只有服务在本地运行时才是离线翻译。 |

密钥输入框只用于新增或替换；留空保留已保存的密钥。重新打开设置只会显示“是否已保存”，不会显示密钥。

### 普通电影 / 电视剧刮削

下载完成列表中的普通影视使用独立的 **影视刮削** 按钮，不会调用 JAV 刮削器。流程为：搜索片名（可修改类型/年份）→ 选择正确作品 → 预览目标路径和分集列表 → 确认刮削。

- 元数据复用已配置的 Jellyfin 的 TheMovieDb 搜索，生成电影/剧集 NFO、海报和季集信息；无需另填 TMDB Key。若 Jellyfin 库中已有分集资料，会按剧集 provider ID 合并不同季的标题/简介。库外分集先写入季集号，后续由 Jellyfin 补全。
- 默认电影输出为 `/movies/片名 (年份) [tmdbid-ID]/`，电视剧为 `/shows/剧名 (年份) [tmdbid-ID]/Season 01/`；同一剧集不同下载任务/不同季使用同一个剧名目录。
- Compose 通过 `MOVIES_HOST`、`SHOWS_HOST` 挂载宿主机媒体库，分别映射 `/movies`、`/shows`；网页设置可选择相应挂载内已存在的子目录。默认下载器路径别名 `/film`、`/movie`、`/show` 分别对应这些挂载。
- 只处理下载器明确列出的已完成任务文件，跳过样片，不受 JAV 的 4GB 门槛限制。无法确认季集号的特别篇、重复文件或冲突会停止并提示，不会猜测集数。
- **移动整理，仅保留目标目录中的一份影片**：所有视频、字幕、NFO/封面完整校验后，才逐个移除对应源文件。同盘采用无覆盖移动，跨盘先复制校验再删除源文件；不覆盖已有视频或冲突元数据。清理仅删除已移动的明确文件及任务范围内的空目录，不碰 `.part`、未选中文件、样片等。文件删除阶段失败会保留已验证的目标并明确报告尚未删除的源文件，不会误报成功。
- 移动前停止/确认下载器已停止，原路径不能继续做种；开启原有“刮削成功后移除任务”设置时，成功后仅删除下载器任务记录，不调用删除数据。否则记录保持停止状态，可手动清空。已有旧版刮削生成的副本不会自动回收。
- 后台任务可在弹窗内查看结果；关闭弹窗不取消已启动操作。服务重启会清除内存中的搜索/预览和任务状态，需重新预览。

### Docker Compose 快速开始

```bash
git clone <your-repo-url> javmaster
cd javmaster
cp .env.example .env
# 编辑 .env：WEB_PASSWORD、下载器设置、可选 Discord token/channel
mkdir -p data downloads
docker compose up -d --build
```

打开：

```text
http://localhost:18080
```

使用 `WEB_USERNAME` / `WEB_PASSWORD` 登录，然后在网页设置里调整下载器、Discord、定时任务和刮削输出目录。

### 配置说明

部署相关配置主要通过环境变量和 Web 设置页管理。请**不要**提交你的 `.env` 文件。

| 变量 | 用途 | 默认值 |
| --- | --- | --- |
| `TZ` | 容器时区 | `Australia/Sydney` |
| `CONTAINER_NAME` | Compose 容器名 | `javmaster` |
| `PUID` / `PGID` | 容器运行 UID/GID | 示例中通常按部署环境设置 |
| `WEB_PORT` | Web 端口 | `18080` |
| `WEB_USERNAME` / `WEB_PASSWORD` | 网页登录账号 / 密码 | 示例中为 `admin` / 自行设置 |
| `DISCORD_BOT_TOKEN` | 可选 Discord Bot Token | 空 |
| `DISCORD_REPORT_CHANNEL_ID` | 可选报告频道 ID | `0` |
| `GOPEED_URL` | Gopeed 根地址或 `/api/v1` 地址 | `http://gopeed:9999/api/v1` |
| `GOPEED_TOKEN` | Gopeed `X-Api-Token` | 空 |
| `GOPEED_DOWNLOAD_PATH` | 传给 Gopeed 的下载路径 | `/downloads` |
| `DATA_DIR` | 容器内运行数据目录 | `/app/data` |
| `CLEANUP_PATH` | 容器内清理扫描路径 | `/downloads` |
| `DATA_DIR_HOST` | Compose 使用的宿主机数据目录 | `./data` |
| `DOWNLOADS_HOST` | Compose 使用的宿主机下载目录 | `./downloads` |
| `JAVBUS_BASE_URL` | 元数据来源基础地址 | `https://www.javbus.com` |
| `SCRAPE_SOURCE_ORDER` | JAV 刮削数据源顺序 | `javdb,javbus,javlibrary` |
| `FLARESOLVERR_URL` | FlareSolverr 地址，用于通过 JavLibrary 的 Cloudflare 验证 | Compose 中为 `http://flaresolverr:8191/v1` |
| `SCRAPE_MAIN_VIDEO_RATIO` / `SCRAPE_MIN_VIDEO_MB` | 主视频（或完整分段 cd1/cd2、A/B/C）须占任务总大小的比例 / 最小体积 | `0.9` / `300` |

**同一女优只用一个名字：** 不同数据源对同一个人的写法不同（`三上悠亞`/`三上悠亜`、`森沢かな（飯岡かなこ）`/`飯岡かなこ`、`さくら(黒田なな)` 等）。刮削时会依次查：`DATA_DIR/actor_aliases.json` 别名表 → 库里已有的同名女优文件夹（繁简/新旧字形、全半角、括号别名都算同名）→ 原名；占位名（如 `佚名`）会被丢弃。已有库可用 `python tools/merge_actor_folders.py` 合并（默认只预览；`--apply` 执行并写日志，`--undo <日志>` 可撤销；不会覆盖已有目录、不删除任何文件）。

```json
{"aliases": {"三上悠亞": "三上悠亜", "森沢かな（飯岡かなこ）": "森沢かな"}, "placeholders": ["佚名"]}
```

**JavLibrary 与 FlareSolverr：** JavLibrary 的元数据最准确，但站点使用 Cloudflare 托管验证，单纯的 TLS 伪装无法通过。`docker-compose.example.yml` 自带一个仅内部访问的 FlareSolverr 服务：遇到验证页时由它用无头浏览器通过一次，之后复用得到的 `cf_clearance` Cookie（保存在 `DATA_DIR/cf_clearance.json`），后续请求不再经过浏览器。不需要时删除该服务即可，JavLibrary 会自动跳到下一个数据源。

应用也支持按文件覆盖配置，例如：`WATCHLIST_FILE`、`ACTRESS_WATCHLIST_FILE`、`BOT_TASKS_FILE`、`JAVMASTER_SETTINGS_FILE`、`JAVMASTER_RESOURCE_STATE_FILE`。

### 下载器设置

在设置页面中选择当前下载器：Gopeed、qBittorrent 或 Aria2。每个下载器都有独立的连接参数和测试按钮。保存设置或推送下载任务前，建议先使用 **测试连接** 确认可用。

### Discord Bot 模式

1. 在 `.env` 中设置 `DISCORD_BOT_TOKEN`。
2. 如果需要定时报告消息，设置 `DISCORD_REPORT_CHANNEL_ID`。
3. 在网页设置里启用 Discord Bot。
4. 修改 Token 或启用 / 禁用 Bot 后，重启容器。

如果 Token 为空，或 Discord 功能被禁用，JavMaster 会只以 Web GUI 模式运行。

### 不应该提交的文件

`.gitignore` 已排除本地密钥和运行状态文件，包括 `.env`、`discordbotCONFIG.txt`、`docs/plans/`、运行时 JSON 数据库、`backups/`、`.venv/`、`__pycache__/`、`*.bak*`。

### 本地开发

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
python main.py
```

语法检查：

```bash
python3 -m py_compile app_core.py bot.py config.py main.py web.py jav_scraper.py
python3 tests/test_jav_scraper_contract.py
```

### 安全提示

- 对外开放服务前，请先修改 `WEB_PASSWORD`。
- 不要公开 `.env`、Discord Token、下载器 Token / 密码或运行时 JSON 数据。
- 如需公网访问，建议使用带 HTTPS 的反向代理。
- 下载器和 Discord 的凭据应保持私密，并尽量限制权限范围。

---

<a id="english"></a>

## English

JavMaster is a self-hosted FastAPI + Discord.py control panel for managing JAV code watchlists, actress/actor release checks, Sukebei resource searches, downloader tasks, and post-download movie scraping. It can run as a web-only app or together with a Discord bot in one container.

> **Legal / adult-content notice:** this project does not include, host, or distribute media files. Use it only for lawful personal automation and follow the laws, copyright rules, and platform policies that apply in your region.

### Features

- With `javlibrary` first in `METADATA_SOURCE_ORDER`, Most Wanted and Best Rated each show the first 20 entries in upstream order. Opening the tab syncs the chart (one-hour cache); manual refresh is available. Cards show watchlist, Jellyfin and downloader status. Eligible titles can be added to the code watchlist in one click. No automatic watchlisting or downloads.

- Login-protected Web GUI for code watchlists, actress/actor watchlists, download tasks, completed tasks, and settings.
- Optional Discord bot for watchlist, search, download, task-view, and cleanup workflows.
- Multiple downloader backends: Gopeed, qBittorrent, and Aria2, selectable and testable from the settings page.
- Sukebei resource search and scheduled checks for watched codes and actress/actor new releases.
- JavBus metadata and preview-image proxy to reduce hotlink / anti-leech image failures.
- One-click scraping from the completed-download list: detect the completed video, fetch metadata, write NFO/images, and move the movie into the sorted library.
- Optional removal of the completed downloader task record after successful scraping; this does not delete the sorted movie file.
- Cleanup helper that protects `.part` files and excludes sorted/intermediate folders such as `JAV_Sorted`, `toBeSorted` and `Chinese_Sorted`.
- Docker Compose deployment with persistent `data` and `downloads` volumes.


### Screenshots / Promo

JavMaster combines a dark Web control panel with Discord bot automation, bringing the full flow — watchlist, search, push to downloader, task management, and post-download scraping — into one self-hosted dashboard.

<p>
  <img src="assets/mainpage.png" alt="JavMaster dashboard" width="860">
</p>

- **Unified dashboard:** see downloader health, running download count, watched codes, watched actresses/actors, and resource update alerts at a glance.
- **Code resource monitoring:** maintain a code watchlist, search Sukebei results, filter by size and seed/leech counts, then push resources directly to the selected downloader.
- **Actress / actor release tracking:** follow performers, view new releases with covers and dates, and add works to the code watchlist in one click.
- **Download task management:** track progress, speed, peers, and status from the Web UI, with pause/resume/delete controls and a scraping entry point for completed tasks.
- **Discord auto reports:** the bot can publish scheduled code-check reports and resource-push results directly to Discord.
- **Login-protected self-hosting:** designed for NAS / home-server deployment behind LAN access or a reverse proxy.

<p>
  <img src="assets/codemonitorpage.png" alt="Code resource search and push page" width="48%">
  <img src="assets/actressMonitorPage.png" alt="Actress release monitoring page" width="48%">
</p>
<p>
  <img src="assets/downloadpage.png" alt="Download task management page" width="48%">
  <img src="assets/discord.png" alt="Discord automatic code-check report" width="48%">
</p>
<p>
  <img src="assets/login.png" alt="JavMaster login page" width="48%">
</p>


### Support / Sponsorship

This project was built by me with the help of AI, and the token consumption has been enormous. If you happen to pass by and feel generous, any support would be greatly appreciated.

If JavMaster is useful to you, feel free to sponsor the project. Personal avatar / ID details in the payment QR codes are masked; the Telegram contact intentionally shows the author's handle @FOW_T.

<p>
  <img src="assets/sponsor/sponsor-wechat.png" alt="WeChat sponsor QR code" width="220">
  <img src="assets/sponsor/sponsor-alipay.png" alt="Alipay sponsor QR code" width="220">
  <img src="assets/sponsor/sponsor-paypal.png" alt="PayPal tip jar QR code" width="220">
</p>

- Telegram (contact the author): [t.me/FOW_T](https://t.me/FOW_T)
- Alipay (opens the app on a phone): [qr.alipay.com/tsx12924ku3uecvqg7nxp35](https://qr.alipay.com/tsx12924ku3uecvqg7nxp35)
- PayPal: [PayPal Tip Jar](https://www.paypal.com/qrcodes/managed/f1384a5e-3552-4acd-9922-9b5a6a9d07f7)
- WeChat: scan the QR code above from another device, or long-press it inside WeChat.

### Current scraping layout

The default in-container scraping output is `/downloads/JAV_Sorted`. A typical host path is `/mnt/Main/Himitsu/video/JAV_Sorted`.

Sorted output layout:

```text
JAV_Sorted/
  <ACTOR_FOLDER>/
    <BASE_CODE>/
      <FILE_STEM>.<video_ext>
      <FILE_STEM>.nfo
      <FILE_STEM>-poster.jpg
      <FILE_STEM>-thumb.jpg
      extrafanart/
```

Actor folder rules:

| Actor count | Folder name |
| --- | --- |
| 0 | `未知女优` |
| 1 | actor name |
| 2-3 | all actor names joined with an ASCII comma `,`, e.g. `美咲かんな,前田美波` |
| more than 3 | `多人作品` |

Normal movie example:

```text
JAV_Sorted/
  美咲かんな,前田美波/
    ABCD-123/
      ABCD-123.mp4
      ABCD-123.nfo
      ABCD-123-poster.jpg
      ABCD-123-thumb.jpg
      extrafanart/
```

LTX is a separate local edition: metadata is looked up by the base code, and each edition has its own matching NFO, poster and thumbnail in the same folder, with shared `extrafanart/`. The original is not replaced; an explicitly Chinese-subtitled LTX edition uses `-LTX-C`.

Chinese-subtitle rule: if the local filename or folder code ends with `ch`, for example `PRWF-010ch.mp4`, JavMaster treats it as the Chinese-subtitled local copy of `PRWF-010`.

Behavior:

- Metadata lookup uses the base code: `PRWF-010`
- The folder uses the base code: `PRWF-010/`
- The video and NFO stem use: `PRWF-010-C`
- The NFO automatically includes `中文字幕` as both `<genre>` and `<tag>`

Chinese-subtitle example:

```text
JAV_Sorted/
  美咲かんな,前田美波/
    PRWF-010/
      PRWF-010-C.mp4
      PRWF-010-C.nfo
      PRWF-010-C-poster.jpg
      PRWF-010-C-thumb.jpg
      extrafanart/
```

Key NFO fields:

```xml
<num>PRWF-010</num>
<id>PRWF-010</id>
<genre>中文字幕</genre>
<tag>中文字幕</tag>
```

### Webpage and NFO title translation (optional)

**While browsing:** Open **Settings → Webpage title translation**, choose Simplified Chinese, English or Japanese, and save. Both charts and the actress works page link to this setting. Only visible catalog titles identified as Japanese are eligible. Translations appear above the original; the Japanese target keeps the original. This covers chart entries, actress works and new-work notices, and movie metadata search results and matching preview headings. Download task names, filenames, paths, magnet/resource labels and search-box text are not sent. Browsing never writes NFOs or changes files.

**For new NFOs:** Choose a separate NFO title language under **Settings → JAV scraping**. The NFO retains the original; codes, filenames and existing media do not change. Both targets default to off and are independent of the interface language. They share the provider and credentials below. Enabling an online target shares the corresponding source titles with that provider. Missing keys, exhausted quotas or service failures leave the original in place, without trying another provider.

| Provider | Setup |
|---|---|
| Google V1 (default) | An unofficial [LLPlayer-style endpoint](https://github.com/umlx5h/LLPlayer/wiki/Translation-Engine). No registration, key or SLA; it may be throttled or stop working. The default provider selection does not enable translation. |
| MyMemory | Anonymous; no key required. See the [anonymous daily limit](https://mymemory.translated.net/doc/usagelimits.php). |
| DeepL | [Sign up for API Developer](https://www.deepl.com/en/signup?cta=checkout&is_api=true&productId=api-developer) and enter the API key. The new plan includes **1,000,000 free characters total, with no reset**. Legacy API Free includes 500,000 characters per month and is closed to new signups. See [DeepL’s plan guide](https://support.deepl.com/hc/en-us/articles/360021200939-DeepL-API-plans). |
| Google Cloud | [Sign up for Google Cloud](https://cloud.google.com/free), [enable billing and Cloud Translation](https://docs.cloud.google.com/translate/docs/setup), and enter the project’s API key. Charges may apply. This is separate from Google V1. |
| Azure | [Sign up for Azure](https://azure.microsoft.com/en-us/free/) and [create a Translator resource](https://learn.microsoft.com/en-us/azure/ai-services/translator/how-to/create-translator-resource). Enter its own key and, for regional resources, the matching region. Charges depend on the tier. |
| Local service | Optional, existing installation only. Set `JAVMASTER_TRANSLATE_URL` for a compatible service. No engine or model is installed; translation is offline only when the service runs locally. |

Key fields are write-only: enter a new key to add or replace it, or leave blank to keep the saved one. Reopening settings shows only whether a key has been saved.

### Ordinary movie / TV scraping

Completed ordinary-media tasks have a separate **Media scrape** action, independent from the JAV scraper: search an editable title/type/year, select the correct match, preview paths/episodes, then explicitly confirm.

- Reuses the configured Jellyfin server's TheMovieDb search for movie/show NFOs and posters; no separate TMDB key is required. Existing Jellyfin episode records are merged by series provider ID across seasons; otherwise season/episode NFOs are generated for later Jellyfin enrichment.
- Movies default to `/movies/Title (Year) [tmdbid-ID]/`; TV defaults to `/shows/Series (Year) [tmdbid-ID]/Season 01/`. Different downloads/seasons of the same show share one series directory.
- Set `MOVIES_HOST` and `SHOWS_HOST` in Compose's environment for host library mounts. Web settings can select existing subdirectories within `/movies` and `/shows`. Downloader aliases `/film`, `/movie`, and `/show` map to those mounts.
- Only exact completed-task members are processed. Samples are skipped; no JAV 4GB minimum applies. Ambiguous episode numbering, duplicate outputs, or conflicts stop with an error rather than guessing.
- **Move into the library, retaining only the organized media copy.** Verify every video/subtitle and metadata/poster before removing the corresponding source paths. Same-filesystem moves publish without clobbering; cross-filesystem moves copy and verify first. Never overwrite conflicts or remove `.part`, unselected, sample or unrelated files. Only scoped empty source directories are pruned. A cleanup-phase failure preserves verified outputs and explicitly reports remaining sources instead of claiming success.
- Stop/verify the downloader before moving; the old path can no longer seed. The existing remove-task-after-scrape setting removes only the downloader record after success, never data. Otherwise the stopped record remains for manual clearing. No automatic deduplication of copies created by the old behavior.
- Jobs run in the background; closing the dialog does not cancel them. Search/preview/job state is in memory; after a service restart, generate a fresh preview.

### Quick start with Docker Compose

```bash
git clone <your-repo-url> javmaster
cd javmaster
cp .env.example .env
# Edit .env: WEB_PASSWORD, downloader settings, optional Discord token/channel
mkdir -p data downloads
docker compose up -d --build
```

Open `http://localhost:18080`, log in with `WEB_USERNAME` / `WEB_PASSWORD`, then adjust downloader, Discord, scheduler, and scraping settings in the UI.

### Configuration

Deployment-specific settings are managed through environment variables and the Web settings page. Do **not** commit your `.env` file.

| Variable | Purpose | Default |
| --- | --- | --- |
| `TZ` | Container timezone | `Australia/Sydney` |
| `CONTAINER_NAME` | Compose container name | `javmaster` |
| `PUID` / `PGID` | Container runtime UID/GID | deployment-specific |
| `WEB_PORT` | Web port | `18080` |
| `WEB_USERNAME` / `WEB_PASSWORD` | Web login | `admin` / set your own password |
| `DISCORD_BOT_TOKEN` | Optional Discord bot token | blank |
| `DISCORD_REPORT_CHANNEL_ID` | Optional report channel ID | `0` |
| `GOPEED_URL` | Gopeed root or `/api/v1` URL | `http://gopeed:9999/api/v1` |
| `GOPEED_TOKEN` | Gopeed `X-Api-Token` | blank |
| `GOPEED_DOWNLOAD_PATH` | Path passed to Gopeed | `/downloads` |
| `DATA_DIR` | Container runtime-data directory | `/app/data` |
| `CLEANUP_PATH` | Container path scanned by cleanup | `/downloads` |
| `DATA_DIR_HOST` | Host data volume path for Compose | `./data` |
| `DOWNLOADS_HOST` | Host downloads volume path for Compose | `./downloads` |
| `JAVBUS_BASE_URL` | Metadata source base URL | `https://www.javbus.com` |
| `SCRAPE_SOURCE_ORDER` | JAV scrape source order | `javdb,javbus,javlibrary` |
| `FLARESOLVERR_URL` | FlareSolverr endpoint used to pass JavLibrary's Cloudflare challenge | `http://flaresolverr:8191/v1` in Compose |
| `SCRAPE_MAIN_VIDEO_RATIO` / `SCRAPE_MIN_VIDEO_MB` | Share of the task's bytes the main video (or a complete cd1/cd2, A/B/C part set) must hold / minimum size | `0.9` / `300` |

**One actress, one name:** sources spell the same person differently (`三上悠亞`/`三上悠亜`, `森沢かな（飯岡かなこ）`/`飯岡かなこ`, `さくら(黒田なな)` …). Each scrape resolves names via the `DATA_DIR/actor_aliases.json` alias table, then an existing actress folder with the same name (traditional/simplified and old/new kanji forms, full/half width, parenthesised aliases), then the scraped name; placeholders such as `佚名` are dropped. Merge an existing library with `python tools/merge_actor_folders.py` (dry run by default; `--apply` executes and writes a log, `--undo <log>` reverts it; it never overwrites a destination and never deletes files).

```json
{"aliases": {"三上悠亞": "三上悠亜", "森沢かな（飯岡かなこ）": "森沢かな"}, "placeholders": ["佚名"]}
```

**JavLibrary and FlareSolverr:** JavLibrary has the most accurate metadata but sits behind a Cloudflare managed challenge that TLS impersonation alone cannot pass. `docker-compose.example.yml` ships an internal-only FlareSolverr service: a challenge is solved once in its headless browser, then the resulting `cf_clearance` cookie (stored in `DATA_DIR/cf_clearance.json`) is reused so later requests skip the browser. Remove the service if you do not need it; JavLibrary then falls through to the next source.

The app also supports per-file overrides such as `WATCHLIST_FILE`, `ACTRESS_WATCHLIST_FILE`, `BOT_TASKS_FILE`, `JAVMASTER_SETTINGS_FILE`, and `JAVMASTER_RESOURCE_STATE_FILE`.

### Downloader settings

Select the active downloader in the settings page: Gopeed, qBittorrent, or Aria2. Each downloader has its own connection settings and test button. Use **Test connection** before saving settings or pushing download tasks.

### Discord bot mode

1. Set `DISCORD_BOT_TOKEN` in `.env`.
2. Set `DISCORD_REPORT_CHANNEL_ID` if you want scheduled report messages.
3. Enable Discord Bot in the web settings.
4. Restart the container after changing the token or bot enable/disable setting.

If the token is blank or Discord is disabled, JavMaster runs as Web GUI only.

### Files that should not be committed

`.gitignore` excludes local secrets and runtime state, including `.env`, `discordbotCONFIG.txt`, `docs/plans/`, runtime JSON databases, `backups/`, `.venv/`, `__pycache__/`, and `*.bak*`.

### Development

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
python main.py
```

Syntax / contract checks:

```bash
python3 -m py_compile app_core.py bot.py config.py main.py web.py jav_scraper.py
python3 tests/test_jav_scraper_contract.py
```

### Security notes

- Change `WEB_PASSWORD` before exposing the service.
- Do not publish `.env`, Discord tokens, downloader tokens/passwords, or runtime JSON data.
- Use a reverse proxy with HTTPS for public access.
- Keep downloader and Discord credentials private and scoped where possible.
