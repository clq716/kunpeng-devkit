# Sonic Native JIT / SL：阶段 1–3 与工具链准备

> 入口与强制约束见 [native-loader-migration.md](native-loader-migration.md)；编译调用与验证交付见 [native-loader-build.md](native-loader-build.md)。

## 1. 阶段 1–3：VL 探测、工具链识别与确认

1. 预检探测：阶段 1 通过 `prctl(PR_SVE_GET_VL=51)` 与 `/proc/sys/abi/sve_default_vector_length` 读取 `sve_vl_bytes`/`sve_vl_bits`/`sve_vl_source`，并探测定制 Clang（`-mllvm=--go-frame`）、`asm2arm_tool` 与 `link.ld`。
2. 已有 Native 配置扫描（阶段 2 只读）：

```bash
if git -C "$PROJECT_ROOT" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    mapfile -t F < <(git -C "$PROJECT_ROOT" ls-files | grep -E '(^|/)(go\.mod|go\.work|Makefile)$|\.(mk|sh|tmpl)$' \
        | grep -Ev '(^|/)\.(git|dsh|zcode|opencode|claude|cursor|codex|trae|gemini|agents)/' | sed "s#^#$PROJECT_ROOT/#")
else
    mapfile -t F < <(find "$PROJECT_ROOT" -mindepth 1 \( -type d -name '.*' -o -name 'node_modules' \) -prune -o \
        -type f \( -name 'go.mod' -o -name 'go.work' -o -name 'Makefile' -o -name '*.mk' -o -name '*.sh' -o -name '*.tmpl' \) -print)
fi
grep -En 'sonic/loader|WrapGoC|loader\.Load|loader\.CFunc|asm2arm|asm2asm|go:generate|go:linkname|--mode|--goproto' -- "${F[@]}"
```

阶段 1 不自动安装该工具链。LLVM 由 `build_tool.sh` 安装；阶段 3 只需确认执行 `setup` 与目标机 SVE VL 字节数。

## 1.1 模式选择前的 JIT 可行性核对（阶段 3 必做）

- loader 与 `asm2arm_tool` 同源，位于 `https://gitcode.com/clq716/sonic.git`（`main` 分支）的 `loader/` 目录；核对目标架构支持以该仓库为准，本机模块缓存只作线索，不得把缓存里有无某个版本当成结论。
- 按版本处理 loader：锁定版本已支持目标架构则保持；不支持但该仓库 `loader/` 提供支持目标架构的版本（含预发布版本）时，能从代理获取就改 `require`，否则用 `replace` 指向仓库内 `loader/` 的本地克隆；没有任何版本支持时才按例外登记改走 SL。结论与证据写入阶段 3 待确认项。
- 切换方式以远端固定版本优先：`require` 或 `replace` 到远端 `module@version` 可跨机复用；本机路径 `replace`（目标以 `.` 或 `/` 开头）会让 `switch_items` 记 `portable_warning: true`，`gate` 告警并在交付报告写明补丁不可跨机复用，只在拿不到远端版本时用。
- JIT 需要 `--tmpl` 模板与 `loader.WrapGoC` 形态的导出层，项目通常只带源架构模板；缺模板说明接入层待补，不得据此判定 loader 不支持目标架构。
- 依赖中已生成的 native 文本包是架构专属的：loader 支持目标架构只解决能否编译，不提供文本，须逐包确认目标架构覆盖。
- 模式由用户在阶段 3 确认：待确认项 `dep_sonic_native_mode` 的推荐值是预检判定的原模式（`jit` 或 `sl`），两种形态并存时推荐 `per_entry`，没有证据时三项都列出且不给推荐值。未确认时 `confirm` 拒绝进入阶段 4。
- 确需改用另一种模式属于例外：先向用户说明原因并取得确认，再运行 `state_manager.py decision --id dep_sonic_native_mode --choice <jit|sl> --note <原因>`。没有备注时 `confirm`、`build`、`sonic-entry` 与 `gate` 都拒绝。
- 选 `dep_sonic_loader_switch=fallback_sl_exception` 时 `dep_sonic_native_mode` 须同为 `sl`，否则 `confirm` 判两项矛盾。
- Good：源架构是 `loader.WrapGoC` 加机器码文本，确认 `jit` 后按 `--mode JIT --tmpl` 生成。Bad：因为 SL 接入层更简单就先用 `--mode SL` 试跑，或把机器码文本当成 SL。

## 2. 准备工具链（阶段 3 确认后每台机器一次）

`check-env` 返回 `ready: true` 时直接进入第 3 节；否则执行 `setup`，装到统一工具目录并登记，后续任务复用（不需要任何仓库地址参数）：

```bash
python3 -B "$SKILL_DIR/scripts/asm2arm_build.py" check-env --work-dir "$WORK_DIR" --preflight "$WORK_DIR/reports/preflight.json"
python3 -B "$SKILL_DIR/scripts/asm2arm_build.py" setup --work-dir "$WORK_DIR" [--asm2arm-ref <tag 或 commit>]
```

`setup` 依次执行：

1. 稀疏克隆 `https://gitcode.com/clq716/sonic.git`（`main` 分支）到 `/opt/kunpeng-migration/tools/asm2arm_tool/`，同步检出 `tools/asm2arm_tool` 与 `loader/`；同一仓库的 `loader/` 提供带目标架构支持的 loader 版本，JIT 路线按第 1.1 节引用。已有旧克隆缺 `loader/` 时补 `sparse-checkout add loader`，失败只记告警，不阻断纯 SL 模式。`--asm2arm-ref`（或 `tool-sources.json` 的 `pinned_ref` 非空）时锁定该 ref，`check-env` 报 `asm2arm_pinned: true`。
2. 执行 `build_tool.sh`（`tools/asm2arm_tool/scripts/` 下）安装 asm2arm_tool 的依赖与 LLVM。
3. 定位它产出的 `asm2arm_tool`，跑 `--help` 校验。
4. 记录工具目录里支持 `--go-frame` 的 clang 并登记。
5. `loader/` 含 `go.mod` 时把该目录登记为 `sonic_loader_dir`；`check-env` 同时报 `sonic_loader_dir`（缺失时为空串）与 `sonic_loader_ready`（`go.mod` 与带 arm64 的非测试 `.go` 文件齐全才为 true）。两者不参与 `ready` 与 `missing` 计算，缺 `loader/` 不使纯 SL 模式校验失败。

**硬约束**：只执行该 `build_tool.sh` 并信任它的结果，严禁读取或解析它；本驱动不自行构建 LLVM、不用 cmake 构建 asm2arm_tool、也不拼装等价安装命令。脚本失败或没产出可执行文件时按 [exception-handling.md](../../references/exception-handling.md) 处理。

`--asm2arm-repo` / `--asm2arm-branch` 省略时取登记表；`--force` 重新克隆，`--skip-build-tool-script` 跳过脚本。各键见 [tool-registry.md](../../environment-prepare/references/tool-registry.md)。
