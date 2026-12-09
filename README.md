# 字形轮廓容器 GOC1

这是一个离线交换和校验整数轮廓的 Python 组件。包以轮廓内的坐标差分和标志游程编码简单字形，通过文件末尾的目录定位单字形。复合字形按声明顺序展开，每条引用分别执行指定的整数矩阵和平移。安装依赖为零，使用 Python 3.11 标准库。字段定义与诊断规则见 [FORMAT.md](FORMAT.md)。

## 命令行

```sh
python3 -B -m glyph_outline_container encode outlines.gor --output outlines.goc
python3 -B -m glyph_outline_container decode outlines.goc --output restored.gor
python3 -B -m glyph_outline_container verify outlines.goc
python3 -B -m glyph_outline_container glyph outlines.goc --id 17 --output glyph17.gor
cat outlines.gor | python3 -B -m glyph_outline_container encode - --output outlines.goc
cat outlines.goc | python3 -B -m glyph_outline_container decode - --output restored.gor
cat outlines.goc | python3 -B -m glyph_outline_container verify -
```

`glyph` 要求可以寻址且过程中保持稳定的普通文件。成功输出一行 JSON，`scope=full` 表示检查了整包或整份原始流，`scope=directory_and_closure` 表示检查了目录及根字形的可达记录。局部读取可跳过未引用记录，也跳过全包摘要验证。`count` 是输出字形数，`raw_sha256` 是完整 GOR1 的摘要。`glyph` 另外报告目录总数和实际加载记录数。错误输出到 stderr，格式为 `类别 输入角色 [零基偏移]`，退出状态非零。

## 修复归档与取回（GOCR1）

离线归档后 GOC1 可能有小段字节被覆盖或尾部缺失。`archive` 在包完好时生成一个很小的 GOCR1 修复文件（格式见 [FORMAT.md](FORMAT.md)），`restore` 日后仅凭受损普通文件、修复文件和归档时独立保存的整包 SHA-256 即可逐字节取回原包，不需要原始 GOR1 或另一份完好 GOC1。两个入口是独立进程，路径可以是绝对或相对路径，工作目录任意；也提供别名 `make-repair`/`backup`（归档）与 `recover`/`mend`/`repair`（取回）。

归档（在归档机上，包必须先通过现有整包验证；带循环引用或变换越界的包即使校验值正确也会被拒绝）：

```sh
python3 -B -m glyph_outline_container archive outlines.goc \
    --output outlines.gocr
# 成功 JSON 中保存 pack_sha256（原 GOC1 整文件 SHA-256）与 repair_sha256；
# 把 outlines.gocr 与该摘要分开保存到离线介质。
```

取回（在另一台机器上，只需源码目录或安装本包的环境、受损包、`outlines.gocr` 和那份摘要）：

```sh
SHA=<归档时 JSON 给出的 pack_sha256，64 位十六进制>
python3 -B -m glyph_outline_container restore outlines.damaged.goc \
    --repair outlines.gocr --sha256 "$SHA" \
    --output outlines.restored.goc
python3 -B -m glyph_outline_container verify outlines.restored.goc
python3 -B -m glyph_outline_container decode outlines.restored.goc \
    --output outlines.restored.gor
sha256sum outlines.restored.goc   # 应等于独立保存的 $SHA
```

保证覆盖：原包任意位置不超过 4096 个连续字节的等长覆盖（含跨越 4096 字节块边界、包头、目录或尾部受损），以及不超过 4096 字节的纯尾部截断（含很小的包被截断到零字节）；完好副本也可用同一入口取回（JSON 中 `recovery=intact`）。产物与归档前 GOC1 逐字节相同，通过现有 `verify` 并可由现有 `decode` 还原原 GOR1。超出保证范围的损坏要么仍恢复成功，要么以非零状态明确拒绝。

修复文件本身受损时同样非零退出，且诊断可区分来源：截断为 `repair_truncated repair <偏移>`、尾随垃圾为 `repair_trailing repair <偏移>`、超限/不一致声明为 `repair_declaration repair <字段偏移>`、正文校验失败为 `repair_checksum repair`、修复文件与独立摘要不绑定（包括误用另一份同长度合法包的修复文件）为 `repair_binding digest`、摘要参数格式错误为 `digest_format digest`。受损包与修复文件任一不是普通文件、目标是符号链接或硬链接到任一输入（同 inode）分别报 `source_type`/`target_type`/`same_file`。

两个入口都复用同一原子发布器：先在目标同目录写 `.goc-<哈希>.part`（合作锁为持久 `.goc-<哈希>.lock`），校验并 `fsync` 后原子 `replace` 再同步目录；发布前被 `SIGKILL` 时旧目标字节保持不变，清理陈旧 `.part` 后用原命令重跑即可。输入文件全程只读。修复文件逻辑长度至多为原包的 28% 加 12 KiB（本格式对 16 MiB 以内的包实际约 140 KiB 上限）；每次操作私有暂存峰值不超过 48 MiB，单次读写请求不超过 64 KiB（可用 `--chunk` 进一步收紧）。

## 增量接口

```python
from glyph_outline_container import Decoder, Encoder, Limits, glyph

with open('outlines.gor', 'rb') as source, open('outlines.goc', 'wb') as output:
    session = Encoder(output.write, limits=Limits(points=2048))
    try:
        while chunk := source.read(8192):
            session.feed(chunk)
        summary = session.finish()
    finally:
        session.close()
```

`Encoder` 与 `Decoder` 都可绑定同步 `writer(view) -> int` 与 `receiver(id, type, body)`，也可只绑定其中之一。写入器可短写，每次须返回实际推进的字节数。接收器获得本条验证通过的原始类型正文，完成 `finish()` 前收到的结果均为暂定。调用方在失败后丢弃暂定结果，使用 `reset(writer, receiver)` 显式绑定新会话。每个会话由一个调用方驱动，回调不得重入该实例。`glyph(file, id, limits=...)` 返回单字形 GOR1 与验证摘要。需要原子发布时调用 CLI，或使用同一生产入口 `glyph_outline_container.cli.operate`。

## 限额与文件发布

`Limits` 的所有参数可收紧，CLI 同名参数使用连字符，例如 `verify pack.goc --seconds 2 --chunk 1024`。计数上限为每包 4096 字形、每简单字形 4096 点、每复合字形 64 组件、已加载记录合计 16384 组件边、深度 8 条边。每个根最多展开 16384 点、出现 4096 次，单操作累计最多 1048576 次访问和 4194304 次点变换。两遍遍历的访问都计入访问预算。目录和位置表最多各 4096 条，局部目录字节最多 64 KiB。遍历栈最多 9 个字形层级，复合栈帧最多保留 64 条边。展开时同时保留一个根的点和终点，以及当前简单字形至多 4096 点的临时数组。共享引用的每次出现都计数，空组件仍消耗访问预算。

原始流及包各限 16 MiB，载荷限 64 KiB，I/O 块限 64 KiB。增量缓冲只保留一个待解析字段或载荷及其有界拷贝，原始简单正文至多 45060 字节。局部返回缓冲最多约 176 KiB。表、栈和数组都是有界 Python 对象，进程 RSS 还包括解释器、分配器和调用方持有的对象。只读或增量会话的正文暂存与 CLI 文件发布暂存共享 48 MiB 磁盘预算。局部展开结束后关闭正文暂存，再写发布暂存。磁盘预算指本操作的数据文件逻辑字节。默认单调期限为 60 秒，在读写块与遍历节点之间检查。stdin 等待数据或 EOF 也受期限约束。同步回调、磁盘 I/O 和 `fsync` 可能阻塞，调用方需要用外部进程监督器施加硬期限。基线监督器对子进程执行硬期限并回收进程。

输出父目录必须由调用方控制。所有写入方应使用同一合作锁，文件系统必须支持本地 `flock`、同目录原子替换及文件和目录的 `fsync`。程序拒绝符号链接、非普通目标和与已打开输入同一 inode 的目标。锁文件为持久的 `.goc-<目标文件名SHA256>.lock`，保持锁文件 inode 才能让并发调用看到同一把锁。Darwin 对锁名散列的输入作 Unicode NFD 归一和大小写折叠。`.goc-<64位十六进制摘要>.lock` 与 `.part` 名称保留给发布器。锁内清理具有预期所有者、权限、类型及链接数的同名 `.part` 暂存，校验并同步新暂存后替换，再同步目录。替换前中断保留旧文件或原有的缺席状态，重跑会重读源文件。`commit_uncertain output` 表示替换已发生但目录同步失败。此时可重新打开目标并运行 `verify` 或核对目标 SHA-256，再根据存储状态重跑。断电持久性取决于本地文件系统和设备。

## 测试与基线

```sh
python3 -B -m unittest discover -s tests -v
python3 -B tools/verify_baseline.py --report-dir /tmp/goc-report
python3 -B tools/verify_repair.py --report-dir /tmp/goc-repair-report
```

`verify_repair.py` 是修复功能的可执行资源回归：先运行全套 `unittest`（含小包恶劣输入矩阵、修复文件损坏诊断、两个入口在发布前被 `SIGKILL` 后旧目标保留与重跑、第二次不同位置损坏复用同一修复文件），再用仓库种子 86271 的三类基线字形负载（`smooth`/`random`/`shared` 各两次，共六包/进程）在每轮两个独立进程中各处理六包，预热一轮后正式重复三轮；每包实际生成 GOCR1、制造保证模型内损坏并取回，逐包核对字节、生产 `verify` 与 `decode` 结果，按所有正式轮次的最大值判定修复文件长度（≤28% N + 12 KiB）、私有暂存峰值（≤48 MiB）和单次读写请求（≤64 KiB），并用 `wait4` 记录工作进程峰值 RSS。随后单独运行 340 个简单字形（每字形一条 4096 点轮廓，两坐标同号并在 ±2147483647 间交替、标志从 0 起交替）的近上限用例，对同一已发布修复文件制造跨边界覆盖与 4096 字节尾部截断并核对。报告写入 `--report-dir/repair-report.json`（及 `.sha256`），全部检查通过时退出 0。应在预配额和断网的 Runner 中执行。

基线在临时源码副本运行全套测试。每轮两个独立进程各发布六组 encode、decode、glyph 产物，共一轮预热、三轮实测。每轮结束使用独立参考解释器验收三个输出。`throughput` 是三轮每秒完成包组数的中位数。`peak_rss` 是控制器通过 `wait4` 得到的六个实测工作 PID 生命周期峰值中的最大值，统一为 KiB。末行 JSON 包含完整测试和工作进程 stdout/stderr、退出状态、输入摘要、每轮测量及环境信息。应在预配额和断网的 Runner 中执行。报告保留当前执行环境，目标 Mac 性能须在目标环境另行实测。
