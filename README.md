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
| `plan` | `root` 开根包络，`split` 按最低保留、权重和上限分配，`release` 回收子包络剩余，`negotiate`/`accept_shortening` 受证协商缩短在途期限 | `envelopes`、`fanouts`、`shortening_negotiations`、`shortening_acceptances`、`shortenings` |
| `circuit` | `policy` 定义修订，`sample` 放入时间桶，`permit` 推演门禁，`probe_result` 结算探测租约 | `circuit_policies`、`observations`、`circuit_states`、`probes` |
| `race` | `start` 申请主调用或对冲，`finish` 选中首个合格结果，`compensate` 确认副作用撤销 | `attempts`、`attempt_terms`、`winners`、`undo_obligations`、`undo_receipts` |
| `commit` | `declare` 固定必需与可选调用集合，`seal` 冻结接受集、等待清理并发布结论 | `outcome_contracts`、`outcome_proposals`、`commitments` |

各组均有 `fixtures/<group>-normal.jsonl` 和 `-failure.jsonl`。每个例子使用新库。`plan` 与 `circuit` 可直接运行相应夹具。`race` 先 `apply fixtures/race-basis.jsonl`。`commit` 先 `apply fixtures/commit-basis.jsonl`。随后例如运行：

```sh
python -B -m rpcbudget --db receipt.sqlite apply fixtures/race-basis.jsonl
python -B -m rpcbudget --db receipt.sqlite race fixtures/race-failure.jsonl
```

## 裁决与边界

- 子包络每笔授予 `grant_ms`，开始时刻加授予量得到排他的截止期。每次新增分配的上限为 `min(父截止期 − 当前时刻, 父授予 − 子授予累计 + 已回收) − 父保留`，下限为 0。最低值不可同时满足时整笔拒绝。先满足最低值，再按约定权重和尾数分，平手按调用 ID。释放只回收 `max(0, 生效截止期 − 释放时刻)`，已消耗区间仍占账。
- 在途协商缩短独立于 `release`：`negotiate` 只登记提案和必要接受方，不移动任何预算。仍有承诺且期限越过新尾部的受影响包络（含后代）必须逐方 `accept_shortening` 明确接受；进度预测、调用方超时或单方面改 deadline 都不是归还证明。最后一个必要方接受时重新核验全部承诺，且新期限必须仍在未来——只收回尚未消耗的未来部分，已耗窗口继续占账。接受后旧包络期限改为新生效期限，回收到账金额等于各受影响包络的旧期限减新期限；未接受前不得先借出。每个包络至多一次缩短，根包络不可协商。
- 每份尝试在 `attempt_terms` 中冻结自己实际接受的期限。在途尝试可单独接受缩短（期限改绑），沉默则保留原承诺；缩短之后的新尝试一律按新生效期限入场，两类期限可并存。`finish` 按包络当前生效期限判定合格性：已资助他人的尾部不能被旧期限回执复活，迟到成功若带副作用仍登记撤销责任，不能贴作新预算内的 winner。回执同时给出 `accepted_deadline`（该尝试自己的期限）与 `effective_deadline`（包络生效期限）作为对应证据。
- 熔断按服务及生效修订隔离，只看准入时刻前已收到的桶内证据。桶数含当前桶。滚出接收窗口的样本有证据但不计票。冷却结束只能租出一个探测凭据，到期、换代及回执时间倒退均被拒绝。成功探测清除先前故障窗口的有效影响。
- 一次调用最多一个主尝试和一个对冲，对冲必须等待阈值且主尝试尚未终结。抵达时刻必须严格早于子包络截止，探测尝试还须通过租约结算。先抵达的合格结果赢，同一抵达时刻按事务先后决定。失败、迟到、未获接受结果上的副作用仍有撤销责任。在调用方封存前允许报告在途尝试的真实结果。`cancelled` 表示有合成的无副作用确认。
- 根合约仅验收声明过的后代，所有必需调用和可选法定数量都达标才可冻结成功。截止期未达标时冻结拒绝。冻结后停止接受新工作和候选结果，开放的尝试必须终结，接受集之外的副作用必须有撤销确认。发布凭据后不可改写。

## 证据

每行一个 UTF-8 JSON 对象，字段为 `id`、`op`、`data`。另用事件 ID 提交更新或重试。相同 ID 只接受完全相同的记录字节。格式错误终止本次文件读取，之前已提交的行仍可完整重放。业务拒绝产生正常回执。业务状态与回执在同一个 SQLite IMMEDIATE 事务内写入。

`audit` 从原始命令逐行重算，在未创建的库路径初始化并核对每项回执和全部业务表。也可用 `export checkout.hex` 导出原始记录，再用 `--db reproduced.sqlite restore checkout.hex` 复算。这里的探针、执行、撤销证据由夹具显式提交。程序使用单 SQLite 写者、逻辑时钟和有限权重分配模型。
