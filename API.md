# HTTP API 契约（v1）

- Base URL：`http://<host>:8000`（Docker Compose 同时发布宿主 `8080 → 8000`）。
- 所有请求/响应均为 `application/json; charset=utf-8`；服务端另发 `Access-Control-Allow-Origin: *` 并响应 `OPTIONS` 预检。
- 坐标 `x` 为列、`y` 为行，闭区间取值 `0..127`；档码为整数 `0..255`，其中 `0` 表示拔除（置空），`1..255` 为颗粒分档码。
- 时间戳字段 `created_at/terminal_at/ts` 为毫秒 Unix 时间。

## 通用错误

```json
{ "ok": false, "error": "ERROR_CODE", "message": "人类可读说明", "...details": "..." }
```

| HTTP | error code | 含义 |
| --- | --- | --- |
| 400 | `BAD_JSON` / `BAD_BATCH` / `EMPTY_BATCH` / `BAD_CHANGE` / `BAD_COORDINATE` / `BAD_GRADE` | 请求体或改动项非法 |
| 400 | `OUT_OF_RANGE` | 坐标超出 0..127（整批拒收，details.out_of_range） |
| 400 | `DUPLICATE_COORDINATE` | 同一批次内坐标重复（整批拒收，details.duplicates） |
| 400 | `BAD_RECT` / `RECT_OUT_OF_RANGE` | 矩形参数非法或越界 |
| 404 | `ORDER_NOT_FOUND` / `NOT_FOUND` | 订单或路由不存在 |
| 409 | `EMPTY_ORDER` | 空单（无暂存）拒合 |
| 409 | `MERGE_CONFLICT` | 合入冲突，整单拒绝（details.conflicts） |
| 409 | `ORDER_NOT_ACTIVE` / `ORDER_VOIDED` / `ORDER_MERGED` | 订单状态不允许该操作 |
| 410 | `VERSION_PURGED` | 请求的历史版号已被压实清退，无法下载 |
| 413 | `PAYLOAD_TOO_LARGE` | 请求体/扫描包过大 |
| 400 | `TIFF_BAD_HEADER` / `TIFF_NO_PAGES` / `TIFF_IFD_CYCLE` / `TIFF_TRUNCATED` / `TIFF_BAD_SPEC` / `TIFF_BAD_COMPRESSION` / `TIFF_STRIP_LENGTH_MISMATCH` / `TIFF_PACKBITS_TRUNCATED` / `TIFF_DECOMPRESS_LIMIT` / `TIFF_ALL_ZERO` | 扫描包整件拒收，details 含 0 起 `page` 与绝对字节 `offset` |
| 400 | `BAD_DECOMPRESS_CAP` / `DECOMPRESS_CAP_TOO_LARGE` / `BAD_WATER_MARK` / `BAD_VERSION` / `VERSION_OUT_OF_RANGE` | 解压上限/水位/版号参数非法 |
| 409 | `WATER_MARK_REGRESSION` | 水位只能单调上调 |
| 400 | `WATER_MARK_AHEAD` | 水位高于当前版号 |
| 500 | `INTERNAL` | 服务内部错误 |

所有校验失败都**不会**改变底图或订单暂存。

---

## GET /healthz

健康检查。

```json
{ "ok": true, "service": "wafer-inspect", "version": 3 }
```

## GET /api （或 /api/help、/api/docs）

端点索引。

## GET /api/status （别名 /api/state、/api/overview、/api/stats）

页面顶栏数据源：版号、在途单、持久卷字节数与全部订单摘要。

```json
{
  "ok": true,
  "grid_size": 128,
  "max_grade": 255,
  "version": 3,
  "base_version": 3,
  "order_count": 4,
  "active_order_count": 1,
  "in_flight_count": 1,
  "active_orders": [ { "id": "O-0003", "status": "active", "base_version": 0,
                       "staged_count": 2, "batch_count": 2, "merged_version": null } ],
  "in_flight_orders": [ /* 同 active_orders */ ],
  "orders": [ /* 全部订单摘要，含 merged/voided */ ],
  "volume_bytes": 109747,
  "snapshot_bytes": 109747,
  "wal_bytes": 0,
  "compacting": false,
  "data_dir": "/data"
}
```

`volume_bytes` 为持久卷数据目录内全部文件字节之和（`snapshot.bin` + `wal.log` + 临时文件）。

## GET /api/version

```json
{ "ok": true, "version": 3, "base_version": 3 }
```

## POST /api/orders

开一张在途单，绑定当前底图版号。请求体可为 `{}`。返回 **201**：

```json
{ "ok": true, "order": {
  "id": "O-0001", "order_id": "O-0001", "status": "active",
  "base_version": 0, "opening_version": 0,
  "staged_count": 0, "batch_count": 0,
  "created_at": 1796830332424, "merged_version": null, "terminal_at": null,
  "staged": [], "changes": []
} }
```

订单号为进程内持久单调序号 `O-0001`、`O-0002`…（重启后由快照/WAL 继续）。

## GET /api/orders?status=active

```json
{ "ok": true, "orders": [ /* 订单摘要 */ ], "count": 1 }
```

## GET /api/orders/{id}

订单明细，含按坐标排序的最终暂存项（同单多次暂存后每坐标只保留最新值）：

```json
{ "ok": true, "order": {
  "id": "O-0001", "status": "active", "base_version": 0,
  "batch_count": 2, "staged_count": 3,
  "merged_version": null,
  "staged": [
    { "x": 0, "y": 0, "index": 0, "value": 9, "grade": 9 },
    { "x": 5, "y": 5, "index": 690, "value": 0, "grade": 0 },
    { "x": 127, "y": 127, "index": 16383, "value": 255, "grade": 255 }
  ],
  "changes": [ /* 同 staged */ ]
} }
```

## POST /api/orders/{id}/stage （别名 /staging、/batches、/batch、/changes、/edits）

分批暂存**一个原子批次**。请求体：

```json
{
  "batch_id": "可选幂等键，重复提交同键返回首次结果且不重复计数",
  "changes": [
    { "x": 1, "y": 2, "v": 7 },
    { "x": 3, "y": 4, "grade": 100 },
    { "col": 10, "row": 10, "code": 0 },
    [12, 12, 255],
    { "x": 20, "y": 20, "op": "remove" }
  ]
}
```

兼容字段：坐标键 `x/col/c/column/X`、`y/row/r/line/Y`；档码键 `v/value/grade/code/level/g/val`；
批次数组键 `changes/items/ops/operations/edits/batch/coordinates`；
也接受裸数组 `[...]` 作为请求体。档码 `0` 或 `op:"remove|erase|clear|delete|rm|拔除|置空|清除|清空"` 表示拔除置空。

成功（200）：

```json
{ "ok": true, "idempotent": false, "order_id": "O-0001",
  "batch_id": "b-...", "accepted": 3, "staged_count": 3, "batch_count": 1,
  "order": { /* 订单摘要 */ } }
```

规则：

- `changes` 必须是非空数组；每项坐标整数且在 0..127，档码整数 0..255（布尔/浮点非整/字符串拒绝）。
- 批次内同一坐标出现多次 → `400 DUPLICATE_COORDINATE`，整批不生效。
- 任一坐标越界 → `400 OUT_OF_RANGE`，整批不生效。
- 已合入/已作废订单暂存 → `409 ORDER_NOT_ACTIVE`。
- 同一订单对同一坐标的后续暂存覆盖先前暂存值（含设档↔拔除）。

## POST /api/orders/{id}/merge

原子合入。请求体可空（`{}`）。

**成功（200，首次合入）：**

```json
{ "ok": true, "idempotent": false, "order_id": "O-0001",
  "status": "merged", "version": 1, "merged_version": 1,
  "applied_coordinates": 3 }
```

底图版本号 +1；本单全部暂存坐标（设档或拔除）原子写入，且每个被改坐标的
“最后改版号”记为新版本。

**重复提交（重提）：** 订单已合入时再次调用返回**原始版号**，不递增版本、不重复应用：

```json
{ "ok": true, "idempotent": true, "already_merged": true,
  "order_id": "O-0001", "status": "merged", "version": 1, "merged_version": 1 }
```

**空单：** `409 EMPTY_ORDER`。

**冲突：** 对本单每个暂存坐标，若该坐标在本单开单基线版号之后被**其他已合入订单**
设档或拔除过（`coord_last_version[c] > order.base_version`），整单拒绝：

```json
HTTP 409
{
  "ok": false,
  "error": "MERGE_CONFLICT",
  "message": "订单 O-0002 基线（版号 0）之后，有他单改过本单的 1 个坐标，整单拒合；底图未变，该单仍可查询或作废",
  "order_id": "O-0002",
  "base_version": 0,
  "current_version": 1,
  "conflict_count": 1,
  "conflicts": [
    { "x": 1, "y": 1, "version": 1, "last_version": 1,
      "last_modified_version": 1, "last_order_id": "O-0001" }
  ],
  "conflict_coordinates": [ { "x": 1, "y": 1 } ]
}
```

冲突时底图与版号不变；订单仍为 `active`，可继续查询、追加暂存后再次合入，或作废。

**已作废单合入：** `409 ORDER_VOIDED`。

## POST /api/orders/{id}/void （别名 /cancel）

作废在途单（幂等）。成功：

```json
{ "ok": true, "idempotent": false, "order": { "id": "O-0002", "status": "voided", ... } }
```

对已作废单重复调用返回 `idempotent:true` 与当前摘要；对已合入单返回 `409 ORDER_MERGED`。
作废状态写入持久卷，重启后仍为作废，不会重新出现在在途列表。

## GET /api/map/rect （别名 /api/map、/api/grid、/api/grid/rect、/api/rect、/api/base/rect、/api/map/rectangle）

查询**底图当前已提交时点**的闭区间矩形。参数（query）：

- `x1,y1,x2,y2`（主契约）；兼容 `min_x/min_y/max_x/max_y`、`left/top/right/bottom`、
  `x,y,width/height|w,h`；端点颠倒自动归一化；缺省为整幅 `0,0,127,127`。

```json
{
  "ok": true, "scope": "base", "order_id": null,
  "version": 1, "base_version": 1,
  "x1": 0, "y1": 0, "x2": 3, "y2": 3,
  "width": 4, "height": 4, "total": 16,
  "values": [ [0, 7, 0, 0], [0, 0, 0, 0], [0, 0, 100, 0], [0, 0, 0, 0] ],
  "counts": { "0": 14, "7": 1, "100": 1 },
  "grade_counts": [
    { "grade": 0, "code": 0, "count": 14 },
    { "grade": 7, "code": 7, "count": 1 },
    { "grade": 100, "code": 100, "count": 1 }
  ]
}
```

`values[y][x]` 为矩形内逐格档码；`counts` 键为档码字符串（仅出现的档位）；
`grade_counts` 按档码升序（含 0 空档）。

## GET /api/orders/{id}/rect （别名 /view、/map、/grid、/rectangle、/detail-rect）

查询**该在途单同一时点状态**：开单时冻结的基线网格叠加本单全部暂存（每坐标最新值）。
不受其他订单合入、当前底图版号或压实影响。参数同上。响应额外包含
`scope:"order"`、`order_id`、`version`/`base_version`（= 开单版号）、`status`、`staged_count`，
以及同样的 `values/counts/grade_counts`。

订单非 `active` 时返回 `409 ORDER_NOT_ACTIVE`；不存在返回 `404 ORDER_NOT_FOUND`。

## POST /api/query

通用矩形查询，便于单端点集成：

```json
{ "scope": "order", "order_id": "O-0001", "rect": [0, 0, 127, 127] }
```

`scope` 为 `base`（默认）或 `order`（别名 `order_detail/in_flight/ticket`）；
矩形可用 `rect:[x1,y1,x2,y2]` 或平铺的 `x1,y1,x2,y2` 等字段。响应与上面两个 rect 端点一致。

## POST /api/compact （别名 /api/compaction、/api/maintenance/compact、/api/storage/compact、/api/volume/compact）

在线压实持久卷：生成 CRC 快照并原子替换、截断 WAL。压实期间服务继续处理读写
（请求在同一把状态锁上短暂排队，快照约百 KiB，临界区毫秒级）。

```json
{
  "ok": true, "compacted": true,
  "volume_bytes_before": 756,
  "volume_bytes": 109747,
  "volume_bytes_after": 109747,
  "snapshot_bytes": 109747,
  "wal_bytes": 0,
  "version": 1,
  "active_order_count": 0
}
```

无在途单时压实后 `volume_bytes <= 1048576`（1 MiB）。压实不改变任何领域状态与版号。

## POST /api/orders/{id}/tiff （别名 /scan、/scans、/tiff-scan、/scanner、/upload）

接收检视/分选机交接的**多页 TIFF 6.0 扫描包**（二进制 `application/octet-stream` 或
`image/tiff`，请求体即文件字节，非 JSON）。规格：

- 每页恰好 128×128、8 位灰度、单通道（`SamplesPerPixel=1`），光度解释 0/1；
- 字节序 II 或 MM；每页一个 IFD，由 next-IFD 指针串联；
- 压缩仅接受 `1`（原始）或 `32773`（PackBits）；像素 0～255 即档码。

查询参数 `decompress_cap`（也可用请求头 `X-Decompress-Cap`）设置**解压字节上限**，
缺省 16 MiB、服务端硬上限 64 MiB。服务端把请求体流式假脱机到数据卷临时文件后，
以绝对偏移 `pread` 逐页解析，额外内存不随页数增长。

叠加规则（按 IFD 序，作为单批暂存）：

- 像素 `1..255` 覆盖同坐标的前页及该单原有暂存；像素 `0` 表示未测，跳过不清空；
- 全部页面均为 0（无任何实测档码）→ `400 TIFF_ALL_ZERO`，整件拒收；
- 坏头、IFD 成环、越界截断、规格/压缩不符、条带解压长度失配、解压超限 →
  整件拒收，错误体带 **0 起页号 `page` 与绝对字节位置 `offset`**，原单暂存与底图不变。

成功（200）：

```json
{
  "ok": true, "source": "tiff", "order_id": "O-0001",
  "pages": 3, "pages_with_grades": 2, "endian": "II",
  "compression": 32773, "decompressed_bytes": 49152,
  "accepted": 12, "new_cells": 9,
  "staged_count": 12, "batch_count": 1, "order": { "...订单摘要": "" }
}
```

拒收错误例：

```json
{ "ok": false, "error": "TIFF_IFD_CYCLE",
  "message": "IFD 成环：页 2 的 IFD 偏移 240 已出现过",
  "order_id": "O-0001", "page": 2, "offset": 240 }
```

## GET /api/retention （别名 /api/retention/status、/api/versions、/api/archive）

历史版留存状态：

```json
{
  "ok": true, "water_mark": 2, "current_version": 5,
  "retained_low": 2, "retained_versions": [2, 3, 4, 5],
  "retained_count": 4, "active_downloads": 1,
  "leases": [ { "lease_id": "D-000001", "from_version": 2,
                "to_version": 4, "pages": 3 } ]
}
```

## POST /api/retention/water-mark （别名 /watermark、/api/water-mark）

单调上调留存水位（最低留存版号）。请求体 `{"water_mark": 3}`（兼容 `watermark/mark/version/to`）。

- 水位只能上调：下调返回 `409 WATER_MARK_REGRESSION`；
- 不得高于当前版号：`400 WATER_MARK_AHEAD`；相同值幂等返回 `idempotent:true`；
- 上调本身不立即删档，旧版在下次 `POST /api/compact` 时清退（在途下载钉住的版号除外）。

## GET /api/retention/download?from=&to= （别名 /stream、/api/archive/download、/api/download）

按**闭区间版号**流式下载多页 PackBits TIFF：区间内每个留存版号对应一页，逐页输出该版号
留存底图的 PackBits 条带。响应 `Content-Type: image/tiff`，并带头
`X-Retained-From/X-Retained-To/X-Retained-Pages/X-Lease-Id`。

- 区间端点颠倒自动归一化；越界 → `400 VERSION_OUT_OF_RANGE`；
- 区间含已清退版号 → `410 VERSION_PURGED`（details 给 `purged_versions` 与当前留存版号）；
- 下载开始即注册**租约**钉住所含版号；期间并发合入、调水位、压实都不会删除这些帧，
  传完释放租约后，下一次压实才清退旧版；
- 服务端按 64 KiB 分块 `pread` 流式输出，下载额外内存与页数无关。

---

## 持久化文件（容器 `/data`，宿主命名卷 `wafer-inspect-data`）

| 文件 | 说明 |
| --- | --- |
| `wal.log` | 追加式帧事件日志（`GSBW` 帧，CRC32）；每个已确认操作一帧并 fsync |
| `snapshot.bin` | 压实快照（`GSBS` 帧 + CRC + JSON）：当前网格、水位、每坐标最后改版号/改单、订单状态（活跃单含基线与暂存） |
| `snapshot.bin.tmp` | 压实临时文件，发布后原子 rename；启动时若残留直接清理 |
| `archives.bin` | 历史版 PackBits 留存归档（`GSBA` 帧：版号 + 16 KiB 解压长 + PackBits 载荷 + CRC32），每版一帧、追加 fsync；压实时按水位/租约流式重写清退 |
| `archives.bin.tmp` | 归档重写临时文件，原子 rename 发布；启动残留即清理 |

恢复规则：快照 + 序号过滤重放 WAL 新帧；残缺/坏 CRC 尾帧截断丢弃；
归档扫描剥离损坏尾帧、丢弃超前于已提交版号的孤儿帧并自愈缺失的当前版帧；
进程被 SIGKILL / 容器重启 / 多次重启后，所有已成功响应的状态保留，
未确认的半批不出现，已拔除格保持空，已作废单不复活，已清退版号不恢复。
