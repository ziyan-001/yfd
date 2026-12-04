# -*- coding: utf-8 -*-
"""Mock 冷启动数据导入器 —— 把 mock_data/ 的 8 人种子数据联通导入 fragments.db。

导入顺序（保证外键引用不悬空）：
  1. user_profiles  ← employees.yaml + user_profiles/*.yaml
  2. projects       ← projects.yaml（owner_id 指向员工）
  3. fragments      ← experiences/*.yaml（project_id 指向项目；无 project 则留空，不强归因）
  4. daily_reports  ← daily_reports/*.yaml（fragments 指向碎片）

幂等：每次先删除 emp_% 员工的旧 mock 数据再重插，重跑结果一致，零丢失（只动 mock 范围）。
运行：python mock_importer.py          # 导入生产 fragments.db
      python mock_importer.py --verify # 仅校验联通，不写入
"""
from __future__ import annotations

import argparse
import glob
import hashlib
import json
import math
import os
import random
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

_KNOWLEDGE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(_KNOWLEDGE_DIR))
DB_PATH = Path(os.environ.get("FRAGMENT_DB_PATH", _KNOWLEDGE_DIR / "fragments.db"))
# 真实生产库路径（不随 FRAGMENT_DB_PATH 变化），用于隔离测试时识别生产库
PROD_DB_PATH = _KNOWLEDGE_DIR / "fragments.db"
MOCK_DIR = _KNOWLEDGE_DIR / "mock_data"
PROFILE_DIR = _KNOWLEDGE_DIR / "user_profiles"

import yaml  # noqa: E402
import project_store  # noqa: E402  建表 + 迁移
import user_profile_store  # noqa: E402  建表
import fragment_store  # noqa: E402  建表
import daily_report_store  # noqa: E402  建表


# ------------------------------------------------------------- 清理
def purge_mock(conn: sqlite3.Connection) -> None:
    """删除 emp_% 员工的旧 mock 数据（先子表后父表），幂等。零丢失：不动非 mock 数据。"""
    conn.execute(
        "DELETE FROM project_members WHERE project_id IN"
        " (SELECT project_id FROM projects WHERE source='mock')"
    )
    conn.execute("DELETE FROM fragments WHERE user_id LIKE 'emp_%'")
    conn.execute("DELETE FROM daily_reports WHERE user_id LIKE 'emp_%'")
    conn.execute("DELETE FROM projects WHERE source='mock'")
    conn.execute("DELETE FROM user_profiles WHERE user_id LIKE 'emp_%'")
    conn.commit()


# ------------------------------------------------------------- 辅助
def _md5(s: str) -> str:
    return hashlib.md5(s.encode("utf-8")).hexdigest()


def _date_epoch(date_str: str) -> tuple[str, float]:
    """date 'YYYY-MM-DD' → (captured_at 'YYYY-MM-DD 10:00:00', epoch 浮点)。"""
    dt = datetime.strptime(date_str, "%Y-%m-%d").replace(hour=10, minute=0, second=0)
    return dt.strftime("%Y-%m-%d %H:%M:%S"), dt.timestamp()


def _j(v) -> str | None:
    return json.dumps(v, ensure_ascii=False) if v is not None else None


# experience_type → 业务桶（与 experience_tools / 日报 Agent 同口径）
_EXP_TO_BUCKET = {"decision": "decision", "pitfall": "blocker",
                  "result": "progress", "reflection": "learning"}
# experience_type → 质量分（确定性，模拟 L2 打分）
_EXP_QUALITY = {"result": 0.85, "reflection": 0.80, "decision": 0.75, "pitfall": 0.65}
_TODO_KW = ("待办", "需要", "后续", "跟进", "安排", "计划", "下周")


def _derive_l2(frag: dict, capture_id: str) -> dict:
    """确定性生成 L2 扩展字段，让三个 Agent 的内容完整可测（不依赖 LLM，可重复）。"""
    et = (frag.get("experience_type") or "").strip()
    summary = frag.get("summary") or ""
    topic = frag.get("topic") or "经验"
    claim = (summary[:30] or topic).strip()

    bucket = _EXP_TO_BUCKET.get(et, "other")
    evidence = {claim: [capture_id]} if claim else {}
    decisions = [summary[:60]] if et == "decision" and summary else []
    action_items = [summary[:50]] if any(k in summary for k in _TODO_KW) else []
    info_for_me = [summary[:50]] if (et == "reflection" or "我" in summary) and summary else []
    quality_score = _EXP_QUALITY.get(et, 0.70)
    if frag.get("contains_sensitive"):
        classification = "L3"
    elif et in ("decision", "pitfall"):
        classification = "L2"
    else:
        classification = "L1"
    return {
        "bucket": bucket,
        "evidence": _j(evidence),
        "decisions": _j(decisions),
        "action_items": _j(action_items),
        "info_for_me": _j(info_for_me),
        "quality_score": quality_score,
        "classification": classification,
    }


# ------------------------------------------------------------- 1. 员工
def load_employees(conn: sqlite3.Connection, db_path: Path | None = None) -> int:
    with open(MOCK_DIR / "employees.yaml", encoding="utf-8") as f:
        employees = yaml.safe_load(f)["employees"]
    # 合并画像
    profiles: dict[str, dict] = {}
    for fp in glob.glob(str(PROFILE_DIR / "emp_*.yaml")):
        with open(fp, encoding="utf-8") as f:
            p = yaml.safe_load(f)
        profiles[p["user_id"]] = p

    store = user_profile_store.get_user_profile_store(db_path)
    for emp in employees:
        uid = emp["user_id"]
        prof = profiles.get(uid, {})
        employment = emp.get("employment", {})
        active = 1 if employment.get("status") != "resigned" else 0
        store.upsert({
            "user_id": uid,
            "name": emp.get("name"),
            "nickname": prof.get("nickname"),
            "department": emp.get("department"),
            "domain": emp.get("domain"),
            "role_direction": emp.get("role_direction"),
            "role": prof.get("role"),
            "avatar": emp.get("avatar"),
            "avatar_description": prof.get("avatar_description"),
            "active": active,
            "employment": employment or None,
            "expert_topics": prof.get("expert_topics"),
            "representative_track_record": prof.get("representative_track_record"),
            "stats": emp.get("stats"),
            "total_resolved": prof.get("total_resolved"),
            "total_unresolved": prof.get("total_unresolved"),
            "avg_resolve_rate": prof.get("avg_resolve_rate"),
            "influence_score": prof.get("influence_score"),
            "has_private_origin": 1 if prof.get("has_private_origin") else 0,
            "created_at": emp.get("created_at"),
            "generated_at": prof.get("generated_at"),
        })

    # 专家授权：仅当该员工尚无专家画像时写入（已有画像以本人设置为准）
    from expert_store import get_expert_store

    estore = get_expert_store(db_path)
    display_all = {
        "name": True, "avatar": True, "department": True, "headline": True,
        "narrative": True, "topics": True, "cases": True, "cards": True,
        "projects": True, "stats": True, "contact": True,
    }
    for emp in employees:
        uid = emp["user_id"]
        consent = emp.get("expert_consent") or {}
        if not consent or estore.get_profile(uid) is not None:
            continue
        estore.insert_profile(
            uid,
            visibility=consent.get("visibility", "private"),
            accept_requests=1 if consent.get("accept_requests") else 0,
            contact_preference=consent.get("contact_preference", "none"),
            profile_status=consent.get("profile_status", "draft"),
            anonymous=1 if consent.get("anonymous") else 0,
            consent_version="mock-demo-2026-12-03",
            display_json=display_all,
        )
    return len(employees)


# ------------------------------------------------------------- 2. 项目
def load_projects(conn: sqlite3.Connection, db_path: Path | None = None) -> int:
    with open(MOCK_DIR / "projects.yaml", encoding="utf-8") as f:
        projects = yaml.safe_load(f)["projects"]
    store = project_store.get_project_store(db_path)
    for p in projects:
        store.create(
            project_id=p["project_id"],
            name=p["name"],
            owner_id=p.get("owner_id"),
            domain=p.get("domain"),
            role=p.get("role"),
            start_date=p["start_date"],
            end_date=p.get("end_date"),
            members=p.get("members"),
            description=p.get("description", ""),
            sensitivity_notes=p.get("sensitivity_notes", ""),
            source="mock",
        )
    return len(projects)


# ------------------------------------------------------------- 3. 碎片
_FRAG_COLS = [
    "fragment_id", "capture_id", "user_id", "captured_at", "captured_epoch",
    "date", "week", "type", "source", "source_type", "source_ref", "source_app",
    "topic", "experience_type", "summary", "raw_content", "ocr_text", "image_path",
    "asset_refs", "content_hash", "status", "clean_status", "authority_level",
    "visibility", "contains_sensitive", "risk_categories", "classification",
    "derived_experience",
    "bucket", "action_items", "decisions", "info_for_me", "evidence",
    "project_id", "quality_score", "llm_extracted_at", "pushed_public",
    "meta", "created_at", "updated_at",
]


def load_fragments(conn: sqlite3.Connection) -> int:
    n = 0
    for fp in sorted(glob.glob(str(MOCK_DIR / "experiences" / "emp_*.yaml"))):
        with open(fp, encoding="utf-8") as f:
            doc = yaml.safe_load(f)
        user_id = doc["user_id"]
        file_project_id = doc.get("project_id")  # 无 project 则不强归因（留空）
        for week in doc.get("weeks", []):
            week_str = week.get("week")
            for frag in week.get("fragments", []):
                fid = frag["fragment_id"]
                date_str = str(frag["date"])
                captured_at, captured_epoch = _date_epoch(date_str)
                capture_id = "cap_" + fid
                l2 = _derive_l2(frag, capture_id)
                vals = {
                    "fragment_id": fid,
                    "capture_id": capture_id,
                    "user_id": user_id,
                    "captured_at": captured_at,
                    "captured_epoch": captured_epoch,
                    "date": date_str,
                    "week": week_str,
                    "type": frag.get("type", "text"),
                    "source": "mock",
                    "source_type": "mock_seed",
                    "source_ref": "",
                    "source_app": "",
                    "topic": frag.get("topic", ""),
                    "experience_type": frag.get("experience_type", ""),
                    "summary": frag.get("summary", ""),
                    "raw_content": "",
                    "ocr_text": "",
                    "image_path": "",
                    "asset_refs": "[]",
                    "content_hash": _md5(fid),
                    "status": "archived",       # 种子=已完成历史数据
                    "clean_status": "clean",
                    "authority_level": "L3",
                    "visibility": "personal",
                    "contains_sensitive": 1 if frag.get("contains_sensitive") else 0,
                    "risk_categories": "[]",
                    "classification": l2["classification"],
                    "derived_experience": frag.get("derived_experience"),
                    "bucket": l2["bucket"],
                    "action_items": l2["action_items"],
                    "decisions": l2["decisions"],
                    "info_for_me": l2["info_for_me"],
                    "evidence": l2["evidence"],
                    "project_id": file_project_id,   # 有则链接，无则 None（不强归因）
                    "quality_score": l2["quality_score"],
                    "llm_extracted_at": captured_at,  # 模拟 L2 已抽取
                    "pushed_public": 1 if frag.get("pushed_public") else 0,
                    "meta": "{}",
                    "created_at": captured_at,
                    "updated_at": captured_at,
                }
                placeholders = ",".join("?" * len(_FRAG_COLS))
                conn.execute(
                    f"INSERT OR REPLACE INTO fragments ({','.join(_FRAG_COLS)}) "
                    f"VALUES ({placeholders})",
                    [vals[c] for c in _FRAG_COLS],
                )
                n += 1
    conn.commit()
    return n


# ------------------------------------------------------------- 4. 日报
def load_daily_reports(conn: sqlite3.Connection) -> int:
    n = 0
    for fp in sorted(glob.glob(str(MOCK_DIR / "daily_reports" / "emp_*.yaml"))):
        with open(fp, encoding="utf-8") as f:
            doc = yaml.safe_load(f)
        user_id = doc["user_id"]
        for r in doc.get("daily_reports", []):
            conn.execute(
                """INSERT OR REPLACE INTO daily_reports
                   (report_id, user_id, date, report_type, fragments, summary,
                    derived_experiences, pushed_public_refs, contains_sensitive,
                    todo, status, created_at, confirmed_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    r["report_id"], user_id, str(r["date"]), "daily",
                    _j(r.get("fragments") or []),
                    r.get("summary", ""),
                    _j(r.get("derived_experiences") or []),
                    _j(r.get("pushed_public_refs") or []),
                    1 if r.get("contains_sensitive") else 0,
                    _j(r.get("todo")),
                    r.get("status", "confirmed"),
                    r.get("created_at"),
                    r.get("confirmed_at"),
                ),
            )
            n += 1
    conn.commit()
    return n


def _refresh_short_summaries(conn: sqlite3.Connection, min_len: int = 80) -> int:
    """把其他员工的一句话日报补成结构化日报；已丰富的（如张三）保留原样。"""
    try:
        from web.report_service import _render
    except Exception:  # noqa: BLE001
        return 0
    rows = conn.execute(
        "SELECT report_id, user_id, date, fragments, summary, todo FROM daily_reports"
    ).fetchall()
    n = 0
    for r in rows:
        if len(str(r["summary"] or "").strip()) >= min_len:
            continue
        try:
            ids = json.loads(r["fragments"] or "[]")
        except Exception:  # noqa: BLE001
            ids = []
        frags: list[dict] = []
        if ids:
            ph = ",".join("?" for _ in ids)
            frags = [dict(x) for x in conn.execute(
                f"SELECT * FROM fragments WHERE fragment_id IN ({ph})", ids
            ).fetchall()]
            order = {fid: i for i, fid in enumerate(ids)}
            frags.sort(key=lambda f: order.get(f.get("fragment_id"), 999))
            for f in frags:
                for key in ("evidence", "info_for_me", "action_items"):
                    if isinstance(f.get(key), str):
                        try:
                            f[key] = json.loads(f[key])
                        except Exception:  # noqa: BLE001
                            pass
        try:
            todos = json.loads(r["todo"] or "[]")
        except Exception:  # noqa: BLE001
            todos = []
        summary = _render(frags, r["date"], r["user_id"], None, todos)
        # 与日报审计口径保持一致：避免系统词进入日报正文
        for old, new in {
            "提炼": "整理", "待验证": "待观察", "已发布": "上线",
            "升级置信": "更新判断", "宣讲推广": "分享", "已标注私密": "标记为私密",
        }.items():
            summary = summary.replace(old, new)
        conn.execute(
            "UPDATE daily_reports SET summary=? WHERE report_id=?",
            (summary, r["report_id"]),
        )
        n += 1
    conn.commit()
    return n


def _load_a_links() -> dict[str, dict]:
    """knowledge_id → a_class_links 条目（用于让 mock 卡质量信号与经历统计一致）。"""
    links: dict[str, dict] = {}
    for path in glob.glob(str(MOCK_DIR / "experiences" / "*.yaml")):
        try:
            data = yaml.safe_load(open(path, encoding="utf-8")) or {}
        except Exception:  # noqa: BLE001
            continue
        for item in data.get("a_class_links") or []:
            kid = item.get("knowledge_id")
            if kid:
                links[kid] = item
        for item in data.get("conflicts") or []:
            kid = item.get("knowledge_id")
            if kid in links:
                links[kid]["conflicts_with"] = item.get("conflicts_with")
    return links


# ------------------------------------------------------------- 5. mock A 类卡（打通 B→A 提炼链接）
def _load_card_templates() -> dict[str, dict]:
    path = MOCK_DIR / "card_content.yaml"
    if not path.exists():
        return {}
    with open(path, encoding="utf-8") as f:
        return (yaml.safe_load(f) or {}).get("topics") or {}


def _load_conflict_map() -> dict[str, dict]:
    """加载 mock 冲突样本：同题多解的两张卡共享 problem_cluster、各自独立 solution_cluster。"""
    path = MOCK_DIR / "conflicts.yaml"
    if not path.exists():
        return {}
    with open(path, encoding="utf-8") as f:
        doc = yaml.safe_load(f) or {}
    result: dict[str, dict] = {}
    for i, item in enumerate(doc.get("conflicts") or [], 1):
        a, b = item.get("a"), item.get("b")
        if not a or not b:
            continue
        pc = f"pc_mock_conflict_{i}"
        note = item.get("note") or item.get("topic") or "存在相悖方案"
        result[a] = {"problem_cluster_id": pc, "solution_cluster_id": f"sc_mock_{a}",
                     "note": note, "other": b, "topic": item.get("topic") or "",
                     "question": item.get("a_question") or "",
                     "solution": item.get("a_solution") or ""}
        result[b] = {"problem_cluster_id": pc, "solution_cluster_id": f"sc_mock_{b}",
                     "note": note, "other": a, "topic": item.get("topic") or "",
                     "question": item.get("b_question") or "",
                     "solution": item.get("b_solution") or ""}
    return result


def _guess_category(topic: str) -> str:
    """未命中模板时，按 taxonomy 关键词反查一级分类。"""
    import taxonomy

    low = (topic or "").lower()
    for domain in (taxonomy.DOMAIN_IT, taxonomy.DOMAIN_INVEST):
        for cat, kws in taxonomy.CATEGORY_KEYWORDS.get(domain, {}).items():
            if any(k.lower() in low for k in kws):
                return cat
    return taxonomy.CATEGORY_OTHER


def _fallback_template(topic: str, summary: str) -> dict:
    """主题无模板时的兜底卡片内容，保证信息不丢且结构完整。"""
    topic = topic or "通用经验"
    return {
        "category": _guess_category(topic),
        "question": f"在{topic}上，有哪些可复用的处理经验？",
        "solution": (
            f"1) 场景：{summary or topic}\n"
            "2) 处理步骤：先复现并量化问题，再按依赖分层定位，最后小流量验证\n"
            "3) 判断标准：问题指标可量化下降，且未引入新的异常\n"
            "4) 注意事项：保留回滚与观测手段，避免一次性全量变更"
        ),
        "key_points": [topic, "分层定位", "小流量验证", "可回滚"],
        "tags": [topic],
        "applicable_scene": "",
    }


def _deterministic_vec(text: str, dim: int = 1024) -> list[float]:
    """本地 embedding 不可用时的确定性归一化向量（保证可重跑一致）。"""
    seed = int(hashlib.md5(text.encode("utf-8")).hexdigest()[:16], 16)
    rnd = random.Random(seed)
    vec = [rnd.uniform(-1.0, 1.0) for _ in range(dim)]
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


def _upsert_qnorm_meta(meta: sqlite3.Connection, card_id: str,
                       question: str, cleaned: str) -> None:
    """用 storage 的 meta 连接写 Q 规范化表，避免多连接争用同一 SQLite 文件。"""
    from question_norm_store import VERSION

    meta.execute(
        """INSERT INTO card_question_norm
           (card_id, question_raw, question_clean, question_norm, must_keep_json,
            confidence, status, model, version, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(card_id) DO UPDATE SET
             question_raw=excluded.question_raw, question_clean=excluded.question_clean,
             question_norm=excluded.question_norm, must_keep_json=excluded.must_keep_json,
             confidence=excluded.confidence, status=excluded.status,
             model=excluded.model, version=excluded.version, updated_at=excluded.updated_at""",
        (card_id, question or "", cleaned or "", cleaned or "", "[]",
         0.0, "fallback", "rule", VERSION, time.strftime("%Y-%m-%d %H:%M:%S")),
    )


def _storage_path(db_path: Path | None) -> Path | None:
    """生产库走四库模式（None）；仅隔离库传入自定义单库路径。"""
    if db_path is None:
        return None
    if os.path.abspath(str(db_path)) == os.path.abspath(str(PROD_DB_PATH)):
        return None
    return db_path


def load_mock_a_cards(frag_conn: sqlite3.Connection,
                      db_path: Path | None = None) -> int:
    """为碎片 derived_experience 引用生成结构化 mock A 类卡。

    写入 knowledge_personal.db + card_locations + embeddings + card_question_norm。
    幂等：先清 card_id LIKE 'A_emp%' 的旧卡及其向量 / 规范化记录 / 反馈事件。
    db_path 非空时使用隔离库（测试用），避免污染生产。
    """
    import storage
    from question_norm_store import _SCHEMA as _QN_SCHEMA

    store = storage.get_store(_storage_path(db_path))
    pconn = store._card_conn(storage.LIBRARY_PERSONAL)
    meta = store.meta
    meta.executescript(_QN_SCHEMA)
    meta.commit()

    rows = frag_conn.execute(
        """SELECT DISTINCT derived_experience, topic, summary, user_id, date
           FROM fragments WHERE derived_experience IS NOT NULL
             AND derived_experience != ''"""
    ).fetchall()
    if not rows:
        return 0

    # 清理旧 mock A 类卡及关联数据，幂等
    pconn.execute("DELETE FROM cards WHERE card_id LIKE 'A_emp%'")
    meta.execute("DELETE FROM card_locations WHERE card_id LIKE 'A_emp%'")
    meta.execute("DELETE FROM embeddings WHERE card_id LIKE 'A_emp%'")
    meta.execute("DELETE FROM quality_events WHERE card_id LIKE 'A_emp%'")
    meta.commit()   # 先释放 meta 写锁，再处理 Q 规范化
    meta.execute("DELETE FROM card_question_norm WHERE card_id LIKE 'A_emp%'")
    meta.commit()

    # 员工域从 user_profiles 读取，避免把投资域员工硬编码成 it
    domains = {
        row[0]: row[1]
        for row in frag_conn.execute(
            "SELECT user_id, domain FROM user_profiles"
        ).fetchall()
    }

    now = time.time()
    a_links = _load_a_links()
    templates = _load_card_templates()
    conflicts = _load_conflict_map()
    pending: list[tuple[str, str, str, str]] = []  # (card_id, text, domain, category)
    n = 0
    for r in rows:
        card_id, topic, summary, uid, date = r[0], r[1], r[2], r[3], r[4]
        domain = domains.get(uid) or "it"
        link = a_links.get(card_id)
        if link:
            # 与 experiences.a_class_links 的解决率、权威级别保持一致
            solved = int(link.get("resolved") or 0)
            unsolved = int(link.get("unresolved") or 0)
            verify = solved + unsolved
            authority = str(link.get("authority") or "L3")
            alpha = solved + 1.0
            beta = unsolved + 1.0
            conf = round(alpha / (alpha + beta), 2)
            post = conf
            disputed = 1 if (unsolved > solved or link.get("conflicts_with")) else 0
        else:
            # 无 a_class_link 的卡沿用确定性分层，保证重跑一致
            h = int(hashlib.md5(card_id.encode("utf-8")).hexdigest()[:8], 16) % 3
            authority = "L3"
            if h == 0:   # 已验证有用
                solved, unsolved, verify, conf, post, alpha, beta = 3, 0, 3, 0.82, 0.82, 4.0, 1.0
                disputed = 0
            elif h == 1:  # 有争议（有正有负反馈，标记 disputed 以便检索降权 / 分层）
                solved, unsolved, verify, conf, post, alpha, beta = 1, 1, 2, 0.55, 0.55, 2.0, 2.0
                disputed = 1
            else:          # 待验证
                solved, unsolved, verify, conf, post, alpha, beta = 0, 0, 0, 0.0, 0.5, 1.0, 1.0
                disputed = 0

        tpl = templates.get(topic) or _fallback_template(topic, summary or "")
        question = tpl.get("question") or f"在{topic or '通用经验'}上，有哪些可复用的处理经验？"
        solution = (tpl.get("solution") or "").strip()
        if summary:
            solution = f"{solution}\n\n本条实践记录：{summary}" if solution else summary
        scene = (tpl.get("applicable_scene") or "").strip()
        if scene:
            solution = f"{solution}\n适用场景：{scene}" if solution else f"适用场景：{scene}"
        conflict = conflicts.get(card_id)
        problem_cluster_id = ""
        solution_cluster_id = ""
        if conflict:
            problem_cluster_id = conflict["problem_cluster_id"]
            solution_cluster_id = conflict["solution_cluster_id"]
            disputed = 1
            if conflict.get("question"):
                question = conflict["question"]
            if conflict.get("solution"):
                solution = conflict["solution"].strip()
                if summary:
                    solution = f"{solution}\n\n本条实践记录：{summary}"
                if scene:
                    solution = f"{solution}\n适用场景：{scene}"
            note_line = f"⚠ 相悖经验：{conflict['note']}（对照卡 {conflict['other']}）"
            solution = f"{solution}\n\n{note_line}" if solution else note_line
        category = tpl.get("category") or _guess_category(topic or "")
        key_points = tpl.get("key_points") or []
        tags = tpl.get("tags") or ([topic] if topic else [])
        last_verified = (_date_epoch(date)[1] + 30 * 86400) if date else now

        pconn.execute(
            """INSERT OR REPLACE INTO cards
               (card_id, question, solution, key_points, key_points_source, tags,
                source_name, source_type, contributor_id, contributed_date,
                status, domain, category, category_method, classification,
                problem_cluster_id, solution_cluster_id,
                authority_level, confidence, posterior_mean, alpha, beta,
                solved, unsolved, verify_count, last_verified_at, quality_score,
                visibility, disputed, normalized_hash, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (card_id, question, solution,
             _j(key_points), "rule", _j(tags),
             "mock_seed", "mock", uid or "", date or "",
             "published", domain, category,
             "rule" if topic in templates else "default", "L2",
             problem_cluster_id, solution_cluster_id,
             authority, conf, post, alpha, beta,
             solved, unsolved, verify, last_verified, conf,
             "public", disputed,
             hashlib.md5(card_id.encode("utf-8")).hexdigest(), now, now),
        )
        meta.execute(
            "INSERT OR REPLACE INTO card_locations (card_id, library, created_at) VALUES (?,?,?)",
            (card_id, storage.LIBRARY_PERSONAL, now),
        )
        try:
            from mcp_tools.q_normalize import clean_question
            cleaned = clean_question(question)
        except Exception:  # noqa: BLE001
            cleaned = question
        pending.append((card_id, question, cleaned, f"{question}\n{solution}", domain, category))
        n += 1

    pconn.commit()
    meta.commit()

    # 规范化 Q 与向量：都写 knowledge_meta.db，放在 meta 事务提交之后逐条写
    vecs: list[list[float]] | None = None
    try:
        from embedding import get_embedder
        emb = get_embedder()
        if getattr(emb, "is_available", False):
            vecs = emb.embed([x[3] for x in pending])
    except Exception:  # noqa: BLE001
        vecs = None
    for i, (card_id, question, cleaned, text, domain, category) in enumerate(pending):
        _upsert_qnorm_meta(meta, card_id, question, cleaned)
        vec = vecs[i] if vecs and i < len(vecs) and vecs[i] else _deterministic_vec(text)
        store.embedding_set(
            card_id, vec, library=storage.LIBRARY_PERSONAL,
            domain=domain, category=category, commit=False,
        )
    meta.commit()
    return n


def _mock_user_pool(frag_conn: sqlite3.Connection) -> list[str]:
    rows = frag_conn.execute(
        "SELECT user_id FROM user_profiles WHERE user_id LIKE 'emp_%' ORDER BY user_id"
    ).fetchall()
    return [r[0] for r in rows] or ["emp_001"]


def load_shared_conflicts(db_path: Path | None = None) -> int:
    """把 mock 冲突对复制成 shared 库公开卡，供对话冲突检测与共享卡片列表展示。

    card_id 规则：S_mock_<原 A 卡 id>；同一冲突对共享 problem_cluster，solution_cluster 各自独立。
    幂等：先清 S_mock_% 的旧卡及向量 / 规范化记录。
    """
    import storage

    path = MOCK_DIR / "conflicts.yaml"
    if not path.exists():
        return 0
    store = storage.get_store(_storage_path(db_path))
    pconn = store._card_conn(storage.LIBRARY_PERSONAL)
    shared = store._card_conn(storage.LIBRARY_SHARED)
    meta = store.meta

    shared.execute("DELETE FROM cards WHERE card_id LIKE 'S_mock_%'")
    meta.execute("DELETE FROM card_locations WHERE card_id LIKE 'S_mock_%'")
    meta.execute("DELETE FROM embeddings WHERE card_id LIKE 'S_mock_%'")
    meta.execute("DELETE FROM quality_events WHERE card_id LIKE 'S_mock_%'")
    meta.execute("DELETE FROM card_question_norm WHERE card_id LIKE 'S_mock_%'")
    meta.commit()

    with open(path, encoding="utf-8") as f:
        doc = yaml.safe_load(f) or {}
    now = time.time()
    pending: list[tuple[str, str, str]] = []
    n = 0
    for i, item in enumerate(doc.get("conflicts") or [], 1):
        # 共享副本必须沿用个人库同一问题簇，检索才能把两方识别为同题多解
        pc = f"pc_mock_conflict_{i}"
        for side in ("a", "b"):
            kid = item.get(side)
            if not kid:
                continue
            row = pconn.execute(
                "SELECT question, solution, contributor_id, contributed_date, domain,"
                " category, tags, key_points FROM cards WHERE card_id=?", (kid,)
            ).fetchone()
            if not row:
                continue
            sid = f"S_mock_{kid}"
            question, solution = row[0] or "", row[1] or ""
            shared.execute(
                """INSERT OR REPLACE INTO cards
                   (card_id, question, solution, key_points, key_points_source, tags,
                    source_name, source_type, contributor_id, contributed_date,
                    status, domain, category, category_method, classification,
                    problem_cluster_id, solution_cluster_id,
                    authority_level, confidence, posterior_mean, alpha, beta,
                    solved, unsolved, verify_count, last_verified_at, quality_score,
                    visibility, disputed, normalized_hash, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (sid, question, solution,
                 row[7] or "[]", "rule", row[6] or "[]",
                 "mock_conflict", "mock", row[2] or "", row[3] or "",
                 "published", row[4] or "it", row[5] or "其他", "rule", "L2",
                 pc, f"sc_mock_{kid}",
                 "L2", 0.7, 0.7, 1.7, 1.3,
                 0, 0, 0, now - 30 * 86400, 0.7,
                 "public", 1,
                 hashlib.md5(sid.encode("utf-8")).hexdigest(), now, now),
            )
            meta.execute(
                "INSERT OR REPLACE INTO card_locations (card_id, library, created_at) VALUES (?,?,?)",
                (sid, storage.LIBRARY_SHARED, now),
            )
            pending.append((sid, question, f"{question}\n{solution}", row[4] or "it"))
            n += 1

    shared.commit()
    meta.commit()

    vecs: list[list[float]] | None = None
    try:
        from embedding import get_embedder
        emb = get_embedder()
        if getattr(emb, "is_available", False):
            vecs = emb.embed([x[2] for x in pending])
    except Exception:  # noqa: BLE001
        vecs = None
    for i, (sid, question, text, domain) in enumerate(pending):
        vec = vecs[i] if vecs and i < len(vecs) and vecs[i] else _deterministic_vec(text)
        store.embedding_set(
            sid, vec, library=storage.LIBRARY_SHARED,
            domain=domain, category="", commit=False,
        )
        try:
            from mcp_tools.q_normalize import clean_question
            cleaned = clean_question(question)
        except Exception:  # noqa: BLE001
            cleaned = question
        _upsert_qnorm_meta(meta, sid, question, cleaned)
    meta.commit()
    return n


def load_feedback_seeds(frag_conn: sqlite3.Connection,
                        db_path: Path | None = None) -> tuple[int, int, int]:
    """为 mock A 类卡与 shared 抽样卡写入确定性反馈事件（scene='mock'）。

    返回 (A 卡事件数, shared 事件数, shared 抽样卡数)。
    A 卡质量字段已由 a_class_links 聚合写入，事件流水只用于展示与追溯，不再累加计数。
    """
    import storage

    store = storage.get_store(_storage_path(db_path))
    meta = store.meta
    personal = store._card_conn(storage.LIBRARY_PERSONAL)
    shared = store._card_conn(storage.LIBRARY_SHARED)
    meta.execute("DELETE FROM quality_events WHERE scene='mock'")
    meta.commit()

    pool = _mock_user_pool(frag_conn)
    now = time.time()
    a_events = 0

    a_rows = personal.execute(
        """SELECT card_id, contributed_date, solved, unsolved, disputed
           FROM cards WHERE card_id LIKE 'A_emp%'"""
    ).fetchall()
    for r in a_rows:
        card_id = r[0]
        base = _date_epoch(r[1])[1] if r[1] else (now - 60 * 86400)
        solved, unsolved, disputed = int(r[2] or 0), int(r[3] or 0), int(r[4] or 0)
        total = min(solved + unsolved, 12)
        if total <= 0:
            continue
        ratio = solved / (solved + unsolved) if (solved + unsolved) else 1.0
        solved_n = int(round(total * ratio))
        if unsolved > 0 and total >= 2:
            solved_n = min(max(solved_n, 1), total - 1)
        else:
            solved_n = total
        types = ["solved"] * solved_n + ["unsolved"] * (total - solved_n)
        if disputed:
            types.append("disputed")
        for i, ftype in enumerate(types):
            uid = pool[(int(hashlib.md5(card_id.encode("utf-8")).hexdigest()[:6], 16) + i) % len(pool)]
            ts = base + (i + 1) * 3 * 86400
            if ts > now:
                ts = now - (len(types) - i) * 86400
            meta.execute(
                "INSERT INTO quality_events (card_id, ftype, scene, user_id, created_at)"
                " VALUES (?,?,?,?,?)",
                (card_id, ftype, "mock", uid, ts),
            )
            a_events += 1

    # shared 库：确定性抽样约 150 张，写 1~6 条事件（不改写原卡质量计数）
    shared_rows = shared.execute(
        "SELECT card_id FROM cards WHERE COALESCE(source_type,'') != 'mock'"
    ).fetchall()
    sample = [
        r[0] for r in shared_rows
        if int(hashlib.md5(str(r[0]).encode("utf-8")).hexdigest()[:8], 16) % 100 < 20
    ][:160]
    shared_events = 0
    for card_id in sample:
        h = hashlib.md5(str(card_id).encode("utf-8")).hexdigest()
        n = int(h[:4], 16) % 6 + 1
        solved_n = 0
        for i in range(n):
            roll = int(h[(4 + i) % 32], 16) % 20
            if i == 0 and int(h[10:12], 16) % 20 == 0:
                ftype = "disputed"
            elif roll == 0:
                ftype = "unsolved"
            else:
                ftype = "solved"
                solved_n += 1
            uid = pool[int(h[(12 + i) % 32], 16) % len(pool)]
            ts = now - (60 - (i * 7 + int(h[16:18], 16) % 5)) * 86400
            meta.execute(
                "INSERT INTO quality_events (card_id, ftype, scene, user_id, created_at)"
                " VALUES (?,?,?,?,?)",
                (card_id, ftype, "mock", uid, ts),
            )
            shared_events += 1
        shared.execute(
            "UPDATE cards SET last_verified_at=? WHERE card_id=?", (now - 86400, card_id)
        )

    meta.commit()
    shared.commit()
    return a_events, shared_events, len(sample)


def apply_expert_visibility(db_path: Path | None = None) -> tuple[int, int]:
    """重建专家画像，返回 (画像总数, 可见数)。

    传入隔离库时只统计该库画像，不触发全局重建，避免污染生产库。
    """
    try:
        from expert_store import get_expert_store

        is_prod = db_path is None or os.path.abspath(str(db_path)) == os.path.abspath(str(PROD_DB_PATH))
        if is_prod:
            from mcp_tools import expert_map
            expert_map.rebuild_all()
        profiles = get_expert_store(db_path).list_profiles()
        visible = sum(
            1 for p in profiles
            if (p.get("profile_status") or "") == "published"
            and int(p.get("accept_requests") or 0) == 1
        )
        return len(profiles), visible
    except Exception as e:  # noqa: BLE001
        print(f"  ⚠ 专家画像重建失败: {e}")
        return 0, 0


# ------------------------------------------------------------- 校验
def verify(conn: sqlite3.Connection, full: bool = False) -> list[str]:
    """校验外键联通无悬空。返回问题列表（空=全部通过）。

    full=True 时额外校验 mock 数据规模、A 卡向量、反馈事件与专家可见性（仅生产库）。
    """
    issues: list[str] = []
    # 计数
    counts = {
        t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        for t in ("user_profiles", "projects", "fragments", "daily_reports")
    }
    print(f"  计数: {counts}")

    # 1. fragments.project_id 非空 → 必须存在于 projects
    bad = conn.execute(
        """SELECT f.fragment_id, f.project_id FROM fragments f
           WHERE f.project_id IS NOT NULL
             AND f.project_id NOT IN (SELECT project_id FROM projects)"""
    ).fetchall()
    if bad:
        issues.append(f"碎片 project_id 悬空: {[r[0] for r in bad[:5]]}")

    # 2. projects.owner_id → 必须存在于 user_profiles
    bad = conn.execute(
        """SELECT project_id, owner_id FROM projects
           WHERE owner_id IS NOT NULL
             AND owner_id NOT IN (SELECT user_id FROM user_profiles)"""
    ).fetchall()
    if bad:
        issues.append(f"项目 owner_id 悬空: {[r[0] for r in bad[:5]]}")

    # 3. daily_reports.fragments 里的 id → 必须存在于 fragments
    rows = conn.execute(
        "SELECT report_id, fragments FROM daily_reports WHERE fragments IS NOT NULL"
    ).fetchall()
    missing = []
    for rid, frags_json in rows:
        try:
            frags = json.loads(frags_json) if frags_json else []
        except (json.JSONDecodeError, TypeError):
            continue
        for fid in frags:
            exists = conn.execute(
                "SELECT 1 FROM fragments WHERE fragment_id=?", (fid,)
            ).fetchone()
            if not exists:
                missing.append((rid, fid))
    if missing:
        issues.append(f"日报 fragments 悬空: {missing[:5]}")

    # 4. 每个有碎片链接的项目，其负责人必须有该项目碎片（无碎片的演示项目跳过）
    emp_proj = conn.execute(
        "SELECT owner_id, project_id FROM projects WHERE source='mock'"
    ).fetchall()
    for uid, pid in emp_proj:
        total = conn.execute(
            "SELECT COUNT(*) FROM fragments WHERE project_id=?", (pid,)
        ).fetchone()[0]
        if total == 0:
            continue
        cnt = conn.execute(
            "SELECT COUNT(*) FROM fragments WHERE user_id=? AND project_id=?",
            (uid, pid),
        ).fetchone()[0]
        if cnt == 0:
            issues.append(f"员工 {uid} 的项目 {pid} 无任何碎片链接")

    # 5. 域一致性：员工 domain 与项目 domain 对齐
    bad = conn.execute(
        """SELECT p.project_id, p.owner_id, p.domain, u.domain
           FROM projects p JOIN user_profiles u ON p.owner_id=u.user_id
           WHERE p.domain != u.domain"""
    ).fetchall()
    if bad:
        issues.append(f"项目域与员工域不一致: {[(r[0], r[2], r[3]) for r in bad[:5]]}")

    # 6. 数据规模（mock 冷启动基线）与 A 卡 / 反馈 / 专家可见性（仅生产库）
    if full:
        n_users = conn.execute(
            "SELECT COUNT(*) FROM user_profiles WHERE user_id LIKE 'emp_%'"
        ).fetchone()[0]
        n_projects = conn.execute(
            "SELECT COUNT(*) FROM projects WHERE source='mock'"
        ).fetchone()[0]
        if n_users != 16:
            issues.append(f"mock 员工数应为 16，实际 {n_users}")
        if n_projects != 13:
            issues.append(f"mock 项目数应为 13，实际 {n_projects}")

        try:
            import storage as _st
            from expert_store import get_expert_store

            st = _st.get_store()
            a_total = st._card_conn(_st.LIBRARY_PERSONAL).execute(
                "SELECT COUNT(*) FROM cards WHERE card_id LIKE 'A_emp%'"
            ).fetchone()[0]
            a_emb = st.meta.execute(
                "SELECT COUNT(*) FROM embeddings WHERE card_id LIKE 'A_emp%'"
            ).fetchone()[0]
            events = st.meta.execute(
                "SELECT COUNT(*) FROM quality_events WHERE scene='mock'"
            ).fetchone()[0]
            if a_total < 70:
                issues.append(f"内部 A 类卡应不少于 70，实际 {a_total}")
            if a_emb < a_total:
                issues.append(f"A 类卡向量覆盖不足: {a_emb}/{a_total}")
            if events < 300:
                issues.append(f"mock 反馈事件应不少于 300，实际 {events}")
            profiles = get_expert_store().list_profiles()
            visible = sum(
                1 for p in profiles
                if (p.get("profile_status") or "") == "published"
                and int(p.get("accept_requests") or 0) == 1
            )
            if visible < 12:
                issues.append(f"可见专家应不少于 12，实际 {visible}")
        except Exception as e:  # noqa: BLE001
            issues.append(f"卡片 / 专家校验异常: {e}")

    return issues


# ------------------------------------------------------------- 主流程
def run(db_path: Path = DB_PATH, verify_only: bool = False) -> int:
    # 初始化各 store 建表 / 迁移（同库）
    ps = project_store.get_project_store(db_path)
    ups = user_profile_store.get_user_profile_store(db_path)
    fragment_store.get_fragment_store(db_path)
    daily_report_store.get_daily_report_store(db_path)
    conn = ps.conn

    print(f"== mock_importer → {db_path} ==")
    is_prod = os.path.abspath(str(db_path)) == os.path.abspath(str(PROD_DB_PATH))
    if verify_only:
        issues = verify(conn, full=is_prod)
        print("  校验通过 ✅" if not issues else "  校验失败 ❌")
        for i in issues:
            print("   -", i)
        return 0 if not issues else 1

    print("  清理旧 mock 数据…")
    purge_mock(conn)
    print("  导入员工…", load_employees(conn, db_path))
    print("  导入项目…", load_projects(conn, db_path))
    print("  导入碎片…", load_fragments(conn))
    print("  导入日报…", load_daily_reports(conn))
    print("  丰富短日报…", _refresh_short_summaries(conn))
    print("  生成 mock A 类卡…", load_mock_a_cards(conn, db_path))
    print("  生成 shared 冲突卡…", load_shared_conflicts(db_path))
    a_events, shared_events, shared_cards = load_feedback_seeds(conn, db_path)
    print(f"  写入卡片反馈… A 卡 {a_events} 条, shared {shared_cards} 张 / {shared_events} 条")
    print("  重建专家画像…")
    n_profiles, n_visible = apply_expert_visibility(db_path)
    print(f"  专家画像 {n_profiles} 人，可见 {n_visible} 人")
    print("  校验联通…")
    issues = verify(conn, full=is_prod)
    # 6. B→A 提炼链接：derived_experience 必须在 card_locations 注册（仅生产库校验）
    if is_prod:
        import storage as _st
        _meta = _st.get_store().meta
        de = conn.execute(
            "SELECT DISTINCT derived_experience FROM fragments "
            "WHERE derived_experience IS NOT NULL AND derived_experience != ''"
        ).fetchall()
        missing = [r[0] for r in de if not _meta.execute(
            "SELECT 1 FROM card_locations WHERE card_id=?", (r[0],)).fetchone()]
        if missing:
            issues.append(f"B→A 提炼链接悬空(card_locations 无): {missing[:5]}")
    if issues:
        print("  ❌ 校验失败:")
        for i in issues:
            print("   -", i)
        return 1
    n_users = conn.execute(
        "SELECT COUNT(*) FROM user_profiles WHERE user_id LIKE 'emp_%'"
    ).fetchone()[0]
    print(f"  ✅ 全部通过：员工 {n_users} 人闭环联通（员工→项目→碎片→日报→A 类卡）")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--verify", action="store_true", help="仅校验联通，不写入")
    args = parser.parse_args()
    sys.exit(run(verify_only=args.verify))
