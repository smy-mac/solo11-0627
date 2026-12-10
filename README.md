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
python3 -B -m glyph_outline_container make-update old.goc new.goc --output update.gocu
python3 -B -m glyph_outline_container apply-update update.gocu installed.goc --upgrade
python3 -B -m glyph_outline_container apply-update update.gocu installed.goc --rollback
cat update.gocu | python3 -B -m glyph_outline_container apply-update - installed.goc --upgrade
```

`make-update` 是发布方入口：两个参数都必须是已存在的 GOC1 普通文件，且都先通过现有整包 `verify`（含全部根的图与展开检查），随后生成一份 GOCU 更新件并原子发布到 `--output`。`apply-update` 是工位入口：更新件可以是普通文件或 `-`（不可寻址标准输入）；`--upgrade` 表示从旧版出发重建新版，`--rollback` 表示从新版出发重建旧版，方向必须显式给出（也可用 `--direction upgrade|rollback`）。两个独立包装脚本 `tools/goc_make_update.py` 与 `tools/goc_apply_update.py` 转发到同一 CLI，可从任意工作目录调用。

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

## 更版更新件 GOCU

发布方只改少数字形时，不必把整包当作“差异”手工传递：`make-update` 用两份都通过整包验证的稳定 GOC1 普通文件生成一份 GOCU 更新件。更新件内含两个方向的紧凑字节编辑脚本（旧→新与新→旧）、两版完整 GOC1 的 SHA-256 身份与逻辑长度，以及覆盖全部前述字节的尾部 SHA-256。脚本按顺序编辑源字节，因此两版可以有不同的记录长度、ID 集合与目录布局；重建结果与发布方另一版 GOC1 逐字节相同（先过现有整包验证，再比对目标身份摘要）。

```sh
python3 -B -m glyph_outline_container make-update old.goc new.goc --output update.gocu
# 工位：安装位置 installed.goc 当前必须是 old.goc 的逐字节副本
python3 -B -m glyph_outline_container apply-update update.gocu installed.goc --upgrade
python3 -B -m glyph_outline_container decode installed.goc --output installed.gor
python3 -B -m glyph_outline_container glyph installed.goc --id 200 --output g200.gor
# 同一安装位置、同一份更新件回退
python3 -B -m glyph_outline_container apply-update update.gocu installed.goc --rollback
```

工位在两次操作之间只需保留已安装的 `installed.goc` 和同一份 `update.gocu`。应用在同一把合作锁（与 encode/decode/glyph 相同的 `.goc-<目标名SHA256>.lock`）内重新读取并判定当前安装版本：

- 当前字节等于该方向的**目标**版本时，输出 JSON `"status": "already"`、退出码 0，不写不替换；重复的升级请求不会被当成回退。
- 当前字节等于该方向的**源**版本时，应用对应脚本、整包验证重建字节、核对目标摘要，再经 `.part` 暂存、fsync、原子 `replace`、目录 fsync 生效。
- 其他情况（包括同样能通过 `verify` 的第三个版本、损坏安装、方向相反的版本）报 `version_mismatch install`，退出码 1，安装字节不变。

诊断按角色区分三类失败，格式仍为 `类别 角色 [零基偏移]`：

| 场景 | 角色 | 典型类别与偏移 |
| --- | --- | --- |
| 更新件截断、尾随字节、长度越界、变长整数/脚本非法、外层校验失败 | `update` | `truncated update <EOF>`、`trailing update <首额外字节>`、`length update <长度字段偏移>`、`varint update <起点>`、`delta update <操作偏移>`、`update_sha update <摘要字段偏移>` |
| 安装版本与所选方向不符 | `install` | `version_mismatch install`（状态错误，无对应字段偏移） |
| 重建 GOC1 非法（坏目录、循环引用、缺引用、坐标/变换越界、CRC/摘要等） | `pack` | 与现有 `verify` 完全相同的类别和**重建包内**零基偏移，如 `directory pack 74`、`cycle pack 21`、`transform_range pack 52`、`coordinate pack 30` |

更新件逻辑上限 16 MiB（`Limits.input_bytes`，CLI 只能收紧）；读取与写入请求每次最多 `--chunk`（默认 64 KiB，最小 1）。所有声明长度先与限额和实际缓冲边界比较，输出缓冲按操作增长，不从声明长度预分配。更新件先整体按分块读入（分块大小只影响读取请求），再用绝对偏移解析，因此 `--chunk 1` 与 `--chunk 65536` 的成功结果和失败诊断逐字节一致；标准输入走同一套有期限的分块读取。

安装发布沿用既有语义：输入未读完、重建/验证失败、写入失败或替换前进程被 SIGKILL 时，目标保留原字节，锁内清理具有预期所有者/权限/链接数的陈旧 `.part` 后重跑即可完成原请求；并发竞争者收到 `busy output`。替换已发生但目录 fsync 无法确认时仍报 `commit_uncertain output`，此时重新打开目标 `verify` 或核对 SHA-256，再按存储状态重跑（重复提交会得到 `already`）。`make-update` 先验证两版再发布，且原子替换保留任何已存在的更新件；制作失败不会删除已经发布的更新件。

种子 86271 容量与交接回归（两名工作进程各自的第一份随机坐标样本；ID 3 首轮廓首点 x+1；新增空简单字形 ID 4；两版均由现有 `encode` 生成）由 `tests/test_update.py` 与 `tools/verify_update.py` 覆盖。后者在离线 2 CPU / 2048 MiB cgroup 中每轮两个独立进程、各自工作目录，预热一轮后重复三轮，以所有实测更新件的最大逻辑字节数对照 3072 字节判定，并在每个进程内实际完成升级、`decode`、ID 200 独立轮廓核对与同件回退：

```sh
python3 -B -m unittest discover -s tests -v
python3 -B tools/verify_update.py --report-dir /tmp/goc-update-report \
    --work-dir /tmp/goc-update-run
# 可选地把控制器钉到两个 CPU：taskset -c 0,1 python3 -B tools/verify_update.py ...
```

## 限额与文件发布

`Limits` 的所有参数可收紧，CLI 同名参数使用连字符，例如 `verify pack.goc --seconds 2 --chunk 1024`。计数上限为每包 4096 字形、每简单字形 4096 点、每复合字形 64 组件、已加载记录合计 16384 组件边、深度 8 条边。每个根最多展开 16384 点、出现 4096 次，单操作累计最多 1048576 次访问和 4194304 次点变换。两遍遍历的访问都计入访问预算。目录和位置表最多各 4096 条，局部目录字节最多 64 KiB。遍历栈最多 9 个字形层级，复合栈帧最多保留 64 条边。展开时同时保留一个根的点和终点，以及当前简单字形至多 4096 点的临时数组。共享引用的每次出现都计数，空组件仍消耗访问预算。

原始流及包各限 16 MiB，载荷限 64 KiB，I/O 块限 64 KiB。增量缓冲只保留一个待解析字段或载荷及其有界拷贝，原始简单正文至多 45060 字节。局部返回缓冲最多约 176 KiB。表、栈和数组都是有界 Python 对象，进程 RSS 还包括解释器、分配器和调用方持有的对象。只读或增量会话的正文暂存与 CLI 文件发布暂存共享 48 MiB 磁盘预算。局部展开结束后关闭正文暂存，再写发布暂存。磁盘预算指本操作的数据文件逻辑字节。默认单调期限为 60 秒，在读写块与遍历节点之间检查。stdin 等待数据或 EOF 也受期限约束。同步回调、磁盘 I/O 和 `fsync` 可能阻塞，调用方需要用外部进程监督器施加硬期限。基线监督器对子进程执行硬期限并回收进程。

输出父目录必须由调用方控制。所有写入方应使用同一合作锁，文件系统必须支持本地 `flock`、同目录原子替换及文件和目录的 `fsync`。程序拒绝符号链接、非普通目标和与已打开输入同一 inode 的目标。锁文件为持久的 `.goc-<目标文件名SHA256>.lock`，保持锁文件 inode 才能让并发调用看到同一把锁。Darwin 对锁名散列的输入作 Unicode NFD 归一和大小写折叠。`.goc-<64位十六进制摘要>.lock` 与 `.part` 名称保留给发布器。锁内清理具有预期所有者、权限、类型及链接数的同名 `.part` 暂存，校验并同步新暂存后替换，再同步目录。替换前中断保留旧文件或原有的缺席状态，重跑会重读源文件。`commit_uncertain output` 表示替换已发生但目录同步失败。此时可重新打开目标并运行 `verify` 或核对目标 SHA-256，再根据存储状态重跑。断电持久性取决于本地文件系统和设备。

## 测试与基线

```sh
python3 -B -m unittest discover -s tests -v
python3 -B tools/verify_baseline.py --report-dir /tmp/goc-report
```

基线在临时源码副本运行全套测试。每轮两个独立进程各发布六组 encode、decode、glyph 产物，共一轮预热、三轮实测。每轮结束使用独立参考解释器验收三个输出。`throughput` 是三轮每秒完成包组数的中位数。`peak_rss` 是控制器通过 `wait4` 得到的六个实测工作 PID 生命周期峰值中的最大值，统一为 KiB。末行 JSON 包含完整测试和工作进程 stdout/stderr、退出状态、输入摘要、每轮测量及环境信息。应在预配额和断网的 Runner 中执行。报告保留当前执行环境，目标 Mac 性能须在目标环境另行实测。
