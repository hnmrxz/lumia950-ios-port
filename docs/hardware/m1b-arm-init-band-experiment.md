# M1-B：arm_init 红带实验（构建与判读计划）

2026-12-01。**计划与执行记录；真机只允许一次冷启动。**

## 1. 目的

B0/B1 已证明内核执行并到达 `common_start`。本实验加一个**第三个、位置独立**的信标：`arm_init` 红带，用来判断执行是否越过
`common_start` 的页表/MMU 初始化、进入 `arm_init`。

- 红带 = 仓库既有的 early-map 仪器，经 `--band-row 300` 从行 8–15 移到 **行 300–307**；
- 行 300 在 Loader 绿块（0–119）之外，也远离 B0（200）/B1（202）；
- 只增加这一个仪器；不改 MMU 初始化顺序，不改启动参数，不改配置。

## 2. 构建

工作流 `.github/workflows/xnu-beacon.yml`（dispatch-only，`beacons=both`）在编译前依次：

1. `ci/entry-beacon.py --b0 --b1 --apply/--check`（B0 蓝、B1 青）；
2. `ci/boot-progress.py --band-row 300 --apply/--check`（arm_init 红带，行 300–307）；
3. 编译链接 → `llvm-objdump` → `check-beacon-macho.py --expect both`（硬门禁）。

**GPT 自检默认关闭**：`AFTER_VM_INIT_MARKER` 里的 `lumia_gpt_selfcheck()` 拆成 `--gpt-selfcheck` 可选项，本次不注入，因此不依赖
`ci/inject-gpt-parser.py`，也不会因为 parser 链接问题挡住红带实验。进入 eMMC/GPT 阶段再启用它。

构建前还有两道“不吞错”的检查：bootstrap 那次预期失败的构建用 `$?` 捕获原始退出码并只接受“缺 pthread 归档”这一种原因；独立 pthread
builder 的退出码、生成的非空归档都会被显式检查。

产物：内核 Mach-O + SHA256、`start-after.s`、`arm-init-after.c`（含 `row = 300`）、构建日志、反汇编审计报告。

## 3. 部署

只替换 `H:\EFI\UniXNU\Payloads\kernel.macho`：

```
python scripts/deploy-early-map.py --efiesp R: --mainos H: --kernel <构建产物> --no-adt \
  --expect-sha256 <新 SHA256> --backup-dir D:\lumia950-backup\arminit-<UTC> --apply
```

闸门会：证明备份在卷外 → 备份（哈希命名）→ 逐对象授权 → 写入 → 读回校验；失败自动回滚。配置、ADT、BOOTAA64.EFI 不写。

## 4. 真机：一次冷启动 + 完整屏幕照片

等待 ≥120 s，拍**完整屏幕**（最上沿、行 200/202 与 300/307、底部）。

## 5. 判读

| 显示 | 结论 | 下一步 |
|---|---|---|
| 蓝 + 青 + 红（行 300） | 已到 `arm_init` | 谈 boot_args / VM 阶段 |
| 蓝 + 青，无红 | 故障在 B1 后、`arm_init` 前 | 设计 B2 精确定位 `common_start` 段 |
| 蓝，无青 | 故障在 `_start` 与 `common_start` 之间 | 复核该段插桩 |
| 无蓝 | 先排查部署身份、framebuffer、缓存、启动链 | 不断言内核未执行 |

证据等级：最多 `hardware-tested`（入口+arm_init 执行）；红带出现仍**不是** `XNU-entry-tested`，更不是 BSD。

## 6. 风险

- 红带代码是既有 early-map 路径，之前已在真机画出过红带（行 8–15），改的只有行号与配套的 cache 清理、页范围检查；
- 三个循环与两处页边界必须一起移动，静态测试已断言（`test_the_band_row_can_be_moved_without_losing_its_cache_cleaning`）；
- 若红带未出现，先确认照片上确实有蓝/青、且部署哈希与构建一致，再谈"未到 arm_init"。
