#!/usr/bin/env bash
#
# 規格站唯一拿得到的 git。把 specs/<feature>/ commit 並 push 到 spec/<任務編號>。
# 三道核准完（phase 是 implementing 或 done），開一個 PR 到預設分支，派工合併（腳手架 #172）。
# **整檔共用，腳手架維護。雜湊守它。**
#
# 為什麼包成一支腳本，不直接給 Bash(git:*)：
# Claude Code 的 Bash 規則只比對指令的開頭。給了 git commit，
# 工人就能 git commit -a 把別的檔案一起帶上去；給了 git push，它就能推任何分支。
# 包成一支腳本，工人能做的事就只有這支腳本做的事。那是架構層，不是 skill 層。
#
# 它做的事，依序：
#   1. 驗 <feature> 是一個目錄名，不是路徑。specs/<feature>/spec.json 要存在。
#   2. 確認在 spec/<issue> 上（派工開的 worktree），而且本機沒有還沒推的 commit。有就停。
#      design 寫出來之後，先跟別的規格比對要改的檔案（spec-overlap.py，腳手架 #223）。有重疊而還沒寫怎麼處理就停。
#   3. 有 --remove 就刪掉 ui/ 底下那幾個檔案。只准 ui/，不准別的。
#   4. 有改動才蓋 spec.json 的 updated_at。工人沒有時鐘，它寫的時間是猜的。
#   5. 只 commit specs/<feature>/，連同 ui/ 底下的畫面方案。暫存區裡別的東西原樣留著。
#   6. 落後 origin/spec/<issue> 就先 rebase。衝突就停，不猜。
#   7. 再確認一次要推的只有 specs/<feature>/。不是就停。
#   8. 再確認一次要推的那一版沒有改任何一道的 approved。改了就停。
#   9. push 到 spec/<issue>，並把 GitHub 回的「繞過了哪些規則」照實印出來。
#  10. phase 是 implementing 或 done、而這條分支還沒有開著的 PR，就開一個。沒有改動也看這一步。
#
# 第 1、2 步與第 5 步以後在 spec-git.sh，approve-spec.sh 也用同一份。
#
# 第 8 步是腳手架 #52。「approved 只有廠主能設」原本只寫在 fac-spec，是 skill 層。
# 規格站寫得了 spec.json，所以它改得到 approved。擋在這裡就是架構層：
# 它推得上去的只有這一支，而這一支不推改了核准的版本。
#
# 第 9 步是腳手架 #41。原本規格直推預設分支，繞過「要走 PR」「要過 factory-checks」「要走 merge queue」
# （廠主 2026-12-02、2026-12-10 接受）。腳手架 #172 起規格寫在 spec/<issue>，不繞過任何規則。
# 繞過的檢查照樣留著：推到分支還被回「Bypassed」，表示有人對 spec/* 加了規則，要有人決定。
#
# 第 10 步是腳手架 #172。規格在分支上寫完三道、核准完，合併一次進預設分支。
# 每推一道就直推預設分支的話，merge queue 裡的 PR 每次被踢，CI 每次補跑整套。
# PR 只碰 specs/，CI 走快速通道，幾秒鐘。不派審查站與驗證站：規格的關卡是 approved。
# 派工看到三道都核准了的規格 PR 就合併，子任務等它合併才開工 —— 它們要從預設分支讀到規格。
# 合併之後再改規格（收尾把 phase 改成 done），同一條路再開一個 PR。
#
# 沒有改動就什麼都不做，exit 0。派工會重跑，這一步要冪等。見 docs/factory.md 5.5.4。
#
# commit 訊息由 spec.json 組，工人不寫：「#<issue> 規格：<phase>」。
# updated_at 也由這裡蓋，工人不寫。同一個道理：工人寫的是它以為的，這裡寫的是發生的。
#
# --remove 是腳手架 #48。fac-spec 3.4 要規格站刪掉淘汰的畫面方案，而它拿不到 rm，
# 也不該拿到 —— 裸的 rm 什麼都刪得掉。所以刪檔也走這一支，範圍收在 specs/<feature>/ui/。
# 刪掉的檔案留在 git 歷史裡，不會真的不見。
#
# 用法：.factory/push-spec.sh <feature> [--remove <ui/ 底下的路徑>]...
#   例：.factory/push-spec.sh board --remove option-a.html --remove option-b.html

set -euo pipefail

SPEC_GIT_NAME=push-spec
. "$(dirname -- "${BASH_SOURCE[0]}")/spec-git.sh"
fail() { spec_git_fail "$@"; }

usage="用法：$0 <feature> [--remove <ui/ 底下的路徑>]..."
[[ $# -ge 1 ]] || fail "$usage"
feature=$1
shift
removes=()
while [[ $# -gt 0 ]]; do
  [[ $1 == --remove && $# -ge 2 ]] || fail "$usage"
  removes+=("$2")
  shift 2
done

spec_git_init "$feature"
[[ -f $dir/spec.json ]] || fail "找不到 $dir/spec.json"

read -r issue phase < <(python3 -c '
import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
issue, phase = d.get("issue"), d.get("phase")
if not isinstance(issue, int) or not phase:
    sys.exit("spec.json 少了 issue 或 phase。派工靠 issue 找到它，不填不推")
print(issue, phase)
' "$dir/spec.json") || exit 1
[[ -n ${issue:-} ]] || fail "spec.json 少了 issue 或 phase。派工靠 issue 找到它，不填不推"
msg="#$issue 規格：$phase"

spec_git_target "$issue"
spec_git_on_target

# 三道核准完，開 PR 到預設分支。已經開著就不開。派工合併它（腳手架 #172）。
open_pr() {
  local now pr body
  now=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1], encoding="utf-8")).get("phase", ""))' "$dir/spec.json")
  [[ $now == implementing || $now == done ]] || return 0
  git rev-parse --verify --quiet "refs/remotes/origin/$target" >/dev/null || return 0
  git merge-base --is-ancestor "origin/$target" "origin/$branch" && return 0
  pr=$(gh pr list --head "$target" --state open --json number --jq '.[0].number // empty')
  if [[ -n $pr ]]; then
    echo "push-spec：$target 的 PR #$pr 已經開著"
    return 0
  fi
  mkdir -p .factory/tmp
  body=".factory/tmp/push-spec-pr-$issue.md"
  {
    echo "規格 #$issue 的 \`$feature\`，phase \`$now\`。"
    echo
    echo "由 \`.factory/push-spec.sh\` 開的（腳手架 #172）。三道核准在 \`$dir/spec.json\`，關卡是它，不是這個 PR。"
    echo "派工看到三道都核准了就合併。不派審查站與驗證站。只碰 \`specs/\`，CI 走快速通道。"
  } > "$body"
  pr=$(gh pr create --base "$branch" --head "$target" --title "#$issue 規格：$feature" --body-file "$body") \
    || fail "推上去了，但開不了 PR。派工下一輪看到 phase 是 $now 會再叫規格站；或手動開 $target → $branch"
  echo "push-spec：開了 $pr"
}

# 跟還沒做完的規格改到同一批檔案，要先寫怎麼處理才推（腳手架 #223）。spec_git_init 剛 fetch 過。
# 排在刪方案之前：擋下來時什麼都還沒動，同一行指令可以照樣再跑。
if [[ -n $(git status --porcelain -- "$dir") ]]; then
  python3 .factory/spec-overlap.py "$feature" || fail "沒推，什麼都沒動。照上面寫那一節，再跑一次"
fi

# 刪淘汰的方案。全部驗過才動手：一個不合格就一個都不刪。
# 路徑是相對 ui/ 的。不准絕對路徑、不准 ..、不准點開頭的段 —— 只能落在 ui/ 底下。
targets=()
for r in "${removes[@]}"; do
  [[ $r =~ ^[A-Za-z0-9][A-Za-z0-9._-]*(/[A-Za-z0-9][A-Za-z0-9._-]*)*$ ]] \
    || fail "「$r」不是 ui/ 底下的路徑。只准英數、點、底線、連字號，每一段開頭要是英數"
  t="$dir/ui/$r"
  [[ -f $t && ! -L $t ]] || fail "找不到 $t，或它不是一般檔案。一個都沒刪"
  # 中間那一段是連結的話，字面上在 ui/ 底下，實際上不在。看解開之後的真實位置。
  [[ $(realpath -- "$t") == "$(realpath -- "$dir/ui")"/* ]] || fail "$t 實際上不在 $dir/ui/ 底下。一個都沒刪"
  targets+=("$t")
done
for t in "${targets[@]}"; do
  rm -- "$t"
  echo "push-spec：刪掉 $t"
done

# 先看有沒有改動，再蓋時間。反過來的話，蓋時間本身就是一個改動，重跑永遠不會是空的。
if [[ -z $(git status --porcelain -- "$dir") ]]; then
  echo "push-spec：$dir 沒有改動，不 commit"
  open_pr
  exit 0
fi

python3 -c '
import json, sys
from datetime import datetime, timezone
path = sys.argv[1]
d = json.load(open(path, encoding="utf-8"))
d["updated_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
with open(path, "w", encoding="utf-8") as f:
    json.dump(d, f, ensure_ascii=False, indent=2)
    f.write("\n")
' "$dir/spec.json"

spec_git_commit_push "$msg"
open_pr
