# Linux Syscall ABI 对照（amd64 → arm64，按需读取）

> 仅当汇编文件包含 `SYSCALL`、`SVC` 或直接系统调用封装时读取。不适用于 Darwin/macOS。

## 1. 寄存器与指令对照

Linux 内核 syscall ABI 与 Go ABI 独立。ABI0 汇编从 FP 参数区取值后，必须按内核接口准备寄存器。

| 项目 | Linux/amd64（Go 汇编） | Linux/arm64（Go 汇编） |
|---|---|---|
| 系统调用号 | `AX` | `R8` |
| 参数 1～6 | `DI, SI, DX, R10, R8, R9` | `R0, R1, R2, R3, R4, R5` |
| 指令 | `SYSCALL` | `SVC $0` |
| 原始返回值 | `AX` | `R0` |

- 原始错误返回通常在 `-4095..-1` 范围，与 Go 封装的 `(r1, r2, errno)` 接口不同。
- 优先使用标准库或 `golang.org/x/sys/unix` 封装，避免硬编码 syscall 号和结构体。
- 阻塞系统调用必须遵守 Go runtime 的进入/退出协议，不能用裸汇编替代受控封装。

## 2. 常用旧接口与替代关系

Linux/arm64 移除了部分传统 x86 接口，替代接口往往带有额外参数或不同的结构体定义。实际编号以项目锁定版本的 `syscall/zsysnum_linux_*.go`、`golang.org/x/sys/unix/zsysnum_linux_*.go` 及内核 `include/uapi/asm-generic/unistd.h` 为准。

| 接口 | amd64 号 | arm64 号 | 迁移说明 |
|---|---|---|---|
| `read / write / close` | 0 / 1 / 3 | 63 / 64 / 57 | 按内核 ABI 准备寄存器 |
| `open` / `openat` | 2 / 257 | 无 / 56 | arm64 统一用 `openat`，新增 `dirfd`（如 `AT_FDCWD`） |
| `stat / lstat` | 4 / 6 | 无 | 改用 `newfstatat`(79) / `fstat`(80) / `statx` 并核对结构体布局 |
| `poll` / `ppoll` | 7 / 271 | 无 / 73 | `ppoll` 的 `timeout` 与 `signal` 参数不同 |
| `access` / `faccessat` | 21 / 269 | 无 / 48 | 新增 `dirfd`，核对 `flags` 封装 |
| `pipe` / `pipe2` | 22 / 293 | 无 / 59 | `pipe2` 需传 `flags` 参数 |
| `dup2` / `dup3` | 33 / 292 | 无 / 24 | `dup3` 对相同 fd 行为不同且含 `flags` |
| `mmap / mprotect / munmap` | 9 / 10 / 11 | 222 / 226 / 215 | 核对页大小、地址行为及 runtime 内存边界 |
| `rt_sigaction / rt_sigprocmask` | 13 / 14 | 134 / 135 | 核对信号结构体与 `sigset` 大小 |
| `socket / connect / accept` | 41 / 42 / 43 | 198 / 203 / 202 | 核对 `sockaddr` 和长度 |
| `epoll_create / epoll_create1` | 213 / 291 | 无 / 20 | `create1` 传 `flags` 而非 `size` |
| `epoll_ctl` | 233 | 21 | 须核对 `epoll_event` 布局 |
| `epoll_wait / epoll_pwait` | 232 / 281 | 无 / 22 | `pwait` 增加第 5/6 信号掩码参数 |
| `clone / fork` | 56 / 57 | 220 / 无 | `clone` 参数顺序不同，见第 3 节 |

## 3. 高风险结构体与参数差异

- `epoll_event`：Linux/amd64 打包布局通常为 12 字节，Linux/arm64 通常为 16 字节。不能复用数组步长或硬编码偏移，应使用 `unix.EpollEvent` 并核对 `ztypes_linux_*.go`。
- `clone` 第 4/5 参数互换：amd64 为 `child_tid(R10), tls(R8)`；arm64 为 `tls(R3), child_tid(R4)`。非零 `child_stack` 下子线程栈上下文已变化，不能沿用父线程 `FP` 与 `RET`。
- 线程创建涉及 TLS、Go `g`、信号与调度器，`runtime.LockOSThread` 不能替代裸 `clone`。进程创建优先使用 `os/exec`，Go 并发使用 goroutine。
