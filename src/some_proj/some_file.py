def some_func(something: str) -> str:
    return something


def build_example():
    # 在这里为当前 worker 加载自己的模型，返回操作名到同步方法的映射。
    return {"example": some_func}
