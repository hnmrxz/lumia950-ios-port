# M1-B：Lumia 950 单次入口信标真机测试准备

2026-11-30。**本文只准备流程与命令；本次不部署、不连接手机、不写任何卷。** 前置条件：P0 构建产物、P1 Mach-O 审计、P2 QEMU 正向对照全部通过。

## 1. 前置证据（必须全部齐全才允许下一次真机实验）

| 编号 | 证据 | 通过判据 |
|---|---|---|
| E1 | XNU 编译链接 | `kernel build exit: 0`；产物 `mach.development.bcm2837.unstripped` 的 SHA256 已记录 |
| E2 | 机器码审计 | `check-beacon-macho.py --expect both` 输出 `PASS`：两段九条指令各一次、地址 `0x004D2F00`/`0x004D5200`、颜色 `0xFF0000FF`/`0xFF00FFFF`、不写 `x0-x3/SP/LR` |
| E3 | 源码一致性 | `start-after.sha256` == `start-compiled.sha256` |
| E4 | QEMU 正向对照 | `beacon-qemu.json` 中 `ok: true`；两行前 16 像素逐字节等于注入值 |
| E5 | 补丁共存 | 16.x 补丁与注入同一次构建中都成功（构建日志） |

缺任何一项：**停止，不进真机。**

## 2. 要部署的唯一对象

| 对象 | 卷（部署时重新识别） | 路径 |
|---|---|---|
| 内核 | MainOS | `EFI/UniXNU/Payloads/kernel.macho` |
| 内核 adt | MainOS | `EFI/UniXNU/Payloads/kernel.macho.adt` |
| 配置（只加 token） | EFIESP | `EFI/UniXNU/unixnu.toml` |

**不动**：BCD、BootShim、UEFI、`bootarm.efi`、`BOOTAA64.EFI`、`UniXNU.efi`、`DarwinBoot.efi`、GPT、APFS、解锁状态。

## 3. 部署命令（受保护入口，逐对象授权）

```powershell
# 1. 确认卷身份（分别在两个卷上执行，记录输出）
Get-Volume -DriveLetter R | Format-List DriveLetter,FileSystemLabel,FileSystem,Size,UniqueId
Get-Volume -DriveLetter H | Format-List DriveLetter,FileSystemLabel,FileSystem,Size,UniqueId

# 2. 干跑：只打印将要写什么、备份到哪里
python scripts/deploy-early-map.py `
  --efiesp R: --mainos H: `
  --kernel out/xnu-beacon/mach.development.bcm2837.unstripped `
  --adt out/xnu-beacon/kernel.macho.adt `
  --backup-dir D:\lumia950-backup\beacon-<UTC> `
  --expect-sha256 <E1 记录的 SHA256>

# 3. 实际写入（--apply）。脚本会：卷外备份→核验备份→逐对象授权→写入→读回校验→失败自动回滚
python scripts/deploy-early-map.py `
  --efiesp R: --mainos H: `
  --kernel out/xnu-beacon/mach.development.bcm2837.unstripped `
  --adt out/xnu-beacon/kernel.macho.adt `
  --backup-dir D:\lumia950-backup\beacon-<UTC> `
  --expect-sha256 <E1 记录的 SHA256> `
  --apply
```

要求（脚本已强制）：

- 备份目录先在**卷外**被证明，再创建；指向 R:/H: 时在创建前就被拒；
- 备份文件名含原文件 SHA256，写入前核验副本哈希；
- 三个对象**各自**备份、各自授权，失败即停并列出已写入对象；
- 写入后读回 SHA256；异常时报告回滚结果（`RESTORE FAILED` 不得当作成功）。

## 4. 真机单次实验

- **只允许一次冷启动**（长按电源 → 关机 → 开机），失败即停止，不连续试错；
- 等待 120 s，拍**完整屏幕**（含最上沿、行 200/202 区域、底部）；
- 记录：开机时刻、照片文件、构建 SHA256、部署日志路径、备份目录路径。

### 判读（严格）

| 现象 | 结论 |
|---|---|
| 行 200 蓝 | `_start` 第一条指令执行 |
| 行 202 青 | `common_start` 到达（栈与 `lr` 已就绪） |
| 行 8–15 红同时出现 | `arm_init` 进入 |
| 蓝/青都没有 | 可能未执行到，或恒等映射不覆盖该地址——**不可**据此断言"XNU 未启动"，需结合 `br x1` 之前的 loader 证据 |
| 只有青没有蓝 | 判读或构建有误，先复核照片与 SHA256 |

**证据等级**：本实验最多到 `hardware-tested`（入口执行证据），**不得**写成 `XNU-entry-tested` 或 BSD 证据；M1 仍以真机可重复 `bsd_init` 为准。

## 5. 恢复命令

```powershell
# 用部署时打印的恢复材料逐对象回退（哈希命名，目录由部署输出给出）
python scripts/deploy-kernel.py --target H: --kernel <备份的 kernel.macho> `
  --backup-dir D:\lumia950-backup\rollback-<UTC> --reason "restore pre-beacon kernel" --verify "hash equals pre-deploy" --apply
```

若部署阶段即失败：脚本自动回滚并报告；人工只需核对手机上 `kernel.macho` 的 SHA256 等于部署前记录值。

## 6. 停止条件

出现任一即停：E1–E5 缺项；卷身份与记录不符；备份未能在卷外证明；写入读回不符；真机一次冷启动无蓝无青；照片无法判读。
