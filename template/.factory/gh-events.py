#!/usr/bin/env python3
"""監控站讀 GitHub 的唯一入口。只輸出結構化欄位。
**整檔共用，腳手架維護。雜湊守它。**

為什麼是一支腳本，不給 `gh issue list`、`gh api`（腳手架 #55）：

1. `gh api` 的 Bash 規則只比對開頭。給了 `gh api repos/` 就給了 `-X DELETE`。
2. `gh issue view --comments` 會把留言全文帶進脈絡。監控站的第一條硬規則是
   「只取結構化欄位」，而它原本只是 skill 層。這支腳本只印編號、狀態、時間、
   標籤、誰動的，**不印標題、內文、留言**。字進不來，是架構層。

它印一份 JSON：

    {
      "since": "...",
      "issues": [
        {"number", "state", "created_at", "closed_at", "labels",
         "events": [{"at", "event", "label", "actor"}],          # labeled／unlabeled／closed／reopened
         "spec":   [{"at", "phase", "approved": [...], "generated": [...]}]}  # 有規格的才有
      ]
    }

`events` 拿得到人的時間與判準落差：`fac-evidence` 貼上到合併關閉、貼上之後又退回實作。
`spec` 拿得到規格關卡上的時間：每一次 `specs/<feature>/spec.json` 的 commit 時間與那時的三道狀態。
commit 訊息不印 —— 控制台的 commit 訊息是廠主寫的字。

用法：.factory/gh-events.py [--since <YYYY-MM-DD 或 ISO 8601>]
不給 --since 就是過去七天。只列這段期間有動過的任務。
"""

import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
KEEP_EVENTS = {"labeled", "unlabeled", "closed", "reopened"}
STAGES = ("requirements", "design", "tasks")


def run(*argv: str) -> str:
    return subprocess.run(argv, cwd=ROOT, check=True, capture_output=True, text=True).stdout


def parse_since(argv) -> datetime:
    if not argv:
        return datetime.now(timezone.utc) - timedelta(days=7)
    if len(argv) != 2 or argv[0] != "--since":
        sys.exit("用法：.factory/gh-events.py [--since <YYYY-MM-DD 或 ISO 8601>]")
    try:
        t = datetime.fromisoformat(argv[1].replace("Z", "+00:00"))
    except ValueError:
        sys.exit(f"gh-events：「{argv[1]}」不是日期")
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def when(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")) if s else None


def spec_dirs() -> dict:
    """任務編號 → specs/<feature>。從 spec.json 的 issue 欄位找，不從目錄名猜。"""
    out = {}
    for p in sorted((ROOT / "specs").glob("*/spec.json")):
        try:
            n = json.loads(p.read_text(encoding="utf-8")).get("issue")
        except (OSError, ValueError):
            continue
        if isinstance(n, int):
            out[n] = p.relative_to(ROOT).as_posix()
    return out


def spec_history(path: str) -> list:
    rows = []
    for line in run("git", "log", "--reverse", "--format=%H %cI", "--", path).splitlines():
        sha, at = line.split(" ", 1)
        try:
            d = json.loads(run("git", "show", f"{sha}:{path}"))
        except (subprocess.CalledProcessError, ValueError):
            continue
        a = d.get("approvals") or {}
        rows.append({
            "at": at,
            "phase": d.get("phase"),
            "generated": [s for s in STAGES if (a.get(s) or {}).get("generated")],
            "approved": [s for s in STAGES if (a.get(s) or {}).get("approved")],
        })
    return rows


def main() -> None:
    since = parse_since(sys.argv[1:])
    repo = run("gh", "repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner").strip()
    listed = json.loads(run(
        "gh", "issue", "list", "--state", "all", "--limit", "1000",
        "--json", "number,state,createdAt,closedAt,updatedAt,labels"))
    specs = spec_dirs()

    issues = []
    for it in sorted(listed, key=lambda x: x["number"]):
        if when(it["updatedAt"]) < since:
            continue
        n = it["number"]
        raw = json.loads(run("gh", "api", "--paginate", "--slurp", f"repos/{repo}/issues/{n}/events"))
        events = [
            {
                "at": e.get("created_at"),
                "event": e.get("event"),
                "label": (e.get("label") or {}).get("name"),
                "actor": (e.get("actor") or {}).get("login"),
            }
            for page in raw for e in page
            if e.get("event") in KEEP_EVENTS
        ]
        row = {
            "number": n,
            "state": it["state"],
            "created_at": it["createdAt"],
            "closed_at": it["closedAt"],
            "labels": [l["name"] for l in it["labels"]],
            "events": events,
        }
        if n in specs:
            row["spec"] = spec_history(specs[n])
        issues.append(row)

    json.dump({"since": since.isoformat(), "issues": issues}, sys.stdout, ensure_ascii=False, indent=1)
    print()


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as e:
        sys.exit(f"gh-events：{' '.join(e.cmd[:3])} 失敗：{(e.stderr or '').strip()[:300]}")
