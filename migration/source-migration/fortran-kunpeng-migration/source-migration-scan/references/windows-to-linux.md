# Windows 到 Linux（openEuler）平台适配

## 1. 编码、BOM 与换行符

先用 `encoding_eol_prep.py --apply` 统一去除 UTF-8 BOM、将 GBK/CP936 转为 UTF-8、将 CRLF 转为 LF，并检查所有 `INCLUDE` 与大小写敏感路径。

## 2. Intel 运行时模块与非标准过程替换

| Windows / Intel 写法 | 标准 Fortran 2003/2008 替代 | 兼容垫片（`kp_intel_compat`） |
| :--- | :--- | :--- |
| `SYSTEMQQ(cmd)` | `EXECUTE_COMMAND_LINE(cmd, exitstat=rc)` | `kp_systemqq(cmd)` |
| `GETENVQQ(name, val)` | `GET_ENVIRONMENT_VARIABLE(name, val, status=st)` | `kp_getenvqq(name, val)` |
| `IARGC()` / `GETARG(i, v)` | `COMMAND_ARGUMENT_COUNT()` / `GET_COMMAND_ARGUMENT(i, v)` | `kp_iargc()` / `kp_getarg(i, v)` |
| `ETIME(t)` / `SECNDS(t0)` | `CPU_TIME(t)` / `SYSTEM_CLOCK(c, r, m)` | `kp_etime(t)` / `kp_secnds(t0)` |

- 移除 `USE IFPORT`、`USE IFWIN`、`USE DFLIB`、`USE KERNEL32`。
- `SLEEPQQ` 或目录切换 `CHANGEDIRQQ` 若无法去除，通过 `ISO_C_BINDING` 调用 POSIX `usleep` / `chdir`。

## 3. 文件 I/O 与路径

- `OPEN(..., FORM='BINARY')` 统一改为 `OPEN(..., ACCESS='STREAM', FORM='UNFORMATTED')`。
- 将路径分隔符 `\` 替换为 `/`，清理硬编码盘符 `C:\`，将 `.bat`/`.cmd` 脚本改写为 POSIX Shell。
- `.vfproj`/`.sln` 工程使用 `option_map.py --vfproj` 提取宏与选项后，迁移到标准 `CMakeLists.txt` 或 `Makefile`。
