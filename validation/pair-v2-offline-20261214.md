# Codex Pair 2.0 · P4 离线回归

2026-12-14，Windows x64，Python 3.13.9，Git 2.56.0.windows.4，Node v26.13.0。产品基线为 `e5b64872c6d414bce65d13e64e4234f475e53dc1`。本批只变更测试与验收记录，保留 `formal=false / needs_validation`。

## 结果与复测

采用空白 CODEX_HOME、临时用户目录和独立临时目录。真实窗口的三个开关均未启用。全量入口为 `python -B -X utf8 -m unittest discover -v`。同一测试类由多个模块导入时会被重复发现，按 unittest 完整 ID 合并。

首次运行 1,474 次，耗时 666.054 秒，1,463 次通过、1 次失败、10 次跳过，退出码为 1。补齐下列输入后只重跑受影响的测试，按完整 ID 合并为 **1,262 项通过、3 项跳过**，共 1,265 个不同 ID。未执行的是 `test_real_daemon_claim_and_complete`、`test_two_real_clis_parallel_questions_duplicate_restart_and_integration`、`test_real_appserver_and_queue`。合并结果来自多次运行。

- 首轮缺少 `reader-symlink.json`。补齐仅指向本轮 `reader-source.json` 的文件符号链接后，Windows 输入校验测试通过。仅创建链接时使用一次管理员权限。
- 在临时用户目录恢复哈希为 `43ce0c2ae473bb129c60d3b98b9a36722846e2c2a6d2754afab76151973d27a2` 的固定 reader.dll 副本，6 项加载及句柄测试通过。
- [历史客体测试](../tests/test_fothk_consistency.py)改用可指定的 `CODEX_PAIR_GUEST_FIXTURES`，默认读取当前用户的 `Downloads/system-image-review`。指定旧机归档后只读复测该模块，32 项通过。历史样本仍有 13 处差异，检查器按预期保留 `needs_validation`。没有新建虚拟机或采集新证据。

## 独立重复运行

用 `python -B -m validation.pair_v2_endurance -v` 可复现[三个专项场景](pair_v2_endurance.py)。这些用例不计入 discover。窗口身份、通信、握手终态及用量由测试夹具提供。领取、依赖校验、调度和数据库写入使用项目代码。

| 场景 | 实际检查 |
| --- | --- |
| 双向交接 100 次 | A/B 各交付 50 次。200 条任务或结果消息各投递一次，100 份交付完成分页确认，提前确认和重复领取均拒绝。交付后重开数据库 10 次，完整性和外键检查通过。 |
| 角色互换 20 轮 | 两个模拟原窗口轮流发起，产生 20 个不同协作 ID。每轮首个成功创建者为 A，另一个为 B，19 次旧邀请均拒绝。使用共享树夹具，仅核对角色。 |
| 不对称用量 60 项 | A 每项注入 200，B 每项注入 100，每个回合重复上报两次。A 分到 20 项，B 分到 40 项，最终各计 4,000。中途重开数据库一次。真实计费和账号额度仍待测。 |

## 发行输入

技能入口校验通过。清单 135 项加清单自身共 136 个文件，Git 归档逐字节核对通过，49 个 Python 文件可解析，132 个本地文档链接均能在包内定位。分别从工作树和提交归档构建的 ZIP 均为 735,435 字节，SHA-256 为 `d0c1e163bddb90565eac5ffd97d8fd47b66fd149956d0ea25b14ee5b61d2662e`。

临时安装后从源码目录外核对 `finish-stage`、`integrate`、`doctor` 帮助和参数，使用 `python -E -s -B -X utf8` 均通过。额外尝试 `python -I` 直接运行 pair.py 时，脚本目录不在搜索路径，报 `ModuleNotFoundError: No module named 'pair_json'`。不把该启动方式列为通过。未替换用户安装。


## 验收索引与证据范围

[需求索引](../references/next-version-matrix.md)包含 182 个不同验收编号和 S01–S30 共 30 条调度规则。下表列出相应的离线证据和仍需核验的条件。用例与需求并非一一对应，不能按测试数给需求打勾。

| 验收编号族 | 对应的离线检查 | 尚不能据此确认 |
| --- | --- | --- |
| DIAG、RO、CLAIM、DATA、FLOW、ASSIGN | 诊断、原领取恢复、分页、重复消息、交付事务和重复调度 | 真实窗口唤醒和断线后的运行权 |
| AUTH、EXEC、CONTRACT、HISTORY、REC、BLOCK、SUPER、STATE、APPLY、POLICY、COUNT、SCOPE | 恢复许可、审核契约、旧结果拒绝、计数、范围和应用状态 | 真实服务回执与活动协作切换 |
| BOOT、CLI、LIVE、MIG、WATCH、EVID | 版本预检、迁移、守护进程、证据解析 | 当前 CLI 原窗口绑定及真实业务闭环 |
| TREE、SAVE、GIT、TURN、PAUSE、CTL | 临时 Git 工作树、检查点、回合终态、暂停与恢复条件 | 原生工具全部停止、跨窗口继续及四窗口竞争 |
| POOL、BUDGET、APOOL、ROLE、CTX、TRACK、REPORT、MPOOL | 辅助槽位、用量归属、贡献链和审核记录 | 多个真实审核会话的消耗、隔离和独立性 |
| WIN、ISOLATE、UPSTREAM、PACKAGE | Windows 文件处理、固定依赖、临时打包与安装 | 受信执行环境、系统映像、动态内容和正式安装 |

| 调度规则 | 检查结果的适用范围 |
| --- | --- |
| S01、S04、S06、S07、S14–S16、S20、S22、S23、S28 | 有负担选择、审核容量、额度保护、真实 Git 工作树、资源互斥、交付确认和投递前复核的离线用例。真实账号和并发效果待测。 |
| S02、S03、S05、S08–S13、S17–S19、S21、S24–S27、S29、S30 | 尚需按原规则补充逐项场景或实机记录，尤其是长时间公平性、用户求助合并、资源紧张时的调整和实际并行收益。 |

## 下一步

保留[预发行版本的 8 个未关闭范围](../references/pre-release-20261110.md)。真实测试需使用用户选定的原窗口和专用项目，先核验 CLI、绑定、传输与回合终态，再测试双向接续、额度读数、忙闲切换和暂停恢复。四窗口及长时间运行另行记录。不得把离线通过当作已安装、已加载或正式放行。
