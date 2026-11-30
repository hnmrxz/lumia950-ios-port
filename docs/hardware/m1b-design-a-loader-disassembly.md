# M1-B 设计 A：DarwinBoot.efi 只读反汇编审计

2026-11-30。**只读**：未修改任何 EFI、loader、XNU 或内核载荷；未构建；未连接真机；未写任何卷。
输入文件：`out/payload/EFI/UniXNU/Drivers/DarwinBoot.efi`

## 1. 二进制身份核验

| 项 | 值 |
|---|---|
| 大小 | 26,624 字节 |
| SHA-256 | `32965db888c8bcfee4922e1f230bfd2f60bfddd56a5c7ca25ee6a76f9529f746` |
| 与文档一致 | `docs/hardware/boot-chain-preservation.md:28` 记录 `32965db8…`，**一致** |
| 格式 | PE32+（`0x20b`），Machine `0xaa64`，入口 RVA `0x1050`，ImageBase `0` |
| 节区 | `.text` rva `0x1000` size `0x407c`；`.rdata` rva `0x6000`；`.data` rva `0x8000`；`.pdata` rva `0x9000`；`.reloc` rva `0xa000` |

**证据等级**：host-tested（哈希与 PE 解析在主机完成）。真机上 `EFI\UniXNU\Drivers\DarwinBoot.efi` 的哈希**尚未回读**，因此“手机上跑的就是这一份”仍属未证实。

## 2. `ExitBootServices` 调用分析

关键字符串（`.rdata`，rva 均给）：

| 字符串 | rva |
|---|---|
| `CurrentEL %lu  SCTLR_EL1 0x%lx  TCR_EL1 0x%lx` | `0x6dd0` |
| `entry words %08x %08x %08x %08x` | `0x6e18` |
| `DARWINBOOT: hand-off to the kernel` | `0x6f21` |
| `Exiting boot services. A green bar across the top` | `0x7261` |

控制流（rva）：

```
0x27a4  mov x20, xzr                 ; attempt = 0
0x27a8  x22 = 0x8090                 ; 全局：{ ImageHandle @+0x00, BootServices @+0x10 }

0x27b0  cmn x20, #3 ; b.eq 0x285c    ; 尝试 3 次后放弃
0x27b8..0x27dc  blr [BootServices + 0x38]   ; GetMemoryMap(MapSize, Map, MapKey, DescSize, DescVer)
0x27e0  tbz x0, #63, 0x27ec          ; status 无错误位(bit63) → 继续
0x27e4  cbz x20, 0x2874              ; 首次 GetMemoryMap 失败 → 报错路径
0x27e8  bl 0x345c                    ; 否则进入 0x345c（见下）——不返回

0x27ec  x8 = [0x8090+0x10] = BootServices
0x27f0  x1 = MapKey
0x27f4  x0 = [0x8090] = ImageHandle  ← **传的是自己的 image handle**
0x27f8  x8 = [BootServices + 0xE8]   ; ExitBootServices（EFI_TABLE_HEADER 0x18 + 0xD0）
0x27fc  blr x8
0x2800  tbnz x0, #63, 0x283c         ; bit63=1 → 失败

; ---- 成功路径（status OK）----
0x2804..0x2818  x0=[sp+0x50] x2=[sp+0x90] x3=[sp+0x78] x4=[sp+0xb0]
0x2804  x8=[sp+0xd0] ; 0x2808 x9=[sp+0xc0]
0x281c  x5 = x8 * x9
0x2820..0x282c  x1 = ([sp+0xf30] + x2) − [sp+0xf20]   ← entry 计算
0x2830  bl 0x4fe8                    ; **DarwinEnter**（不返回）
0x2838  b 0x2844                     ; 不可达（0x4fe8 以 br x1 结束）

; ---- 失败路径（status 错误）----
0x283c  cmp x0, x26 ; b.eq 0x2848    ; 若等于 x26 → 重试
0x2844  bl 0x345c                    ; 否则进入 0x345c（不返回）
0x2848  sub x20, x20, #1 ; b 0x27b0

; ---- 三次都失败 ----
0x285c  bl 0x345c                    ; 不返回
```

**`0x345c` 是什么**：`str x19,[sp,#-0x20]!` 后循环 `ldr x8,[0x8060]; cmp x8,[0x8060]; b.ne …; bl 0x1038`，而 `0x1038` 是 4 条 `nop` + `ret`。即**自旋不返回**（等价 `CpuDeadLoop` 的包装）。

**结论（静态可证）**：

1. `ExitBootServices` 的返回状态**被检查**（`bit63` = `EFI_ERROR` 位）；
2. **成功** ⇒ 走 `0x2804` 计算 entry 并进入 `DarwinEnter`（`0x4fe8`）；
3. **失败且 status == x26** ⇒ 重试；**其它错误** ⇒ `0x345c` **硬停**；
4. 三次都失败 ⇒ `0x285c` ⇒ `0x345c` **硬停**；
5. 硬停时**不再输出任何东西**，屏幕停在最后打印的那一页 —— 与真机观察完全一致。

## 3. 最终跳转分析

`0x4fe8` 即 `DarwinEnter`（Entry.S），指令序列：

```
0x4fe8  msr daifset, #0xf          ; 屏蔽全部中断
0x4fec  cbz x4, 0x5014             ; x4=填充起点；0 则跳过
0x4ff0..0x500c  以 8 字节步进写 0xFF00FF00（纯绿、不透明）
0x5010  dsb sy
0x5014..                        ; 清 SCTLR_EL1 的 M/C/I
0x5054  mrs x4, sctlr_el1
0x5064  msr sctlr_el1, x4
0x506c  tlbi vmalle1
0x5078  br x1                      ; ← **真正的内核跳转**
```

| 项 | 结论 |
|---|---|
| 跳转指令 | `br x1` @ `0x5078` |
| 目标寄存器 | `x1`，由 `0x2820..0x282c` 计算：`(Kernel.Entry + Address) − Kernel.Base` |
| 调用参数 | `x0=[sp+0x50]`、`x3=[sp+0x78]`、`x4=[sp+0xb0]`（绿条填充起点）、`x5=[sp+0xd0]*[sp+0xc0]`（填充长度来源） |
| 进入内核时 MMU/缓存 | **关**（`msr sctlr_el1` 清位后 `tlbi`，再 `br`） |

## 4. 地址来源分析

| 值 | 来源 | 判定 |
|---|---|---|
| `entry=…` 打印值 | `0x264c..0x2654`：`x2 = ([sp+0xf30] + x19) − [sp+0xf20]` | 与跳转**同一表达式、同一来源**：打印值 == 跳转目标 |
| `entry words` | `0x2690..0x2710`：对同一地址分四次读 32 位（`0x3e7c`）后打印 | 打印出的 `140006F5 00000000 00000000 00000000` 是**在跳转目标处读到**的内容 |
| 镜像事实 | `__start` = `0xFFFFFFF007405488`，首字 `0x140006F5` = `b _start_first_cpu`；该字在 18.9 MB 镜像中**仅出现一次**，位于 fileoff `0x401488` | 若跳转目标为 `0x27C05488`（fileoff `0xC01488`），读到的是 `__LINKINFO` 的 ASCII，**不可能**打印出 `140006F5` |
| 照片转录 | `entry=0x27C05488` | **转录错误**：应为 `0x27004000 + 0x401488 = 0x27405488`（点阵字体 4→C） |
| 照片转录 | `args=0x29AFC000` | 预测 `0x282FC000`（8→9、2→A） |

**由此可以静态推断**：loader 打印的 entry words 与真实 `__start` 首字一致 ⇒ **loader 的 entry 实际上指向 `__start`**；照片上的 `0x27C05488` 是转写误差。

## 5. 结论分级

**静态反汇编已证明（source-reviewed + host-tested）**

1. 该二进制与文档记录同哈希、同大小；是 PE32+ AA64 驱动；
2. `ExitBootServices` 的返回值被检查；成功才进入 `DarwinEnter`，失败走 `0x345c` 硬停；
3. 跳转点是 `0x5078` 的 `br x1`，目标 = `(Kernel.Entry + Address) − Kernel.Base`，与面板打印的 `entry=` **同一表达式**；
4. `DarwinEnter` 在跳转前屏蔽中断、清 SCTLR 的 M/C/I、`tlbi`，并（当 `x4≠0` 时）以 `0xFF00FF00` 纯绿填充一段内存；
5. 面板上的 `entry words 140006F5…` 只可能来自真实 `__start` ⇒ 打印的 entry 实为 `0x27405488`。

**仍需真机才能确定（hardware-tested 缺）**

1. 手机上的 `DarwinBoot.efi` 是否就是这份哈希（未回读）；
2. EBS 到底是成功还是失败（即：绿条是否由 `0x4fe8` 的填充产生）；
3. `x1` 的运行时值（受 `Address`/`Kernel.Base` 影响）；
4. 跳转后内核是否执行、死在哪一层（本设计不回答）。

## 6. 绿条归属：一个新的可判定点

`0x4fec..0x500c` 的填充是 **`0xFF00FF00` 纯绿、无边框、按 8 字节步进**，长度来自 `x5=[sp+0xd0]*[sp+0xc0]`。
而照片上的色带**上沿有一条橙红线**——该填充**不可能**产生这种边。

因此有两种可能，**二者必居其一**：

| 可能 | 含义 | 下一步 |
|---|---|---|
| 照片的绿条是**菜单/固件**画的 | EBS 可能**从未成功** ⇒ `0x345c` 硬停，内核从未获得控制权 | 校正绿条来源（见下） |
| 照片的绿条是 `0x4fe8` 画的 | EBS 成功 ⇒ 已执行 `br x1` ⇒ 故障在内核 `start.s` | 转设计 B |

**零成本校正办法（建议，仍属只读）**：对同目录的 `EFI/UniXNU/UniXNU.efi`（菜单）做同样的颜色常量与字符串扫描，确认橙红线是否由菜单绘制。若确认是菜单⇒ EBS 失败成为主假设。

## 7. 对项目状态表的建议

| 项目 | 状态 |
|---|---|
| UniXNU 真机启动 | 已验证 |
| DarwinBoot 载荷读取 | 已有真机证据 |
| handoff 参数准备 | 已有真机证据 |
| **EBS 成功** | **尚未证实**（本审计给出判定方法，未判定） |
| 最终跳转实际发生 | 尚未证实 |
| `XNU_ENTRY` | 尚未证实 |
| `arm_init` | 尚未证实 |
| BSD 初始化 | 尚未证实 |
| eMMC / GPT / APFS | 未进入真机验证 |

**M1 验收标准不变**：真机多次冷启动稳定进入 BSD 初始化。

## 8. 设计 A2：菜单二进制（UniXNU.efi）只读扫描

输入：`out/payload/EFI/UniXNU/UniXNU.efi`
- 94,208 字节，SHA-256 `9d9311b39a252861840d8db521d655318b4b41d4f8237b7bb949411ab96b04e9`
- PE32+，Machine `0xaa64`，5 个节区（`.text` rva `0x1000`、`.rdata` rva `0x11000`…）
- 该哈希与真机曾记录的 loader 版本 `9d9311b3…` 一致（部署记录），但**手机上的文件未在本轮回读**

### 8.1 颜色常量比对

| 检查 | 菜单 `UniXNU.efi` | loader `DarwinBoot.efi` |
|---|---|---|
| 以 `mov w, #0xff00` + `movk #0xff00, lsl #16` 构造 `0xFF00FF00`（纯绿） | **无** | **有，唯一一处，位于 `0x4ff8/0x4ffc`（DarwinEnter 内）** |
| `.rdata` 中不透明的 32 位颜色值 | 无可识别项 | 无可识别项 |
| 引用 `0x4fe8`（DarwinEnter）的调用点 | 不适用（不同二进制） | **仅 1 处：`0x2830`，即 EBS 成功路径** |

`.text` 全量反汇编检索（菜单 94 KB / loader 26 KB）均未发现其它构造纯绿的序列。

### 8.2 绿色色带的来源鉴别

| 分类 | 判定 | 依据 |
|---|---|---|
| **MENU_BAND_CONFIRMED** | ❌ 不成立 | 菜单二进制中**不存在**任何纯绿 `0xFF00FF00` 的构造；`.rdata` 中也无对应像素值。菜单未找到产生该色带的绘制逻辑 |
| **DARWINENTER_FILL_COMPATIBLE** | ✅ 成立 | 纯绿 `0xFF00FF00` 在整个工具链中**只有** DarwinEnter 的填充会产生（`0x4ff8`），而该代码的**唯一调用点**是 EBS 成功分支（`0x2830`）。照片色带的颜色与该填充一致 |
| **INCONCLUSIVE** | ⚠️ 仅适用于橙红上边 | 橙红色在**两个二进制中都找不到**对应常量或绘制逻辑，因此该边沿不能归给二者之一：可能是未被填充覆盖的既有 framebuffer 内容（菜单/固件）、填充起点与行边界造成的残留、或拍摄/面板因素 |

### 8.3 由 A2 得到的推断（不是证明）

若照片中的绿色区域确为 DarwinEnter 的填充，则 **EBS 返回成功**，随后执行了 `msr sctlr_el1`（清 M/C/I）、`tlbi vmalle1` 与 `br x1`。
也就是说，**内核获得了控制权**，但没有产生任何可见输出 —— 这与“内核在 `start.s` 阶段静默失败”一致，而不是“EBS 失败硬停”。

**证据等级**：`host-tested`（静态）+ 硬件事后照片（`hardware-tested` 仅到“色带存在”）。
**不能**据此升级 `XNU-entry-tested`：色带只证明跳转前的 loader 代码执行，不证明 `br x1` 之后核内首条指令执行（核内无仪器）。

### 8.4 仍未闭合的问题

1. 手机上的 `UniXNU.efi` 与 `DarwinBoot.efi` 哈希未回读（本轮用暂存副本）；
2. 填充的运行时范围（`x4`、`x5`）未知，无法把色带的**几何**与代码一一对上；
3. 橙红上边的来源未定（见 8.2 第三行）；
4. 跳转之后核内是否执行，仍需核内仪器（设计 B）或 loader 侧 sentinel（设计 C）。
