-- 監視対象の後片付け(2026-12-17)
--
-- pr-automation: 2026-12-16にPR自動マージがPC常駐(タスク \PrAutoMerge・5分ポーリング)から
--   GitHub Actions(イベント駆動)へ移行し、常駐を廃止した。vars.FAST_LIVENESS からは
--   同日付けで除外済み(wrangler.jsonc)。expected_bindings の行が残ると日報の申告途絶
--   (26時間判定)に毎日出続けるため、期待値と最終申告を削除する。
--   Actions側の成否は events の pr-merge / pr-automation-halt で証跡に残る。
-- vault-intel: Worker 自体が削除済み(2026-12-10)。HN系は tagtech-automation/hn_trends_morning と
--   tagtech-cron/hn-trends が代替として稼働中。expected_bindings と job_schedule の登録が残り、
--   日報に binding-report-stale の WARN が出続けていたため削除する。
--
-- events の履歴は証跡として残す(削除しない)。
-- 適用は RUNBOOK §8-1-d の手順で人が行う(deploy.yml は D1 マイグレーションを流さない)。
DELETE FROM expected_bindings WHERE agent_id IN ('pr-automation', 'vault-intel');
DELETE FROM binding_reports WHERE agent_id IN ('pr-automation', 'vault-intel');
DELETE FROM job_schedule WHERE job_id = 'vault-intel/hn-morning';
