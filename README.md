# RPC 截止期传递台

值班工程师可以在本地复算一次合成 RPC 中每条嵌套调用获得的时间、熔断证据、推测调用的接受结果及多余写入的撤销凭据。时间是整数毫秒逻辑时钟。输入只包含虚构服务、调用和写入代号。程序不连接服务、不启动 RPC，也不执行外部撤销。

## 运行

从仓库根目录用 Python 3.11+ 运行，无依赖安装和网络步骤。第一次打开 SQLite 文件会建表。

```sh
python -B -m rpcbudget --db checkout.sqlite demo
python -B -m rpcbudget --db checkout.sqlite snapshot
python -B -m rpcbudget --db checkout.sqlite audit
python -B -m unittest discover -s tests -v
```

演示中 checkout 先分出 billing 55 ms、analytics 30 ms，billing 再分出 tax 26 ms、receipt 19 ms。tax 被熔断，冷却后持探测凭据再次获准。receipt 对冲先抵达，主调用随后报告另一笔写入。撤销失败时仍不能封存，确认成功后才得到 `outcome_committed`。

## 四个独立入口

| 命令组 | 操作 | 持久状态 |
| --- | --- | --- |
| `plan` | `root` 开根包络，`split` 按最低保留、权重和上限分配，`release` 回收子包络剩余 | `envelopes`、`fanouts` |
| `circuit` | `policy` 定义修订，`sample` 放入时间桶，`permit` 推演门禁，`probe_result` 结算探测租约 | `circuit_policies`、`observations`、`circuit_states`、`probes` |
| `race` | `start` 申请主调用或对冲，`finish` 选中首个合格结果并可登记带部署证明的候选，`compensate` 确认副作用撤销，`enroll_authority` 登记合成证明权威 | `attempts`、`winners`、`undo_obligations`、`undo_receipts`、`attestation_authorities`、`attested_candidates` |
| `commit` | `declare` 固定必需与可选调用集合（可声明语义角色和授权陈旧窗口），`seal` 冻结接受集、等待清理并发布结论，`authorize_write` 按已发布整包判定当前部署写权限 | `outcome_contracts`、`role_contracts`、`outcome_proposals`、`commitments` |

各组均有 `fixtures/<group>-normal.jsonl` 和 `-failure.jsonl`。每个例子使用新库。`plan` 与 `circuit` 可直接运行相应夹具。`race` 先 `apply fixtures/race-basis.jsonl`。`commit` 先 `apply fixtures/commit-basis.jsonl`。随后例如运行：

```sh
python -B -m rpcbudget --db receipt.sqlite apply fixtures/race-basis.jsonl
python -B -m rpcbudget --db receipt.sqlite race fixtures/race-failure.jsonl
```

## 裁决与边界

- 子包络每笔授予 `grant_ms`，开始时刻加授予量得到排他的截止期。每次新增分配的上限为 `min(父截止期 − 当前时刻, 父授予 − 子授予累计 + 已回收) − 父保留`，下限为 0。最低值不可同时满足时整笔拒绝。先满足最低值，再按约定权重和尾数分，平手按调用 ID。释放只回收 `max(0, 子截止期 − 释放时刻)`，已消耗区间仍占账。
- 熔断按服务及生效修订隔离，只看准入时刻前已收到的桶内证据。桶数含当前桶。滚出接收窗口的样本有证据但不计票。冷却结束只能租出一个探测凭据，到期、换代及回执时间倒退均被拒绝。成功探测清除先前故障窗口的有效影响。
- 一次调用最多一个主尝试和一个对冲，对冲必须等待阈值且主尝试尚未终结。抵达时刻必须严格早于子包络截止，探测尝试还须通过租约结算。先抵达的合格结果赢，同一抵达时刻按事务先后决定。失败、迟到、未获接受结果上的副作用仍有撤销责任。在调用方封存前允许报告在途尝试的真实结果。`cancelled` 表示有合成的无副作用确认。
- 根合约仅验收声明过的后代，所有必需调用和可选法定数量都达标才可冻结成功。截止期未达标时冻结拒绝。冻结后停止接受新工作和候选结果，开放的尝试必须终结，接受集之外的副作用必须有撤销确认。发布凭据后不可改写。
- 声明语义角色（`config`、`cert`）的合约按角色受证候选形成接受集：整包只在每个必需角色都有候选、且全部候选同属一个部署域和同一个受证快照纪元时才相干。一次根读取只接受两个语义角色，每角色两个候选（主尝试与对冲）。配置与证书分属部署 12 与 11 时，即使两条回复各自成功也拼不出真实部署而被拒；两个服务碰巧相同的自有版本号不会合并部署。候选必须进入与其受证角色相同的槽位，备用不能冒充另一角色凑数。
- 候选的部署证明是可信合成凭据：`enroll_authority` 登记权威后，由 `mint_credential` 用 HMAC-SHA256 对部署域、快照纪元、层级（`live`/`cache`）、新鲜窗口和尝试绑定签名，`finish` 只接受签名合法、权威已知、绑定到本尝试且时间不晚于抵达时刻的凭据；不读取真实配置或证书服务。层级不可互换：全 `live` 才是当前部署；全 `cache` 且在 `allow_stale`/`max_staleness` 授权窗口与自身新鲜期内，才发布明确标作该部署的降级整包，降级属性随证据保留。混合层级、超授权陈旧或超出新鲜期都不发布；可选法定数量是固定合约，降级不会把它调小。
- `seal` 发布的整包不可就地改写：旧部署整包封存后，新部署的单个角色抵达不能替换包内凭据，必须用新根合约重新组成完整部署、重新受证后另行发布，旧包仍是旧包。`authorize_write` 只对未降级的 `live` 整包授予当前部署写权限；授权陈旧整包与无受证的旧合约均为只读。不带语义角色的原合约完全保持既有 winner/quorum 语义。

## 证据

每行一个 UTF-8 JSON 对象，字段为 `id`、`op`、`data`。另用事件 ID 提交更新或重试。相同 ID 只接受完全相同的记录字节。格式错误终止本次文件读取，之前已提交的行仍可完整重放。业务拒绝产生正常回执。业务状态与回执在同一个 SQLite IMMEDIATE 事务内写入。

`audit` 从原始命令逐行重算，在未创建的库路径初始化并核对每项回执和全部业务表。也可用 `export checkout.hex` 导出原始记录，再用 `--db reproduced.sqlite restore checkout.hex` 复算。这里的探针、执行、撤销证据由夹具显式提交。程序使用单 SQLite 写者、逻辑时钟和有限权重分配模型。
