"""TF-IDF 情感分类器：正面/负面/中性 + 低置信度转人工复核 + 反馈重训练。

批次送审按原输入行受理：每一行独立落库或退回，受理结果逐行同步到班次交接清单；
批次号与单件编号共用同一序列，原请求重试只返回回执，不产生重复预测。
"""

from collections import Counter
from contextlib import closing
from datetime import datetime
from math import log, sqrt
import os
from pathlib import Path
import re
import sqlite3
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

router = APIRouter(prefix="/api/triage", tags=["情感分类"])

# 情感分类样本库：涵盖不同行业的真实舆情表述
SAMPLES = {
    "正面": [
        "新产品发布后市场反响热烈，用户好评如潮",
        "公司财报显示同比增长，利润大幅提升",
        "客服响应速度获得消费者一致认可",
        "品牌形象持续提升，美誉度达到历史新高",
        "公益捐赠活动获得社会各界广泛赞誉",
        "技术创新成果荣获行业大奖，引领发展",
        "员工满意度调查结果优异，团队士气高涨",
        "合作伙伴点赞产品质量和服务水平",
        "产品质量通过国际权威认证，出口额增长",
        "粉丝社群活跃度持续攀升，口碑传播效应明显",
    ],
    "负面": [
        "用户投诉产品质量问题，退货率大幅增加",
        "数据泄露事件引发公众担忧和信任危机",
        "客服投诉激增处理缓慢用户强烈不满",
        "产品缺陷导致安全事故公司紧急召回",
        "高管不当言论引发网络声讨和抵制",
        "虚假宣传被监管部门调查处罚",
        "薪资拖欠引发员工集体维权行动",
        "环保违规被曝光企业形象严重受损",
        "供应链断裂导致交付延迟客户大规模流失",
        "涉及不正当竞争被同行起诉索赔",
    ],
    "中性": [
        "公司发布新产品技术白皮书供行业参考",
        "行业研究报告分析市场格局和发展趋势",
        "企业参加行业展会展示最新解决方案",
        "政策解读分析相关法规对企业的影响",
        "季度市场调研报告发布行业景气指数",
        "技术标准更新企业需调整合规策略",
        "行业论坛讨论数字化转型的实践案例",
        "宏观经济数据公布市场观望情绪浓厚",
        "企业发布可持续发展报告和ESG评级",
        "行业协会换届选举产生新一届理事会",
    ],
}

# 文本受理规则：与单条预测入口保持一致
TEXT_MIN = 2
TEXT_MAX = 1500
BATCH_MAX_LINES = 100
# 补办名额被占用后，转入下一轮的默认责任人
NEXT_ROUND_OWNER = "下一班值班员"


class SentimentInput(BaseModel):
    text: str = Field(min_length=2, max_length=1500, pattern=r"\S")


class SentimentReview(BaseModel):
    label: str
    confidence_correction: float | None = None


class BatchPayload(BaseModel):
    """批次送审：batch_key 是客户端幂等键，重试同一请求只返回原回执。"""

    batch_key: str | None = Field(default=None, max_length=80)
    texts: list[str] = Field(min_length=1, max_length=BATCH_MAX_LINES)


class ResubmitLine(BaseModel):
    line_no: int = Field(ge=1)
    text: str = Field(max_length=TEXT_MAX * 2)


class ResubmitPayload(BaseModel):
    lines: list[ResubmitLine] = Field(min_length=1, max_length=BATCH_MAX_LINES)


def connect():
    path = Path(os.environ.get("TRIAGE_DB", "runtime/triage.sqlite3"))
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=10)
    db.row_factory = sqlite3.Row
    ensure_schema(db)
    return db


def ensure_schema(db):
    """建表并为旧库补齐批次列；批次行与单件共用 feedback 主键序列。"""
    db.execute(
        "CREATE TABLE IF NOT EXISTS feedback ("
        "id INTEGER PRIMARY KEY, "
        "text TEXT NOT NULL, "
        "suggested TEXT, "
        "score REAL, "
        "example TEXT, "
        "reviewed TEXT, "
        "confidence_correction REAL, "
        "batch_id INTEGER, "
        "line_no INTEGER)"
    )
    columns = {row["name"] for row in db.execute("PRAGMA table_info(feedback)")}
    if "batch_id" not in columns:
        db.execute("ALTER TABLE feedback ADD COLUMN batch_id INTEGER")
    if "line_no" not in columns:
        db.execute("ALTER TABLE feedback ADD COLUMN line_no INTEGER")
    db.execute(
        "CREATE TABLE IF NOT EXISTS batches ("
        "id INTEGER PRIMARY KEY, "
        "batch_key TEXT NOT NULL UNIQUE, "
        "created_at TEXT NOT NULL, "
        "total INTEGER NOT NULL DEFAULT 0, "
        "status TEXT NOT NULL DEFAULT '待补正', "
        "makeup_used INTEGER NOT NULL DEFAULT 0, "
        "makeup_action TEXT, "
        "makeup_feedback_id INTEGER)"
    )
    db.execute(
        "CREATE TABLE IF NOT EXISTS batch_lines ("
        "id INTEGER PRIMARY KEY, "
        "batch_id INTEGER NOT NULL, "
        "line_no INTEGER NOT NULL, "
        "text TEXT NOT NULL, "
        "status TEXT NOT NULL, "
        "feedback_id INTEGER, "
        "reason TEXT, "
        "next_step TEXT, "
        "deferred INTEGER NOT NULL DEFAULT 0, "
        "owner TEXT, "
        "updated_at TEXT NOT NULL, "
        "UNIQUE(batch_id, line_no))"
    )
    db.execute(
        "CREATE TABLE IF NOT EXISTS handover ("
        "id INTEGER PRIMARY KEY, "
        "batch_id INTEGER NOT NULL, "
        "line_no INTEGER NOT NULL, "
        "feedback_id INTEGER, "
        "text TEXT NOT NULL, "
        "result TEXT NOT NULL, "
        "next_step TEXT, "
        "resubmittable INTEGER NOT NULL DEFAULT 0, "
        "owner TEXT, "
        "created_at TEXT NOT NULL)"
    )


def now_text():
    return datetime.now().isoformat(timespec="seconds")


def tokens(text):
    chunks = re.findall(r"[\u3400-\u9fff]+|[a-z0-9]+", text.lower())
    return Counter(
        token
        for chunk in chunks
        for token in (
            [chunk]
            if chunk.isascii() or len(chunk) == 1
            else [chunk[i : i + 2] for i in range(len(chunk) - 1)]
        )
    )


def classify(text, examples):
    documents = [tokens(sample) for _, sample in examples]
    frequency = Counter(term for doc in documents for term in doc)

    def vector(counts):
        return {
            t: (1 + log(n)) * (1 + log((1 + len(documents)) / (1 + frequency[t])))
            for t, n in counts.items()
        }

    query = vector(tokens(text))
    query_norm = sqrt(sum(v * v for v in query.values()))
    scores = {}
    for (label, sample), doc in zip(examples, documents):
        vec = vector(doc)
        denom = query_norm * sqrt(sum(v * v for v in vec.values()))
        sim = sum(v * vec.get(t, 0) for t, v in query.items()) / denom if denom else 0
        if label not in scores or sim > scores[label][0]:
            scores[label] = (sim, sample)
    ranked = sorted(scores, key=lambda label: scores[label][0], reverse=True)
    best = ranked[0]
    score, sample = scores[best]
    runner_up = scores[ranked[1]][0] if len(ranked) > 1 else 0.0
    # 情感分类阈值：正面/负面区分度要求更高
    certain = score >= 0.15 and score - runner_up >= 0.04
    return (best if certain else None, round(score, 4), sample if score else None)


def detect_keywords(text, keyword_list):
    """关键词命中检测和加权评分"""
    hits = []
    total_weight = 0.0
    for kw in keyword_list:
        if kw.get("关键词", "") and kw["关键词"] in text:
            try:
                weight = float(kw.get("权重", 1))
            except (ValueError, TypeError):
                weight = 1.0
            hits.append({"keyword": kw["关键词"], "weight": weight, "category": kw.get("所属类别", "")})
            total_weight += weight
    return {"hits": hits, "total_weight": total_weight, "hit_count": len(hits)}


def check_alert_rules(sentiment, score, keyword_hits):
    """预警规则引擎：根据情感和关键词命中判定预警等级"""
    level = "无"
    reasons = []
    # 负面情感+高置信度 → 高级别预警
    if sentiment == "负面" and score >= 0.3:
        level = "高"
        reasons.append("负面情感高置信度")
    # 关键词命中权重高
    if keyword_hits.get("total_weight", 0) >= 2.0:
        if level == "无":
            level = "中"
        elif level == "中":
            level = "高"
        reasons.append(f"关键词命中权重{keyword_hits['total_weight']:.1f}")
    # 低置信度
    if score < 0.15:
        if level == "无":
            level = "低"
        reasons.append("低置信度需人工研判")
    return {"level": level, "reasons": reasons, "need_review": score < 0.15}


# ---------------------------------------------------------------------------
# 受理骨架：单件与批次共用同一份语料、同一张 feedback 表、同一串编号。
# ---------------------------------------------------------------------------


def training_examples(db):
    base = [(k, s) for k, samples in SAMPLES.items() for s in samples]
    corpus = {sample: label for label, sample in base}
    for row in db.execute(
        "SELECT text,reviewed FROM feedback WHERE reviewed IS NOT NULL ORDER BY id"
    ):
        corpus[row["text"]] = row["reviewed"]
    return [(k, s) for s, k in corpus.items()]


def validate_line(text):
    """返回 None 表示可受理，否则返回未受理原因。"""
    if not text:
        return "文本为空，未受理"
    if len(text) < TEXT_MIN:
        return f"请至少输入两个字符（当前 {len(text)} 个）"
    if len(text) > TEXT_MAX:
        return f"文本超出 {TEXT_MAX} 字上限"
    return None


def insert_prediction(db, text, batch_id=None, line_no=None):
    """写入一条预测并返回单件编号；批次行与单条入口共用此序列。"""
    sentiment, score, source = classify(text, training_examples(db))
    cursor = db.execute(
        "INSERT INTO feedback(text,suggested,score,example,batch_id,line_no)"
        " VALUES(?,?,?,?,?,?)",
        (text, sentiment, score, source, batch_id, line_no),
    )
    return dict(
        id=cursor.lastrowid,
        text=text,
        suggested=sentiment,
        score=score,
        example=source,
        reviewed=None,
        confidence_correction=None,
        batch_id=batch_id,
        line_no=line_no,
    )


def record_handover(db, batch_id, line_no, feedback_id, text, result, next_step,
                    resubmittable, owner=None, created_at=None):
    """每行受理结果同步到班次交接清单；可否重复提交逐行标注。"""
    cursor = db.execute(
        "INSERT INTO handover(batch_id,line_no,feedback_id,text,result,next_step,"
        "resubmittable,owner,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
        (batch_id, line_no, feedback_id, text, result, next_step,
         int(resubmittable), owner, created_at or now_text()),
    )
    return cursor.lastrowid


def defer_once(db, batch_id, line_no, feedback_id, text, next_step, owner):
    """同一笔只登记一次转入下一轮，重试不会在交接清单里堆重复行。"""
    existing = db.execute(
        "SELECT id FROM handover WHERE batch_id=? AND line_no=? AND result='转入下一轮'",
        (batch_id, line_no),
    ).fetchone()
    if existing:
        return existing["id"]
    return record_handover(
        db, batch_id, line_no, feedback_id, text, "转入下一轮",
        next_step, resubmittable=True, owner=owner,
    )


def refresh_batch_status(db, batch_id):
    rows = db.execute(
        "SELECT status, COUNT(*) AS cnt FROM batch_lines WHERE batch_id=? GROUP BY status",
        (batch_id,),
    ).fetchall()
    counts = {row["status"]: row["cnt"] for row in rows}
    accepted = counts.get("已受理", 0)
    total = sum(counts.values())
    if accepted == total:
        status = "已受理"
    elif accepted:
        status = "部分受理"
    else:
        status = "待补正"
    db.execute(
        "UPDATE batches SET total=?, status=? WHERE id=?", (total, status, batch_id)
    )
    return status


def makeup_state(db, batch):
    """补办名额：剩余情况、实际采纳的反馈号、转入下一轮的责任人。"""
    deferred = [
        dict(
            line_no=row["line_no"],
            feedback_id=row["feedback_id"],
            owner=row["owner"],
            next_step=row["next_step"],
        )
        for row in db.execute(
            "SELECT line_no,feedback_id,owner,next_step FROM handover"
            " WHERE batch_id=? AND result='转入下一轮' ORDER BY id",
            (batch["id"],),
        )
    ]
    return dict(
        remaining=0 if batch["makeup_used"] else 1,
        used_by=batch["makeup_action"],
        adopted_feedback_id=batch["makeup_feedback_id"],
        deferred=deferred,
    )


def line_receipt(db, line):
    receipt = dict(
        line_no=line["line_no"],
        text=line["text"],
        status=line["status"],
        id=line["feedback_id"],
        reason=line["reason"],
        next_step=line["next_step"],
        resubmittable=line["status"] != "已受理",
        deferred=bool(line["deferred"]),
        owner=line["owner"],
    )
    if line["feedback_id"] is not None:
        prediction = db.execute(
            "SELECT suggested,score,reviewed FROM feedback WHERE id=?",
            (line["feedback_id"],),
        ).fetchone()
        if prediction:
            receipt.update(
                suggested=prediction["suggested"],
                score=prediction["score"],
                reviewed=prediction["reviewed"],
            )
    return receipt


def batch_receipt(db, batch, replayed):
    lines = [
        line_receipt(db, row)
        for row in db.execute(
            "SELECT * FROM batch_lines WHERE batch_id=? ORDER BY line_no",
            (batch["id"],),
        )
    ]
    accepted = [line for line in lines if line["status"] == "已受理"]
    rejected = [line for line in lines if line["status"] != "已受理"]
    return dict(
        batch_id=batch["id"],
        batch_key=batch["batch_key"],
        created_at=batch["created_at"],
        status=batch["status"],
        total=len(lines),
        accepted=len(accepted),
        rejected=len(rejected),
        ok=not rejected,
        replayed=replayed,
        results=lines,
        accepted_predictions=accepted,
        rejected_lines=rejected,
        makeup=makeup_state(db, batch),
    )


def fetch_batch(db, batch_id):
    return db.execute("SELECT * FROM batches WHERE id=?", (batch_id,)).fetchone()


def take_makeup(db, batch_id, action, feedback_id=None):
    """原子占用本批唯一的补办名额；并发下只有一笔补评能占到。"""
    cursor = db.execute(
        "UPDATE batches SET makeup_used=1, makeup_action=?, makeup_feedback_id=?"
        " WHERE id=? AND makeup_used=0",
        (action, feedback_id, batch_id),
    )
    return cursor.rowcount == 1


@router.post("/predict")
def predict(item: SentimentInput):
    """单条预测入口：保持独立，不占用任何批次回执。"""
    text = item.text.strip()
    if len(text) < 2:
        raise HTTPException(422, "请至少输入两个字符")
    with closing(connect()) as db, db:
        return insert_prediction(db, text)


@router.post("/predict/batch")
def predict_batch(payload: BatchPayload | list[str]):
    """批量送审：按原输入行逐行受理。

    每一行独立判定：可受理的行立即落库并占用一个单件编号，未受理的行
    记录原因与下一步，整批不再因为个别短文本返回 500。携带相同
    batch_key 的原请求重试只返回首次回执，不产生重复预测；不带
    batch_key 或换用新键都视为新批次，不会接管前轮回执。
    """
    if isinstance(payload, list):
        texts, batch_key = payload, None
        if not texts:
            raise HTTPException(422, "批次至少包含一行文本")
        if len(texts) > BATCH_MAX_LINES:
            raise HTTPException(422, f"单批最多 {BATCH_MAX_LINES} 行")
    else:
        texts, batch_key = payload.texts, payload.batch_key
    with closing(connect()) as db, db:
        if batch_key:
            existing = db.execute(
                "SELECT * FROM batches WHERE batch_key=?", (batch_key,)
            ).fetchone()
            if existing:
                return batch_receipt(db, existing, replayed=True)
        key = batch_key or f"auto-{uuid4().hex[:12]}"
        created = now_text()
        cursor = db.execute(
            "INSERT INTO batches(batch_key,created_at,total,status) VALUES(?,?,?,?)",
            (key, created, len(texts), "待补正"),
        )
        batch_id = cursor.lastrowid
        for line_no, raw in enumerate(texts, start=1):
            text = (raw or "").strip()
            reason = validate_line(text)
            if reason is None:
                prediction = insert_prediction(db, text, batch_id, line_no)
                status = "已受理"
                feedback_id = prediction["id"]
                next_step = f"已保存为预测 #{feedback_id}，可在训练岗补全依据"
                line_reason = None
            else:
                status = "未受理"
                feedback_id = None
                next_step = "修正本行后在原批次重新提交，仅补发本行"
                line_reason = reason
            db.execute(
                "INSERT INTO batch_lines(batch_id,line_no,text,status,feedback_id,"
                "reason,next_step,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                (batch_id, line_no, text, status, feedback_id, line_reason,
                 next_step, created),
            )
            record_handover(
                db, batch_id, line_no, feedback_id, text, status, next_step,
                resubmittable=feedback_id is None, created_at=created,
            )
        refresh_batch_status(db, batch_id)
        return batch_receipt(db, fetch_batch(db, batch_id), replayed=False)


@router.get("/batches")
def list_batches():
    """批次受理视图：最近的送审批次及各行受理进度。"""
    with closing(connect()) as db:
        items = []
        for batch in db.execute("SELECT * FROM batches ORDER BY id DESC LIMIT 50"):
            counts = {
                row["status"]: row["cnt"]
                for row in db.execute(
                    "SELECT status, COUNT(*) AS cnt FROM batch_lines"
                    " WHERE batch_id=? GROUP BY status",
                    (batch["id"],),
                )
            }
            items.append(
                dict(
                    batch_id=batch["id"],
                    batch_key=batch["batch_key"],
                    created_at=batch["created_at"],
                    status=batch["status"],
                    total=sum(counts.values()),
                    accepted=counts.get("已受理", 0),
                    rejected=sum(counts.values()) - counts.get("已受理", 0),
                    makeup=makeup_state(db, batch),
                )
            )
        return {"items": items, "total": len(items)}


@router.get("/batches/by-key/{batch_key}")
def batch_by_key(batch_key: str):
    """按客户端批次键找回回执：受理通知迟到或丢失时据此恢复。"""
    with closing(connect()) as db:
        batch = db.execute(
            "SELECT * FROM batches WHERE batch_key=?", (batch_key,)
        ).fetchone()
        if not batch:
            raise HTTPException(404, "批次回执不存在")
        return batch_receipt(db, batch, replayed=True)


@router.get("/batches/{batch_id}")
def batch_detail(batch_id: int):
    """批次受理详情：已保存的预测、未受理的短文本、各自下一步。"""
    with closing(connect()) as db:
        batch = fetch_batch(db, batch_id)
        if not batch:
            raise HTTPException(404, "批次不存在或已归档")
        return batch_receipt(db, batch, replayed=True)


@router.post("/batches/{batch_id}/resubmit")
def resubmit_batch(batch_id: int, payload: ResubmitPayload):
    """补办：只发送尚未受理的行。

    已受理的行直接返回原预测编号，原文不再发送、不产生第二次预测写入；
    未受理行的补正属于补评，占用本批唯一的补办名额，名额已用时转入
    下一轮并登记责任人。
    """
    with closing(connect()) as db, db:
        batch = fetch_batch(db, batch_id)
        if not batch:
            raise HTTPException(404, "批次不存在或已归档")
        results = []
        for item in payload.lines:
            line = db.execute(
                "SELECT * FROM batch_lines WHERE batch_id=? AND line_no=?",
                (batch_id, item.line_no),
            ).fetchone()
            if not line:
                results.append(
                    dict(line_no=item.line_no, status="行不存在",
                         next_step="按原输入行号提交修正", resubmittable=False)
                )
                continue
            if line["status"] == "已受理":
                # 已受理原文始终不再发送：返回原编号，不产生第二次写入。
                results.append(
                    dict(
                        line_no=line["line_no"],
                        text=line["text"],
                        status="已受理",
                        id=line["feedback_id"],
                        note="已受理原文不再发送",
                        next_step="该行已受理，无需重复提交",
                        resubmittable=False,
                    )
                )
                continue
            text = item.text.strip()
            reason = validate_line(text)
            if reason is not None:
                next_step = "修正本行后在原批次重新提交，仅补发本行"
                db.execute(
                    "UPDATE batch_lines SET text=?, reason=?, next_step=?,"
                    " updated_at=? WHERE id=?",
                    (text, reason, next_step, now_text(), line["id"]),
                )
                record_handover(db, batch_id, line["line_no"], None, text,
                                "未受理", next_step, resubmittable=True)
                results.append(
                    dict(line_no=line["line_no"], text=text, status="未受理",
                         reason=reason, next_step=next_step, resubmittable=True)
                )
                continue
            # 补交修正文属于补评：先原子占额，再落预测，名额已用时转入下一轮。
            if not take_makeup(db, batch_id, "resubmit"):
                batch = fetch_batch(db, batch_id)
                next_step = (
                    f"补办名额已被 #{batch['makeup_feedback_id']} 占用，本行转入下一轮"
                )
                db.execute(
                    "UPDATE batch_lines SET deferred=1, owner=?, next_step=?,"
                    " updated_at=? WHERE id=?",
                    (NEXT_ROUND_OWNER, next_step, now_text(), line["id"]),
                )
                defer_once(db, batch_id, line["line_no"], None, line["text"],
                           next_step, NEXT_ROUND_OWNER)
                results.append(
                    dict(line_no=line["line_no"], text=line["text"],
                         status="转入下一轮", owner=NEXT_ROUND_OWNER,
                         next_step=next_step, resubmittable=True)
                )
                continue
            prediction = insert_prediction(db, text, batch_id, line["line_no"])
            db.execute(
                "UPDATE batches SET makeup_feedback_id=? WHERE id=?",
                (prediction["id"], batch_id),
            )
            next_step = f"补正已受理，保存为预测 #{prediction['id']}"
            db.execute(
                "UPDATE batch_lines SET text=?, status='已受理', feedback_id=?,"
                " reason=NULL, next_step=?, deferred=0, owner=NULL, updated_at=?"
                " WHERE id=?",
                (text, prediction["id"], next_step, now_text(), line["id"]),
            )
            record_handover(db, batch_id, line["line_no"], prediction["id"],
                            text, "已受理", next_step, resubmittable=False)
            results.append(
                dict(line_no=line["line_no"], text=text, status="已受理",
                     id=prediction["id"], suggested=prediction["suggested"],
                     score=prediction["score"], next_step=next_step,
                     resubmittable=False)
            )
        refresh_batch_status(db, batch_id)
        receipt = batch_receipt(db, fetch_batch(db, batch_id), replayed=False)
        receipt["resubmit_results"] = results
        return receipt


@router.get("/handover")
def handover_list(batch_id: int | None = Query(default=None)):
    """班次交接清单：逐行受理结果，标明哪份材料还可重复提交。"""
    with closing(connect()) as db:
        if batch_id is None:
            rows = db.execute(
                "SELECT * FROM handover ORDER BY id DESC LIMIT 100"
            ).fetchall()
        else:
            rows = db.execute(
                "SELECT * FROM handover WHERE batch_id=? ORDER BY id DESC LIMIT 100",
                (batch_id,),
            ).fetchall()
        items = [dict(row) for row in rows]
        for item in items:
            item["resubmittable"] = bool(item["resubmittable"])
        return {"items": items, "total": len(items)}


@router.get("/recent")
def recent():
    with closing(connect()) as db:
        items = [
            dict(r)
            for r in db.execute("SELECT * FROM feedback ORDER BY id DESC LIMIT 50")
        ]
        # 统计分布
        stats = {"正面": 0, "负面": 0, "中性": 0, "未确定": 0}
        for item in items:
            label = item.get("reviewed") or item.get("suggested") or "未确定"
            if label in stats:
                stats[label] += 1
            else:
                stats["未确定"] += 1
        return {
            "labels": list(SAMPLES),
            "items": items,
            "stats": stats,
            "model_version": "sentiment-v1.0",
        }


@router.post("/{item_id}/review")
def review(item_id: int, item: SentimentReview):
    if item.label not in SAMPLES:
        raise HTTPException(422, "未知情感类别")
    with closing(connect()) as db, db:
        row = db.execute("SELECT * FROM feedback WHERE id=?", (item_id,)).fetchone()
        if not row:
            raise HTTPException(404, "反馈不存在")
        if row["batch_id"] is not None and row["reviewed"] is None:
            # 批次内已受理但证据待补的预测：补全依据属于补评，
            # 与补交修正文共用本批唯一一个补办名额。
            batch = fetch_batch(db, row["batch_id"])
            if batch:
                adopted = batch["makeup_feedback_id"]
                # 本笔已占额（例如补正受理后继续补依据）可直接办理；
                # 否则原子占额，占不到说明名额已被另一笔拿走。
                granted = adopted == item_id if batch["makeup_used"] else take_makeup(
                    db, batch["id"], "review", item_id
                )
                if not granted:
                    batch = fetch_batch(db, row["batch_id"])
                    adopted = batch["makeup_feedback_id"]
                    next_step = (
                        f"补办名额已被 #{adopted} 占用，依据补全转入下一轮"
                    )
                    defer_once(db, batch["id"], row["line_no"] or 0, item_id,
                               row["text"], next_step, NEXT_ROUND_OWNER)
                    return JSONResponse(
                        status_code=409,
                        content={
                            "detail": f"补办名额已被 #{adopted} "
                            f"占用，本条转入下一轮（责任人：{NEXT_ROUND_OWNER}）",
                            "deferred": True,
                            "owner": NEXT_ROUND_OWNER,
                            "adopted_feedback_id": adopted,
                        },
                    )
        db.execute(
            "UPDATE feedback SET reviewed=?, confidence_correction=? WHERE id=?",
            (item.label, item.confidence_correction, item_id),
        )
        return dict(
            id=item_id,
            reviewed=item.label,
            original_suggested=row["suggested"],
            original_score=row["score"],
            corrected=(row["suggested"] != item.label),
        )


@router.get("/stats")
def triage_stats():
    """获取分类统计概览"""
    with closing(connect()) as db:
        total = db.execute("SELECT COUNT(*) as cnt FROM feedback").fetchone()["cnt"]
        reviewed = db.execute(
            "SELECT COUNT(*) as cnt FROM feedback WHERE reviewed IS NOT NULL"
        ).fetchone()["cnt"]
        low_confidence = db.execute(
            "SELECT COUNT(*) as cnt FROM feedback WHERE score < 0.15 AND suggested IS NOT NULL"
        ).fetchone()["cnt"]
        return {
            "total_predictions": total,
            "reviewed_count": reviewed,
            "low_confidence_count": low_confidence,
            "review_rate": round(reviewed / total * 100, 1) if total else 0,
            "classification_labels": list(SAMPLES.keys()),
        }
