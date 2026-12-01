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
| `circuit` | `policy` 定义修订，`sample` 放入时间桶，`permit` 推演门禁，`probe_result` 结算探测租约；`health_complete`/`health_censor` 留真实终点与删失事实，`experiment_plan`/`experiment_complete` 管理独立探测实验 | `circuit_policies`、`observations`、`health_observations`、`circuit_states`、`probes`、`probe_basis`、`probe_experiments`、`probe_experiment_units` |
| `race` | `start` 申请主调用或对冲，`finish` 选中首个合格结果，`cancel` 记录停止等待及原因，`observe_endpoint` 补报到访前未观察的真实终点，`compensate` 确认副作用撤销 | `attempts`、`attempt_facts`、`winners`、`undo_obligations`、`undo_receipts` |
| `commit` | `declare` 固定必需与可选调用集合，`seal` 冻结接受集、等待清理并发布结论 | `outcome_contracts`、`outcome_proposals`、`commitments` |

各组均有 `fixtures/<group>-normal.jsonl` 和 `-failure.jsonl`。每个例子使用新库。`plan` 与 `circuit` 可直接运行相应夹具。`race` 先 `apply fixtures/race-basis.jsonl`。`commit` 先 `apply fixtures/commit-basis.jsonl`。随后例如运行：

```sh
python -B -m rpcbudget --db receipt.sqlite apply fixtures/race-basis.jsonl
python -B -m rpcbudget --db receipt.sqlite race fixtures/race-failure.jsonl
```

## 裁决与边界

- 子包络每笔授予 `grant_ms`，开始时刻加授予量得到排他的截止期。每次新增分配的上限为 `min(父截止期 − 当前时刻, 父授予 − 子授予累计 + 已回收) − 父保留`，下限为 0。最低值不可同时满足时整笔拒绝。先满足最低值，再按约定权重和尾数分，平手按调用 ID。释放只回收 `max(0, 子截止期 − 释放时刻)`，已消耗区间仍占账。
- 熔断按服务及生效修订隔离，只看准入时刻前已收到的桶内证据。桶数含当前桶。滚出接收窗口的样本有证据但不计票。冷却结束只能租出一个普通探测凭据，到期、换代及回执时间倒退均被拒绝。成功探测清除先前故障窗口的有效影响。
- 健康证据区分三种可知状态：观察到真实服务终点（`success`/`timeout`/`error`）、调用方停止等待而终点未知（信息性删失，记录停止原因与时点，绝不计入成功或失败）、以及删失单位迟到的真实终点（追加新行 `supersedes` 旧删失行，旧行保留审计）。对冲副本是同一请求的耦合重复，其结局只记事实、不铸造第二个健康单位，因此改变对冲选择不会改变表观健康。
- 对冲胜负导致的取消取决于另一副本的结果，属于依赖删失：不能套用 Kaplan–Meier 等独立删失估计，也不能删掉这些单位后报告精确失败率。门禁改用不依赖独立性假设的保守界——最坏情形界 `(失败数+删失数)/总数`，外加对已观察块的精确有限样本（Clopper–Pearson）上界与删失块的全部未知质量；只要最坏上界不低于策略阈值，普通流量保持阻断（`health_unproven`）。一个服务修订至多保留二十个合成尝试，小样本不产生因果保证。
- 收紧结论只能依靠新增的、与对冲胜负独立的受控探测实验：`experiment_plan` 事先分配全新凭据（三阶段凭据：预分配、逐单元执行、完成凭证），实验单元走独立授权租约，回执只结算自己的租约、不切换主熔断状态；合格后（失败数不超过约定且 CP 上界低于阈值）才恢复受限流量。已有流量或健康标识不能改个 mode 当作独立证据，token 撞已有身份即拒绝。
- 一次调用最多一个主尝试和一个对冲，对冲必须等待阈值且主尝试尚未终结。抵达时刻必须严格早于子包络截止，普通探测尝试还须通过租约结算。先抵达的合格结果赢，同一抵达时刻按事务先后决定。失败、迟到、未获接受结果上的副作用，以及取消时仍发生的副作用，都有撤销责任。在调用方封存前允许报告在途尝试的真实结果。`cancel` 是带原因（`hedge_won`/`deadline`/`abandoned`）的停止等待事实，不向熔断伪造 timeout；真实终点用 `observe_endpoint` 追加，调用方可见的 `cancelled` 状态不被改写，先前借出的探测凭据快照也不被倒写。
- 根合约仅验收声明过的后代，所有必需调用和可选法定数量都达标才可冻结成功。截止期未达标时冻结拒绝。冻结后停止接受新工作和候选结果，开放的尝试必须终结，接受集之外的副作用必须有撤销确认。发布凭据后不可改写。

## 证据

每行一个 UTF-8 JSON 对象，字段为 `id`、`op`、`data`。另用事件 ID 提交更新或重试。相同 ID 只接受完全相同的记录字节。格式错误终止本次文件读取，之前已提交的行仍可完整重放。业务拒绝产生正常回执。业务状态与回执在同一个 SQLite IMMEDIATE 事务内写入。

`audit` 从原始命令逐行重算，在未创建的库路径初始化并核对每项回执和全部业务表。也可用 `export checkout.hex` 导出原始记录，再用 `--db reproduced.sqlite restore checkout.hex` 复算。这里的探针、执行、撤销证据由夹具显式提交。程序使用单 SQLite 写者、逻辑时钟和有限权重分配模型。
