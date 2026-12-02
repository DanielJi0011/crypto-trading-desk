#!/usr/bin/env python3
"""回滚线待决处理（2026-12-02 用户决定：手册修订触发回滚线先报用户、批准后才执行）。

用法：
  .venv/bin/python scripts/rollback_playbook.py --list            列出已触发回滚线、待决定的角色
  .venv/bin/python scripts/rollback_playbook.py <role> --execute  用户批准后执行回滚
  .venv/bin/python scripts/rollback_playbook.py <role> --keep     用户决定保留（观察期按保留结案）
"""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from desk import review, settings  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("role", nargs="?")
    ap.add_argument("--execute", action="store_true")
    ap.add_argument("--keep", action="store_true")
    ap.add_argument("--list", action="store_true")
    a = ap.parse_args()
    if a.list:
        out = []
        for r in review.ROLE_KEYS:
            found = review._flagged_entry(r)
            if found:
                _, cur = found
                out.append({"role": r, "version": cur["version"], "base": cur.get("baseline_hit"),
                            "post": cur.get("post_hit"),
                            "triggered_time": cur.get("rollback_triggered_time")})
        print(json.dumps(out, ensure_ascii=False, indent=1))
        return
    if not a.role or a.execute == a.keep:
        ap.error("需要 <role> 且 --execute / --keep 二选一")
    cfg = settings.load_config()
    ev = review.execute_rollback(a.role, cfg) if a.execute else review.dismiss_rollback(a.role)
    print(json.dumps(ev, ensure_ascii=False) if ev else "无待决回滚线，未做任何改动")


if __name__ == "__main__":
    main()
