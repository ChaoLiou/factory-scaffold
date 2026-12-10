# 規格的 git 那一半。push-spec.sh 與 approve-spec.sh 都 source 它，自己不跑。
# 監控站的 push-log.sh 也用它推帳本（腳手架 #59）：推的那幾道檢查只寫一份。
# **整檔共用，腳手架維護。雜湊守它。**
#
# 為什麼抽出來：幾支都要 commit 一個目錄並推上去，而推的那幾道檢查
# （在對的分支上、本機沒有別的 commit、只碰這個目錄、繞過的規則印出來）
# 一份寫錯就是一個繞過的洞。寫兩份遲早分岔。
#
# 兩種推法（腳手架 #172）：
#   預設分支   push-log.sh 推帳本。直推，繞過「要走 PR」，一天一次。
#   （不經這支）控制台與廠主的 session 推 factory.json 的關卡設定。直推，繞過「要走 PR」（腳手架 #188）。
#   規格分支   push-spec.sh 與 approve-spec.sh 推規格。推到 spec/<任務編號>，不碰預設分支。
#              三道核准完（phase 是 implementing 或 done），push-spec.sh 開一個 PR，派工合併。
#              規格不再直推預設分支：每推一次 merge queue 裡的 PR 就被踢一次，而且每次補跑整套 CI。
#
# 函式：
#   spec_git_prepare                 預設分支那一種。cd 到工廠根目錄、確認在預設分支上、fetch。設 root、branch、target、base
#   spec_git_init <feature>          規格分支那一種的開頭：驗名字、cd、fetch、設 dir 與 branch
#   spec_git_target <任務編號>         設 target=spec/<n> 與 base。base 是 origin/spec/<n>（還沒合併的話），不然是預設分支
#   spec_git_on_target               確認現在在 target 上，本機沒有別的沒推的 commit
#   spec_git_commit_push <訊息> [道]  commit dir、跟上 base、檢查、push 到 target
#
# dir 可以是一個目錄，也可以是一個檔案（push-log.sh 的 docs/factory-log.md）。
# SPEC_GIT_APPROVALS=0 跳過核准的比對 —— 只有 push-log.sh 這樣設，因為它推的不是 spec.json。
#
# 第二個參數是這一次准改的那一道核准（腳手架 #52）。
# 不給就是「任何一道的 approved 都不准變」—— push-spec.sh 走這條。
# 廠主預先核准過（base 上有 preapproved）的話，寫出來的那一道准一起變成 true。
# 給了就是「只有那一道准從 false 變成 true」—— approve-spec.sh 走這條。給 all 是預先核准。
# 比的是 base 上的那一版與要推的那一版，不是工作目錄：推上去的才算數。

spec_git_fail() { echo "${SPEC_GIT_NAME:-spec-git}：$*" >&2; exit 1; }

spec_git_root() {
  local here
  if [[ -n ${SPEC_GIT_ROOT:-} ]]; then
    root=$SPEC_GIT_ROOT
  else
    here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
    root=$(cd -- "$here/.." && pwd)
  fi
  cd -- "$root"

  # 預設分支。origin/HEAD 沒設就問 GitHub。
  branch=$(git symbolic-ref --quiet --short refs/remotes/origin/HEAD 2>/dev/null | sed 's#^origin/##' || true)
  [[ -n $branch ]] || branch=$(gh repo view --json defaultBranchRef -q .defaultBranchRef.name)
  [[ -n $branch ]] || spec_git_fail "查不到預設分支"
  # --prune：合併後刪掉的 spec/<n> 不留在本機，不然會被當成還沒合併的那一版。
  git fetch --quiet --prune origin
}

spec_git_init() {
  local feature=$1
  # 目錄名，不是路徑。不准斜線，不准以點開頭 —— 擋掉 ..、/、隱藏目錄。
  [[ $feature =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]] || spec_git_fail "「$feature」不是一個 feature 名。只准英數、點、底線、連字號，開頭要是英數"
  spec_git_root
  dir="specs/$feature"
}

spec_git_prepare() {
  local current ahead
  spec_git_root
  target=$branch
  base="origin/$branch"

  current=$(git symbolic-ref --quiet --short HEAD || true)
  [[ $current == "$branch" ]] || spec_git_fail "現在在「${current:-detached}」，不在預設分支 $branch。停下來"

  ahead=$(git rev-list --count "$base..HEAD")
  [[ $ahead -eq 0 ]] || spec_git_fail "本機 $branch 有 $ahead 個還沒推的 commit。那不是這一支該推的東西，不替廠主推。停下來"
}

# 規格分支。origin/spec/<n> 在、而且還沒合併進預設分支，它就是基準；不然從預設分支起。
# 合併了還沒刪的分支不算 —— 它比預設分支舊。
spec_git_target() {
  target="spec/$1"
  base="origin/$branch"
  if git rev-parse --verify --quiet "refs/remotes/origin/$target" >/dev/null \
      && ! git merge-base --is-ancestor "origin/$target" "origin/$branch"; then
    base="origin/$target"
  fi
}

# 規格站在派工開的 worktree 裡，停在 spec/<n>。approve-spec.sh 在自己開的暫時 worktree 裡，HEAD 是 detached。
spec_git_on_target() {
  local current ahead
  current=$(git symbolic-ref --quiet --short HEAD || true)
  if [[ -n $current || ${SPEC_GIT_DETACHED:-0} != 1 ]]; then
    [[ $current == "$target" ]] || spec_git_fail "現在在「${current:-detached}」，不在 $target。規格只在派工開的 worktree 裡寫，停下來"
  fi
  ahead=$(git rev-list --count "$base..HEAD")
  [[ $ahead -eq 0 ]] || spec_git_fail "本機 $target 有 $ahead 個還沒推的 commit。那不是這一支該推的東西。停下來"
}

# 比兩版 spec.json 的 approved。$1、$2 是 git 的 <rev>:<path>，前一版不存在就當全部 false。
# $3 是准變的那一道，空的就是一道都不准。印出不合的地方，exit 非零。
#
# 預先核准（腳手架 2026-12-06）：
#   $3 是 all —— approve-spec.sh 寫 preapproved。准它從沒有變成有，並准已經寫出來的那幾道變成 true。
#   $3 是空的而 origin 那一版已經有 preapproved —— push-spec.sh 准把寫出來的那一道一起設成 true。
#   preapproved 本身只有 all 改得動。它是廠主的確認，規格站不准寫也不准刪。
spec_git_check_approvals() {
  local before after
  before=$(git show "$1" 2>/dev/null || echo '{}')
  after=$(git show "$2")
  python3 - "$3" 3<<<"$before" 4<<<"$after" <<'PY'
import json, os, sys
allowed = sys.argv[1]
def load(fd):
    return json.load(os.fdopen(fd, encoding="utf-8"))
B, A = load(3), load(4)
def approvals(d):
    return {k: (v or {}) for k, v in (d.get("approvals") or {}).items()}
before, after = approvals(B), approvals(A)
pre_b, pre_a = B.get("preapproved"), A.get("preapproved")
bad = []
if allowed == "all":
    if pre_b or not pre_a:
        bad.append("preapproved 要從沒有變成有")
elif pre_a != pre_b:
    bad.append("preapproved 變了。它只有廠主能設")
for stage in sorted(set(before) | set(after)):
    b = bool(before.get(stage, {}).get("approved"))
    a = bool(after.get(stage, {}).get("approved"))
    gen = bool(after.get(stage, {}).get("generated"))
    if stage == allowed:
        if not a:
            bad.append(f"{stage} 要推的那一版沒有核准")
    elif a == b:
        continue
    elif not b and a and gen and (allowed == "all" or (not allowed and pre_b)):
        continue
    else:
        bad.append(f"{stage}：{b} → {a}")
if allowed and allowed != "all" and allowed not in after:
    bad.append(f"spec.json 沒有 {allowed} 這一道")
if bad:
    print("；".join(bad))
    sys.exit(1)
PY
}

# push 失敗時不留一個沒推上去的 commit 在主 checkout（腳手架 #119）。
# 留著的話本機預設分支跟 GitHub 分岔，pull --ff-only 從此失敗，主 checkout 上的站整晚讀舊檔。
# 改動存成 patch，commit 撤掉，這個目錄回到 origin 那一版。只動這個目錄，別的檔案不碰。
spec_git_unwind() {
  local patch
  mkdir -p .factory/tmp
  patch="${SPEC_GIT_KEEP:-.factory/tmp}/${SPEC_GIT_NAME:-spec-git}-unpushed-$(date -u +%Y%m%d-%H%M%S).patch"
  mkdir -p -- "$(dirname -- "$patch")"
  git format-patch --quiet --stdout "$base..HEAD" > "$patch" 2>/dev/null || true
  git reset --quiet --soft "$base"
  git restore --quiet --staged --worktree --source="$base" -- "$dir" 2>/dev/null \
    || git rm -r --quiet --cached -- "$dir" 2>/dev/null || true
  [[ -d $dir ]] && git clean -fdq -- "$dir" 2>/dev/null || true
  echo "$patch"
}

# rebase 到 origin、看檔案清單、看核准。push 之前跑一次，push 被拒、重新 fetch 之後再跑一次。
spec_git_ready() {
  local allowed=$1 outside bad
  if ! git merge-base --is-ancestor "$base" HEAD; then
    # 有人在 GitHub 上先動了，例如廠主的核准。rebase 上去，保持線性歷史。
    git -c rebase.autoStash=true rebase --quiet "$base" || {
      git rebase --abort || true
      git reset --quiet --soft HEAD~1
      spec_git_fail "rebase 到 $base 衝突了。$dir 的改動還在工作目錄，沒推。停下來回報"
    }
  fi

  # 要推的只有剛剛那一個 commit，而且只碰這個目錄。init 已經擋掉本機別的 commit，
  # 這裡再看一次實際的檔案清單：推的是檔案，不是 commit 數。
  # dir 是檔案時只准它自己，是目錄時只准它底下。
  outside=$(git diff --name-only "$base..HEAD" | awk -v d="$dir" '$0 != d && index($0, d "/") != 1' || true)
  [[ -z $outside ]] || {
    git reset --quiet --soft "$base"
    spec_git_fail "要推的改動碰到 $dir 以外的檔案，沒推：$(echo $outside)"
  }

  # 核准只有廠主能設。這裡是架構層的那一道：rebase 之後、push 之前，看實際要推的那一版。
  if [[ ${SPEC_GIT_APPROVALS:-1} != 0 ]]; then
    bad=$(spec_git_check_approvals "$base:$dir/spec.json" "HEAD:$dir/spec.json" "$allowed") || {
      git reset --quiet --soft "$base"
      if [[ -z $allowed ]]; then
        spec_git_fail "要推的那一版改了核准（$bad）。approved 只有廠主能設，沒推。改回去再跑；廠主要核准用控制台、GitHub，或 .factory/approve-spec.sh"
      fi
      spec_git_fail "核准以外的地方不對（$bad），沒推。停下來"
    }
  fi
}

spec_git_commit_push() {
  local msg=$1 allowed=${2:-} out bypassed unknown rule try=1 patch
  git add -A -- "$dir"

  # 帶路徑的 commit 只收這個目錄。暫存區裡別的東西不會跟著進去。
  git commit --quiet -m "$msg" -- "$dir"

  spec_git_ready "$allowed"

  # 被拒多半是同一刻有人推了同一條分支（合併進預設分支、廠主的核准）。跟上再推，最多三次。
  until out=$(git push --porcelain origin "HEAD:refs/heads/$target" 2>&1); do
    if [[ $try -ge 3 ]] || ! grep -qiE 'non-fast-forward|fetch first|rejected' <<< "$out"; then
      echo "$out" >&2
      patch=$(spec_git_unwind)
      spec_git_fail "push 失敗（試了 $try 次）。沒有留 commit 在本機：改動存在 $patch，$dir 回到 $base 那一版。停下來回報"
    fi
    try=$((try + 1))
    echo "${SPEC_GIT_NAME:-spec-git}：push 被拒，跟上 $target 再試（第 $try 次）" >&2
    git fetch --quiet --prune origin
    # 規格分支可能在這一刻被別人建出來（廠主的核准），基準跟著換。
    [[ $target == "$branch" ]] || spec_git_target "${target#spec/}"
    spec_git_ready "$allowed"
  done
  echo "${SPEC_GIT_NAME:-spec-git}：$(git log -1 --format='%h %s') → origin/$target"

  # GitHub 在繞過規則時回「Bypassed rule violations」，後面一條規則一行「- ...」。
  # 中間夾空的 remote: 行，行尾有空白。收到 remote: 段落結束為止。
  bypassed=$(printf '%s\n' "$out" | awk '
    /Bypassed rule violation/ { on = 1; next }
    on && !/^remote:/ { on = 0 }
    on && sub(/^remote:[ \t]*-[ \t]*/, "") { sub(/[ \t]+$/, ""); print }')
  # 接受過的三條：要走 PR、要過 factory-checks（2026-12-02）、要走 merge queue（2026-12-10，腳手架 #165）。
  # 預設分支多了新規則，回頭對一次這份清單 —— 不然每一次推都 exit 1，規格站每筆都停。
  if [[ -n $bypassed ]]; then
    unknown=$(printf '%s\n' "$bypassed" | grep -v -e 'must be made through a pull request' -e '^Required status check' -e 'must be made through the merge queue' || true)
    while IFS= read -r rule; do echo "${SPEC_GIT_NAME:-spec-git}：繞過了預設分支的規則：$rule"; done <<< "$bypassed"
    [[ -z $unknown ]] || spec_git_fail "繞過的規則有廠主沒接受過的那幾條，上面列了。已經推上去了。停下來回報，讓廠主決定接不接受"
  fi
}
