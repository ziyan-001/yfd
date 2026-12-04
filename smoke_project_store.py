# -*- coding: utf-8 -*-
"""project_store 冒烟验证：CRUD + timeline 联通（临时库隔离，不碰生产）。

timeline 联通测试通过 mock_importer 把 8 人种子导入临时库，再验证查询。
运行：python smoke_project_store.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

# 必须在 import 前设环境变量（各 store 的 DB_PATH 在 import 时读取）
_tmp = Path(tempfile.gettempdir()) / "smoke_projects.db"
for suf in ("", "-wal", "-shm"):
    p = Path(str(_tmp) + suf)
    if p.exists():
        try:
            p.unlink()
        except PermissionError:
            pass
os.environ["FRAGMENT_DB_PATH"] = str(_tmp)
sys.path.insert(0, str(Path(__file__).resolve().parent))

import project_store  # noqa: E402
import mock_importer  # noqa: E402

PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {name}")
    else:
        FAIL += 1
        print(f"  FAIL  {name}  {detail}")


def main() -> int:
    global PASS, FAIL
    print("== project_store 冒烟 ==")
    ps = project_store.get_project_store()

    # ── 1. CRUD 自测（不依赖 mock 数据）──
    pid, created = ps.create(
        name="冒烟测试项目", domain="it", start_date="2026-01-01",
        owner_id="emp_001", role="测试", source="manual",
    )
    check("create 新建", created is True)
    check("get 命中", ps.get(pid) is not None)
    check("owner_id 持久化", ps.get(pid)["owner_id"] == "emp_001")
    check("role 持久化", ps.get(pid)["role"] == "测试")
    check("create 幂等（同 id 不重复）", ps.create(
        name="冒烟测试项目", domain="it", start_date="2026-01-01",
        project_id=pid, source="manual",
    )[1] is False)
    check("update 命中", ps.update(pid, description="更新后"))
    check("update 生效", ps.get(pid)["description"] == "更新后")
    check("archive 命中", ps.archive(pid))
    check("archive 后 status", ps.get(pid)["status"] == "archived")
    check("get 不存在→None", ps.get("prj_nope") is None)
    check("list_projects 非空", len(ps.list_projects()) >= 1)

    # ── 2. timeline 联通（导入 8 人 mock 到临时库）──
    rc = mock_importer.run(db_path=_tmp, verify_only=False)
    check("mock_importer 导入成功", rc == 0, f"rc={rc}")
    # 导入后应是 8 项目（上面自测的 manual 项目仍在，共 9）
    check("导入后 projects>=8", ps.count() >= 8, f"count={ps.count()}")
    # 张三项目 timeline
    tl = ps.timeline("emp_001", "proj_001")
    check("timeline 命中 project", tl is not None and tl["project"]["project_id"] == "proj_001")
    check("timeline 含碎片", len(tl["fragments"]) > 0, f"fragments={len(tl['fragments'])}")
    check("timeline 含日报", len(tl["reports"]) > 0, f"reports={len(tl['reports'])}")
    # 碎片归属正确
    matched = [f for f in tl["fragments"] if f.get("project_id") == "proj_001"]
    check("timeline 碎片归属 proj_001", len(matched) > 0)
    # timeline 不存在的项目→None
    check("timeline 不存在→None", ps.timeline("emp_001", "proj_nope") is None)

    # ── 3. 联通校验（复用导入器的 verify）──
    import sqlite3
    conn = sqlite3.connect(str(_tmp))
    issues = mock_importer.verify(conn)
    conn.close()
    check("外键联通无悬空", len(issues) == 0, str(issues[:3]))

    print(f"\n== 结果：{PASS} PASS / {FAIL} FAIL ==")
    try:
        ps.close()
    except Exception:
        pass
    import time as _t
    _t.sleep(0.2)
    for suf in ("", "-wal", "-shm"):
        p = Path(str(_tmp) + suf)
        try:
            if p.exists():
                p.unlink()
        except PermissionError:
            pass
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
