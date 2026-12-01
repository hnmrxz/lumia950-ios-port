# M1-B：pre-VM 检查带实验（方案 A，2026-12-01）

**一次构建、一次冷启动。** 目标：证明 `arm_init` 内部从 `PE_init_platform()` 之前继续执行到 `arm_vm_init(xmaxmem, args)` **调用之前**。

## 1. 仪器布局（全部保留，互不重叠）

| 行 | 颜色 | 含义 | 本轮 |
|---|---|---|---|
| 0–119 | 绿 | Loader 顶部 1/16 绿块 | 不变 |
| 200 | 蓝 | B0：`_start` 第一条指令 | 不变 |
| 202 | 青 | B1：`common_start` | 不变 |
| 300–307 | 红（核心 `(251,76,49)`） | `arm_init` 入口早映射块 | 不变 |
| **310–317** | **橙（BGRA `0xFFFF80FF`）** | **`arm_vm_init()` 调用前** | **新增** |

## 2. 新块的实现约束（注入源码，非改 XNU 逻辑）

插入位置：`arm_init.c` 中 `arm_vm_init(xmaxmem, args);` **之前**，独立大括号块。

| 约束 | 实现 |
|---|---|
| 不假定早映射仍有效 | 起笔先 `mrs ttbr0_el1`，用 `virtBase − physBase` 把表地址换成可读地址 |
| 逐页检查 | L1（1 GiB block）→ L2（2 MiB block）→ L3（4 KiB page），要求描述符有效、**AF 位（bit 10）置位**、输出地址等于该物理页（恒等） |
| 任一页不满足 | `band_mapped = 0`，**不写任何字节**，继续执行 |
| 不分配、不改表 | 只读表；块内无 `static` 数组、无 `l1/l2/l3[...] = `；`--check` 用正则拒绝任何表写入 |
| 不调用函数、不打日志 | 块内禁止 `kprintf`、`PE_parse_boot_argn`、GPT 自检；`--check` 强制 |
| 缓存维护与实际写入匹配 | 写 8 行（`band_row..band_row+7`），随后对同样的行范围 `dc civac`，再 `dsb sy` |
| 不改 MMU 顺序、不碰 boot_args 结构 | 只读 `args->Video.*`、`args->virtBase/physBase` |

> 不使用 `vinfo.v_baseaddr`：console 路径在 `arm_vm_init()` 之前是否可用**尚未证明**，本轮不混入未验证路径。

## 3. 判读

| 照片 | 结论 | 下一步 |
|---|---|---|
| 红 300–307 **+ 橙 310–317** | 已执行到 `arm_vm_init()` 调用之前 | 下一轮设计 VM 返回后的检查点 |
| 红有、橙无 | 未获得新执行证据；**先区分"执行中断"与"标记自身没画"**（映射检查可能拒绝绘制） | 需要一条不依赖 framebuffer 的旁证（如状态寄存器/串口）再下结论 |
| 橙有、无后续 console | 仅证明到达 VM 入口之前，**不证明** `arm_vm_init()` 成功返回 | 下一轮验证 VM 与 console |

**证据等级**：橙带出现 ⇒ `hardware-tested`（pre-VM 执行）；仍**不是** `XNU-entry-tested`，更不是 BSD。

## 4. 验收清单（本轮）

1. B0/B1 与 300–307 源码、机器码不漂移；
2. 310–317 注入位置与行号正确，映射检查与缓存范围同步；
3. `boot-progress.py --check` 全绿（任一 FAIL 非零）；
4. XNU 编译链接成功，无未定义符号；
5. Mach-O 审计（B0/B1）PASS；
6. QEMU 同 SHA 对照：仍到 `arm_vm_init`，B0/B1 寄存器正确（橙带在 QEMU 中因页不在 RAM 大概率被映射检查拒绝——这本身是检查生效的证据）；
7. 内核备份 + 受保护部署通过；
8. 一次冷启动 + 完整屏幕照片，与三个已知区域（绿/蓝青/红）对照。

## 5. 明确不做

kprintf/串口、`PE_parse_boot_argn` 新调用、GIC/GPU/SDHCI/存储、GPT 自检、MMU 顺序调整、B0/B1 修改、EFI/ADT/BCD/启动配置修改、方案 B。

## 6. 执行结果（2026-12-01）

| 项 | 值 |
|---|---|
| XNU beacon 运行 | 46564688315 **success**（提交 `0b02d5a`） |
| 内核 SHA256 | **`AD0D14489CE971C66E95AE5467E08FBAAEF20DC7F5B0815A1905C805CE40C3FC`** |
| `start.s` | `20014911…`（B0/B1 未变） |
| `arm_init.c` | `74e72781…`：入口带 `row = 300..307`、pre-VM 块 `band_row = 310`、`0xFFFF80FFu` |
| B0/B1 机器码审计 | **PASS** |
| QEMU 同 SHA 对照 | 到达 `arm_vm_init`（`milestones: ['arm_vm_init_entry']`），B0 `x9=0x4d2f00 w10=0xff0000ff`、B1 `x9=0x4d50c0 w10=0xff00ffff` **PASS**；橙带在 QEMU 中因页不在 RAM 应由映射检查拒绝（不影响 B0/B1） |
| 部署 | `H:\EFI\UniXNU\Payloads\kernel.macho` = `AD0D1448…`，写后哈希一致 |
| 备份 | `D:\lumia950-backup\prevmb-20261201T030841Z\kernel.macho.c7de8dab6040.before`（= 上一版 `C7DE8DAB…`） |
| 未写 | ADT `B2A6F000…`、配置 `D0849F0C…`、`BOOTAA64.EFI` `9D9311B3…` |

### 判读（待一次冷启动）

| 显示 | 结论 |
|---|---|
| 红 300–307 **+ 橙 310–317** | 执行到 `arm_vm_init()` 调用之前 |
| 红有、橙无 | 无新执行证据：先区分"执行中断"与"映射检查拒绝绘制"，不得直接断言某个初始化函数挂死 |
| 橙有、无后续 console | 只证明到达 VM 入口之前，不证明 `arm_vm_init()` 成功返回 |
| 无红 | 先核对部署哈希与照片，回退到红带方案排查 |
