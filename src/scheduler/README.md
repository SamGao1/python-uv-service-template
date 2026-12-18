# scheduler

轻量、与模型和 Web 框架无关的异步调度器，只依赖 Python 标准库。一个 `Scheduler` 实例绑定一个事件循环线程。

## 职责边界

- 管理 worker 注册、整数槽位容量和模型版本过滤。
- 维护有界队列、run 状态、超时、取消、重试（默认关闭）。
- 把结果或异常还给提交方；不处理 HTTP 连接。
- 不负责 worker 进程启动、进程间传输、持久化、GPU 扩缩容。真实 worker 通过 `handler` 适配（子进程 RPC、loopback HTTP、gRPC 等）。

## 用法

在模板仓库根目录按 `from src.scheduler import ...` 导入；作为独立包安装后包名为 `scheduler`。

```python
from src.scheduler import Scheduler, WorkItem


async def handler(item: WorkItem) -> dict:
    # 在这里调用真实模型 worker，例如 await rpc.call(...)
    return {"echo": item.payload}


async def main() -> None:
    scheduler = Scheduler(max_queue_size=256)
    scheduler.register_worker(
        "gpu-0",
        capacity=2,
        handler=handler,
        model_version="v2",
    )
    result = await scheduler.run(
        {"text": "..."},
        model_version="v2",
        timeout=10.0,
    )
    await scheduler.shutdown()
```

## 契约

- `handler` 必须是 `async` 可调用对象，不要在事件循环中执行阻塞推理；把同步推理放到 worker 进程或 `asyncio.to_thread`。
- run 的 `model_version` 为 `None` 时不限版本；指定后只派发给 `model_version` 完全相同的 worker。
- `capacity` 是槽位数，`cost` 是一次 run 预留的槽位数。按输入长度或 token 预算估算 `cost` 可避免只按请求数调度导致的显存峰值；模型版本不匹配或容量不足的 run 不会阻塞队尾其他可执行的 run。
- `timeout` 从 `submit` 起算，覆盖排队加执行（含重试）。超时或取消后调用方立即得到错误；worker 槽位只在 handler 真正退出后释放，迟到结果被丢弃。
- worker 抛出的异常使 run 失败；`max_attempts > 1` 才重试，且只应对幂等 handler 开启。重试使用新 `attempt`，不自动禁用出错的 worker。
- `cancel()` 和取消等待 `run()` 的调用方都会停止 run；直接取消 `handle.wait()` 所在任务不会停止 run，需显式调用 `cancel()`。
- 返回给调用方的 `RunTimeoutError` / `RunCancelledError` 是调度器错误；worker 的业务异常保持原类型抛出。
