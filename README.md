# 分时通知系统（Intraday Volume Notifier）

专为 **1 vCPU / 512 MiB**（甚至 **256 MiB** 容器）低配云主机、轻量应用服务器与 Serverless 环境打造的 **A 股盘中成交量异动监测与多通道实时通知系统**。

彻底告别 `numpy` / `pandas` / `pyarrow` 重依赖、东方财富海外断连以及前端 CDN 拖慢加载，全栈仅 **3 个 Python 轻量依赖 + 5 个原生静态文件**，开箱即用。

> 详细架构设计、资源对比与算法推导请参阅 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)。

---

## 核心特性

1. **五指数 5 分钟去 U 型量价脉搏**
   - 覆盖上证指数、深证成指、创业板指、科创50、中证1000。
   - 按 48 个标准 5m 槽位建立近 3–6 个完整交易日**同时段中位量基线**，剔除 A 股早盘/尾盘自然 U 型成交偏差。
   - 内置盘中未收盘 K 线公平折算（`09:35` 集合竞价不外推、`<60s` 不放大、`60–290s` 线性折算）、六级结构诊断与连续波段切分。
2. **自选个股 5 类客观分时异动哨兵**
   - **1m 突发放量脉冲**：严格因果前序滚动中位基线（排除 `09:30` 首分钟），量比 + 单分钟成交额双门槛过滤微单噪音。
   - **3m 急拉 / 急跌带量**：短窗价格异动叠加同步放量识别。
   - **放量穿越官方 VWAP 均价线**：精确计算当日官方分时均价，捕捉带量站上或跌破。
   - **去 U 型全日折算倍量**：结合 A 股 10 点去 U 型累计成交进度曲线，严格对照**前 5 个已完成交易日均量（不含当日）**折算。
   - **防守价 / 目标价触线提醒**：支持单只自选标的自定义价格防线与专属阈值。
3. **全市场活跃 TOP 60 放量雷达**
   - 仅 2 次轻量请求覆盖全 A 股成交额前列（自动剔除 ST / 退市 / 北交所），一键查看 1m 分时或加入自选盯盘。
4. **站内 + 7 类外部多通道实时通知 & 冷却防轰炸**
   - 站内 **SSE 实时推送** + Toast 弹窗 + **Web Audio API 合成提示音** + 浏览器桌面通知。
   - 外部通道内置 **飞书（可选签名）、钉钉（可选加签）、企业微信、Server酱 Turbo、Bark (iOS)、Telegram Bot、通用 JSON Webhook（可选 `X-Signature-SHA256` 验签）**。
   - 同标的同规则冷却时间（默认 15 分钟）持久化到 SQLite，服务重启不重复轰炸；支持休市一键**演练拉升/下杀**与通道连通性测试。
5. **1C / 512MB 极致工程优化**
   - 腾讯主源（`qt.gtimg.cn` + `proxy.finance.qq.com`）+ 新浪回退，**零东方财富依赖**。
   - 单线程串行巡检 + 盘中/休市自适应调度 + 每轮结束主动 `gc.collect()` 与 glibc `malloc_trim(0)`。
   - 零构建、零 CDN 原生 HiDPI Canvas 交互图表，支持导出历史 CSV 与数据源健康度面板。

---

## 实测资源与验证基准（v1.0.0）

| 指标 | 实测结果 | 说明 |
| :--- | :--- | :--- |
| 运行时依赖 | **3 个包**（`fastapi` / `uvicorn` / `requests`） | 零 `numpy` / `pandas` / `pyarrow` / 数据库服务端 |
| 进程常驻内存（RSS） | **55.7 – 58.7 MiB** | 完成五指数 5m + 8 只自选 1m + 活跃 TOP 60 全轮巡检后实测 |
| 首轮全量巡检耗时 | **6.93 秒**（热缓存复扫 **~4.5 秒**） | 单线程串行，CPU 峰值极低 |
| 上游行情连通率 | **100%**（`proxy.finance.qq.com` / `qt.gtimg.cn` / `vip.stock.finance.sina.com.cn`） | 0 报错，支持海外与国内双环境 |
| SQLite 磁盘占用 | **~4 KB**（初始） | WAL 模式 + 2 MiB 页缓存上限 + 自动滚动清理 |
| 自动化回归测试 | **24 项 Python 单测/集成测试 + Node.js 54 处前端契约校验** | 100% 离线确定性通过（耗时 < 0.5s） |

---

## 快速启动

### 方式一：本地 Python 启动（Python 3.10+）

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env   # 可选：按需设置 PORT / IVN_API_TOKEN 等
python main.py
```

默认监听 `http://0.0.0.0:8080`，健康检查接口为 `GET /api/health`。

### 方式二：Docker Compose（推荐用于 1C/512MB 云主机）

`docker-compose.yml` 已默认将容器上限锁定为 **`256 MiB` 内存 / `1.0` CPU** 并挂载 `./data` 持久化 SQLite：

```bash
docker compose up -d --build
docker compose logs -f
```

### 方式三：Google Cloud Run / Serverless 容器部署

```bash
gcloud run deploy intraday-volume-notifier \
  --source . \
  --region asia-east1 \
  --memory 512Mi \
  --cpu 1 \
  --concurrency 80 \
  --allow-unauthenticated \
  --set-env-vars IVN_API_TOKEN=请替换为你的随机强口令
```

> **提示**：Cloud Run 属于无状态容器，若希望多天持久保留自选列表与外部通道配置，建议在 1C/512MB 轻量云主机上使用 Docker Compose 挂载本地卷 `./data:/app/data`，或在 Cloud Run 挂载持久化存储卷。

---

## 环境变量配置

完整说明见 [`.env.example`](.env.example)：

| 变量名 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `PORT` / `APP_HOST` | `8080` / `0.0.0.0` | 监听端口与地址（自动兼容平台注入的 `PORT`） |
| `IVN_DATA_DIR` | `./data` | SQLite 数据目录（存放 `notifier.db`） |
| `IVN_FIRESTORE_DATABASE` | 空（纯 SQLite） | 填写后自动启用 **Firestore REST + SQLite 双模式**（推荐 Cloud Run 使用，重启/发版不丢配置） |
| `IVN_FIRESTORE_PROJECT` | 自动读取 | 可选 GCP 项目 ID（在 Cloud Run 上留空自动从 Metadata Server 读取） |
| `IVN_API_TOKEN` | 空（免密） | 设置后，除 `/api/health` 外所有 `/api/*` 均校验 `X-API-Token` 或 `Authorization: Bearer` |
| `IVN_POLL_INTERVAL_SEC` | `25` | 盘中交易时段巡检间隔（秒，范围 10–300） |
| `IVN_OFFHOURS_INTERVAL_SEC` | `600` | 非交易时段保活休眠间隔（秒，范围 60–3600） |
| `IVN_EVENT_RETENTION_DAYS` | `30` | 历史异动事件保留天数 |
| `IVN_MAX_EVENTS_STORED` | `2000` | 数据库保留的最大异动条数 |
| `IVN_HTTP_PROXY` | 空 | 可选代理地址（默认 `trust_env=False` 直连行情源） |
| `CN_EXTRA_HOLIDAYS` | 空 | 逗号分隔 `YYYY-MM-DD`，补充未来年份法定休市日 |

---

## 外部推送通道配置说明

可在 Web 控制台 **「通知与规则 → 外部推送通道管理」** 直接新增并一键测试，所有 Webhook 地址与密钥在接口返回时自动脱敏：

| 通道类型 | 目标字段（`target`）填法 | 可选密钥字段（`secret`）填法 |
| :--- | :--- | :--- |
| 飞书机器人 (`feishu`) | `https://open.feishu.cn/open-apis/bot/v2/hook/...` | 飞书签名校验密钥（可选） |
| 钉钉机器人 (`dingtalk`) | `https://oapi.dingtalk.com/robot/send?access_token=...` | 钉钉加签 `SEC...`（可选） |
| 企业微信 (`wecom`) | `https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=...` | 留空 |
| Server酱 Turbo (`serverchan`) | 直接填 `SCT...` SendKey 或完整 URL | 留空 |
| Bark iOS (`bark`) | `https://api.day.app/<你的DeviceKey>` | 留空 |
| Telegram Bot (`telegram`) | 直接填 `BotToken` 或完整 `sendMessage` URL | 填 `chat_id`（如 `-100xxxxxxxx`） |
| 通用 Webhook (`webhook`) | 任意接收 `POST JSON` 的 HTTPS 地址 | 可选签名密钥，自动附加 `X-Signature-SHA256` 头 |

---

## 主要 API 接口

| 方法与路径 | 说明 |
| :--- | :--- |
| `GET /api/health` | 健康检查、当前 RSS 内存、交易时段、巡检状态与各上游域名成功率（始终免鉴权） |
| `GET /api/overview` | 首页聚合快照（五指数脉搏 + 自选池 + 活跃雷达 + 最近异动 + 当前规则） |
| `GET /api/pulse?force=false` | 五指数 5m 去 U 型量价脉搏详情 |
| `GET/POST /api/watchlist`、`DELETE /api/watchlist/{code}` | 自选盯盘标的增删改查 |
| `GET /api/stock/{code}/minute?force=false` | 个股当日 1m 分时序列、官方 VWAP 与异动脉冲打点 |
| `GET /api/radar` | 全市场活跃 TOP 60 放量雷达 |
| `GET/DELETE /api/events`、`GET /api/events/export.csv` | 历史异动筛选、清理与 UTF-8 BOM CSV 导出 |
| `POST /api/scan/now?notify=false` | 立即触发一轮串行巡检 |
| `POST /api/alerts/simulate` | 触发带演练标记的模拟异动（验证 SSE、声音、桌面弹窗与外部通道） |
| `GET/PUT /api/rules` | 读取与在线修改异动阈值与冷却时间 |
| `GET/POST /api/channels`、`PUT/DELETE /api/channels/{id}`、`POST /api/channels/{id}/test` | 7 类外部通知通道管理与连通性测试 |
| `GET /api/stream` | SSE 实时事件流（支持 `hello`、`alert`、`tick` 与 `?once=true` 探活） |

---

## 运行离线测试

```bash
pip install -r requirements-dev.txt
python -m unittest discover -s tests -v
node tests/test_frontend_contract.cjs
```

---

## 推送到你的 GitHub 仓库

当前项目已初始化为独立的本地 Git 仓库（`main` 分支），等你新建 GitHub 空仓库后执行以下命令即可推送：

```bash
cd /home/antigravity/intraday-volume-notifier
git remote add origin https://github.com/<你的用户名>/<你的仓库名>.git
git push -u origin main
```

---

## 客观声明

本系统仅提供基于公开实时行情的**客观分时量价监测与告警通知**，所展示的量比、均价线偏离、结构诊断与脉冲提示均不构成投资建议、方向预测或收益承诺。
