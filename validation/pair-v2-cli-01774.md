# Codex Pair 2.0 · P0 接口核对

2026-12-14，Windows x64，Python 3.13.9。结论为 `needs_validation`，不放行新版本，不代表原窗口通信已通过。

## 输入

- 开发起点 `2c0068bc8e62cc547bc6f9b05b1d514ce1aa56cd`。发行清单 SHA-256 为 `c53596a554a5ed7af7f15718a73b424269ada399076753c55ecd4ec188a3a615`，132 项匹配。
- 安装目录清单 SHA-256 为 `55c8e19b7c2bc41fb65b4fe73fabbc2e95049769e77da66e9db518bc01b6103f`，116 项匹配。两份清单共有脚本中有 21 项排除换行后仍不同。独立握手使用开发起点的适配器。
- 原生 codex-cli 0.177.4，文件 SHA-256 为 `a7e945068d6eee4c2f6ffbaf0e7532fb1f2fbee787f87c967c0303d81a19b03b`，Windows 签名有效，签名者 OpenAI OpCo, LLC。安装版和开发起点的 pair_producer 均未注册此版本。

## 离线复核

在空白输出目录分别导出常规和实验声明。PowerShell 变量 $exe 指向已确认的原生程序，$out 指向独立临时目录。

```powershell
& $exe app-server generate-json-schema --out "$out/standard"
& $exe app-server generate-json-schema --experimental --out "$out/experimental"
python -I -B validation/check_cli_contract.py "$out/standard" "$out/experimental"
```

检查脚本只读取导出文件，检查选定的方法名、字段名称和回合视图选项，不验证完整类型、方法行为或版本来源。退出码 0 表示所查声明齐全，1 表示缺口，2 表示参数错误。结果中的 input_sha256 是按文件名称排序后对选取文件的哈希映射进行摘要。

| 模式 | 输入摘要 | 缺口 | 后台终端列表 |
| --- | --- | --- | --- |
| 标准 | `afbd809834e5f36697bcd69e08dba4db182eac90cde9b60cce6020e7e99e7942` | 0 | 未声明 |
| 实验 | `6bce790d577c6ad21824008f20644ea75153e40a16044af667859b8c24dfddd8` | 0 | 已声明 |

8 项检查通过，涵盖两套真实声明、标准声明缺实验接口、缺 totalTokens、无效 JSON、同目录拒绝、空目录失败和完整命令成功。

## 运行时观察

用 pair_transport.AppServer 分别在两个空白 CODEX_HOME 中以 metadata_only 和独立 stdio 初始化，实验模式另开 experimental_api。两次 codexHome 都和隔离目录一致。对各自随机生成的不存在 UUID 调用 thread/read 和 thread/turns/list，均返回 -32600 thread not loaded。两个进程均退出，未生成会话记录。未加载用户会话或提交消息。

独立进程请求 runtime_metadata 被适配器以 Original runtime metadata requires shared read-only connection 拒绝，未连接真实共享服务。queue --help 说明 --resume 失败仍可成功退出。当前 QueueTransport 只提交 queue，未传 --resume。两种方式都不能仅凭退出码确认开工。

## 2026-12-15 首轮只读适配复核

开发分支以版本号和上文原生程序的 SHA-256 共同限定只读观察。用空白临时主目录、本机固定响应和单进程隔离会话验证。程序身份、线程读取和回合列表均符合预期。观察进程拒绝 `turn/start`。单独执行 `queue` 时未加 `--resume`，程序返回队列号，列表可读。上述检查没有使用真实账号，也没有验证原窗口唤醒。

临时会话请求执行 `Write-Output` 和 `Get-Location`，策略均返回 `rejected: blocked by policy`。未取得实际工具执行回执，`tool_fields` 仍为 `not_verified`。该构建不在正式回执适配列表中。预检通过后若适配文件发生变化，新操作也须重新预检。历史执行继续按原记录对账。

## 2026-12-15 逐次审批与回执复核

首轮使用 `approvalPolicy=never`。本轮保持只读沙箱，按受管审核的 `on-request` 方式请求审批。仅对获准的 `Get-Location` 返回单次 `accept`，未添加持久规则。两次独立会话均由本机固定响应触发，实际执行由上文签名程序完成。命令退出码为 0，输出指向各自的临时项目目录。

第二次核对了启动文件、原生进程、线程、回合及审批项。接口 `commandExecution` 与原始 `item_completed` 中的 `CommandExecution` 标识相同，命令参数按原顺序编码后与审批文本一致。工作目录、进程号、终态、退出码和输出相符。重新打开只读观察进程后，`tool_fields` 为 `observed`。本地测试提供方仍被正式身份检查拒绝。

开发分支只为该版本和 SHA-256 组合启用双来源回执适配。脱敏样本见 [producer-cli177.json](../tests/fixtures/producer-cli177.json)。[回归测试](../tests/test_cli177_producer_compat.py)覆盖单一来源、字段冲突、构建变化、进程复用、证据缺失及审核结算。结算测试使用隔离夹具。固定验证器的专用执行文件限制未变。

## 待验收

使用用户指定的两个不同账号原 CLI，在隔离项目验证原绑定、身份、空闲与忙碌投递、队列号到真实回合的对应、领取、分页确认、工具终态、双向接续及重启对账。原会话查询失败时保留未知，不重发。真实项目仍需核实每次审核的执行凭据和共享执行器权限。既有 182 项、30 项调度规则和预发行八个范围保持原状态。
