# M1-B：pre-VM 检查带实验（方案 A，2026-12-01）

**一次构建、一次冷启动。** 目标：证明 `arm_init` 内部从 `PE_init_platform()` 之前继续执行到 `arm_vm_init(xmaxmem, args)` **调用之前**。

## 1. 仪器布局（全部保留，互不重叠）

| 行 | 颜色 | 含义 | 本轮 |
|---|---|---|---|
| 0–119 | 绿 | Loader 顶部 1/16 绿块 | 不变 |
| 200 | 蓝 | B0：`_start` 第一条指令 | 不变 |
| 202 | 青 | B1：`common_start` | 不变 |
| 300–307 | 红（核心 `(251,76,49)`） | `arm_init` 入口早映射块 | 不变 |
| **300–307（同位置覆盖）** | **品红（BGRA `0xFFFF80FF`）** | **`arm_vm_init()` 调用前覆盖入口带** | **本轮改为覆盖判别** |

## 2. 覆盖判别（round 2）与映射稳定性门禁

第一轮把新带放在 310–317，红带出现而品红没有。两者虽在同一 2 MiB 区域，但按 `stride=4320` 计算它们落在**不同的 4 KiB 页**
（红带 316–325，新带 326–335），所以"红带能画"不证明"新带的页也映射"。本轮改为**覆盖原红带的同一位置 300–307**：

- 位置、framebuffer 地址、stride、width、绘制范围、cache 清理范围与红带**完全一致**；
- 颜色 `0xFFFF80FF`，注释统一写**品红/magenta**；
- 写入前先做**映射稳定性门禁**：早期红带阶段记录 `lumia_band_entry_ttbr0`、首末字节地址与行范围；
  覆盖前要求 `ttbr0` 与记录一致、记录有效、且涉及的每一页仍是有效描述符 + AF + 恒等；任一不满足**不写**；
- 不改 TTBR0、不改页表、不做额外 TLB 操作、不引入 kprintf/串口/GPT。

## 3. 原 310–317 设计的约束（现状）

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

## 4. 判读

| 照片 | 结论 | 下一步 |
|---|---|---|
| 红 300–307 **+ 橙 310–317** | 已执行到 `arm_vm_init()` 调用之前 | 下一轮设计 VM 返回后的检查点 |
| 红有、橙无 | 未获得新执行证据；**先区分"执行中断"与"标记自身没画"**（映射检查可能拒绝绘制） | 需要一条不依赖 framebuffer 的旁证（如状态寄存器/串口）再下结论 |
| 橙有、无后续 console | 仅证明到达 VM 入口之前，**不证明** `arm_vm_init()` 成功返回 | 下一轮验证 VM 与 console |

**证据等级**：橙带出现 ⇒ `hardware-tested`（pre-VM 执行）；仍**不是** `XNU-entry-tested`，更不是 BSD。

## 5. 验收清单（本轮）

1. B0/B1 与 300–307 源码、机器码不漂移；
2. 310–317 注入位置与行号正确，映射检查与缓存范围同步；
3. `boot-progress.py --check` 全绿（任一 FAIL 非零）；
4. XNU 编译链接成功，无未定义符号；
5. Mach-O 审计（B0/B1）PASS；
6. QEMU 同 SHA 对照：仍到 `arm_vm_init`，B0/B1 寄存器正确（橙带在 QEMU 中因页不在 RAM 大概率被映射检查拒绝——这本身是检查生效的证据）；
7. 内核备份 + 受保护部署通过；
8. 一次冷启动 + 完整屏幕照片，与三个已知区域（绿/蓝青/红）对照。

## 6. 明确不做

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

## 7. 覆盖判读（本轮）

| 真机结果 | 结论 |
|---|---|
| 红带变成**品红** | 强证据：执行到达 `arm_vm_init()` **调用之前**，且成功写入 framebuffer |
| 红带仍为红、映射信息一致 | 强烈支持执行未到达该覆盖点；仍保留缓存可见性等残余可能 |
| 红带仍为红、映射信息不一致 | 仍无法区分"执行未到"与"映射失效"，不得断言在某函数停止 |
| 出现新异常/复位/画面损坏 | 独立记录异常，不自动等同于某函数挂死 |

即使品红出现，也只证明到达 `arm_vm_init(xmaxmem, args)` **之前**，不证明它返回，更不证明 BSD。

## 8. 覆盖判别构建结果（2026-12-01）

| 项 | 值 |
|---|---|
| XNU beacon 运行 | 46584227664 **success**（提交 `a40c7b3`） |
| 内核 SHA256 | **`74FBB43329A22110377D3FE102936636DA153786713BBA0685F6155AEC3D7A03`** |
| `start.s` | `20014911…`（B0/B1 未变） |
| `arm_init.c` | 含文件作用域记录变量（L295）、`entry_first = pa + 300 * stride`、覆盖块（L770 起）、`0xFFFF80FFu`（L822） |
| B0/B1 机器码审计 | **PASS** |
| QEMU 同 SHA | 到 `arm_vm_init`；B0/B1 寄存器 PASS |
| 部署 | `H:\EFI\UniXNU\Payloads\kernel.macho` = `74FBB433…`，写后哈希一致 |
| 备份 | `D:\lumia950-backup\cover-20261201T055251Z\kernel.macho.ad0d14489ce9.before`（= 上一版 `AD0D1448…`） |
| 未写 | ADT `B2A6F000…`、配置 `D0849F0C…`、`BOOTAA64.EFI` `9D9311B3…` |

### 构建过程中修掉的两处错误（都由新增的完整构建日志暴露）

1. 记录变量被注入到 early-map 块的**大括号内**，pre-VM 块看不到 → 改为与 `lumia_early_map_state` 同级的**文件作用域**；
2. 记录行引用了该作用域不存在的 `band_row` → 注入时替换为**数字 300/307**。

`--check` 与测试已改为断言数字形式；任一 FAIL 仍返回非零。

## 9. 判读（待一次冷启动）

| 真机结果 | 结论 |
|---|---|
| 红带变成**品红** | 强证据：执行到达 `arm_vm_init()` 调用之前的覆盖块，且写入成功 |
| 红带仍为红、映射门禁通过 | 强烈支持执行未到达该点（仍有缓存可见性等残余可能） |
| 红带仍为红、映射门禁不通过 | 仍无法区分"执行未到"与"映射失效"，不得断言在某函数停止 |
| 新异常/复位/画面损坏 | 单独记录，不自动归因 |

即使品红出现，也只证明到达 `arm_vm_init(xmaxmem, args)` **之前**。

## 10. 逐页覆盖（round 3）：构建与部署（2026-12-01）

| 项 | 值 |
|---|---|
| XNU beacon 运行 | 46591367345 **success**（提交 `c194134`） |
| 内核 SHA256 | **`7451F8FD165222BB5429AE9620A0BE256C8BD2C9CC325CB79B914FC4AF2769B5`** |
| `start.s` | `20014911…`（B0/B1 未变） |
| `arm_init.c` | 入口快照（TTBR0 + 9 页 L1/L2/L3 描述符，绘制与 cache 清理之后记录）、逐页覆盖块（L808 起）、`cover_l1e != …` 比较（L832）、品红 `0xFFFF80FFu`（L869） |
| B0/B1 审计 | **PASS** |
| QEMU 同 SHA | 到 `arm_vm_init`；B0/B1 寄存器 PASS |
| 部署 | `H:\EFI\UniXNU\Payloads\kernel.macho` = `7451F8FD…`，写后哈希一致 |
| 备份 | `D:\lumia950-backup\pp-20261201T064931Z\kernel.macho.74fbb43329a2.before`（= 上一版 `74FBB433…`） |
| 未写 | ADT、配置、`BOOTAA64.EFI` |

### 设计要点（按审核意见）

- 几何按 **9 页**处理（stride 4320 > 4096）：页 316 只画行 300 的 x0–607；页 317 画行 300 的 x608–1079 与行 301 的 x0–551；…；页 324 画行 307 的 x216–1079。
  与审核给出的对应表逐项一致（测试断言首页、次页与末页的片段）。
- 入口在**绘制、cache 清理与屏障之后**记录 TTBR0 与每页 L1/L2/L3 描述符；只有 9 页全部记录成功才置有效。
- 覆盖阶段逐页比较：L1、L2、L3 描述符必须**逐位等于**入口快照；再要求有效、AF 置位、AP[2] 清零（EL1 可写）；相等即隐含恒等。
- 只有通过检查的页才绘制其片段；写后对**实际写入范围**做 `dc civac`，再 `dsb sy`。不分配、不写表、不加 TLB 操作。
- 缓存清理范围与写入片段一致（测试覆盖）。

### 照片判读（本轮）

| 结果 | 含义 |
|---|---|
| 任意品红片段 | 已到达覆盖代码，且至少一页写入成功 |
| 全品红 | 到达，9 页全部通过并写入 |
| 红/品红混合 | 到达，部分页通过（可直接看出哪些页不一致或不可写） |
| 全红 | 仍不能区分：未到达、全部页未通过、页表走查异常或写入不可见；**不可**特指"首页未映射" |

## 11. 逐页覆盖（round 4）：入口快照的行号污染缺陷与修复（2026-12-01）

`7451F8FD…` 镜像的真机照片仍是全红，但**这张照片不能用来判断执行是否到达覆盖点**：构建产物
`arm-init-after.c`（SHA256 `ee305663…`）第 559–574 行显示，入口红带的绘制循环与 cache 清理循环共用变量 `row`，
清理循环结束时 `row = (308 * stride) / 64`；紧接着的快照却把 `row` 当作红带起始行：

| 项 | 正确值（stride 4320） | `7451F8FD…` 实际使用的值 |
|---|---|---|
| 快照起始行 | 300 | 20790 |
| 起始偏移 | 1,296,000 B | 89,812,800 B |
| 相对 framebuffer 页号 | 316 | 21926 |
| 目标覆盖页 | 316–324 | 21926–21934 |

覆盖阶段再拿这些错误页号与行 300–307 求交，交集为空，`cover_written_first` 始终为 0，品红绘制和缓存清理都不会发生。
因此**即使执行已经到达覆盖块，画面也会保持全红**。这是仪器缺陷，不是"XNU 又停在某个初始化函数"的证据。

### 修复

- 快照起点与终点改用注入器生成的**行常量**（`--band-row` 的实际数字）：
  `(unsigned long)pa + 300UL * stride` 与 `(unsigned long)pa + 307UL * stride + width * 4`；C 代码里不再出现循环变量 `row`。
- 快照增加完整性门禁：起点/终点必须等于行常量；跨度必须是 **9 页**（`snap_last_page - snap_first_page == 8UL * 4096UL`）；
  循环游标必须越过末页（`snap_page > snap_last_page`）；每页层级必须识别为 L1/L2/L3（`snap_level == 0` 拒绝）；
  描述符必须有效、AF 置位、AP[2] 清零，且输出地址必须覆盖该页（恒等）。任一不满足 ⇒ `valid = 0`，覆盖阶段一页都不写。
- 记录入口带的**实际几何**（首/末地址、stride、width、virt-phys delta），覆盖阶段只使用这份记录，不再重算 300/307，
  也不再读 `args`，少一处漂移源。
- 页数截断显式拒绝：10 页跨度、9 个槽位时游标到不了末页 ⇒ `valid = 0`。

### 新增测试（针对**生成后的 C**，不是 Python 辅助函数）

把生成的快照块从 `arm_init.c` 中取出，用手工构造的恒等页表编译并运行：

| 测试 | 结果 |
|---|---|
| 正常参数（row 300，stride 4320） | `valid=1`，9 页，首/末页 316/324 |
| 起点改成 `row * stride`（复现 `7451F8FD…`） | `valid=0`，**0 页被走查**（不再走到 88 MB 之外） |
| 10 页跨度、9 槽 | `valid=0`（截断拒绝） |
| 某页无叶子（level 0） | `valid=0` |
| 某页 AP[2] 置位（EL1 只读） | `valid=0` |
| 某页非恒等映射 | `valid=0` |
| 某页 AF 清零 | `valid=0` |

本机没有 C 编译器时该组测试跳过；Linux CI runner（gcc）会执行整组。

### 证据边界

- 主 CI 的 `xnu-entry-qemu` 任务为 **skipped**；同 SHA 的 QEMU 结果来自实验记录，不能表述为"主 CI 自动执行并通过了 QEMU 任务"。
- 快照修复只让仪器可用，**不构成**任何 pre-VM 正向证据；在拿到有效品红照片之前，不进入 skip/bisect。

### 构建与部署（round 4，2026-12-01）

| 项 | 值 |
|---|---|
| XNU beacon 运行 | 46596326646 **success**（提交 `753276b`） |
| 主 CI 运行 | 46596287269 **success**（`validate` 1m14s，含新增的生成 C 快照测试） |
| 内核 SHA256 | **`aab3d27c914730377c026c19546e41a98e007d5b48439622b34b7e39fdd1903e`** |
| `arm_init.c` SHA256 | `852c559fc123d459f98dffd4f85901176faca8f5491a0d4409574babfdae6cb6` |
| 快照生成代码 | 第 581 行起；`+ 300UL * stride`、`+ 307UL * stride + width * 4`；块内无 `row` 变量 |
| 反汇编 | 从 `0xfffffff0079ebfe0` 起：`mov w10, #0x12c`、`mov w17, #0x133`、`and x10, x10, #0xfffffffffffff000`、`tst …, #0x403`；`arm_vm_init` 调用在 `0xfffffff0079ec960`，位于快照与覆盖块之后 |
| B0/B1 审计 | **PASS**（`start.s` `20014911…` 未变） |
| 同 SHA QEMU | 停在 `_arm_vm_init+0x0`；行地址 `0x4d2f00`/`0x4d50c0` 低于 QEMU RAM base `0x40000000`，工具明确报告"不可观测"，因此**不能**把这两行当作 B0/B1 内存证据 |
| 部署 | `H:\EFI\UniXNU\Payloads\kernel.macho` = `aab3d27c…`，写后哈希一致 |
| 备份 | `D:\lumia950-backup\pp3-20261201T072229Z\kernel.macho.7451f8fd1652.before`（= `7451F8FD…` 回退基线） |
| 未写 | ADT `B2A6F000…`、`unixnu.toml` `D0849F0C…`、`BOOTAA64.EFI` `9D9311B3…`（部署前后一致） |

### 真机测试（待一次冷启动）

安全弹出 R:/H: → 关机 → 开机一次 → 等待 120 秒 → 拍整屏。判读仍按上面的表格；
**在获得有效正向 pre-VM 证据之前，不进入 skip/bisect，不推进 eMMC GPT 或 APFS。**

## 12. Round 5：黄带完成见证（2026-12-01，已批准仅第 1 项）

审核决定：**只批准黄带**；行 296 状态色暂缓。理由成立：行 296 落在 framebuffer 页 312–313，而同属 2 MiB 区域
不能推出这些 4 KiB 页可写（310–317 实验暴露过同类问题）。本轮不写红带之外的任何页面。

### 设计

- 位置：完整快照块之后、`lumia_early_map_state` 赋值与 `PE_init_platform` 之前；不受 `lumia_band_entry_valid` 控制。
- 行：300–307，与红带完全一致；base、stride、width 不变。
- 黄色值：`0xFFFFFF00`（BGRA）。
- 独立循环变量：`yellow_row`、`yellow_col`、`yellow_clean`；不引用绘制/清理用过的 `row`。
- 缓存维护：只对黄带实际写入范围（`(300 * stride) / 64 .. (308 * stride) / 64`）做 `dc civac`，再 `dsb sy`。
  stride 4320 == width × 4，八行连续，清理范围与写入范围一致。
- 不改 MMU/TLB、不加 kprintf、不动 B0/B1、不碰行 296。

### 判读

| 屏幕 | 结论 |
|---|---|
| 黄带出现 | 入口快照代码执行完成并返回（接受或拒绝都算）；黄带 **≠** 到达 `arm_vm_init` |
| 仍红带 | 快照没有完成，或更早发生异常 |
| 黄带 + 品红 | 后续覆盖代码也执行，且这些页通过严格门禁 |

### 自动化验收（针对生成后的 C）

| 检查 | 结果 |
|---|---|
| 黄带位于 `snapshot end` 之后、`PE_init_platform` 之前 | 生成 C 的文本顺序断言 |
| 黄带起止行与红带一致 | `yellow_row` 循环与 `yellow_clean` 边界断言 |
| 不使用 `row` / `column` | 词边界正则 + 负向 mutation 测试 |
| `valid=0` 仍执行 | generated-C harness：`lumia_band_entry_valid=0` 时仍写满 8 行 |
| 快照异常则黄带不执行 | 结构断言（黄带在快照块之后） |
| 只写 300–307 | harness 用哨兵缓冲验证：`dirty=0`、`bad=0`、8640 words |
| 缓存清理范围 | 与写循环同界；stride == width × 4 |
| 不允许 296 等新页 | 生成文本禁止 `296` / `298`，mutation 测试 |
| 原有 67 项 | 全通过 |

### QEMU 口径修正

同 SHA 的 QEMU 控制使用 fixture 自带 args（不含 `lumia-early-map`），**不执行** early-map、快照、黄带或覆盖代码。
因此 QEMU 只作为普通路径控制；仪器路径由上面的 generated-C harness 证明，二者不互相替代。

### 构建与部署（round 5，2026-12-01）

| 项 | 值 |
|---|---|
| XNU beacon 运行 | 46602923859 **success**（提交 `846a7e0`） |
| 主 CI 运行 | 46602915351 **success**（`validate` 53s；generated-C 测试在 gcc/x86 上真实执行） |
| 内核 SHA256 | **`ea0b4a4822eadeca12ef8023fcb7acdb1aefec759869098e0f5843125662146b`** |
| `arm_init.c` SHA256 | `8227f75bbe2d28e84aa87bf2d9e8db4571ff93023ed099bee414e557dd49ab4d` |
| 生成 C 位置 | 快照 L581、黄带 L658、`PE_init_platform` L684、`arm_vm_init` L962 |
| 反汇编 | 快照以 `stp w11, w5, [x25]` 收尾；黄带 `0x79ec468 mov w11, #0x12c`、`0x79ec46c mov w13, #-0x100`、写循环 `0x79ec480`、清理 `0x79ec4b8`、`dsb sy` `0x79ec4c8`；随后 `0x79ec4ec bl _PE_init_platform` |
| 产物上的 generated-C harness | 快照 `valid=1 count=9`，页 316–324；黄带在 `valid=0` 时仍写 8640 words，哨兵 `dirty=0`、`bad=0` |
| B0/B1 审计 | **PASS** |
| 同 SHA QEMU | 普通路径停在 `_arm_vm_init+0x0`；fixture args **不含** `lumia-early-map`，不执行仪器路径，不作为仪器证据 |
| 部署 | `H:\EFI\UniXNU\Payloads\kernel.macho` = `ea0b4a48…` |
| 备份 | `D:\lumia950-backup\pp5-20261201T081026Z\kernel.macho.aab3d27c9147.before`（= `aab3d27c…`） |
| 未写 | ADT `B2A6F000…`、`unixnu.toml` `D0849F0C…`、`BOOTAA64.EFI` `9D9311B3…` |

### 一个被本轮修正的测试盲区

`build/` 被 gitignore，旧测试依赖 `build/local/xnu-arm_init.c`，所以在所有 CI runner 上 generated-C 检查都是跳过的。
本轮先改为使用测试文件内的 `SAMPLE` fixture，CI 随即暴露了黄带 harness 在 x86 gcc 上编译 AArch64 `dc civac` 的失败（46601371815），
再修复为"host 副本只去掉 asm 行，asm 仍由目标内核构建（clang AArch64）编译并由文本断言覆盖"，随后 46602915351 通过。
这条失败记录本身证明：generated-C 测试现在真的在 CI 上执行，而不是被跳过。

## 13. Round 6：三段相位见证（2026-12-01，已批准）

目标：把执行路径拆成三个有先后关系的可见证据——快照返回、`PE_init_platform` 返回、pre-VM 到达——并读出快照的接受/拒绝。
只写已经证明可写的行 300–307（页 316–324），不引入新页面。

### 布局与顺序

| 阶段 | 颜色 | 写入范围 | 执行位置 |
|---|---|---|---|
| 入口快照完成 | 黄 `0xFFFFFF00` | 行 300–307 | 完整快照之后 |
| 快照判定 | 蓝 `0xFF0000FF`（接受）/ 橙 `0xFFFF8000`（拒绝） | 行 300 x0–107（432 B，页 316 内） | 黄带之后 |
| PE 返回 | 青 `0xFF00FFFF` | 行 301–307 | `PE_init_platform` 之后、**`lumia-early-bar` 的 `PE_parse_boot_argn` 之前** |
| pre-VM | 品红 `0xFFFF80FF` | 行 301–307 | `arm_vm_init` 之前 |

执行顺序：

```
快照 + valid 判定
  → 黄带（300–307）
  → 蓝/橙状态段（300 x0–107）
  → 各自缓存清理 + dsb sy
  → PE_init_platform
  → 青色见证（301–307）
  → EARLY_BAR 的 PE_parse_boot_argn
  → 五个 lumia-skip-* 门禁
  → 品红覆盖（301–307）
  → arm_vm_init
```

青色见证**不能**放在 EARLY_BAR 之后：否则 PE 正常返回、第一个 `PE_parse_boot_argn` 异常时仍只会看到黄带，
无法判断 PE 是否返回。青色见证自身不调用 `PE_parse_boot_argn`、`kprintf`、串口或 console。

### 门禁

青色与品红都使用入口快照记录的 TTBR0、逐页 L1/L2/L3 描述符、virt/phys delta、stride、width 与实际范围；
逐页要求描述符逐位一致、有效、AF 置位、AP[2] 清零（EL1 可写）。只有通过的页面才写。
每个页面的写入片段**独立清理**其缓存范围，不用跨越被拒绝页面的大范围代替。

### 判读

| 最终画面 | 结论 |
|---|---|
| 红色，没有黄色 | 快照没有正常返回，或更早停止 |
| 黄 + 橙状态段 | 快照返回但拒绝；无需先怀疑 PE |
| 黄 + 蓝状态段，没有青色 | 快照接受；PE 没有返回，或 post-PE 门禁拒绝 |
| 黄 + 蓝 + 青，没有品红 | PE 返回且 post-PE 门禁通过；尚未证明 pre-VM 覆盖成功 |
| 黄 + 蓝 + 品红 | 到达 pre-VM 覆盖，且对应页面通过严格门禁 |
| 黄 + 蓝 + 青 + 品红 | 入口快照、PE 返回、pre-VM 三段都有正向证据 |

即使出现青色，也不能直接认定某个跳过门禁有问题；青色之后仍可能发生异常。

### 自动化验收（针对生成后的 C）

| 检查 | 结果 |
|---|---|
| 黄带在完整快照之后，不受 `valid` 控制 | 文本顺序 + 无 gate 断言 |
| 状态段只写页 316 的 108 个像素 | 生成 C harness：接受=108 蓝、拒绝=108 橙，哨兵 `dirty=0` |
| 青色在 PE 之后、EARLY_BAR 解析之前 | 文本顺序断言；mutation 移到解析之后必须 fail |
| 青色 / 品红只写 301–307 | 循环 1..7 与无 `300` 字面量断言 |
| 门禁拒绝时不写 | 与 pre-VM 相同的逐页比较；mutation 测试 |
| 每片段的缓存清理 | 每页 `piece_first/piece_last` 独立清理 |
| 不增加其他页面写入 | 生成文本禁止 296/298 与新行号；只写 300–307 |
| 原有 67 项 | 全通过 |

### 约束

- 不建立新映射、不写页表、不加 TLB 操作、不 kprintf、不动 B0/B1、不改启动链。
- 仍不进入大规模 skip/bisect；本轮是受控的三段相位。

### 构建与部署（round 6，2026-12-01）

| 项 | 值 |
|---|---|
| XNU beacon 运行 | 46610390003 **success**（提交 `0fb82a5`） |
| 主 CI 运行 | 46610380937 **success**（`validate` 1m11s，含新的状态段 harness 与相位测试） |
| 内核 SHA256 | **`f720de431732435f7c0db5e23a927109b1bf169b3e2e2ff530dbfbe736d2ae73`** |
| `arm_init.c` SHA256 | `e160209d5f96a8d42642ac58325ebab7da68a8d0f122d2cc189d2c0af3d4ad5d` |
| 生成 C 位置 | 快照 L581、黄带 L658、状态段 L674、`PE_init_platform` L699、青 L701、EARLY_BAR 解析 L791、品红 L977、`arm_vm_init` L1066 |
| 反汇编 | 黄 `mov w13, #-0x100`（0x79ec458）；状态段 `mov w10, #-0x8000`（橙）/`mov w12, #-0xffff01`（蓝），108 words 循环 `cmp #0x1b0`；`bl _PE_init_platform` 0x79ec530；紧随其后 `mrs TTBR0_EL1` 0x79ec534、青 `mov w1, #-0xff0001` 0x79ec598、清理 0x79ec710；EARLY_BAR 的 `bl _PE_parse_boot_argn` 0x79ec73c；第一个 skip 门禁的解析 0x79ec814 |
| 状态段 harness | `valid=1` → 108 蓝、`dirty=0`；`valid=0` → 108 橙、`dirty=0` |
| B0/B1 审计 | **PASS** |
| 同 SHA QEMU | 普通路径停在 `_arm_vm_init+0x0`；fixture args 无 `lumia-early-map`，**不验证**真机专用仪器路径 |
| 部署 | `H:\EFI\UniXNU\Payloads\kernel.macho` = `f720de43…` |
| 备份 | `D:\lumia950-backup\pp6-20261201T090453Z\kernel.macho.ea0b4a4822ea.before`（= `ea0b4a48…`） |
| 未写 | ADT `B2A6F000…`、`unixnu.toml` `D0849F0C…`、`BOOTAA64.EFI` `9D9311B3…` |

## 14. Round 7 提案：Round 6 回归的 A/B/C 最小差分（待批准，未构建）

依据上游审查与本地复核：`origin/main` 为 `77815936`，`f1d9750` 之后只有 dependabot 更新，没有新的内核实验；
Round 5 `ea0b4a48…` 黄带、Round 6 `f720de43…` 菜单无黄带（同机、同配置、只换内核）——Round 6 镜像回归成立。

### Cepheus 式入口静态复核（本地两份反汇编）

对比 `_arm_init`（`0xfffffff0079eb7f4` 起至 `0x79ec520`）：

- prologue 完全相同：`sub sp, sp, #0xe0` 与相同的 stp 保存序列，栈帧未变；
- 该窗口内指令数相同（844 条）；第一条 `mrs TTBR0_EL1`：R5 `0x79ebf28`，R6 `0x79ebf1c`（相差 12 字节）；
- 差异集中在寄存器分配（x22/x27/x25 等交换）、分支目标偏移与绝对地址常量；未发现新增的 `args` 读取或新的入口访存；
- 未能据此排除黄带之后的代码或布局效应，需要 A/B/C 隔离。

### A/B/C（以 Round 5 为基线，每次只加一个 Round 6 改动）

| 构建 | 基线 | 唯一新增 |
|---|---|---|
| A | Round 5 | 快照状态段（行 300 x0–107，蓝/橙） |
| B | Round 5 | post-PE 青色见证（行 301–307） |
| C | Round 5 | 品红改为行 301–307 + 每页独立缓存清理 |

先 A：若 A 无黄带，状态段或其布局效应是嫌疑；若 A 有黄带，再做 B，再 C。每个镜像只改一个变量。

### 硬件风险项（仅记录，本轮不试验）

- MSM8992 DTS 的 `arm,armv8-timer` 定义 PPI 2/3/4/1；按 GIC 标准虚拟定时器为 PPI 4 = INTID 20；
- Lumia 950 XL 真机记录虚拟定时器 PPI 20，而 QEMU 常用 27；
- 记入后续 `PE_init_platform` 返回、timer/WFE、`cpu_init` 阶段风险清单；不改代码、不试真机；
- GICv2：`PIDR2=0` 不能单独判定无 GIC，需 TYPER/IIDR 交叉确认；ITARGETSR 从 banked 读取；本轮不动。

### 构建条件

- 本机 Mac 虚拟机 `127.0.0.1:2222` 当前连接被拒（VM 未启动）；此前检查为裸系统（无 Xcode / CLT）。
- 按指示暂不使用 CI；本地不可构建时先不构建。
- 获批后只构建 A，并通过既有门禁（67 项 + 新增、`--check`、链接、反汇编核对、B0/B1、同 SHA 普通 QEMU 控制——注明不覆盖仪器路径）。

### 需要批准

- Round 7：只做 A（Round 5 + 仅状态段）的构建与一次受控冷启动；
- Mac VM 不可用时是否允许临时用 CI 构建 A；
- PPI 20 仅记入风险清单，本轮不试验。

### 审批与实现（2026-12-28）

用户临时批准：**只用 CI 构建 A**（Round 5 + 仅状态段）。

- `ci/boot-progress.py` 新增 `--status-only`：黄带与状态段保留、青色见证不注入、品红保持 Round 5 版本（行 300–307，单缓存范围）。
- `.github/workflows/xnu-beacon.yml` 新增 `variant` 输入（`all` / `A`）；A 时给 `--apply/--check` 传入 `--status-only`。
- 生成 C 检查已按变体区分；本地 `test-boot-progress-hook` 27 项通过、全量 67 项通过。
- B/C 仍未实现、未构建；本轮只构建 A，不部署（部署另需门禁与批准）。

### A 构建结果（2026-12-28）

| 项 | 值 |
|---|---|
| CI 运行 | 52207161814 **success**（`variant=A`，提交 `5d994ed`） |
| 内核 SHA256 | **`3fd6608396e7f3895967f6bcba9e0057aebf5540f57bd2c620b05a3e3a236bf4`** |
| `arm_init.c` SHA256 | `eaf117e73e87ef5980c80254159b8695236497fd3e4829f4e00e5df2e6d06d2c` |
| 生成 C 位置 | 快照 L581、黄带 L658、状态段 L674、`PE_init_platform` L699、**无青色**、Round 5 品红 L940、`arm_vm_init` L977 |
| 生成 C 核对 | 状态段含 `0xFF0000FFu`（蓝）/`0xFFFF8000u`（橙）；无 `0xFF00FFFFu`；品红为 `cover_row = 0; cover_row < 8` + `cover_written_first`（Round 5 版本） |
| 反汇编 | 黄 `mov w13, #-0x100`；状态 `mov w10, #-0x8000`（橙）/`mov w12, #-0xffff01`（蓝）；无青 `-0xff0001`；`bl _PE_init_platform` `0x79ec540` |
| B0/B1 审计 | **PASS** |
| 同 SHA QEMU | 普通路径到 `_arm_vm_init+0x0`；fixture args 无 `lumia-early-map`，未执行仪器路径 |
| 主 CI | 52207155458 **success**（validate 1m2s） |

**未部署**：本轮只获准构建 A；手机仍为 `ea0b4a48…`（Round 5）。部署与冷启动需另行批准。

### A 的入口静态复核（R5 vs A，Cepheus 式）

对比 `_arm_init` 从入口到黄带常量（`0x79eb7f4`–`0x79ec46c`）：

| 项 | R5 `ea0b4a48…` | A `3fd66083…` |
|---|---|---|
| prologue | `sub sp,sp,#0xe0` + 相同 stp 序列 | **完全相同** |
| 窗口内指令数 | 799 | **799** |
| 第一条 `mrs TTBR0_EL1` | `0x79ebf28` | `0x79ebf28`（相同地址） |
| 黄带常量 | `mov w13,#-0x100` @ `0x79ec46c` | 同地址同指令 |
| 差异性质 | — | 寄存器分配（x25/x26 交换）、分支目标偏移、`_memmove` 地址；**未发现新增 args 读取或入口访存** |

结论：仅加入状态段也会像 Round 6 一样改变黄带之前的寄存器分配与重定位地址；因此 A 若失去黄带，
不能直接等同于状态段代码本身出错，也可能是布局/代码生成效应——这正是 A/B/C 逐项隔离要回答的问题。

### A 产物的生成 C 执行测试（本地 host harness，2026-12-28）

对 `out/xnu-a/arm-init-after.c` 中实际生成的块运行（x86 host，AArch64 asm 行按测试约定剥离；asm 由目标 clang 构建编译）：

| 块 | 结果 |
|---|---|
| 快照 | `valid=1 count=9 first=5490304 last=5524864 p0=5488640 p8=5521408 levels=333333333` |
| 黄带（`valid=0`） | `dirty=0 bad=0 written=8640`（仍写满 8 行，哨兵未动） |
| 状态段（`valid=1`） | `blue=108 orange=0 dirty=0` |
| 状态段（`valid=0`） | `blue=0 orange=108 dirty=0` |

这说明 A 产物里的三个入口块在生成 C 语义上正确；真机结果仍待部署。

### B/C 变体工具就绪（2026-12-28，未构建）

- `ci/boot-progress.py` 新增 `--cyan-only`（B：Round 5 + 仅 post-PE 青色见证）与 `--magenta-only`（C：Round 5 + 仅行 301–307 品红/每页独立清理）；`--status-only` 保持 A。
- workflow 的 `variant` 输入扩展为 `all / A / B / C`。
- 本地 `test-boot-progress-hook` 29 项通过（9 项因无 cc 跳过）、全量 67/67 通过。
- B/C **未构建、未部署**；按计划等 A 的真机结果后决定是否使用。
