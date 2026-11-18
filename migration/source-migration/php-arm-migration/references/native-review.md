# 原生文件与扩展构建复核

跨阶段参考：复核原生文件、ELF/PE/Mach-O 头与 PHP 扩展 build ID，判断架构与 ABI 兼容性。字段以 `scan --environment` 的 `binaries`、`extensions` 段为准；`target_arch_status` 与 `native_builds` 只覆盖静态可识别项，Agent 须补充动态与上下文判断。

## 1. 静态观察

1. `binaries.native_files` 逐项记录格式、架构、位宽、字节序、SHA256 与检查状态；ar 按成员列出，混合架构不合并为 ARM64。PE、Mach-O 为非目标 Linux 格式；未知、损坏与 thin ar 外部引用需要继续调查。
2. ELF 的 `target_arch_status=MATCH` **仅表示**满足全部三个条件：ELF 格式 + aarch64（EM_183）+ 64 位 + 小端。它不证明完整 ABI 已兼容，也不证明 NEEDED 库存在或版本满足。PE/Mach-O/未知格式不会是 MATCH。
3. 可信系统 `readelf --wide --dynamic` 与 `--version-info` 提供 NEEDED、RPATH/RUNPATH、GLIBC 版本需求；只统计 Version needs，按数值与真实环境 libc 比较。无工具、超时、解析失败、未知基线不能视为兼容。
4. `extensions.native_builds` 比较唯一可识别的静态 PHP/Zend build ID，格式形如 `API<8-9 位>,(NTS|TS)(,...)`：
   - 8 位 API 编号为**普通扩展**，比对目标 `php_extension_build`；
   - 9 位且以 4 开头的 API 编号为 **Zend 扩展**，比对目标 `zend_extension_build`；
   - 无 ID、多个 ID 或目标 build ID 未知时保持 UNKNOWN。
   MATCH 仅表示 build ID 一致，仍不代表完整 ABI 已验证；可信构建记录可补充证据，但不要加载项目扩展进行探测。

## 2. Agent 补充判断

1. 依据实际调用、配置和构建入口确定必需性。逐项追踪 NEEDED 到目标库文件，记录路径、格式、架构和版本/符号；`resolution_status=NOT_EXECUTED` 表示依赖解析未执行，不表示依赖缺失。传递库未核对或必要性未知时保留问题，不以同名文件代替证据。
2. `scan --environment` 和 `lint` 使用同一个显式目标 PHP；Composer、phpize、php-config 也要绑定该工具链。内置版本/API/build ID 一致性检查只是已采集字段的比较，仍需核对来源、构建配置和实际命令。
3. 原生制品替换前核对来源、版本、接口和加载位置并备份。合适的 ARM64 制品或既有范围内获准的源码构建由 Agent 实际处理、复查并列入已完成迁移，不因原生文件类型直接转人工（见 [全局规则](../SKILL.md#2-全局规则各阶段通用)）。必需归档须在任务内隔离检查；外层登记不代表内部已扫描，未知调用链不能靠猜测 ABI 修补。
4. 核查后仍需用户提供制品/源码、供应商支持或专项适配时，按[交付说明](reporting.md)列出最终源码/配置行号、二进制路径/归档成员及关联调用位置。记录实际查过的来源、具体差异和用户行动，不推断全网没有替代件；未定位引用时说明范围，不编造行号。

## 3. 问题、修改与收敛

1. 信息与已有授权充分时连续推进；只确认真实缺口或新增授权，仅暂停相应链。内部问题表保留真实状态，最终报告分列已完成迁移、人工事项、待补充条件和验证事实；交付前核对最终行号，已处理事项不留在人工清单。
2. 修改清单包括问题编号、文件位置、源码改写/架构分支调整/构建配置调整/原生制品替换、验证和 patch 对应项。交付前逐文件核对原项目、副本、修改清单与 patch；生成物和依赖安装另列。
3. 每轮保留实际命令、退出码和日志，有新依据才修复重试；相同原因重复失败且没有新方案时停止该链，记录恢复条件并继续独立检查。最终修改后完整 lint，再复扫副本及交付产物。