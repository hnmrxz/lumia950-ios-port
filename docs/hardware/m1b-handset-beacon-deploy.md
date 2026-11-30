# M1-B：Lumia 950 B0/B1 内核部署记录（2026-11-30）

**部署已完成并独立复核。真机启动尚未执行。**

## 1. 部署对象

| 项 | 值 |
|---|---|
| 内核（唯一写入对象） | `H:\EFI\UniXNU\Payloads\kernel.macho` |
| 写入 SHA256 | `DB3D40905E1DCF6DD1D8D18D5AB9EDC36186B1E6290F503124ECB73C70C42178` |
| 大小 | 18,921,952 字节（构建产物 `mach.development.bcm2837.unstripped`） |
| 写入前内核 SHA256 | `D118143841DE033E0824CF9EE5412648D153EE7F31397B245BE2C721C229A0C9` |

## 2. 未触碰的对象（复核哈希前后一致）

| 对象 | SHA256 |
|---|---|
| `H:\EFI\UniXNU\Payloads\kernel.macho.adt` | `B2A6F00065687BB7FFF0E568288658FE60B32701AF837183A3F56E42F3A26990` |
| `R:\EFI\UniXNU\unixnu.toml` | `D0849F0CCA6DF5A9BE6DFF5864857F88C6B09C83316C0DC88D6DE1C7D1CB9E0B` |
| `R:\EFI\boot\BOOTAA64.EFI` | `9D9311B39A252861840D8DB521D655318B4B41D4F8237B7BB949411AB96B04E9` |

BCD、BootShim、bootarm.efi、UEFI.elf、UniXNU.efi、DarwinBoot.efi 均未写入。

## 3. 恢复材料

```
D:\lumia950-backup\beacon-20261130T150232Z\kernel.macho.d118143841de.before
sha256 D118143841DE033E0824CF9EE5412648D153EE7F31397B245BE2C721C229A0C9
D:\lumia950-backup\beacon-20261130T150232Z\deploy.log
D:\lumia950-backup\beacon-20261130T150232Z\handset-run.txt
```

备份目录经闸门证明在 H:\ 与 R:\ 之外；备份文件哈希已核验等于写入前内核。

## 4. 闸门记录（`deploy.log`）

- 三个对象逐一证明备份在卷外；
- 内核备份后逐对象授权、写入、写后哈希校验（`allowed: wrote … db3d4090…`）；
- 只因 `--no-adt` 未写 ADT，配置因 token 已存在未写；
- 首次 `--apply` 被拒（`H:EFI\… changed after the decision`）是因为裸盘符 `H:` 被当成 drive-relative 路径；修 `volume_root()` 后重新部署成功。**被拒那次没有发生任何手机写入**。

## 5. 回滚命令

```powershell
python scripts/deploy-kernel.py --target H: --kernel "D:\lumia950-backup\beacon-20261130T150232Z\kernel.macho.d118143841de.before" `
  --backup-dir "D:\lumia950-backup\rollback-<UTC>" --reason "restore pre-beacon kernel" --verify "hash equals D1181438..." --apply
```

## 6. 判据与下一步

真机**只允许一次冷启动**。拍照要求：完整屏幕（最上沿、行 200/202、底部），并记录开机时刻与照片文件。

| 现象 | 结论 |
|---|---|
| 行 200 蓝 | `_start` 第一条指令执行 |
| 行 202 青 | `common_start` 到达 |
| 行 8–15 红 | `arm_init` 进入 |
| 无蓝无青 | 未执行到，或真机恒等映射不覆盖该地址；不得据此断言 XNU 未启动 |

证据上限：本实验最多 `hardware-tested`（入口执行），不是 `XNU-entry-tested`，更不是 BSD。
