# go-kunpeng-migration 外部自测体系

对 `go-kunpeng-migration` Skill 的**全部资产与脚本**生成并保留测试用例与断言，
用于持续回归。测试对 Skill **只记录、不修改**（只读哨兵强制）。

## 总原则（用户指令固化）

1. **只记录不修改**：发现问题记入 `reports/problems.md`（测试版本 + 通过/未通过项），
   不直接改 skill；运行前后对 skill 树做哈希快照，任何漂移记为 harness 级违规。
2. **信息边界**：允许使用硬件信息与项目布局信息；安全加密信息一律不采集不记录。
3. **真机层**：部分测试在 920B 执行（`lib/remote.py`）；
   `/home/clq716/Workspace/kunpeng-migration` 下的真实项目（排除 `*-arm-migration`/
   备份/skill 副本，见 `lib/projects.json`）仅作最小化辅助测试，全部在 `/tmp`
   工作目录内进行，项目源码零接触。
4. **覆盖口径**：文件级 100%（每个资产/脚本文件 ≥1 断言或用例）；脚本另测行覆盖率
   并如实记录百分比，未达行级 100% 登记为缺口。

## 目录

```
run_all.py                 # 编排器: --stage assets|scripts|remote|all
plan9_asset_selftest.py    # 子命令: integrity/atoms/operators/build-check/
                           #   kernel-build/recipe-check/region-func/syntax
lib/                       # common(skill 解析/哨兵/报告) remote(920B) matrix(覆盖矩阵)
testcases/                 # ★ 常驻用例与断言（回归资产）
  test_scripts/            #   39 脚本单测 (核心簇 + 流程/CLI 簇 + 导入矩阵)
  test_assets/             #   资产断言 (recipe 内嵌脚本 + 测试工厂 select/render)
  region_specs.py          #   区域功能规格表 (加族=追加一条 SPECS 条目)
  oracles/                 #   内核差分 oracle + SVE 探测 (随 kernel-build 注入)
fixtures/                  # 识别回归语料 (19 amd64 样本; operators --work-dir
                           #   以 match --engine legacy|library 双跑复刻回归)
probe_templates/           # 指令语义探针 (CSEL 真值表/变移位边界/VMOV lane)
reports/                   # ★ 版本化结果 run-<version>.json/.md + problems.md
                           #   + coverage-matrix.json + coverage-p2.json
                           #   + p3-remote-*.md (真机层记录)
provenance.json            # 模板出处台账 (integrity 漂移检测的数据源)
evidence-archive.md        # 验证证据历史锚点
```

## 运行

harness 按候选布局解析 skill 树（仓库布局 / 平铺镜像 / 嵌套镜像），
`--assets` 可显式覆盖。

```bash
SELFTEST=migration/source-migration-test/go-kunpeng-migration-selftest

# 本地全链（资产 + 脚本 + 哨兵）
python3 -B $SELFTEST/run_all.py --stage all

# 单层 / 单资产子命令
python3 -B $SELFTEST/run_all.py --stage assets
python3 -B $SELFTEST/plan9_asset_selftest.py integrity
python3 -B $SELFTEST/plan9_asset_selftest.py atoms
python3 -B $SELFTEST/plan9_asset_selftest.py build-check --work-dir /tmp/bc
python3 -B $SELFTEST/plan9_asset_selftest.py region-func --work-dir /tmp/rf
python3 -B $SELFTEST/plan9_asset_selftest.py kernel-build --work-dir /tmp/kb  # arm64
python3 -B $SELFTEST/plan9_asset_selftest.py recipe-check
python3 -B $SELFTEST/plan9_asset_selftest.py operators --work-dir /tmp/b2     # 识别回归

# 常驻用例（pytest）
python3 -m pytest -q $SELFTEST/testcases/

# 行覆盖率（脚本层）
python3 -m coverage run --source=<skill>/scripts -m pytest -q $SELFTEST/testcases/
python3 -m coverage report
```

## 覆盖现状（基线 20261124-1）

| 层 | 覆盖 |
|---|---|
| 资产 | 261/261 文件映射（coverage-matrix）；atoms 390/390 行（语句探测 68 行 ∪ schema 断言 322 行）；82 区域 build-check + 4 族功能差分；36 内核功能差分；12 配方 compose+自组装；tests/ 工厂 select/render 首次行使 |
| 脚本 | 39/39 文件级（导入矩阵）；行覆盖 36.4%（深度识别路径经子进程行使的方法论边界已登记） |
| 真机 | kernel 36 差分 ✓；probes ✓；region-func 4/4 ✓；4 真实项目 extract+match ✓（compress 126 族提案 / fastgo 944 / pid、gomonkey 0=预期） |

已知缺口与记录型发现全部在 `reports/problems.md`（78 区域族无功能规格、
2 记录型 xfail、CSV 散文行方法论边界、provenance 漂移 5 处等）——
按只记录政策保留待后续轮次补充。

## 区域功能层加族指南

`testcases/region_specs.py` 的 `SPECS` 追加一条：模板 id、Go 声明、inputs、
result_reg（outputs[0] 绑定目标）、可选 branch_returns/fallthrough_return
（label 型分支的返回常量）、oracle 纯 Go 实现、cases。驱动自动合成 ABI0
包装（FP 偏移装载参数、结果写 ret+N(FP)、常量经寄存器中转）。

真机三项硬知识（包装器必须遵守，20261124 实证）：asm 函数参数在 FP 偏移；
plan9 不能 MOVD 立即数直达内存；分支 label 的返回语义按真值表核对。

## 与 Skill 的关系

单向可见：本目录主动发起对 skill 的测试；skill 不感知本目录的存在。
