# `go-kunpeng-migration` 外部自测体系（v7.1）

对 `go-kunpeng-migration` Skill 的**全部资产与脚本**提供独立、单向、可回归的本地与鲲鹏 920B 真机自测。

## 总原则

1. **只读隔离（哨兵强制）**：所有测试用例、大型 C 状态机压测夹具与真机脚本均驻留在本目录；每次运行 `run_all.py` 前后计算 Skill 树 SHA-256 摘要（`tree_digest`），任何未预期修改直接判 `sentinel:skill-tree-unchanged` FAIL。
2. **Skill 零自测代码**：Skill 仓库内严禁存放任何 `*_test.go` / `test_*.py` / 夹具代码。
3. **920B 远端作用域限定**：远端真机验证统一锁定于 `/home/clq716/antigravity/selftest`（`lib/remote.py`）。

## 运行方式

```bash
SELFTEST=migration/source-migration-test/go-kunpeng-migration-selftest

# 1. 本地全量资产 + 脚本回归（含只读哨兵）
python3 -B $SELFTEST/run_all.py --stage assets --stage scripts

# 2. 单独跑 pytest 用例
python3 -m pytest -q $SELFTEST/testcases/

# 3. 920B 真机全链验证（编译 6 核 14 档 standard-kernels + c2plan9 --batch 大状态机 + Go 1.16/1.26 asm/vet/PROT_NONE/-race）
python3 -B $SELFTEST/run_all.py --stage remote
```
