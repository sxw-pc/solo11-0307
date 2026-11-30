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
| `plan` | `root` 开根包络，`split` 按最低保留、权重和上限分配，`release` 回收子包络剩余，`calibrate` 登记跨时钟域校准证明 | `envelopes`、`fanouts`、`clock_domains`、`clock_proofs`、`clock_constraints`、`clock_bounds`、`network_bounds` |
| `circuit` | `policy` 定义修订，`sample` 放入时间桶，`permit` 推演门禁，`probe_result` 结算探测租约 | `circuit_policies`、`observations`、`circuit_states`、`probes` |
| `race` | `start` 申请主调用或对冲，`finish` 选中首个合格结果，`compensate` 确认副作用撤销 | `attempts`、`winners`、`undo_obligations`、`undo_receipts` |
| `commit` | `declare` 固定必需与可选调用集合，`seal` 冻结接受集、等待清理并发布结论 | `outcome_contracts`、`outcome_proposals`、`commitments` |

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

## 跨时钟域截止期

合成模型至多三个时钟域、四条差值约束和一层跨域调用，不做真实时钟同步。`calibrate` 的每条证据声明时钟域、校准有效区间 `[valid_from, valid_to)`、形式为 `lo ≤ o_a − o_b ≤ hi` 的整数差值约束，以及逐跳网络时延界。同一证明可追加约束，边界用全源最短路径闭包重算：出现负环即校准矛盾，整笔拒绝；网络界只允许收紧；证据未覆盖的域或区间一律判 `clock_evidence_missing` / `clock_evidence_unprovable`，绝不猜测偏移。不同域的读数从不直接相减，每份证明各自保存闭包，翻译结果不跨证明共用缓存。

两个域共用同一偏移因子时登记一条 `[0, 0]` 约束：共同误差被保留为单一变量，区间不会被拆成独立极值。例如 A、B 相对根各有 ±5 ms 独立偏移时，A 到 B 的 8 ms 观测间隔在根帧上可能长达 18 ms，10 ms 合同只能判未证明；追加共同因子约束后上界收紧为 8 ms，同一未发布结果即可证明及时。

跨域 `split` 必须引用有效证明，并在发出时固定合同风格，事后不得切换：

- `absolute`：按证明闭包把父截止期翻译到子域，只有在所有兼容时钟解释下 `arrived < deadline` 才接纳，可能及时不等于必然及时。
- `hop`：先从父剩余预算扣除该跳已担保网络上界，再授予子处理时长；根截止 10 ms、网络上界 7 ms 时子处理只拿到 3 ms 级别的合同，4 ms 的子结果由本地整数 fence 拒绝。

后续校准只能收紧未发布结果的资格：证据不足的成功让尝试保持 `running`，证明收紧后可重新报告并胜出；已经发出的 `grant_ms`/`deadline` 与已发布 winner 永不追溯增额或重开。winner 记录所用证明与修订号，根 `seal` 时所有跨域 winner 必须引用同一份仍在有效区间内的证明，否则返回 `clock_seal_conflict`。探测租期与撤销责任始终按发出尝试的原域结算。

## 证据

每行一个 UTF-8 JSON 对象，字段为 `id`、`op`、`data`。另用事件 ID 提交更新或重试。相同 ID 只接受完全相同的记录字节。格式错误终止本次文件读取，之前已提交的行仍可完整重放。业务拒绝产生正常回执。业务状态与回执在同一个 SQLite IMMEDIATE 事务内写入。

`audit` 从原始命令逐行重算，在未创建的库路径初始化并核对每项回执和全部业务表。也可用 `export checkout.hex` 导出原始记录，再用 `--db reproduced.sqlite restore checkout.hex` 复算。这里的探针、执行、撤销证据由夹具显式提交。程序使用单 SQLite 写者、逻辑时钟和有限权重分配模型。
