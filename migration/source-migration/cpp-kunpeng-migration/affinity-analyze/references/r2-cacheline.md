# PORT-CACHELINE-004：CacheLine 大小硬编码

优先级 P2。**本规则不修改源码**：只识别、提示平台差异、输出位置清单。

## 1. 问题

源码把固定值（通常是 64）当作缓存行大小，用于 `alignas`、填充、数组步长，目的是把不同线程频繁读写的数据隔离到不同缓存行，避免伪共享。鲲鹏不同型号、不同缓存层级的行大小不完全相同，在行大小为 128 字节的层级上，按 64 字节隔离的数据仍可能落进同一行，表现为吞吐上不去。

## 2. 三种取值方式

| 方式 | 性质 | 能否用于 `alignas`、填充等编译期布局 |
| --- | --- | --- |
| 写死的数字或宏，如 `#define CACHE_LINE_SIZE 64` | 编译期常量 | 能。本规则要识别的对象 |
| `std::hardware_destructive_interference_size`（C++17） | 编译期常量，值由编译器和标准库决定 | 能。不是写死的数字，不算硬编码 |
| `sysconf(_SC_LEVEL1_DCACHE_LINESIZE)` | 运行时查询 | 不能，只能用于运行期计算（分配大小、动态步长） |

关于后两种方式需要知道的事实：

- 在 aarch64 的 glibc 上，`sysconf(_SC_LEVEL1_DCACHE_LINESIZE)` 返回的是用户态可见的最小数据缓存行大小，通常等于 L1 的行大小。它不反映 L2、L3 的行大小。
- `std::hardware_destructive_interference_size` 的值随编译器和目标架构变化（x86_64 上的 GCC 13.3 实测为 64），不代表目标机某一级缓存的实际行大小。

## 3. 目标机型参考参数

| 机型 | L1 | L2 | L3 | 来源 |
| --- | --- | --- | --- | --- |
| 鲲鹏 920 | 64B | 64B | 128B（鲲鹏社区资料称可配置为 64B 或 128B） | 鲲鹏社区技术文章、《鲲鹏编程与调优指南》 |
| 鲲鹏 950 | 64B | 64B | 64B | 项目内确认的参考值 |

这些是参考值。目标机的实际值以在目标机上读取的结果为准：

```bash
for d in /sys/devices/system/cpu/cpu0/cache/index*; do
  echo "L$(cat "$d/level") $(cat "$d/type") line=$(cat "$d/coherency_line_size")"
done
```

## 4. 默认保持 64B 的原因

1. `alignas`、填充和数组步长是编译期布局，运行时查询到的值填不进去；要改就必须另选一个编译期常量。
2. 该选哪个值取决于目标机型和数据实际受哪一级缓存影响，迁移阶段从源码判断不出来。
3. 改动会改变结构体大小、内存占用和二进制接口，收益要靠目标机上的性能测试确认。
4. 原始规则明确要求不要直接建议改成 128。

因此本规则对所有机型都输出"依赖 64B 的位置清单"，不设机型条件；是否调整、调整为多少，由用户在目标机实测后决定。

## 5. 候选

`candidates_r2.txt` 中的每一行：带缓存行命名的宏或常量、`alignas` 及编译器对齐属性、`hardware_*_interference_size`、缓存行查询接口。

## 6. 输出规则

1. 一条结果对应一个缓存行大小来源：一个命名常量或宏算一个来源；直接写在对齐或填充表达式里的字面量（如 `alignas(64)`），每处各算一个来源。
2. 同一来源的定义行和各处使用行合并为一条结果，`file`、`line` 取定义位置（字面量取其所在位置）。
3. `confirmed` 结果中，直接引用该常量（或直接写着该字面量）的每一行在 `cacheline_locations` 中占一条，`finding_id` 指向这条结果；同一行多次引用只算一条。间接受影响的位置（如被对齐的结构体的数组、该结构体的其他使用处）写进该条的 `related_refs`，不单独成条。只有定义、没有任何使用位置的常量，用定义位置占一条，`current_usage` 填 `other`。
4. 运行时查询接口和 `std::hardware_*_interference_size` 的使用，每个函数（查询接口）或每个声明（常量）输出一条 `excluded`。`file`、`line` 取**实际查询调用或声明所在行**，不取函数头；同一函数内多处查询合并为一条，其余位置写进 `evidence`。
5. 对齐值既不是 64、128，也不来自缓存行命名的常量（如 `alignas(16)`、`alignas(T)`、SIMD 对齐）的候选行，不产生结果。

## 7. 判定

**`confirmed`**：固定值表示缓存行大小，并且实际用于下列用途之一：

- `alignas` 或编译器对齐属性；
- 为隔离数据而加的填充；
- 数组步长或元素跨度；
- 按缓存行对齐的内存分配。

依据可以是命名、注释，或用途本身（例如把两个线程各自更新的计数器隔开）。

**`suspect`**：对齐值是 64 或 128，出现在对齐或填充代码里，但既没有缓存行命名，也无法从用途判断是否为了缓存行隔离。`missing_evidence` 写明缺什么。

**`excluded`**：

- 用 `sysconf(_SC_LEVEL1_DCACHE_LINESIZE)` 等接口在运行时取得缓存行大小。查询失败时回退到某个固定值的写法（原始规则给出的参考写法就是回退到 128）同样排除；回退值在 `reason` 中备注即可，不作为命中依据。
- 使用 `std::hardware_destructive_interference_size` 或 `std::hardware_constructive_interference_size`。在 `reason` 中备注：该值由编译器决定，不代表目标机各级缓存的实际行大小。
- 带缓存行命名但实际表示别的含义。
- 对齐值是 64 或 128，但能确认用途与缓存行无关（如 SIMD 向量对齐、协议规定的对齐）。

## 8. 报告内容

每条 `confirmed`：

- `fix_plan=none`，`auto_modifiable=false`，`modification_status=not_applicable`。
- `suggested_action` 包含原始规则建议文案的信息：

  > 第 N 行：CacheLine 大小写死为 64 字节。鲲鹏不同型号的 cache line 不一致，请以目标 CPU 实测为准（可用 sysconf(_SC_LEVEL1_DCACHE_LINESIZE) 运行时获取）。

  用于编译期布局的位置要另外说明：运行时查询值不能直接用于 `alignas` 和填充，如需调整只能更换编译期常量。
- `requires_platform_check=true`。

`cacheline_locations` 中每个使用位置一条：

| 字段 | 填写 |
| --- | --- |
| `finding_id` | 所属结果的编号 |
| `file` / `line` / `symbol` | 使用位置及涉及的结构体、成员或变量；不涉及具体对象时写所在函数名 |
| `current_usage` | `alignas`（对齐说明符或对齐属性）、`padding`（填充成员的长度）、`stride`（步长或偏移计算）、`allocation`（内存分配的对齐或大小）、`other`（以上都不是）之一 |
| `usage_form` | `compile_time`（`alignas`、填充、静态数组步长）或 `runtime`（运行期分配、运行期计算） |
| `related_refs` | 引用该结构体或变量的其他位置 |
| `evaluate_reason`、`impact_scope`、`suggested_direction` | `l3_128b_requested=false` 时留空字符串；为 `true` 时必填，分别写明为什么需要评估、会影响哪些布局和接口、建议怎样评估 |

`l3_128b_requested=true` 只让清单带上评估说明，不改变"不修改源码"的结论。

## 9. 不做的事

- 不把 64 改成 128，不输出这样的补丁或建议。
- 不把运行时查询值当作 L2、L3 的行大小，不建议把它用于 `alignas`。
- 不修改结构体布局、二进制接口或序列化格式。
- 不把伪共享问题扩大为并发重构。
