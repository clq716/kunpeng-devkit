# 无 SVE 助记符 Go 版本的 `WORD` 编码约定

> 适用范围：Go 1.16～1.26 的 `cmd/asm` 不支持 SVE 助记符（1.27+ 需 `GOEXPERIMENT=simd` 且默认关闭），且缺少部分标量或系统指令助记符。使用 `c2plan9.py` 处理 SVE 或缺失助记符时读取。

## 1. 缺失助记符与生成方式

Go 标准汇编器缺失以下三类指令支持：
- SVE 全部指令（Go 1.16～1.26 默认报 `unrecognized instruction`）。
- 标量变长移位（`LSLV`/`LSRV`/`ASRV`/`RORV`）与系统指令（`IC IVAU`）。
- 带标签操作数的 `ADR <标签>, Rn`（Go 1.16 拒绝、Go 1.22 起接受），NEON 内核常经它取常量池地址。

所有 `> 45` 行、含循环或 SIMD 的内核通过 freestanding C + `scripts/c2plan9.py`（标准 Clang + ELF64 `.text`/`.rodata` 解析）生成 Plan 9 `WORD $0x...` 与 `DATA`/`GLOBL RODATA` 常量池，再由 `go tool asm` 校验语法。VLA SVE 传 `--march armv8-a+sve`，无需指定 `--vl`。

禁止手算编码直接嵌入；仅 `<= 45` 行无循环短叶可直接手写 Go 原生标量或 NEON 助记符。

## 2. `WORD` 汇编体正确性边界

1. 单一出口：函数体内只允许尾部有一个 `RET`；中途返回由 `c2plan9.py` 自动改写为跳向统一尾声。
2. 条件跳转前置位：手写汇编中每个条件分支（如 `B.MI`/`B.PL`）前一条指令必须是置位指令（`SUBS`/`ADDS`/`ANDS`/`CMP`），避免误读调用方残留标志位。
3. 保留尾部跳转：若分支跳转目标落在函数末尾，不能删去 `b <ret>`，防止跳转目标错位到尾声指令。
4. `TEXT` 参数区大小：按 Go 签名求和并对齐（指针 8B、slice 24B、string 16B），如 `func(*[16]uint64, []byte)` 为 `$0-32`。

## 3. 常用单条指令参考

| 指令 | `WORD` 编码 | 说明 |
|---|---|---|
| `rdvl x0, #1` | `0x04bf5020` | 读取当前 SVE 向量字节长度到 `X0` |
| `ic ivau, x0` | `0xd50b7520` | 按虚拟地址失效指令缓存（`X0` 参数） |
| `lslv` / `lsrv` | 用 `c2plan9.py` 生成 | 寄存器变长移位，禁止手算替换 |

## 4. 运行期 SVE 能力探测（规避 `AT_HWCAP` 屏蔽）

`PR_SVE_GET_VL` 仅在 `arm64 && linux` 下可用，须为 `arm64 && !linux` 提供返回 `0` 的回退文件。

部分容器或沙箱会屏蔽 auxv 中的 `AT_HWCAP`，导致 `cpu.ARM64.HasSVE` 误报 `false`。可采用 `prctl(PR_SVE_GET_VL)` 系统调用并辅以 `/proc/cpuinfo` `Features` 按词精确匹配（避免 `svei8mm` 类子串误报）：

```go
// ArchLevel: 有 SVE -> 4，否则 0
const prSVEGetVL = 51
vl, _, errno := syscall.Syscall6(syscall.SYS_PRCTL, prSVEGetVL, 0, 0, 0, 0, 0)
if errno == 0 && int64(vl) > 0 {
    return 4
}
if data, err := os.ReadFile("/proc/cpuinfo"); err == nil {
    for _, line := range strings.Split(string(data), "\n") {
        if strings.HasPrefix(line, "Features") {
            for _, feat := range strings.Fields(line[len("Features"):]) {
                if feat == "sve" {
                    return 4
                }
            }
        }
    }
}
return 0
```
