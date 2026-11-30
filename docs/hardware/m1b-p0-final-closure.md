# M1-B-P0 最终闭环：early-map 入闸、审计误判、锁与身份、CI

2026-11-30。**只改源码、测试、文档与 CI；未构建、未部署、未连接手机、未写任何卷。**

## 1. P0-1：`deploy-early-map.py` 三个对象全部经 `write_protected()`

| 对象 | 卷 | 改动 |
|---|---|---|
| 内核 `EFI/UniXNU/Payloads/kernel.macho` | MainOS | `write_protected(volume_root=mainos)`；失败即停 |
| `kernel.macho.adt` | MainOS | 独立备份、独立授权，`volume_root=mainos` |
| `EFI/UniXNU/unixnu.toml` | EFIESP | 先把新内容写成卷外 staged 文件，再 `write_protected(volume_root=efiesp)` |

- 旧的 `keep()` 直接复制路径**已删除**，替换为只读的 `verify_backup()`（只核验哈希，不再写）。
- 每个对象失败立即停止，并打印"已写入对象 + 其恢复材料"清单；runbook 现在逐条列出 recovery 路径。
- 目标原本不存在时由 `write_protected()` 负责创建失败清理（P0-B 已有六类测试）。

## 2. P0-2：审计判定改为"逐写入"，不再被 `authorise()` 骗过

`check-protected-writers.py` 重写：

- 解析文件内的受保护路径**变量**（含由变量派生）；
- 每个**原始写调用**（`write_text`/`write_bytes`/`copy2`/`copyfile`/`move`/`os.replace`/`os.rename`/`.rename`/`open(...,'wb')`）解析其目标表达式，目标属于受保护变量 ⇒ **失败**；
- 行内直接写受保护字面量 ⇒ 失败；
- shell（`.sh/.ps1/.cmd/.bat`）里真正的写命令（`cp/mv/dd/tee/install/rsync` 或重定向到受保护路径）⇒ 失败；
- shell 调用未经闸门的 Python 写入者 ⇒ 失败；
- 豁免**逐条带理由**（当前 58 条），且豁免同时适用于 shell。

**负向回归样例（新增 4 条合成测试，全部通过）**：

| 合成文件 | 期望 | 结果 |
|---|---|---|
| 有 `authorise()` 但直接 `copy2()` | 失败 | ✅ 失败 |
| 一个对象 `write_protected()`，另一个受保护对象 `write_text()` | 失败 | ✅ 失败 |
| 变量拼接目标路径的写入 | 失败 | ✅ 失败 |
| shell 间接调用未入闸 Python 写入者 | 失败 | ✅ 失败 |

## 3. P0-3：异常与并发

- `BaseException`（如 `KeyboardInterrupt`）触发时**检查回滚结果**：恢复成功则原异常继续抛；恢复失败则抛 `RuntimeError`，含 `RESTORE FAILED`、目标路径、备份路径、恢复错误，并以 `from` 保留原始异常。
- `cross_process_lock()`：主机临时目录下的锁文件（**绝不在 EFIESP/MainOS 内**），Windows 用 `msvcrt.locking`，POSIX 用 `flock`；`write_protected()` 在"备份→授权→写入→校验"全程持锁。
- 目标在授权后被替换、卷身份不符、备份路径变化 ⇒ 拒绝（`expect_sha` + 写前复核 + 持锁复核）。

## 4. P0-4：卷身份必须由系统给出

`volume_identity_of(path)`：POSIX 用 `st_dev`，Windows 用卷 GUID（`GetVolumePathNameW` + `GetVolumeNameForVolumeMountPointW`）**加** `st_dev`。
`prove_backup_is_external()` 在身份模式下：把调用者给的两个字符串与系统报的值比对，不一致即拒绝；系统无法报告即拒绝；两路径同一卷即拒绝。

## 5. P0-5：CI #46365671608 的 validate 失败

失败点：`test-native-install.py`（3 failures / 25 errors）。原因是 `backup_root_ok()` 在**非 Windows 且 `BACKUP_VOLUME` 未挂载**时要求备份目录位于 `/Volumes/bludssd` 之下，测试与 Linux 环境都不满足。
修法（不放宽断言、不跳过）：仅当备份卷**实际挂载**时才用它做身份判断；无论是否挂载，**嵌套检查**始终生效（备份不得位于手机卷内，且不能与手机同一整盘）。

## 6. 测试与审计的实际结果（本地）

```
run-tests 63/63（7 需输入跳过）
test-protected-writers 42/42   test-bootargs-abi 14/14   test-bootargs-window 15/15
test-deploy-early-map 11/11    test-swap-loader 10/10    test-deploy-kernel 8/8
test-native-install 57/57（8 依赖跳过）
check-protected-writers: 191 files 全过（58 条有理由豁免）
check-bootargs-window: 333 files 全过（3 条有理由豁免）
```

远端 CI 结果见提交后的 validate 任务。

## 7. 明确没有做的事

未构建 EDK2/EFI/XNU；未运行任何部署脚本的真实写入；未连接 Lumia 950；未写 EFIESP/MainOS/microSD/eMMC；未改解锁状态；未格式化；未实施 B0/B1；未推进 SDHCI/GPT/APFS。
`ci/darwinboot-bootargs-abi.patch` 仍未经真实 EDK2 构建验证。
