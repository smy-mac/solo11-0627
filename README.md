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

## 离线分发与接收

`distribute` 把一份稳定的 GOC1 普通文件拆成 1 至 2 份独立 GOC1 v1 子包，`receive` 在工位独立验收一份子包并原子发布 GOR1 定义流。两者都可在不同进程中运行，所有构建、整包验证和容量测量都在任何发布之前完成。

```sh
python3 -B -m glyph_outline_container distribute sample.goc --out-dir delivery \
    --max-packs 2 --transfer-cap 13000 --decode-cap 28000 --id 20 --id 21 --id 30 --id 31
python3 -B -m glyph_outline_container receive delivery/subpack-0.goc \
    --output station-0.gor --transfer-cap 13000 --decode-cap 28000 --id 20 --id 30
```

每个请求 ID 恰好分派给一份子包，每份子包至少承接一个请求。分派给本包的复合字形可保留原始定义，也可改写为同 ID 的等价简单轮廓；包内其余记录只能是仍被引用的传递依赖并保留原始定义，同一依赖可随不同包交付。对每个分派 ID，`glyph` 从源包与子包得到的单字形 GOR1 逐字节一致。传输容量按完整 GOC1 实际字节数计算，解码容量按 `decode` 恢复的完整 GOR1 字节数计算，两者都含格式开销，上限均为正整数且不超过 16 MiB。

搜索按固定顺序枚举包数、规范满射分派和每字形表示选择，因此相同输入与限额产生确定的分派和字节，与读取分块大小无关；只要存在满足约束的交付就成功。三类失败诊断可区分：`glyph_missing source`（缺失 ID）、源包既有的整包错误类别并标注 `source` 角色与零基偏移（源包非法）、`capacity source`（合法输入无法满足容量）。接收端的错误角色为 `subpack`，包尾摘要失败时即使所需记录已读出也不会替换工位已有文件。

`delivery/dispatch.json` 是随子包提供的分派信息：源包摘要、两项限额、每包文件名与分派 ID、实测传输/解码字节和子包 SHA-256。输出目录应专用于一次交付；重跑同一有效输入会重新发布同一批确定性文件，失败或发布生效前中断不会动用上一批已发布交付。库接口为 `glyph_outline_container.distribute(source, out_dir, ids, max_packs, transfer_cap, decode_cap)` 与 `glyph_outline_container.receive(pack, output, ids, transfer_cap, decode_cap)`。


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
python3 -B tools/verify_dispatch.py --report-dir /tmp/goc-dispatch-report
```

基线在临时源码副本运行全套测试。每轮两个独立进程各发布六组 encode、decode、glyph 产物，共一轮预热、三轮实测。每轮结束使用独立参考解释器验收三个输出。`throughput` 是三轮每秒完成包组数的中位数。`peak_rss` 是控制器通过 `wait4` 得到的六个实测工作 PID 生命周期峰值中的最大值，统一为 KiB。末行 JSON 包含完整测试和工作进程 stdout/stderr、退出状态、输入摘要、每轮测量及环境信息。应在预配额和断网的 Runner 中执行。报告保留当前执行环境，目标 Mac 性能须在目标环境另行实测。

`verify_dispatch.py` 在相同结构下运行分发容量回归：确定性样本不含随机数，每轮两个独立进程在各自工作目录完成固定样本的分发与接收，一轮预热后三轮实测；逐包测量完整 GOC1 与解码 GOR1 的逻辑长度，按各实测轮次的最大值对照传输 13,000/4,500 字节与解码 28,000/9,500 字节的限额，并确认传输上限收紧到 4,220 字节时每轮都以 `capacity` 拒绝。独立解析器同时核对展开轮廓、逐包子包验收和重编码一致性。
