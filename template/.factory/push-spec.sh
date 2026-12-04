#!/usr/bin/env bash
#
# 規格站唯一拿得到的 git。把 specs/<feature>/ commit 並 push 到預設分支。
# **整檔共用，腳手架維護。雜湊守它。**
#
# 為什麼包成一支腳本，不直接給 Bash(git:*)：
# Claude Code 的 Bash 規則只比對指令的開頭。給了 git commit，
# 工人就能 git commit -a 把別的檔案一起帶上去；給了 git push，它就能推任何分支。
# 包成一支腳本，工人能做的事就只有這支腳本做的事。那是架構層，不是 skill 層。
#
# 它做的事，依序：
#   1. 驗 <feature> 是一個目錄名，不是路徑。specs/<feature>/spec.json 要存在。
#   2. 確認在預設分支上，而且本機沒有還沒推的 commit。有就停 —— 不替廠主推他的東西。
#   3. 有 --remove 就刪掉 ui/ 底下那幾個檔案。只准 ui/，不准別的。
#   4. 有改動才蓋 spec.json 的 updated_at。工人沒有時鐘，它寫的時間是猜的。
#   5. 只 commit specs/<feature>/，連同 ui/ 底下的畫面方案。暫存區裡別的東西原樣留著。
#   6. 落後 origin 就先 rebase。衝突就停，不猜。
#   7. 再確認一次要推的只有 specs/<feature>/。不是就停。
#   8. push，並把 GitHub 回的「繞過了哪些規則」照實印出來。
#
# 第 8 步是腳手架 #41。推預設分支會繞過「要走 PR」與「要過 factory-checks」，
# 廠主 2026-12-02 接受了這兩條。接受不等於看不見：繞過的規則一律印出來，
# 進動作紀錄。**繞過的規則不在這兩條裡就 exit 1** —— 那時已經推上去了，
# 但派工看到非零會在任務上留言，廠主看得到。規則變多了要有人決定接不接受，不是這支腳本。
# 推上去的規格會在預設分支上補跑 factory-checks，見 .github/workflows/factory-checks.yml。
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

fail() { echo "push-spec：$*" >&2; exit 1; }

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

# 目錄名，不是路徑。不准斜線，不准以點開頭 —— 擋掉 ..、/、隱藏目錄。
[[ $feature =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]] || fail "「$feature」不是一個 feature 名。只准英數、點、底線、連字號，開頭要是英數"

here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
root=$(cd -- "$here/.." && pwd)
cd -- "$root"

dir="specs/$feature"
[[ -f $dir/spec.json ]] || fail "找不到 $dir/spec.json"

msg=$(python3 -c '
import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
issue, phase = d.get("issue"), d.get("phase")
if not isinstance(issue, int) or not phase:
    sys.exit("spec.json 少了 issue 或 phase。派工靠 issue 找到它，不填不推")
print(f"#{issue} 規格：{phase}")
' "$dir/spec.json") || exit 1

# 預設分支。origin/HEAD 沒設就問 GitHub。
branch=$(git symbolic-ref --quiet --short refs/remotes/origin/HEAD 2>/dev/null | sed 's#^origin/##' || true)
[[ -n $branch ]] || branch=$(gh repo view --json defaultBranchRef -q .defaultBranchRef.name)
[[ -n $branch ]] || fail "查不到預設分支"

current=$(git symbolic-ref --quiet --short HEAD || true)
[[ $current == "$branch" ]] || fail "現在在「${current:-detached}」，不在預設分支 $branch。停下來"

git fetch --quiet origin "$branch"

ahead=$(git rev-list --count "origin/$branch..HEAD")
[[ $ahead -eq 0 ]] || fail "本機 $branch 有 $ahead 個還沒推的 commit。那不是規格站的東西，不替廠主推。停下來"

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

git add -A -- "$dir"

# 帶路徑的 commit 只收這個目錄。暫存區裡別的東西不會跟著進去。
git commit --quiet -m "$msg" -- "$dir"

if ! git merge-base --is-ancestor "origin/$branch" HEAD; then
  # 有人在 GitHub 上先動了，例如控制台的核准。rebase 上去，保持線性歷史。
  git -c rebase.autoStash=true rebase --quiet "origin/$branch" || {
    git rebase --abort || true
    git reset --quiet --soft HEAD~1
    fail "rebase 到 origin/$branch 衝突了。$dir 的改動還在工作目錄，沒推。停下來回報"
  }
fi

# 要推的只有剛剛那一個 commit，而且只碰這個目錄。第 2 步已經擋掉本機別的 commit，
# 這裡再看一次實際的檔案清單：推的是檔案，不是 commit 數。
outside=$(git diff --name-only "origin/$branch..HEAD" | grep -v -- "^$dir/" || true)
[[ -z $outside ]] || {
  git reset --quiet --soft "origin/$branch"
  fail "要推的改動碰到 $dir/ 以外的檔案，沒推：$(echo $outside)"
}

out=$(git push --porcelain origin "HEAD:$branch" 2>&1) || {
  echo "$out" >&2
  fail "push 失敗。$dir 的 commit 留在本機，沒推上去。停下來回報"
}
echo "push-spec：$(git log -1 --format='%h %s') → origin/$branch"

# GitHub 在繞過規則時回「Bypassed rule violations」，後面一條規則一行「- ...」。
# 中間夾空的 remote: 行，行尾有空白。收到 remote: 段落結束為止。
bypassed=$(printf '%s\n' "$out" | awk '
  /Bypassed rule violation/ { on = 1; next }
  on && !/^remote:/ { on = 0 }
  on && sub(/^remote:[ \t]*-[ \t]*/, "") { sub(/[ \t]+$/, ""); print }')
if [[ -n $bypassed ]]; then
  unknown=$(printf '%s\n' "$bypassed" | grep -v -e 'must be made through a pull request' -e '^Required status check' || true)
  while IFS= read -r rule; do echo "push-spec：繞過了預設分支的規則：$rule"; done <<< "$bypassed"
  [[ -z $unknown ]] || fail "繞過的規則有廠主沒接受過的那幾條，上面列了。已經推上去了。停下來回報，讓廠主決定接不接受"
fi
