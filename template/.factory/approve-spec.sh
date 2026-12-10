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
#   2. 找規格在哪：還沒合併的 spec/<n> 分支上有 specs/<feature>/ 就是它，不然是預設分支（腳手架 #172）。
#   3. 在 .factory/tmp/ 開一個暫時的 worktree，停在那一版。不碰你的工作目錄，也不管你在哪個分支上。
#   4. 那一道要已經寫出來（generated 是 true），前面每一道都要已經核准。
#      還沒寫出來的那一道，只有走預先核准（all）才核准得了。見下面。
#   5. 已經核准了就什麼都不做，exit 0。重跑要冪等。
#   6. 只改那一道的 approved，蓋 updated_at。commit 訊息帶廠主原話與出處。
#   7. push 之前再比一次：要推的那一版只有那一道的 approved 從 false 變成 true。推到 spec/<n>，不推預設分支。
#   8. 在任務上留言：原話、出處、核准的是哪一個 commit 的那一版。
#
# 第 8 步失敗的話核准已經推上去了。exit 1 並印出要貼的內文，讓人手動補。
#
# 預先核准（腳手架 2026-12-06）：道給 all。
#   廠主說「後面的都先核准」時用。**跑之前先跟廠主說嚴重性**：還沒寫出來的就核准，
#   三道關卡上都沒有人，規格寫錯要到證據才看得到，那時候已經實作完了。廠主確認了才跑。
#   --quote 貼廠主確認的那一句原話。
#   它在 spec.json 寫 preapproved（原話、出處、時間），並把已經寫出來的那幾道設成 true。
#   之後規格站寫完一道就連 approved 一起推，三道一路寫完。push-spec.sh 只在 origin 上有 preapproved 時准它。
#   要撤回：刪掉 spec.json 的 preapproved（控制台或 GitHub 上直接改）。規格站刪不了它。
#
# 關卡設定（腳手架 #188）：派工替廠主核准時，給 --setting 代替 --quote 與 --source。
#   廠主把那一道設成自動，依據是設定，不是一句話。紀錄寫「依關卡設定」，**不寫成廠主原話**。
#   只有派工用它。在對話裡代設核准照舊要原話。
#
# 用法：.factory/approve-spec.sh <feature> <requirements|design|tasks|all> --quote <廠主原話> --source <出處>
#   例：.factory/approve-spec.sh board design --quote "design 可以" --source "Claude Code 對話，2026-12-04"
#   例：.factory/approve-spec.sh board all --quote "知道，後面都先核准" --source "Claude Code 對話，2026-12-06"
# 原話照實貼，一個字都不改。跟入口站引用廠主原話同一條。

set -euo pipefail

SPEC_GIT_NAME=approve-spec
. "$(dirname -- "${BASH_SOURCE[0]}")/spec-git.sh"
fail() { spec_git_fail "$@"; }

usage="用法：$0 <feature> <requirements|design|tasks|all> --quote <廠主原話> --source <出處>"
[[ $# -ge 2 ]] || fail "$usage"
feature=$1 stage=$2
shift 2
quote="" source="" setting=""
while [[ $# -gt 0 ]]; do
  case $1 in
    --quote)  [[ $# -ge 2 ]] || fail "$usage"; quote=$2; shift 2 ;;
    --source) [[ $# -ge 2 ]] || fail "$usage"; source=$2; shift 2 ;;
    --setting) [[ $# -ge 2 ]] || fail "$usage"; setting=$2; shift 2 ;;
    *) fail "$usage" ;;
  esac
done
[[ $stage =~ ^(requirements|design|tasks|all)$ ]] || fail "「$stage」不是一道核准。只有 requirements、design、tasks，或預先核准的 all"
if [[ -n ${setting//[[:space:]]/} ]]; then
  [[ -z $quote$source ]] || fail "--setting 不能跟 --quote、--source 一起給。依據只有一個"
else
  [[ -n ${quote//[[:space:]]/} ]] || fail "少了 --quote。代設核准一定要有廠主的原話"
  [[ -n ${source//[[:space:]]/} ]] || fail "少了 --source。原話是在哪裡說的"
fi

spec_git_init "$feature"
main_root=$root

# 規格在哪。還沒合併的 spec/* 分支優先 —— 寫到一半的規格只在那裡（腳手架 #172）。
from=""
while IFS= read -r ref; do
  [[ -n $ref ]] || continue
  git merge-base --is-ancestor "$ref" "origin/$branch" && continue
  git cat-file -e "$ref:$dir/spec.json" 2>/dev/null || continue
  from=$ref
  break
done < <(git for-each-ref --format='%(refname:short)' 'refs/remotes/origin/spec/')
[[ -n $from ]] || from="origin/$branch"

# 讀推上去的那一版來判斷，不讀工作目錄。
state=$(git show "$from:$dir/spec.json" 2>/dev/null) || fail "$from 上沒有 $dir/spec.json。還沒推上去的規格不能核准"
verdict=$(python3 - "$stage" 3<<<"$state" <<'PY'
import json, os, sys
stage = sys.argv[1]
d = json.load(os.fdopen(3, encoding="utf-8"))
a = d.get("approvals") or {}
order = ["requirements", "design", "tasks"]
if stage == "all":
    if d.get("preapproved"):
        print("already")
    elif not isinstance(d.get("issue"), int):
        sys.exit("approve-spec：spec.json 少了 issue。不知道要在哪一筆任務留紀錄")
    else:
        print(d["issue"])
    sys.exit(0)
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
  if [[ $stage == all ]]; then echo "approve-spec：$feature 已經預先核准了，不動"; else echo "approve-spec：$feature 的 $stage 已經核准了，不動"; fi
  exit 0
fi
issue=$verdict

spec_git_target "$issue"
# 在暫時的 worktree 裡改，停在基準那一版，HEAD 是 detached。推完就拿掉。
# 規格站的 worktree 可能正停在 spec/<n> 上，同一條分支不能在兩個 worktree 都 checkout。
tree="$main_root/.factory/tmp/approve-$feature-$$"
git worktree add --quiet --detach "$tree" "$base" || fail "開不了暫時的 worktree"
trap 'git -C "$main_root" worktree remove --force "$tree" 2>/dev/null || true' EXIT
SPEC_GIT_ROOT=$tree SPEC_GIT_KEEP="$main_root/.factory/tmp" SPEC_GIT_DETACHED=1
export SPEC_GIT_KEEP
cd -- "$tree"
spec_git_on_target
version=$(git log -1 --format='%h' -- "$dir")

python3 - "$dir/spec.json" "$stage" "$quote" "$source" "$setting" <<'PY'
import json, sys
from datetime import datetime, timezone
path, stage, quote, source, setting = sys.argv[1:6]
d = json.load(open(path, encoding="utf-8"))
now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
if stage == "all":
    d["preapproved"] = {"setting": setting, "at": now} if setting else {"quote": quote, "source": source, "at": now}
    for a in (d.get("approvals") or {}).values():
        if a.get("generated"):
            a["approved"] = True
else:
    d["approvals"][stage]["approved"] = True
d["updated_at"] = now
with open(path, "w", encoding="utf-8") as f:
    json.dump(d, f, ensure_ascii=False, indent=2)
    f.write("\n")
PY

what="核准 $stage"
[[ $stage != all ]] || what="預先核准，後面每一道寫完就算核准"
if [[ -n $setting ]]; then
  msg="#$issue 規格：$what（依關卡設定）

依據：$setting
核准的版本：$version"
else
  msg="#$issue 規格：$what（代設）

廠主原話：$quote
出處：$source
核准的版本：$version"
fi

spec_git_commit_push "$msg" "$stage"

body=$(mktemp)
trap 'rm -f -- "$body"; git -C "$main_root" worktree remove --force "$tree" 2>/dev/null || true' EXIT
{
  if [[ -n $setting ]]; then
    if [[ $stage == all ]]; then
      echo "**預先核准**（依關卡設定）：後面寫出來的每一道都算核准，規格站一路寫完，不再停。"
    else
      echo "**核准（依關卡設定）：\`$stage\`**"
    fi
  elif [[ $stage == all ]]; then
    echo "**預先核准**：廠主看過嚴重性之後確認。後面寫出來的每一道都算核准，規格站一路寫完，不再停。"
  else
    echo "**代設核准：\`$stage\`**"
  fi
  echo
  if [[ -z $setting ]]; then
    echo "廠主原話："
    echo
    printf '%s\n' "$quote" | sed 's/^/> /'
    echo
  fi
  echo "| | |"
  echo "|---|---|"
  if [[ -n $setting ]]; then echo "| 依據 | $setting |"; else echo "| 出處 | $source |"; fi
  echo "| 核准的版本 | $version |"
  echo "| 核准的 commit | $(git log -1 --format='%h') |"
  echo
  if [[ $stage == all ]]; then
    echo "由 \`.factory/approve-spec.sh\` 寫的。要撤回就刪掉 \`spec.json\` 的 \`preapproved\`，規格站寫完下一道就會照舊停下來。"
  else
    echo "由 \`.factory/approve-spec.sh\` 寫的。要撤回就在這裡留言，並把 \`$stage\` 的 \`generated\` 改回 \`false\`。"
  fi
} > "$body"

gh issue comment "$issue" --body-file "$body" >/dev/null || {
  cat "$body" >&2
  fail "核准已經推上去了，但留言貼不上 #$issue。把上面那段手動貼上去"
}
echo "approve-spec：#$issue 留言了"
