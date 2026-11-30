# M1-B-P0 复核补充：命令行窗口、写入异常回滚、外部备份证明、并发与授权绑定

2026-11-30 复核 `25891e1` 之后的补充工作。**只改源码、测试、文档；未构建 EDK2/EFI/XNU，未部署，未连接手机，未写
EFIESP/MainOS/microSD，未解锁，未访问 eMMC，未做 B0/B1 补丁，未动 SDHCI/GPT/APFS。** pinned XNU ABI（`xnu-8796.141.3`）
仍是唯一权威，本轮没有改动任何字段语义。

四个缺口逐条对应：**(A)** loader 真正的 CommandLine 写入路径；(**B**) `write_protected()` 的失败路径；(**C**) 外部备份
必须可证明；(**D**) 并发与授权绑定 + 全仓库写入者审计 + `install-native-bringup.py` 自带安全模型复核。

---

## 1. (A) 命令行窗口：608 字节容量，607 字节文本 + NUL，拒绝而不是截断

### 1.1 复核发现：结构改了 608，写入路径还在 1024/1000

`25891e1` 把 `DARWIN_BOOT_ARGS.CommandLine` 改成了 608，但真正填这个窗口的四处仍带着旧数字：

| 位置 | 缺陷 | 后果 |
|---|---|---|
| `scripts/preflight-injectors.py`（改前 L55-68） | 手抄了一份 `boot_args` 模型：`char CommandLine[1024]`，且 `virtBase/physBase/memSize/topOfKernelData` 写成 `uint32_t` | 这个模型只要求"能编译"，所以两处漂移都不可见：它声称是 pinned 布局，实际偏移不是 |
| `scripts/stage-kernel.py`（改前 L184-186） | `if len(line) > 1000: fail(... "DarwinBoot's buffer is 1024")` | 1000 字符以内一律放行 → 1000 字节的行照样写进 `unixnu.toml`；`len()` 数字符不是字节；上限本身也错 |
| `scripts/stage-native-bringup.py`（改前 L211） | `args = "-v keepsyms=1 debug=0x100 cpus=1"` 直接写进配置 | 完全没有任何检查，配置来自第二个 stager |
| 16 个实验/部署脚本（`verify-*`、`read-identity-tables.py`、`trace-page-tables.py`、`check-staged-tree.py`、`bisect-switch-combinations.py`、`stage-phone-esp-skmem.py`、`deploy-early-map.py`） | 用 `re.sub(r'^args = "[^"]*"$', ...)` 自己拼 switch 列表，或给既有行追加 token | 开关列表变长就把命令行推过 607，没有人拦 |

### 1.2 修改

`scripts/bootargs.py` 现在是窗口的唯一出处：

- `COMMAND_LINE_CAPACITY = XNU_BOOT_LINE_LENGTH`（608）、`COMMAND_LINE_MAX_BYTES = COMMAND_LINE_CAPACITY - 1`（607）；
- `command_line_window()` → `{offset: 0x6c, first: 0x6c, last: 0x2cb, capacity: 608, max_bytes: 607, boot_flags: 0x2d0,
  struct_size: 0x2e0}`，由字段表算出而不是硬写；
- `validate_command_line()` 是唯一判断，违规时消息点名"至多 607 字节"和 `start.s` 读 `bootFlags` 的 `0x2d0`（以及 NUL 的
  `0x2cb`）；
- `config_with_command_line()`：把命令行放进 loader 配置的那一行，先校验再替换（唯一 `args = "..."` 行，否则报错），
  因此实验脚本能"延长"既有行而不必自己拼；
- `command_line_of()`：读回既有行，供追加类脚本使用；
- `render_xnu_boot_args_c()`：从字段表生成 preflight 用的 C 结构，附 14 条 `_Static_assert(offsetof(...))` 和
  `sizeof == 0x2e0`、`sizeof(CommandLine) == 608`。

调用链（每个都改到 607/608）：

```
board.toml [payload].kernel_args
      └─ scripts/stage-kernel.py: kernel_arguments()            -> validate_command_line()
             └─ render_config() 写 unixnu.toml 的 args = "..."  （唯一写入点）
                    └─ DarwinBoot 读配置 -> DARWIN_BOOT_ARGS.CommandLine[608]（补丁后）
                           └─ XNU 读 0x6C..0x2CB，bootFlags 在 0x2D0

scripts/stage-native-bringup.py: KERNEL_ARGS -> validate_command_line() -> menu_config()
scripts/check-payload.py: 每个 type="xnu" 条目的 args     -> validate_command_line()   （已 staged 的树也查）
scripts/deploy-early-map.py: add_token()                  -> validate_command_line()   （追加后校验）
13 个实验/观测脚本: config_with_command_line(...)         -> validate_command_line()
scripts/preflight-injectors.py: snippet_text()            -> bootargs.render_xnu_boot_args_c()
```

### 1.3 静态审计：`scripts/check-bootargs-window.py`（新）

扫描 `scripts/ ci/ payload/ tools/ drivers/ .github/` 下 333 个可执行形式文件（`.py .sh .ps1 .c .h .cpp .S .toml .yml .yaml
.patch`），三条规则：

1. **容量**：任何 `CommandLine[n]` / `command_line[n]` 声明、任何 `BOOT_LINE_LENGTH = n` / `COMMAND_LINE_CAPACITY = n`
   都必须是 608；
2. **生产者**：写出 `args = "..."` 的文件，或对命令行自带长度上限的文件，必须调用 `validate_command_line()`
   （或经过 `config_with_command_line()`）——`nargs="?"` 不算生产者，被 `\nargs` 转义不算漏网；
3. **补丁**：`ci/darwinboot-bootargs-abi.patch` 新增的声明必须是 608、删除的必须是历史 1024、`STATIC_ASSERT` 必须钉住
   `BootFlags 0x2d0`、`MemorySizeActual 0x2d8`、`sizeof 0x2e0`、`608, "command line length ABI"`。

豁免只有 3 条，且带理由；未被用到的豁免会被列出（而不是悄悄留着）；豁免表指向不存在的文件会直接失败：

| 豁免 | 规则 | 理由 |
|---|---|---|
| `bootargs.py` | 1 | 是 pin 的住处：它从 `XNU_BOOT_LINE_LENGTH` 派生容量，并保留 `LOADER_BOOT_LINE_LENGTH_BEFORE = 1024` 作为漂移的记录 |
| `darwinboot-bootargs-abi.patch` | 1/3 | 补丁的 `-` 行是改动前的 header，`+` 行由规则 3 校验 |
| `test-bootargs-abi.py` | 2 | 故意用旧的 1024 证明旧布局会被报成 mismatch |

文档（`docs/hardware/m1b-*.md`、`docs/evidence.json`）不在扫描范围，理由写在脚本 docstring 里：它们记录的是漂移本身，
改写就抹掉了证据。

### 1.4 ABI 模型的可编译证据（宿主侧，非构建）

生成的结构用 zig 交叉编译到 `aarch64-freestanding`：

```
zig cc -target aarch64-freestanding -std=gnu11 -Wall -Wextra -Werror -Werror=declaration-after-statement \
        -c build/local/preflight/snippet.c -o .../snippet-new.o      -> exit 0
```

把同一份文本里的 `char CommandLine[608]` 换成 1024 再编译，在断言处失败：

```
build/local/preflight/snippet-stale.c:44:16: error: static assertion failed due to requirement
  '__builtin_offsetof(struct boot_args, bootFlags) == 720': boot_args.bootFlags ABI
```

这是模型与 pinned 头文件一致的编译期证据（`source-reviewed` + 宿主 `-Werror` 编译），**不是** loader 的构建证据。

---

## 2. (B) `write_protected()` 的失败路径

改前：只有 `OSError` 被抓；写后哈希不符时回滚，但回滚失败只在消息里加一句 `RESTORE FAILED`，没有备份路径、
没有目标路径、没有原因，`WriteResult.restored` 之外没有别的信息；"目标原本不存在"的情形完全不回滚——写失败会在
受保护路径上留下一个未经校验的对象。

现在（`scripts/boot-chain-io.py`）：

- 写操作包在 `except Exception` 里，**任何**异常都进入回滚；`BaseException`（Ctrl-C / SystemExit）先回滚再抛出，
  不留半写的受保护对象；
- 备份存在时：从**已验证的备份**恢复，恢复后重新哈希，必须等于写前哈希；不等或恢复本身抛异常 → 明确
  `RESTORE FAILED`，消息含 **backup 路径、target 路径、错误原因** 与写前哈希，`WriteResult.restored=False`、
  `restore_error` 有值；
- 目标原本不存在时：删除写出的部分对象并确认它真的没了；删不掉则 `RESTORE FAILED` 并点名残留路径；
- 写后哈希不符（短写但不抛异常）走同一条回滚路径。

四条分开的测试（`scripts/test-protected-writers.py`）：

| 用例 | 注入方式 | 断言 |
|---|---|---|
| 部分写 + 异常 | writer 写入 `b"the new"` 后 `raise OSError(5)` | 拒绝、`restored=True`、目标字节回到原值、消息含备份路径 |
| 直接抛异常 | writer `raise OSError(28)` | 拒绝、消息含 `No space left on device` 与 `raised`、`restored=True` |
| 回滚本身抛异常 | writer 写坏；把 `shutil.copy2` 换成"目的地是目标就抛 `OSError(13)`" | `restored=False`、消息含 `RESTORE FAILED` + `Permission denied` + 备份路径 + 目标路径、目标仍是坏字节（不谎称已恢复） |
| 回滚后哈希不符 | writer 写坏；恢复时写入别的字节但不抛 | `restored=False`、消息含 `RESTORE FAILED` 与 `after the restore`（失败的是回滚后的哈希） |
| 新建失败 | 目标不存在，writer 写片段后抛 | 拒绝、`restored=True`（删除即回滚）、目标不存在、消息含 `nothing unverified is left` |
| 新建残留删不掉 | writer 在目标位置建目录后抛 | `RESTORE FAILED`、消息点名目标路径、目标确实还在（报告与事实一致） |

---

## 3. (C) 外部备份必须"可证明"，而不是"大概在别处"

改前：只要 `--backup-dir` 是给定路径就照写。备份落在同一个卷上时，卷坏了两者一起没——而"哈希相同"只证明两份文件一致，
不证明恢复材料能活下来。

现在 `prove_backup_is_external(destination, backup_dir, *, volume_root, volume_identity, backup_identity)`：

1. **路径证明**：给 `volume_root`（挂载根，如 `--mainos H:` / `--efiesp R:`）时，先用 `os.path.realpath` 解析目标、卷根
   和备份目录；目标必须在该卷下，备份目录不得等于或位于该卷内；
2. **身份证明**：给 `volume_identity` + `backup_identity` 时，两者都规范化（去花括号、大小写折叠）后必须不同；
   只给一半视为"无法证明"；
3. **都拿不出 → 拒绝**，并说明"没有东西证明恢复材料能在写入后存活"；
4. 解析走 realpath，因此**指向卷内的符号链接/junction 会被识破**（而不是被相信）；
5. 证明在**每次**写入时做两遍：进入时一遍用于计划，持有该目标的互斥锁后再证明一遍——挂载点可能在两次之间移动。

调用者都带上了卷根：`deploy-kernel.py`（`--mainos`）、`swap-loader.py`（`--efiesp`）、`deploy-mainos-payload.py`
（`--phone`，也就是 MainOS 根）。哈希命名的备份已存在时：**校验内容而不是覆盖**——内容等于写前哈希则复用
（`WriteResult.backup_reused=True`），不等则拒绝，并保留那份恢复材料原样。

测试覆盖：MainOS 卷内备份被拒（卷内不会创建任何东西）、EFIESP 卷内备份被拒、**经 symlink/junction 进入卷内被拒**
（Windows 上自动退化为 `mklink /J` junction，实测该用例通过并命中 realpath 判定）、目标不在给定卷上被拒、
完全无法证明被拒、两个不同卷身份可接受、相等/只有一半身份被拒、已存在且内容一致的备份被复用、已存在但内容不符被拒。

---

## 4. (D) 并发、授权绑定，以及全仓库写入者审计

### 4.1 门禁本身

- **每目标互斥**：`target_lock(destination)` 用规范化真实路径作键，整段"备份→决策→写入→校验"在锁内完成。进程内语义
  （部署脚本一次运行一个进程；FAT 卷上再放锁文件等于多一个不受保护的对象），这一点写进 docstring。
  测试：两个线程同时写同一目标，事件序列必须是 `enter A, leave A, enter B, leave B`，互不交错，且各自保留自己替换掉的
  那份对象。
- **写前复核目标**：进入锁后重新 `exists()`，与调用者声明的状态不符即拒绝（"the state ... changed while the request was
  being prepared"）；决策之后、写入之前再哈希一次，与决策绑定的字节不符即拒绝；无法复核（读失败）同样拒绝。
- **授权绑定对象而不是文件名**：`authorise(..., expect_sha=...)` 要求调用者说出"哪个字节序列"；决策记录
  `Decision.object_sha`。对象换了内容 → `refused: ... the authorisation covers an object, not a path`；对象已消失 →
  `refused: ... is not there any more`。`write_protected` 自己就用写前哈希调用它，并在写入前比对
  `decision.object_sha`。测试：决策后换内容被拒；为已消失对象下决策被拒；`authorise` 之后对象被换掉 → 整体拒绝且不写。
- **状态无法确认即拒绝**：调用者说"已存在"而卷上没有（或反之）→ 拒绝，且不创建它声称已存在的对象。

### 4.2 全仓库审计：`scripts/check-protected-writers.py`（重写）

改前只看 `scripts/*.py` 和一小撮 Python 调用。现在：

- 扫描 `scripts/ ci/ ci-tools/ tools/ drivers/ payload/ .github/`，共 **193** 个文件；
- 写入标记按语言分：Python（`write_bytes`/`write_text`/`open(...,"wb")`/`copy2`/`copyfile`/`copytree`/`shutil.move`/
  `unlink`/`rmtree`/`rmdir`/`os.replace`/`os.rename`/`.rename(`/`.touch(`/`.mkdir(`/`.write(`）、shell（`cp`/`mv`/`rm`/`dd`/
  `tee`/`install`/`truncate`/`sed -i`/重定向）、PowerShell（`Set-Content`/`Out-File`/`Copy-Item`/`Move-Item`/`Remove-Item`/
  `Rename-Item`/`[IO.File]`/`bcdedit`/`/import`/`/export`）、workflow（`cp`/`dd`/`mv`/`rm`/`tee`/重定向/`python scripts/`）；
  **`os.replace`/`os.rename`/`Path.rename` 与 `open(...,"wb")` 都算写入**——rename 一样是替换受保护对象；
- "入闸门"的判定收紧为：**Python 文件既要提到 gate 路径、又要真的调用**
  （`authorise(`/`write_protected(`/`target_lock(`/`prove_backup_is_external(`）。在注释里提一句不算——否则 workflow 里
  引用了 `boot-chain-io.py` 就会被误判成"已入闸门"；
- 豁免 **71** 条，每条带**类别 + 理由**（gate/test/stager/reader/artifact/rehearsal/wrapper/host-store/ci），
  其中 3 个 PowerShell BCD 脚本的理由是：bcdedit 通过操作系统改 store，本仓库无法对 store 逐字节哈希；它们各自先
  `/export` 备份、拒绝不认识的 store，且不写卷上任何文件；
- 豁免表指向不存在的文件 → 审计失败；已不再需要的豁免会被列出（`--list`）。

结果：`checked 193 files ... every writer of a protected path goes through the gate, or is one of 71 allowed files with a
written reason`。自测覆盖三类注入：未入闸门的 Python 写者、一个 shell `cp` 写者、一个 `os.replace` 写者，三者都必须
让审计变红。

### 4.3 `install-native-bringup.py` 的自带安全模型复核（单独结论）

复核结论：**备份 ✓、卷身份 ✓、写后校验 ✓、回滚 ✓、授权 ✗、并发/复核 ✗**，因此按任务要求**把缺的部分折进闸门**
（其余保留，理由见下）。

| 维度 | 改前 | 改后 |
|---|---|---|
| 备份 | 整卷 tar + `fallback-rescue.efi` + `before.json`，写后自校验 | 保留；**新增**每对象恢复副本 `objects/<name>.<sha12>.before`（哈希命名、已存在则校验不覆盖） |
| 卷身份 | `measured_phone()`：FAT 大小 33276416、partition GUID（可选）、USB、非启动卷 + 5 个 CRITICAL 哈希 | 保留；**新增**回写 fallback 之前再 `measured_phone()` 一次（不是 `phone_identity`：此时 payload 已在卷上） |
| 授权 | 无（`--apply` 即写） | **新增**每个对象一次 `GATE.authorise(replace/delete, backup=该对象副本, reason, verify, expect_sha=当前字节)`；拒绝即停，卷上一个字节都不动 |
| 写后校验 | 回读全部文件 + 未触碰文件哈希不变 | 保留；写入走 `write_authorised()`，锁内复核 `decision.object_sha` |
| 回滚 | `--restore`：按 before.json + tar 恢复/删除 | 保留；**新增**每条恢复与每个删除都要过闸门（恢复=受保护替换，删除=受保护删除） |
| 备份卷分隔 | macOS：`BACKUP_VOLUME` 且整盘不同；Windows：仅比较盘符 | **新增** realpath 解析后不得嵌套（junction/symlink 指向手机卷 → 拒绝），再叠加原有规则 |

为什么保留它的写入实现（`tempfile` + `fsync` + `os.replace` + 回读）而不整段改成 `write_protected()`：它是整卷事务
（tar 记录 + before.json + 原子替换），`write_protected()` 是单对象事务；把整卷语义塞进单对象闸门会得到两套日志而
不是一套。折进闸门的是它真正缺的那一层——**每对象的授权**。

新增测试：每对象恢复副本存在且字节正确；闸门拒绝时不写卷上任何东西；`--restore` 的删除被拒时文件留在原处；
备份目录经链接落入手机卷被拒。

---

## 5. 测试与审计的实际结果

| 套件 | 内容 | 结果 |
|---|---|---|
| `scripts/test-bootargs-abi.py` | 容量唯一出处、字段偏移、607 接受 / 608 拒绝 / 内嵌 NUL、UTF-8 按字节、生成模型含 608 与全部 offset 断言、配置行替换 | **14/14 通过** |
| `scripts/test-bootargs-window.py`（新） | 各生产者（stager 边界、board.toml、native stager、配置检查器、实验脚本源头检查、deploy-early-map token）、审计对树/伪造 1024/伪造未入闸门生产者/补丁放宽 | **15/15 通过** |
| `scripts/test-boot-chain-io.py` | 既有闸门行为 | **9/9 通过** |
| `scripts/test-protected-writers.py` | 既有 10 条 + (B) 6 条 + (C) 8 条 + (D) 7 条 + 审计 4 条 | **34/34 通过** |
| `scripts/test-swap-loader.py` | 外部备份、卷内备份拒绝、哈希命名、恢复也走闸门 | **10/10 通过** |
| `scripts/test-deploy-kernel.py` | 三个对象各自入闸、外部备份 | **8/8 通过** |
| `scripts/test-deploy-early-map.py` | 追加 token 后仍须在窗口内 | **11/11 通过** |
| `scripts/test-native-install.py` | 既有 53 条 + 折进闸门的 4 条（Windows 后端另有 1 条链接用例按依赖跳过） | **57/57 通过，8 跳过（依赖）** |
| `scripts/test-protection-is-wired.py` | 既有接线断言 | **8/8 通过** |
| `scripts/run-tests.py` 全套 | 自包含套件 | **63/63 通过，7 跳过（需输入）** |
| `scripts/check-protected-writers.py` | 全仓库 193 个文件 | **通过**（71 条带理由豁免） |
| `scripts/check-bootargs-window.py` | 全仓库 333 个文件 | **通过**（3 条带理由豁免） |
| `python -m py_compile`（新增/改动脚本） | 语法 | **通过** |

CI 步骤 `No protected writer bypasses the gate, and no command line outgrows the ABI` 现在运行四个检查：
`check-protected-writers.py`、`test-protected-writers.py`、`check-bootargs-window.py`、`test-bootargs-window.py`，
并保留 `test-bootargs-abi.py`。

---

## 6. 改动的文件与风险

| 文件 | 改动 | 风险 |
|---|---|---|
| `scripts/boot-chain-io.py` | 失败路径、外部备份证明、每目标互斥、授权绑定对象、卷内备份拒绝、备份复用 | 中：`write_protected` 现在**要求**卷根或卷身份，所有调用者已同步；漏传就是拒绝，不是静默通过 |
| `scripts/check-protected-writers.py` | 重写为跨语言、跨目录审计；"入闸门"要求真的调用 | 低：豁免表需随新文件维护；指向不存在文件会失败 |
| `scripts/check-bootargs-window.py`（新） | 命令行窗口审计 | 低 |
| `scripts/bootargs.py` | 容量常量、窗口、两个配置助手、C 模型生成、容量查找 | 低 |
| `scripts/preflight-injectors.py` | 手抄结构 → 生成结构 | 低：需要 `scripts/bootargs.py` 可导入（同目录） |
| `scripts/stage-kernel.py`、`stage-native-bringup.py`、`check-payload.py`、`deploy-early-map.py` | 命令行改由 `bootargs` 校验 | 低：超长行从"写到手机"变成"当场失败" |
| 13 个 `verify-*` / 观测脚本 | `re.sub` 拼 `args` → `config_with_command_line()` | 低：只影响 out/ 下的演练副本 |
| `scripts/deploy-kernel.py`、`swap-loader.py`、`deploy-mainos-payload.py` | 传卷根 | 低 |
| `scripts/install-native-bringup.py` | 折进闸门（每对象授权、链接解析、写前再识别） | 中：CLI 行为更严（备份卷分隔、删除授权）；默认 reason/verify 已给出，无需新增必填参数 |
| `scripts/test-*.py` | 新用例；`test-swap-loader.py` 的假卷改为子目录（备份因此真的在卷外） | 低 |
| `.github/workflows/build.yml` | 审计步骤、py_compile 列表 | 低 |
| 本文档 + `docs/hardware/m1b-p0-abi-deploy-governance.md` | 记录与修订 | 低 |

---

## 7. 明确没有做的事

- **未构建**：EDK2/EFI（`build-payload.sh` 未运行）、XNU 未编译、`ci/darwinboot-bootargs-abi.patch` **未在真实 EDK2 构建中
  验证**；补丁的正确性只有三处保证：补丁文本与本地 `BootArgs.h` 的对照、`test-bootargs-abi.py` 的布局计算、CI 的
  `git apply`。第三处要等下一次允许的构建。
- **loader 自身的 C 拷贝点没有改**：DarwinBoot 源码不在本仓库（由 CI 拉取），本轮不构建 EFI，因此补丁仍是"只改布局"。
  "607 + NUL"在仓库侧的每个生产者上强制（stager、配置检查器、实验脚本），并生成/断言了内核侧的 ABI 模型；loader 内部
  那份 `StrCpy`/`UnicodeStrToAsciiStr` 的实际长度检查**仍未被本仓库的证据覆盖**，这是已知缺口而不是已解决项。
- **未部署**：没有运行 `deploy-kernel.py`/`swap-loader.py`/`deploy-mainos-payload.py`/`install-native-bringup.py` 的真实路径；
  所有测试都在临时目录里造"卷"。
- **未连接手机**，**未写 EFIESP/MainOS/microSD**，**未解锁**，**未访问 eMMC**，**未做 B0/B1 补丁**，**未动 SDHCI/GPT/APFS**。
- **证据等级**：本轮全部是 `source-reviewed` + `host-tested`（宿主 Python 测试与一次 aarch64 交叉编译的 ABI 断言）。
  没有 `ABI-compiled` 的 loader、没有 `EFI-tested`、没有 `hardware-tested`，`board.example = true` 保持不变。
