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

## 后台编译作业（CI 断线重连场景）

CI 可以在收到受理回执后断开 HTTP 连接，稍后凭自定作业号取回结果。

1. `POST /jobs`：CI 自定 `job_id` 并提交两组头文件。服务先做受限子集校验，
   再把作业记录（含提交内容校验和 `submission_checksum`、缓存键）**原子持久化**，
   落盘成功才返回 `202` 并开始排队；持久化失败返回 500 `registration_failed`，
   绝不会启动编译。
2. 同号重送：提交内容逐字节一致 → `202` 且 `status=resubmitted`，沿用原作业；
   内容有变 → `409 job_conflict`。冲突判定基于提交内容校验和（保留两组头文件的
   原始分组与顺序），**即使合并后的缓存键完全相同也报冲突**。
3. 同键共享：后台作业按缓存键去重——同一键尚未结束的构建只跑一次，期间到达的
   同键作业共享该构建及其成败；构建失败结束后去重关系解除，**新的作业号可以对
   同一键再次发起编译**。构建成功后产物进入共享缓存，之后的新号直接复用、不再
   调 GCC。
4. 后台作业与 `POST /compile` 共用同一套缓存、每键锁和 GCC 并行名额
   （`CC_MAX_PARALLEL_BUILDS`）。作业状态 `queued → running → succeeded/failed`，
   **只有真正取得 GCC 线程池名额才会变成 `running`**（名额占满时一直是
   `queued`）。
5. `GET /jobs/{job_id}` 查询排队、运行及终态：
   - `succeeded`：给 `download_url`（下载键即缓存键）、对象 sha256/大小、
     生效头文件摘要与 gcc 命令；
   - `failed`：给完整 GCC 诊断（命令、退出码、stdout/stderr），不产生产物。
   另提供 `GET /jobs` 列出全部作业。
6. 单进程持久化：作业记录位于独立数据卷 `CC_JOB_ROOT`，每次状态迁移都先
   fsync + 原子替换落盘。容器带卷重启后：
   - 已结束作业（成功/失败）记录与结果保持不变，已发布产物直接复用；
   - 未完成作业（重启前的 `queued`/`running`）启动时自动重新排队并接续编译，
     已在缓存卷上的产物会被直接命中，不重复编译。

## 目录结构

```
src/cc_cache/
  config.py            环境变量配置（缓存/工作/作业目录、GCC 参数、并行度）
  models.py            请求模型与头文件受限子集校验
  cache.py             合并、缓存键、每键锁、线程池、GCC 调用与原子提交
  jobs.py              后台作业登记、同键构建共享、持久化与重启接续
  app.py               FastAPI 路由
  target/
    firmware_target.c  内置 C 目标（固定源码）
    _cc_inttypes.h     freestanding 定宽整型 shim
tests/                 pytest 用例（校验/引擎/HTTP 端到端/后台作业）
examples/
  api_demo.py          /compile 纯标准库的可运行 API 示例
  curl_demo.sh         /compile curl 版示例
  job_api_demo.py      /jobs 后台作业纯标准库可运行示例（重送/冲突/共享/失败）
  job_curl_demo.sh     /jobs curl 版示例
  request.json, job_request.json  示例请求体
Dockerfile, docker-compose.yml
```

## 用 Docker Compose 启动

```bash
docker compose up --build
# 服务监听 http://127.0.0.1:8000
# 缓存、工作目录与作业登记分别位于三个命名卷，容器重启后保持持久
```

## 本地直接运行（无 Docker 时）

```bash
pip install -r requirements.txt
export PYTHONPATH=src
export CC_CACHE_ROOT=./.data/cache CC_WORK_ROOT=./.data/work CC_JOB_ROOT=./.data/jobs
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
| POST | `/jobs` | 提交后台编译作业（CI 自定 `job_id`），成功登记返回 202 |
| GET | `/jobs/{job_id}` | 查询作业排队/运行/终态与结果或完整诊断 |
| GET | `/jobs` | 列出全部已登记作业 |

### 后台作业 API

`POST /jobs` 请求体（与 `/compile` 的头文件规则完全一致，另加 `job_id`）：

```json
{
  "job_id": "ci-run-2026-12-04-0007",
  "common_headers": [
    {"name": "platform.h", "content": "#define BASE_CLK 100000000\n"}
  ],
  "board_headers": [
    {"name": "board.h", "content": "#define BOARD_ID (uint16_t)7\n"}
  ]
}
```

受理回执（202，登记已落盘；`status` 为 `accepted` 或同号原样重送的
`resubmitted`）：

```json
{
  "status": "accepted",
  "job_id": "ci-run-2026-12-04-0007",
  "state": "queued",
  "cache_key": "98473f21…",
  "submission_checksum": "1d2c…（对提交字节的 sha256，冲突判定依据）"
}
```

`GET /jobs/{job_id}` 终态响应：

```json
{
  "job_id": "ci-run-2026-12-04-0007",
  "state": "succeeded",
  "cache_key": "98473f21…",
  "submission_checksum": "1d2c…",
  "submitted_at": "2026-12-04T09:00:00.000Z",
  "started_at":   "2026-12-04T09:00:00.120Z",
  "finished_at":  "2026-12-04T09:00:01.430Z",
  "result": {
    "download_url": "/objects/98473f21…/download",
    "cache_key": "98473f21…",
    "object_name": "firmware_target.o",
    "object_size": 1256,
    "object_sha256": "7efac70b…",
    "effective_headers": [{"group": "board", "name": "board.h", "content": "…"}],
    "gcc_command": ["gcc", "-std=c11", "..."],
    "diagnostics": null
  }
}
```

失败时 `state="failed"`，`result.diagnostics` 为完整 GCC 诊断（命令行、
退出码、stdout/stderr），且不产生缓存条目。错误码：

- 头文件/作业号非法 → 422；
- 同号内容变更 → 409 `job_conflict`（缓存键相同也冲突）；
- 作业号不存在 → 404 `job_not_found`；
- 登记落盘失败 → 500 `registration_failed`（不会启动编译）。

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

# 后台作业 API（提交/轮询/重送/冲突/同键共享/失败重试）：
python examples/job_api_demo.py
# 或
./examples/job_curl_demo.sh
```

示例覆盖：冷/热编译、板卡盖同名通用且旧产物继续命中、按名引用、受限子集
拒绝、GCC 失败诊断与产物保留、对象下载与符号查看；后台作业的受理回执与
轮询、同号原样重送、同键异内容冲突（含缓存键相同的情形）、同键作业共享
一次构建、失败后新号再编。

## 自测

```bash
pip install -r requirements-dev.txt
python -m pytest -q
```

## 配置项（环境变量）

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `CC_CACHE_ROOT` | `/data/cache` | 内容寻址产物根目录（数据卷） |
| `CC_WORK_ROOT` | `/data/work` | 每次构建的私有临时目录（数据卷） |
| `CC_JOB_ROOT` | `/data/jobs` | 后台作业持久化登记目录（独立数据卷） |
| `CC_GCC_BIN` | `gcc` | GCC 可执行文件（也参与缓存键） |
| `CC_MAX_PARALLEL_BUILDS` | `4` | 不同键的并行构建上限（/compile 与 /jobs 共用） |
| `CC_BUILD_DELAY` | `0` | 测试用构建延时（秒），用于放大竞态窗口 |
