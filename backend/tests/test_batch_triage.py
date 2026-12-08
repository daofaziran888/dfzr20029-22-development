"""批次受理视图 — 按原输入行受理、幂等回执、班次交接清单与补办名额测试"""
import pytest
from fastapi.testclient import TestClient

from app.main import app

NORMAL_1 = "新产品发布后市场反响热烈用户好评如潮"
NORMAL_2 = "用户投诉产品质量问题退货率大幅增加"
NORMAL_3 = "行业研究报告分析市场格局和发展趋势"
SHORT = "好"


@pytest.fixture()
def client(tmp_path, monkeypatch):
    """每个用例独立的分类库，避免受理编号互相影响。"""
    monkeypatch.setenv("TRIAGE_DB", str(tmp_path / "triage.sqlite3"))
    return TestClient(app)


def feedback_count(client):
    return client.get("/api/triage/stats").json()["total_predictions"]


def submit_batch(client, key, texts):
    resp = client.post(
        "/api/triage/predict/batch", json={"batch_key": key, "texts": texts}
    )
    assert resp.status_code == 200
    return resp.json()


class TestBatchAcceptance:
    """第二行只有一个字时整批不再 500，按原输入行给出受理结果"""

    def test_short_second_line_no_500(self, client):
        receipt = submit_batch(client, "k1", [NORMAL_1, SHORT])
        assert receipt["status"] == "部分受理"
        assert receipt["accepted"] == 1 and receipt["rejected"] == 1
        first, second = receipt["results"]
        assert first["status"] == "已受理" and first["id"]
        assert first["next_step"]
        assert second["status"] == "未受理"
        assert "两个字符" in second["reason"]
        assert second["resubmittable"] is True and second["next_step"]

    def test_batch_ids_share_single_sequence(self, client):
        """批次处理兼容已有的单件编号：同一张表、同一串编号"""
        single = client.post("/api/triage/predict", json={"text": NORMAL_1}).json()
        receipt = submit_batch(client, "k2", [NORMAL_2, NORMAL_3])
        ids = [line["id"] for line in receipt["results"]]
        assert ids == [single["id"] + 1, single["id"] + 2]
        again = client.post("/api/triage/predict", json={"text": NORMAL_1}).json()
        assert again["id"] == ids[-1] + 1
        assert again["batch_id"] is None  # 单条入口保持独立

    def test_identical_texts_have_independent_records(self, client):
        """两条同文的独立输入各有自己的受理记录"""
        receipt = submit_batch(client, "k3", [NORMAL_1, NORMAL_1])
        first, second = receipt["results"]
        assert first["status"] == second["status"] == "已受理"
        assert first["id"] != second["id"]

    def test_retry_same_key_no_duplicate(self, client):
        """提示失败但第一行已落库时，原请求重试不能产生重复预测"""
        first = submit_batch(client, "k4", [NORMAL_1, SHORT])
        before = feedback_count(client)
        replay = submit_batch(client, "k4", [NORMAL_1, SHORT])
        assert replay["replayed"] is True
        assert replay["batch_id"] == first["batch_id"]
        assert replay["results"][0]["id"] == first["results"][0]["id"]
        assert feedback_count(client) == before

    def test_new_key_same_content_starts_fresh_batch(self, client):
        """新开一个相同批次不能接管前轮回执"""
        first = submit_batch(client, "k5", [NORMAL_1, NORMAL_2])
        second = submit_batch(client, "k6", [NORMAL_1, NORMAL_2])
        assert second["batch_id"] != first["batch_id"]
        assert second["replayed"] is False
        new_ids = {line["id"] for line in second["results"]}
        old_ids = {line["id"] for line in first["results"]}
        assert not (new_ids & old_ids)

    def test_legacy_list_body_still_accepted(self, client):
        resp = client.post("/api/triage/predict/batch", json=[NORMAL_1, SHORT])
        assert resp.status_code == 200
        data = resp.json()
        assert data["accepted"] == 1 and data["rejected"] == 1

    def test_batch_lookup_by_key_and_detail(self, client):
        receipt = submit_batch(client, "k7", [NORMAL_1, SHORT])
        by_key = client.get("/api/triage/batches/by-key/k7")
        assert by_key.status_code == 200
        assert by_key.json()["batch_id"] == receipt["batch_id"]
        detail = client.get(f"/api/triage/batches/{receipt['batch_id']}").json()
        assert [l["line_no"] for l in detail["results"]] == [1, 2]
        assert detail["accepted_predictions"][0]["id"] == receipt["results"][0]["id"]
        assert detail["rejected_lines"][0]["text"] == SHORT
        assert client.get("/api/triage/batches/by-key/不存在").status_code == 404

    def test_recent_list_maps_to_batch(self, client):
        """恢复后的近期清单能对应到完整批次"""
        receipt = submit_batch(client, "k8", [NORMAL_1, NORMAL_2])
        items = client.get("/api/triage/recent").json()["items"]
        rows = [i for i in items if i.get("batch_id") == receipt["batch_id"]]
        assert sorted(r["line_no"] for r in rows) == [1, 2]
        assert {r["id"] for r in rows} == {l["id"] for l in receipt["results"]}


class TestResubmit:
    """补办只发送尚未受理的行"""

    def test_resubmit_only_sends_unaccepted_lines(self, client):
        receipt = submit_batch(client, "r1", [NORMAL_1, SHORT])
        batch_id = receipt["batch_id"]
        accepted_id = receipt["results"][0]["id"]
        before = feedback_count(client)
        resp = client.post(
            f"/api/triage/batches/{batch_id}/resubmit",
            json={"lines": [
                {"line_no": 1, "text": NORMAL_1},
                {"line_no": 2, "text": "好的售后服务值得表扬"},
            ]},
        )
        assert resp.status_code == 200
        results = {r["line_no"]: r for r in resp.json()["resubmit_results"]}
        # 第一行没有第二次预测写入
        assert results[1]["id"] == accepted_id
        assert results[1]["note"] == "已受理原文不再发送"
        assert results[2]["status"] == "已受理" and results[2]["id"] != accepted_id
        assert feedback_count(client) == before + 1
        detail = client.get(f"/api/triage/batches/{batch_id}").json()
        assert detail["status"] == "已受理"
        assert detail["results"][0]["id"] == accepted_id

    def test_resubmit_replay_is_idempotent(self, client):
        """派单后失去连接：重试同一补办只返回原回执"""
        receipt = submit_batch(client, "r2", [NORMAL_1, SHORT])
        batch_id = receipt["batch_id"]
        payload = {"lines": [{"line_no": 2, "text": "好的售后服务值得表扬"}]}
        first = client.post(f"/api/triage/batches/{batch_id}/resubmit", json=payload)
        adopted = first.json()["resubmit_results"][0]["id"]
        before = feedback_count(client)
        again = client.post(f"/api/triage/batches/{batch_id}/resubmit", json=payload)
        line = again.json()["resubmit_results"][0]
        assert line["id"] == adopted and line["note"] == "已受理原文不再发送"
        assert feedback_count(client) == before

    def test_resubmit_still_short_line_stays_pending(self, client):
        receipt = submit_batch(client, "r3", [NORMAL_1, SHORT])
        batch_id = receipt["batch_id"]
        resp = client.post(
            f"/api/triage/batches/{batch_id}/resubmit",
            json={"lines": [{"line_no": 2, "text": "短"}]},
        )
        line = resp.json()["resubmit_results"][0]
        assert line["status"] == "未受理" and line["resubmittable"] is True
        # 未受理不消耗补办名额
        assert resp.json()["makeup"]["remaining"] == 1

    def test_resubmit_unknown_batch_404(self, client):
        resp = client.post(
            "/api/triage/batches/9999/resubmit",
            json={"lines": [{"line_no": 1, "text": NORMAL_1}]},
        )
        assert resp.status_code == 404


class TestHandover:
    """每行受理结果同步到班次交接清单"""

    def test_handover_records_each_line(self, client):
        receipt = submit_batch(client, "h1", [NORMAL_1, SHORT])
        batch_id = receipt["batch_id"]
        items = client.get(f"/api/triage/handover?batch_id={batch_id}").json()["items"]
        by_line = {i["line_no"]: i for i in items}
        assert by_line[1]["result"] == "已受理"
        assert by_line[1]["feedback_id"] == receipt["results"][0]["id"]
        assert by_line[1]["resubmittable"] is False
        # 整批成功标志不足以说明哪份材料还可重复提交 → 逐行标注
        assert by_line[2]["result"] == "未受理"
        assert by_line[2]["resubmittable"] is True
        assert by_line[2]["next_step"]

    def test_handover_tracks_resubmit_outcome(self, client):
        receipt = submit_batch(client, "h2", [NORMAL_1, SHORT])
        batch_id = receipt["batch_id"]
        client.post(
            f"/api/triage/batches/{batch_id}/resubmit",
            json={"lines": [{"line_no": 2, "text": "好的售后服务值得表扬"}]},
        )
        items = client.get(f"/api/triage/handover?batch_id={batch_id}").json()["items"]
        line2 = [i for i in items if i["line_no"] == 2]
        assert [i["result"] for i in line2] == ["已受理", "未受理"]
        assert line2[0]["resubmittable"] is False


class TestMakeupSlot:
    """本次交班只剩一个补办名额：补依据与交修正文不能都占"""

    def _batch_with_pending_pair(self, client, key):
        receipt = submit_batch(client, key, [NORMAL_1, SHORT])
        return receipt["batch_id"], receipt["results"][0]["id"]

    def test_review_then_resubmit_defers(self, client):
        batch_id, jia = self._batch_with_pending_pair(client, "m1")
        # 先补全甲的依据 → 占用名额
        resp = client.post(f"/api/triage/{jia}/review", json={"label": "正面"})
        assert resp.status_code == 200
        # 再交乙的修正文 → 转入下一轮
        resp = client.post(
            f"/api/triage/batches/{batch_id}/resubmit",
            json={"lines": [{"line_no": 2, "text": "好的售后服务值得表扬"}]},
        )
        line = resp.json()["resubmit_results"][0]
        assert line["status"] == "转入下一轮"
        assert line["owner"] == "下一班值班员"
        makeup = resp.json()["makeup"]
        assert makeup["adopted_feedback_id"] == jia
        assert makeup["deferred"][0]["line_no"] == 2
        # 交接清单能查到另一笔下一轮的责任人
        items = client.get(f"/api/triage/handover?batch_id={batch_id}").json()["items"]
        deferred = [i for i in items if i["result"] == "转入下一轮"]
        assert deferred[0]["owner"] == "下一班值班员"

    def test_resubmit_then_review_defers(self, client):
        batch_id, jia = self._batch_with_pending_pair(client, "m2")
        client.post(
            f"/api/triage/batches/{batch_id}/resubmit",
            json={"lines": [{"line_no": 2, "text": "好的售后服务值得表扬"}]},
        )
        resp = client.post(f"/api/triage/{jia}/review", json={"label": "正面"})
        assert resp.status_code == 409
        body = resp.json()
        assert body["deferred"] is True
        assert body["owner"] == "下一班值班员"
        # 实际采纳的反馈号就是占用名额的那一笔
        detail = client.get(f"/api/triage/batches/{batch_id}").json()
        assert detail["makeup"]["adopted_feedback_id"] == body["adopted_feedback_id"]
        assert detail["makeup"]["deferred"][0]["feedback_id"] == jia

    def test_winner_retry_stays_adopted(self, client):
        """派单后失去连接：重试占额动作仍返回实际采纳的反馈号"""
        batch_id, jia = self._batch_with_pending_pair(client, "m3")
        first = client.post(f"/api/triage/{jia}/review", json={"label": "正面"})
        assert first.status_code == 200
        retry = client.post(f"/api/triage/{jia}/review", json={"label": "正面"})
        assert retry.status_code == 200 and retry.json()["id"] == jia
        detail = client.get(f"/api/triage/batches/{batch_id}").json()
        assert detail["makeup"]["adopted_feedback_id"] == jia

    def test_loser_retry_not_duplicated_in_handover(self, client):
        batch_id, jia = self._batch_with_pending_pair(client, "m4")
        client.post(f"/api/triage/{jia}/review", json={"label": "正面"})
        payload = {"lines": [{"line_no": 2, "text": "好的售后服务值得表扬"}]}
        client.post(f"/api/triage/batches/{batch_id}/resubmit", json=payload)
        client.post(f"/api/triage/batches/{batch_id}/resubmit", json=payload)
        items = client.get(f"/api/triage/handover?batch_id={batch_id}").json()["items"]
        deferred = [i for i in items if i["result"] == "转入下一轮"]
        assert len(deferred) == 1

    def test_single_prediction_review_not_limited(self, client):
        """旧工作台的单条预测不受批次名额约束"""
        single = client.post("/api/triage/predict", json={"text": NORMAL_1}).json()
        batch_id, jia = self._batch_with_pending_pair(client, "m5")
        client.post(f"/api/triage/{jia}/review", json={"label": "正面"})  # 占额
        resp = client.post(f"/api/triage/{single['id']}/review", json={"label": "负面"})
        assert resp.status_code == 200
