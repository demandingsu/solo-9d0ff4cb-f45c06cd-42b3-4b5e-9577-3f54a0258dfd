# 单卷虚拟磁带服务

档案员分批取回文件所用的单卷磁带库服务。核心是一个可持久化的卷：有序编号的文件
（从 1 开始）、可追加批次、可从指定序号替换旧带尾，以及带“回执”的增量取回。

无需任何第三方依赖：Python 3.10+ 标准库（`http.server` + `sqlite3`），Docker
镜像基于 `python:3.12-slim`。

## 启动

```bash
docker compose up --build          # http://localhost:8000
# 或直接跑：
python3 -m tape.server --volume data/volume.db --port 8000
```

卷数据保存在 Compose 命名卷 `tape-data`（容器内 `/data/volume.db`）；容器重启或
`docker compose down` 后数据仍在，`down -v` 才会清除。

## 接口

所有接口接受 JSON 请求体，也接受查询字符串 / GET；路径别名与 `/api`、`/api/v1`
前缀均可使用（见 `tape/server.py` 顶部常量）。

### 追加

```bash
curl -s localhost:8000/append -H 'content-type: application/json' -d '{
  "files": [
    {"name": "one.txt",   "content": "first"},
    {"name": "two.txt",   "content": "second"}
  ]
}'
# {"ok":true,"head_seq":2,"generation":1,"first_seq":1,"count":2}
```

`files` 也可是 `{"one.txt": "first", "two.txt": "second"}`、单个文件对象、或 JSON
字符串；每项支持 `name`/`filename` 与 `content`/`data`/`text`/`content_base64`。
文件名不得含 `/` 或 NUL。

### 从指定序号替换旧带尾

```bash
curl -s localhost:8000/replace -H 'content-type: application/json' -d '{
  "from_seq": 2,
  "files": [{"name": "two.txt", "content": "REWRITTEN"}]
}'
```

序号 2 及之后（含同名文件）全部作废，由新批次顶替；`files` 为空即截断到
`from_seq - 1`。`from_seq = head_seq + 1` 等价于追加。

### 分批取回

首次从卷首读，不带回执：

```bash
curl -s 'localhost:8000/retrieve?limit=2'
```

之后每次都带上上一次响应里的 `receipt`：

```bash
curl -s 'localhost:8000/retrieve?limit=2&receipt=<receipt>'
```

响应字段：

| 字段 | 含义 |
| --- | --- |
| `retention` | **本地可保留的前缀件数**（本次返回批次之前的连续有效文件数） |
| `next_seq` | 本批第一件的卷内序号；与 `retention + 1` 一致 |
| `files` | 本次取回的文件（`seq`、`name`、`content`、`data`、`content_base64`、`size`） |
| `receipt` | 新回执，供下次取回使用 |
| `head_seq` / `generation` | 取回开始时的卷尾序号 / 卷代数 |

行为：

* 若两次取回之间只做了追加，则接着上次的位置继续读。
* 若已读部分被覆写过（含“同名同位置、内容不同或相同”的情况），从**最靠前的
  覆写序号**重读；`retention` 即该位置之前仍然有效的前缀件数。
* 若卷被截断，截断点同样视为覆写位置。
* 取回数超过卷尾时返回空批次，回执继续可用。

### 其他

```bash
curl -s localhost:8000/state     # {"ok":true,"status":"ready","head_seq":..,"generation":..}
curl -s -X POST localhost:8000/format   # 清空卷（测试/演示用）
```

错误统一为 `{"ok":false,"error":{"code":...,"message":...}}`：请求非法 `400`，
回执未知 `404`，卷异常 `409`。

## 一致性与崩溃语义

* **已确认的写入必留**：写入在一个 SQLite 事务内完成（WAL + `synchronous=FULL`），
  事务提交后才返回成功响应；提交即持久。
* **未确认的一批要么全生效、要么维持写前卷面**：硬停（SIGKILL）时事务要么整体回滚，
  要么已经整体提交，不存在写了一半的卷。
* **写带途中强停，旧回执仍可用**：回执与卷数据同库持久化，重启后照常使用。
* **取回途中被覆写**：取回开始时就原子地确定“本批内容 + 新回执”并释放锁；此后
  即使覆写完成，返回批次与回执仍以取回开始时的卷面为准。

## 测试

```bash
python3 -m unittest discover -s tests -v
```

覆盖：增量读取、追加续读、覆写回退（同名文件）、截断、批次原子性、硬停/重启、
以及取回与并发覆写交叉。`tests/test_server.py` 的 `RestartTests` 会真实拉起子进程
并用 SIGKILL 验证持久性。
