# Tasks：记录层改造

前置：spec.md 已批准；备份已存在并已记录 sha256。

- [ ] T1 预测侧缺失值：`engine/hhad_pipeline.py` 未开盘分支 `hhad_odds_val` 写 `None`（两处），加注释。
- [ ] T2 主链路保护：`presentation/result_builder.py` HHAD Kelly 增加 `hhad_odds_val > 0` 判断，缺失返回零值结构（与 odds=0 等价）。
- [ ] T3 展示兜底：`v215_e2e.py` 摘要行 HHAD 赔率缺失显示“以盘口为准”；`gen_report_v2.py` `if odds and odds > 0`。
- [ ] T4 取数来源字段：`v215_e2e.py` meta 与 `v215_update.py` 缓存 meta 增加 `primary_source` / `primary_source_available` / `degraded`。
- [ ] T5 验证库结构：`v215_verify.py` init_db 增加 run_id/engine_version/verified_at 三列 + 两张 archive 表 + 索引。
- [ ] T6 追加式入库：`save_to_db` 生成 run_id、先归档旧 run、写入三列；赔率 `<=0` 统一写 NULL；逐场补 `brier_score` 并注释公式（RPS 补注释）。
- [ ] T7 报告兼容：`gen_verify_analysis_html.py` 仅补注释说明“主表=最新 run，archive 供追溯”，代码不改。
- [ ] T8 离线验证：临时工作区复制库 → init_db → 两次 save_to_db → 校验不丢行/新列非空/brier 对齐/archive 追加 → 生成 HTML 报告 → `compileall` exit 0。
- [ ] T9 输出报告：改动文件清单 + diff 关键片段 + 新表结构 + 离线校验结果 + 未做/未确认项。
