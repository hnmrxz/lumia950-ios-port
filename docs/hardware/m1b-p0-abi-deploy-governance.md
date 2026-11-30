# M1-B-P0：boot_args ABI 对齐与部署写入治理

2026-11-30。**允许改源码与测试，未构建、未部署、未连接手机、未写任何卷。**

> 复核补充见 `docs/hardware/m1b-p0-supplement-write-gate.md`（2026-11-30 复核 `25891e1` 之后的四个缺口：命令行写入窗口、
> 写入异常回滚、外部备份证明、并发与授权绑定）。本文中与补充文档冲突的表述，以补充文档为准：命令行不再只由
> `test-bootargs-abi.py` 的布局计算保证，而是由每个生产者在写入前拒绝超长行；`install-native-bringup.py` 也不再是
> "文档记录为例外"，它的每对象授权已经折进闸门。

## 1. boot_args ABI 对齐报告

| 项 | pinned XNU (`xnu-8796.141.3`, `pexpert/pexpert/arm64/boot.h`) | loader（改前） | loader（改后） |
|---|---|---|---|
| `CommandLine` 长度 | **608**（`BOOT_LINE_LENGTH`） | 1024 | **608** |
| `CommandLine` 偏移 | `0x6C` | `0x6C` | `0x6C` |
| `bootFlags` | **`0x2D0`** | `0x470` | **`0x2D0`** |
| `memSizeActual` | **`0x2D8`** | `0x478` | **`0x2D8`** |
| `sizeof` | **`0x2E0`** | `0x480` | **`0x2E0`** |

**为什么必须改**：`osfmk/arm64/start.s` 直接读 `[x0, BA_BOOT_FLAGS]`。旧布局下 XNU 从 `0x2D0` 读，而该处落在 loader 的 `CommandLine[1024]`
内部——命令行 <612 字节时读到的恰好是 0，看似无害；≥612 字节时会把**参数文本**当成 `bootFlags`。

**改动方式**：`ci/darwinboot-bootargs-abi.patch`（loader 源码不在本仓库，由 CI 拉取），在 `scripts/build-payload.sh` 中于既有两个
DarwinBoot 补丁之后应用；补丁把 `CommandLine[1024]` 改为 `[608]`，并把三个 `STATIC_ASSERT` 改成 `BootFlags 0x2d0`、
`MemorySizeActual 0x2d8`、`sizeof 0x2e0`，新增 `CommandLine` 长度断言。

**完整字段偏移（改后，双侧逐字段比对）**

| 字段 | XNU | loader |
|---|---|---|
| `Revision` / `Version` | `0x00` / `0x02` | `0x00` / `0x02` |
| `virtBase` / `VirtualBase` | `0x08` | `0x08` |
| `physBase` / `PhysicalBase` | `0x10` | `0x10` |
| `memSize` / `MemorySize` | `0x18` | `0x18` |
| `topOfKernelData` | `0x20` | `0x20` |
| `Video[6]` | `0x28`..`0x57` | `0x28`..`0x57` |
| `machineType` | `0x58` | `0x58` |
| `deviceTreeP` / `DeviceTree` | `0x60` | `0x60` |
| `deviceTreeLength` | `0x68` | `0x68` |
| `CommandLine` | `0x6C` | `0x6C` |
| `bootFlags` / `BootFlags` | `0x2D0` | `0x2D0` |
| `memSizeActual` / `MemorySizeActual` | `0x2D8` | `0x2D8` |
| `sizeof` | `0x2E0` | `0x2E0` |

**命令行规则**（`scripts/bootargs.py: validate_command_line`）：UTF-8 字节数 ≤ 607（留 NUL），禁止内嵌 NUL，**超长直接拒绝而非截断**
——截断会把问题推到一个恰好是 `start.s` 读 `bootFlags` 的边界上。这条规则由**每个生产者**在写入前调用（stager、配置检查器、
实验脚本、`deploy-early-map.py` 的 token 追加），并由 `scripts/check-bootargs-window.py` 审计全仓库，详见补充文档第 1 节。

## 2. 部署写入调用图（P0-B 前 / 后）

| 脚本 | 目标 | 改前 | 改后 |
|---|---|---|---|
| `deploy-kernel.py` | `MainOS: EFI/UniXNU/Payloads/{kernel.macho, .adt, DEPLOYED.txt}` | ❌ 直接 `copy2`，备份在卷内 `.prev` | ✅ 三个对象**各自** `write_protected`（各自备份/决策），备份在 `--backup-dir` |
| `swap-loader.py` | `EFIESP: EFI/BOOT/BOOTAA64.EFI` | ❌ 直接 `copy2`，备份在卷内 | ✅ `write_protected`；`--restore` 也走闸门；备份在 `--backup-dir` |
| `deploy-mainos-payload.py` | `MainOS: EFI/UniXNU/Payloads/**` | ❌ 直接 `copy2`，备份在手机侧 | ✅ **每个文件一个决策**，备份在 `--backup-dir`（外部） |
| `deploy-early-map.py` | 内核 + adt + 配置 | ✅ 已修 | 不变 |
| `phone-install.py` / `update-native-bringup.py` | EFI 树 | ✅ | 不变 |
| `install-native-bringup.py` | 整卷 | 自建强模型（卷身份 + 5 哈希 + 外部备份 + 回读） | 保留该模型；**每对象授权已折进闸门**（每对象恢复副本 + `authorise` + 回滚删除授权），见补充文档 4.3 |

**共享实现**：`scripts/boot-chain-io.py: write_protected()` ——
①目的存在则复制到 `backup_dir`（文件名含原哈希前 12 位，故第二次写不会覆盖第一次的恢复文件）；
②校验副本哈希 == 原对象；③`authorise(..., backup_matches=原对象)`；④写入；⑤**写后哈希校验**，失败则从备份**自动回滚**并报告。

## 3. 新增测试结果

| 套件 | 内容 | 结果 |
|---|---|---|
| `scripts/test-bootargs-abi.py` | 9 条：pinned 布局、改后逐字段一致、旧布局被报错、全字段比对、607 接受、608 拒绝、内嵌 NUL 拒绝、消息点名 `bootFlags` 地址、UTF-8 按字节计 | **9/9 通过** |
| `scripts/test-protected-writers.py` | 10 条：正常写入、缺备份目录拒绝、缺 reason 拒绝、缺 verify 拒绝、新 artifact 冒充备份拒绝、跨对象授权拒绝、写后不匹配**回滚**、dry run 不写、每次备份独立命名、审计能抓到未入闸门的写入者 | **10/10 通过** |
| `scripts/test-swap-loader.py` | 更新为“外部备份 + 哈希命名 + 恢复也走闸门”，新增“无备份目录拒绝”“拿别的东西当备份拒绝” | **9/9 通过** |
| `scripts/test-deploy-kernel.py` | 更新为“外部备份 + 三个对象各自入闸”，新增“无备份目录拒绝”“备份在卷外” | **8/8 通过** |
| 全套 `scripts/run-tests.py` | 含既有全部套件 | **62/62 通过，7 跳过（需输入）** |

## 4. CI 静态检查

新增步骤 `No protected writer bypasses the gate`：

```
python3 scripts/check-protected-writers.py     # 仓库级扫描
python3 scripts/test-protected-writers.py
python3 scripts/test-bootargs-abi.py
```

`check-protected-writers.py` 的规则：扫描 `scripts/*.py`；若文件**既**出现受保护路径标记（`EFI/UniXNU`、`BOOTAA64.EFI`、`bootarm.efi`、
`BootShim.efi`、`UEFI.elf`、`BCD`）**又**出现写入调用（`write_bytes`/`write_text`/`copy2`/`copyfile`/`shutil.move`/`unlink`/`rmtree`/`rename`），
则要求该文件 `import boot-chain-io`，否则失败。测试/暂存脚本走**显式允许清单**（每条写有理由），使豁免成为决定而不是意外。
当前：**160 个脚本全部通过**；自测用例会注入一个未入闸门的写入者并确认审计变红。

## 5. 修改文件清单与风险

| 文件 | 改动 | 风险 |
|---|---|---|
| `ci/darwinboot-bootargs-abi.patch`（新） | loader 结构对齐补丁 | 中：需上游 loader 源码形态与本地假设一致；CI 的 `git apply` 会在不匹配时失败（这是期望行为） |
| `scripts/build-payload.sh` | 应用上述补丁（幂等） | 低 |
| `scripts/bootargs.py`（新） | ABI 布局与命令行规则 | 低 |
| `scripts/boot-chain-io.py` | 新增 `write_protected()` + `WriteResult` | 中：三个脚本的行为改变（CLI 新增必填参数） |
| `scripts/deploy-kernel.py` / `swap-loader.py` / `deploy-mainos-payload.py` | 改为经闸门写入；新增 `--backup-dir`/`--reason`/`--verify` | 中：旧的“卷内 `.prev`”不再生成；文档需同步 |
| `scripts/test-bootargs-abi.py` / `test-protected-writers.py`（新） | 新增测试 | 低 |
| `scripts/test-swap-loader.py` / `test-deploy-kernel.py` | 更新到新契约 | 低 |
| `scripts/check-protected-writers.py`（新） | 仓库级审计 | 中：允许清单需随新脚本维护 |
| `.github/workflows/build.yml` | 新增审计步骤 | 低 |
| `scripts/run-tests.py` | 注册两个新测试 | 低 |

**未做**：未构建、未部署、未连接手机；loader 补丁**未在真实 EDK2 构建中验证**（本轮不允许构建），其正确性由 ①补丁文本与本地
`BootArgs.h` 的对照 ②`test-bootargs-abi.py` 的布局计算 ③CI 实际 `git apply` 三处保证——第三处要等下一次 allowed build 才能证实。
