# 远程鲲鹏 920B（SVE）真机验证指南

`remote_arm64_verify.py` 采用“宿主机静态交叉编译 + 远程 920B 纯执行”方案，验证新沉淀资产和既有 38 个存量 kernel 在真实鲲鹏 920B（含 SVE）硬件上的位级正确性与性能收益。

## 1. 架构与安全前提

- 零远程编译链依赖：宿主机调用 `c2plan9.py` 把每个档位（`scalar`/`neon`/`sve`/`dotprod`/`hw_crc32`/`hw_crc32_3way`）编为 ARM64 Plan 9 `.s`，再生成 Go 测试包并用 `CGO_ENABLED=0 GOOS=linux GOARCH=arm64 go test -c` 编译为单一静态 ARM64 ELF 二进制。
- 凭据注入原则：严禁在仓库代码、配置或文档中硬编码远程 IP、用户名或私钥路径；通过 `--arm64-host` 与 `--ssh-key` 参数，或环境变量 `KP_ARM64_HOST`、`KP_ARM64_SSH_KEY` 传入。
- 临时目录清理：远程执行统一隔离在 `/tmp/kp-verify-<run-id>/`，测试结束后自动删除远程二进制与临时目录。

## 2. 两种运行模式

### 模式 A：新沉淀候选门禁验证

由 `asset_verify_gate.py` 自动调用，也可单独验证某个暂存资产：

```bash
python3 -B scripts/remote_arm64_verify.py \
  --staging-dir <WORK_DIR>/staging/<asset-id> \
  --target-skill <TARGET> \
  --arm64-host "$KP_ARM64_HOST" \
  --ssh-key "$KP_ARM64_SSH_KEY"
```

### 模式 B：存量既有 38 个 Kernel 全量真机验收

```bash
python3 -B scripts/remote_arm64_verify.py \
  --verify-existing \
  --target-skill <TARGET> \
  --arm64-host "$KP_ARM64_HOST" \
  --ssh-key "$KP_ARM64_SSH_KEY" \
  --output <WORK_DIR>/reports/existing_assets_920b_report.json
```

执行完成后，可用 `provenance_report.py record-hardware-audit` 将逐算子真机结果同步写入 `doc/source-migration/go-kunpeng-migration/资产沉淀报告.md`。

## 3. 真机验证项与裁决门槛

1. 硬件能力探测：读取远端 `/proc/cpuinfo` Features 与架构信息，动态决定需要运行的硬件档位（如 `asimd`、`crc32`、`asimddp`、`sve`、`pmull`）。
2. 全档位位级差分：同一测试包内将 `neon`/`sve`/`dotprod`/`hw_crc32` 等全部启用档位与 `scalar` 档在 0B、1B、7B、15B、16B、31B、63B、64B、257B、4096B 及非对齐偏移上逐字节或按 ULP 容差（浮点算子）比对，要求 0 偏差。
3. 纯 Go `PROT_NONE` 保护页：通过 `syscall.Mmap` 在测试缓冲区前后映射 `PROT_NONE` 页，贴齐头尾边界调用全部档位，验证无向量越界预读或尾写崩溃。
4. 轻量 ABBA 性能校验：在小、中、大三组典型输入上做交替 ABBA 计时，若某向量档在中大输入明显慢于 `scalar`（加速比 `< 0.95`），标记退化并提示调整 `default_tier_order`。
5. 新旧版本 ABBA 优胜劣汰（`perf_tier_upgrade` 专用）：将候选新实现与三库既有同档位打包在同一二进制内交替运行 ABBA；仅当正确性 100% 一致、各长度无显著回归（`>= 0.97`）且代表性大输入具备正向加速（`>= 1.03`）时判定胜出。
