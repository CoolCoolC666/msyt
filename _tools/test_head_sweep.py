# -*- coding: utf-8 -*-
"""
test_head_sweep.py —— 离线验证「收尾源必须回看头部」（2026-12-04 增量失效的回归闸）
================================================================
背景：`collect()` 原本对 status='done' 与 last_page>=cap 两类源**直接 return**，
      一次 HTTP 都不发；而新帖永远落在 page 1 → 这类源从此永不更新。
      真实事故：111 个源全在此列，12-04 的增量任务 0.1 秒跑完、`新入队 0 条`，
      同一时刻 global 第 1 页有 87 条比库里新。

验六件事（全部用合成页面 + 临时库，不碰运行中的服务、不碰站方）：
  ① done 源：仍会发出请求（不再 0 次），并捞回期间新帖
  ② 顶到分页上限的源：同样会回看头部并捞回新帖
  ③ 什么都不新时：只花 1 次请求就停（stop_when_idle 生效）
  ④ revisit_head=0：明确关掉时才回到「一次都不发」（排查开关仍有效）
  ⑤ 头部巡检不动进度字段：last_page / status 原样，只累加 rows_total / rescan_rows
  ⑥ 老帖回复数变大 → 标记待重采（头部巡检也要有增量语义）

跑法：
    python _tools\\test_head_sweep.py
"""

from __future__ import annotations

import re
import sys
import tempfile
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "程序"))

from msyt.config import Config                  # noqa: E402
from msyt.db import DB                          # noqa: E402
from msyt.listpage import ListCollector         # noqa: E402
from msyt.sources import make_source            # noqa: E402


# --------------------------------------------------------------- 合成页面
def make_page(rows, total_page, total_threads=100):
    """rows = [(tid, title, pub_ts_str, replies)]"""
    trs = []
    for tid, title, pub, replies in rows:
        trs.append(f"""
<tbody id="normalthread_{tid}">
 <tr>
  <th class="common">
   <a href="forum.php?mod=forumdisplay&amp;fid=1176&amp;filter=typeid&amp;typeid=495">[投诉]</a>
   <a href="forum.php?mod=viewthread&amp;tid={tid}" class="s xst">{title}</a>
  </th>
  <td class="by"><cite><a href="home.php?mod=space&amp;uid=1">u{tid}</a></cite>
      <em><span>{pub}</span></em></td>
  <td class="num"><a href="x">{replies}</a><em>100</em></td>
 </tr>
</tbody>""")
    return (f'<div id="rankingwz"></div>'
            f'<input totalpage="{total_page}" total="{total_threads}">'
            + "".join(trs))


class FakeResp:
    def __init__(self, text):
        self.text = text


class FakeClient:
    """pages: {页码: [(tid, title, pub, replies), ...]}；缺页返回空。"""

    def __init__(self, pages, total_page=2):
        self.pages = pages
        self.total_page = total_page
        self.calls = []
        self.logs = []

    def log(self, msg):
        self.logs.append(str(msg))

    def get(self, url, throttle=None, **kw):
        page = int(re.search(r"page=(\d+)", url).group(1))
        self.calls.append(page)
        rows = self.pages.get(page) or []
        if not rows:
            return FakeResp("<html></html>")
        return FakeResp(make_page(rows, self.total_page))


def _fresh_db(tmpdir) -> DB:
    db = DB(str(Path(tmpdir) / "t.db"))
    db.save_depts([{"typeid": "495", "name": "市公安局", "group_code": "func",
                    "group_name": "职能部门和群团组织", "is_district": 0}])
    return db


SRC = make_source("dept", "495", "市公安局")
OLD = [(90000 + i, f"老帖{i}", "2026-01-01 10:00", 3) for i in range(30)]


def seed_done(db, cfg):
    """把源采成 done：2 页、20 帖、站方说共 2 页。"""
    c = FakeClient({1: OLD[:10], 2: OLD[10:20]}, total_page=2)
    ListCollector(db, c, cfg).collect(SRC, max_pages=500, resume=True, rescan_head=0)
    return c


def main() -> int:
    cfg = Config.load()
    fails = []

    def check(cond, msg):
        print(("  [OK]  " if cond else "  [FAIL] ") + msg)
        if not cond:
            fails.append(msg)

    # ---------------------------------------------------------------- ①
    print("=" * 68)
    print("① done 源：不再「一次都不发」，且捞回新帖")
    print("=" * 68)
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        db = _fresh_db(td)
        cfg.db_path = str(Path(td) / "t.db")
        seed_done(db, cfg)
        wm = db.get_watermark("dept:495")
        check(wm.get("status") == "done", f"先跑成 done（实际 {wm.get('status')}）")
        n0 = db.conn.execute("SELECT COUNT(*) FROM threads").fetchone()[0]

        # 8 天后：page 1 顶上多了 4 条新帖
        new = [(99001 + i, f"新帖{i}", "2026-12-03 1%d:00" % i, 0) for i in range(4)]
        c1 = FakeClient({1: new + OLD[:6], 2: OLD[6:16]}, total_page=2)
        res = ListCollector(db, c1, cfg).collect(SRC, max_pages=500, resume=True,
                                                 revisit_head=8)
        check(len(c1.calls) > 0, f"真的发了请求（{len(c1.calls)} 次，旧行为是 0 次）")
        check(res.get("head_only") is True, "结果标了 head_only")
        check(res.get("head_new") == 4, f"报新入库 4 条（实际 {res.get('head_new')}）")
        n1 = db.conn.execute("SELECT COUNT(*) FROM threads").fetchone()[0]
        check(n1 == n0 + 4, f"库里真的多了 4 条（{n0} → {n1}）")
        got = db.conn.execute(
            "SELECT COUNT(*) FROM threads WHERE tid>=99001").fetchone()[0]
        check(got == 4, f"新帖 tid 能查到（{got} 条）")
        db.close()

    # ---------------------------------------------------------------- ②
    print()
    print("=" * 68)
    print("② 顶到分页上限的源：同样回看头部")
    print("=" * 68)
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        db = _fresh_db(td)
        cfg.db_path = str(Path(td) / "t.db")
        seed_done(db, cfg)
        # 把水位线改成「已顶到 500 页」
        db.save_watermark("dept:495", status="paused", last_page=500, rows_total=5000,
                          updated_at="2026-11-26 13:14:28")
        n0 = db.conn.execute("SELECT COUNT(*) FROM threads").fetchone()[0]
        c1 = FakeClient({1: [(99100, "顶格后新增", "2026-12-03 18:00", 1)] + OLD[:6],
                         2: OLD[6:16]}, total_page=500)
        res = ListCollector(db, c1, cfg).collect(SRC, max_pages=500, resume=True,
                                                 revisit_head=8)
        check(len(c1.calls) > 0, f"真的发了请求（{len(c1.calls)} 次）")
        check(res.get("head_new") == 1, f"捞回 1 条（实际 {res.get('head_new')}）")
        n1 = db.conn.execute("SELECT COUNT(*) FROM threads").fetchone()[0]
        check(n1 == n0 + 1, f"库里多了 1 条（{n0} → {n1}）")
        db.close()

    # ---------------------------------------------------------------- ③
    print()
    print("=" * 68)
    print("③ 没新东西时只花 1 次请求就停")
    print("=" * 68)
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        db = _fresh_db(td)
        cfg.db_path = str(Path(td) / "t.db")
        seed_done(db, cfg)
        c1 = FakeClient({1: OLD[:10], 2: OLD[10:20], 3: OLD[20:30]}, total_page=2)
        res = ListCollector(db, c1, cfg).collect(SRC, max_pages=500, resume=True,
                                                 revisit_head=8)
        check(c1.calls == [1], f"只请求了第 1 页就停（实际 {c1.calls}）")
        check(res.get("head_new") == 0, f"新入库 0 条（实际 {res.get('head_new')}）")
        db.close()

    # ---------------------------------------------------------------- ④
    print()
    print("=" * 68)
    print("④ revisit_head=0：开关仍能退回「一次都不发」")
    print("=" * 68)
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        db = _fresh_db(td)
        cfg.db_path = str(Path(td) / "t.db")
        seed_done(db, cfg)
        c1 = FakeClient({1: [(99101, "x", "2026-12-03 18:00", 0)]}, total_page=2)
        res = ListCollector(db, c1, cfg).collect(SRC, max_pages=500, resume=True,
                                                 revisit_head=0)
        check(c1.calls == [], f"没发请求（实际 {c1.calls}）")
        check(res.get("skipped") is True, "结果标了 skipped")
        db.close()

    # ---------------------------------------------------------------- ⑤
    print()
    print("=" * 68)
    print("⑤ 头部巡检不动进度字段：last_page / status 原样")
    print("=" * 68)
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        db = _fresh_db(td)
        cfg.db_path = str(Path(td) / "t.db")
        seed_done(db, cfg)
        db.save_watermark("dept:495", status="done", last_page=500, rows_total=5000,
                          rescan_rows=0, updated_at="2026-11-26 13:14:28")
        c1 = FakeClient({1: [(99102, "新增", "2026-12-03 18:00", 0)] + OLD[:6],
                         2: OLD[6:16]}, total_page=500)
        ListCollector(db, c1, cfg).collect(SRC, max_pages=500, resume=True,
                                           revisit_head=8)
        wm = db.get_watermark("dept:495")
        check(wm.get("status") == "done", f"status 仍是 done（实际 {wm.get('status')}）")
        check(int(wm.get("last_page")) == 500, f"last_page 仍是 500（实际 {wm.get('last_page')}）")
        check(int(wm.get("rows_total")) == 5001, f"rows_total 只加了 1（实际 {wm.get('rows_total')}）")
        check(int(wm.get("rescan_rows")) == 1, f"rescan_rows 记了 1（实际 {wm.get('rescan_rows')}）")
        db.close()

    # ---------------------------------------------------------------- ⑥
    print()
    print("=" * 68)
    print("⑥ 老帖回复数变大 → 标记待重采（头部巡检也要有增量语义）")
    print("=" * 68)
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        db = _fresh_db(td)
        cfg.db_path = str(Path(td) / "t.db")
        seed_done(db, cfg)
        # 老帖的正文已经采过 → detail_state=done，这样"回复数变大"才有「过时」可言
        db.conn.execute("UPDATE threads SET detail_state='done'")
        db.conn.commit()
        bumped = [(90003, "老帖3", "2026-01-01 10:00", 9)] + \
                 [r for r in OLD[:10] if r[0] != 90003]
        c1 = FakeClient({1: bumped, 2: OLD[10:20]}, total_page=2)
        ListCollector(db, c1, cfg).collect(SRC, max_pages=500, resume=True,
                                           revisit_head=8)
        row = db.conn.execute(
            "SELECT detail_state FROM threads WHERE tid=90003").fetchone()
        check(row is not None and row[0] == "stale",
              f"90003 被标成 stale（实际 {row[0] if row else None}）")
        check(any("待重采" in m for m in c1.logs), "日志里写了「待重采」")
        db.close()

    # ---------------------------------------------------------------- ⑦
    print()
    print("=" * 68)
    print("⑦ 增量入口参数：必须带 head_pages>0（否则又回到「一次都不发」）")
    print("=" * 68)
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        db = _fresh_db(td)
        cfg.db_path = str(Path(td) / "t.db")
        from msyt.webapp import increment_params       # noqa: E402  延迟导入
        p = increment_params(db, pages=500, detail_limit=0)
        lp = p["list"]
        check(lp.get("restart") is False, "列表段仍是续采（restart=False）")
        check(int(lp.get("head_pages") or 0) > 0,
              f"列表段带 head_pages={lp.get('head_pages')}（必须 >0）")
        check(lp.get("use_global") is True, "列表段仍含全站视图")
        # 源码层面也钉死：collect 的签名必须有 revisit_head，默认 >0
        import inspect
        from msyt.listpage import ListCollector as _LC
        sig = inspect.signature(_LC.collect)
        check("revisit_head" in sig.parameters, "collect() 暴露 revisit_head")
        check(int(sig.parameters["revisit_head"].default) > 0,
              f"revisit_head 默认 {sig.parameters['revisit_head'].default}（必须 >0）")
        db.close()

    print()
    print("=" * 68)
    if fails:
        print(f"失败 {len(fails)} 项：")
        for f in fails:
            print("  -", f)
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception:
        traceback.print_exc()
        raise
