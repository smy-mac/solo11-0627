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

原始流及包各限 16 MiB，载荷限 64 KiB，I/O 块限 64 KiB。增量缓冲只保留一个待解析字段或载荷及其有界拷贝，原始简单正文至多 45060 字节。局部返回缓冲最多约 176 KiB。表、栈和数组都是有界 Python 对象，进程 RSS 还包括解释器、分配器和调用方持有的对象。只读或增量会话的正文暂存与 CLI 文件发布暂存共享 48 MiB 磁盘预算。局部展开结束后关闭正文暂存，再写发布暂存。磁盘预算指本操作的私有数据文件逻辑字节合计峰值，计入未发布输出和已取消链接但仍打开的文件；原始输入与操作前已发布的目标不计。默认单调期限为 60 秒，在读写块与遍历节点之间检查。stdin 等待数据或 EOF 也受期限约束。同步回调、磁盘 I/O 和 `fsync` 可能阻塞，调用方需要用外部进程监督器施加硬期限。基线监督器对子进程执行硬期限并回收进程。

CLI 解码发布到可寻址目标时，把同一份 `.part` 暂存同时用作输出流和已验证正文的回读存储，因此整次解码只持有一个私有数据文件，峰值即待发布 GOR1 的逻辑长度；从普通文件或不可寻址标准输入导入路径一致。增量 `Decoder` 可通过 `backing=<可寻址读写文件>` 绑定该存储，会话不负责其生命周期；不提供 backing 时仍使用独立正文暂存。会话结果新增 `scratch_peak`，记录本操作实际达到的私有数据文件逻辑字节峰值，收紧 `Limits.scratch` 会在超限之前拒绝并保留旧目标。复合展开按从根累积的仿射变换逐边下传，i32 范围只在累积变换作用于真实叶点时检查：外层平移可把最终坐标拉回范围，但某条边在其子字形实际点上越界仍报 `transform_range`，定位触发边的引用字段。

输出父目录必须由调用方控制。所有写入方应使用同一合作锁，文件系统必须支持本地 `flock`、同目录原子替换及文件和目录的 `fsync`。程序拒绝符号链接、非普通目标和与已打开输入同一 inode 的目标。锁文件为持久的 `.goc-<目标文件名SHA256>.lock`，保持锁文件 inode 才能让并发调用看到同一把锁。Darwin 对锁名散列的输入作 Unicode NFD 归一和大小写折叠。`.goc-<64位十六进制摘要>.lock` 与 `.part` 名称保留给发布器。锁内清理具有预期所有者、权限、类型及链接数的同名 `.part` 暂存，校验并同步新暂存后替换，再同步目录。替换前中断保留旧文件或原有的缺席状态，重跑会重读源文件。`commit_uncertain output` 表示替换已发生但目录同步失败。此时可重新打开目标并运行 `verify` 或核对目标 SHA-256，再根据存储状态重跑。断电持久性取决于本地文件系统和设备。

## 测试与基线

```sh
python3 -B -m unittest discover -s tests -v
python3 -B tools/verify_baseline.py --report-dir /tmp/goc-report
```

基线在临时源码副本运行全套测试。每轮两个独立进程各发布六组 encode、decode、glyph 产物，共一轮预热、三轮实测。每轮结束使用独立参考解释器验收三个输出。`throughput` 是三轮每秒完成包组数的中位数。`peak_rss` 是控制器通过 `wait4` 得到的六个实测工作 PID 生命周期峰值中的最大值，统一为 KiB。末行 JSON 包含完整测试和工作进程 stdout/stderr、退出状态、输入摘要、每轮测量及环境信息。应在预配额和断网的 Runner 中执行。报告保留当前执行环境，目标 Mac 性能须在目标环境另行实测。
