-- pr-automation(PC常駐のPR自動マージ・タスク \PrAutoMerge が5分ごとに実行)を死活監視の対象に加える
-- (2026-12-10)。Worker ではないのでバインディングは持たない(0017/0018 と同じ形)。
-- 実行のたびに POST /heartbeat を送るが、expected_bindings に行が無いと unknown_agent(404)で弾かれ、
-- 申告が binding_reports に残らないため、止まっても誰も気づけなかった。vars.FAST_LIVENESS の
-- pr-automation:15 で、15分届かなければ #alerts に知らせる。
INSERT INTO expected_bindings (agent_id, bindings, note) VALUES
  ('pr-automation', '[]', 'PC常駐のPR自動マージ(pr-automation)。バインディング無し。5分毎ハートビートの途絶のみ監視する');
