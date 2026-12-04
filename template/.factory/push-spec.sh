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
#   3. 有改動才蓋 spec.json 的 updated_at。工人沒有時鐘，它寫的時間是猜的。
#   4. 只 commit specs/<feature>/。暫存區裡別的東西原樣留著。
#   5. 落後 origin 就先 rebase。衝突就停，不猜。
#   6. push。
#
# 沒有改動就什麼都不做，exit 0。派工會重跑，這一步要冪等。見 docs/factory.md 5.5.4。
#
# commit 訊息由 spec.json 組，工人不寫：「#<issue> 規格：<phase>」。
# updated_at 也由這裡蓋，工人不寫。同一個道理：工人寫的是它以為的，這裡寫的是發生的。
#
# 用法：.factory/push-spec.sh <feature>

set -euo pipefail

fail() { echo "push-spec：$*" >&2; exit 1; }

[[ $# -eq 1 ]] || fail "用法：$0 <feature>"
feature=$1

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

git push --quiet origin "HEAD:$branch"
echo "push-spec：$(git log -1 --format='%h %s') → origin/$branch"
