# 搜索策略与等预算对照

## 从工程历史规划下一批

在桌面源码版的设计研究面板载入工程配置，或从命令行调用同一规划器。公开版使用以下入口。桌面源码树把命令开头的 `aster design-study` 换成 `python -m antopt.design_study`。

```powershell
aster design-study --profile profile.json --campaign CAMPAIGN --budget-seconds 3600 --count 4
```

没有可行前沿时，`feasibility_progress` 按项目中每条约束的单位给出实测缺口，并用各约束的 `violation_scale` 计算总违反量。修复候选从证据完整、总违反量较小的设计附近产生。规划器还从合法参数空间中挑选远离已测几何的点。缺少指标和求解失败分别记录。方向图、频率和阈值来自工程配置。

预算、可用几何槽和合法点允许时，推荐批次兼顾修复和探索。点开设计研究详情可查看行动来源及锚点。桌面“运行状态”中，阶梯线表示累计可行超体积，柱表示该次新增量；失败、违约和缺少指标的已结束尝试均占一个位置。在并行计算中优先按结果返回时间排序，旧记录使用回退时间或归档顺序。旧版快照重绘单次新增量时，对相邻的 `cumulative` 值作差，首项以前一值 0 计算。旧文件的 `generation` 字段含义随版本变化。项目之间比较曲线需统一目标、约束、归一化尺度和参考点。

## 用已完成的行动校准下一次规划

普通工程预览会读取已有的 `CAMPAIGN/study_actions.sqlite`。指定 `--action-ledger CAMPAIGN/study_actions.sqlite` 可保存本次建议的行动 ID、收益预估和预计耗时，并将后续兼容的结果与当时的建议对照。新几何以可行超体积新增量计分，补频点、补角度、公差或交互试验按指定证据是否取得计分。一次测量即使发现设计不合格，也可以补全证据。同类积累三条可归属结果后，规划器报告平均观测收益并调整单位预计耗时的优先级。

通过 `--history runs.json` 导入时，每项已完成实测需绑定 `study_action_id`、`action_kind`、原参数和兼容配方。独立的补频或补角运行还应携带原锚点 `action_parent_run_id`、该次补测的 `action_seconds` 和指定频率的原始证据。未知收益在 JSON 中为 `null`。

## 等预算比较两种搜索策略

```powershell
aster compare-strategies --demo --seconds 18 --reserve-seconds 4 --seed 17 --output comparison.json
aster compare-strategies --report comparison.json
```

桌面源码树使用 `python -m antopt.strategy_comparison`。解析示例使用模型耗时。实际研究可通过 `run_paired_comparison(case, evaluate, seconds=..., reserve_seconds=..., source="MEASURED", contract_id=...)` 绑定已有受管求解执行器。回调应按剩余时限运行，返回实际计费秒数、结果记录，以及独立完整验收的结论。已完成实测应附运行 ID。

两个分组共用并等额计入同一份 LHS 初筛。随后一组执行 NSGA-II，另一组通过多目标代理后端选点。两组预留同样的完整验证预算。比较报告给出首个完整验收通过的耗时、相同时间点的可行超体积和已验证超体积，并保留失败和超时开销。分析多个种子时，对每对相同种子的结果进行比较。
