# 字形轮廓容器 GOC1

这是一个离线交换和校验整数轮廓的 Python 组件。包以轮廓内的坐标差分和标志游程编码简单字形，通过文件末尾的目录定位单字形。复合字形按声明顺序展开，每条引用分别执行指定的整数矩阵和平移。安装依赖为零，使用 Python 3.11 标准库。字段定义与诊断规则见 [FORMAT.md](FORMAT.md)。

## 命令行

```sh
python3 -B -m glyph_outline_container encode outlines.gor --output outlines.goc
python3 -B -m glyph_outline_container decode outlines.goc --output restored.gor
python3 -B -m glyph_outline_container verify outlines.goc
python3 -B -m glyph_outline_container glyph outlines.goc --id 17 --output glyph17.gor
python3 -B -m glyph_outline_container merge left.goc right.goc --output merged.goc --depth 1
cat outlines.gor | python3 -B -m glyph_outline_container encode - --output outlines.goc
cat outlines.goc | python3 -B -m glyph_outline_container decode - --output restored.gor
cat outlines.goc | python3 -B -m glyph_outline_container verify -
```

`glyph` 要求可以寻址且过程中保持稳定的普通文件。成功输出一行 JSON，`scope=full` 表示检查了整包或整份原始流，`scope=directory_and_closure` 表示检查了目录及根字形的可达记录。局部读取可跳过未引用记录，也跳过全包摘要验证。`count` 是输出字形数，`raw_sha256` 是完整 GOR1 的摘要。`glyph` 另外报告目录总数和实际加载记录数。错误输出到 stderr，格式为 `类别 输入角色 [零基偏移]`，退出状态非零。

## 两源合并 `merge`

```sh
python3 -B -m glyph_outline_container merge left.goc right.goc --output merged.goc [限额参数...]
```

`merge` 接收两个在操作期间保持稳定的普通 GOC1 v1 文件，发布一个标准 GOC1 v1 文件。两份来源都先用调用方给出的同一组 `Limits` 跑现有整包验证，包括最终不会被采用的定义；带正确校验值的循环引用、逐边变换越界、坏目录、截断、错误包尾摘要和尾随字节都会拒绝。源文件错误保留该输入单独运行 `verify` 时的类别与零基字节偏移，stderr 中的 `left`/`right` 加输入路径指明是哪一份。

合并包包含两份来源出现过的全部 ID，每个 ID 恰好一次并按 ID 升序排列。仅见于一份来源的 ID 保留该来源的完整原始记录（直接复制已验证的 GOC1 记录跨度，简单字形仍是规范压缩载荷）。同一 ID 在两份中都出现时，分别在各自原包内展开，比较坐标、点顺序、标志和轮廓边界（等价于比较单字形展开得到的 GOR1 正文）；不一致时拒绝并给出冲突 ID：`merge_conflict merge id=<ID>`。

重合 ID 中类型或恢复的原始正文不同的，计为“原始定义不同的重合 ID”，一次交接最多接受八个；两份定义完全相同的重合 ID 不占名额，超过八个报 `merge_quota`。对每个这样的 ID 枚举两种来源选择（至多 `2^8` 组），每组组装出候选包并交给同一限额下的现有 `Decoder` 做整包验证；按固定掩码顺序取第一组合规解发布。因此相同的有序输入与限额——包括改变读入切块大小——得到逐字节一致的结果。两份合法来源的定义混用后仍可能形成环，或使原来合法的引用深度、访问/变换等工作预算超限；枚举完所有组合仍无合规解时报 `merge_unsat`，与轮廓冲突（`merge_conflict`）和源文件非法（`cycle`/`truncated`/`crc`/`directory` 等原类别）明确可区分。JSON 结果报告 `count`、两份来源计数、重合数、不同定义重合数、`chosen_mask` 与每个可变 ID 的 `selection`。

发布沿用现有同目标写入互斥与提交待确认语义：与 `encode`/`decode` 共用 `.goc-<目标文件名SHA256>.lock` 合作锁和 `.goc-<64位摘要>.part` 暂存；目标是符号链接/非普通文件报 `target_type`，目标与任一输入同一 inode（含硬链接）报 `same_file`；候选字节写入 `.part` 后重新打开读回，运行整包 `Decoder` 验证并核对 SHA-256，然后才原子替换、fsync 目录。替换前失败或进程被终止保留旧目标（或原缺席状态），残留 `.part` 由重跑清理，有效输入可重新发布；目录 fsync 失败仍为 `commit_uncertain output`。

合并工位为每次合并提供 32 MiB 私有数据暂存，按操作全程暂存文件逻辑长度之和的峰值计量：待发布 `.part`、校验用正文暂存和仍打开的已取消链接文件都计入，输入文件和已发布目标不计。所有数据读写仍按 `Limits.chunk` 分块，单次请求不超过 64 KiB，并遵守调用方设置的更小块上限。

合并的可执行回归：

```sh
python3 -B -m unittest discover -s tests -v          # 含 tests/test_merge.py
python3 -B tools/merge_regression.py --report-dir /tmp/goc-merge-report
python3 -B tools/merge_regression.py --functional-only
python3 -B tools/merge_regression.py --space-only
```

`tools/merge_regression.py` 通过 CLI 覆盖题述小包：左包 ID 10 为 128 点简单轮廓、ID 11 为 8 点简单轮廓、ID 20 引用 11、ID 30 引用 10；右包 ID 20 与左包 11 同轮廓、ID 21 与左包 10 同轮廓、ID 10 引用 21、ID 40 引用 20（坐标均从 `(0,0)` 起每轴逐点加 1，标志从 0 起交替，引用均为恒等无平移）。验收深度一条边时唯一交叉取舍、深度两条边时的多解与确定性，以及单重合轮廓改标志、破坏未采用一侧定义、同源限额下合并无解、八个名额边界、目标安全、交付后 `verify`/`decode` 和逐 ID `glyph` 核对、再与原包合并的一致性。空间协议在深度一条边的两份输入中各加入 ID 1000–1399 的相同简单字形（每字形四条轮廓、每条 1024 点，无随机数），预热一轮后实测三轮，每轮两个独立进程合并相同样本并使用各自新工作目录；脚本用 `/proc/<pid>/fd` 采样暂存文件逻辑长度之和的峰值，每个实测进程都须完成交付且峰值不超过 32 MiB，并记录墙钟时间与峰值 RSS。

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
python3 -B tools/merge_regression.py --report-dir /tmp/goc-merge-report
```

`tools/merge_regression.py` 是两源合并的可执行回归（功能场景加 32 MiB 暂存空间协议，详见上文“两源合并 `merge`”）。`verify_baseline.py` 在临时源码副本运行全套测试。每轮两个独立进程各发布六组 encode、decode、glyph 产物，共一轮预热、三轮实测。每轮结束使用独立参考解释器验收三个输出。`throughput` 是三轮每秒完成包组数的中位数。`peak_rss` 是控制器通过 `wait4` 得到的六个实测工作 PID 生命周期峰值中的最大值，统一为 KiB。末行 JSON 包含完整测试和工作进程 stdout/stderr、退出状态、输入摘要、每轮测量及环境信息。应在预配额和断网的 Runner 中执行。报告保留当前执行环境，目标 Mac 性能须在目标环境另行实测。
