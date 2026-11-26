# 阶段 3 计划、确认与预检

按已确认的分析、选定路线和用户约束编制计划。JSON 字段、凭据、依赖及验收的填写规则见 `references/plan-fields.md`。

- [组件准备与适配](#组件准备与适配)
  - [共用准备](#共用准备)
  - [中间件](#中间件)
  - [数据库](#数据库)
    - [数据库兼容模式](#数据库兼容模式)
    - [实例初始化与数据导入](#实例初始化与数据导入)
    - [业务扩展与应用适配](#业务扩展与应用适配)
    - [金仓 KingbaseES](#金仓-kingbasees)
    - [达梦 DM](#达梦-dm)
    - [openGauss](#opengauss)
  - [Java 应用](#java-应用)
    - [Java SQL 适配与重新打包](#java-sql-适配与重新打包)
  - [前端](#前端)
- [编写规格并生成计划](#编写规格并生成计划)
- [审阅前诊断](#审阅前诊断)
- [审阅与授权](#审阅与授权)
- [正式预检](#正式预检)

命令示例使用 `FRESH_INSTALL_CLI` 表示 `scripts/fresh_install.py` 的实际绝对路径。`TASK_ROOT` 为任务绝对目录。以下命令从 `$TASK_ROOT/work/` 启动。

## 组件准备与适配

按任务涉及的组件查阅对应小节，将所需安装、适配、构建和验收写入同一份计划。

### 共用准备

在任务工作区准备所需材料和工具。根据产品资料确定采用系统包、厂商安装器还是源码构建。静默安装前核对参数、响应文件格式、权限、许可条件和超时。为服务确定运行账户、目录、环境、配置文件及启停方式。

RPM 可先读取介质元数据和依赖，核对目标库的 ABI 及仓库可满足性。源码路线先列清必需模块、开发库、编译选项、`lib/lib64`、服务用户和实际探针位置。下载固定版本或提交的源码，编译前用项目配置检查或小型编译链接验证确认工具链、头文件和库。在目标制品可用前复用同配置的构建目录，输入或编译配置变更时按项目构建规则重建。

### 中间件

按中间件的实际协议确定监听地址、运行账户和配置。将安装、启停及所需系统变更写入计划，按服务的协议、配置及实际行为编制验收。

### 数据库

#### 选型与安装介质

核对安装介质的目标操作系统、鲲鹏构建、`glibc` 和依赖。选型时比较业务语法兼容性、应用适配成本、许可可得性和资源余量。表中版本、端口和目录用于选型参考。所需版本与示例不同时，从官方门户核对对应构建，或使用用户已确认的安装介质。

| 维度 | 金仓 KingbaseES | 达梦 DM | openGauss |
| --- | --- | --- | --- |
| 定位 | 国产库，PostgreSQL 内核，信创主力 | 国产库，自主研发，信创覆盖广 | 开源企业级库，PostgreSQL 内核演进 |
| 常用版本 | ES V8R6 及以上 | DM8 | 企业版 7.0.x、6.0.6 示例 |
| 许可 | 需要，安装后默认试用 | 需要，安装后默认试用 | 开源，无需许可证 |
| 专属 OS 用户 | `kingbase` | `dmdba`（组 `dinstall`） | `omm`（组 `dbgrp`） |
| 管理账号 | `system` | `SYSDBA` | `omm`（与 OS 用户同名） |
| 默认端口 | `54321` | `5236` | `15400`（`dataPortBase`） |
| 安装根目录 | `/opt/Kingbase/ES/V8` | `/opt/dmdbms` | 按单机指导确认 |
| 静默安装 | `install.bin`（ISO 内） | `DMInstall.bin`、`dminit` | `gs_preinstall`、`gs_install` |
| 资源要求 | — | — | 内存 ≥4GB，安装目录磁盘 ≥10GB |

#### 数据库兼容模式

数据库兼容模式按目标能力条件执行。数据库切换时，依据源数据库类型及 SQL 方言，结合目标产品、版本和发行构建判断支持情况。目标支持相应模式时设置并查询生效值，目标不支持时直接跳过该项，继续 SQL 适配和部署。可用 `adaptation.database_compatibility` 记录处理结果，字段见 `references/plan-fields.md`。

1. 区分实例级、数据库级及连接级设置。按厂商要求在初始化实例、创建业务库或建立应用连接时设置，所需扩展、重启和连接初始化列入同一计划。多源 SQL 方言存在冲突时，先确认各自的目标库或实例。
2. 在配置命令中查询生效值并与预期逐项比较，SQL 执行失败、模式不符或插件不可用时返回非零，停止后续业务初始化。最终验收再次使用目标库连接查询模式，并以实际应用角色验证业务 SQL。
3. 恢复时先查询原目标对象。模式一致时复用，缺失时按计划创建，模式冲突时停止并报告。已有对象的重建、全实例参数修改和重启影响须纳入用户确认的计划。
4. 目标版本未提供对应源库模式时，跳过兼容模式配置及对应的模式验收，继续按选定路线做 SQL、驱动及方言适配。该项的支持说明和结果记录均为可选，按实际可用资料处理。

模式生效后仍按 [业务扩展与应用适配](#业务扩展与应用适配) 验证空字符串与 NULL、标识符大小写、类型、函数、分页和事务等实际行为。

#### 实例初始化与数据导入

- 按资料要求创建新实例并执行业务初始化。明确端口、目录占用和专属账户，将角色、数据库、扩展、表、数据、索引及授权按可恢复边界拆分，使用目标库支持的事务或存在性检查。
- 导入前核对字段、列顺序、类型、约束和服务账户的文件访问权限。CSV 按真实表头和目标列显式映射，用暂存表或等效预检核对格式及唯一性约束，在正式导入前就重复值和去留策略取得用户决定。
- 在隔离的目标库或模式中用小样验证 DDL、标识符、字符串转义、角色授权和索引。数据与业务约束冲突时，等待用户决定后继续。
- 按已确定的事务与恢复边界导入完整数据，验收采用精确计数和业务查询。恢复时先核对已建对象、数据量和索引，再确定补齐、清理或重导。

#### 业务扩展与应用适配

确认数据库替换路线前，列出业务 SQL 依赖的扩展版本、空间函数、算子、索引、驱动、认证方式及数据约束。

- 编译扩展前核对与目标服务端构建匹配的完整头文件、开发工具及库路径。按目标版本实际接口处理 API 差异，验证扩展加载及业务语义。
- 目标构建缺少 `pg_trgm` 或 `gin_trgm_ops` 时，核对可用扩展和等效索引方案。涉及查询语义或性能变化时，展示影响并按用户决定记录偏离。通过厂商支持的系统目录或版本接口取得实际扩展版本，以应用角色验证所需函数、算子和索引行为。
- 部署应用前核对实际 JDBC 包声明的驱动类、支持的 URL 协议及 JVM 版本。以拟上线的驱动 JAR、连接参数、应用角色和认证配置验证最小查询、权限和业务 SQL。认证失败时核对协议、配置和账户锁定状态，再按结果重试。涉及 Java SQL 修改时，参照 [Java SQL 适配与重新打包](#java-sql-适配与重新打包) 编制应用改造步骤。

#### 金仓 KingbaseES

鲲鹏介质示例为 `kingbase_install.zip`，内含 `KingbaseES_V008R006C*_Kunpeng64_install.iso`。资料记录的验证环境为 openEuler 22.03 和麒麟 V10。

**下载来源**。金仓下载中心按版本提供介质，需注册登录。资料未提供可按版本拼接的公开直链。鲲鹏镜像示例约 2.3 GB，版本为 `V008R006C008B0020`，可免登录下载。其他版本从门户获取或由用户补充。 [金仓门户](https://www.kingbase.com.cn/) · [鲲鹏镜像示例](https://mirrors.huaweicloud.com/kunpeng/archive/Kunpeng_Middleware/kingbase_install.zip)

**安装流程**。由 `root` 挂载 ISO，以 `kingbase` 用户运行 `install.bin` 静默安装，安装器会拒绝 `root` 直接运行。安装根为 `/opt/Kingbase/ES/V8`，实际版本目录在其下的 `KESRealPro/<版本>/`，`$INSTALL_PATH/current` 指向当前版本。将 `KINGBASE_DATA_DIR` 设为计划中的数据目录后启动。

```bash
sys_ctl start -D "$KINGBASE_DATA_DIR"
```

**初始化参数**。在创建实例前确定 `DATABASE_MODE`（`ORACLE`、`PG` 或 `MySQL`）、`CASE_SENSITIVE`、`ENCODING`（`UTF8`、`GBK` 或 `GB18030`）、`BLOCK_SIZE`（`8k`、`16k` 或 `32k`）、认证方式（如 `scram-sha-256`）和安装集（`Full`）。这些参数在创建后不可修改。

**兼容模式**。源库为 Oracle、PostgreSQL、MySQL 时，核对所选构建支持的对应模式。使用 `initdb` 初始化时，支持的版本可通过 `--dbmode=oracle`、`--dbmode=pg` 或 `--dbmode=mysql` 显式指定。安装器响应文件采用该版本的参数格式。初始化后查询 `SHOW database_mode;` 并断言预期值，再执行业务 SQL。 [金仓 initdb 参数](https://help.kingbase.com.cn/v8/admin/reference/ref-server/initdb.html) · [参数生效范围](https://help.kingbase.com.cn/v8/faq/faq-new/parameter.html)

**常见问题**。安装失败时核对运行账户、`nofile` 和 `stack` 限制、端口及目录占用。资料示例要求密码至少 8 位，包含大小写字母和数字。找不到 `sys_ctl` 时，检查 `KESRealPro` 下的实际版本目录。

**验收**。通过 `ksql` 查询完整版本，核对 `sys_ctl` 状态和端口监听（示例为 `54321`）。

```bash
ksql -U system -d test
sys_ctl status
```

在 `ksql` 会话中执行版本查询。

```sql
SELECT version();
```

#### 达梦 DM

鲲鹏介质为 ZIP 包，文件名示例为 `dm8_*_HWarm_kylin10_64_ent_*.zip`。资料记录的验证环境为 openEuler 22.03 和麒麟 V10 SP3。

**下载来源**。按鲲鹏平台和目标操作系统选择构建。资料未提供可按版本拼接的公开直链。镜像示例免登录，麒麟 V10 介质约 1.4 GB，CentOS 7 介质约 1.3 GB。其他版本或操作系统从需注册登录的门户获取。 [达梦下载中心](https://eco.dameng.com/download/) · [麒麟 V10 示例](https://mirrors.huaweicloud.com/kunpeng/archive/Kunpeng_Middleware/dm8_20240508_HWarm_kylin10_64_ent_8.1.3.140_pack3.zip) · [CentOS 7 示例](https://mirrors.huaweicloud.com/kunpeng/archive/Kunpeng_Middleware/dm8_20240517_HWarm_centos7_64.zip)

**安装流程**。先用 XML 响应文件调用 `DMInstall.bin` 静默安装软件，再用 `dminit` 初始化实例。将 `DM_SERVICE_INSTALLER` 设为注册脚本的绝对路径，将 `DM_INSTANCE` 和 `DM_INI` 设为实例名和配置文件绝对路径。注册后核对 `DmService<实例名>` 及辅助服务 `DmAPService`。

```bash
"$DM_SERVICE_INSTALLER" -t dmserver -p "$DM_INSTANCE" -dm_ini "$DM_INI"
```

1. 先列出鲲鹏介质的 ZIP 内容。麒麟 V10 的 8.1.3.140 示例将安装器放在内层 ISO。按实际名称定位 ISO，再用已具备的 ISO 读取工具提取安装器和所需内容。目录清单中的大小写及版本后缀以该介质为准。将实际产物写入 `provides_files`，准备安装前检查其可执行状态。
2. 以当前介质内的静默安装说明生成响应 XML。对于分开执行 `dminit` 的 8.1.3.140 介质，软件安装响应写 `<INIT_DB>N</INIT_DB>`，该节点使用 Y/N。初始数据目录、兼容性参数与服务实例写入独立步骤。
3. 将 `disql` 所需运行库放在该客户端的执行环境中。核对本次客户端的实际动态库解析，在初始化、验收等调用中复用同一环境。系统工具继续使用其自身库路径。

**初始化参数**。创建实例前按业务确定 `PAGE_SIZE`（建议 16）、`EXTENT_SIZE`（32）、`CHARSET`（`1=UTF-8`、`0=GB18030`）、`CASE_SENSITIVE`（`Y` 或 `N`，源自 MySQL 的业务须评估取值）、`LENGTH_IN_CHAR`（1）、`TIME_ZONE`、`INSTANCE_NAME`、`PORT_NUM`。`dminit` 创建后不可修改，变更需另行确认并重新初始化。

**兼容模式**。按目标版本手册在 `dm.ini` 显式设置 `COMPATIBLE_MODE`，Oracle 对应 `2`、MySQL 对应 `4`、支持 PostgreSQL 模式的构建对应 `7`。该设置影响整个实例，须在业务初始化前完成并按要求重启。连接目标实例查询 `SELECT PARA_VALUE FROM V$DM_INI WHERE PARA_NAME = 'COMPATIBLE_MODE';`，断言实际值后继续。 [达梦兼容性设置](https://eco.dameng.com/document/dm/zh-cn/start/mysql_dm.html)

**常见问题**。核对安装目录是否为空、`DMInstall.bin` 的执行权限、`dmdba` 的 `nofile` 限制及端口占用。

**验收**。用任务凭据连接 `disql`，执行以下查询，并用 `systemctl status "DmService$DM_INSTANCE"` 检查服务。

```sql
SELECT 1;
SELECT * FROM V$VERSION;
```

- 完整版本在 `V$VERSION` 中缺失时，查询实例的 `V$INSTANCE.BUILD_VERSION`，按对应介质的版本编码确认映射。保留原始查询值及映射依据。遇到旧探针测量错误时按 `references/recovery-and-delivery.md` 保存证据。
- 导入业务 SQL 时核对 disql 日志和实际数据库对象、关键行数及应用角色查询。客户端退出码和 SQL 执行结果分别核对。迁移 DDL、字符串转义、引用大小写和 ORM SQL 后，以应用真实读写验收。

#### openGauss

选定 openGauss 单机部署时，按 `references/opengauss-standalone.md` 编制介质准备、安装及验收步骤。按该指南的“初始密码”和命令示例，将凭据注入及两次校验写入对应步骤。执行时按该指南的阶段 4 查阅安装和验收命令。

### Java 应用

#### 制品、构建与运行

读取清单 `META-INF/MANIFEST.MF` 和部署资料，区分可执行 JAR、需要主类和类路径的制品，以及需要 Servlet 容器的 WAR。按实际运行要求选择启动方式。

源码明确 Maven/Gradle 构建根、工具版本、构建参数和确定的项目内产物路径。`java_build` 优先使用项目 wrapper。

检查架构限定依赖、本地库和运行时加载条件。计划中安排完整构建及发布前扫描，扫描规则见 `references/deployment-and-verification.md` 的“最终 Java 制品扫描”。

任务内试运行的可执行 JAR 可用 `scripts/java_process.py` 管理启动、停止和进程身份。以连字符开头的 JVM 选项用 `--java-arg=-X...` 传入，每个选项独立填写。正式部署按计划在实际安装位置启动服务并验证业务。WAR 按实际 Servlet 上下文、账户、配置和路径权限部署。

依赖数据库的应用在启动前按 [业务扩展与应用适配](#业务扩展与应用适配) 检查实际连接。

#### Java SQL 适配与重新打包

用户确认数据库采用 `replace` 路线后，按应用实际访问的库建立 `depends_on`。对直接或经中间层访问被替换库的 Java 应用，分析 SQL、驱动和连接配置。根据已确认的材料选择 [源码改造](#源码改造) 或 [JAR/WAR 改造](#jarwar-改造)。依赖关系、构建条件或验收样例缺失时，先将具体缺项展示给用户。

从项目或制品中定位 JDBC 和 ORM 调用、注解查询、动态 SQL、映射 XML、初始化脚本及方言配置。逐项核对目标版本的语法、参数绑定、字段类型、主键生成、函数、分页、事务、批量操作和错误处理。保持查询、写入和事务的业务语义。遇到已兼容的语句，记录实际验证证据。

##### 源码改造

1. 把原项目复制到组件工作目录，确认真实的构建根、依赖、运行时和部署入口。
2. 将已审阅的 SQL、驱动、连接和方言变更写成计划中的 `patch`、`write` 或项目脚本步骤。凭据使用任务内的环境变量引用。
3. 用项目原有构建流程编译并生成新的 JAR/WAR。Maven 或 Gradle 使用 `java_build`。其他构建工具可用显式 `command` 步骤，并通过 `provides_files` 声明实际 JAR/WAR 输出。

##### JAR/WAR 改造

在输入分析及替换路线确认后，将 `TASK_ID`、`JAVA_COMPONENT_ID` 和 `JAVA_PACKAGE` 分别设为任务 ID、已确认的 Java 组件 ID 和原 JAR/WAR 的绝对路径。

```bash
python3 "$FRESH_INSTALL_CLI" java-decompile \
  --task-id "$TASK_ID" --component "$JAVA_COMPONENT_ID" --package "$JAVA_PACKAGE"
```

工具版本和获取方式见 `references/deployment-and-verification.md` 的“工具配置与安装”。也可用 `--vineflower` 指定已导入的任务内 JAR。反编译需要 Java 17 或更高版本，可用 `--java` 指定启动器。外置依赖通过 `--classpath` 传入，可重复指定。较大的包可用 `--only com/example/` 限定应用类路径前缀，按实际包名替换。 [Vineflower 命令行文档](https://vineflower.org/usage/)

将返回的绝对路径 `prepared_dir` 记为 `$PREPARED_ROOT`。`$PREPARED_ROOT/src/` 存放反编译源码，`$PREPARED_ROOT/resources/` 存放按原归档位置导出的 SQL 和配置资源。`$PREPARED_ROOT/classes/` 和 `$PREPARED_ROOT/lib/` 保存后续编译所需的原类及嵌套依赖。保留 `$PREPARED_ROOT/preparation.json` 和工具日志。切换原包或准备范围时，用 `--out` 指定新的绝对目录。

在计划里写入对准备目录的具体修改，保留资源文件的原编码，再声明 `java_repack`。以下字段按实际包内路径和编译依赖填写。

```json
{
  "id": "rebuild-java",
  "type": "java_repack",
  "package": "${input.app}",
  "source": "${component}/sql-prepared",
  "output": "${component}/dist/app-adapted.jar",
  "sources": ["com/example/persistence/QueryRepository.java"],
  "resources": ["BOOT-INF/classes/mapper/QueryMapper.xml"],
  "classpath": [],
  "libraries": [
    {
      "entry": "BOOT-INF/lib/source-jdbc.jar",
      "source": "${input.target-driver}"
    }
  ]
}
```

| 字段 | 填写规则 |
| --- | --- |
| `package`、`source`、`output` | 选择原包、对应的准备目录和独立的新包路径。保持 JAR/WAR 格式。 |
| `sources` | 列出 `$PREPARED_ROOT/src/` 下改动的 Java 文件条目。使用 JDK 的 `javac --release` 按原类版本重新编译，产物保留原类及其内部类名。 |
| `resources` | 列出已修改的资源在原归档中的路径。SQL 全部在资源中时，可只更新资源并重新打包。 |
| `classpath` | 列出任务内额外编译依赖。按实际部署方式同步更新外置运行时依赖。 |
| `libraries` | 用目标 JDBC 等实际 JAR 替换已有嵌套库位置。核对驱动支持的 JVM 版本，保留包内索引使用的入口名。 |

支持普通 JAR、`BOOT-INF/classes/` 布局的 Spring Boot JAR，以及 `WEB-INF/classes/` 布局的 WAR。保留原启动入口、未改动的类和资源及嵌套库布局。重编译时通过步骤环境的 `JAVA_HOME` 或 `PATH` 指定支持原字节码版本的 JDK。原包签名、多版本类、混淆或反编译后无法保持类结构时，按实际阻塞补充原始工程、必要依赖或授权签名流程。

##### 改造验收与交付

在数据库路线的 `adaptation.step_refs` 中关联各受影响应用的改造和构建步骤，用 `adaptation.check_refs` 关联改造涉及的业务读写、事务及失败路径。

在目标库用与部署一致的应用账户和驱动执行原始输入对应的业务操作。按任务选取会真实触发 SQL 的认证、授权查询、写入或其他交易路径。核对业务返回值或实际数据变化，必要时在隔离数据范围内验证写入并清理。需在实际客户端完成的交互按 `PENDING_MANUAL` 单独登记。交付证据保留原包、重建包、修改范围，以及编译、扫描和业务验证结果。

### 前端

#### 工具链与依赖

根据 `packageManager`、锁文件的格式版本与 `engines` 选择 npm、pnpm 或 Yarn。执行安装依赖前，用任务选定的可执行文件核对实际版本。缺少清单声明时，根据锁文件和项目构建记录选择兼容版本。标准 npm、pnpm、Yarn 项目使用 `frontend_build`，同时利用冻结锁文件、依赖预算及缓存。

保留开发依赖。npm 按锁文件选择 `npm ci` 或 `npm install`，pnpm 和 Yarn 使用匹配的锁文件冻结选项。运行工具通过计划准备，避免工具管理器隐式联网下载。

#### 构建与发布

明确构建变量、API 地址、输出及发布方式。保留项目完整的构建和类型检查。处理类型错误时，核对锁文件对应的已安装类型声明和实际调用签名，包括可空类型、元组和重载。在任务副本用项目原有类型检查定位问题，修复后执行完整构建并发布产物。

代理配置启用前先执行其语法检查。客户端入口按 `references/deployment-and-verification.md` 的“浏览器与客户端访问”规划。

## 编写规格并生成计划

1. 参考 `assets/spec.example.json` 编写 `$TASK_ROOT/plans/spec.json`。沿用已确认的组件 ID，填写步骤和验收。规格中可省略已确认的目标、事实、材料和路线，由 `plan` 从确认记录补齐。
2. 按 `references/plan-fields.md` 声明步骤的输入、产出、命令依赖和环境凭据。替换路线补写 `adaptation`，指定版本时用 `versions` 关联实际版本检查。复杂脚本用独立文件承载，先检查语法并明确 `cwd`。涉及客户端入口时，按 `references/deployment-and-verification.md` 的“浏览器与客户端访问”核对对外端口与访问规则，将所需变更写入计划。
3. 以规格文件为编辑源生成计划。返回 `PLANNED` 后，使用独立的 `plan_file` 进行诊断、审阅和执行。

```bash
python3 "$FRESH_INSTALL_CLI" plan --spec "$TASK_ROOT/plans/spec.json" --summary
```

规格示例按介质导入、暂存、解包、发布和验收组织。它用归档中的 `release/version.txt` 演示文件依赖，以 `after_steps` 关联发布步骤。将示例 ID、路径、动作及预期值替换为本任务的实际内容。

## 审阅前诊断

将 `PLAN_FILE` 设为 `plan_file` 返回的绝对路径。审阅计划前运行 `readiness`，处理 `blockers`。诊断检查计划中的 Bash/sh 内联命令和 `write` 生成的 Shell 脚本语法。已有脚本在任务工作区用其解释器的 `-n` 参数检查。

```bash
python3 "$FRESH_INSTALL_CLI" readiness --plan "$PLAN_FILE" --summary
```

## 审阅与授权

展示计划中的实际命令、改造内容、安装位置、系统变更和验收范围。

```bash
python3 "$FRESH_INSTALL_CLI" review --plan "$PLAN_FILE"
```

收到用户对具体计划的授权后，将 `RESPONSE_FILE` 设为任务内的实际回复文件，将 `RESPONSE_REF` 设为该回复的引用。输入分析、选型和执行授权各引用真实来源。

```bash
python3 "$FRESH_INSTALL_CLI" confirm-scope --plan "$PLAN_FILE" \
  --response-file "$RESPONSE_FILE" --response-ref "$RESPONSE_REF" \
  --facts-confirmed --routes-confirmed
```

确认记录涵盖目标、输入、部署范围、实际步骤、计划声明的环境、工具配置及验收。首次执行步骤前，修改上述内容时，重新展示实际计划并取得执行授权。已有步骤检查点时，按 `references/recovery-and-delivery.md` 的“修复与恢复”核对可在原范围内继续的技术调整。用 `review --summary` 查看 `review_file`、是否需要更新范围确认及既有探针的变更。

## 正式预检

获得授权后，`execute` 会在安装前自动运行正式预检。返回 `PASS` 时进入部署，返回 `BLOCKED` 时查看本轮阻塞。可用下列命令单独诊断。

```bash
python3 "$FRESH_INSTALL_CLI" precheck --plan "$PLAN_FILE" --summary
```

依赖由前置步骤生成时，可标记为 `DEFERRED`，在实际使用前检查产出的文件或命令。每次调用使用 `status` 返回的任务绝对路径，并为当前 Shell 设置所需变量。
