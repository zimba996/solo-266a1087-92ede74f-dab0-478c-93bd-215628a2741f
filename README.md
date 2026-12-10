# 晶圆中测 · 多工位同时抽检协同台

面向 128×128（坐标 0～127）晶圆底图的多单快照暂存、冲突合入与持久卷在线压实网页服务。
Python 标准库实现，**无第三方依赖**；前端为原生 HTML/CSS/JS（无构建、无 CDN）。

## 需求对照

| 需求 | 实现 |
| --- | --- |
| 底图初始 0 版全空，颗粒分档码 1～255 | `Store` 初始 `version=0`、16384 格全 0；档码校验 0（拔除置空）～255 |
| 多张绑定开单版号的在途单 | `POST /api/orders` 开单，记录 `base_version`；页面可同时开多张 |
| 分批暂存（设档/拔除置空），越界或批内坐标重复整批拒收，同单覆盖 | `POST /api/orders/{id}/stage`；单帧原子批次，逐坐标覆盖 |
| 作废 | `POST /api/orders/{id}/void`，作废状态持久化、不复活 |
| 闭区间矩形查底图/在途单明细 + 各档计数，同一时点 | `GET /api/map/rect`、`GET /api/orders/{id}/rect`；订单视图=开单冻结基线+本单暂存 |
| 在途单不受他单合入与压实影响 | 每张活跃单保存开单时 16 KiB 基线快照，视图永远由该基线叠加本单暂存构成 |
| 空单拒合 | 暂存为空的订单合入返回 `409 EMPTY_ORDER` |
| 合入冲突整单拒绝，报冲突坐标及最后改它的版号 | 按坐标记录最后合入版号；`coord_ver[c] > base_version` 即冲突，`409 MERGE_CONFLICT` 带 `conflicts[{x,y,last_version,last_order_id}]` |
| 否则原子合入、递增版号；重提返回原版号 | 单事件原子提交；已合入单重复合入返回原 `merged_version`（`idempotent:true`），版号不二次递增 |
| 页面显示版号、在途单、持久卷字节数，可在线压实且读写照常 | 顶栏实时显示；`POST /api/compact` 快照+WAL 截断，临界区极短，HTTP 线程并发服务 |
| 无在途单时压实后卷占用 ≤ 1 MiB | 紧凑快照（网格 16 KiB + 坐标版号 64 KiB + 订单索引）实测约 107 KiB |
| 崩溃/残缺数据下已确认状态保留、不露半批、拔除项与作废单不复活 | 每事件一帧 CRC + fsync 的 WAL；压实走 tmp→fsync→原子 rename→截断 WAL；启动校验并丢弃 torn tail；快照 CRC 校验；多次重启已测 |
| 多页 TIFF 6.0 扫描包交接（128×128 单通道 8 位灰度，II/MM，压缩 1/32773） | `app/tiffio.py` 纯标准库解析/构建；`POST /api/orders/{id}/tiff`，流式假脱机 + 绝对偏移 pread，额外内存不随页数增长 |
| 网页与接口可设解压字节上限 | `decompress_cap` 查询参数 / `X-Decompress-Cap` 头（缺省 16 MiB，硬上限 64 MiB） |
| 按 IFD 序叠为单批；1～255 覆盖前页及原暂存，0 未测跳过，全 0 拒收 | 解析器逐页叠加到稀疏 overlay，整包成功才原子提交；`TIFF_ALL_ZERO` 整件拒收 |
| 坏头/IFD 成环/越界截断/规格或压缩不符/解压失配/超限→报 0 起页号与字节位置，整件拒收、底图不变、进程存活 | 所有 `TIFF_*` 错误带 `page`（0 起）与绝对 `offset`；overlay 复制保证拒收零副作用；异常不逃逸 HTTP 边界 |
| 历史版留存、页面展示 0 起最低留存版、水位单调上调 | `archives.bin` PackBits 帧归档；`GET /api/retention`；`POST /api/retention/water-mark` 只升不降 |
| 闭区间版号流式下载逐页留存底图 PackBits 包，清退版报错 | `GET /api/retention/download?from=&to=` 返回多页 TIFF；已清退版 `410 VERSION_PURGED` |
| 在途下载跨并发合入/调水位/压实完整输出，旧版传完随压实清退 | 下载租约钉住版号；压实保留租约下限内帧，租约结束后下次压实清退 |
| 无在途单与下载且水位达当前版时压实卷 ≤ 1 MiB | 紧凑快照 + 仅留存当前版 PackBits 帧，实测远小于 1 MiB |
| 强停单次/多次重启，确认状态保留，清退版与作废单不恢复 | 归档 torn-tail 剥离、孤儿帧丢弃、当前版自愈；WAL/快照/归档三重恢复，真实 SIGKILL 子进程测试 |
| Docker Compose 启动 | `docker compose up --build`，命名卷 `wafer-inspect-data` 挂 `/data` |

## 快速开始（Docker Compose，推荐）

```bash
cd /workspace
docker compose up --build -d
# 打开 http://localhost:8000/   （同时映射了宿主 8080 -> 容器 8000）
docker compose logs -f wafer-inspect
```

数据保存在 Docker 命名卷 `wafer-inspect-data`（容器内 `/data`，含 `snapshot.bin` 与 `wal.log`）。
- `docker compose restart` 或 `docker compose down` 后再 `up`（不加 `-v`）：数据保留并自动恢复。
- `docker compose down -v` 会删除持久卷（仅用于彻底重置）。

## 本地直接运行（无需 Docker、无依赖）

```bash
python3 app/server.py --host 0.0.0.0 --port 8000 --data-dir ./data
# 或：DATA_DIR=./data PORT=8000 python3 -m app.server
```

然后浏览器访问 <http://localhost:8000/>。

## 页面功能

- 顶栏：**底图版号**、**在途单数**、**持久卷字节数**（原始字节 + 可读单位）、**在线压实**按钮、自动刷新。
- 左栏：128×128 像素画布（按档码着色，0 为深色空底）；鼠标点击/拖拽把改动加入“待提交批次”，选择“设档（1～255）”或“拔除置空（0）”；
  另有矩形整批录入与 `x,y,档码` 文本批次；闭区间矩形查询底图或选中单，返回各档计数并在画布框选。
- 右栏：开新单、订单卡片（开单版号、暂存格数、批次数、状态、查看/合入/作废）、订单明细与暂存坐标表、冲突报告（坐标 + 最后改版号 + 最后改单）、操作日志。

## HTTP API 摘要

完整契约见 [API.md](API.md)。所有响应为 JSON；错误体形如
`{"ok":false,"error":"CODE","message":"...", ...details}`。

```
GET  /healthz
GET  /api/status                         # 版号 / 在途单 / 卷字节数 / 全部订单
POST /api/orders                         # 开单，返回 {order:{id,base_version,...}}
GET  /api/orders                         # 订单列表（?status=active）
GET  /api/orders/{id}                    # 订单明细 + 暂存坐标
POST /api/orders/{id}/stage              # 分批暂存 {"changes":[{x,y,v|grade|value},...]}
POST /api/orders/{id}/tiff               # 多页 TIFF 扫描包（二进制，?decompress_cap=）
POST /api/orders/{id}/merge              # 原子合入（重复提交幂等返回原版号）
POST /api/orders/{id}/void               # 作废（幂等）
GET  /api/orders/{id}/rect?x1=&y1=&x2=&y2=   # 该单时点矩形 + 各档计数
GET  /api/map/rect?x1=&y1=&x2=&y2=           # 底图时点矩形 + 各档计数
POST /api/query                          # 通用查询 {"scope":"base|order","order_id":...,"x1":...}
GET  /api/retention                      # 水位 / 留存版号 / 在途下载租约
POST /api/retention/water-mark           # 单调上调留存水位 {"water_mark":n}
GET  /api/retention/download?from=&to=   # 闭区间版号流式下载多页 PackBits TIFF
POST /api/compact                        # 在线压实（含归档清退）
GET  /api                               # 端点索引
```

## 测试

```bash
# 全套后端/HTTP/并发/内存/崩溃恢复测试（标准库 unittest）
python3 -m unittest discover -s tests -p 'test_*.py'

# 真实子进程 SIGKILL + 同卷多次重启恢复（包含 torn WAL/归档注入）
python3 -m unittest tests.test_restart_subprocess tests.test_tiff_restart -v

# 可选：jsdom 驱动真实页面的端到端冒烟（需先在 /tmp/jsdom-smoke 安装 jsdom）
node scripts/jsdom_smoke.cjs
```

测试覆盖：全部领域规则、批校验、冲突报告、幂等合入、订单时点隔离、压实体积、
WAL 半帧/坏 CRC 丢弃、快照残留清理、三次重启保持、24 线程并发合入、
压实与读写交错压测、真实进程 kill -9 重启；以及 TIFF 全类别拒收（坏头/IFD 成环/
越界/规格压缩不符/解压失配/超限，均带页号与字节偏移）、IFD 序叠加与全 0 拒收、
水位单调上调与清退、闭区间流式下载、下载租约跨并发合入/调水位/压实完整输出、
收发内存不随页数增长、归档 torn-tail/孤儿帧恢复。

## 目录结构

```
app/
  server.py          # stdlib HTTP 服务、路由、静态资源、JSON 契约、TIFF 流式收发
  store.py           # 领域模型、WAL、快照、压实、崩溃恢复、冲突检测、留存水位与下载租约
  tiffio.py          # 多页 TIFF 6.0 解析/构建、PackBits 编解码（有界内存、页号+字节偏移报错）
  archive.py         # 历史版 PackBits 留存归档（GSBA 帧、流式重写清退、CRC）
  static/
    index.html       # 页面结构（含 TIFF 上传与留存/下载面板）
    styles.css       # 深色工业风样式
    app.js           # 画布、批次录入、订单/查询/压实、TIFF 上传与留存下载交互
    favicon.svg
tests/               # unittest 套件（含 TIFF 编解码/存储/HTTP/并发/内存/重启恢复）
scripts/
  jsdom_smoke.cjs    # 浏览器环境页面冒烟（开发用）
Dockerfile
docker-compose.yml
```

## 持久化与崩溃一致性设计

1. **WAL**：每次确认的操作（开单/暂存批/作废/合入）是一个 JSON 事件，封装为
   `GSBW + u32长度 + u32CRC32 + payload` 单帧，`write` 全量后 `fsync` 才响应成功。
   一个批次只有一帧，崩溃只会留下被 CRC/长度校验丢弃的残缺尾帧，绝不会露出半批。
2. **恢复**：启动先加载 `snapshot.bin`（`GSBS` 帧 + CRC + JSON，含网格、
   每坐标最后版号/最后改单、全部订单；活跃单含开单基线与暂存），再按事件序号
   重放更新的 WAL 帧；torn/坏帧之后的尾部截断；清理 `snapshot.bin.tmp`。
3. **压实**：持状态锁序列化快照 → 写 `snapshot.bin.tmp` 并 fsync → `os.replace`
   原子发布并 fsync 目录 → 截断 `wal.log` 并 fsync。崩溃任一点都能由
   “旧快照 + 完整 WAL”或“新快照 + 序号过滤”恢复到最近已确认状态。
4. **终态订单**：已合入单只保留 `id→merged_version`（支撑重启后重提返回原版号），
   已作废单只保留作废墓碑（不复活为在途单）；其改动已在底图与坐标版号中。
5. **历史版留存归档**：每次合入先把新底图以 `GSBA` 帧（版号 + 16 KiB 解压长 +
   PackBits 载荷 + CRC32）追加 fsync 到 `archives.bin`，再写 WAL 合入事件。
   水位只单调上调；压实在同一临界区内流式重写归档（tmp→fsync→原子 rename），
   仅保留 `max(水位, 在途下载租约下限)` 及当前版帧，旧版随压实清退。下载按租约
   钉住版号，传完释放后下次压实才清退，因此在途下载跨并发合入/调水位/压实仍完整。
6. **有界内存**：TIFF 接收流式假脱机到临时文件，解析用绝对偏移 `pread` 且只驻留
   一页（16 KiB）+ 稀疏 overlay；下载按 64 KiB 分块 `pread` 流式输出。收发的额外
   内存都不随页数增长（`tests/test_tiff_memory.py` 以 tracemalloc 断言）。
7. **归档恢复**：启动流式扫描归档并 CRC 校验，剥离损坏尾帧；丢弃版号超前于已提交
   状态的孤儿帧（崩溃于归档写后、WAL 提交前）；缺失的当前版帧由当前底图自愈。
   已清退版号与作废单重启后不恢复。
