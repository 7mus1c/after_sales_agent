"""RAG 评测体系（第一版正式基准集：Q001–Q018）。

模块职责：

- ``dataset``：CSV 加载、字段校验与规范化；
- ``metrics``：确定性指标与逐样本判定口径；
- ``generation``：生产答案生成链路适配器（不新建生成器）；
- ``runner``：统一执行入口与 CLI；
- ``report``：JSON / CSV 报告生成。
"""
