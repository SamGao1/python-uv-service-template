# Python Service Template (uv-based)

## 基础说明
这是一个基于 **uv** 管理 Python 依赖的项目模板，适合用于 **模型服务 / API 服务 / 长期运行的 Linux 后台服务** 等。
模板内置了包括 uv 项目默认文件，以及如下自定义文件：
- 配置文件 `config.yaml`。
- `.env` 环境变量管理。
- 日志系统（支持定时清理、指定日志名）。
- 单入口模型调度器，按操作选择模型池，支持独立排队、过载保护和就绪检查。
- `systemd` 自启动服务模板。

## 目录说明
`models/`：存放本地模型权重，仅跟踪 `.gitkeep`，权重文件不会提交。使用本地权重时，将 `config.yaml` 中的 `model_name` 改为相应路径，如 `./models/bge-m3`。

`service_files/`：存放服务部署文件，`service_template` 为 systemd 服务模板。

`scripts/`：存放 Linux / Windows 自动更新代码的脚本示例。

`data/`：用于存放项目运行过程中使用的数据（如缓存数据等），已被 Git 忽略。模型权重统一放在 `models/`。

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
e.g.
``` text
src/
└─some_proj/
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

池内按空闲顺序分配，全部忙碌时按请求到达顺序等待。默认每池 1 个副本，最多等待 32 个请求，排队超时 30 秒。设 `max_queue: 0` 可在全部忙碌时立即返回 503。超时只约束等待空闲副本的时间，取消请求后仍在执行的推理会继续占用副本直到完成。同卡增加副本会增加常驻显存和并发激活峰值，部署前用真实输入长度和批量逐步压测。

从模板复用时一起引入 `common_utils/model_pool.py` 和 `common_utils/model_pool_api.py`，以及业务自己的工厂与配置。调度器仅用 Python 标准库，可运行 `uv run python -m unittest discover -s tests -v` 验证并发、取消、排队和清理。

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
