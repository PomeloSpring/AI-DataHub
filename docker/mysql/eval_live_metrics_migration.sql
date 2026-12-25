-- ============================================================================
-- 评测真机度量落库 (eval_live_metrics_migration.sql)
-- ----------------------------------------------------------------------------
-- 目标库: 由命令行/连接指定 (不在脚本内硬编码 USE)，对运行中的 MySQL 执行一次。
-- 内容:
--   1) adh_eval_runs 增加 live_metrics JSON 列：`runner --live` 真机回合度量随运行落库
-- 幂等: DDL 经 information_schema 守卫，可重复执行。
--
-- 为什么需要这一列（不是"顺手加个字段"）：
-- 阶段门 C 的出门判据是「同一 eval 集：技能正文实际装载率 ≥ 现状」、阶段门 D 是
-- 「活链路一次委派成功 / 审计能区分主/子 / 回合耗时增幅有实测数字」。这些数字只能由
-- `python -m backend.eval.runner --suite agent --live` 的真机回合产生，此前**只打印到
-- stdout**：跑完即失，第二个人（包括下一次的我）都无法复核「C/D 达标」这句话，
-- 而阶段门 F 的判据正是「C/D 达标」—— 门禁结论没有凭据基础，等于门禁没在。
-- 度量必须与运行记录同批落库，才能做版本对比与被发布前检查读取。
--
-- 取值口径：NULL = 本次没跑真机档（确定性档），区别于 '{}'（跑了真机档但零回合）；
-- 因此"没跑"与"跑了没数据"在历史里可分辨，不会被读成同一个意思。
-- ============================================================================

SET @ddl = IF(
  (SELECT COUNT(*) FROM information_schema.COLUMNS
    WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'adh_eval_runs'
      AND COLUMN_NAME = 'live_metrics') = 0,
  'ALTER TABLE adh_eval_runs ADD COLUMN live_metrics JSON NULL COMMENT ''真机回合度量 {body_load_rate,native_loaded_turns,self_initiated_skill_turns,delegated_turns,avg_delegation_ms,avg_turn_elapsed_ms...}（NULL=本次未跑 --live）''',
  'DO 0');
PREPARE stmt FROM @ddl; EXECUTE stmt; DEALLOCATE PREPARE stmt;
