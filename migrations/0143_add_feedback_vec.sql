-- Migration 0143: 躓きの教訓を意味の近さで引く索引と、作業を開いた応答に添えた回数を足す
--
-- depends: 0079_add_feedback_entries 0121_add_mechanism_status
--
-- 背景:
--   教訓は手元のhookが場面に当てて届ける。hookの無い接続の窓には場面が分からず、1件も届かない。
--   そこで作業を開いた応答に、その作業に意味の近い教訓を添える。
--
-- 変更内容（既存の行は変えない）:
--   1. feedback_vec: feedback_entries と rowid で対応するベクトルの表（ask_vec と同じ形）。
--      既にある教訓の分は、サーバーが埋め込みサーバーに繋がったときのバックフィルが埋める。
--      仮想テーブルは外部キーを持てないので、教訓を論理削除したときはサービス層が行を消す
--   2. feedback_entries.attached_count / last_attached_at: 作業を開いた応答に添えた回数と最後の時刻。
--      添えた後の結末は見られないので、hookの配達（delivered_count）には混ぜない

CREATE VIRTUAL TABLE feedback_vec USING vec0(
  embedding float[384] distance_metric=cosine
);

ALTER TABLE feedback_entries ADD COLUMN attached_count INTEGER NOT NULL DEFAULT 0;
ALTER TABLE feedback_entries ADD COLUMN last_attached_at TIMESTAMP;
