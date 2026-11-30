# M1-B：B0/B1 第二阶段——真实构建、机器码审计、QEMU 正向对照

2026-11-30。**本轮只做 XNU 编译与 QEMU 对照；未构建 EFI/Loader，未部署，未连接手机，未写任何卷。**

## 1. 构建（P0）

| 项 | 值 |
|---|---|
| 工作流 | `.github/workflows/xnu-beacon.yml`（dispatch-only，`beacons=both`） |
| 运行 | [46390768551](https://github.com/hnmrxz/lumia950-ios-port/actions/runs/46390768551)，**success** |
| 仓库提交 | `cca9c6f58dd204bc9fad2fe01c931c1d3986ac25` |
| framework | `1a01c2afa197d975d04da892325c56b6b14aaecb` |
| 编译器 | Apple LLVM 21.0.0（Objective-C，优化构建） |
| 最终内核 | `mach.development.bcm2837.unstripped`，**SH`A256 db3d40905e1dcf6dd1d8d18d5ab9edc36186b1e6290f503124ecb73c70c42178**，18,921,952 字节 |
| `start.s` 前 | `19bcd3191381f0d91cbd280fa86f5197af832d327678a811632289d20f1a5748` |
| `start.s` 注入后 | `20014911ad42086ad3ba7f35348e41592804f582831f944d72dbf6cad5be3a3a` |
| 编译时使用 | `20014911…`（**与注入后一致**，说明编译用的就是被注入的源） |
| 构建日志 | `kernel.log`，`kernel build exit: 0` |

结论：16.x 补丁 + B0/B1 注入在**同一次真实构建**中共存，编译链接成功；`start-compiled-` 与 `start-after-` 哈希相同。

## 2. 机器码审计（P1，硬门禁）

`scripts/check-beacon-macho.py` 对**同一 Mach-O** 的反汇编（`llvm-objdump -d`）作硬判定：九条指令各出现**一次**、作为符号后的**第一条代码**、目标地址与颜色正确、且不写 `x0-x3/SP/LR`。结果 **PASS**：

| 信标 | 符号 | 链接地址 | 写入地址 | 写入值 |
|---|---|---|---|---|
| B0 | `__start` | `0xfffffff007404488` | `0x004D2F00` | `0xFF0000FF`（蓝） |
| B1 | `common_start` | `0xfffffff007406290` | `0x004D5200` | `0xFF00FFFF`（青） |

B0 的九条指令（B1 同构，地址/颜色不同）：

```
mov  x9, #0x2f00          ; 0x004D2F00 = 0x400000 + 200*4320
movk x9, #0x4d, lsl #16
mov  w10, #0xff
movk w10, #0xff00, lsl #16
mov  x11, #0x438          ; 1080 像素
str  w10, [x9], #0x4
subs x11, x11, #0x1
b.ne 0xfffffff00740449c <__start+0x14>
dmb  sy
```

每个序列机器码 36 字节；审计输出 `beacon-macho.txt` 里带每段的起始机器码（B0 `d285e009`，B1 `d28a1809`）。

**如实记录一处过程缺陷**：CI 第一次跑该审计时报告 `FAIL`（`_start`/`_common_start` 符号名与 `mov`/`movz` 拼写和 llvm-objdump 实际输出不一致）。修的是**检查器**，不是镜像；修好后用**同一份 hunk 反汇编与同一 SHA 的内核**重跑，得到 PASS。审计器现在同时接受 `mov`/`movz`、`#0x4`/`#4`、内联标签与 `-t` 两种符号表格式，并有 10 条负向测试。

## 3. QEMU 正向对照（P2）

条件：**同一 SHA**（`db3d4090…`），QEMU 8.x（`qemu-system-aarch64`），`edk2-aarch64-code.fd`，ESP 为该内核的副本，`--adt-profile qemu`。

| 步骤 | 结果 |
|---|---|
| 引导到内核 | loader 日志 `entry pa=0x48404488`，`entry words D285E009…` → 与注入后的入口字节一致 |
| 到达 `arm_vm_init` | **PASS**（`stop_symbols: ['_arm_vm_init']`） |
| B0 存储断点 `0x4840449c` | 停止；`x9=0x4d2f00`，`w10=0xff0000ff` → **PASS** |
| B1 存储断点 `0x484062a4` | 停止；`x9=0x4d50c0`，`w10=0xff00ffff` → **PASS** |
| 目标内存逐字节读回 | **不可观测**：QEMU RAM 从 `0x40000000` 起，行地址 `0x4d2f00`/`0x4d50c0` 在其**之下**，不是 RAM |

因此本阶段的 QEMU 证据是：**指令确实执行**，且执行时目标是正确地址、写入值是正确颜色；**不是**"屏幕像素在 QEMU 中被写入"。真机 GOP 的 `0x00400000` 映射仍**未验证**，不得由 QEMU 结果外推。

关键数据（`out/qemu-beacon/beacon-qemu.json`）：

```
sha256 db3d40905e1dcf6d…   kernel_sha256 相同
ram_base 0x40000000        memory_row_observable false
B0 store 0x4840449c        x9=0x4d2f00 w10=0xff0000ff
B1 store 0x484062a4        x9=0x4d50c0 w10=0xff00ffff
```

## 4. 证据分级（不得越级）

| 级别 | 本轮是否取得 |
|---|---|
| 源码静态确认 | ✅（注入器、18 条静态测试） |
| XNU 编译链接通过 | ✅（`kernel build exit: 0`，SHA 固化） |
| 机器码审计 | ✅（PASS，同一 SHA） |
| QEMU 正向对照（执行 + 操作数） | ✅（断点寄存器） |
| QEMU 内存写入复核 | ❌（地址不在 QEMU RAM，明确记录） |
| 真机执行 | ❌（未连接手机） |
| BSD 初始化 | ❌（本轮不涉及） |

## 5. 真机单次测试准备

见 [`m1b-handset-beacon-run.md`](m1b-handset-beacon-run.md)：五个前置证据（E1 构建、E2 机器码、E3 源哈希一致、E4 QEMU、E5 补丁共存）本轮**全部满足**；部署命令、备份与回滚命令、判读表、停止条件均在其中。

## 6. 本轮明确没有做的事

未构建 EFI/Loader；未部署任何文件；未连接 Lumia 950；未写 EFIESP/MainOS/microSD/eMMC；未改解锁状态；未格式化；未实施 B0/B1 之外的功能；未推进 SDHCI/GPT/APFS/GPU/显示。
