# 无 SVE 助记符 Go 版本的 `WORD` 编码约定

> 适用范围：Go 1.16～1.26 的 `cmd/asm` 不支持 SVE 助记符（1.27 需 `GOEXPERIMENT=simd` 且默认关闭），且缺少部分标量/系统指令助记符。使用 `asm2arm_build.py`（`asm2arm_tool`）处理 SVE 或缺失助记符时按需读取。

## 1. 缺失助记符与生成方式

实测确认 Go 汇编器缺失以下三类写法：
- SVE 全部指令（`go1.16`～`go1.26` 均报 `unrecognized instruction`）。
- 标量变长移位（`LSLV`/`LSRV`/`ASRV`/`RORV`）与系统指令（`IC IVAU`）。
- 带标签操作数的 `ADR <标签>, Rn`（实测 `go1.16.15` 拒绝，`go1.22.12` 起接受），NEON 内核经它取常量池地址。`asm2arm_build.py` 会把它改写成等价的 `WORD`，并核对两种写法汇编出的目标文件逐字节一致（输出 `adr_equivalence: identical`）。

所有 `> 60` 行、含循环或 SIMD 的内核统一通过 freestanding C + `scripts/asm2arm_build.py`（定制 LLVM19 `--go-frame` + `asm2arm_tool --mode SL`，生成 SVE 必传主机 `--vl`）输出 `WORD $0x...`，
禁止手算公式推导编码后直接嵌入；仅 `<= 60` 行无循环的手写短存根可直接使用 Go 原生标量或 NEON 助记符。

## 2. `WORD` 汇编体正确性边界

1. 单一出口：函数体内只允许尾部有一个 `RET`；中途返回会破坏调用约定。
2. 条件跳转前置位：每个条件分支（如 `B.MI`/`B.PL`）前一条指令必须是置位指令（`SUBS`/`ADDS`/`ANDS`/`CMP`），否则会误读调用方残留 flags。
3. 保留尾部跳转：若分支跳转目标落在函数末尾，不能随意删去 `b <ret>`，避免跳转目标错位到 Go 编译器插入的尾声指令。
4. `TEXT` 参数区大小：按 Go 签名求和（指针 8B、slice 24B、string 16B），如 `func(*[16]uint64, []byte)` 为 `$0-32`。

## 3. 常用单条指令参考

| 指令 | `WORD` 编码 | 说明 |
|---|---|---|
| `rdvl x0, #1` | `0x04bf5020` | 读取当前 SVE 向量字节长度到 `X0` |
| `ic ivau, x0` | `0xd50b7520` | 按虚拟地址失效指令缓存（`X0` 参数） |
| `lslv` / `lsrv` | 用 `asm2arm_build.py`（`asm2arm_tool`）生成 | 寄存器变长移位，禁止手算替换 |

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
