# 固件流水线共享编译缓存（FastAPI + GCC）

多条固件流水线提交的板卡配置不同，但实际参与编译的头文件可能完全相同。
本服务为一个**内置 C 目标**做内容寻址的共享编译缓存：按「实际读到的头文件
组别（board/common）、文件名、内容」复用目标文件，等价的并发未命中只执行
一次 GCC，不同版本并行构建。

## 缓存语义

1. 每次提交两组头文件：`board_headers`（板卡）与 `common_headers`（通用）。
2. 头文件内容受限：只允许**整型宏**与**按名引用**（宏值引用其它宏名，可带
   整型 cast 和整型运算符）；浮点、字符串、函数式宏、`#include`、可执行代码
   等一律在编译前以 HTTP 422 拒绝。
3. 同名头文件**板卡版优先**：合并后每个文件名只保留一条记录，板卡记录覆盖
   通用记录。
4. 缓存键（sha256）覆盖：合并后的有效头文件集合（每条含 `group/name/content`）
   + 内置目标源码 + GCC 二进制与参数向量。
   - 新增板卡文件盖过同名通用文件时，记录的组别与内容均改变 → 新键，
     旧的通用产物不会命中，但仍保留在缓存中并继续服务旧请求。
   - 头文件任意字节变化都会改变键。
5. 为保证宏值真正进入产物，构建时会生成一个引用全部宏的外部链接 rodata
   符号头（`_cc_macro_refs.h`），因此不同宏值必然产出不同的 `.o`；宏无法
   编译时构建直接失败。
6. 并发：每个缓存键一把 asyncio 锁，等价请求同时未命中时只编译一次，等待方
   返回 `cache_status=concurrent_dedup`；不同键由有界线程池并行构建
   （`CC_MAX_PARALLEL_BUILDS`，默认 4）。
7. 失败处理：GCC 在私有临时目录中执行，成功后才以原子 `rename` 提交进缓存；
   编译失败返回完整诊断（HTTP 422 `compilation_failed`），**不写入、不删除
   任何已有产物**。

## 目录结构

```
src/cc_cache/
  config.py            环境变量配置（缓存/工作目录、GCC 参数、并行度）
  models.py            请求模型与头文件受限子集校验
  cache.py             合并、缓存键、每键锁、线程池、GCC 调用与原子提交
  app.py               FastAPI 路由
  target/
    firmware_target.c  内置 C 目标（固定源码）
    _cc_inttypes.h     freestanding 定宽整型 shim
tests/                 56 个 pytest 用例（校验/引擎/HTTP 端到端）
examples/
  api_demo.py          纯标准库的可运行 API 示例
  curl_demo.sh         curl 版示例
  request.json         示例请求体
Dockerfile, docker-compose.yml
```

## 用 Docker Compose 启动

```bash
docker compose up --build
# 服务监听 http://127.0.0.1:8000 ，缓存与工作目录在命名卷中持久化
```

## 本地直接运行（无 Docker 时）

```bash
pip install -r requirements.txt
export PYTHONPATH=src
export CC_CACHE_ROOT=./.data/cache CC_WORK_ROOT=./.data/work
python -m cc_cache
```

## API

### `POST /compile`

请求体：

```json
{
  "request_id": "pipeline-A-build-42",
  "common_headers": [
    {"name": "platform.h", "content": "#define BASE_CLK 100000000\n"}
  ],
  "board_headers": [
    {"name": "board.h",
     "content": "#define BOARD_ID (uint16_t)7\n#define CORE_CLK BASE_CLK / 2\n"}
  ]
}
```

成功响应（200）：

```json
{
  "status": "ok",
  "cache_status": "miss",
  "request_id": "pipeline-A-build-42",
  "cache_key": "98473f21…",
  "object_name": "firmware_target.o",
  "object_size": 1256,
  "object_sha256": "7efac70b…",
  "reused": false,
  "effective_headers": [{"group": "board", "name": "board.h", "content": "…"}],
  "diagnostics": null,
  "gcc_command": ["gcc", "-std=c11", "..."]
}
```

`cache_status` 取值：`miss`（实际编译）、`hit`（命中已有产物）、
`concurrent_dedup`（等价请求正在编译，等待后复用）。

其它端点：

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查 |
| GET | `/objects/{cache_key}/download` | 下载实际编出的 ELF 可重定位目标文件 |
| GET | `/cache/entries` | 列出当前缓存条目及对象哈希/大小 |

错误：

- 头文件超出受限子集 → 422，`detail` 为原因说明；
- GCC 编译失败 → 422，`detail.error=compilation_failed`，带 `diagnostics`
  （完整 gcc 命令、退出码、stdout/stderr）。

## 运行示例

```bash
# 服务启动后：
python examples/api_demo.py
# 或
./examples/curl_demo.sh
```

示例覆盖：冷/热编译、板卡盖同名通用且旧产物继续命中、按名引用、受限子集
拒绝、GCC 失败诊断与产物保留、对象下载与符号查看。

## 自测

```bash
pip install -r requirements-dev.txt
python -m pytest -q
```

## 配置项（环境变量）

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `CC_CACHE_ROOT` | `/data/cache` | 内容寻址产物根目录 |
| `CC_WORK_ROOT` | `/data/work` | 每次构建的私有临时目录 |
| `CC_GCC_BIN` | `gcc` | GCC 可执行文件（也参与缓存键） |
| `CC_MAX_PARALLEL_BUILDS` | `4` | 不同键的并行构建上限 |
| `CC_BUILD_DELAY` | `0` | 测试用构建延时（秒），用于放大竞态窗口 |
