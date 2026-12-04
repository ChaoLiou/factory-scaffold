#!/usr/bin/env bash
#
# 代設核准。廠主不在控制台前面、在對話裡說「這一道核准」時，替他把那一道的 approved 設成 true。
# **整檔共用，腳手架維護。雜湊守它。** 規格站拿不到它：它不在 tools.json 的規格站清單上。
#
# 為什麼要一支腳本（腳手架 #52）：
# 廠主在 Claude Code 的對話裡、在手機上說核准，原本由那一個 session 臨場改 spec.json。
# 引不引原話、留不留紀錄，全看那一次。核准是關卡上的動作，它的紀錄不能看運氣。
#
# 它做的事，依序：
#   1. 驗 <feature> 與 <道>。原話與出處都要有。
#   2. 確認在預設分支上、本機沒有還沒推的 commit。跟 push-spec.sh 同一份，在 spec-git.sh。
#   3. specs/<feature>/ 在工作目錄有改動就停。廠主核准的是 GitHub 上那一版，不是本機改到一半的。
#   4. 那一道要已經寫出來（generated 是 true），前面每一道都要已經核准。
#      **還沒寫出來的不准核准。** 預先核准就是空關卡的形狀：核准的時候沒有東西可以看。
#   5. 已經核准了就什麼都不做，exit 0。重跑要冪等。
#   6. 只改那一道的 approved，蓋 updated_at。commit 訊息帶廠主原話與出處。
#   7. push 之前再比一次：要推的那一版只有那一道的 approved 從 false 變成 true。
#   8. 在任務上留言：原話、出處、核准的是哪一個 commit 的那一版。
#
# 第 8 步失敗的話核准已經推上去了。exit 1 並印出要貼的內文，讓人手動補。
#
# 用法：.factory/approve-spec.sh <feature> <requirements|design|tasks> --quote <廠主原話> --source <出處>
#   例：.factory/approve-spec.sh board design --quote "design 可以" --source "Claude Code 對話，2026-12-04"
# 原話照實貼，一個字都不改。跟入口站引用廠主原話同一條。

set -euo pipefail

SPEC_GIT_NAME=approve-spec
. "$(dirname -- "${BASH_SOURCE[0]}")/spec-git.sh"
fail() { spec_git_fail "$@"; }

usage="用法：$0 <feature> <requirements|design|tasks> --quote <廠主原話> --source <出處>"
[[ $# -ge 2 ]] || fail "$usage"
feature=$1 stage=$2
shift 2
quote="" source=""
while [[ $# -gt 0 ]]; do
  case $1 in
    --quote)  [[ $# -ge 2 ]] || fail "$usage"; quote=$2; shift 2 ;;
    --source) [[ $# -ge 2 ]] || fail "$usage"; source=$2; shift 2 ;;
    *) fail "$usage" ;;
  esac
done
[[ $stage =~ ^(requirements|design|tasks)$ ]] || fail "「$stage」不是一道核准。只有 requirements、design、tasks"
[[ -n ${quote//[[:space:]]/} ]] || fail "少了 --quote。代設核准一定要有廠主的原話"
[[ -n ${source//[[:space:]]/} ]] || fail "少了 --source。原話是在哪裡說的"

spec_git_init "$feature"

[[ -z $(git status --porcelain -- "$dir") ]] \
  || fail "$dir 在工作目錄有還沒推的改動。廠主核准的是 GitHub 上那一版。先推或先丟掉，再核准"

# 工作目錄乾淨，但可能落後 origin —— 控制台可能剛退回。讀 origin 上的那一版來判斷。
state=$(git show "origin/$branch:$dir/spec.json" 2>/dev/null) || fail "origin/$branch 上沒有 $dir/spec.json。還沒推上去的規格不能核准"
verdict=$(python3 - "$stage" 3<<<"$state" <<'PY'
import json, os, sys
stage = sys.argv[1]
d = json.load(os.fdopen(3, encoding="utf-8"))
a = d.get("approvals") or {}
order = ["requirements", "design", "tasks"]
for s in order[:order.index(stage)]:
    if not (a.get(s) or {}).get("approved"):
        sys.exit(f"approve-spec：前一道 {s} 還沒核准。一道一道來")
cur = a.get(stage) or {}
if not cur.get("generated"):
    sys.exit(f"approve-spec：{stage} 還沒寫出來。還沒寫出來的不能核准 —— 核准的時候要有東西可以看。等它推上來再核准")
if cur.get("approved"):
    print("already")
elif not isinstance(d.get("issue"), int):
    sys.exit("approve-spec：spec.json 少了 issue。不知道要在哪一筆任務留紀錄")
else:
    print(d["issue"])
PY
) || exit 1

if [[ $verdict == already ]]; then
  echo "approve-spec：$feature 的 $stage 已經核准了，不動"
  exit 0
fi
issue=$verdict

# 跟上 origin。工作目錄乾淨、本機沒有多的 commit，所以這一步只會是快轉。
git merge --quiet --ff-only "origin/$branch" || fail "跟不上 origin/$branch。停下來"
version=$(git log -1 --format='%h' -- "$dir")

python3 - "$dir/spec.json" "$stage" <<'PY'
import json, sys
from datetime import datetime, timezone
path, stage = sys.argv[1], sys.argv[2]
d = json.load(open(path, encoding="utf-8"))
d["approvals"][stage]["approved"] = True
d["updated_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
with open(path, "w", encoding="utf-8") as f:
    json.dump(d, f, ensure_ascii=False, indent=2)
    f.write("\n")
PY

msg="#$issue 規格：核准 $stage（代設）

廠主原話：$quote
出處：$source
核准的版本：$version"

spec_git_commit_push "$msg" "$stage"

body=$(mktemp)
trap 'rm -f -- "$body"' EXIT
{
  echo "**代設核准：\`$stage\`**"
  echo
  echo "廠主原話："
  echo
  printf '%s\n' "$quote" | sed 's/^/> /'
  echo
  echo "| | |"
  echo "|---|---|"
  echo "| 出處 | $source |"
  echo "| 核准的版本 | $version |"
  echo "| 核准的 commit | $(git log -1 --format='%h') |"
  echo
  echo "由 \`.factory/approve-spec.sh\` 寫的。要撤回就在這裡留言，並把 \`$stage\` 的 \`generated\` 改回 \`false\`。"
} > "$body"

gh issue comment "$issue" --body-file "$body" >/dev/null || {
  cat "$body" >&2
  fail "核准已經推上去了，但留言貼不上 #$issue。把上面那段手動貼上去"
}
echo "approve-spec：#$issue 留言了"
