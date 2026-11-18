# 依赖准备与构建

## 1. 输入、顺序与执行条件

1. 从[主流程阶段 4](../SKILL.md#8-阶段-4准备依赖并构建)进入；输入为交付范围、问题分析和 PROJECT_ROOT。
2. 按目标环境 → PHP/扩展 → Composer → 必需构建的顺序进行。先确定目标 Linux aarch64 和 PHP 版本，缺失的工具与组件按[组件获取与安装](component-installation.md)确认并补齐。
3. 系统包安装和联网获取按用户确认方案执行；项目依赖安装使用任务内独立环境，已批准的包管理器获取/安装可联网并禁用项目脚本/插件。hooks、configure、Makefile 和第三方源码编译使用无网络隔离环境，系统目录只读、任务目录可写。
4. 执行项目 hooks 或源码构建前验证隔离环境。使用 bwrap 时启用 --unshare-all、--die-with-parent 和独立 HOME，按主机实际 /usr、/bin、/lib* 及 usrmerge 布局挂载系统目录，先用可信空操作检查。缺少隔离工具时按确认流程安装；必要代码执行仍无法隔离时，记录对应构建链的阻断。
5. 每条实际命令保留参数、工作目录、工具版本、退出码和日志路径，不额外记录开始/结束时间或统计耗时（见 [全局规则](../SKILL.md#2-全局规则各阶段通用)）。安装计划、用户授权与结果写入 reports/analysis.md。

## 2. PHP 与系统依赖

1. 核对目标 PHP 的路径、版本、已加载模块和 ini。php -m 只能确认模块名称，版本约束还需真实平台检查或扩展自身版本信息。
   同时读取 libc、位宽、字节序、API、PHP/Zend Extension Build、ZTS/debug、启动告警与工具链对照。构建信息未知或存在告警时保留缺口；与扩展静态 build ID 的比较见 [原生复核](native-review.md)。
2. 缺 PHP、Composer、扩展、开发头文件、系统库或工具链时，由 Agent 查询匹配版本及来源，形成具体安装方案，按[组件获取与安装](component-installation.md)确认后执行。安装后重新检查实际路径、版本、架构和配置，再继续迁移。
3. 原生扩展使用与目标 PHP 一致的 phpize、php-config 和构建配置。系统包按批准计划安装；需要源码构建时在任务受限目录执行，产物和安装前缀位于任务目录，必要的系统复制或目标 CLI 配置写入单独列入确认方案。
4. 安装不能自动替换其他已装 PHP 版本、切换系统默认命令或启动/重启服务；确需这些变更时说明具体影响并就新增范围确认。该 Skill 的验收范围仍为构建。

## 3. Composer 项目

1. 检查 composer.json、composer.lock、config.platform、repositories、scripts、plugins 和实际 vendor-dir。Composer 不可用时先按安装确认流程补齐。
先设置 target_php 为本次选择的 PHP 绝对路径、composer_entry 为已核对的 Composer PHP 脚本/phar 绝对路径（不能将 Shell 包装器交给 PHP），再定义 `composer_cmd=("$target_php" "$composer_entry")`，并对本任务 Composer 调用设置 `COMPOSER_ALLOW_SUPERUSER=1`。下文的校验、解析、下载、安装和平台检查均通过 `"${composer_cmd[@]}"` 调用，不能回到系统默认 PHP。分别保存命令日志/退出码，在报告中更新 lock_consistency、real_platform 和 installed_files 的实际结论；静态扫描字段默认 NOT_EXECUTED/false，不自动继承旧命令结果。

2. 已有锁文件时保持其内容与锁定版本不变。缺锁文件时，先向用户说明仓库、项目约束、拟解析范围和网络访问，确认是否在工作区解析依赖并生成新锁；获准后由 Agent 禁用 scripts/plugins 执行解析，记录最终版本，再进入安装。只有此无锁且明确授权的场景可使用 `"${composer_cmd[@]}" update --no-install --no-scripts --no-plugins --no-interaction`；不能用它改写已有锁来绕过兼容问题。
3. 使用独立 COMPOSER_HOME 和实际目标 PHP 执行 `"${composer_cmd[@]}" --no-plugins validate --no-check-publish`，核对锁与根声明；执行 `"${composer_cmd[@]}" --no-plugins check-platform-reqs --lock --no-dev` 验证真实平台。缺 PHP 扩展或系统库时回到安装确认流程补齐，再重新检查；不使用 --ignore-platform-reqs 或 config.platform 掩盖真实要求。

4. 若依赖已安装，核对锁定包版本、实际安装目录及 autoload 输入。仅有 installed.json 或 vendor/autoload.php 不足以证明依赖完整，不执行 autoload.php 探测。锁未提供开发包列表时可核对生产依赖，需要开发工具则另行确定其锁定版本和完整依赖。
5. 安装前在 WORK_DIR/build/ 下准备独立 COMPOSER_HOME，使用 WORK_DIR/downloads/composer-cache 作为同一任务的缓存。已有材料足够时直接安装；缺包时按[组件获取与安装](component-installation.md)准备获取方案，不仅输出离线材料待办。
6. 用户已批准联网获取时，临时取消 COMPOSER_DISABLE_NETWORK，并在允许联网的获取环境中对 PROJECT_ROOT 执行以下仅下载命令；保持 scripts/plugins 禁用，不将构建的断网限制带入此步骤：

```bash
env -u COMPOSER_DISABLE_NETWORK \
  COMPOSER_ALLOW_SUPERUSER=1 COMPOSER_HOME="$WORK_DIR/build/composer-home" \
  COMPOSER_CACHE_DIR="$WORK_DIR/downloads/composer-cache" \
  "${composer_cmd[@]}" install --download-only --no-dev --no-scripts --no-plugins --no-interaction --prefer-dist
```

7. 材料就绪后，使用相同 HOME 和缓存，设置 COMPOSER_DISABLE_NETWORK=1，优先在第 1 节的隔离环境执行安装。仅执行禁用项目脚本/插件的锁定包安装时，可按确认方案在任务目录执行；项目 hooks 和源码构建仍须隔离。

```bash
COMPOSER_ALLOW_SUPERUSER=1 COMPOSER_HOME="$WORK_DIR/build/composer-home" \
COMPOSER_CACHE_DIR="$WORK_DIR/downloads/composer-cache" \
COMPOSER_DISABLE_NETWORK=1 \
"${composer_cmd[@]}" install --no-dev --no-scripts --no-plugins --no-interaction --prefer-dist
```

8. 默认下载、安装及平台检查面向生产依赖。若必需构建使用 require-dev 中的工具，记录用途、锁定版本和权限，将其纳入已确认范围；相应命令使用包含开发依赖的模式，继续保持 scripts/plugins 与隔离要求。具体选项见 [Composer 命令说明](https://getcomposer.org/doc/03-cli.md#install-i)。
9. 安装后复核锁未变，核对实际包版本、文件、PSR-0/PSR-4、autoload.files 和 classmap，执行 `"${composer_cmd[@]}" --no-plugins check-platform-reqs --no-dev`。存在 path repository 时，在任务内准备相应源码并检查普通文件副本和路径覆盖；必要时按项目配置采用复制安装，扫描工具仍拒绝链接。
   对照扫描中的 vendor_files 哈希、installed_packages、locked_install_comparison、autoload_index 和 generated_autoload。后者仅登记生成文件和指纹，不执行其中 PHP 表达式；映射缺失、版本差异、安装路径越界或动态映射由 Agent 补充静态审阅，不能只凭 installed.json 标记完整。
10. 默认禁用 scripts/plugins。某个 hook 或 plugin 确为必需构建前置时，审阅具体实现并将明确项及副作用纳入确认方案，获准后在已审阅的无网络隔离环境执行。项目无 Composer 声明时，该部分可标为不适用；有声明却未完成必要依赖检查时保持待处理。

## 4. 原生与其他必需构建

1. 对每个必需入口，记录源码目录、版本、工具链、依赖、实际命令、预期产物和去向，使用已完成修改且依赖就绪的副本作为输入。
   phpize/configure 前列明候选源码树，依据目标 PHP 主版本、项目说明及配置选定入口并保存依据，不先用错误树长构建试探。首轮沿用必需参数，不额外加入 LTO 等优化试验；项目原本要求 LTO 时核查实际编译/链接/并发配置，不一律禁用。选择不明确先调查或确认，不猜测版本接口。
2. PHP 扩展通常执行 phpize → configure（指定目标 php-config）→ make，参数和目标按实际扩展确定。需要安装该源码依赖时，明确任务内的 prefix/DESTDIR 和可写目录；若目标不能安全重定向，构建后按批准方案安装产物，源码安装脚本只写入已确认的任务前缀，不执行测试或业务目标。扩展构建与启用要求见 [PHP 扩展构建说明](https://www.php.net/manual/en/install.pecl.phpize.php)。
3. 在 WORK_DIR/build/<组件或轮次>/ 下独立暂存及编译。替换 PROJECT_ROOT 内原生库前备份并核对版本与加载路径；交付产物存入 WORK_DIR/output/build-artifacts/，各轮日志存入 WORK_DIR/logs/。
4. 必需的 Make、CMake、前端资源或容器构建逐项确定命令和写入范围。缺工具、库或包时先按确认流程补齐；用户不允许相关动作或真实条件不满足时，记录具体阻断。
5. 构建后检查预期文件存在、为普通文件且不越出输出目录。ELF 产物核对 AArch64、ELF64、小端及合理类型；命令返回 0 不能代替产物检查，ELF 头不能证明接口兼容。
   产物路径以实际入口为准，不固定为根 modules/*.so；纯 PHP 只跳过不适用的原生构建，语法、依赖和必需资源构建继续。所有检查保存证据，不以日志是否包含 error 判断成功。
6. 纯 PHP 项目确认没有必需原生/资源构建时说明不适用理由；未明确用途的入口继续分析。

## 5. 失败与继续

1. 用户确认的获取与安装由 Agent 实际执行、验证并继续迁移。新增权限、不同版本或更大系统影响超出原方案时，仅对新增范围确认；成功安装的组件直接复用。
2. 命令失败时读取日志，核对网络、来源、权限、版本和文件状态，再按[组件获取与安装](component-installation.md)处理重试或调整方案。用户拒绝、暂缓、权限无法提供、安装或验证失败时，记录具体组件与恢复点。
3. 安装或构建中断，先按[验收与恢复](acceptance-and-recovery.md)核对现场，再继续受影响步骤。完成后返回[主流程阶段 5](../SKILL.md#9-阶段-5验收与收敛)。

## 6. 长构建前检查与结果复用

1. 第一次长构建前记录 php/phpize/php-config 绑定关系、API/ZTS/debug，编译器路径/版本/目标、实际头文件和库搜索路径、sysroot，以及 CPPFLAGS/CXXFLAGS/LDFLAGS/CPATH/CPLUS_INCLUDE_PATH/LIBRARY_PATH/LD_LIBRARY_PATH 等生效配置。结合真实项目语言/特性在 build/ 下做小规模编译/链接探针，使用同一工具链和参数，不执行项目业务。
2. pthread_cond_clockwait 等错误先保存最小复现、实际头文件/库位置与版本，再确认根因和具体修复；不能凭报错名称升级系统 glibc/GCC 或补替代实现。需要系统/固定版本变化时沿用已有授权或集中确认具体新增范围。
3. 在 reports/build-attempts.json 或等效结构化证据登记每轮输入摘要、工具链、目标 API/ABI、配置参数、命令、退出码、产物指纹和日志，不额外记录起止时间或统计耗时。修改/重试前读取上轮结果，不重复分析整份日志；优先 summarize 关键错误与上下文。
4. 依赖追踪可靠且仅相关源码变化时，复用构建目录增量重建；工具链、目标 API/ABI、架构/配置变化，旧对象来源不明或项目明确要求干净构建时，用新目录完整构建。头文件/生成配置变化须确认依赖追踪是否覆盖，不能留下来源不明旧对象。
5. 已有成功构建且输入未变时，默认不追加最终干净构建，也不重复 phpize/configure；保留输入一致性、真实退出码和产物核验即可。修复后重验受影响链，不为节省时间跳过必要重建。同因失败无新依据时停止重复执行该项，继续独立工作。
6. 长构建采用 [build-job](long-builds.md)，先保存 reports/build-preflight.json 再以获准隔离命令启动。make 并发依据实际 CPU 配额和内存，而非仅逻辑核数；资源等待与源码不兼容分别调查。独立 lint/只读检查可并行，最终修改后完整复验仍执行。稳定时无原生通知每 5 分钟合并状态，异常/完成及时说明，不对其他进程/服务自动操作（见 [全局规则](../SKILL.md#2-全局规则各阶段通用)）。
7. 跨任务复用：新任务操作同一上游 commit 且 `composer.json`/`composer.lock` 内容与已安装并验证过的既有任务相同、目标 PHP/工具链未变、锁未改动时，可复用既有任务的锁定依赖版本、`COMPOSER_HOME` 与 `downloads/composer-cache`；复用前重新核对 `installed_files` 哈希与 `check-platform-reqs`，不重新 resolve/update。commit、锁或目标 PHP 不同时在新任务从零安装，不沿用旧依赖结论。
