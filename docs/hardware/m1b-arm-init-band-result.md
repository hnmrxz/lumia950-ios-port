# M1-B：arm_init 红带真机结果（2026-12-01，单次冷启动）

**结论：蓝（行 200）、青（行 202）、红（行 300–307）三条带同时出现。XNU 已进入 `arm_init`。**

这是第一次在 Lumia 950 上证明执行越过了 `common_start` 的页表/MMU 段。仍**不是** `XNU-entry-tested`，更不是 BSD。

## 1. 照片与测量

- 照片：`docs/hardware/m1b-handset-b0b1-arminit-20261201.jpg`（1773×2364，sha256 见 evidence）
- 绿块（Loader 顶部 1/16，面板行 0–119）：照片 y **178–295**，高 **116 px** ⇒ 约 **0.967 px/行**，屏顶 ≈ 178

| 面板行 | 预期照片 y | 实测 y | 实测颜色 | 横向跨度 |
|---|---|---|---|---|
| 200（B0 蓝） | ≈ 371 | **363–368 蓝为主** | `(44,69,135)` 起，蓝 | x 360–1477（满宽） |
| 201（间隔） | ≈ 372 | 混合 | — | — |
| 202（B1 青） | ≈ 373 | **365–373 青为主** | `(111,187,219)` | x 360–1477（满宽） |
| **300–307（arm_init 红）** | ≈ 468–475 | **464–476，核心 468–472** | 纯红 `(251,76,49)` | x **359–1421（满宽）** |

换算：红线核心 `(468-178)/0.967 ≈ 300`，`(475-178)/0.967 ≈ 307` —— 与注入的 **300..307** 一致（JPEG 与玻璃使边缘各糊 1–2 行）。
菜单日志仍可见 `entry words D285E009 F2A009A9 52801FEA 72BFE00A`，即本次部署内核（`C7DE8DAB…`）的 B0 前四条指令。

## 2. 判读（严格）

| 结论 | 依据 | 状态 |
|---|---|---|
| `_start` 第一条指令执行 | 蓝带（行 200） | ✅ 真机 |
| 执行到 `common_start`（栈与 lr 就绪） | 青带（行 202） | ✅ 真机 |
| **执行进入 `arm_init`** | **红带（行 300–307）** | ✅ 真机 |
| 早映射块可用（`lumia_early_map_state` 允许绘制） | 红带确实落到面板 | ✅ 真机 |
| `PE_init_platform` 之后、`arm_vm_init` 之后 | 无仪器覆盖 | ❌ 未证明 |
| `boot_args` 解析 / VM / BSD | 无 | ❌ 未证明 |

红带由 `ci/boot-progress.py --band-row 300` 注入，位置在 `arm_init` 内、`PE_init_platform(FALSE, args)` 之前；它证明的是
**函数入口到该块之前**的代码执行完毕，而不是整个 `arm_init`。

## 3. 构建与部署（可追溯）

| 项 | 值 |
|---|---|
| XNU beacon 运行 | 46560578386 **success**（提交 `95e2c2a`） |
| 内核 SHA256 | **`C7DE8DAB6040BA26FD9A1D79EE7E581AE43FB7F7BB022B2592C41C2724595EDD`** |
| `start.s` | `20014911…`（与 B0/B1 基线相同） |
| `arm_init.c` | `32eb2314…`（含 `row = 300..307`） |
| B0/B1 机器码审计 | PASS |
| QEMU 对照（同 SHA） | 到 `arm_vm_init`；B0/B1 寄存器 PASS |
| 部署 | `H:\EFI\UniXNU\Payloads\kernel.macho` = `C7DE8DAB…`，写后哈希一致 |
| 备份 | `D:\lumia950-backup\arminit-20261201T023837Z\kernel.macho.db3d40905e1d.before` |
| 未写 | ADT、配置、`BOOTAA64.EFI` 均未变 |

## 4. 本次修复闭环（构建前）

- `bash -n` 静态检查拦住未闭合引号；
- `boot-progress.check()` 按当前插桩布局重写，`arm_init` 失败不再被 `bsd_init` 成功掩盖；
- bootstrap 首发构建的预期失败改为符号白名单，其余失败一律阻断；
- `volume_root()` 保留调用者路径类型（Ubuntu 测试通过）；
- 红带不再依赖 GPT parser（`--gpt-selfcheck` 默认关闭）。

## 5. 下一步（待批准）

执行已到 `arm_init` 入口。下一处需要证据的是 **`arm_init` 内部**：

1. **红带后移**：把同一个 band 块移到 `arm_vm_init(xmaxmem, args);` 之后不大可行（MMU 已开，物理地址无映射，历史上会 fault）；
2. **改为在 `arm_vm_init` 之前再画一条不同行**（例如行 310，绿/蓝/青/红之外），可二分 `PE_init_platform` 与 `arm_vm_init` 之间；
3. **console 文本**：`AFTER_VM_INIT_MARKER` 的 `kprintf` 在真机上未验证过（QEMU 里可打，真机历史上 arm_init 内打印会 fault）——可作 B2 候选，但需单独设计与批准。

在上述任一实验前，本结果保持在 `hardware-tested`（`_start`、`common_start`、`arm_init` 入口）。
