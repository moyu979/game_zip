# L1 滚动归档

入口为 `archive_game.py` 和 `restore_game.py`。在 Windows PowerShell 使用 Python 3.14。本机可在本目录直接运行。其他环境需要按 [requirements.txt](requirements.txt) 安装依赖。导入 `tar.zst` 或恢复已有 `.gdelta.zst` 时，用 PATH 或 `--zstd` 指定 `zstd.exe`。

从新环境安装项目本地依赖：

```powershell
cd 'C:\Users\30278\Desktop\game_zip'
python -m pip install --only-binary=:all: --target .deps -r requirements.txt
```

每次交付一个数据包、一份回执和一组在线签名备份。新包使用未压缩的 `.gdelta` 容器。首包含完整的标准 TAR，使用恢复脚本导出后即可用普通 TAR 工具打开。

## 归档

在 [games.json](games.json) 填写每个游戏的 `source`（待归档目录）和 `destination`（归档目标目录）。Windows 路径可使用正斜杠，比如 `D:/待归档/原神`。签名状态和暂存位置由全局 `state_dir`、`work_dir` 管理，也可以在单个游戏条目中覆盖。签名文件由脚本按链头自动选择。相对路径以配置文件所在目录为基准。

```powershell
python archive_game.py '原神' '7.3.0'
```

配置了 `launcher` 的游戏会先处理对应的启动器，再归档游戏。启动器首次生成独立全量 `.gdelta`，有变化时沿自己的链生成增量；TAR 字节一致时复用上一份已提交回执。游戏回执的 `launcher` 字段记录本次对应的启动器归档 ID。原神、崩坏星穹铁道和绝区零共用米哈游启动器链。启动器归档各有独立目录、回执和签名，已有的标准 TAR 仍可单独恢复。

`launchers` 条目用 `exclude_top_level` 排除游戏数据或用户资料。鸣潮保留安装根的其他内容，蓝色星原同时排除用户 `AppData`。异环的游戏归档已覆盖整个安装根，现有配置继续走这一条链。启动器快照以 `snapshot` 和 UTC 时间命名。

默认读取脚本旁边的 `games.json`，也可用 `--config` 指定另一份配置。临时归档也可以直接传入路径：

```powershell
Set-Location 'C:\Users\30278\Desktop\game_zip'
python archive_game.py 'D:\待归档\原神' '7.3.0' 'Z:\游戏打包\原神滚动归档' --game '原神'
```

显式路径模式只运行指定归档。要恢复关联的启动器，在它自己的归档目录按游戏回执中的 ID 查找对应回执，再用同一个 `restore_game.py` 恢复。

在同一游戏下保持 `--game` 一致，省略时采用源目录名。源目录在归档期间应保持稳定。首版生成一个全量包。后续根据提交记录查找链头，使用链头的签名生成增量。归档名含游戏名、版本及 UTC 时间，重复版本也会生成独立归档。如果存在分支，用 `--parent-id` 指定父包的归档 ID；如果找不到父包的签名，脚本会报错。

每版输出一份 `.gdelta`、一份小型 `.gdelta.commit.json` 回执，以及 `.sqlite` 和 `.sqlite.json` 两个签名备份文件。数据包和签名备份写至唯一临时文件，均通过 SHA512 回读后再发布并提交回执。回执记录父包 ID、包校验和、目标 TAR 校验和与签名备份校验和。每个游戏另有一份归档互斥锁文件。转冷恢复所需的是包与回执，签名备份也可以随同保存。

本机在线状态默认在 `D:\GameDelta\state\rolling`，其中保留回执副本及每次生成的 SQLite 签名和校验文件。续写时优先使用本机链头签名。如果本机副本缺失或校验失败，脚本会从归档目录读取并校验对应备份，用于本轮生成。旧版脚本已提交的归档仍可继续使用本机签名。脚本保留历史签名，管理员可按需清理。可用 `--state-dir` 明确指定在线状态路径。

## 恢复

```powershell
python restore_game.py 'Z:\游戏打包\原神滚动归档\<归档名>.gdelta' 'D:\恢复\原神_7.3.0.tar' --search-dir 'Y:\原神冷数据'
```

可把目标包的 `.gdelta.commit.json` 路径作为同一命令的第一个参数。恢复从目标回执追溯到全量基准，逐轮验证并恢复。同一条链可包含已发布的 `.gdelta.zst` 和新生成的 `.gdelta`。多个冷存储目录可以重复指定 `--search-dir`，每个目录应直接包含对应包和回执。恢复需要完整归档链，签名库可以离线。输出路径必须为新文件，并且其父目录必须已存在。

两个脚本默认在 `C:\GameDelta\rolling` 本地暂存，可用 `--work-dir` 更换。归档将 TAR 字节流直接供给分块、差分和签名生成，本机暂存交付包。格式 `GDELTA2` 把目标 TAR 的长度和 SHA512 放在数据流末尾。导入已校验的现有 `tar.zst` 可用 `python archive_game.py <原包路径> <版本> <目标目录> --game <游戏名> --tar-zst --expected-tar-sha512 <原始TAR的SHA512>`。这会保留原始 TAR 字节。

恢复过程中可能同时存在相邻两版 TAR 和一个暂存包。只做整链验收时，用 `--verify-only` 代替输出路径，验收完成后清理恢复工作文件。脚本默认保留 60 GiB 余量，可通过 `--reserve-gib` 调整。

现有标准 TAR 可用 `python archive_game.py <TAR路径> <版本> <目标目录> --game <游戏或启动器名> --tar --expected-tar-sha512 <SHA512>` 导入。导入保留该 TAR 原始字节，适合将已经验收的单独 TAR 转成滚动归档首包。

上传失败会在目标目录保留唯一的 `.partial` 文件。若正式包已生成但未写出回执，应先核对归属再进行恢复或人工对账。归档脚本检查目标回读 SHA512，完整的归档链重放和逐字节验证由恢复脚本执行。

参见[设计与格式](DESIGN.md)，了解归档链、流式包格式和空间预算。

## 缩短归档链

`rebase_game.py` 把指定的保留版本升为全量基准。例如将 `v1 全量 → v2 增量 → v3 增量` 收敛为 `v2 全量 → v3 增量`：

```powershell
python rebase_game.py 'Z:\归档\<v3包名>.gdelta' 'Z:\缩短后的归档' --base '<v2归档ID>'
```

`--base` 填 v2 回执中的 `archive_id`。如果旧链分布在多个位置，可重复传入 `--search-dir`。工具先恢复 v2，保留其 TAR 标识和归档 ID，再生成全量，后续的包和回执逐份校验并复制。缩短后的链从暂存目录完整恢复通过后才发布，源链保留。工作盘仍需满足恢复相邻两版 TAR 的空间要求；新目录需要容纳新的全量包和所有保留增量。

后续向新目录续写时，使用新的 `--state-dir` 或在配置中给这条链指定独立状态目录，避免旧拓扑的回执混入。工具复制可验证的在线签名备份。若原链缺少链头签名，新链仍能恢复，续写前需要从链头 TAR 重建签名。

## 合并两个归档单元

如果左侧为 `v0 全量 → v1 增量`，右侧为 `v2 全量 → v3 增量`，并入同一个存储单元时可运行：

```powershell
python join_game.py 'Z:\左侧归档\<v1回执>.gdelta.commit.json' 'Z:\右侧归档\<v3回执>.gdelta.commit.json' 'Z:\合并归档'
```

结果为 `v0 全量 → v1 增量 → v2 增量 → v3 增量`。工具只重算跨边界的 `v1 → v2`，保留 v2 的归档 ID 和 TAR 标识，v3 的数据包与回执按原字节复制。两侧都支持从各自的额外目录查找前序包，分别使用 `--left-search-dir` 或 `--right-search-dir`。如果 v1 签名不存在，工具先恢复 v1 并重建签名。最终从 v0 重放整条链，验证通过后才发布到新目录。

如果仍要分别存放在两盘磁带上，并且每盘要能独立恢复，就让右盘继续保留 v2 全量。合并工具适合将两段放进同一个可独立读取的存储单元，或调整原本的分段边界。续写合并后的归档同样使用独立的在线状态目录。
