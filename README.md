# Python Service Template (uv-based)

## 快速启动

在项目根目录使用 Python 3.12 和 uv。默认示例无需权重，输入什么就返回什么。

```bash
uv sync
uv run -m src.some_proj.api.server
```

已有已安装 Web 依赖的项目环境时，可用 `uv run --no-sync -m src.some_proj.api.server` 跳过依赖同步。

打开 [管理台](http://127.0.0.1:8080/scheduler)、[API 文档](http://127.0.0.1:8080/docs) 或 [健康检查](http://127.0.0.1:8080/health)。在 API 文档中调用 `POST /some_call`，提交 `{"something":"hello"}`。管理台的请求统计忽略管理请求及健康探针。

默认绑定回环地址。用 `SERVICE_HOST` 和 `SERVICE_PORT` 修改监听地址和端口。对外开放前设置独立的 ASCII 随机令牌 `SERVICE_ADMIN_TOKEN`，在网关限制整个 `/admin` 路径并启用 TLS。管理令牌只保护写入与重启，状态和页面可读。未设令牌时，能访问服务的客户端可以直接保存配置和重启。绑定 0.0.0.0 会监听所有 IPv4 接口，请用防火墙或网关限制来源。无需管理台时设 `admin.enabled: false`。

### 服务器性能看板

管理台上半部分显示主机 CPU、内存、GPU、显存和请求速率趋势，下面汇总延迟、排队和就绪副本。服务内存单独展示 cgroup 上限与当前用量，悬停可看峰值、触及上限和 OOM 计数。占用达到 75% 显示预警，达到 90% 或发生触限、OOM 时显示红色。未启用内存控制器时显示不可用。可切换明暗主题，偏好保存在当前浏览器。

### 调整副本并验证

1. `config.yaml` 定义模型池和默认参数。页面只将与默认值不同的参数写入 Git 忽略的 `data/model_pool.json`。新池和未覆盖的参数沿用 YAML。服务账号需要能写入 data 目录。使用 `SERVICE_CONFIG` 指定其他路径时，data 位于 YAML 旁（configs 目录则取上一级），自定义文件名使用 `data/<文件主名>.model_pool.json`，config 和 lightweight 使用标准文件名。
2. 在管理台将 example 副本数改为 2，保存。运行状态仍显示 1。只允许修改 `workers`、`max_queue`、`queue_timeout`。保存前校验 YAML 和 JSON 的联合版本，遇到 409 请刷新。JSON 原子替换，每份配置只由一个进程管理。「恢复默认配置」填入 YAML 默认值，核对后保存清除覆盖，再重启。
3. 点重启并确认。旧进程停止接收请求后重新执行入口，期间会短暂不可用。页面检测启动标识变化和副本就绪情况，确认 `/health` 中 `pools.example.ready` 为 2。直接用 ASGI 启动 `src.some_proj.api.server:app` 时，请由进程管理器重启。
4. 启动失败会退出，无法自动回滚。备份并移走运行 JSON 可回到默认值。旧版页面修改过受 Git 跟踪的默认配置时，先停止编辑，在项目根目录执行 `uv run --no-sync python -m common_utils.migrate_pools config.yaml`，仅迁移模型池运行参数，备份至 data 后还原工作区 YAML。检查备份和运行参数再启动。Linux 上可查看服务 cgroup 内存占用、上限和 OOM 计数，控制器不可用时显示不可用。

![浅色主题下的运行配置](docs/images/admin-light.png)

![深色主题下已保存、待重启的配置](docs/images/admin-dark.png)

### 从母版创建独立项目

从已验证的提交或标签创建独立仓库，记录来源提交号并保留自己的依赖锁。后续只按需移植母版改进。主入口示例在 `src/some_proj/api/server.py`。新服务复用 `common_utils.model_service.create_model_app(router, factories, on_restart=on_restart)`，只需提供 FastAPI 路由、工厂映射与匹配的 YAML。工厂可用闭包绑定各自的模型路径和参数。请同步修改启动器的 `module` 路径，确保重启进入本项目。

`src/scheduler/core.py` 统一负责排队、选 worker、容量和取消。`ModelScheduler` 为每个模型池建立一个独立的 Scheduler，负责按操作分池、加载模型、绑定专用线程，并将排队超时与执行超时区分开。管理台直接从同一个调度器获取运行数据。双池接入、鉴权及配置重载示例见 `tests/test_model_service.py`。运行 `uv run python -m pytest -q` 验证。

## 基础说明
这是一个基于 **uv** 管理 Python 依赖的项目模板，适合用于 **模型服务 / API 服务 / 长期运行的 Linux 后台服务** 等。
模板内置了包括 uv 项目默认文件，以及如下自定义文件：
- 配置文件 `config.yaml`。
- `.env` 环境变量管理。
- 日志系统（支持定时清理、指定日志名）。
- 单入口模型调度器，按操作选择模型池，支持独立排队、过载保护和就绪检查。
- 可选服务管理台 `src/service_admin`：服务器性能监控 + Worker 池配置 + 保存后重启生效，带独立演示入口。
- `systemd` 自启动服务模板。

## 目录说明
`models/`：存放本地模型权重，仅跟踪 `.gitkeep`，权重文件不会提交。使用本地权重时，将 `config.yaml` 中的 `model_name` 改为相应路径，如 `./models/bge-m3`。

`service_files/`：存放服务部署文件，`service_template` 为 systemd 服务模板。

`scripts/`：存放 Linux / Windows 自动更新代码的脚本示例。

`data/`：用于存放项目运行过程中使用的数据（如缓存数据、管理台的 `worker_pool.json` 配置等），已被 Git 忽略。模型权重统一放在 `models/`。

`logs/`：日志输出目录，由 `common_utils/logger.py` 自动创建和维护，支持：
- 按天滚动。
- 自动清理历史日志。
- 自定义日志名。

`wheels/`：用于存放 本地 wheel 包（如 `flash-attention2`，⚠️ 当前目录中的 wheel 文件为空文件，仅用于演示）。

`common_utils/`：公共工具模块。
- `get_env.py`：负责加载 `.env` 文件中的环境变量（基于 `python-dotenv`）。
- `conf_loader.py`：读取并解析 config.yaml，用于加载**日志、模型**等配置。
- `logger.py`：对 logging 的封装，自动创建日志目录、按天滚动，可在 `config.yaml` 中配置日志级别 / 保存天数。
- `model_pool.py` 管理模型副本与任务队列。`model_pool_api.py` 负责 FastAPI 接口登记和 503 响应。

`src`：项目核心代码目录。
约定：
- 一级目录（如 `some_proj`）：项目主逻辑。
- api/ 子目录：对外服务入口（以 `FastAPI` 为例）。
- `src/service_admin/`：可选服务管理台（管理 API + 静态前端 + 性能采样 + 配置存储 + 原地重启 runner + 独立演示），与具体业务/调度器解耦。
- `src/scheduler/`：轻量异步调度器（无模型/Web 依赖）。
e.g.
``` text
src/
├─ scheduler/            # 异步调度器
├─ service_admin/        # 可选管理台（demo.py 可独立预览，static/ 为前端）
└─ some_proj/
   ├─ some_file.py        # 项目核心逻辑
   └─ api/
      └─ server.py        # 服务启动入口
```

## 配置文件说明
- `.env`：用于设置环境变量（如 API Key、CUDA 设备等），可以直接通过 `from common_utils import get_env` 来确保 .env 被正确加载（huggingface 默认使用镜像）。
- `.python-version`：默认 `3.12`。
- `config.yaml` 集中管理项目配置，如日志配置、模型参数等。由 `common_utils.conf_loader.ConfigLoader` 统一读取。

## 依赖管理
- 在 `pyproject.toml` 中定义了模板默认依赖
- 默认 `pytorch` 和 `torchvison` 源：使用交大源的 CUDA 版本（`torch2.8+cu126`）。
- 默认 `python` 源：清华源。
- 本地 wheel 依赖：`pyproject.toml` 中注释的 `flash-attn` 部分，取消注释即可
- `[tool.setuptools.packages.find] where = ["src"]` 避免项目根目录被误当作包，会影响 `pip install ...`，`uv pip install .` 及打包等行为

## 模型池与接口登记

启动后访问 `GET /health`。其中 `routes` 按 HTTP 方法和路径列出操作及目标池，`pools` 按池列出操作、配置的副本数、已加载数、忙碌数和排队数。默认 `POST /some_call` 接收并原样返回 `{"something":"hello"}`，通过一个无权重的示例 worker 验证调度。单独在 `models` 中配置模型不会触发加载。

接入业务时按这三处配置分工。

1. 在 `src/` 内定义同步工厂，在 FastAPI 的 `lifespan` 中将工厂字典交给 `ModelScheduler`。工厂每次创建一个独立模型，按需预热，返回操作名到同步方法的映射，例如 `{"embed": model.encode}`。传入工厂本身，避免在模块导入时加载。CPU tokenizer、余弦计算、去重、排序等可直接留在业务层。
2. 在 `config.yaml` 的 `model_pools` 中指定工厂、操作和副本数。只有被引用的工厂才会执行。每个操作只能指向一个池，多个接口可复用同一操作。例如注册了 `bge_m3` 和 `bge_reranker` 两个工厂后，可以用以下配置替换默认示例，同时替换示例入口的工厂注册和操作。

   ```yaml
   model_pools:
     bge-m3:
       model: bge_m3
       operations: [embed]
       workers: 3
       max_queue: 32
       queue_timeout: 30
     reranker:
       model: bge_reranker
       operations: [rerank]
       workers: 2
       max_queue: 16
       queue_timeout: 30
   ```

3. 路由声明使用 `openapi_extra=inference("embed")`，供 OpenAPI 和 `route_registry` 展示。实际推理在业务代码中调用 `await scheduler.run("embed", texts)`，一次调用只交给一个空闲副本。直接在入口处理的路由省略标记，登记结果中 `operation` 和 `pool` 都是 `null`。只检查加载状态使用 `scheduler.is_ready("rerank")`。若路由统一捕获异常，需放行 `PoolBusy` 和 `PoolUnavailable` 交给 `install_pool_handlers` 返回 503。

每个 HTTP 进程都会创建一整套池，单卡部署保持 Uvicorn `workers=1`。每个推理 worker 有独立线程和模型实例，工厂和同步推理都在该线程运行。使用 CUDA 时可在工厂内为线程选择独立 CUDA stream，返回 CPU 数据。启动时依次加载，任一副本失败会关闭已创建的 worker 并中止启动。关闭时等待在途推理结束。

池内从空闲副本中优先选择最久未分配任务的副本，全部忙碌时按请求到达顺序等待。默认每池 1 个副本，最多等待 32 个请求，排队超时 30 秒。设 `max_queue: 0` 可在全部忙碌时立即返回 503。超时只约束等待空闲副本的时间，取消请求后仍在执行的推理会继续占用副本直到完成。同卡增加副本会增加常驻显存和并发激活峰值，部署前用真实输入长度和批量逐步压测。

复用时保留 `common_utils/`、`src/scheduler/`、`src/service_admin/` 及其静态资源。调度器仅用 Python 标准库，可运行 `uv run python -m unittest discover -s tests -v` 验证并发、取消、排队和清理。

## 可选管理台（src/service_admin）

主入口已接入 YAML 多模型池。以下为兼容旧项目的 JSON Worker 管理模式，沿用同一个管理台和调度内核。旧模式的设备、增删 Worker 和总超时设置仅用于以下独立示例。

独立预览：

```bash
uv run python -m src.service_admin.demo --port 8090
# 浏览器打开 http://127.0.0.1:8090/admin/
```

演示入口用 `src.scheduler` 调度进程内异步 Demo Worker，可直接体验完整交互：

- **服务器性能 card**：CPU、内存、GPU 利用率/显存/温度/功耗（有 `nvidia-smi` 时）、请求速率（近 30s）、P50/P95 延迟、处理中/排队、就绪 Worker、累计请求/错误、运行时长等，每 2 秒采样并显示趋势 sparkline。
- **Worker 池配置 card**：增删/启用 Worker、配置名称与设备（`cuda:N`/`cpu`）、队列上限、请求超时；保存到 `data/worker_pool.json`，提示“配置待生效”；点击“重启服务”并确认后重启，页面会等新进程的 Worker 就绪后提示成功。
- **鉴权**：旧 JSON 演示写接口默认无鉴权，仅供本机预览。设置环境变量 `SERVICE_ADMIN_TOKEN`（仅 ASCII）后，`PUT /admin/api/pool` 与 `POST /admin/api/restart` 需要 `X-Admin-Token` 或 `Authorization: Bearer <token>`，管理页会出现令牌输入框。
- **重启**：`src/service_admin/runner.py` 的 `run_service(create_app, module=..., host=..., port=...)` 在收到重启请求后优雅退出并原地 `os.execv`；systemd 的 `Restart=always` 仍兜底异常退出。

兼容旧 JSON 工作池的接入方法：

1. 在 FastAPI 应用创建时准备一个工作池对象（可替换 `DemoPool`；真实模型服务建议每个 Worker 独立进程，参考 tone_model 的 `src/tone_service`），实现 `stats()`、`workers_snapshot()`、`model_info`、`ready_count`、`config_snapshot()`；没有工作池时传 `pool=None`，页面显示“未接入”，但配置保存/重启仍可用。
2. 创建 `PerformanceMonitor(stats_provider=pool.stats, metrics=metrics, started_at=started_at)`，在 lifespan 中 `await monitor.start()` / `stop()`。
3. 调用：
   ```python
   from src.service_admin import PerformanceMonitor, PoolConfigStore, RequestMetrics, register_admin, run_service

   store = PoolConfigStore(Path("data/worker_pool.json"), pool_defaults)
   metrics = RequestMetrics()
   monitor = PerformanceMonitor(pool.stats, metrics, started_at=started_at)
   register_admin(app, store=store, monitor=monitor, metrics=metrics, pool=pool,
                  on_restart=on_restart, admin_token=os.getenv("SERVICE_ADMIN_TOKEN", ""),
                  labels={"title": "服务管理台", "pool_title": "Worker 池配置"})
   ```
   入口用 `run_service(create_app, module=__spec__.name, host=host, port=port)` 启动即可支持服务内重启；若用 `uvicorn src.xxx.api.server:app` 这类非标准入口，重启接口返回 503。
4. 管理接口：`GET /admin/api/status`、`GET/PUT /admin/api/pool`、`POST /admin/api/restart`；静态资源在 `src/service_admin/static/`，页面文案可通过 `register_admin(..., labels={...})` 覆盖（支持 `title/subtitle/pool_title/pool_description/dependency/model`）。
5. 页面配置结构：
   ```json
   {
     "workers": [{"id": "worker-1", "device": "cuda:0", "enabled": true}],
     "max_queue_size": 256,
     "request_timeout_s": 120
   }
   ```
   `SERVICE_ADMIN_TOKEN` 只放 `.env`；`SERVICE_HOST`/`SERVICE_PORT` 可用于演示入口覆盖监听地址/端口。

## 服务启动方式（FastAPI）
### 推荐的本地启动方式
`uv run -m src.some_proj.api.server`
### systemd 自启动服务（Linux）
该模板用于创建 Linux systemd 服务，已包含：
- 文件句柄限制（避免高并发性能瓶颈）
- 内存限制（需根据实际情况调整）
- systemctl 常用命令:
  - service 文件修改后须执行 `sudo systemctl daemon-reexec` 和 `sudo systemctl daemon-reload`
  - 允许自启动：`sudo systemctl enable some_project`
  - 开始、重启、停止服务：`sudo systemctl start / restart/ stop some_project`
  - 查看服务状态：`sudo systemctl status some_project`

## 自动更新代码

Linux：
```bash
cp scripts/update.sh.example scripts/update.sh
bash scripts/update.sh
```

Windows（cmd）：
```bat
copy scripts\update.bat.example scripts\update.bat
scripts\update.bat
```

脚本从自身位置定位项目根目录，先检查未提交修改（含未跟踪文件），再执行 `git pull --ff-only`。请先提交模板改动，并确保当前部署分支已配置 upstream。分支分叉、本地修改、认证或网络失败时以非零状态退出，不会自动丢弃修改。

可通过 Linux cron 或 Windows 任务计划程序定时执行，使用脚本绝对路径，并确保 PATH 可找到 Git。无人值守环境请预先配置 SSH 密钥或 Git 凭据管理器；脚本禁用交互式凭据提示，请勿在脚本或远程 URL 中写入令牌。

默认只更新代码，不会自动重启服务。Linux 脚本中的 `sudo systemctl restart some_project` 当前被注释；如需更新成功后重启服务，请先改为实际服务名，再取消该行注释，并确保执行用户具有对应的 sudo 权限。拉取失败时脚本会停止，不会执行重启。Windows 按实际部署补充重启命令并检查退出码。依赖变化时可启用脚本中的 `uv sync`（需确保 PATH 可找到 uv）。复制出的本地脚本已被 Git 忽略。

## 环境文件与敏感信息

首次运行前，从 `.env.example` 复制生成 `.env`：Linux 使用 `cp .env.example .env`，Windows 使用 `copy .env.example .env`。`OPENAI_API_KEY=ollama` 是本地 Ollama 示例值，真实凭据仅放入 `.env`。

`.env`、模型权重、运行数据、日志和虚拟环境已加入 `.gitignore`。提交前检查 `git diff --cached`，不要在配置、脚本、文档中放入真实密钥、访问令牌、私钥或生产连接串。忽略规则不会删除 Git 历史中的内容；如果真实凭据曾被提交，需先撤销或轮换，再按需清理历史。
