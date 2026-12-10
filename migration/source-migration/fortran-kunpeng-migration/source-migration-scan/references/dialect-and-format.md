# 方言、固定格式与精度改写指南

## 1. `!DEC$` 条件编译（高危静默错误）

`gfortran` 把 `!DEC$` 当成普通注释，会同时编译两个分支。必须改写为标准 CPP 宏并确保文件后缀为大写（`.F`/`.F90`）或启用 `-cpp`。

- 正例（Good）：`#ifdef _WIN32` / `#else` / `#endif`
- 反例（Bad）：保留 `!DEC$ IF DEFINED(_WIN32)` 仅在编译命令加 `-cpp`

## 2. 固定格式第 72 列截断

固定格式（`.f`/`.for`）第 73 列起在默认编译参数下被静默截断。优先在第 72 列内按第 6 列续行符折行；仅在确认整仓均为扩展行长且经过用户同意后才允许登记 `-ffixed-line-length-132` 或 `-ffixed-line-length-none` waiver。

## 3. 递归 `RESULT`、逻辑比较与声明顺序

- 函数声明 `RECURSIVE FUNCTION f(...) RESULT(res)` 时，内部只能给 `res` 赋值，不能给 `f` 赋值。
- 逻辑值比较一律将 `flag == .TRUE.` / `/=` 改为 `flag .EQV. .TRUE.` / `.NEQV.`。
- `PARAMETER`、类型声明必须放在可执行语句之前。

## 4. `READ` 格式宽度与 `REAL*10` 精度

- 遇 `READ(u,'(I)') n` 等无宽度格式时，改用表控读 `READ(u,*) n` 或按最大数字宽度指定 `(I12)`，严禁机械套用 `(I5)` 造成长整数截断。
- 遇 `REAL*10` 时严禁擅自降级为 `REAL*8`，必须按阶段 3 用户决策改 `REAL(REAL128)` 或确认容差后降级。
