"""Agent 业务评估包（8.20）。

模块职责：

- ``dataset``：版本化 Agent 业务数据集（合成数据）的加载、校验与指纹；
- ``metrics``：意图、工具选择、工具参数、任务完成、审批/接管、成本与延迟指标；
- ``executor``：mock 脚本与真实生产链路（Run + Worker）两种执行方式；
- ``prompts``：Prompt 版本与候选 Prompt（只用于对比，不改生产 Prompt）；
- ``safety``：出款写保护与「合成环境 + 审批开启」前置校验；
- ``report``：JSON / CSV 报告；
- ``experiments``：Prompt、模型、检索策略三类对比实验；
- ``langsmith_adapter``：LangSmith Dataset / Experiment 适配（默认关闭）；
- ``runner``：统一执行入口与 CLI。

设计边界：所有样本都是合成数据；真实模式不会产生真实出款，高风险工具
只停在待审批状态；LangSmith 云端不可用时本地评估完整可用。
"""
