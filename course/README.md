# A 模块联调

主路径为 Afanasy 的 afserver → 四个 afrender → C++ af-image-worker。每张图是一个原生 Job，只有一个 image_tile Block，每块是一条 Task。任务在原管理台可查询。Linux 验收脚本启动真实服务与执行端，再通过 Afanasy 原生客户端提交作业。

四个执行端是默认演示和集成验收配置，单个执行端同一时刻只跑一个块。课程原文、团队验收与实现参数的边界见[项目约束与后续验收](PROJECT_CONSTRAINTS.md)。单独的负载试验可调整执行端数量，不改变正式验收配置。

## 在 Linux 重现

依赖 C++ 编译器、CMake、Python 3.9+ 与开发头文件、libzip-dev、libpng-dev、zlib1g-dev、python3-opencv。进程终止接口使用 Linux pidfd。以下命令从仓库根目录执行。

```bash
export AF_GUI=NO AF_POSTGRESQL=NO AF_OSTYPE=linux
build=$(mktemp -d)
cmake -S afanasy/src/project.cmake -B "$build/a/b/c" -DBUILD_TESTING=OFF
cmake --build "$build/a/b/c" --target afserver afrender af-image-worker af-image-fs -j4
export PATH="$(dirname "$(find "$build" -type f -name afserver -executable -print -quit)"):$PATH"
python3 -u course/integration.py
```

若生成器输出目录与构建树不同，请将三个可执行文件所在目录加入 PATH。构建和验收的自动化入口为 [.github/workflows/image-lab.yml](../.github/workflows/image-lab.yml)。脚本使用临时端口和独立的存储目录，结束时关闭本次启动的进程。日志、输入、正式像素和事件保存在 course-runtime 下。演示延时以毫秒为单位，默认 0；测试打开它以便稳定选中正在运行的 PID。

## 接口约定

- **提交与 C**：调用 submit(pixels, width, height, operation, priority, side)，返回原生作业 ID 和私有目录。pixels 为从左上逐行排列、无行填充的 RGB8，operation 可选 gray、invert，priority 可选 normal、high。job key 为服务端提交适配器生成的 32 位十六进制串。块号从 0 按行优先递增，descriptor() 返回输出矩形。Worker 首版支持 RGB8 灰度和反色算子，灰度结果复制到三个通道。C 后续接上图片编解码即可。
- **派发与恢复**：同级按就绪序号调度，高优先级先领取，正在运行的块可以继续。重派使用原优先级和新的入队顺序。每次原生任务启动时，服务端把新的 starts_count 注入 IMAGE_ATTEMPT，并通过任务上报的辅助编号校验本次尝试；旧尝试的状态不能完成当前任务。Linux 执行端负责回收计算子进程。示例提交允许失败后三次重试。
- **B 的存储接口**：[tile_store.h](../afanasy/src/image_lab/tile_store.h) 的 stage 接收本次尝试的完整 RGB8 缓冲，commit 由 afserver 在收到对应成功上报后调用。成功返回包含首次确认及已提交重放；错误抛出异常并保留任务错误记录。过期上报在调用 commit 之前过滤。所有像素和作业数据通过自建 inode 镜像 disk.img 保存。afserver 先持久化每个正式图块。最后一个图块提交后生成无损 PNG，再发布作业完成状态。执行事件日志仍在宿主侧供管理台读取。
- **D 的进程与事件接口**：[control.py](control.py) 提供 read_events(job_key, cursor)，返回下一字节游标和完整事件列表。时间是 Unix 毫秒，块号和尝试号关联同一次执行，服务端的 dispatch_sequence 表示实际派发次序。started 记录真实 PID，exit-N 或 signal-N 表示退出原因，killed/failed、requeued、committed、commit_failed 表示后续状态。调度序号仅在同一次服务器运行期间有效。画布只读取已提交结果。
- **D 的终止接口**：已完成管理员身份和作业权限校验的后端调用 terminate_attempt(job_key, tile, attempt, pid)。该接口固定进程句柄并检查真实可执行文件、作业和尝试环境，防止 PID 复用或旧页面操作误杀。普通用户的事件与结果查询同样须由业务后端校验作业归属。服务端、执行端需在同机、同一可信系统账号下运行，共用私有 IMAGE_LAB_ROOT。公开用户登录及前端按钮由 D 对接。

## 通过条件

单块灰度像素与串行值一致。普通作业的四块同时占用四个不同 PID，随后提交的高优先级两块按入队顺序获得接下来的两个派发位置。终端终止某一次计算后，受影响的块使用新 PID 重派，其他块保留，最终结果逐字节正确。管理接口拒绝错误尝试号，终止正确尝试后同样可完成。存储测试覆盖边缘块、部分写入、确认丢失重放以及迟到重复结果。

## B 模块 · disk.img

所有进程共用 IMAGE_LAB_ROOT/disk.img。超级块记录版本和容量，两个交替的元数据区各含世代号、CRC、inode 表与空闲块位图。目录由父 inode 编号与子项名称解析。数据块 4096 字节，其中 4 字节指向下一块。写事务持独占文件锁，先分配空闲块，写入并刷盘，再发布新的元数据检查点。空间不足时读者仍看到先前完整的文件和位图。共享读锁允许多个 Worker 同时取数。事件日志及 Afanasy 自身的节点状态仍采用各自的存储。

首次提交会创建 64 MiB 镜像。也可以先运行以下命令，以 4096 字节为单位指定新镜像容量。已有镜像按原容量打开。服务端、执行端、提交端应共享同一私有目录及镜像。本版本使用 Linux 小端格式。

```bash
export IMAGE_LAB_ROOT="$PWD/course-runtime"
mkdir -p "$IMAGE_LAB_ROOT"
af-image-fs init 16384
af-image-fs list /
af-image-fs list "/$JOB_KEY"
af-image-fs read "/$JOB_KEY/result.png" > recovered.png
```

镜像内每个作业保存 manifest（尺寸、块边长、操作和优先级）、source.rgb、上传的 original.png 或 original.jpg、tile-N.rgb 及 result.png。stage 的尝试文件与正式块分名，commit 在同一事务中重命名并确认；最后的 PNG 若因空间不足而写入失败，最后一块回退到暂存状态。进程若在最后一块提交后、拼图前崩溃，重启后直接从正式块拼图。旧宿主目录中已完成的作业可用 `af-image-fs import-completed "$JOB_KEY"` 导入，工具校验所有块后一次提交，保留原目录。单独持有正常关闭后的镜像也可以列出和导出已完成作业。

## C 模块：真实图片往返

单机集群启动后，在已配置 Afanasy Python 客户端与 IMAGE_LAB_ROOT 的提交环境安装 python3-opencv，并运行：

```bash
/usr/bin/python3 course/image_job.py photo.jpg result.png --operation gray
/usr/bin/python3 course/image_job.py photo.png inverted.png --operation invert
```

输入按文件内容识别 PNG 或 JPEG，解码为原始存储方向的三通道 RGB8（舍弃透明度）。原文件和解码像素保存在镜像内的作业目录。afserver 提交最后一块后按坐标拼图，把完整 PNG 写入镜像再发布作业完成。下载命令直接导出该 PNG。集成测试使用 130×150 的非对称彩图、64×64 图块和独立的整图参考，重新打开实际导出的 PNG 逐像素比较。JPEG 的参考输入取自有损编码后的解码图。

## D 模块：管理台

Linux 构建需包含 afserver、afrender、af-image-fs 和 af-image-worker，并把它们放在 PATH 中。安装 python3-flask、python3-opencv；用于投影演示的 Linux 浏览器可安装 fonts-noto-cjk 显示中文。创建两个普通用户和一个管理员，密码通过终端交互输入。没有内置密码。

```bash
export IMAGE_LAB_ROOT="$PWD/course-runtime/demo"
mkdir -p -m 700 "$IMAGE_LAB_ROOT"
/usr/bin/python3 course/web.py account alice --role user
/usr/bin/python3 course/web.py account bob --role user
/usr/bin/python3 course/web.py account manager --role admin
IMAGE_LAB_DEMO_DELAY_MS=5000 /usr/bin/python3 course/console_cluster.py
```

浏览器打开 http://127.0.0.1:8080。在普通窗口上传 PNG/JPEG，选择操作与优先级。在独立浏览器会话登录管理员，查看全部图像作业和按优先级、真实入队序号排列的就绪队列。打开作业，画布旁的「执行端监控」会显示执行端编号、实际计算 PID、图块与尝试次数。计算中的图块有同色边框，已提交的图块保留执行端标记。点击卡片里的图块编号可以定位，在忙碌的卡片上可以手动「终止 PID」。执行历史会显示退出、重新入队、新 PID 接手和正式提交。下载返回镜像中的最终 PNG。性能实验使用默认延时 0。

管理页使用 Afanasy Browser 的原生 TaskItem、状态渲染和样式，图片作业继续使用原有 afserver/afrender 协议。角色和密码哈希、过期及可撤销的会话保存在私有 web.sqlite 中；上传时由服务端把登录身份写入镜像中的作业描述。普通用户只能经服务端读取自己的作业、增量事件、图块和结果，管理员可查看全局并终止核验过的计算尝试。旧作业及 CLI 提交的无所有者作业仅对管理员可见。课程模式下原生控制端口仅绑定本机 IPv4 并拒绝浏览器 HTTP，浏览器统一使用认证入口；同机能运行原生客户端或读取运行目录的 OS 账号属于受信任运行环境。退出登录或重置密码会撤销对应会话。

CI 在真实四执行端集群中启用 IMAGE_LAB_BROWSER_TEST=1，使用两个隔离 Chromium context 检查两个普通账号的作业隔离，再在其中一个会话改用管理员登录。测试点击终止按钮，核对页面上的旧、新 PID 与尝试号，并检查下载的 PNG 和已验证的参考输出完全一致。截图随 image-lab-evidence 测试产物保存。

### 一键验收测试

用管理员账号登录，展开「一键验收测试」。每张卡片列出测试步骤和通过条件，直接点击「运行测试」即可使用仓库样图或确定性测试输入。共六项，涵盖图片分块与像素校验、四进程与优先级、进程故障重派、满盘后重试与正常重启导出、双客户端权限隔离、1/2/4 执行端调度负载对照。

投屏演示从 384×256 鹦鹉图开始，6 列 4 行都能看清。故障重派用 192×192 鹦鹉图，优先级用 320×192 赛车图并加入两个高优先级单块作业。像素校验仍测试单像素、半宽边缘和 1 像素窄边。窄边可以切换「等格查看窄边」点选，画布仍显示选中图块的实际像素尺寸。样图来自仓库 `dataset/`，来源见 [样图说明](../dataset/README.md)。

每轮启动独立的本机进程、端口和测试镜像。管理台在首个作业入列后打开作业详情，在「全部作业」中可以筛选一键测试。运行时和结束后都能查看图块画布、执行端时间线、单块事件以及每个已完成作业的 PNG。时间线可切换当前作业与同一轮实验中的作业。管理员可从「测试记录」切换日志和负载报告，服务重启后仍能回看新版测试。证据和镜像保存在 `$IMAGE_LAB_ROOT/preset-runs/`，旧版只有当时保存的摘要和成品。负载对照每组跑一轮且关闭演示延时，正式性能实验可使用下方的多轮入口。

新版测试结果直接显示实测证据表。故障重派表可以聚焦到发生重试的图块，查看旧 PID 的退出信号与新 PID 的提交。满盘表显示提交数从 0 到 1，以及正常重启后的 PNG 字节比对结果。负载表可切换到每组实测作业，原始细节仍可通过完整日志和负载 JSON 查看。

就绪队列可以查看全局作业或当前测试的实际派发顺序。队列按调度顺序分页，每页最多 16 块，可按作业筛选。新上传使用自适应分块，默认的 64 像素切块若会产生超过 128 块，则逐级加大块边长。原始分块超过 64 块的新上传关闭人为演示延时。已有作业继续按原配置执行，固定分块的验收脚本沿用自己的测试参数。

管理员可从侧栏点击「用样图开始手动演示」。它提交一个带观察延时的 3×3 鹦鹉作业，何时终止由操作者决定。普通上传的作业也可用同一个面板手动终止。终止信号只发给卡片上的当前计算 PID，受影响图块重新入队，其他图块继续处理。一键测试在独立集群按预设步骤运行，面板提供观察。普通用户可以查看自己作业的执行情况。

## LRU 块缓存实验

IMAGE_LAB_CACHE_BLOCKS 指定每个打开的 Disk 句柄可缓存多少个 4096 字节的数据块，默认 64，设为 0 即关闭。启动整个集群之前设置，提交端及其子进程应使用相同设置。容量按需分配；可设范围为 0–262144。链指针、完整文件与矩形行读取共用缓存。命中把块移到最近使用位置，满时淘汰最久未使用的块。写入直接更新镜像，在写入前作废对应缓存项。缓存寿命与持有文件锁的事务一致，其他进程写入后重新打开镜像会冷启动；每次独立打开的元数据读取单独计数。

固定序列为 AABACABACABDDDCA。四个一块长的小文件分别对应四个不同的镜像数据块。每种容量在同一镜像上新开一个句柄，从空缓存按同一顺序读取 16 次。命中率为命中次数除以数据块访问次数。data_preads 在 pread 调用处计数，metadata_preads 另记挂载检查点等元数据读取。实验用 strace 按 disk.img 路径核对系统调用总数；操作系统页缓存也可能满足这些调用，计数反映应用到内核的镜像读取。

在构建好的 Linux 环境运行以下命令。脚本创建独立的临时镜像，检查返回数据的 CRC，并输出可保存的 JSON。完整 CI 还会依次以 0、1、2、4 块容量重启服务与执行端，在每种配置下重新处理 130×150 的 PNG/JPEG 并逐像素核验灰度和反色，同时核对最终 PNG 的 SHA-256。

```bash
python3 course/cache_benchmark.py --output course-runtime/lru-results.json
IMAGE_LAB_CACHE_BLOCKS=64 IMAGE_LAB_CACHE_TEST=1 /usr/bin/python3 course/integration.py
```

## 整盘备份与恢复

在已构建的 Linux 环境设置 IMAGE_LAB_ROOT 指向运行目录，再执行：

```bash
af-image-fs backup ./online-backup.img
mkdir ./restored
af-image-fs restore ./online-backup.img ./restored
IMAGE_LAB_ROOT="$PWD/restored" af-image-fs list /
IMAGE_LAB_ROOT="$PWD/restored" af-image-fs list "/$JOB_KEY"
IMAGE_LAB_ROOT="$PWD/restored" af-image-fs read "/$JOB_KEY/result.png" > restored.png
sha256sum restored.png
```

备份持有镜像共享锁直到复制发布。已开始的写事务先结束，计算进程和读事务可继续，新的镜像写入等待备份结束。备份和恢复都检查超级块与元数据检查点，将完整副本刷盘后发布到目标路径。目标已存在时操作失败，恢复默认写入调用者指定目录的 disk.img。镜像包含备份时点的作业目录、图块和已提交的最终 PNG。运行中的作业保留当时已提交的图块，调度状态、宿主侧事件日志和 Web 账号由各自的存储管理。

集成测试在一个六块作业的最后两块开始计算时备份。恢复副本应包含该作业的前四块及其描述，活跃镜像随后完成全部六块。四个先前完成的作业逐文件比对恢复副本，并校验最终 PNG 的 SHA-256。

## 服务器崩溃续跑

重启 afserver 时沿用同一运行目录和磁盘镜像。服务端读取已有 Afanasy 作业和镜像中的正式图块，将正式块恢复为已完成，将缺块重新入队。尝试编号在派发前先写入镜像，旧 Worker 的回报不能代替重启后的尝试。新尝试开始时回收同块的旧暂存文件。

图块发布与最终 PNG 发布分别使用镜像检查点。重启若发现图块已经齐全而 PNG 缺失，会直接拼接，不再派发任何图块。最终 PNG 可读后才发布作业完成。正常运行时若拼图因镜像满而失败，最后一块回退至暂存状态。续跑依赖已有 Afanasy 作业记录及其磁盘镜像。

运行 Linux 集成测试并加上 IMAGE_LAB_CRASH_TEST=1，可在计算中、完整数据暂存后且确认前、最后一块提交后且拼图前对 afserver 发送 SIGKILL。验收记录三次恢复的实际重算块、Afanasy 的完成计数和整图逐像素比较。测试保留原执行端，让重连和迟到回报经过真实任务通道。

## 调度策略对比

启动集群前设置 IMAGE_LAB_SCHEDULER=priority 或 IMAGE_LAB_SCHEDULER=fifo，默认 priority。两种模式都按就绪块派发且不抢占。priority 先比较作业优先级，同级按图块就绪序号；fifo 直接按跨图像作业的就绪序号。重派块重新取得就绪序号。课程管理台的管理员就绪队列使用相同排序。

以 IMAGE_LAB_SCHEDULER_TEST=1 /usr/bin/python3 -u course/integration.py 启动独立实验，使用新建的测试镜像。实验使用同样两张确定性 PNG，普通作业 194×194、高优先级作业 126×126，块尺寸 64×64，4 个执行端，均执行反色，演示延时设为 0。先提交普通作业，观察其前四块派发后再提交高优先级作业。每策略三轮，并交替先后次序。验收检查实际到达和派发顺序。

时间由服务端事件计算，以首块入队为到达，分别测至高优先级首块派发和普通作业最后一块提交完成。JSON 记录每轮的实际到达间隔、两项时间、派发次序、均值和中位数，同时保留输出 PNG 与哈希。每份输出解码后与对应串行结果和其他轮输出逐像素比较。实验报告保存在本轮 course-runtime 集成测试目录中的 scheduler-results.json。

## 负载评估

原来的双作业实验用于验证派发规则，下面的独立入口用于比较规模和负载。先完成 Linux 构建，并将四个原生二进制所在目录加入 PATH。每一轮、每一种策略都启动隔离的原生服务和执行端、使用独立端口及全新镜像，不接触演示作业。常用示例：

```bash
# 先检查一组端到端样例
/usr/bin/python3 -u course/workload_benchmark.py --case size-small

# 四执行端压力实验，用配对次序交替减少先后效应
/usr/bin/python3 -u course/workload_benchmark.py --profile full --case burst-medium --case mixed --case sustained --rounds 3

# 单独改变执行端数量，比较同一策略同一用例的输出
/usr/bin/python3 -u course/workload_benchmark.py --case size-large --workers 1
/usr/bin/python3 -u course/workload_benchmark.py --case size-large --workers 4
```

| 场景 | 变量与用途 |
|---|---|
| `size-small/medium/large` | 默认块边长 64，单图尺寸分别为 130×150、257×193、513×385。先测大小和边缘块，再单独改变执行端数。 |
| `burst-medium/high` | 同尺寸、全普通级，quick 用 3/6 张，full 用 8/32 张，单图场景作为 1 张基线。全同级也是 FIFO 与优先级的对照。 |
| `granularity-one/four/sixteen` | 默认 64 边长下，1×512²、4×256²、16×128² 的总像素和总图块数一致，改变作业粒度。 |
| `mixed` | 大普通作业及普通小图先提交，随后突发提交高优先级小图。 |
| `sustained` | 普通作业先提交，后续高优先级小图计划每秒到达一张。记录实际入队，不将计划速率当作达成速率。有限观测不能证明永久饥饿。 |

固定使用 CPU 反色和零演示延时。默认四执行端、64 边长、16,384 块镜像。容量预检同时估算数据块与 inode，不足时调整 `--image-blocks` 或负载。预检是规划估算，实际存储报错仍必须记录。输入由脚本确定性生成，但上传适配器串行提交，本实验不衡量并发 HTTP 上传吞吐。对照时查看每组的实际入队时间和有无预期的积压，不可只比较计划时间。

每个作业记录首块入队到首派的等待、同一次尝试从派发到启动的间隔，以及到末块正式提交后的成品就绪时间。对性能试验的正常路径，末块 `committed` 发生在最终 PNG 写入之后，脚本还检查原生完成状态并逐像素验证镜像中的 PNG，不把轮询间隔或下载传输时间算入就绪时间。指标按优先级拆分，输出样本量、中位数、最大值，至少 20 个样本才报告 P95。吞吐在整批完成后以首块入队到最后成品就绪作为分母，输出作业/秒和百万像素/秒。

用排队和派发事件构建就绪块队列曲线。同毫秒事件的先后无法由时间戳确定，峰值按先全部入队再派发记录为上界。观察截点默认为最后**计划**到达后 5 秒（`--window-ms` 可改），在截点另外报告未完成数、已入队但尚未首派的作业数、这些作业的最长已等待时间和就绪队列积压。计划已到但尚未实际入队的作业也可能被计作未完成，需用每作业时间记录区分提交和排队。超时、错误和校验失败不混入成功完成耗时，已发生的首派等待仍可报告。

结果在 `course-runtime/workload-*/` 的 `workload-results.json` 和 `workload-jobs.csv`，包含逐作业状态、派发次序、队列曲线、SHA-256 与运行配置，目录下另有各轮的原生日志。该脚本只跑无故障性能场景。杀计算进程、崩溃和磁盘满仍走既有验收；故障开销对照是下一步。当前文档不预填任何负载性能结论。
