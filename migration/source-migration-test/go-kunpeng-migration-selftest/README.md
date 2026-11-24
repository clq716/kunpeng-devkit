# go-kunpeng-migration 自测 harness（Skill 外部目录）

本目录维护**针对 go-kunpeng-migration Skill 自身资产**的全部验证/测试逻辑。
按 Skill 全局原则（SKILL.md「核心原则」）：

1. Skill 内不包含任何针对特定项目或特定测试轮次的优化内容——本目录的校准结论
   （如指令语义实证）回写 Skill 资产时必须以通用形式落盘；
2. 针对 Skill 本身的测试逻辑（功能差分、组装探针、性能测试）一律维护在本外部
   目录，Skill 目录保持纯洁——只进生产逻辑与面向待迁移项目的验证门禁。

## 内容

- `plan9_asset_selftest.py` —— 资产自测战役驱动器（z5）：
  `integrity` / `atoms` / `operators` / `build-check` / `kernel-build` /
  `recipe-check` / `repin` 七个子命令，缓存幂等。
- `probe_templates/` —— 指令语义探针（CSEL 真值表 / 变移位边界 / VMOV lane
  往返），真机运行 `bash run_probes.sh <work_dir>`。
- `selftest_oracles/` —— 内核模板的独立纯 Go oracle 差分（硬约束 11：oracle
  锚定族契约而非候选转写）+ auxv SVE 探测。
- `provenance.json` —— 模板出处台账（status 分层 / evidence 锚点 /
  source_sha256 钉），从 skill 的 kernels/regions JSON 外移；`integrity`
  用它对照当前模板体做漂移检测。
- `evidence-archive.md` —— 验证证据历史锚点（随台账一并外移）。
- `fixtures/` —— 识别回归语料（19 个 amd64 正负例样本 + README 期望表）。
  skill 内的 `library-diff` 子命令已按纯洁性原则删除，本 harness 的
  `operators --work-dir` 以 `match --engine legacy|library` 双跑并对比匹配集
  复刻同等回归。

## 运行

harness 需要 Skill 的资产树，默认按候选布局解析：仓库布局（本目录在
`source-migration-test/` 下、Skill 在 `../source-migration/go-kunpeng-migration/`）
或平铺镜像（两者同级）；也可用 `--assets` 显式指定：

```bash
SELFTEST=migration/source-migration-test/go-kunpeng-migration-selftest
SKILL=migration/source-migration/go-kunpeng-migration

python3 -B $SELFTEST/plan9_asset_selftest.py integrity            # --assets 默认取同级 skill
python3 -B $SELFTEST/plan9_asset_selftest.py atoms
bash    $SELFTEST/probe_templates/run_probes.sh /tmp/p
python3 -B $SELFTEST/plan9_asset_selftest.py operators --work-dir /tmp/b2
python3 -B $SELFTEST/plan9_asset_selftest.py build-check --work-dir /tmp/b3
python3 -B $SELFTEST/plan9_asset_selftest.py kernel-build --work-dir /tmp/b4   # arm64 主机
python3 -B $SELFTEST/plan9_asset_selftest.py recipe-check
python3 -B $SELFTEST/plan9_asset_selftest.py repin                 # 绿战后回填证据
```

`kernel-build` 会把 `selftest_oracles/` 中的差分模板注入渲染模块；在 x86 主机上
test 阶段自动跳过（arm64 二进制无法执行），权威跑在鲲鹏真机。

## 与 Skill 的证据链关系

Skill 内 `references/evidence-archive.md` 的锚点（如 `asset-selftest-20261124`）
引用本目录的 harness 作为可复现命令出处；`kernels.json`/`regions.json` 的
validation.evidence 串指向本目录。资产正文的任何后续修改使证据降级为历史参考，
重验后由 `repin` 重新钉住。
