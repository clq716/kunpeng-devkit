# 并发与内存亲和性规则（memory-affinity）

覆盖 ARM 弱内存模型适配与指针生命周期两类能力。规则 ID、分级与修复边界在此定义，SKILL.md §5.5~§6.5 引用本文。

## 1. 规则与分级

| 规则 ID | 名称 | 分级 | 自动修复边界 |
|---|---|---|---|
| PORT-MEMORDER-002 | 无锁队列发布/观察同步缺失 | A / B / C | A 档且 SPSC 双方线程角色明确时可自动改；B/C 只出候选 |
| SAFE-DOUBLEFREE-002 | 双重释放 | A/B | 同一函数内已确认的指针释放路径可局部闭环时自动修 |
| SAFE-UAF-003 | 释放后使用 | A/B | 别名 UAF（+view 指针）按 B 出候选，不机械置空 |
| SAFE-DANGLING-001 | 持久句柄未清空导致重复清理 | A/B | 需跨函数确认清理职责，默认 B 候选 |

**分级定义**（与验证包 evaluator 一致）：

| 档 | 含义 | 实施 |
|---|---|---|
| A | 缺陷与修复边界可由源码证据闭合，线程角色与所有权明确 | 自动应用修改并验证 |
| B | 根因可定位，但修复需跨函数/跨模块决定（别名、清理职责、fence 协议） | 只出候选方案 + 假设 + 影响 + 验证计划 |
| C | 线程角色、所有权或外部接口契约未知 | 输出 needs_context 与所需信息，禁止猜测 |

**硬性禁止**：不得用统一 `seq_cst` 替换全部 relaxed；不得只插 fence 而不建立发布/观察关系；不得把 MPMC 改成 SPSC；不得把 `nullptr` 置空当作所有权修复；不得改变返回值、校验和与队列顺序保证。

## 2. 内存序检测（PORT-MEMORDER-002）

### 2.1 识别对象

识别"索引对 + 槽位数组"形状的无锁队列，或封装了索引的类（如 `Cursor`）：

- 两个以上索引型原子量：`write/read`、`head/tail`、`produced/consumed`、`enqueue/dequeue` 位置；
- 槽位容器：`T slots[N]`、`std::array<T, N>`；
- 发布方：写槽位 → store 本方索引；观察方：load 对端索引 → 读槽位。

### 2.2 正确关系（对照，避免误改）

| 位置 | 正确序 |
|---|---|
| 发布索引 store | `release` |
| 观察对端索引 load | `acquire` |
| 本线程自身索引的 load/store | `relaxed`（允许） |
| 纯统计计数（fetch_add/load） | `relaxed`（允许，不发布 payload） |

判定缺陷需同时满足：SPSC 双线程角色明确；两条同步链（发布→观察）至少一条缺少 release/acquire；缺失位置直接承担 payload 发布或对端观察。

扫描器的 `tier` 来自单文件特征，只用于排列候选。对于跨文件封装（如 `Cursor` 被 `Channel` 使用），从命中的操作追到入队和出队调用点，分别核对写槽位后发布与读完后归还槽位的同步链。记录生产者、消费者、同一个原子索引及实际调用点的文件和行号。若调用点中的对端读取与本线程读取共用封装，先区分调用者，避免把本线程读取一起改掉。

两条链均查清且能定位缺失的 store/load 时，可回写 `review.tier = "A"` 和 `review.evidence`，再修复缺失位置。保留原 `tier`。证据不足时继续按 B/C 处理，volatile 索引仍按 C 处理。

### 2.3 不误改清单

- 已使用 release/acquire 的正确实现（如 Boost.Lockfree、Folly ProducerConsumerQueue、验证包 `AuditChannel`）；
- 纯统计 relaxed（`Metrics`）；
- MPMC / 带 token 的多生产者协议（ConcurrentQueue、MPMCQueue、libcds）——复杂 fence 协议整体评估，不按关键字局部改；
- 线程角色未知的插件接口（`volatile` 索引 + CAS、外部接口无并发约定）→ C 档。索引可写在同一声明中，也可相邻声明一对前后缀一致的 `head/tail`（如 `m_head`、`m_tail`）；
- 单线程或仅在锁内使用的原子量。

### 2.4 修复模板

```cpp
// 发布：槽位写入后
write_.store(next, std::memory_order_release);
// 观察：读槽位前
const auto pos = write_.load(std::memory_order_acquire);
// 本线程自身索引保持不变
const auto local = read_.load(std::memory_order_relaxed);
```

C11：`atomic_store_explicit(&q->write, n, memory_order_release)` / `atomic_load_explicit(&q->read, memory_order_acquire)`，保持 C11 语法，不混入 C++。

## 3. 指针生命周期检测

### 3.1 检测判据

| 规则 | 判据 |
|---|---|
| 双重释放 | 同一函数内，同一执行路径会多次释放同一个指针，如提前释放后经 `goto` 进入公共 cleanup。提前释放后直接 `return` 的路径不会进入后续清理。 |
| 释放后使用 | 释放后同一指针仍被读取、解引用、作为实参传递；别名（`const T* view = p`）在 `free(p)` 后仍被使用 |
| 持久句柄残留 | `close/destroy/drop` 函数释放成员指针后未置空，调用方仍以非空判断再次清理；`new[]` 提前退出与统一 `delete[]` |

直接释放点包括 `free()`、`delete`、`delete[]`。封装名称（`*_drop` / `*_free` / `*_destroy` / `*_release` / `*_close`）只用于定位。扫描器会排除能从简单参数或直线代码中确认的整型实参，例如 `socket_close(int fd)`。其他封装先给候选。复核时看实参类型、封装定义或接口契约：关闭文件描述符等标量资源记 `no-change`。确认封装释放同一所有者的指针且修复能闭合时，才可在 `review` 记录 A 档证据。仅别名仍被使用的情况保持 B 档。

### 3.2 不误改清单

- 作用域退出前释放、释放后不再使用（无需强制置空，如 zlib 正常清理）；
- 释放后立即重新赋值（`p = new ...`）；
- 互斥分支释放（`if/else` 各释放一次）；
- RAII（`unique_ptr`）、move 语义；
- 异常/非局部跳转（libpng `setjmp/longjmp`）——按跳转语义整体评估，不当普通 cleanup；
- 延迟回收（RCU `call_rcu`、hazard pointer、epoch）——延迟释放不算遗漏或重复释放。

### 3.3 修复模板（来自验证包 reference-edits）

| 场景 | 修复 |
|---|---|
| goto cleanup 重复释放 | 提前释放后置空，并在公共 cleanup 判空，除非释放接口已允许传入空指针 |
| 别名 UAF | 先取值再释放：`int value = checksum(view,16); blob_drop(owner); owner=NULL; return value;` |
| 持久句柄 | `free(s->buffer); s->buffer = NULL;` |
| new[]/delete[] | `delete[] data; data = nullptr; result = 5;` 保留返回值 |

修复必须保留：函数返回值、payload 校验、正常/提前退出路径、校验和等可观测行为。

## 4. 验证要求

| 类别 | 方法 |
|---|---|
| 内存序 | 真实生产/消费线程；3 个随机种子或 3 轮；每轮 ≥100000 条；校验内容、唯一性、顺序、空满、回绕、复用 |
| 生命周期 | ASan 覆盖目标路径与正常清理；分配失败注入仅限契约可控的局部测试 |
| 辅助 | TSan 独立构建，仅作辅助，不单独证明内存序正确；缺失不伪装通过 |
| 架构 | ARM / x86 构建与运行分别记录；缺环境保持 `applied_unverified` |

正确实现对照不得为了增加修改量而改写；未知契约输出 needs_context；别名 UAF 保持 B 档，不因复现简单而升 A。
