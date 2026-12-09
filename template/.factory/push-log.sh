#!/usr/bin/env bash
#
# 監控站唯一拿得到的 git。把 docs/factory-log.md 與 docs/reports/ commit 並 push 到預設分支。
#
# docs/reports/ 是監控報告，每 monitor.report_every_days 天一份（腳手架 #149）。
# 它跟帳本分兩個 commit 推：spec-git.sh 一次只守一個路徑。
# **整檔共用，腳手架維護。雜湊守它。**
#
# 為什麼要有它（腳手架 #59）：監控站寫了帳本，卻沒有 commit 的路。記了沒推，等於只記在
# 一台機器的工作目錄裡。外迴圈讀的是預設分支上那一份；派工的 run 看到工作目錄有改動
# 就不 pull，於是規格的核准也讀不到了。
#
# 為什麼包成一支腳本，不給 Bash(git:*)：理由跟 push-spec.sh 一樣。Bash 規則只比對開頭，
# 給了 git commit 就給了 git commit -a。這一支只推那一個檔案。
#
# 推的那一段跟 push-spec.sh 共用 spec-git.sh：在預設分支上、本機沒有別的沒推的 commit、
# 跟上 origin、要推的只有這一個檔案、繞過的規則印出來。不在接受過的兩條裡就 exit 1。
#
# **它繞過「要走 PR」。** 跟規格同一個理由：帳本只有監控站與外迴圈寫，推上去的只有這一個檔案，
# 而開 PR 等於每一輪都要人合併一次帳本 —— 那是空關卡的形狀。factory-checks 在預設分支上
# 對它補跑，見 .github/workflows/factory-checks.yml。
#
# 沒有改動就什麼都不做，exit 0。派工會重跑，這一步要冪等。
# commit 訊息由這裡組，工人不寫：「帳本：監控站 <UTC 日期>」。
#
# 用法：.factory/push-log.sh

set -euo pipefail

SPEC_GIT_NAME=push-log
SPEC_GIT_APPROVALS=0
. "$(dirname -- "${BASH_SOURCE[0]}")/spec-git.sh"

[[ $# -eq 0 ]] || spec_git_fail "用法：$0。不收參數 —— 它只推 docs/factory-log.md 與 docs/reports/"

spec_git_prepare
day=$(date -u +%Y-%m-%d)

dir="docs/factory-log.md"
[[ -f $dir && ! -L $dir ]] || spec_git_fail "找不到 $dir，或它不是一般檔案"
if [[ -z $(git status --porcelain -- "$dir") ]]; then
  echo "push-log：$dir 沒有改動，不 commit"
else
  spec_git_commit_push "帳本：監控站 $day"
fi

dir="docs/reports"
if [[ -L $dir ]]; then
  spec_git_fail "$dir 是連結，不推"
elif [[ -d $dir && -n $(git status --porcelain -- "$dir") ]]; then
  spec_git_commit_push "監控報告：$day"
else
  echo "push-log：$dir 沒有改動，不 commit"
fi
