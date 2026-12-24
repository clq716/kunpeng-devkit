# 源码迁移 Skill 开发入口

本文件只给修改 Skill 的助手读，不随 Skill 发布。执行迁移任务时读对应 Skill 的 `SKILL.md`。

修改 `go-kunpeng-migration/` 之前：

1. 读[文档入口](../../doc/source-migration/go-kunpeng-migration/README.md)，按任务找到对应的一篇设计。
2. 想换做法时先查[决策记录](../../doc/source-migration/go-kunpeng-migration/决策记录.md)，找工作时看[待办](../../doc/source-migration/go-kunpeng-migration/待办.md)。
3. `doc/source-migration/go-kunpeng-migration/archive/` 只用于追查历史，不作依据。
4. 改了代码，就在同一次提交里更新对应文档。更新完运行 `python3 -B tools/go-migration-docs/doc_check.py status --write` 和 `check`。
