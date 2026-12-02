# zero-recall-retry Specification

## Purpose

在一轮问答即将因没有文档而零召回时，对「有重排分、问句尾部归一没有改写、且不是个人数据或代办」的问题用原阈值再检索一次，并把这一次记在同一条轨迹上。

## Requirements

### Requirement: 只对有分且未被尾部归一改写的问题再检索一次

系统 MUST 对同时满足下列条件的问题再检索一次：主检索过滤后没有文档、轨迹里有重排最高分、问句尾部归一后与原问相同、问题不是个人业务数据、问题也不是代办操作。不满足任一条时，系统不得发起这次重试。

#### Scenario: 有分且尾部归一未改写

- **WHEN** 用户问「怎么申请报销」，主检索有重排最高分且过滤后没有文档
- **THEN** 落库 `qa_trace.retry_query` 是一条与原问不同的问句，`qa_trace.retry_top1_before` 等于重试前的最高分
- **AND** 观察边界是落库字段

#### Scenario: 没有重排分

- **WHEN** 主检索没有召回候选，轨迹里没有重排最高分
- **THEN** 落库 `decision` 为 `zero_recall`，`retry_query` 与 `retry_top1_before` 均为空
- **AND** 观察边界是落库字段

#### Scenario: 尾部归一已经换过问句

- **WHEN** 用户问「年假有几天？」，尾部归一会得到不同问句，且该问句过滤后仍没有文档
- **THEN** 落库 `retry_query` 与 `retry_top1_before` 均为空，`decision` 为 `zero_recall`
- **AND** 观察边界是落库字段

#### Scenario: 个人业务数据不重试

- **WHEN** 用户问「我这个月报销了多少」，主检索有重排最高分且过滤后没有文档
- **THEN** 同步响应的 `answer` 含「你问的是个人业务数据」，落库 `retry_query` 为空，`decision` 为 `zero_recall`
- **AND** 观察边界是 API 响应与落库字段

#### Scenario: 代办操作不重试

- **WHEN** 用户问「帮我订机票」，主检索有重排最高分且过滤后没有文档
- **THEN** 同步响应的 `answer` 含「这个我做不到」，落库 `retry_query` 为空，`decision` 为 `zero_recall`
- **AND** 观察边界是 API 响应与落库字段

### Requirement: 重试只换一条问句且沿用原阈值

这次重试 MUST 使用一条与原问不同的问句，并且沿用主检索的同一阈值，不得把低于该阈值的候选送进回答。问句无法产出或与原问相同时，系统必须结束为未重试的零召回，不得让请求失败。

#### Scenario: 低于原阈值的重试结果不进入回答

- **WHEN** 符合重试条件，重试问句的最高分仍低于主检索记录的 `threshold`
- **THEN** 落库 `decision` 为 `zero_recall`，`docs_returned` 为 0，`threshold` 与未重试的零召回相同
- **AND** 观察边界是落库字段

#### Scenario: 问句无法换成另一条

- **WHEN** 符合其他重试条件，但无法得到一条与原问不同的问句
- **THEN** 同步响应成功返回，落库 `decision` 为 `zero_recall`，`retry_query` 为空
- **AND** 观察边界是 API 响应与落库字段

#### Scenario: 只记录一条重试问句

- **WHEN** 重试已经执行，且重试结果仍没有不低于阈值的文档
- **THEN** 落库 `retry_query` 只有一条字符串，不存在第二次重试问句
- **AND** 观察边界是落库字段

### Requirement: 重试失败保持零召回和原话术

重试后仍然没有不低于阈值的文档时，终态 MUST 仍是 `zero_recall`，`rejected` 为 true，用户看到的答复与同问题未重试时的零召回话术相同。

#### Scenario: 重试后仍然没有文档

- **WHEN** 符合重试条件的一般制度问题重试后仍没有不低于阈值的文档
- **THEN** 同步响应的 `answer` 含「公司知识库里没有找到和这个问题相关的内容」，且不含「重试」；落库 `decision` 为 `zero_recall`，`rejected` 为 true
- **AND** 观察边界是 API 响应与落库字段

### Requirement: 重试成功后按检索作答

重试得到至少一条不低于原阈值的文档时，终态 MUST 是 `rag_qa`，答复依据这些文档生成，不得再使用零召回固定话术。

#### Scenario: 重试找回文档

- **WHEN** 符合重试条件，重试问句得到至少一条不低于原阈值的文档
- **THEN** 同步响应的 `sources` 非空，`answer` 不含「公司知识库里没有找到和这个问题相关的内容」；落库 `decision` 为 `rag_qa`，`rejected` 为 false，`retry_query` 非空
- **AND** 观察边界是 API 响应与落库字段

### Requirement: 同一次问答只留一条轨迹和一个终态

重试 MUST NOT 新增终态名，也不得另写一条问答轨迹。`top1_before_filter` 表示最后一次检索的过滤前最高分；重试前的最高分只放在 `retry_top1_before`。同步与流式写下相同的 `decision` 与重试字段。溯源详情能读到这两个字段，终态节点仍只是零召回或检索作答。

#### Scenario: 失败的重试仍是一行

- **WHEN** 重试已执行且最终没有文档
- **THEN** 该轮只有一条 `qa_trace`，`decision` 为 `zero_recall`，`retry_top1_before` 为重试前最高分，`top1_before_filter` 为最后一次检索的最高分
- **AND** 观察边界是落库字段

#### Scenario: 同步与流式落库一致

- **WHEN** 同一个符合重试条件的问题分别走同步问答和流式问答
- **THEN** 两条落库记录的 `decision`、`retry_query`、`retry_top1_before` 相同
- **AND** 观察边界是落库字段

#### Scenario: 溯源详情不增加终态

- **WHEN** 打开这轮的溯源详情
- **THEN** 详情中含 `retry_query` 与 `retry_top1_before`，终态只有 `zero_recall` 或 `rag_qa` 之一
- **AND** 观察边界是溯源 API 响应与落库 `decision`
