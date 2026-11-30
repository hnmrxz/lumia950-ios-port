# M1-B：XNU 早期入口诊断设计与 ABI / 部署安全审计

2026-11-30。**只读**：未修改任何源码/EFI/kernel.macho/unixnu.toml；未构建；未部署；未连接手机；未写任何卷。
本轮全部结论来自：仓库内脚本与文档、两份本地 EFI 二进制（A/A2 已审计）、以及**从 pinned 上游取回并缓存在 `build/local/` 的源码**
（`xnu-8796.141.3` 的 `osfmk/arm64/start.s`、`pexpert/pexpert/arm64/boot.h`；`UniXNU/DarwinBoot@d099354` 的 `BootArgs.h`、`Entry.S`）。
缓存的源码**未入库**（`build/` 是构建输出），文中对它们的引用属 source-reviewed。

---

## 1. XNU start.s 完整执行链（pinned 源码，source-reviewed）

`osfmk/arm64/start.s`，按文件中实际出现顺序（行号为 pinned 文件行号）：

| 阶段 | 行 | 动作 | 失败后果 |
|---|---|---|---|
| **S0 入口** | `__start` → `b start_first_cpu` | 首指令为分支（镜像 fileoff `0x401488`，`0x140006F5`） | — |
| **S1 早期寄存器/向量** | 460-468 | `msr OSLAR_EL1, xzr`；`DAIFSet #ALL`；`adrp/add LowExceptionVectorBase` | 之后 `msr VBAR_EL1` 之前的任何异常走固件向量 |
| **S2 读 boot_args** | 473-477 | `ldr x22,[x20,BA_VIRT_BASE]`、`x23=BA_PHYS_BASE`、`x24=BA_MEM_SIZE`、**`x26=[x20,BA_BOOT_FLAGS]`** | 偏移错误 ⇒ 读到错误值（见 §6） |
| **S3 栈** | 486-506 | 例外栈 → `SPSel #1`；中断栈 → `SPSel #0`；均以 `virtBase - physBase` 转 KVA | 栈错误 ⇒ 立即异常 |
| **S4 arm_init 地址** | 509-512 | `adrp/add arm_init` → `add x22 - sub x23` → `lr` | — |
| **S5 清空自举页表** | 525-532 | 以 `ARM_TTE_EMPTY` 清 `bootstrap_pagetables` 首页 | — |
| **S6 kernelcache 基址** | 551-563 | 读 `_mh_execute_header` 的 `MH_DYLIB_IN_CACHE`，必要时按 `first segment vmaddr` 求 slide | 错 ⇒ 后续 KVA 全错 |
| **S7 建 V=P 与 KVA 表** | 596-613 | 两页 L1 + L2，块映射（`ARM_TTE_BOOT_BLOCK`）；`dsb ish` | **页表池耗尽时 UniXNU 补丁是 `b .`（静默死循环）** |
| **S8 common_start** | 634-661 | `set_nex_pg`；从 `sysreg_restore` 取 TCR；`set_mmu_ttb` | — |
| **S9 MAIR** | 666-675 | 依次写 `MAIR_EL1` | — |
| **S10 MMU 开启** | 690-740 | `MSR_TCR_EL1_X1`、`MSR_TTBR1_EL1_X0`、**`VBAR = KVA(ExceptionVectorsBase)`（此时 MMU 仍关！）**、`MSR_SCTLR_EL1_X0`、`tlbi/ic iallu`、`isb` | **VBAR 指向 KVA 而 MMU 关：此窗口内任何异常都是锁死** |
| **S11 arm_init** | 813-829 | `Ltrampoline` → `arm_init_tramp` → `ret`/`br` 到 `arm_init(C)` | — |

`arm_init` 内部（pinned `osfmk/arm/arm_init.c`）：标记块（我方注入） → `PE_init_platform(FALSE,args)` → `wfe_timeout_configure/init` → `ml_parse_cpu_topology` → `rtclock_early_init` → `kernel_startup_bootstrap` → `timer_call_init` → `cpu_init` → `processor_bootstrap` → `arm_vm_init` → `kprintf("LUMIA: arm_vm_init returned")` → `PE_create_console`。

## 2. 早期失败点分析（按"是否可观测"分类）

| 位置 | 典型触发 | 可观测性（现状） |
|---|---|---|
| S1-S2 | `x0`（boot_args PA）不可读、bootFlags 偏移错 | 异常 → 固件向量或 XNU 低向量，**均无声** |
| S3 | `virtBase/physBase` 错 ⇒ 栈指向未映射 | 同上 |
| S6 | slide 计算错 ⇒ KVA 偏移 | 同上 |
| S7 | 页表池耗尽（UniXNU 补丁 `b .`） | **静默死循环** |
| S10 | VBAR=KVA + MMU 关窗口内异常 | **锁死**（QEMU 历史记录：向量自身再 fault） |
| S11 之后 | `PE_init_platform` 等 | 无控制台，仍无声 |

**结论**：从 `__start` 到 `PE_create_console()`，**没有任何一条现存通道能在真机上留下可归因的痕迹**。这正是 B0-B4 阶梯要解决的问题。

## 3. 现有红带绘制逻辑审计（我方实现）

`ci/boot-progress.py` 注入到 `osfmk/arm/arm_init.c` 的标记块：

- 触发：`args->CommandLine` 含 `lumia-early-map`（及其变体）；
- 几何：`args->Video.v_baseAddr / v_rowBytes / v_width`，画 **第 8..15 行**（8 行），颜色 `0x00E03030`（BGRA：R=0xE0，偏红）；
- 映射：走 `TTBR0_EL1`，`to_va = args->virtBase - args->physBase`；
- 缓存：`dsb sy` + 逐 64 字节 `dc civac`（除 `-noclean`）；
- 状态码：0/1/2/3/4/6/7/9/22/30/31/32。

**审计发现（本轮新增，重要）**：

1. **与 loader 绿带的几何重叠**：`Entry.S` 的绿带覆盖"帧缓冲**前 1/16 字节**"（`x9 = (size>>4) & ~7`，8 字节一次 `stp`）。1080×1920×4 的 1/16 ≈ **第 0..119 行**。我方标记画的**第 8..15 行正落在绿带内**。
   因此照片里绿带顶部那条**细红/橙线，可能就是标记的 8 行**，而不是"绿带的边框"。**这一点此前双方都没有排除**，必须在设计 B 里用位置/颜色区分开（见 §4）。
2. `to_va` 依赖 `virtBase/physBase`，与 §6 的 ABI 漂移同源：若这两个字段正确（loader 侧 `VirtualBase/PhysicalBase` 与 XNU 偏移一致，均为 0x08/0x10），则 `to_va` 正确；否则整条走路偏移。
3. 现有 `--identity` 探针（`b4e9534`）**没有 boot-arg 开关**，且按 `arm_init` 的 TTBR0 形态必然查空 ⇒ 不可作为实验（A2 已判）。

## 4. B0–B4 诊断阶梯设计（本方案先评审，不改 start.s）

**总原则**：每一级只由**它自己的执行点**写入；全部使用**不同的行区与颜色**，且**不读 `boot_args`**（除非该级本身就要验证 boot_args）。

| 级 | 位置（pinned 文件/符号） | 写入内容 | 颜色/行 | 判读 |
|---|---|---|---|---|
| **B0 XNU_ENTRY** | `start.s` 的 `start_first_cpu` 首条指令**之前**（`__start` 的 `b` 之后紧随处） | 直接写帧缓冲恒等地址，**不读任何参数**：用构建期常量 `PA=0x00400000, stride=4320, w=1080`；写第 200 行整行 | 蓝 `0x00FF0000`（BGRA 蓝） | 出现 ⇒ CPU 执行了 XNU 第一条指令 |
| **B1 START_EARLY** | S3 之后（栈已建、`lr=arm_init` 已算好，`common_start` 之前） | 写第 202 行 | 青 `0x00FFFF00` | 出现 ⇒ 入口寄存器/栈处理完成 |
| **B2 MMU_TRANSITION** | S10 的 `MSR_SCTLR_EL1_X0` **之后** `isb` 紧跟处（MMU 已开、KVA 生效） | 写第 204 行（此时走 KVA 映射的帧缓冲？**不能假定**——见风险） | 绿 `0x0000FF00` | 出现 ⇒ 走过 MMU 开启点 |
| **B3 ARM_INIT** | `arm_init` 入口（现有 identity 探针位置，改为带 token） | 写第 206 行 | 黄 `0x0000FFFF` | 出现 ⇒ 进入 C 层 |
| **B4 BSD_INIT** | `bsd_init`（我方已有注入点 `ci/boot-progress.py` 的 `apply_bsd`） | 现有第三段条 | 白 | 出现 ⇒ 进入 BSD 初始化 |

**为什么 B0 必须"不读参数"**：`x0` 是否可用、`boot_args` 偏移是否正确，本身是待测项；B0 若依赖它们就失去"最早"的意义。

**B0/B1 的帧缓冲可访问性**：`Entry.S` 在跳转前**并未**建立任何映射，它用的是 loader 遗留的 TTBR0（V=P）。因此 B0 只能用**恒等地址**（PA==VA 假设）。若该假设不成立，B0 的写会 fault —— 但 fault 发生在 `__start` 之后，**结果仍是"无 B0"**，与"未跳转"不可区分。这一点必须在报告里写明，并把"无 B0"的判读降级为"两种可能"。

**B2 的难题**：`MSR_SCTLR_EL1_X0` 之后 MMU 开，`TTBR1`=KVA 内核映射、`TTBR0`=V=P 首次映射仍在（`set_mmu_ttb` 之前已写 TTBR0/TTBR1）。理论上恒等地址仍可用；但若 `TCR/TTBR0` 被换成只覆盖 `[physBase, +memSize)`，则 `0x00400000` 不再映射 ⇒ B2 的写会 fault ⇒ 需要**改为在内核侧用 KVA 写**（可以用 `virtBase-physBase` 计算，但那时参数已被 B1 证明可用）。**B2 的放置点是本设计最需要评审的部分。**

## 5. 三种机制比较

| 机制 | 可行性（真机） | 优点 | 风险/代价 | 结论 |
|---|---|---|---|---|
| **framebuffer 写** | 高（loader 已证明可写；Entry.S 用同一路径画绿带） | 拍照即可留证；无需驱动 | MMU 关/开期映射不同；缓存需 `dc civac`；颜色/行区必须互不重叠 | **B0/B1 首选**；B2 需先证明恒等映射仍有效 |
| **物理内存状态区** | 中（需证明一段物理内存不被内核/页表/栈/DT/设备占用） | 可存多个阶段与数值；内核后期可读 | 保留证明困难；缓存一致性；与 `owned` 窗口可能冲突 | 作为**备份通道**评估，不首选 |
| **串口** | 低（MSM8992 UART 需时钟/引脚配置，`start.s` 阶段无驱动） | 时序完整 | 早期不可用；需要 pinmux/clock；可能改硬件状态 | **不在 B 阶段采用** |

**不允许**通过 `boot_args` 传诊断数据（ABI 未对齐，见 §6）。

## 6. `boot_args` ABI 对齐报告（以 pinned 头文件为准，本轮已核实）

**XNU 侧**（`pexpert/pexpert/arm64/boot.h`，`BOOT_LINE_LENGTH 608`）：

| 字段 | 偏移 |
|---|---|
| `Revision` / `Version` | `0x00` / `0x02` |
| `virtBase` | `0x08` |
| `physBase` | `0x10` |
| `memSize` | `0x18` |
| `topOfKernelData` | `0x20` |
| `Video`（6×`unsigned long`） | `0x28`..`0x57` |
| `machineType` | `0x58` |
| `deviceTreeP` | `0x60` |
| `deviceTreeLength` | `0x68` |
| `CommandLine[608]` | `0x6C`..`0x2CB` |
| **`bootFlags`** | **`0x2D0`** |
| **`memSizeActual`** | **`0x2D8`** |
| **`sizeof`** | **`0x2E0`** |

**Loader 侧**（`DarwinBoot/BootArgs.h`，编译期 `STATIC_ASSERT` 明确写死）：

| 字段 | 偏移 |
|---|---|
| `CommandLine[1024]` | `0x6C`..`0x46B` |
| `BootFlags` | `0x470` |
| `MemorySizeActual` | `0x478` |
| `sizeof` | `0x480` |

**漂移的真实后果（pinned `start.s` 行 477 直接读 `BA_BOOT_FLAGS`）**：

- XNU 从 `0x2D0` 读 `bootFlags`，而该地址在 loader 结构里**落在 `CommandLine[1024]` 内部**（`0x6C + 612`）；
- 当前命令行约 200 字节 ⇒ `0x2D0` 处是全零 ⇒ `x26 = 0`，**暂时无害**；
- 一旦命令行 ≥ 612 字节，XNU 会把**参数文本**当成 `bootFlags`；同理 `memSizeActual`（`0x2D8` ⇒ 命令行第 620 字节起）。

**结论**：ABI 漂移**已被 pinned 源码与 loader 编译期断言双向确认**。修法二选一（**均需批准，本轮不动**）：
(a) 把 loader 的 `DARWIN_BOOT_ARGS` 改成 8796 布局（`CommandLine[608]`、`BootFlags@0x2D0`、`MemorySizeActual@0x2D8`、`sizeof 0x2E0`）；
(b) 或在部署/CI 侧**强制命令行 ≤ 607 字节**，并记录漂移。
**在 (a)/(b) 落地前，禁止任何依赖 `boot_args` 新字段的诊断**。

## 7. 部署写入入口调用图

对 `scripts/*.py` 做了写入调用与闸门的交叉扫描：

| 脚本 | 目标 | 过 `boot-chain-io` 闸门 | `--apply` | 备份 | 备注 |
|---|---|---|---|---|---|
| `deploy-early-map.py` | `MainOS: kernel.macho(+.adt)`、`EFIESP: unixnu.toml` | ✅ | ✅ | ✅（`backup_matches` 校验） | 本轮修好，双卷 |
| `deploy-kernel.py` | `EFI/UniXNU/Payloads/kernel.macho` | ❌ | ✅ | ❌ | **P0** |
| `swap-loader.py` | `EFI/BOOT/BOOTAA64.EFI` | ❌ | ✅ | ✅ | **P0**（受保护对象） |
| `deploy-mainos-payload.py` | `EFI/UniXNU/Payloads/**` | ❌ | ✅ | ✅（在手机侧） | **P0** |
| `install-native-bringup.py` | 整卷 EFI | ❌（自建强模型：卷身份+5 个关键哈希+拒绝已存在 `EFI/UniXNU`+外部备份+回读） | ✅ | ✅ | 模型强，但**不经统一闸门** |
| `phone-install.py` | EFI 树 | ✅ | ✅ | ✅ | — |
| `update-native-bringup.py` | 阶段更新 | ✅ | ✅ | ✅ | 删除受闸门控制，替换未受 |

**统一规则建议**：任何写 `EFI/UniXNU/**`、`EFI/BOOT/BOOTAA64.EFI`、`bootarm.efi`、`BootShim.efi`、`UEFI.elf`、BCD 的脚本，必须：①外部备份且 `backup_matches` 校验；②`reason`/`verify` 记录；③写后哈希核验；④失败可回滚；⑤`test-protection-is-wired.py` 覆盖。

## 8. P0 问题与修复计划

| 编号 | 问题 | 修复计划 | 验收 |
|---|---|---|---|
| **P0-A** | `boot_args` ABI 漂移（§6） | 二选一：改 loader 结构，或强制 ≤607 字节并在 CI 断言 | 主机端 `offsetof`/`sizeof` 一致性测试 + args 长度测试 |
| **P0-B** | 三个写入入口绕过闸门（§7） | 全部改走 `boot-chain-io`（含 `backup_matches`）；扩展 `test-protection-is-wired.py` 源码扫描 | 新测试：无 flag 必拒、有完整记录必允 |
| **P0-C** | 备份固定名覆盖（已发生：`kernel.macho.before-m1` 被覆盖） | 备份名含 sha256；拒绝覆盖不同哈希；文档只写工具真实生成的文件 | 两次 apply 到同一目录后，原始备份仍可恢复 |
| **P0-D** | 部署配置 ≠ 回归配置（真机 5 个 `lumia-skip-*`，QEMU 无） | QEMU 六形态增加"按真机参数串"的一轮；报告双记 | 报告含两个参数串 |

## 9. QEMU 测试方案（实现阶段执行，本轮不执行）

| # | 检查 | 判据 |
|---|---|---|
| Q1 | 注入器幂等/锚点/变体校验 | `--check` 必须验证所选变体确实存在（现有 `--identity` 缺此项） |
| Q2 | 默认路径六形态 | `off=4 / dry=1 / draw=0 / noclean=0 / notlbi=0 / selftest=30`，ESR 0，`past_bsd` 不变 |
| Q3 | B0/B1 正向对照 | 断点停 `_start_first_cpu` 后 `pmemsave` 帧缓冲，第 200/202 行出现指定颜色 |
| Q4 | 无色带负向对照 | 不带 token 启动，第 200/202 行无变化 |
| Q5 | `start.s` 补丁可应用 | `git apply --check`（历史上补丁顺序冲突会直接毁构建） |
| Q6 | 六形态进入 CI | 现状未进 CI，仅默认路径被门禁 |

## 10. 真机实验方案与风险清单（下一次上机前）

**前置**：Q1-Q6 全绿；P0-A/P0-B 至少完成(a)或(b)与写入治理；部署走 `deploy-early-map.py`（双卷、`backup_matches`、写后回读）；记录 `verified_after_write` 与参数串。

**实验**：一次冷启动 + 一张照片（需同时拍到屏幕最上沿，以区分绿带与 B0 行）。

| 观察 | 结论 | 下一步 |
|---|---|---|
| B0 出现、B1 未出现 | XNU 执行了首条指令，死在入口寄存器/栈阶段 | 检查 `x0`/`virtBase/physBase`/栈转换 |
| B0+B1，B2 未出现 | 死在页表/MMU 转换 | 检查 S7 池容量与 S10 窗口 |
| B2 出现，B3 未出现 | 死在 MMU 开启到 `arm_init` 之间 | 检查 VBAR 窗口、`arm_init_tramp` |
| B3 出现，B4 未出现 | 死在平台初始化到 BSD | 检查 `PE_init_platform`、`arm_vm_init` |
| B4 出现 | M1 取得真机阶段成功 | 重复冷启动验证，再做 eMMC/GPT/APFS |
| **B0-B3 全无** | 跳转未发生 **或** 恒等映射假设不成立 | 转设计 C（loader sentinel），或先补 B0 的映射证明 |

**风险清单**

| 风险 | 影响 | 缓解 |
|---|---|---|
| B0 恒等映射假设不成立 | "无 B0"无法区分"未跳转" | 先做设计 C 的 sentinel；或在 B0 里读 `TTBR0_EL1` 并证明映射（不写表） |
| 绿带与标记同区 | 误判颜色归属 | 标记移到第 200 行以后，颜色与 `0xFF00FF00` 明显不同 |
| 缓存未清 | 写了看不到 | 每级 `dsb sy` + 按 CTR_EL0 行大小 `dc civac` |
| `start.s` 补丁顺序冲突 | 构建失败（30 分钟损失） | 追加到框架补丁序列 + `git apply --check` |
| 参数被 ABI 漂移污染 | `bootFlags` 伪造 | 先落 P0-A |
| 备份被覆盖 | 失去回滚 | P0-C |
