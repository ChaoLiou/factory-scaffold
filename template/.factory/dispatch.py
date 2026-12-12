#!/usr/bin/env python3
"""派工。讀標籤，決定下一個工人是誰。

這支程式是派工表唯一的機器可讀副本。表本身的規格在
腳手架的 docs/factory.md 5.5。改這裡要連那裡一起改。

這一份由腳手架維護。不要改 —— 改了升級會停下來回報。
要改走外迴圈：產出一個對腳手架的 PR。

它預設只印出「會派什麼」，不真的起工人。要真的派工用 run。
起工人的指令讀 .factory/factory.json 的 worker.command。
FAC_WORKER_CMD 有給的話蓋過它，沒給不用給。

用法：
    dispatch.py table                  印出派工表。不需要 GitHub
    dispatch.py plan   [<工廠目錄>]    問 GitHub，印出會派什麼
    dispatch.py run    [<工廠目錄>]    真的派

    plan 與 run 都可以加 --only <任務編號>：只看那一筆。
    廠主在對話裡點名「跑某一站」時用它，不要手動照抄派工的步驟（腳手架 #86）。
    那一筆該派哪一站、等不等核准、派過了沒，照舊由派工判，不是由點名的人判。
"""

import collections
import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime, timedelta, timezone
from pathlib import Path

# 標籤 → 載入哪一份 skill。None 表示刻意不派工。
DISPATCH = {
    None: ("fac-intake", "任務身上還沒有 fac- 標籤，task/<編號> 也沒有 PR"),
    "fac-triage": ("fac-triage", ""),
    "fac-needs-spec": ("fac-spec", "要連 specs/<feature>/spec.json 一起讀"),
    "fac-ready": ("fac-implement", "跑在隔離的 worktree"),
    "fac-in-pr": ("fac-review", "跑在乾淨 session"),
    "fac-review-clean": ("fac-verify", ""),
    "fac-review-flagged": ("fac-verify", ""),
    "fac-needs-info": (None, "待補充"),
    "fac-needs-decision": (None, "待裁決"),
    "fac-evidence": (None, "待核准：看證據，然後合併或退回"),
    "fac-wont-do": (None, "待決定：不處理，等廠主關掉任務"),
}

# 不由標籤觸發的三個。
NOT_BY_LABEL = [
    ("fac-evidence 而 PR 合併了", "fac-ship", "唯一有部署權限的那一個。派工去問 PR"),
    ("帳本量測最後一列不是今天", "fac-monitor", "從帳本算，不用排程器。一天最多起一次"),
    ("帳本的帳超過門檻天數", "fac-improve-*", "不起工人，開一筆 fac-needs-decision 提醒廠主"),
]

KIND_LABELS = {"fac-kind-bug", "fac-kind-feature", "fac-kind-copy", "fac-kind-chore"}
STATE_FILE = ".factory/dispatch-state.json"
# 工人結束之後怎麼了。跟簽名分開放：控制台讀 dispatch-state.json，那一份的格式不動。
OUTCOME_FILE = ".factory/dispatch-outcome.json"
# 這一輪派出去、還沒結束的工人，各自什麼時候開始（腳手架 #145）。
# 派工決定派那一筆就記，在準備 worktree、裝依賴之前；工人結束就拿掉，開始時間抄進 dispatch-outcome.json。
# 下游要算「已經跑了多久」讀這一份，不要讀 Docker 的容器時間，也不要讀貼標籤的時間。
RUNNING_FILE = ".factory/dispatch-running.json"
# 同一時間只准一輪派工。cron 與廠主手動跑撞在一起，同一筆會被派兩次。
LOCK_FILE = ".factory/dispatch-run.lock"
CONTRACT_FILE = ".factory/contract.json"
CHECKS_FILE = ".factory/checks.json"
FACTORY_FILE = ".factory/factory.json"
# 人要介入的五格與四個模式（腳手架 #188）。共用的。這座工廠選了什麼在 factory.json 的 dispatch.gates。
GATES_FILE = ".factory/gates.json"
GATE_IDS = ("requirements", "design", "tasks", "review", "verify")
# 沒設過 dispatch.gates 的工廠照舊：規格三道與驗證停，審查不單獨停（廠主合併時一起看）。
LEGACY_GATES = {"requirements": "stop", "design": "stop", "tasks": "stop", "review": "auto", "verify": "stop"}
ALL_STOP = {g: "stop" for g in GATE_IDS}
ALL_AUTO = {g: "auto" for g in GATE_IDS}
# 審查那一格停過的紀錄，放 dispatch-outcome.json 的這一格。同一個 head 只留言一次。
REVIEW_HOLD_KEY = "review_gate"
# 審查站的風險說明對不上 PR 的 head，派工讓它重跑過的那個 head（腳手架 #205）。同一個 head 只重跑一次。
REVIEW_REDO_KEY = "review_redo"
LEDGER = "docs/factory-log.md"

# 要在隔離的 worktree 裡跑的站。
# 規格站從腳手架 #172 起也是：規格寫在 spec/<任務編號> 分支，三道核准完開一個 PR，派工合併。
# 不再直推預設分支 —— 每推一次 merge queue 裡的 PR 就被踢一次，CI 每次補跑整套。
NEEDS_WORKTREE = {"fac-implement", "fac-spec"}
# 規格分支。push-spec.sh 與 approve-spec.sh 推到這裡，派工從這裡讀還沒合併的規格。
SPEC_BRANCH_RE = re.compile(r"^spec/(\d+)$")
# 規格 PR 停下來的理由與重排的次數，記在 dispatch-outcome.json 的這一格。
SPEC_PR_KEY = "spec_pr"

# 退回的一輪：派工把廠主的留言抄進 worktree 的這個檔案（腳手架 #100）。
# 寫在 skill 裡叫工人自己讀兩邊的留言，工人照樣只讀一邊。
REWORK_FILE = ".factory/tmp/rework.md"
# autopilot 對這一筆生效時，派工在實作站的 worktree 放這個檔案（腳手架 #167）。
# 有它，實作站遇到規格跟 code 對不上、而它有建議的選項，就照建議做、事後寫明，不停下來。
AUTOPILOT_FILE = ".factory/tmp/autopilot.md"
# 廠主把需求那一格交出去時，派工在分辨站與規格站的目錄放這個檔案（腳手架 #190）。
# 有它，有建議又好撤銷的題目照建議走、寫在任務上，不停下來問。
SUGGEST_FILE = ".factory/tmp/suggest-{n}.md"
SUGGEST_SKILLS = {"fac-triage", "fac-spec"}
# 規格拆出的一塊：派工寫明它要勾的是哪一份 tasks.md 的第幾塊（腳手架 #173）。
# skill 只說「在 tasks.md 勾掉」，工作對象本身也是一份 tasks.md 時，實作站勾了對象那份，自己那份整份漏勾。
BLOCK_FILE = ".factory/tmp/block.md"
# 子任務的標題，規格站照 fac-spec 6 開：「<feature> 第 K 塊：…」。
BLOCK_TITLE_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*) 第 (\d+) 塊")
# 實作站開 PR 之前把內文寫在這裡。PR 開不成的話，派工拿它替實作站開（腳手架 #202）。
PR_BODY_FILE = ".factory/tmp/pr-body.md"
# 實作站停下來要廠主選的時候，最後的輸出帶這個標題（fac-implement 3.1.2）。有它，派工就不替它推、不替它開 PR。
ASK_RE = re.compile(r"^#*\s*要廠主決定\s*$")
# 驗證站的預覽是好的、產品卻走不到任務寫的畫面時，最後的輸出帶這個標題（fac-verify 9.1）。有它，派工退回實作站（腳手架 #219）。
BROKEN_RE = re.compile(r"^#+\s*產品走不到任務寫的畫面\s*$")
# 證據留言裡單獨一行，整筆都沒有可操作的畫面才寫（fac-verify 3.4.1）。派工靠它認出關卡上沒有東西可看的那一筆（腳手架 #220）。
NO_SCREEN_RE = re.compile(r"^整筆沒有可操作的畫面：是\s*$", re.M)
# 替實作站推、開 PR，GitHub 暫時出錯時隔幾秒再試。factory-console #763 連試三次都失敗，隔一段時間就成功。
RESCUE_WAITS = (10, 60, 180)
# 上一輪跑到一半被砍掉、重派的那一筆，派工在工人的目錄放這個檔案（腳手架 #203）。
RESUMED_FILE = ".factory/tmp/resumed-{n}.md"
# 這兩種留言之後的，就是廠主這一輪要修的。fac-review 第 5 節與 fac-verify 第 7 節的開頭。
REWORK_MARKERS = ("## 風險說明 —", "## 證據 —")

# 驗證站要對 PR 的 head commit 錄影，不是對預設分支（fac-verify 3.1）。
# 它不寫 code，所以 worktree 停在那個 commit 上，不開分支；跑完證據搬回工廠，worktree 整個丟掉。
VERIFY_TREE = {"fac-verify"}
EVIDENCE_DIR = ".factory/evidence"

# 有 blocked-by 還開著就不派的站。分辨不用等，實作要等。
# 規格站從 design 那一道起要等：design 照當下的程式寫，讀不到還沒做出來的東西（腳手架 #152）。
# requirements 那一道不讀程式，照樣派。見 spec_reads_code。
WAIT_FOR_BLOCKERS = {"fac-implement", "fac-spec"}

# 要讀合約宣告與指令宣告的站。宣告還有佔位字串就不派（#10）。
NEEDS_DECLARATIONS = {"fac-implement", "fac-verify"}

# 工人撞到用量上限的樣子。它發生在任何副作用之前，所以重派是安全的（#6）。
# trace.py 的 LIMIT_RE 是同一條，改一邊要改另一邊（#60）。
# **只比對失敗的那一輪**（結束碼不是 0）。真的撞到上限時結果是 is_error，stream-view.py 以 1 結束；
# 成功的一輪報告裡寫到「rate limit」（講 GitHub 額度）就被當成撞上限，整座工廠停 15 分鐘（腳手架 #198）。
LIMIT_RE = re.compile(r"hit your .{0,40}limit|usage limit|rate limit", re.I)


# 工人不是自己失敗，是從外面被砍掉的：SIGHUP、SIGKILL、SIGTERM（容器裡的是 128 加上它）。
KILLED_CODES = {129, 137, 143}
# 同一筆、同一個簽名連續被砍掉幾次，就停下來等人，不再放回隊列（腳手架 #203）。
CUT_MAX = 3
# 次數記在 dispatch-outcome.json 的這一格。不是數字，控制台不讀它。
CUTS_KEY = "cuts"


def hit_limit(code: int, tail) -> bool:
    """這一輪是不是撞到用量上限。成功的一輪一律不是（腳手架 #198）。"""
    return code != 0 and any(LIMIT_RE.search(l) for l in tail)

# 撞到用量上限之後多久不起任何工人。上限是整個帳號的，不是那一筆任務的：
# 馬上重派只會在一秒內再撞一次，留下一堆空的 span（腳手架 #93）。
# factory.json 的 dispatch.limit_cooldown_minutes 有給就蓋過它。
LIMIT_COOLDOWN_MINUTES = 15

# 並行的位子最多開到幾個。設定隨時改得了，執行緒池開頭就要開夠（腳手架 #188）。
PARALLEL_MAX = 32

# 可以並行的站。實作站各在自己的 worktree，審查站只讀，
# 驗證站有自己的 verify-<n> worktree 與自己的 container，只把證據搬回工廠（腳手架 #128）。
# 規格站各在自己的 spec worktree（腳手架 #172）。
# 數量看 factory.json 的 dispatch.parallel。其他站跑在主 checkout，一次一個。
# **哪幾站能並行只看這一行。** 別的地方要講就指過來，不要再抄一份站名（腳手架 #206）。
PARALLEL_OK = {"fac-implement", "fac-review", "fac-verify", "fac-spec"}

# 接力（腳手架 #128）：一個工人結束就重排，空出的位子馬上補，不等同一批其他工人。
# 沒有工人結束時，最多隔這麼久也重排一次，看得到廠主在 GitHub 換的標籤。跟 cron 一分鐘一次同一個量。
REPLAN_SECONDS = 60
# 一次 run 最多起幾個工人。上限是保險：超過就印出來，剩下的交給下一次被叫醒。
MAX_STARTS = 50

# 同一筆任務在同一站最多起幾次，到了就停下來等廠主（腳手架 #224）。退回的也算，不管誰退回。
# 別的上限都對同一個 head 或同一個簽名，每退回一輪就換，等於重來。
# 撞到用量上限與被砍掉的不算。factory.json 的 dispatch.max_starts_per_station 有給就蓋過它。
STATION_MAX = 5
STATION_KEY = "station_starts"

# GitHub 的 REST 額度剩下少於這個數，就不派新的工人、不排新的一輪（腳手架 #180）。
# 派工、工人、控制台共用廠主帳號的額度，用光了整座工廠一起停。留給進行中的工人。
# factory.json 的 dispatch.github_min_remaining 有給就蓋過它。
GITHUB_MIN_REMAINING = 500

# 並行時寫 dispatch-state.json、dispatch-outcome.json 與印輸出要排隊。
# 可重入：finish 拿著它再呼叫 save_state。
WRITE_LOCK = threading.RLock()
# 主迴圈與工人的執行緒都會 fetch。兩個同時跑會搶 ref 的鎖，其中一個失敗。
FETCH_LOCK = threading.Lock()

# 上線站不由標籤觸發：任務停在 fac-evidence，而它的 PR 合併了（腳手架 #110）。
# 合併就是驗證關卡的點頭，所以那時候派工自己去問 PR，不等任何人換標籤。
SHIP_LABEL = "fac-evidence"
# 任務身上沒有狀態標籤時，排任務印的那一格。
NO_LABEL = "（沒有）"
# 審查站的兩種產出。審查那一格要停的話停在這裡（腳手架 #188）。
REVIEW_LABELS = ("fac-review-clean", "fac-review-flagged")
# 簽名多帶這一段，跟「還在等廠主合併」的 fac-evidence 分得開。
MERGED_MARK = "merged"

# 監控站不綁任務。run-worker.sh 照舊要一個編號，給 0（腳手架 #112）。
MONITOR_TASK = 0
# 監控與外迴圈的結果記在 dispatch-outcome.json 的這兩格。不是數字，控制台不讀它們。
MONITOR_KEY = "monitor"
IMPROVE_KEY = "improve"
IMPROVE_SKILLS = ("fac-improve-triage", "fac-improve-spec", "fac-improve-implement",
                  "fac-improve-review", "fac-improve-verify")
IMPROVE_TITLE = "派工提醒：外迴圈到期"

# autopilot：廠主看過嚴重性之後，讓派工替他過關卡（腳手架 2026-12-08）。
# 設定在 factory.json 的 dispatch.autopilot。沒有廠主原話就不生效。
AUTOPILOT_KEY = "autopilot"
# 審查站風險說明的第一行（fac-review 第 5 節）。右下角那一格 autopilot 照樣停。
QUADRANT_RE = re.compile(r"落在哪一格：\s*(好撤銷|難撤銷)\s*[×xX]\s*(小範圍|大範圍)")
RISK_HEAD = "## 風險說明 —"
EVIDENCE_HEAD = "## 證據 —"
CI_OK = {"SUCCESS", "NEUTRAL", "SKIPPED"}
# CI 紅成這幾種才是 code 的問題，退回實作站（腳手架 #166）。被取消、要人按的照舊停。
CI_RED = {"FAILURE", "TIMED_OUT", "STARTUP_FAILURE"}
# 退回時抄進任務的失敗行數上限。整份 log 抄進去，實作站讀不完，任務也看不下去。
CI_LOG_LINES = 30
# merge queue 裡的 CI 被取消、PR 被踢出來，autopilot 對同一個 head 最多自己重排幾次（腳手架 #168）。
# 取消多半是規格站或監控站直接推了預設分支，不是 code 的問題，所以不算退回。上限擋繞圈。
REQUEUE_MAX = 3
RUN_URL_RE = re.compile(r"/actions/runs/(\d+)")
LOG_TIME_RE = re.compile(r"^\d{4}-\d\d-\d\dT[\d:.]+Z ?|\x1b\[[0-9;]*m")
ERROR_LINE_RE = re.compile(r"error|fail|✗|×|expected|assert", re.I)
# head 落後 base 時 autopilot 自己 update-branch（腳手架 #125）。一次只更新一筆：
# 一起更新的話，合併第一筆之後其他的又落後，CI 白跑。另一筆卡住超過這麼久就不等它。
UPDATING_KEY = "_updating"
UPDATING_MAX_MINUTES = 60
# 從 head 往回找審過的 commit，最多走幾步。每一步都是 autopilot 自己 update-branch 出來的合併。
UPDATE_CHAIN_MAX = 5
# 預設分支開了 merge queue 的話，autopilot 把 PR 送進隊列，不自己 update-branch（腳手架 #157）。
# 一次 run 只問一次：分支規則不會在一輪裡變。
_QUEUE_CACHE = {}
IN_QUEUE_QUERY = ("query($owner:String!,$repo:String!,$n:Int!)"
                  "{repository(owner:$owner,name:$repo){pullRequest(number:$n){isInMergeQueue}}}")
# 不用 gh pr merge：有 queue 的 repo 它一律走 enablePullRequestAutoMerge，
# 而 repo 沒開 auto-merge 就被拒，送不進去（factory-console #533 實測）。
ENQUEUE_MUTATION = "mutation($id:ID!){enqueuePullRequest(input:{pullRequestId:$id}){mergeQueueEntry{position}}}"

# 跑在工廠主 checkout 的站以外的那幾站。它們各有自己的 worktree，不受主 checkout 分岔影響（腳手架 #119）。
OWN_TREE = {"fac-implement", "fac-verify", "fac-spec"}

# 工人停下來時，派工把任務換到這個標籤（腳手架 #116）。廠主回答完換回原本的標籤，簽名就不一樣，會再派。
STOPPED_LABEL = "fac-needs-decision"
# 再派一筆上一輪停下來的任務時，派工把之後的留言與現在的內文抄進工人的目錄。
ANSWER_FILE = ".factory/tmp/answer-{n}.md"
# tasks.md 的頂層塊：「- [ ] 1. <Boundary>」。子項目是「1.1」，不算（fac-spec 5）。
BLOCK_RE = re.compile(r"^- \[[ xX]\] (\d+)\. ", re.M)

# 貼回任務的工人輸出，最多幾行。
TAIL_LINES = 40

# 工人被擋下的動作，run-worker.sh 一個一行印成這個樣子（5.5.5.6）。
BLOCKED_PREFIX = "fac-blocked: "

# 工廠回饋的本地佇列（腳手架 #138）。這台機器上的事，不進版本控制。
FEEDBACK_FILE = ".factory/feedback.json"
# 工人最後的輸出裡那一段的標題，與每一條的四種。每一份 fac-* skill 的「工廠回饋」那一節寫同一個形狀。
FEEDBACK_HEAD_RE = re.compile(r"^#*\s*工廠回饋\s*$")
FEEDBACK_ITEM_RE = re.compile(r"^[-*]\s*(缺|不符|重複|衝突)\s*[：:]\s*(.+)$")
# 佇列最多留幾條、一條記幾個任務與 commit。舊的先丟。
FEEDBACK_MAX = 300
FEEDBACK_KEEP = 10


def die(msg):
    raise SystemExit(msg)


def print_table():
    print("標籤 → skill\n")
    for label, (skill, note) in DISPATCH.items():
        name = label or "（沒有 fac- 標籤）"
        if skill is None:
            print(f"  {name:22} 不派工。{note}")
        else:
            print(f"  {name:22} {skill:14} {note}")
    print("\n不由標籤觸發：\n")
    for trigger, skill, note in NOT_BY_LABEL:
        print(f"  {trigger:22} {skill:14} {note}")
    print("\n那四個不派工的標籤就是關卡的實作。人不出手，任務就不動。")


def gh(args, cwd):
    if not shutil.which("gh"):
        die("需要 gh。沒有它就問不到標籤。")
    done = subprocess.run(
        ["gh", *args], cwd=cwd, capture_output=True, text=True
    )
    if done.returncode != 0:
        die(f"gh {' '.join(args)} 失敗：\n{done.stderr.strip()}")
    return json.loads(done.stdout or "[]")


def rate_limits(factory: Path):
    """GitHub 的 REST 與 GraphQL 額度：剩多少、上限、幾點重置（epoch 秒）。讀不到回 None。

    `gh api rate_limit` 本身不算額度。"""
    done = subprocess.run(["gh", "api", "rate_limit"], cwd=factory, capture_output=True, text=True)
    if done.returncode != 0:
        return None
    try:
        res = json.loads(done.stdout)["resources"]
    except (ValueError, KeyError, TypeError):
        return None
    out = {}
    for name, word in (("core", "rest"), ("graphql", "graphql")):
        r = res.get(name) or {}
        if r.get("remaining") is not None:
            out[word] = {"remaining": r.get("remaining"), "limit": r.get("limit"), "reset": r.get("reset")}
    return out or None


def github_budget(factory: Path, conf, quota="讀"):
    """GitHub 額度夠不夠排下一輪。夠就回 None，不夠回一句給人看的話（腳手架 #180）。

    quota 是 rate_limits 讀到的那一份；沒給就自己讀。讀不到就當成夠：不要因為這一支失敗就停掉整座工廠。"""
    floor = int((conf.get("dispatch") or {}).get("github_min_remaining", GITHUB_MIN_REMAINING))
    if quota == "讀":
        quota = rate_limits(factory)
    for name, word in (("rest", "REST"), ("graphql", "GraphQL")):
        r = (quota or {}).get(name) or {}
        left = r.get("remaining")
        if left is None or left >= floor:
            continue
        at = datetime.fromtimestamp(int(r.get("reset") or 0)).strftime("%H:%M")
        return f"GitHub {word} 額度剩 {left}（門檻 {floor}），{at} 重置"
    return None


# 每一次排任務記一行的本機紀錄（腳手架 #199）。控制台畫時間軸用：額度怎麼變、什麼時候停派、為什麼，
# 還有這台機器多擠（腳手架 #207）。
# 一行一個 JSON，只有數字與固定的幾種原因，不放任務內文。不進版本控制。
ROUNDS_FILE = ".factory/dispatch-rounds.jsonl"
# 留幾天。factory.json 的 dispatch.round_log_days 有給就蓋過它。一分鐘一行，30 天約 4 萬行、20 MB 以內。
ROUND_LOG_DAYS = 30
# 停派的原因。固定這幾種，控制台照它分顏色。
HALT_REASONS = {
    "github-quota": "GitHub 額度低於門檻",
    "usage-limit": "撞到用量上限，冷卻中",
    "code-changed": "dispatch.py 換了新版，等手上的工人結束",
    "max-starts": "這一次 run 起的工人到上限了",
    "docker-down": "Docker 連不到，工人起不來",
}


# 上一次量 CPU 時的累計值。兩次相減才是這段時間的平均，瞬間值跳動太大（腳手架 #207）。
CPU_LAST = None
# 兩次至少隔幾秒才算得準。這個行程的第一次沒有上一筆，就等這麼久量一次。
CPU_MIN_SECONDS = 1.0


def cpu_counters():
    """開機到現在的累計：(時刻, 忙碌的 tick, 全部的 tick, 有工作在等 CPU 的微秒)。最後一格讀不到是 None。"""
    with open("/proc/stat", encoding="ascii") as f:
        # user nice system idle iowait irq softirq steal。後面的 guest 已經算在 user 裡。
        ticks = [int(x) for x in f.readline().split()[1:9]]
    waited = None
    try:
        with open("/proc/pressure/cpu", encoding="ascii") as f:
            waited = int(f.readline().rsplit("total=", 1)[1])
    except (OSError, ValueError, IndexError):
        pass  # 有的核心沒開這一項
    return time.monotonic(), sum(ticks) - ticks[3] - ticks[4], sum(ticks), waited


def cpu_load():
    """上一次量到現在，CPU 平均忙幾成、有幾成的時間有工作在等。0 到 1。讀不到回 None。"""
    global CPU_LAST
    try:
        before = CPU_LAST or cpu_counters()
        short = CPU_MIN_SECONDS - (time.monotonic() - before[0])
        if short > 0:
            time.sleep(short)
        now = CPU_LAST = cpu_counters()
    except (OSError, ValueError, IndexError):
        return None
    seconds, busy, total = (now[i] - before[i] for i in range(3))
    if total <= 0:
        return None
    ratio = lambda x: round(min(1.0, max(0.0, x)), 3)
    waited = None if now[3] is None or before[3] is None else ratio((now[3] - before[3]) / 1e6 / seconds)
    return {"threads": os.cpu_count(), "busy": ratio(busy / total), "wait": waited, "seconds": round(seconds)}


def memory_use():
    """記憶體已用與總量，位元組。已用是總量減掉還能用的，快取不算已用。讀不到回 None。"""
    try:
        with open("/proc/meminfo", encoding="ascii") as f:
            kb = {k: int(v.split()[0]) for k, v in (l.split(":", 1) for l in f)}
        return {"used": (kb["MemTotal"] - kb["MemAvailable"]) * 1024, "total": kb["MemTotal"] * 1024}
    except (OSError, ValueError, KeyError, IndexError):
        return None


def log_round(factory: Path, quota, running: int, started: int, halt=None):
    """記一行。寫不成不影響派工。"""
    assert halt is None or halt in HALT_REASONS, halt
    line = {"at": now_utc(), "github": quota, "running": running, "started": started, "halt": halt,
            "machine": {"cpu": cpu_load(), "memory": memory_use()}}
    try:
        with open(factory / ROUNDS_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(line, ensure_ascii=False) + "\n")
    except OSError as e:
        print(f"紀錄   {ROUNDS_FILE} 寫不了：{e}")


def trim_rounds(factory: Path, conf):
    """丟掉超過保留天數的那幾行。只讀第一行判斷要不要動，平常不花力氣。"""
    days = (conf.get("dispatch") or {}).get("round_log_days", ROUND_LOG_DAYS)
    path = factory / ROUNDS_FILE
    try:
        days = float(days)
        with open(path, encoding="utf-8") as f:
            first = json.loads(f.readline() or "{}").get("at", "")
    except (OSError, ValueError, TypeError, AttributeError):
        return
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    if not first or first >= cutoff:
        return
    keep = []
    with open(path, encoding="utf-8") as f:
        for l in f:
            try:
                if json.loads(l).get("at", "") >= cutoff:
                    keep.append(l)
            except ValueError:
                continue
    tmp = path.with_suffix(".tmp")
    tmp.write_text("".join(keep), encoding="utf-8")
    tmp.replace(path)


def status_label(labels):
    """一筆任務同時只准帶一個狀態標籤。兩個就停下來。"""
    found = [
        n
        for n in labels
        if n.startswith("fac-") and n not in KIND_LABELS and n in DISPATCH
    ]
    if len(found) > 1:
        return "衝突:" + ",".join(sorted(found))
    return found[0] if found else None


# 這一次排任務時，每一筆開著的任務帶哪些標籤。算關卡時找主任務的標籤用，不再多問一次 GitHub。
_OPEN_LABELS = {}
# 任務 → 主任務的編號，0 是沒有。排任務時一起讀，不再一筆一筆問。
_PARENTS = {}


def plan(factory: Path):
    issues = gh(
        ["issue", "list", "--state", "open", "--limit", "200",
         "--json", "number,title,labels,parent"],
        factory,
    )
    _OPEN_LABELS.clear()
    _OPEN_LABELS.update({i["number"]: [l["name"] for l in i["labels"]] for i in issues})
    _PARENTS.update({i["number"]: (i.get("parent") or {}).get("number", 0) for i in issues if "parent" in i})
    jobs = []
    for issue in issues:
        label = status_label([l["name"] for l in issue["labels"]])
        if label and label.startswith("衝突:"):
            jobs.append((issue["number"], label, None, "兩個狀態標籤。停下來，不要猜", []))
            continue
        skill, note = DISPATCH[label]
        jobs.append((issue["number"], label or NO_LABEL, skill, note,
                     [l["name"] for l in issue["labels"]]))
    return jobs


def load_factory(factory: Path):
    """讀工廠宣告。缺了就停下來，不要猜。"""
    path = factory / FACTORY_FILE
    if not path.is_file():
        die(f"找不到 {FACTORY_FILE}。那一份宣告「這座工廠怎麼跑」，少了它派不了工。")
    d = json.loads(path.read_text(encoding="utf-8"))
    cmd = (d.get("worker") or {}).get("command") or ""
    if not cmd or cmd.startswith("{{"):
        die("factory.json 的 worker.command 還沒填。\n"
            "建廠第 4 站該填它。見腳手架的 docs/factory-setup.md 第 3 節的驗收清單。")
    return d


def fresh_conf(factory: Path, conf):
    """每次排任務之前重讀 factory.json 的 dispatch（腳手架 #188）。接力跑很久，開頭讀的那一份會舊。

    讀 fetch 下來的預設分支那一版，不讀工作目錄：主 checkout 上有工人時這一輪不 pull。
    廠主在本機改了還沒 commit 的話照舊讀本機的，那是他正在試的。
    只換 dispatch。worker 與 isolation 要跟磁碟上的腳本同一版。
    讀到壞的就沿用手上那一份並印出來，不要整座停掉。"""
    if git(["diff", "--quiet", "HEAD", "--", FACTORY_FILE], factory, check=False).returncode == 0:
        shown = git(["show", f"origin/{default_branch(factory)}:{FACTORY_FILE}"], factory, check=False)
        text = shown.stdout if shown.returncode == 0 else None
    else:
        text = None
    try:
        if text is None:
            text = (factory / FACTORY_FILE).read_text(encoding="utf-8")
        d = json.loads(text).get("dispatch")
        if not isinstance(d, dict):
            raise ValueError("沒有 dispatch")
        new = {**conf, "dispatch": d}
        problem = dispatch_problem(d)
        if problem:
            raise ValueError(problem)
    except (OSError, ValueError, AttributeError) as e:
        print(f"設定   factory.json 的 dispatch 讀不了：{e}。沿用上一份")
        return conf
    if d != conf.get("dispatch"):
        print("設定   factory.json 的 dispatch 變了。這一次排任務起用新的，在跑的工人不受影響")
    return new


def dispatch_problem(d):
    """dispatch 裡隨時會被改的那兩格寫壞了沒有。沒有回 None。"""
    n = d.get("parallel", 1)
    if isinstance(n, bool) or not isinstance(n, int) or n < 1:
        return f"parallel 要是 1 以上的整數，現在是 {n!r}"
    return gates_problem(d.get("gates"))


def gates_problem(gates):
    if gates is None:
        return None
    if not isinstance(gates, dict):
        return "gates 要是一格一個值的物件"
    odd = [k for k in gates if k not in GATE_IDS and k != "note"]
    if odd:
        return f"gates 有不認得的格子：{'、'.join(odd)}"
    bad = [g for g in GATE_IDS if gates.get(g, "stop") not in ("stop", "auto")]
    if bad:
        return f"gates 的 {'、'.join(bad)} 只能是 stop 或 auto"
    return None


def worker_argv(template: str, skill: str, task: int):
    """把宣告裡的指令樣板展開。{skill} 與 {task} 是它的兩個洞。"""
    if "{skill}" not in template:
        die("worker.command 裡沒有 {skill}。那樣起來的工人不知道自己是哪一站。")
    return [
        part.replace("{skill}", skill).replace("{task}", str(task))
        for part in template.split()
    ]


def ledger_last_day(factory: Path, section: str):
    """工廠帳本某一節最後一列的日期。排程不是服務，帳本就是那個時鐘。

    監控看「量測」，外迴圈看「帳」。不分節的話，監控每天記一列，外迴圈永遠不到期。
    帳本沒有那一節（舊的格式）就看整份。"""
    path = factory / LEDGER
    if not path.is_file():
        return None
    days, everywhere, current = [], [], ""
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("## "):
            current = line[3:].strip()
            continue
        m = re.match(r"\|\s*(20\d\d-\d\d-\d\d)\b", line)
        if not m:
            continue
        everywhere.append(m.group(1))
        if current == section:
            days.append(m.group(1))
    has_section = any(l.strip() == f"## {section}"
                      for l in path.read_text(encoding="utf-8").splitlines())
    pool = days if has_section else everywhere
    return max(pool) if pool else None


def today():
    # 帳本的日期一律 UTC（腳手架 #178）。工人在 container 裡是 UTC，派工用主機本地時間的話，
    # UTC+8 的工廠在 00:00 到 08:00 跑的監控寫的是前一天，派工判成沒寫帳本。
    return datetime.now(timezone.utc).date()


def due(factory: Path, conf, outcomes):
    """該不該跑監控與外迴圈。算出來的，不是排程器叫的。回 (監控, 外迴圈)，不到期的是 None。"""
    from datetime import date
    every = (conf.get("dispatch") or {}).get("improve_every_days", 7)
    monitor = improve = None
    last = ledger_last_day(factory, "量測")
    if last is None:
        monitor = "監控（帳本的量測還是空的，所以第一輪就該跑）"
    else:
        gap = (today() - date.fromisoformat(last)).days
        if gap >= 1:
            monitor = f"監控（帳本量測最後一列是 {last}，{gap} 天前）"
    # 外迴圈的時鐘是帳的最後一列，或派工上一次提醒的那一天，取晚的。
    # 廠主跑完外迴圈卻沒有東西要改的話帳不會多一列，只看帳會每一輪都提醒。
    marks = [d for d in (ledger_last_day(factory, "帳"),
                         (outcomes.get(IMPROVE_KEY) or {}).get("day")) if d]
    last = max(marks) if marks else None
    gap = (today() - date.fromisoformat(last)).days if last else None
    if gap is None or gap >= every:
        since = f"距今 {gap} 天" if gap is not None else "帳還是空的"
        improve = f"外迴圈（{since}，門檻 {every}）"
    return monitor, improve


def load_state(factory: Path):
    path = factory / STATE_FILE
    if path.is_file():
        return json.loads(path.read_text(encoding="utf-8"))
    return {}


def save_state(factory: Path, state):
    save_json(factory, STATE_FILE, state)


def load_json(factory: Path, name: str):
    path = factory / name
    if path.is_file():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            return {}
    return {}


def save_json(factory: Path, name: str, data):
    # 主迴圈與工人的執行緒都會寫。先複製一份再寫，寫的時候上鎖（腳手架 #128）。
    with WRITE_LOCK:
        # 先寫旁邊再換過去。寫到一半斷電的話，原本那一份還在（腳手架 #203）。
        path = factory / name
        tmp = factory / ".factory" / "tmp" / (path.name + ".tmp")
        tmp.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(
            json.dumps(dict(data), ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        os.replace(tmp, path)


def now_utc():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def mark_started(factory: Path, key: str, skill: str, sig=None):
    """派工決定派這一筆：記下開始時間（腳手架 #145）。回那個時間。"""
    started = now_utc()
    with WRITE_LOCK:
        running = load_json(factory, RUNNING_FILE)
        running[key] = {"skill": skill, "signature": sig, "started": started}
        save_json(factory, RUNNING_FILE, running)
    return started


def mark_done(factory: Path, key: str):
    """這一筆不跑了（結束、或準備失敗沒起來）：拿掉，回它的開始時間。"""
    with WRITE_LOCK:
        running = load_json(factory, RUNNING_FILE)
        rec = running.pop(key, None) or {}
        save_json(factory, RUNNING_FILE, running)
    return rec.get("started")


def note_pid(factory: Path, key: str, pid: int):
    """記下工人的行程。派工被砍掉而工人還活著的話，下一輪靠它認出來（腳手架 #203）。"""
    with WRITE_LOCK:
        running = load_json(factory, RUNNING_FILE)
        if key in running:
            running[key]["pid"] = pid
            save_json(factory, RUNNING_FILE, running)


def container_skills(conf):
    """跑在 container 裡的站。沒有映像就一站都不算。"""
    c = (conf.get("worker") or {}).get("container") or {}
    return set(c.get("skills") or []) if c.get("image") else set()


def docker_down(conf):
    """有站要跑在 container 而 Docker 連不到，回一句原因。連得到、或用不到就回 None（腳手架 #203）。

    開機後 cron 可能比 Docker 先好。不先看的話工人起不來，記成失敗，要人出手，而工人沒有錯。"""
    if not container_skills(conf):
        return None
    try:
        done = subprocess.run(["docker", "version", "--format", "{{.Server.Version}}"],
                              capture_output=True, text=True, timeout=20)
    except OSError as e:
        return f"起不了 docker：{e}"
    except subprocess.TimeoutExpired:
        return "Docker 20 秒沒回應"
    if done.returncode == 0:
        return None
    return f"Docker 連不到：{(done.stderr or '').strip()[-160:]}"


def still_alive(factory: Path, conf, key: str, rec) -> bool:
    """上一輪留下的這一筆，工人是不是還在跑。

    只有派工被砍掉、機器沒重開時才會。行程編號會被重用，所以連指令裡的 skill 一起比。"""
    skill = rec.get("skill") or ""
    if rec.get("pid"):
        try:
            done = subprocess.run(["ps", "-ww", "-o", "command=", "-p", str(rec["pid"])],
                                  capture_output=True, text=True)
            if done.returncode == 0 and skill and skill in done.stdout:
                return True
        except OSError:
            pass
    if skill in container_skills(conf):
        # 起 container 的那個行程死了，container 可能還在。標籤是 run-worker.sh 範本貼的。
        task = MONITOR_TASK if key == MONITOR_KEY else key
        done = subprocess.run(["docker", "ps", "-q", "--filter", f"label=fac.skill={skill}",
                               "--filter", f"label=fac.task={task}", "--filter", f"volume={factory}"],
                              capture_output=True, text=True)
        return done.returncode == 0 and bool(done.stdout.strip())
    return False


def station_of(skill: str, spec):
    """次數算在哪一格。規格站每一道各自算：一筆正常就要起好幾次（腳手架 #224）。"""
    if skill != "fac-spec":
        return skill
    if (spec or {}).get("phase") in ("implementing", "done"):
        return f"{skill} 收尾"
    approvals = (spec or {}).get("approvals") or {}
    stage = next((s for s in SPEC_STAGES if not (approvals.get(s) or {}).get("approved")), "拆子任務")
    return f"{skill} {stage}"


def station_max(conf) -> int:
    try:
        return max(1, int((conf.get("dispatch") or {}).get("max_starts_per_station", STATION_MAX)))
    except (TypeError, ValueError):
        return STATION_MAX


def station_starts(outcomes, key: str, station: str):
    return ((outcomes.get(STATION_KEY) or {}).get(key) or {}).get(station) or []


def count_start(outcomes, key: str, station: str, skill: str):
    """起工人之前記一次，帶為什麼起。呼叫端拿著 WRITE_LOCK，自己存檔。"""
    rows = outcomes.setdefault(STATION_KEY, {}).setdefault(key, {}).setdefault(station, [])
    last = outcomes.get(key) or {}
    back = ((outcomes.get(AUTOPILOT_KEY) or {}).get(key) or {}).pop("back", None) if skill == "fac-implement" else None
    if back:
        why = f"派工退回：{back}"
    elif not rows:
        why = "第一次"
    elif last.get("result") == "stopped":
        why = "停下來，回答之後再派"
    elif last.get("result") == "failed":
        why = "失敗之後再派"
    elif last.get("result") == "redo":
        why = "風險說明對不上 PR 的 head，重跑"
    elif skill in ("fac-implement", "fac-spec"):
        why = "退回，理由在任務的留言"
    else:
        why = "又走到這一站"
    rows.append({"at": now_utc(), "why": why})


def uncount_start(outcomes, key: str):
    """最後起的那一次不算：撞到用量上限或被砍掉。沒有做完任何事，不是繞圈。呼叫端拿著 WRITE_LOCK。"""
    stations = (outcomes.get(STATION_KEY) or {}).get(key) or {}
    # 一筆任務同時只有一個工人，所以沒有結果、時間最晚的那一列就是它。
    open_rows = [rows for rows in stations.values() if rows and "result" not in rows[-1]]
    if open_rows:
        max(open_rows, key=lambda rows: rows[-1].get("at", "")).pop()


RESULT_WORDS = {"advanced": "往前了", "stopped": "停下來", "failed": "失敗", "reworked": "退回實作站",
                "redo": "要重跑", "no-commit": "沒有新 commit"}


def station_full(factory: Path, state, outcomes, number: int, label: str, station: str, most: int):
    """這一站起滿了：換成 fac-needs-decision，留言列出每一次（腳手架 #224）。換不了標籤就下一次重排再試。

    計數在這裡歸零。廠主回答完換回去就是重新開始算，不歸零的話馬上又停。"""
    key = str(number)
    if not to_decision(factory, number, label):
        print("       換不了標籤。下一次重排再試")
        return
    with WRITE_LOCK:
        rows = station_starts(outcomes, key, station)
        table = "\n".join(f"| {i} | {r.get('at', '')} | {r.get('why', '')} | {RESULT_WORDS.get(r.get('result'), '不知道')} |"
                          for i, r in enumerate(rows, 1))
        ((outcomes.get(STATION_KEY) or {}).get(key) or {}).pop(station, None)
        # 記成停下來：換回去再派時，write_answers 才會把廠主的回答抄給工人。
        outcomes[key] = {**(outcomes.get(key) or {}), "result": "stopped", "at": now_utc()}
        state[key] = STOPPED_LABEL
        save_json(factory, OUTCOME_FILE, outcomes)
        save_state(factory, state)
    tmp = factory / ".factory" / "tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    path = tmp / f"dispatch-{number}.md"
    path.write_text(
        f"派工：這一筆在同一站（`{station}`）起過 {len(rows)} 次了，停下來等你。\n\n"
        f"上限是 {most} 次，退回的也算。再派多半只是繞圈（腳手架 #224）。\n\n"
        f"| 次 | 開始（UTC） | 為什麼起 | 結果 |\n|---|---|---|---|\n{table}\n\n"
        f"任務換成了 `{STOPPED_LABEL}`。看是需求寫得不夠清楚、還是該拆小，**寫在這則之後的留言，或直接改內文**，"
        f"然後把標籤換回 `{label}`。換回去之後重新從 0 算。\n", encoding="utf-8")
    subprocess.run(["gh", "issue", "comment", key, "--body-file", str(path)],
                   cwd=factory, capture_output=True, text=True)


def cut_off(factory: Path, state, outcomes, key: str, skill: str, sig, tail=()):
    """工人跑到一半被砍掉。撤掉簽名讓它重派，回 "cut"（腳手架 #203）。

    同一個簽名連續第 CUT_MAX 次就不放回去，換成 fac-needs-decision 等人，回 "stopped"：
    每一次都斷在同一個地方的話，再派只是繞圈。"""
    with WRITE_LOCK:
        uncount_start(outcomes, key)
        cuts = outcomes.setdefault(CUTS_KEY, {})
        rec = cuts.get(key) or {}
        count = rec.get("count", 0) + 1 if rec.get("signature") == sig else 1
        if count < CUT_MAX:
            cuts[key] = {"signature": sig, "skill": skill, "count": count, "at": now_utc()}
            state.pop(key, None)
            save_json(factory, OUTCOME_FILE, outcomes)
            save_state(factory, state)
            return "cut"
        cuts.pop(key, None)
    moved = to_decision(factory, int(key), sig)
    with WRITE_LOCK:
        # 換不了標籤就留著簽名，不再派，plan 印「要人出手」。
        state[key] = STOPPED_LABEL if moved else sig
        save_state(factory, state)
        save_json(factory, OUTCOME_FILE, outcomes)
    report(factory, int(key), skill, "cut", 0, tail, [], moved)
    return "stopped"


def recover(factory: Path, state, outcomes):
    """拿到鎖之後、清掉 dispatch-running.json 之前：裡面還在的每一筆都是被腰斬的（腳手架 #203）。

    起工人之前就記了簽名（5.5.4），而行程被砍掉就沒有人寫結果。不放回去的話，
    那一筆每一輪都印「已經派過了」，沒有失敗留言，也沒有提醒。
    簽名跟記下的不一樣，就是還沒起工人，或結果已經寫了，不用動。監控站沒有結果，自己會再起。"""
    back, held = [], []
    for key, rec in load_json(factory, RUNNING_FILE).items():
        sig = rec.get("signature") if isinstance(rec, dict) else None
        if not key.isdigit() or not sig or state.get(key) != sig:
            continue
        skill = rec.get("skill") or ""
        if cut_off(factory, state, outcomes, key, skill, sig) == "cut":
            back.append(f"#{key} {skill}")
        else:
            held.append(f"#{key} {skill}")
            outcomes[key] = {"signature": sig, "skill": skill, "result": "stopped", "exit": None,
                             "blocked": 0, "started": rec.get("started"), "at": now_utc()}
            save_json(factory, OUTCOME_FILE, outcomes)
    if back:
        print(f"復原   上一輪派工被砍掉了。放回隊列：{'、'.join(back)}")
    if held:
        print(f"復原   連續 {CUT_MAX} 次跑到一半被砍掉，不再重派，等人看：{'、'.join(held)}")
    save_json(factory, RUNNING_FILE, {})


def write_resumed(cwd: Path, number: int, skill: str, sig, outcomes):
    """重派被腰斬的那一筆：告訴工人上一輪可能做到一半（腳手架 #203）。不是就拿掉舊的那一份。"""
    path = cwd / RESUMED_FILE.format(n=number)
    rec = (outcomes.get(CUTS_KEY) or {}).get(str(number)) or {}
    if rec.get("signature") != sig:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"# #{number} 上一輪跑到一半被砍掉了\n\n"
        f"派工寫的（腳手架 #203）。上一個 `{skill}` 的工人沒有跑完：機器重開，或行程被砍掉。"
        f"它不是自己失敗的。這是連續第 {rec['count']} 次，時間是 {rec['at']}（UTC）。\n\n"
        "**它可能已經做了一部分，而且做了的留在 GitHub 上。** 動手之前先照你那份 skill 的"
        "「上一輪斷在一半」查做到哪，做過的不要再做一次。\n", encoding="utf-8")
    print(f"       上一輪跑到一半被砍掉了，寫了 {RESUMED_FILE.format(n=number)}")


def fetch(factory: Path) -> bool:
    """跟上 GitHub。--prune：合併後刪掉的 spec/<n> 不留下來，不然派工會讀到舊的規格（腳手架 #172）。"""
    with FETCH_LOCK:
        return git(["fetch", "-q", "--prune", "origin"], factory, check=False).returncode == 0


def lock(factory: Path):
    """同一時間只准一輪。拿不到就回 None，呼叫端安靜地結束 —— cron 下一輪會再來。"""
    path = factory / LOCK_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    f = open(path, "w")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        f.close()
        return None
    f.write(str(os.getpid()))
    f.flush()
    return f


def sync(factory: Path, pull: bool, busy: str = ""):
    """派工讀工作目錄的 spec.json，而核准落在 GitHub。先跟上，不然看不到核准（#2）。

    工作目錄有改動就不 pull，印出來。那些改動是廠主的，不替他處理。
    回 False 表示主 checkout 跟 GitHub 分岔了：跑在主 checkout 的站這一輪不派（腳手架 #119）。
    busy 是 run 因為主 checkout 有工人而不 pull 時，那個工人是誰（腳手架 #185）。"""
    if not fetch(factory):
        print("同步   fetch 失敗。讀到的 spec.json 可能是舊的")
        return True
    behind = git(["rev-list", "--count", "HEAD..@{upstream}"], factory, check=False)
    n = int(behind.stdout.strip() or 0) if behind.returncode == 0 else 0
    ahead = git(["rev-list", "--count", "@{upstream}..HEAD"], factory, check=False)
    m = int(ahead.stdout.strip() or 0) if ahead.returncode == 0 else 0
    if n and m:
        # 本機有沒推上去的 commit，GitHub 又往前了。pull --ff-only 永遠失敗，
        # 照舊派的話主 checkout 上的站整晚讀舊檔（腳手架 #119）。
        log = git(["log", "--oneline", "@{upstream}..HEAD"], factory, check=False).stdout.strip()
        print(f"同步   **主 checkout 跟 GitHub 分岔了**：本機多 {m} 個 commit、少 {n} 個。"
              "跑在主 checkout 的站這一輪不派。要人處理：rebase 或丟掉本機那幾個 commit")
        for line in log.splitlines()[:10]:
            print(f"       本機多的：{line}")
        return False
    if n == 0:
        return True
    if not pull:
        if busy:
            print(f"同步   落後 GitHub {n} 個 commit。主 checkout 有工人在跑（{busy}），這一輪不 pull")
        else:
            print(f"同步   落後 GitHub {n} 個 commit。run 會先 pull")
        return True
    if git(["status", "--porcelain", "--untracked-files=no"], factory, check=False).stdout.strip():
        print(f"同步   落後 GitHub {n} 個 commit，但工作目錄有改動，沒有 pull。讀到的 spec.json 可能是舊的")
        return True
    done = git(["pull", "-q", "--ff-only"], factory, check=False)
    if done.returncode != 0:
        print(f"同步   pull --ff-only 失敗，照舊讀本機的：{done.stderr.strip()}")
    else:
        print(f"同步   pull 了 {n} 個 commit")
    return True


def placeholders(factory: Path):
    """宣告裡還沒填的格子。建廠第 5 站該擋，沒擋到就在這裡擋（#10）。"""
    out = []

    # 不適用的格子不用填。兩種寫法：物件裡帶 "applicable": false（例如 login），
    # 或旁邊一格 "<名字>_applicable": false（例如 ci_when_personal_data）。
    def walk(v, path, name):
        if isinstance(v, dict):
            if v.get("applicable") is False:
                return
            for k, x in v.items():
                if v.get(f"{k}_applicable") is False:
                    continue
                walk(x, f"{path}.{k}" if path else k, name)
        elif isinstance(v, list):
            for i, x in enumerate(v):
                walk(x, f"{path}[{i}]", name)
        elif isinstance(v, str) and "{{" in v:
            out.append(f"{name} 的 {path}")

    for name in (CONTRACT_FILE, CHECKS_FILE):
        path = factory / name
        if not path.is_file():
            out.append(f"{name}（整份不在）")
            continue
        walk(json.loads(path.read_text(encoding="utf-8")), "", Path(name).name)
    return out


def run_worker(argv, cwd, prefix="", on_start=None):
    """起工人，輸出照樣印出來，同時留最後幾行與被擋的動作。on_start 拿到它的行程編號。

    派工要拿它判斷工人怎麼結束的。被擋的動作不靠工人自述（#15）。"""
    tail = collections.deque(maxlen=TAIL_LINES)
    blocked = []
    asked = None
    try:
        proc = subprocess.Popen(argv, cwd=cwd, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                text=True, errors="replace")
    except OSError as e:
        return 127, [f"起不了工人：{e}"], []
    if on_start:
        on_start(proc.pid)
    for line in proc.stdout:
        with WRITE_LOCK:
            sys.stdout.write(prefix + line)
            sys.stdout.flush()
        line = line.rstrip("\n")
        if line.startswith(BLOCKED_PREFIX):
            blocked.append(line[len(BLOCKED_PREFIX):])
        else:
            tail.append(line)
            if ASK_RE.match(line) or BROKEN_RE.match(line):
                asked = line
    lines = list(tail)
    if asked and asked not in lines:
        # 問題寫得長，標題被擠出最後幾行。補回去，不然派工以為它做完了（腳手架 #202）。
        lines.insert(0, asked)
    return proc.wait(), lines, blocked


def pr_state(factory: Path, number: int):
    """任務的 PR 現在的狀態：OPEN、MERGED 或 CLOSED。讀不到回 None。

    PR 用實作站的分支找，跟 fac-ship 2.0 同一條路（腳手架 #110）。"""
    done = subprocess.run(
        ["gh", "pr", "view", f"task/{number}", "--json", "state", "--jq", ".state"],
        cwd=factory, capture_output=True, text=True,
    )
    if done.returncode != 0:
        return None
    return done.stdout.strip() or None


def current_signature(factory: Path, number: int):
    """工人結束之後，這筆任務現在的簽名。任務關了回 None。"""
    done = subprocess.run(
        ["gh", "issue", "view", str(number), "--json", "state,labels"],
        cwd=factory, capture_output=True, text=True,
    )
    if done.returncode != 0:
        return "讀不到"
    d = json.loads(done.stdout)
    if d.get("state") != "OPEN":
        return None
    label = status_label([l["name"] for l in d.get("labels", [])])
    if label == SHIP_LABEL and pr_state(factory, number) == "MERGED":
        # 上線站跑完沒關掉任務，簽名要跟派它時一樣，才判得出它停下來了。
        return f"{label}|{MERGED_MARK}"
    spec = spec_for(factory, number) if DISPATCH.get(label, (None,))[0] == "fac-spec" else None
    sig = signature(label or "（沒有）", spec)
    if spec and spec.get("phase") == "implementing":
        # 跟派它時同一個記號，才判得出規格站有沒有補開子任務（腳手架 #122、#129）。
        sig += children_mark(factory, number)[0]
    return sig


def report(factory: Path, number: int, skill: str, result: str, code: int, tail, blocked, moved=None, extra=""):
    """派工替工人貼一則留言。工人不需要權限，失敗也看得見（#6、#18）。

    失敗或停下來一定貼；往前了而有被擋的動作也貼 —— 工人的自述說沒有繞路，
    這一則才是事實（#15）。一個簽名只派一次，所以一個簽名最多貼一則。"""
    head = {
        "failed": f"派工：`{skill}` 的工人失敗了（結束碼 {code}）。任務的狀態沒有往前。",
        "stopped": f"派工：`{skill}` 的工人結束了，但任務的狀態沒有變。它停下來了，要人看一眼。",
        "mismatch": f"派工：`{skill}` 的風險說明對不上這個 PR。派工停下來，要人看一眼。",
        "advanced": f"派工：`{skill}` 的工人做完了，過程中被擋了 {len(blocked)} 次。",
        "cut": f"派工：`{skill}` 的工人連續 {CUT_MAX} 次跑到一半被砍掉（機器重開、記憶體不夠，或行程被砍）。"
               "派工停下來，不再重派。先看這台機器怎麼了。",
    }[result]
    body = head + "\n" + (f"\n{extra}\n" if extra else "")
    if blocked:
        rows = "\n".join(f"| `{b.replace('|', '¦').replace('`', 'ˋ')[:200]}` |" for b in blocked[:30])
        body += (f"\n被擋下的動作（從動作紀錄來，不是工人自述）：\n\n| 動作 |\n|---|\n{rows}\n")
    if moved:
        back = moved if moved.startswith("fac-") else "（拿掉標籤）"
        body += (f"\n任務換成了 `{STOPPED_LABEL}`。**回答寫在這則之後的留言，或直接改內文**，"
                 f"然後把標籤換回 `{back}`。派工會把那些抄給下一個工人。\n")
    if result != "advanced":
        text = "\n".join(tail)[-6000:] or "（沒有留下輸出）"
        body += (f"\n下面是它最後的輸出。派工不會再派這一筆，"
                 f"直到它的標籤或規格變了。\n\n~~~~text\n{text}\n~~~~\n")
    tmp = factory / ".factory" / "tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    path = tmp / f"dispatch-{number}.md"
    path.write_text(body, encoding="utf-8")
    done = subprocess.run(
        ["gh", "issue", "comment", str(number), "--body-file", str(path)],
        cwd=factory, capture_output=True, text=True,
    )
    if done.returncode != 0:
        print(f"       留言貼不上：{done.stderr.strip()}")


def git(args, cwd, check=True):
    return subprocess.run(["git", *args], cwd=cwd, check=check,
                          capture_output=True, text=True)


def dirty(tree: Path) -> bool:
    """worktree 裡有沒 commit 的改動。"""
    out = git(["status", "--porcelain"], tree, check=False).stdout
    return bool(out.strip())


def start_point(factory: Path, ref: str) -> str:
    """worktree 從哪裡開：ref、短 SHA、落後 GitHub 上的預設分支幾個 commit。印出來，也交給動作紀錄（腳手架 #185）。

    原本只記得 commit，要從時間戳與 first parent 反推它是哪一個 ref、舊了多少。"""
    sha = git(["rev-parse", "--short", ref], factory, check=False).stdout.strip() or "?"
    base = f"origin/{default_branch(factory)}"
    out = git(["rev-list", "--count", f"{ref}..{base}"], factory, check=False)
    behind = out.stdout.strip() if out.returncode == 0 else "?"
    note = f"{ref} {sha}，落後 {base} {behind} 個 commit"
    print(f"       起點 {note}")
    return note


def make_spec_worktree(factory: Path, base: Path, number: int):
    """規格站的 worktree，停在 spec/<n>（腳手架 #172）。

    起點：還沒合併的 origin/spec/<n>，不然是預設分支。每一次都從 GitHub 上那一版開 ——
    廠主的核准由 approve-spec.sh 推到同一條分支，舊的 worktree 接著寫會在推的時候衝突。
    上一輪留下、有沒 commit 改動的照舊接著用，成果不丟（腳手架 #21）。

    開之前先 fetch。一輪開頭 fetch 之後子任務可能剛合併，而它關掉的狀態是當下問 GitHub 的；
    從舊的預設分支開，收尾的規格站會把做完的塊判成漏做（腳手架 #186）。fetch 失敗回 None，這一輪不派。"""
    tree = base / f"spec-{number}"
    branch = f"spec/{number}"
    if tree.exists():
        if dirty(tree):
            print("       接著用上一輪留下的 worktree（有沒 commit 的改動）")
            return tree
        git(["worktree", "remove", "--force", str(tree)], factory, check=False)
    if not fetch(factory):
        print("       fetch 失敗。從舊的預設分支開會讀到舊的規格，這一輪不派")
        return None
    start = spec_branch_ref(factory, number) or f"origin/{default_branch(factory)}"
    print(f"       規格分支 {branch}，從 {start} 開")
    WORKTREE_START[str(tree)] = start_point(factory, start)
    git(["worktree", "add", "-q", "-B", branch, str(tree), start], factory)
    merged = catch_up(factory, tree, branch)
    if merged is False:
        # 規格分支只碰 specs/<feature>，跟預設分支衝突是怪事。用舊的 skill 跑比停下來糟：看不出來（腳手架 #192）。
        print(f"       {branch} 合併預設分支衝突了。不用舊的 skill 跑，這一輪不派。要人看一眼")
        git(["worktree", "remove", "--force", str(tree)], factory, check=False)
        return None
    if merged:
        # 推上去，規格站的 push-spec.sh 才不會把這個合併當成「本機還沒推的 commit」擋下來。
        done = git(["push", "-q", "origin", branch], tree, check=False)
        if done.returncode != 0:
            print(f"       推不上 {branch}：{done.stderr.strip()[-200:]}。這一輪不派")
            git(["worktree", "remove", "--force", str(tree)], factory, check=False)
            return None
    return tree


# 合併預設分支時，衝突留在 worktree 裡給實作站解。派工在這個檔案寫明（腳手架 #192）。
MERGING_FILE = ".factory/tmp/merging.md"


def catch_up(factory: Path, tree: Path, branch: str, leave_conflict: bool = False):
    """worktree 從還沒合併的分支開時，把 GitHub 上的預設分支合進來（腳手架 #192）。

    分支是上一次開的時候切的，它的 .claude/skills/fac-* 與 .factory/ 是那時候的版本。
    中間升級了腳手架的話，派工是新的、工人讀的 skill 是舊的 —— 跟 #176 同一類，兩邊混著跑，而且看不出來。
    合進來，共用的檔案就是預設分支那一版。工人寫不了共用的檔案，所以那一部分不會衝突。

    回 None：已經包含預設分支，沒動。True：合併了。False：衝突。
    leave_conflict 是 True 的話衝突留著（實作站解），不然撤掉。"""
    base = f"origin/{default_branch(factory)}"
    if git(["rev-parse", "--verify", "--quiet", "MERGE_HEAD"], tree, check=False).returncode != 0:
        (tree / MERGING_FILE).unlink(missing_ok=True)
    if git(["merge-base", "--is-ancestor", base, "HEAD"], tree, check=False).returncode == 0:
        return None
    behind = git(["rev-list", "--count", f"HEAD..{base}"], tree, check=False).stdout.strip() or "?"
    done = git(["merge", "--no-edit", "-q", "-m",
                f"派工：合併 {base} 進 {branch}，共用的 skill 與 .factory/ 跟上（腳手架 #192）", base],
               tree, check=False)
    if done.returncode == 0:
        print(f"       {branch} 落後 {base} {behind} 個 commit，合併進來了")
        return True
    if leave_conflict:
        files = git(["diff", "--name-only", "--diff-filter=U"], tree, check=False).stdout.split()
        note = tree / MERGING_FILE
        note.parent.mkdir(parents=True, exist_ok=True)
        note.write_text(
            "# worktree 停在合併中途\n\n"
            f"派工寫的。{branch} 落後 {base} {behind} 個 commit，派工把它合併進來，讓共用的 skill 與 .factory/ "
            "是最新的一版（腳手架 #192）。這幾個檔案衝突了，沒有 commit：\n\n"
            + "".join(f"- `{f}`\n" for f in files)
            + "\n先解掉這幾個衝突，再 `git commit --no-edit` 完成合併，然後才做這一輪的事。"
            "**這一輪的事如果就只是解衝突，也要做到底：推上去，換回 `fac-in-pr`。** "
            "留在本機的 commit 沒有人看得到（腳手架 #202）。"
            "**不要 `git merge --abort`** —— 撤掉的話你讀的 skill 是舊版的。"
            "解衝突時兩邊的意思都要留：預設分支上的是已經過了關卡的東西。\n", encoding="utf-8")
        print(f"       {branch} 合併 {base} 衝突了（{len(files)} 個檔案）。留給實作站解，寫了 {MERGING_FILE}")
        return False
    git(["merge", "--abort"], tree, check=False)
    return False


# worktree 的起點，起工人時交給 run-worker.sh，trace.py 寫進動作紀錄（腳手架 #185）。
WORKTREE_START = {}


def make_worktree(factory: Path, conf, number: int, skill: str = "fac-implement"):
    """實作站與規格站跑在隔離的 worktree。派工建，跑完移除。

    三種起點，照順序看：

    1. 上一輪留下、沒 commit 的 worktree：接著用。成果不丟（腳手架 #21）。
    2. PR 分支已經在 GitHub 上：從它開。這是退回的一輪，在既有 PR 上修（#16）。
    3. 都沒有：從 GitHub 上的預設分支開新的。

    本機分支沒有自己的 commit 的話，不沿用它，從 GitHub 上的預設分支重開。
    它停在上一次開的那一刻，讀不到之後合併的規格（腳手架 #183）。
    新的也不從主 checkout 的 HEAD 開：主 checkout 上有工人在跑時派工不 pull，HEAD 可能是舊的。

    開之前先 fetch，跟規格站一樣。「前一塊合併了沒」是當下問 GitHub 的，從哪裡開卻是本機的 origin；
    前一塊在一輪開頭 fetch 之後才合併的話，worktree 裡沒有它（腳手架 #201）。fetch 失敗回 None，這一輪不派。
    """
    root = (conf.get("isolation") or {}).get("worktree_root") or ""
    if not root or root.startswith("{{"):
        die("factory.json 的 isolation.worktree_root 還沒填。"
            "實作站要隔離的 worktree，不然它污染工作目錄。")
    base = (factory / root).resolve()
    base.mkdir(parents=True, exist_ok=True)
    if skill == "fac-spec":
        return make_spec_worktree(factory, base, number)
    tree = base / f"task-{number}"
    branch = f"task/{number}"
    if not fetch(factory):
        print("       fetch 失敗。從舊的預設分支開會讀不到剛合併的那一塊，這一輪不派")
        return None

    if tree.exists():
        head = git(["rev-parse", "--abbrev-ref", "HEAD"], tree, check=False).stdout.strip()
        if head != branch:
            die(f"{tree} 已經在了，但不在 {branch} 上（在 {head or '不明'}）。"
                "先看一眼再決定，不要蓋掉。")
        if dirty(tree):
            print("       接著用上一輪留下的 worktree（有沒 commit 的改動）。沒合併預設分支，skill 可能是舊版的")
        else:
            print("       接著用上一輪留下的 worktree")
            catch_up(factory, tree, branch, leave_conflict=True)
        return tree

    remote = git(["ls-remote", "--heads", "origin", branch], factory, check=False).stdout.strip()
    local = git(["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], factory, check=False).returncode == 0
    if remote:
        upstream = f"origin/{branch}"
        if local and git(["merge-base", "--is-ancestor", branch, upstream], factory, check=False).returncode != 0:
            # 本機分支有 GitHub 上沒有的 commit。用本機的，不要蓋掉。
            print(f"       本機的 {branch} 有沒推上去的 commit，從本機的開")
            WORKTREE_START[str(tree)] = start_point(factory, branch)
            git(["worktree", "add", str(tree), branch], factory)
        else:
            print(f"       PR 分支已經在 GitHub 上，從 {upstream} 開。這是退回的一輪")
            WORKTREE_START[str(tree)] = start_point(factory, upstream)
            git(["worktree", "add", "-B", branch, str(tree), upstream], factory)
    else:
        base_ref = f"origin/{default_branch(factory)}"
        if local and git(["merge-base", "--is-ancestor", branch, base_ref], factory, check=False).returncode != 0:
            print(f"       本機已有 {branch}，有自己的 commit，從它開")
            WORKTREE_START[str(tree)] = start_point(factory, branch)
            git(["worktree", "add", str(tree), branch], factory)
        else:
            if local:
                print(f"       本機的 {branch} 沒有自己的 commit，從 {base_ref} 重開")
            WORKTREE_START[str(tree)] = start_point(factory, base_ref)
            git(["worktree", "add", "-B", branch, str(tree), base_ref], factory)
    catch_up(factory, tree, branch, leave_conflict=True)
    return tree


def install(factory: Path, tree: Path, conf, skill: str) -> bool:
    """在 worktree 裡裝依賴。新 worktree 沒有依賴，工人第一次跑測試就失敗（#26）。

    指令讀 checks.json 的 commands.install。那是產品技術，派工不知道它是什麼。
    它沒有副作用，重跑也一樣，所以放在記簽名之前：失敗了不記，下一輪再試。

    **worktree 是工人寫的分支。** 裝依賴會跑分支裡的套件設定，所以它要跟工人跑在同一道牆後面（#37）。
    這一站跑在 container 裡，裝依賴就在同一個映像裡跑，只掛 worktree，不給任何權杖。"""
    path = factory / CHECKS_FILE
    if not path.is_file():
        return True
    cmd = ((json.loads(path.read_text(encoding="utf-8")).get("commands") or {})
           .get("install") or "")
    if not cmd or cmd.startswith("{{"):
        return True
    c = (conf.get("worker") or {}).get("container") or {}
    if skill in (c.get("skills") or []) and c.get("image"):
        print(f"       裝依賴（在 {c['image']} 裡，不給權杖）：{cmd}")
        argv = ["docker", "run", "--rm", "--user", f"{os.getuid()}:{os.getgid()}",
                "-e", "HOME=/tmp", "-v", f"{tree}:{tree}", "-w", str(tree),
                "--entrypoint", "bash", c["image"], "-c", cmd]
        done = subprocess.run(argv, capture_output=True, text=True)
    else:
        print(f"       裝依賴（在這台機器上。工人寫的套件設定會用你的身分跑）：{cmd}")
        done = subprocess.run(cmd, shell=True, cwd=tree, capture_output=True, text=True)
    if done.returncode != 0:
        tail = "\n".join((done.stdout + done.stderr).strip().splitlines()[-8:])
        print(f"       裝依賴失敗，這一輪不起工人：\n{tail}")
        return False
    return True


def make_verify_tree(factory: Path, conf, number: int):
    """驗證站的 worktree：停在 GitHub 上 PR 分支的 head。找不到 PR 分支就回 None，這一輪不起工人。

    上一輪留下的直接丟掉重開：驗證站不寫 code，裡面只有證據，而證據跑完就搬走了。"""
    root = (conf.get("isolation") or {}).get("worktree_root") or ""
    if not root or root.startswith("{{"):
        die("factory.json 的 isolation.worktree_root 還沒填。"
            "驗證站要停在 PR 的 commit 上，不然它錄的是預設分支。")
    base = (factory / root).resolve()
    base.mkdir(parents=True, exist_ok=True)
    tree = base / f"verify-{number}"
    branch = f"task/{number}"
    if tree.exists():
        git(["worktree", "remove", "--force", str(tree)], factory, check=False)
    if not git(["ls-remote", "--heads", "origin", branch], factory, check=False).stdout.strip():
        print(f"       GitHub 上沒有 {branch}。驗證站要 PR 的 commit，這一輪不起工人")
        return None
    if not fetch(factory):
        print("       fetch 失敗。不知道 PR 的 head 是不是最新的，這一輪不起工人")
        return None
    git(["worktree", "add", "--detach", str(tree), f"origin/{branch}"], factory)
    head = git(["rev-parse", "--short", "HEAD"], tree).stdout.strip()
    print(f"       停在 origin/{branch} 的 {head}")
    overlay_shared(factory, tree)
    return tree


def overlay_shared(factory: Path, tree: Path):
    """驗證站的 worktree 停在 PR 的 head，不能合併預設分支 —— 證據要對那個 commit 錄。
    所以只把整檔共用的檔案換成預設分支那一版，不 commit（腳手架 #192）。worktree 跑完整個丟掉。

    PR 分支是升級前切的話，它的 skill 與 .factory/ 是舊的，驗證站照舊的做而看不出來。
    換的只有 manifest 列為整檔共用的檔案：工人寫不了它們，產品的 code 一行都不動。"""
    base = f"origin/{default_branch(factory)}"
    if git(["merge-base", "--is-ancestor", base, "HEAD"], tree, check=False).returncode == 0:
        return
    shown = git(["show", f"{base}:.factory/manifest.json"], factory, check=False)
    try:
        shared = json.loads(shown.stdout).get("shared") or {} if shown.returncode == 0 else {}
    except ValueError:
        shared = {}
    changed = []
    for path, meta in shared.items():
        if (meta or {}).get("mode") != "file":
            continue
        new = subprocess.run(["git", "show", f"{base}:{path}"], cwd=factory, capture_output=True)
        if new.returncode != 0:
            continue
        dest = tree / path
        if dest.is_file() and dest.read_bytes() == new.stdout:
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(new.stdout)
        mode = git(["ls-tree", base, "--", path], factory, check=False).stdout.split()
        if mode and mode[0] == "100755":
            dest.chmod(0o755)
        changed.append(path)
    if changed:
        print(f"       PR 分支的共用檔案是舊版，換成 {base} 的 {len(changed)} 個（不 commit）")


def drop_verify_tree(factory: Path, tree: Path):
    """證據搬回工廠的 .factory/evidence/，然後整個 worktree 丟掉。

    驗證站只寫得進 .factory/evidence/ 與 .factory/tmp/，所以 --force 丟掉的只有暫存與裝好的依賴。"""
    src = tree / EVIDENCE_DIR
    if src.is_dir():
        # 好幾筆驗證並行時，一次搬一筆（腳手架 #128）。
        with WRITE_LOCK:
            dst = factory / EVIDENCE_DIR
            dst.mkdir(parents=True, exist_ok=True)
            for item in src.iterdir():
                target = dst / item.name
                if target.is_dir():
                    shutil.rmtree(target)
                elif target.exists():
                    target.unlink()
                shutil.move(str(item), str(target))
    git(["worktree", "remove", "--force", str(tree)], factory, check=False)


def remote_head(factory: Path, number: int) -> str:
    """GitHub 上 task/<編號> 的 head commit。沒有那個分支回空字串。"""
    out = git(["ls-remote", "--heads", "origin", f"task/{number}"], factory, check=False).stdout.split()
    return out[0] if out else ""


def write_rework(factory: Path, tree: Path, number: int):
    """退回的一輪：把任務與 PR 兩邊、最後一則風險說明或證據之後的留言，抄進 worktree（腳手架 #100）。

    沒有開著的 PR 就不是退回的一輪，回 None。有就回 PR 編號。
    #70 之後 skill 已經寫了「讀兩個地方的留言」，工人照樣只讀任務那一邊，三站對同一個 commit 白跑。
    派工抄好放在 worktree 裡，工人不用自己找。"""
    done = subprocess.run(["gh", "pr", "view", f"task/{number}", "--json",
                           "number,state,comments,reviews,createdAt"],
                          cwd=factory, capture_output=True, text=True)
    if done.returncode != 0:
        return None
    pr = json.loads(done.stdout)
    if pr.get("state") != "OPEN":
        return None
    items = []
    for c in pr.get("comments") or []:
        items.append((c.get("createdAt", ""), f"PR #{pr['number']}", c.get("body") or ""))
    for r in pr.get("reviews") or []:
        if (r.get("body") or "").strip():
            items.append((r.get("submittedAt", ""), f"PR #{pr['number']} 的 review", r["body"]))
    issue = subprocess.run(["gh", "issue", "view", str(number), "--json", "comments"],
                           cwd=factory, capture_output=True, text=True)
    if issue.returncode == 0:
        for c in json.loads(issue.stdout).get("comments") or []:
            items.append((c.get("createdAt", ""), f"任務 #{number}", c.get("body") or ""))
    items.sort(key=lambda i: i[0])
    marks = [i for i, (_, _, body) in enumerate(items) if body.lstrip().startswith(REWORK_MARKERS)]
    after = items[marks[-1] + 1:] if marks else items
    after = [i for i in after if not i[2].lstrip().startswith("派工：")]
    if not marks and issue.returncode == 0 and not any(i[0] > pr.get("createdAt", "") for i in after):
        # 開了 PR 就斷掉：沒有人審查過，也沒有人說過要改什麼。照退回的一輪走，
        # 工人找不到退回的理由，只會停下來問（腳手架 #203）。
        path = tree / REWORK_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            f"# 這不是退回的一輪：#{number}，PR #{pr['number']}\n\n"
            "派工寫的（腳手架 #203）。PR 開了，但審查站還沒看過，開了之後也沒有人留言。"
            "上一輪斷在開 PR 與換標籤之間。\n\n"
            "範圍照任務內文與規格。照 fac-implement 3.5 自檢：都做完了就只換標籤成 `fac-in-pr`，"
            "**不用為了有新 commit 而改東西**；還差什麼就在同一個 PR 分支上做完、推上去，再換標籤。\n",
            encoding="utf-8")
        print(f"       PR #{pr['number']} 開了但還沒審查過，也沒有人要改什麼。接著做完")
        return None

    lines = [f"# 退回的一輪：#{number}，PR #{pr['number']}", "",
             "派工抄的。這一輪的範圍就是下面這幾則（fac-implement 3.1.1）。", ""]
    if issue.returncode != 0:
        lines += ["**讀不到任務那一邊的留言。** 自己跑 `gh issue view` 補讀。", ""]
    if not marks:
        lines += ["找不到風險說明或證據留言，下面是兩邊全部的留言。", ""]
    if not after:
        lines += ["**最後一則風險說明或證據之後，沒有任何留言。** 照 3.1.1 停下來問，不要換標籤。"]
    for at, where, body in after:
        lines += [f"## {at}　{where}", "", body.strip(), ""]
    path = tree / REWORK_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"       退回的一輪。{len(after)} 則留言抄進 {REWORK_FILE}")
    return pr["number"]


def block_of(factory: Path, number: int):
    """這筆任務是哪一份規格的第幾塊。回 (feature, K)，不是規格拆出的一塊回 None（腳手架 #173）。"""
    done = subprocess.run(["gh", "issue", "view", str(number), "--json", "title,parent",
                           "--jq", "[.title, (.parent.number // \"\")] | @tsv"],
                          cwd=factory, capture_output=True, text=True)
    if done.returncode != 0:
        return None
    title, _, parent = done.stdout.rstrip("\n").partition("\t")
    m = BLOCK_TITLE_RE.match(title)
    if not m or not parent:
        return None
    return m.group(1), int(m.group(2))


def unticked(text: str, k: int):
    """tasks.md 裡第 k 塊還沒勾的那幾行：K. 本身與 K.1、K.2…。驗證站證據那幾行沒有核取方塊，不算。"""
    pat = re.compile(rf"^- \[ \] {k}(\.\d+)*\.?\s")
    return [l for l in text.splitlines() if pat.match(l)]


def write_block_note(tree: Path, block):
    """規格拆出的一塊就放 BLOCK_FILE，不是就拿掉 —— worktree 會留到下一輪。"""
    path = tree / BLOCK_FILE
    if block is None:
        path.unlink(missing_ok=True)
        return
    feature, k = block
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"# 這一筆是 `specs/{feature}/tasks.md` 的第 {k} 塊\n\n"
        "派工寫的（腳手架 #173）。\n\n"
        f"做完勾的是 **`specs/{feature}/tasks.md`** 裡 `{k}.` 開頭的那幾條：子項目 `{k}.1`、`{k}.2`…，"
        f"都勾完再勾父項目 `{k}.`。\n\n"
        "這一塊的工作對象如果也是一份規格（例如改另一份 `tasks.md`），那一份的勾選不是你的進度，不要拿它代替。\n\n"
        f"autopilot 合併之前會看 PR 的 head 上這幾條勾了沒有。沒勾就退回給你。\n", encoding="utf-8")
    print(f"       第 {k} 塊，寫了 {BLOCK_FILE}")


def autopilot_unticked(factory: Path, outcomes, held, number: int, d):
    """規格拆出的一塊，PR 的 head 上自己那一塊沒勾完：退回實作站（腳手架 #173）。回 None 表示沒事。

    head 上沒有那份 tasks.md 不算沒事：預設分支上有就退回，也沒有就停。結果每次都印（腳手架 #185）。

    不擋的話規格站收尾時停在 fac-needs-decision，掛 blocked-by 的下游全部跟著等，而那時已經合併了，
    它不讀 PR，判斷不了做完了沒。合併之前擋最便宜。計數跟衝突、CI 紅共用。"""
    block = block_of(factory, number)
    if block is None:
        print("       合併前查勾選：不是規格拆出的塊")
        return None
    feature, k = block
    path = f"specs/{feature}/tasks.md"
    head = d.get("headRefOid") or ""
    fetched = git(["fetch", "-q", "origin", f"task/{number}"], factory, check=False).returncode == 0
    if git(["cat-file", "-e", f"{head}^{{commit}}"], factory, check=False).returncode != 0:
        # 本機沒有 head 這個 commit：讀不到不是檔案不在。等下一輪，不退回。
        print(f"       合併前查勾選：讀不到 head {head[:7]}" + ("" if fetched else "（fetch 失敗）"))
        return "wait", f"讀不到 head {head[:7]}，下一輪再查第 {k} 塊勾了沒"
    text = git(["show", f"{head}:{path}"], factory, check=False)
    if text.returncode != 0:
        # 認得出是第幾塊，head 上卻沒有那份 tasks.md：worktree 從舊的預設分支開（腳手架 #185）。
        # 以前當成沒事放行，而合併之後規格站收尾就停住。
        base = default_branch(factory)
        git(["fetch", "-q", "origin", base], factory, check=False)
        if git(["cat-file", "-e", f"origin/{base}:{path}"], factory, check=False).returncode != 0:
            print(f"       合併前查勾選：head {head[:7]} 與 origin/{base} 都沒有 {path}")
            return "stop", f"讀不到 {path}：head {head[:7]} 與 origin/{base} 上都沒有"
        print(f"       合併前查勾選：head {head[:7]} 沒有 {path}")
        reason = f"head 沒有 {path}，先合併預設分支再勾"
        if head and reworked_on(held, number) == head:
            return "stop", f"{reason}。對 {head[:7]} 退回過一次了，還是不行"
        body = (f"## autopilot 退回實作：head 沒有 `{path}`\n\n"
                f"PR #{d['number']} 的 head `{head[:7]}` 上沒有 `{path}`，查不了第 {k} 塊勾了沒。"
                f"`origin/{base}` 上有：這個分支從規格合併之前的預設分支開（腳手架 #185）。\n\n"
                f"實作站：先把 `{base}` 合併進這個 PR 分支，照規格檢查做完的部分，"
                f"勾 `{path}` 第 {k} 塊的那幾條，推上去，換回 `fac-in-pr`。\n")
        return send_to_implement(factory, outcomes, held, number, head, reason, body)
    left = unticked(text.stdout, k)
    if not left:
        print(f"       合併前查勾選：{path} 第 {k} 塊勾完了")
        return None
    print(f"       合併前查勾選：{path} 第 {k} 塊還有 {len(left)} 條沒勾")
    reason = f"{path} 第 {k} 塊還有 {len(left)} 條沒勾"
    if head and reworked_on(held, number) == head:
        return "stop", f"{reason}。對 {head[:7]} 退回過一次了，還是不行"
    listed = "\n".join(f"- `{l.strip()[:120]}`" for l in left[:10])
    body = (f"## autopilot 退回實作：`specs/{feature}/tasks.md` 第 {k} 塊沒勾\n\n"
            f"PR #{d['number']} 的 head `{head[:7]}` 上，這一筆自己那一塊還有這幾條沒勾：\n\n{listed}\n\n"
            "合併之後規格站收尾會停在這裡，下游的子任務跟著等（腳手架 #173）。\n\n"
            f"實作站：做完了就在同一個 PR 分支上勾 `specs/{feature}/tasks.md` 的這幾條，推上去，換回 `fac-in-pr`。"
            "沒做完就做完。**範圍只有這幾條。** 工作對象如果是別的規格，那一份的勾選不算。\n")
    return send_to_implement(factory, outcomes, held, number, head, reason, body)


def write_autopilot_note(tree: Path, ap):
    """autopilot 對這一筆生效就放 AUTOPILOT_FILE，不生效就拿掉 —— worktree 會留到下一輪（腳手架 #167）。"""
    path = tree / AUTOPILOT_FILE
    if ap is None:
        path.unlink(missing_ok=True)
        return
    quote, source = autopilot_source(ap)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "# autopilot 對這一筆生效\n\n"
        "派工寫的。規格三道是預先核准的，廠主沒有逐道看過。"
        "規格跟 code 對不上、或驗收條件做不到，而你有一個建議的選項時，照 fac-implement 3.1.3 做，不停下來。\n\n"
        + (f"依據：關卡設定。{source}\n" if quote is None else f"廠主原話：{quote}\n\n出處：{source}\n"),
        encoding="utf-8")
    print(f"       autopilot 生效，寫了 {AUTOPILOT_FILE}")


def write_suggest_note(cwd: Path, number: int, rule):
    """需求那一格是自動的就放 SUGGEST_FILE，不是就拿掉 —— 分辨站跑在主 checkout，上一輪的會留著。"""
    path = cwd / SUGGEST_FILE.format(n=number)
    if rule["gates"]["requirements"] != "auto":
        path.unlink(missing_ok=True)
        return
    quote, source = autopilot_source(rule["ap"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"# #{number} 有建議的題目照建議走\n\n"
        "派工寫的。廠主把「需求與畫面」那一格交出去了。沒有人答、而你有明確建議又好撤銷的題目，"
        "照建議走並寫在任務上，不停下來問。哪些照樣要停，見 fac-triage 3.4.4。\n\n"
        + (f"依據：關卡設定。{source}\n" if quote is None else f"廠主原話：{quote}\n\n出處：{source}\n"),
        encoding="utf-8")
    print(f"       需求那一格是自動的，寫了 {SUGGEST_FILE.format(n=number)}")


def send_back(factory: Path, number: int, pr: int, head: str):
    """實作站沒有新 commit 就換回 fac-in-pr：派工把任務送到待決定（腳手架 #100）。

    不送的話審查站與驗證站對同一個 commit 再跑一輪，廠主以為改好了。"""
    gh_edit(factory, number, ["--remove-label", "fac-in-pr", "--add-label", "fac-needs-decision"])
    body = (f"派工：這是退回的一輪，但實作站結束時 PR #{pr} 的 head 還是 `{head[:7]}`，"
            "一個新 commit 都沒有，它卻換回了 `fac-in-pr`。\n\n"
            "派工把任務換成 `fac-needs-decision`，審查站與驗證站這一輪不跑。\n\n"
            "| 你的意思 | 怎麼做 |\n|---|---|\n"
            "| 要改，但工人沒讀到 | 在任務上寫清楚要改什麼，換回 `fac-ready` |\n"
            "| 其實不用改 | 看原本的證據，合併或關掉 |\n")
    tmp = factory / ".factory" / "tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    path = tmp / f"dispatch-{number}.md"
    path.write_text(body, encoding="utf-8")
    subprocess.run(["gh", "issue", "comment", str(number), "--body-file", str(path)],
                   cwd=factory, capture_output=True, text=True)


def committed_work(tree: Path, number: int):
    """實作站的 worktree 移除之前，記下它 commit 到哪、PR 內文寫了什麼（腳手架 #202）。

    有沒 commit 的改動、停在合併中途、不在自己的分支上，都不算做完，回 None。"""
    if dirty(tree) or git(["rev-parse", "--verify", "--quiet", "MERGE_HEAD"], tree, check=False).returncode == 0:
        return None
    if git(["rev-parse", "--abbrev-ref", "HEAD"], tree, check=False).stdout.strip() != f"task/{number}":
        return None
    body = tree / PR_BODY_FILE
    return {"head": git(["rev-parse", "HEAD"], tree, check=False).stdout.strip(),
            "body": body.read_text(encoding="utf-8", errors="replace").strip() if body.is_file() else ""}


def branch_prs(factory: Path, number: int):
    """task/<編號> 的 PR：[{number, state}]。讀不到回 None。"""
    done = subprocess.run(["gh", "pr", "list", "--head", f"task/{number}", "--state", "all",
                           "--json", "number,state"], cwd=factory, capture_output=True, text=True)
    try:
        return json.loads(done.stdout or "[]") if done.returncode == 0 else None
    except ValueError:
        return None


def finish_for_worker(factory: Path, number: int, work, rework, now, tail):
    """實作站的 commit 做完了，卡在推送、開 PR 或換標籤：派工替它做完（腳手架 #202）。

    回 (成了沒, 一句話)。不是這種情況回 (False, "")。那幾步是機械動作，停下來的話廠主沒有東西可以裁決。
    審查站與驗證站照常對新的 head 跑，關卡不少一個。

    分得出「做完了」與「停下來問」的是三件事：沒有「要廠主決定」那一段、
    規格拆出的一塊自己那幾條都勾了、還沒有 PR 的話內文已經寫好（fac-implement 自檢過才寫）。"""
    if not work or not work["head"] or any(ASK_RE.match(l) for l in tail):
        return False, ""
    head, branch = work["head"], f"task/{number}"
    if rework and rework[1] == head:
        return False, ""
    base = default_branch(factory)
    ahead = git(["rev-list", "--count", f"origin/{base}..{head}"], factory, check=False)
    if ahead.returncode != 0 or ahead.stdout.strip() == "0":
        return False, ""
    block = block_of(factory, number)
    if block:
        text = git(["show", f"{head}:specs/{block[0]}/tasks.md"], factory, check=False)
        if text.returncode != 0 or unticked(text.stdout, block[1]):
            return False, f"派工沒有替它推：`specs/{block[0]}/tasks.md` 第 {block[1]} 塊還沒勾完。"

    body = factory / ".factory" / "tmp" / f"pr-body-{number}.md"
    kept = ""
    if work["body"]:
        body.parent.mkdir(parents=True, exist_ok=True)
        body.write_text(work["body"] + "\n", encoding="utf-8")
        kept = f"PR 內文留在工廠的 `.factory/tmp/{body.name}`。"
    did, why, pushed, opened = [], "", False, None
    for wait_s in (*RESCUE_WAITS, None):
        why = ""
        prs = branch_prs(factory, number)
        if prs is None:
            why = "讀不到 PR"
        elif any(p.get("state") == "OPEN" for p in prs):
            opened = next(p["number"] for p in prs if p.get("state") == "OPEN")
        elif prs or not work["body"]:
            # 合併或關掉過的、沒寫內文的，不是這一站斷在開 PR。
            return False, ""
        if not why and not pushed and remote_head(factory, number) != head:
            # 不 force：GitHub 上有這裡沒有的 commit 就該被拒。hook 綁產品技術，這台機器上不一定跑得動，CI 會擋。
            done = git(["push", "-q", "--no-verify", "origin", f"{head}:refs/heads/{branch}"], factory, check=False)
            if done.returncode == 0:
                did.append(f"把 `{head[:7]}` 推上 `{branch}`")
            else:
                why = f"推不上去：{done.stderr.strip()[-200:]}"
                if "rejected" in why or "non-fast-forward" in why:
                    break
        pushed = pushed or not why
        if not why and opened is None:
            title = subprocess.run(["gh", "issue", "view", str(number), "--json", "title", "--jq", ".title"],
                                   cwd=factory, capture_output=True, text=True).stdout.strip()
            done = subprocess.run(["gh", "pr", "create", "--head", branch, "--base", base,
                                   "--title", f"{title} (#{number})".strip(), "--body-file", str(body)],
                                  cwd=factory, capture_output=True, text=True)
            if done.returncode == 0:
                opened = done.stdout.strip().rsplit("/", 1)[-1]
                did.append(f"開了 PR #{opened}")
            else:
                why = f"開不了 PR：{done.stderr.strip()[-200:]}"
                if not TRANSIENT_RE.search(done.stderr or ""):
                    break
        if not why or wait_s is None:
            break
        print(f"       #{number} {why}。{wait_s} 秒後再試")
        time.sleep(wait_s)
    if not why and now != "fac-in-pr":
        if edit_labels(factory, number, add=["fac-in-pr"], remove=["fac-ready"]):
            did.append("換成 `fac-in-pr`")
        else:
            why = "換不了標籤"
    if why:
        return False, f"實作站的 commit 做完了（`{head[:7]}`），派工替它收尾也沒成：{why}。{kept}"
    text = (f"派工：`fac-implement` 的 commit 做完了，卡在最後幾步。派工替它{'、'.join(did)}（腳手架 #202）。\n\n"
            "審查站與驗證站照常對這個 head 跑。\n\n下面是它最後的輸出。\n\n"
            "~~~~text\n" + "\n".join(tail)[-6000:] + "\n~~~~\n")
    path = factory / ".factory" / "tmp" / f"dispatch-{number}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    subprocess.run(["gh", "issue", "comment", str(number), "--body-file", str(path)],
                   cwd=factory, capture_output=True, text=True)
    return True, "、".join(did)


def drop_worktree(factory: Path, tree: Path):
    """跑完移除。有沒 commit 的改動就留著，不用 --force（#21）。

    工人停下來沒 commit，成果就在那裡。刪掉等於丟掉。下一輪派工會接著用它。"""
    if dirty(tree):
        print(f"       {tree} 有沒 commit 的改動，留著。下一輪接著用")
        # 沒追蹤的檔案點名出來。工人的暫時檔留在這裡，下一輪 git add -A 會帶進 commit（腳手架 #80）。
        untracked = git(["ls-files", "--others", "--exclude-standard"], tree, check=False).stdout.split()
        for f in untracked[:20]:
            print(f"       沒追蹤：{f}")
        return
    git(["worktree", "remove", str(tree)], factory, check=False)


def repo_name(factory: Path) -> str:
    return gh(["repo", "view", "--json", "nameWithOwner"], factory)["nameWithOwner"]


def open_blockers(factory: Path, repo: str, number):
    """一筆任務還在擋人的 blocked-by。讀不到回 None。

    還開著、而且它的 PR 還沒合併的才算（腳手架 #155）。後面那一塊要的是前面的 code 在預設分支上，
    不是上線站把任務關掉。上線站停下來的話，等的那一串原本全部跟著停，而它們要的東西早就合併了。
    沒有自己的 PR 的任務（拆成子任務的功能）照舊等它關掉：規格站收尾才關它，那時每一塊都做完了。"""
    done = subprocess.run(
        ["gh", "api", f"repos/{repo}/issues/{number}/dependencies/blocked_by",
         "--jq", '[.[] | select(.state == "open") | .number]'],
        cwd=factory, capture_output=True, text=True,
    )
    if done.returncode != 0:
        return None
    return [n for n in json.loads(done.stdout or "[]") if pr_state(factory, n) != "MERGED"]


def waiting_on(factory: Path, repo: str, number: int):
    """這筆任務在等哪幾筆還開著的任務，每一筆印成「#N」。看 GitHub 的 blocked-by，不看內文（#1）。

    規格站拆出的幾塊有先後。一起貼 fac-ready 的話，派工會並行開工，
    後面那一塊在前面那一塊還沒合併時就開始寫，只能猜介面。

    母任務掛的也算（腳手架 #152）。廠主把 blocked-by 掛在他開的那一筆上，
    而實作派的是規格站拆出的子任務。不往上看一層，子任務照樣並行開工，擋住的只有不會被實作派到的母任務。
    規格站不用把母任務的抄到每一塊：抄了之後廠主改母任務的，子任務不會跟著改。

    讀不到就回 None：不知道就當作在等。"""
    mine = open_blockers(factory, repo, number)
    if mine is None:
        return None
    done = subprocess.run(
        ["gh", "issue", "view", str(number), "--json", "parent", "--jq", ".parent.number // empty"],
        cwd=factory, capture_output=True, text=True,
    )
    if done.returncode != 0:
        return None
    ids = [f"#{n}" for n in mine]
    parent = done.stdout.strip()
    if parent:
        theirs = open_blockers(factory, repo, parent)
        if theirs is None:
            return None
        ids += [f"#{n}（母任務 #{parent} 掛的）" for n in theirs if n != number and f"#{n}" not in ids]
        # 母任務的規格還在 spec/<母任務> 上、沒合併進預設分支：子任務從預設分支開，讀不到它（腳手架 #172）。
        if spec_branch_ref(factory, parent):
            ids.append(f"母任務 #{parent} 的規格 PR（spec/{parent} 還沒合併）")
    return ids


def spec_reads_code(spec):
    """規格站這一次會不會寫到 design。會就要等 blocked-by（腳手架 #152）。

    requirements 只問廠主要什麼，不讀程式，先寫不吃虧。design 照當下的程式寫，
    要等的東西還沒合併就只能猜。預先核准的話一次寫完三道，從 requirements 起就要等。
    implementing 之後子任務自己等，收尾也不讀程式，不用等。"""
    if not spec:
        return False
    phase = spec.get("phase", "")
    if phase in ("implementing", "done"):
        return False
    if phase in ("", "initialized"):
        return bool(spec.get("preapproved"))
    return True


SPEC_STAGES = ("requirements", "design", "tasks")


def open_children(factory: Path, number: int):
    """規格拆出的子任務：(還開著的那幾筆, 一共幾筆)。讀 GitHub 的 sub-issue，不讀內文（#20）。

    回 None 表示讀不到，或一筆都沒掛 —— 兩種都不知道該不該收尾，所以不派。"""
    done = subprocess.run(
        ["gh", "issue", "view", str(number), "--json", "subIssues",
         "--jq", ".subIssues"],
        cwd=factory, capture_output=True, text=True,
    )
    if done.returncode != 0:
        return None
    d = json.loads(done.stdout or "{}")
    nodes = d.get("nodes") or []
    if not nodes or d.get("totalCount", 0) > len(nodes):
        return None
    return [n["number"] for n in nodes if n.get("state") == "OPEN"], len(nodes)


def merges_missing(factory: Path, number: int) -> str:
    """收尾之前：每一筆子任務的 PR 合併 commit 都要在 GitHub 上的預設分支裡（腳手架 #186）。

    先 fetch 預設分支。回還沒到的那幾筆，例如「#648」；都到了回空字串。
    沒有自己的 PR、或 PR 沒合併的子任務不算 —— 那是規格站要判斷的事。fetch 或讀不到也回那一筆，寧可晚一輪。"""
    base = default_branch(factory)
    if git(["fetch", "-q", "origin", base], factory, check=False).returncode != 0:
        return "（fetch 失敗）"
    done = subprocess.run(["gh", "issue", "view", str(number), "--json", "subIssues",
                           "--jq", "[.subIssues.nodes[].number] | @tsv"],
                          cwd=factory, capture_output=True, text=True)
    if done.returncode != 0:
        return "（讀不到子任務）"
    late = []
    for kid in done.stdout.split():
        pr = subprocess.run(["gh", "pr", "view", f"task/{kid}", "--json", "state,mergeCommit",
                             "--jq", "[.state, (.mergeCommit.oid // \"\")] | @tsv"],
                            cwd=factory, capture_output=True, text=True)
        if pr.returncode != 0:
            continue
        state, _, oid = pr.stdout.strip().partition("\t")
        if state != "MERGED" or not oid:
            continue
        if git(["merge-base", "--is-ancestor", oid, f"origin/{base}"], factory, check=False).returncode != 0:
            late.append(f"#{kid}")
    return "、".join(late)


def spec_blocks(factory: Path, number: int):
    """tasks.md 有幾塊。一塊一筆子任務（fac-spec 5.3）。讀不到回 None。"""
    with FETCH_LOCK:
        text = spec_text(factory, spec_locate(factory, number), "tasks.md")
    if text is None:
        return None
    return len(set(BLOCK_RE.findall(text)))


def children_mark(factory: Path, number: int):
    """implementing 的規格，簽名多帶的記號。回 (記號, open_children 的結果, 塊數)。

    帶掛了幾筆子任務：規格站補一塊、開了子任務，照 6.2 留在 fac-needs-spec 等它，
    標籤、phase、三道核准都沒變，只有筆數變了。不帶的話派工判成停下來，換成 fac-needs-decision（腳手架 #129）。
    新的那一筆關了，筆數也跟派它時不一樣，所以會再派規格站回來收尾。
    掛上的比 tasks.md 的塊數少，再帶「開了 N/M 塊」（腳手架 #122）。

    派它時與它結束時都用這一個，兩邊的記號才比得起來。"""
    got = open_children(factory, number)
    blocks = spec_blocks(factory, number)
    total = got[1] if got else 0
    mark = f"|子任務{total}筆"
    if blocks and total < blocks:
        mark += f"|開了{total}/{blocks}塊"
    return mark, got, blocks


_DEFAULT_BRANCH = {}


def default_branch(factory: Path) -> str:
    key = str(factory)
    if key not in _DEFAULT_BRANCH:
        out = git(["symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD"], factory, check=False).stdout.strip()
        if not out:
            out = subprocess.run(["gh", "repo", "view", "--json", "defaultBranchRef", "-q", ".defaultBranchRef.name"],
                                 cwd=factory, capture_output=True, text=True).stdout.strip()
            out = out or "main"
        _DEFAULT_BRANCH[key] = out.removeprefix("origin/")
    return _DEFAULT_BRANCH[key]


def spec_branch_ref(factory: Path, number) -> str | None:
    """origin/spec/<n> 在、而且還沒合併進預設分支，回它。不然 None —— 規格在預設分支上（腳手架 #172）。"""
    ref = f"origin/spec/{number}"
    if git(["rev-parse", "--verify", "--quiet", f"refs/remotes/{ref}"], factory, check=False).returncode != 0:
        return None
    if git(["merge-base", "--is-ancestor", ref, f"origin/{default_branch(factory)}"],
           factory, check=False).returncode == 0:
        return None
    return ref


def spec_locate(factory: Path, number: int):
    """這筆任務的規格在哪。回 (ref, feature)，ref 是 None 表示讀主 checkout。找不到回 None。

    還沒合併的 spec/<n> 優先：寫到一半、核准到一半的規格只在那裡。
    不然讀 origin 的預設分支，不讀主 checkout。合併了沒看的是 fetch 過的 origin，
    主 checkout 有工人在跑時卻不 pull：規格剛合併的那一段會讀不到它，母任務被當成還沒寫規格的新任務（腳手架 #214）。
    沒有 origin 才讀主 checkout。
    用 spec.json 裡的 issue 欄位對，不從目錄名猜。"""
    base = f"origin/{default_branch(factory)}"
    has_base = git(["rev-parse", "--verify", "--quiet", f"refs/remotes/{base}"], factory, check=False).returncode == 0
    for ref in (spec_branch_ref(factory, number), base if has_base else None):
        if not ref:
            continue
        # 一次 grep 先篩，不用每一份規格都起一個 git。子任務或別處剛好有同一個字樣的，下面解析 json 再確認。
        hits = git(["grep", "-l", "-z", "-E", f'"issue"[[:space:]]*:[[:space:]]*{number}([^0-9]|$)', ref,
                    "--", "specs/*/spec.json"], factory, check=False).stdout.split("\0")
        for hit in hits:
            parts = hit.removeprefix(f"{ref}:").split("/")
            if len(parts) != 3:
                continue
            text = git(["show", f"{ref}:{'/'.join(parts)}"], factory, check=False)
            try:
                if text.returncode == 0 and json.loads(text.stdout).get("issue") == number:
                    return ref, parts[1]
            except ValueError:
                continue
    if has_base:
        return None
    for path in sorted((factory / "specs").glob("*/spec.json")):
        try:
            d = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if d.get("issue") == number:
            return None, path.parent.name
    return None


def spec_text(factory: Path, loc, name: str):
    """規格目錄裡一個檔案的內容。讀不到回 None。"""
    if not loc:
        return None
    ref, feature = loc
    if ref is None:
        path = factory / "specs" / feature / name
        return path.read_text(encoding="utf-8") if path.is_file() else None
    done = git(["show", f"{ref}:specs/{feature}/{name}"], factory, check=False)
    return done.stdout if done.returncode == 0 else None


def spec_for(factory: Path, number: int):
    # fetch --prune 先刪 spec/<n> 才更新預設分支。別的執行緒正在 fetch 時讀，兩邊都找不到（腳手架 #214）。
    with FETCH_LOCK:
        text = spec_text(factory, spec_locate(factory, number), "spec.json")
    try:
        return json.loads(text) if text else None
    except ValueError:
        return None


def spec_waiting(spec):
    """產出了但還沒核准的那一道。有就是關卡，不派工。"""
    approvals = spec.get("approvals") or {}
    for stage in SPEC_STAGES:
        a = approvals.get(stage) or {}
        if a.get("generated") and not a.get("approved"):
            return stage
    return None


def note_waiting(factory: Path, state, key: str, sig: str):
    """規格停在待核准，把當下的簽名記下來，跟停在不派工的標籤同一套（腳手架 #216）。

    不記的話，同一道連續退回兩次，兩次的 spec.json 長得一樣，派工看不出中間寫完過，第二次判成已經派過了。"""
    with WRITE_LOCK:
        if state.get(key) != sig:
            state[key] = sig
            save_state(factory, state)


def signature(label, spec):
    """上一次派工時這筆任務長什麼樣。不一樣了就再派一次。

    只記標籤不夠：任務退回到派過的標籤，或規格站同一個標籤要跑好幾道，
    標籤都一樣，派工就會以為派過了。"""
    if not spec:
        return label
    approvals = spec.get("approvals") or {}
    marks = "".join(
        ("g" if (approvals.get(s) or {}).get("generated") else "-")
        + ("a" if (approvals.get(s) or {}).get("approved") else "-")
        for s in SPEC_STAGES
    )
    return f"{label}|{spec.get('phase', '')}|{marks}"


def write_answers(factory: Path, cwd: Path, number: int):
    """上一輪停下來的任務再派一次：把那次之後的留言與現在的內文抄給工人（腳手架 #116）。

    廠主的答案可能寫在留言，也可能直接改內文。工人照樣只讀一邊 —— 跟退回的一輪（#100）同一套。"""
    done = subprocess.run(["gh", "issue", "view", str(number), "--json", "body,comments"],
                          cwd=factory, capture_output=True, text=True)
    path = cwd / ANSWER_FILE.format(n=number)
    path.parent.mkdir(parents=True, exist_ok=True)
    if done.returncode != 0:
        path.write_text(f"# #{number} 上一輪停下來了\n\n**讀不到任務。** 自己跑 `gh issue view {number} --comments` 補讀。\n",
                        encoding="utf-8")
        return
    d = json.loads(done.stdout)
    comments = d.get("comments") or []
    stops = [i for i, c in enumerate(comments)
             if (c.get("body") or "").startswith("派工：") and "停下來" in (c.get("body") or "")]
    after = comments[stops[-1] + 1:] if stops else comments
    after = [c for c in after if not (c.get("body") or "").startswith("派工：")]
    lines = [f"# #{number} 上一輪停下來了，這是之後的回答", "",
             "派工抄的。廠主的答案在下面的留言，或在內文裡（他可能直接改了內文）。兩邊都讀。", "",
             "## 任務內文（現在的）", "", (d.get("body") or "").strip(), "",
             "## 停下來之後的留言", ""]
    if not after:
        lines += ["**沒有任何留言。** 答案只可能在內文。內文也沒有就再停一次，說清楚還缺什麼。"]
    for c in after:
        lines += [f"### {c.get('createdAt', '')}", "", (c.get("body") or "").strip(), ""]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"       上一輪停下來了。{len(after)} 則留言與內文抄進 {ANSWER_FILE.format(n=number)}")


def to_decision(factory: Path, number: int, sig: str):
    """工人停下來：把任務換到 fac-needs-decision（腳手架 #116）。回原本的標籤，換不了回 None。

    不換的話任務以原站的樣子卡著，控制台不把它算進待決定；廠主回答了，簽名也沒變，不會再派。"""
    label = sig.split("|")[0]
    args = ["--add-label", STOPPED_LABEL]
    if label.startswith("fac-") and label != STOPPED_LABEL:
        args += ["--remove-label", label]
    done = gh_edit(factory, number, args)
    return label if done.returncode == 0 else None


def autopilot(conf):
    """回 (設定, 問題)。沒開回 (None, None)。開了但沒有廠主原話，回 (None, 為什麼不生效)。"""
    a = (conf.get("dispatch") or {}).get("autopilot") or {}
    if not a.get("enabled"):
        return None, None
    quote = ((a.get("confirmed") or {}).get("quote") or "").strip()
    if not quote:
        return None, ("dispatch.autopilot 開了，但 confirmed.quote 是空的，所以不生效。"
                      "要先跟廠主說嚴重性，貼他確認的那一句原話")
    when = a.get("when", "all")
    if when != "all" and not (isinstance(when, dict) and when.get("labels")):
        return None, "dispatch.autopilot.when 要是 \"all\" 或 {\"labels\": [...]}，所以不生效"
    return a, None


def gate_presets(factory: Path):
    """模式的標籤 → (名字, 五格)。讀不到回空的：那就沒有任何標籤蓋得過預設。"""
    try:
        d = json.loads((factory / GATES_FILE).read_text(encoding="utf-8"))
        return {p["label"]: (p["name"], {g: p["gates"][g] for g in GATE_IDS}) for p in d["presets"]}
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def reviewed_label(factory: Path):
    return load_json(factory, GATES_FILE).get("reviewed_label") or "fac-gate-reviewed"


def parent_for_gates(factory: Path, number: int):
    """主任務的編號，沒有回 0，讀不到回 None。parent_of 兩種都回空的，這裡要分開：
    讀不到當成沒有的話，主任務設得比較嚴時會照預設放行。"""
    if number in _PARENTS:
        return _PARENTS[number]
    done = subprocess.run(
        ["gh", "issue", "view", str(number), "--json", "parent", "--jq", ".parent.number // 0"],
        cwd=factory, capture_output=True, text=True,
    )
    if done.returncode != 0 or not done.stdout.strip().isdigit():
        return None
    _PARENTS[number] = int(done.stdout.strip())
    return _PARENTS[number]


def labels_of(factory: Path, number: int):
    """這筆任務的標籤。排任務時讀過就用那一份。讀不到回 None。"""
    if number in _OPEN_LABELS:
        return _OPEN_LABELS[number]
    done = subprocess.run(
        ["gh", "issue", "view", str(number), "--json", "labels", "--jq", "[.labels[].name]"],
        cwd=factory, capture_output=True, text=True,
    )
    return json.loads(done.stdout or "[]") if done.returncode == 0 else None


def gates_for(factory: Path, conf, ap, number: int, labels):
    """這一筆在五格上停不停（腳手架 #188）。回 {"gates": 五格, "ap": 派工替廠主過關卡時的依據}。

    順序：任務自己的模式標籤 → 主任務的 → factory.json 的 dispatch.gates → 舊的 dispatch.autopilot。
    一筆帶兩個模式標籤，每一格照嚴的。讀不到主任務就五格都停，這一輪不放行，下一輪再看。"""
    presets = gate_presets(factory)
    at, names, seen = number, labels, set()
    while presets:
        hit = [presets[n] for n in names if n in presets]
        if hit:
            gates = {g: "stop" if any(p[g] == "stop" for _, p in hit) else "auto" for g in GATE_IDS}
            where = "這一筆" if at == number else f"主任務 #{at}"
            return {**gate_result(conf, gates, f"{where}的模式標籤：{'、'.join(n for n, _ in hit)}"),
                    "inherited": at != number}
        seen.add(at)
        at = parent_for_gates(factory, at)
        if at == 0 or at in seen:
            break
        names = labels_of(factory, at) if at else None
        if names is None:
            print(f"#{number:<5} 讀不到主任務的標籤，不知道關卡怎麼設。這一輪五格都停")
            return {**gate_result(conf, dict(ALL_STOP), "讀不到主任務"), "unread": True}
    mine = (conf.get("dispatch") or {}).get("gates")
    if mine is not None:
        # 寫壞的設定 fresh_conf 擋掉了。一開頭就是壞的會走到這裡：五格都停。
        gates = dict(ALL_STOP) if gates_problem(mine) else {g: mine.get(g, "stop") for g in GATE_IDS}
        return gate_result(conf, gates, "factory.json 的 dispatch.gates")
    if autopilot_covers(factory, ap, number, labels):
        return {"gates": dict(ALL_AUTO), "ap": ap}
    return {"gates": dict(LEGACY_GATES), "ap": None}


def nothing_to_see(factory: Path, outcomes, number: int, rule):
    """停在「看證據後合併」，而關卡上沒有東西可看：派工替廠主合併（腳手架 #220）。回 (合併的依據或 None, 說明)。

    廠主在主任務貼 PM 的模式是要看畫面，而沒有畫面的那幾塊也跟著停，證據只有一張首頁。那是空關卡。
    四件全部成立才放行，少一件就照舊停：停是從主任務沿用的、證據寫明整筆沒有可操作的畫面、
    好撤銷 × 小範圍、CI 全綠。廠主看過嚴重性之後確認的，2026-12-11。

    這裡只看要不要放行。能不能合併（衝突、勾選、隊列）照舊由 autopilot_merge 看。"""
    if not rule.get("inherited"):
        return None, ""
    done = subprocess.run(["gh", "pr", "view", f"task/{number}", "--json", "headRefOid,statusCheckRollup,comments"],
                          cwd=factory, capture_output=True, text=True)
    if done.returncode != 0:
        return None, ""
    d = json.loads(done.stdout)
    bodies = [c.get("body") or "" for c in d.get("comments") or []]
    risk = next((b for b in reversed(bodies) if b.startswith(RISK_HEAD)), "")
    evidence = next((b for b in reversed(bodies) if b.startswith(EVIDENCE_HEAD)), "")
    if not NO_SCREEN_RE.search(evidence):
        return None, ""
    m = QUADRANT_RE.search(risk)
    if not m or m.groups() != ("好撤銷", "小範圍"):
        return None, "沒有可操作的畫面，但不是好撤銷 × 小範圍"
    held = (outcomes.get(AUTOPILOT_KEY) or {}).get(str(number)) or {}
    if reviewed_head(factory, d.get("headRefOid") or "", risk, evidence, held) is None:
        return None, "沒有可操作的畫面，但風險說明或證據不是對現在的 head 寫的"
    checks = d.get("statusCheckRollup") or []
    if any((c.get("conclusion") or "").upper() in CI_RED for c in checks):
        return None, "沒有可操作的畫面，但 CI 紅了"
    if not checks or any((c.get("conclusion") or c.get("state") or "").upper() not in CI_OK for c in checks):
        return None, "沒有可操作的畫面，等 CI 全綠"
    ap = dict(rule["ap"])
    ap["setting"] = f"{ap['setting']}。這一筆整筆沒有可操作的畫面，沒有東西可看，派工替廠主過（腳手架 #220）"
    ap["no_screen"] = True
    return ap, ""


def gate_result(conf, gates, where):
    d = conf.get("dispatch") or {}
    auto = "、".join(g for g in GATE_IDS if gates[g] == "auto") or "沒有"
    return {"gates": gates, "ap": {
        "setting": f"{where}。派工替廠主過的：{auto}",
        "merge_method": d.get("merge_method") or (d.get("autopilot") or {}).get("merge_method", "merge"),
    }}


def gates_line(gates):
    return "，".join(f"{g} {'停' if gates.get(g, 'stop') == 'stop' else '自動'}" for g in GATE_IDS)


def hold_review(factory: Path, outcomes, number: int, label: str):
    """審查那一格要廠主看。在任務上說一次，同一個 head 不重貼。"""
    mine = outcomes.setdefault(REVIEW_HOLD_KEY, {}).setdefault(str(number), {})
    key, head = str(number), remote_head(factory, number)
    if mine.get("asked") == head:
        return
    seen = reviewed_label(factory)
    tmp = factory / ".factory" / "tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    path = tmp / f"review-gate-{number}.md"
    path.write_text(
        f"派工：審查站寫好風險說明了（`{label}`，`{head[:7]}`），等你看。\n\n"
        f"- 可以往下走：在這一筆任務貼 `{seen}`。派工會派驗證站，並撕掉它。\n"
        f"- 要改：把 `{label}` 換成 `fac-ready`，並在 PR 上寫要改什麼。\n", encoding="utf-8")
    done = subprocess.run(["gh", "issue", "comment", key, "--body-file", str(path)],
                          cwd=factory, capture_output=True, text=True)
    if done.returncode == 0:
        mine["asked"] = head
        save_json(factory, OUTCOME_FILE, outcomes)


def risk_mismatch(factory: Path, number: int):
    """審查站往前了，最新的風險說明是不是對 PR 現在的 head 寫的（腳手架 #205）。

    回 None 是對得上，或這一次讀不到 —— 讀不到不重跑，後面的 autopilot_merge 還會再看一次。
    對不上回 (完整的 head, 那則留言的第一行)。完全沒有風險說明，第一行回空字串。"""
    done = subprocess.run(["gh", "pr", "view", f"task/{number}", "--json", "headRefOid,comments"],
                          cwd=factory, capture_output=True, text=True)
    if done.returncode != 0:
        return None
    try:
        d = json.loads(done.stdout)
    except ValueError:
        return None
    head = d.get("headRefOid") or ""
    if not head:
        return None
    bodies = [c.get("body") or "" for c in d.get("comments") or []]
    risk = next((b for b in reversed(bodies) if b.startswith(RISK_HEAD)), "")
    if first_line_has(risk, head):
        return None
    return head, (risk.splitlines() or [""])[0]


def review_passed(factory: Path, outcomes, number: int, labels) -> bool:
    """廠主看過這一輪的風險說明了沒：貼了標籤，或同一個 head 看過了。

    標籤派驗證站時就撕掉。驗證站停下來、廠主把任務送回來時 head 沒變，不用再看一次。"""
    if reviewed_label(factory) in labels:
        return True
    head = ((outcomes.get(REVIEW_HOLD_KEY) or {}).get(str(number)) or {}).get("passed")
    return bool(head) and head == remote_head(factory, number)


def edit_labels(factory: Path, number: int, add=(), remove=()):
    args = [x for n in add for x in ("--add-label", n)] + [x for n in remove for x in ("--remove-label", n)]
    return gh_edit(factory, number, args).returncode == 0


# GitHub 暫時出錯的樣子：5xx、逾時、連線斷掉。換標籤遇到它就隔一下重試（腳手架 #197）。
TRANSIENT_RE = re.compile(r"\b5\d\d\b|timed? ?out|timeout|connection|EOF|temporar"
                          r"|something went wrong while executing", re.I)


def gh_edit(factory: Path, number: int, args):
    """gh issue edit，GitHub 暫時出錯就重試兩次（腳手架 #197）。

    換標籤斷在一半，任務會變成「開著、沒有狀態標籤」，被當成新任務送進入口站。
    其他錯誤（標籤不存在、沒有權限）不重試：再試一次也一樣。"""
    for wait_s in (5, 20, None):
        done = subprocess.run(["gh", "issue", "edit", str(number), *args],
                              cwd=factory, capture_output=True, text=True)
        if done.returncode == 0 or wait_s is None or not TRANSIENT_RE.search(done.stderr or ""):
            return done
        time.sleep(wait_s)
    return done


def orphan_label(factory: Path, number: int):
    """沒有狀態標籤的任務，看 task/<編號> 的 PR 該補回哪個標籤（腳手架 #197）。

    回 (標籤, 說明)。沒有 PR 回 (None, None)，照舊派入口站。讀不到回 ("讀不到", 說明)，這一次不派：
    讀不到當成沒有 PR 的話，正是 GitHub 出錯的那幾分鐘把做完的任務送回入口站。"""
    done = subprocess.run(
        ["gh", "pr", "list", "--head", f"task/{number}", "--state", "all", "--json", "state"],
        cwd=factory, capture_output=True, text=True,
    )
    if done.returncode != 0:
        return "讀不到", f"讀不到 task/{number} 的 PR：{(done.stderr or '').strip()[-120:]}"
    try:
        states = {p.get("state") for p in json.loads(done.stdout or "[]")}
    except ValueError:
        return "讀不到", f"task/{number} 的 PR 讀回來不是 JSON"
    if "MERGED" in states:
        return SHIP_LABEL, f"task/{number} 的 PR 已經合併。補回 {SHIP_LABEL}，交給上線站收尾"
    if "OPEN" in states:
        return "fac-in-pr", f"task/{number} 的 PR 開著。補回 fac-in-pr"
    return None, None


def gate_shift(factory: Path, conf, number: int, before, after):
    """關卡標籤從 before 變成 after，這一筆實際停的格是變多還是變少（腳手架 #211）。

    比的是五格的結果，不是標籤的名字：貼一張模式標籤是收緊還是放鬆，看它蓋過的那一份預設。
    回 "keep" 是沒有任何一格放鬆；"looser" 是只有放鬆；"unclear" 是有鬆有緊，或讀不到主任務。"""
    if parent_for_gates(factory, number) is None:
        return "unclear"
    ap, _ = autopilot(conf)
    old = gates_for(factory, conf, ap, number, before)
    new = gates_for(factory, conf, ap, number, after)
    if old.get("unread") or new.get("unread"):
        return "unclear"
    old, new = old["gates"], new["gates"]
    looser = any(old[g] == "stop" and new[g] == "auto" for g in GATE_IDS)
    stricter = any(old[g] == "auto" and new[g] == "stop" for g in GATE_IDS)
    return "keep" if not looser else "unclear" if stricter else "looser"


def guard_gate_labels(factory: Path, conf, number: int, before, prefix=""):
    """工人跑的那段時間，關卡的標籤被放鬆過就改回去（腳手架 #188）。

    工人拿得到 gh issue edit，而標籤決定這一筆停不停。只寫在 skill 裡，它就放寬得了自己的關卡。
    派工分不出是工人還是廠主貼的（同一個帳號），所以看改的方向（腳手架 #211）：

    - 收緊：留著。工人替自己加關卡沒有好處，而廠主常常是看到任務開始跑了才想到要停。
    - 放鬆：改回去，並在任務上說。是廠主貼的就再貼一次。
    - 分不出：改回去，回說明文字，呼叫的人要把任務停下來。只改回去的話，同一次重排就照預設替廠主核准，
      留言還沒人看到。其他情況回空字串。"""
    presets, seen = set(gate_presets(factory)), reviewed_label(factory)
    done = subprocess.run(
        ["gh", "issue", "view", str(number), "--json", "labels", "--jq", "[.labels[].name]"],
        cwd=factory, capture_output=True, text=True,
    )
    if done.returncode != 0:
        print(f"{prefix}       讀不到標籤，沒有比關卡標籤有沒有被動過")
        return ""
    now = set(json.loads(done.stdout or "[]"))
    was = set(before) & presets
    add, drop = was - now, (now & presets) - was
    shift = "keep"
    if add or drop:
        # 比五格時只換模式標籤。其他標籤用現在的，舊的 autopilot 範圍可能看它們。
        shift = gate_shift(factory, fresh_conf(factory, conf), number, sorted((now - presets) | was), sorted(now))
        if shift == "keep":
            print(f"{prefix}       工人跑的時候關卡標籤變了，沒有變鬆。留著，下一次重排照它")
            add, drop = set(), set()
    if seen in now:
        drop.add(seen)
    if not add and not drop:
        return ""
    ok = edit_labels(factory, number, sorted(add), sorted(drop))
    what = "、".join([f"撕掉 `{n}`" for n in sorted(drop)] + [f"貼回 `{n}`" for n in sorted(add)])
    print(f"{prefix}       工人跑的時候關卡標籤變了。{what}{'' if ok else '，但改不動'}")
    note = f"派工：工人在跑的時候，這一筆的關卡標籤變了。{what}{'。' if ok else '，**但改不動，要你手動改**。'}"
    if shift == "unclear":
        return note
    subprocess.run(
        ["gh", "issue", "comment", str(number), "--body",
         f"{note}\n\n工人不能改自己的關卡。是你改的話，現在再貼一次。"],
        cwd=factory, capture_output=True, text=True)
    return ""


def gate_hold(factory: Path, state, number: int, note: str, prefix=""):
    """分不出關卡標籤是收緊還是放鬆：任務停在 fac-needs-decision 等廠主，不照預設往下走（腳手架 #211）。

    已經停在不派工的標籤（含工人停下來的那一條路）就不換，只留言。"""
    labels = None
    done = subprocess.run(
        ["gh", "issue", "view", str(number), "--json", "state,labels"],
        cwd=factory, capture_output=True, text=True,
    )
    if done.returncode == 0:
        d = json.loads(done.stdout or "{}")
        if d.get("state") == "CLOSED":
            return
        labels = [l["name"] for l in d.get("labels", [])]
    label = status_label(labels) if labels is not None else None
    back = None
    if label and (DISPATCH.get(label, (None,))[0] or label == SHIP_LABEL):
        back = to_decision(factory, number, label)
        if back:
            with WRITE_LOCK:
                state[str(number)] = STOPPED_LABEL
                save_state(factory, state)
    how = (f"任務換成了 `{STOPPED_LABEL}`。要停在哪就貼那個模式的標籤，然後把標籤換回 `{back}`。" if back
           else "要停在哪就貼那個模式的標籤，再讓任務往下走。")
    print(f"{prefix}       分不出關卡是收緊還是放鬆。" + (f"換成 {STOPPED_LABEL}，等廠主" if back else "留言等廠主"))
    subprocess.run(
        ["gh", "issue", "comment", str(number), "--body",
         f"{note}\n\n分不出是收緊還是放鬆，所以不照預設往下走。{how}"],
        cwd=factory, capture_output=True, text=True)


def autopilot_covers(factory: Path, ap, number: int, labels):
    """這筆任務在不在 autopilot 的範圍裡。條件看任務自己的標籤，沒有就看它的父任務 ——
    規格站拆出的子任務不帶廠主貼在原任務上的標籤。"""
    if ap is None:
        return False
    when = ap.get("when", "all")
    if when == "all":
        return True
    want = set(when.get("labels") or [])
    if want & set(labels):
        return True
    parent = parent_of(factory, number)
    if not parent:
        return False
    done = subprocess.run(
        ["gh", "issue", "view", parent, "--json", "labels", "--jq", "[.labels[].name]"],
        cwd=factory, capture_output=True, text=True,
    )
    if done.returncode != 0:
        return False
    return bool(want & set(json.loads(done.stdout or "[]")))


def parent_of(factory: Path, number: int):
    """掛在哪一筆底下（GitHub 的 sub-issue）。沒有或讀不到回空字串。"""
    done = subprocess.run(
        ["gh", "issue", "view", str(number), "--json", "parent", "--jq", ".parent.number // empty"],
        cwd=factory, capture_output=True, text=True,
    )
    return done.stdout.strip() if done.returncode == 0 else ""


def conflict_files(factory: Path, base: str, number: int):
    """PR 跟 base 衝突的檔案。用 git merge-tree 在記憶體裡合一次，不碰主 checkout 的檔案。算不出來回空清單。"""
    if not base:
        return []
    if git(["fetch", "-q", "origin", base, f"task/{number}"], factory, check=False).returncode != 0:
        return []
    done = git(["merge-tree", "--write-tree", "--name-only", "--no-messages",
                f"origin/{base}", f"origin/task/{number}"], factory, check=False)
    if done.returncode != 1:
        # 0 是沒有衝突（GitHub 還沒重算），其他是出錯。
        return []
    return list(dict.fromkeys(l for l in done.stdout.splitlines()[1:] if l.strip()))


def reworked_on(held, number: int):
    """這一筆上一次被 autopilot 退回實作時的 head。衝突與 CI 紅共用（腳手架 #166）。"""
    mine = held.get(str(number)) or {}
    return mine.get("reworked") or mine.get("conflict") or ""


def send_to_implement(factory: Path, outcomes, held, number: int, head: str, reason: str, body: str,
                      label: str = SHIP_LABEL):
    """派工走回頭的箭頭：留言寫明為什麼、從 label 換回 fac-ready。回 (結果, 理由)。

    留言開頭是「## autopilot 退回實作」或「## 派工退回實作」，不是「派工：」—— write_rework 只略過後者，
    所以下一輪它會進 rework.md，就是實作站這一輪的範圍。"""
    tmp = factory / ".factory" / "tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    path = tmp / f"autopilot-{number}.md"
    path.write_text(body, encoding="utf-8")
    done = gh_edit(factory, number, ["--remove-label", label, "--add-label", "fac-ready"])
    if done.returncode != 0:
        return "stop", f"{reason}。要退回實作，但換不了標籤：{done.stderr.strip()[-200:]}"
    subprocess.run(["gh", "issue", "comment", str(number), "--body-file", str(path)],
                   cwd=factory, capture_output=True, text=True)
    held.setdefault(str(number), {}).update(
        {"reworked": head, "reason": None, "back": reason, "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")})
    if (held.get(UPDATING_KEY) or {}).get("number") == number:
        held.pop(UPDATING_KEY)
    save_json(factory, OUTCOME_FILE, outcomes)
    return "reworked", reason


def autopilot_conflict(factory: Path, outcomes, held, number: int, d):
    """PR 跟 base 衝突。規格拆出的兄弟塊，派工自己走回頭的箭頭（腳手架 #130）。回 (結果, 理由)：reworked 或 stop。

    同一個功能的幾塊並行做、碰同一批檔案，先合併一塊，後面的幾乎一定衝突。
    解衝突是實作站的事，不是要廠主判斷的事。所以派工在任務上寫明哪幾個檔案衝突、換回 fac-ready，
    下一輪實作站在同一個 PR 上解，審查與驗證照常對新的 head 重跑。關卡不少一個。

    不是兄弟塊的照樣停：衝突的對象不是同一個功能，兩邊誰該讓是廠主的事。
    同一個 head 退回過一次還衝突，也停 —— 實作站沒解掉，再退回只是繞圈。計數跟 CI 紅共用。"""
    head = d.get("headRefOid") or ""
    pr = str(d["number"])
    base = d.get("baseRefName") or ""
    files = conflict_files(factory, base, number)
    reason = "PR 有衝突" + (f"：{'、'.join(files[:4])}" + ("……" if len(files) > 4 else "") if files else "")
    parent = parent_of(factory, number)
    if not parent:
        return "stop", f"{reason}。它不是規格拆出的子任務，autopilot 不退回"
    if head and reworked_on(held, number) == head:
        return "stop", f"{reason}。對 {head[:7]} 退回過一次了，還是不行"
    listed = "\n".join(f"- `{f}`" for f in files[:20]) if files else \
        f"- 派工算不出來。自己把 `{base}` 合進來看"
    body = (f"## autopilot 退回實作：PR #{pr} 跟 `{base}` 衝突\n\n"
            f"這一筆是母任務 #{parent} 拆出的一塊。並行的幾塊碰同一批檔案時，先合併的會讓後面的衝突。"
            "autopilot 開著，所以派工自己走回頭的箭頭，不停下來等廠主（腳手架 #130）。\n\n"
            f"衝突的檔案：\n\n{listed}\n\n"
            f"實作站：在同一個 PR 分支上把 `{base}` 合進來，解掉衝突，推上去，換回 `fac-in-pr`。"
            f"**範圍只有解衝突**：讓這一塊在新的 `{base}` 上照原本的樣子動，同時不弄壞先合併的那一塊。不加別的。\n\n"
            f"審查站與驗證站會對新的 head 重跑。autopilot 等新的風險說明與證據才合併。\n")
    return send_to_implement(factory, outcomes, held, number, head, reason, body)


def broken_section(tail):
    """驗證站寫的「產品走不到任務寫的畫面」那一段，不含標題與後面的工廠回饋。沒有那個標題回 None。"""
    at = next((i for i, l in enumerate(tail) if BROKEN_RE.match(l)), None)
    if at is None:
        return None
    out = []
    for l in tail[at + 1:]:
        if re.match(r"^#{1,2}\s", l) or l.startswith("動作紀錄："):
            break
        out.append(l)
    return "\n".join(out).strip()


def verify_broken(factory: Path, outcomes, number: int, label: str, checked: str, tail):
    """驗證站看到產品壞了：退回實作站（腳手架 #219）。回 (結果, 理由)：reworked、stop，或 (None, "") 表示不是這種情況。

    以前停在 fac-needs-decision 等廠主說一句「退回」，而那裡沒有東西要他判斷。
    不分關卡怎麼設：退回不放行任何東西，審查與驗證照常對新的 head 重跑。
    checked 是驗證站那個 worktree 停的 commit。同一個 head 退回過一次就停，計數跟衝突、CI 紅共用。"""
    seen = broken_section(tail)
    if seen is None:
        return None, ""
    reason = "預覽是好的，產品走不到任務寫的畫面"
    if not seen:
        return "stop", f"{reason}，但驗證站沒有寫看到什麼"
    head = remote_head(factory, number)
    if not head or head != checked:
        return "stop", f"{reason}，但 PR 的 head 讀不到或變了，不知道它看的是不是現在這一版"
    held = outcomes.setdefault(AUTOPILOT_KEY, {})
    if reworked_on(held, number) == head:
        return "stop", f"{reason}。對 {head[:7]} 退回過一次了，還是不行"
    body = (f"## 派工退回實作：{reason}\n\n"
            f"驗證站對 `{head[:7]}` 起了預覽、重置了初始資料，都成功，但操作之後到不了任務寫的畫面（腳手架 #219）。\n\n"
            f"它看到的：\n\n{seen}\n\n"
            "操作的步驟在 PR 最後一則「## 證據 —」留言。\n\n"
            "實作站：先照 fac-implement 3.1.1.2 在預覽裡重現，找到原因再改。補一條修之前會紅的測試。"
            "在同一個 PR 分支上修，推上去，換回 `fac-in-pr`。**範圍只有這件事**，不加別的。\n\n"
            "審查站與驗證站會對新的 head 重跑。\n")
    return send_to_implement(factory, outcomes, held, number, head, reason, body, label)


def failed_lines(factory: Path, checks):
    """紅掉的 CI 印了什麼。從 detailsUrl 認出 run，讀 --log-failed，挑 error 那幾行。讀不到回空清單。"""
    runs = []
    for c in checks:
        m = RUN_URL_RE.search(c.get("detailsUrl") or "")
        if m and (c.get("conclusion") or "").upper() in CI_RED and m.group(1) not in runs:
            runs.append(m.group(1))
    lines = []
    for run in runs[:2]:
        done = subprocess.run(["gh", "run", "view", run, "--log-failed"],
                              cwd=factory, capture_output=True, text=True)
        if done.returncode != 0:
            continue
        # 每一行是「job<TAB>step<TAB>時間 內容」。只留內容。
        got = [LOG_TIME_RE.sub("", l.split("\t")[-1]).rstrip() for l in done.stdout.splitlines()]
        got = [l for l in got if l.strip()]
        # 同一個錯誤常印好幾次（重試、多個 step）。一樣的只留一行。
        hit = list(dict.fromkeys(l for l in got if ERROR_LINE_RE.search(l)))
        lines += (hit or got)[-CI_LOG_LINES:]
    return [l[:300] for l in lines[-CI_LOG_LINES:]]


def autopilot_ci_red(factory: Path, outcomes, held, number: int, d, bad, auto: bool = True):
    """PR 的 CI 紅了。那是實作站的事，不是要廠主判斷的事：比照衝突退回（腳手架 #166）。

    auto 是 False 時，是關卡停在看證據的那一筆（腳手架 #233），留言不說 autopilot。

    跟衝突不同，不限規格拆出的子任務 —— CI 紅沒有「兩邊誰該讓」的問題。
    同一個 head 退回過一次還紅就停，計數跟衝突共用。flaky 不另外分辨：紅兩次就停，已經擋住重跑。"""
    head = d.get("headRefOid") or ""
    pr = str(d["number"])
    reason = f"CI 沒有全綠：{'、'.join(bad[:4])}"
    if head and reworked_on(held, number) == head:
        return "stop", f"{reason}。對 {head[:7]} 退回過一次了，還是不行"
    lines = failed_lines(factory, d.get("statusCheckRollup") or [])
    log = ("```\n" + "\n".join(lines) + "\n```") if lines else \
        f"派工讀不到失敗的那幾行。自己跑 `gh pr checks {pr}`，找紅的那一個看 log。"
    who, why = ("autopilot", "autopilot 開著，所以派工自己走回頭的箭頭，不停下來等廠主（腳手架 #166）。") if auto else \
        ("派工", "關卡停在看證據，但 CI 紅了廠主也只能退回，所以派工自己走回頭的箭頭（腳手架 #233）。"
                 "修好之後照樣停在看證據等廠主。")
    body = (f"## {who}退回實作：PR #{pr} 的 CI 紅了\n\n"
            f"紅的：{'、'.join(bad)}。head 是 `{head[:7]}`。"
            f"{why}\n\n"
            f"失敗的那幾行：\n\n{log}\n\n"
            "實作站：在同一個 PR 分支上修到 CI 綠，推上去，換回 `fac-in-pr`。"
            "**範圍只有讓 CI 綠**：多半是 base 上別的改動讓這一塊的型別或測試資料過時。不加別的。"
            "**不要刪測試或放寬檢查讓它綠** —— 審查站會列出來，autopilot 也就不會替你合併。\n\n"
            f"審查站與驗證站會對新的 head 重跑。同一個 head 再紅一次，{who}就停下來等廠主。\n")
    return send_to_implement(factory, outcomes, held, number, head, reason, body)


def evidence_ci_red(factory: Path, outcomes, number: int):
    """關卡停在看證據，而 PR 的 CI 紅了：退回實作站（腳手架 #233）。回 (結果, 理由)：reworked、stop，或 (None, "") 表示不是這種情況。

    紅的 PR 合併不了，廠主在關卡上能做的也只有退回。停在那裡就是空關卡，而且派工印「等 CI 全綠」，看起來像在跑。
    不分關卡怎麼設，跟 #219 同一條：退回不放行任何東西，修好之後照樣停在看證據。
    只認 CI_RED。還在跑的是等；被取消、要人按的照舊停。同一個 head 退回過一次還紅就停，計數跟衝突、CI 紅共用。"""
    done = subprocess.run(["gh", "pr", "view", f"task/{number}", "--json", "number,headRefOid,statusCheckRollup"],
                          cwd=factory, capture_output=True, text=True)
    if done.returncode != 0:
        return None, ""
    try:
        d = json.loads(done.stdout)
    except ValueError:
        return None, ""
    checks = d.get("statusCheckRollup") or []
    for c in checks:
        if (c.get("status") or "COMPLETED").upper() != "COMPLETED" or \
                (c.get("state") or "").upper() in ("PENDING", "EXPECTED"):
            return None, ""
    if not any((c.get("conclusion") or "").upper() in CI_RED for c in checks):
        return None, ""
    bad = [c.get("name") or c.get("context") or "?" for c in checks
           if (c.get("conclusion") or c.get("state") or "").upper() not in CI_OK]
    held = outcomes.setdefault(AUTOPILOT_KEY, {})
    return autopilot_ci_red(factory, outcomes, held, number, d, bad, auto=False)


def autopilot_source(ap):
    """派工替廠主過關卡的依據，(原話, 出處)。關卡設定沒有原話：記錄是那個 commit 或那張標籤。"""
    if ap.get("setting"):
        return None, ap["setting"]
    c = ap.get("confirmed") or {}
    return c.get("quote", "").strip(), f"factory.json 的 dispatch.autopilot（{c.get('source', '').strip() or '出處沒寫'}）"


def basis_rows(ap):
    quote, source = autopilot_source(ap)
    if quote is None:
        return f"| 依據 | 關卡設定。{source} |\n"
    return f"| 廠主原話 | {quote} |\n| 出處 | {source} |\n"


def autopilot_preapprove(factory: Path, ap, number: int, stage: str = "all"):
    """規格由派工替廠主核准。stage 是 all 就是預先核准後面每一道，不然只核准那一道。走 approve-spec.sh，跟廠主自己預先核准同一條路，
    所以 spec.json 的 preapproved 與任務上的留言一樣都有，只是出處寫 autopilot。"""
    loc = spec_locate(factory, number)
    if loc is None:
        return False
    quote, source = autopilot_source(ap)
    basis = ["--setting", source] if quote is None else ["--quote", quote, "--source", source]
    done = subprocess.run(
        [str(factory / ".factory" / "approve-spec.sh"), loc[1], stage, *basis],
        cwd=factory, capture_output=True, text=True,
    )
    if done.returncode != 0:
        print(f"       派工替廠主核准失敗：{(done.stderr or done.stdout).strip()[-400:]}")
        return False
    return True


def first_line_has(body: str, sha: str):
    return bool(body) and sha[:7] in body.splitlines()[0]


def reviewed_head(factory: Path, head: str, risk: str, evidence: str, updated):
    """風險說明與證據對的是哪一個 commit。回完整的 sha，找不到回 None。

    head 本身就是，回 head。不是的話，只認 autopilot 自己 update-branch 出來的那種 commit：
    GitHub 做的合併（committer 是 web-flow）、兩個 parent、第一個 parent 是 autopilot 記下來更新過的 head。
    這樣多出來的只有 base 上已經過了關卡的東西，而 CI 對新的 head 照樣要全綠（腳手架 #125）。"""
    h = head
    for _ in range(UPDATE_CHAIN_MAX):
        if first_line_has(risk, h) and first_line_has(evidence, h):
            return h
        if not updated.get("from"):
            return None
        done = subprocess.run(
            ["gh", "api", f"repos/{{owner}}/{{repo}}/commits/{h}", "--jq",
             "{p: [.parents[].sha], c: (.committer.login // \"\")}"],
            cwd=factory, capture_output=True, text=True,
        )
        if done.returncode != 0:
            return None
        c = json.loads(done.stdout or "{}")
        parents = c.get("p") or []
        if len(parents) != 2 or c.get("c") != "web-flow" or parents[0] not in updated.get("from", []):
            return None
        h = parents[0]
    return None


def merge_queue_on(factory: Path, base: str):
    """base 分支的 ruleset 有沒有 merge queue。讀不到當成沒有，照舊一筆一筆 update-branch。"""
    key = (str(factory), base)
    if key not in _QUEUE_CACHE:
        done = subprocess.run(
            ["gh", "api", f"repos/{{owner}}/{{repo}}/rules/branches/{base}", "--jq", '[.[].type] | index("merge_queue") != null'],
            cwd=factory, capture_output=True, text=True,
        )
        if done.returncode != 0:
            # 讀失敗不記下來，下一筆再問。記成「沒開」會讓這一輪全部改走一筆一筆跟上。
            return False
        _QUEUE_CACHE[key] = done.stdout.strip() == "true"
    return _QUEUE_CACHE[key]


def in_merge_queue(factory: Path, pr: str):
    """PR 在不在 merge queue 裡。讀不到回 None。"""
    done = subprocess.run(
        ["gh", "api", "graphql", "-f", f"query={IN_QUEUE_QUERY}",
         "-F", "owner={owner}", "-F", "repo={repo}", "-F", f"n={pr}",
         "--jq", ".data.repository.pullRequest.isInMergeQueue"],
        cwd=factory, capture_output=True, text=True,
    )
    if done.returncode != 0:
        return None
    return done.stdout.strip() == "true"


def enqueue(factory: Path, pr: str):
    """把 PR 送進 merge queue。回 None 是成功，不然回錯誤訊息。"""
    done = subprocess.run(["gh", "pr", "view", pr, "--json", "id", "--jq", ".id"],
                          cwd=factory, capture_output=True, text=True)
    if done.returncode != 0 or not done.stdout.strip():
        return f"讀不到 PR 的 id：{done.stderr.strip()[-200:]}"
    done = subprocess.run(
        ["gh", "api", "graphql", "-f", f"query={ENQUEUE_MUTATION}", "-f", f"id={done.stdout.strip()}"],
        cwd=factory, capture_output=True, text=True,
    )
    if done.returncode != 0:
        return done.stderr.strip()[-300:]
    return None


# 送進 merge queue 被拒，理由是必要檢查還沒跑完。GitHub 的原話例如：Required status check "factory-checks" is queued
CHECKS_PENDING_RE = re.compile(
    r"required status checks?\b.*\b(queued|in[ _]progress|pending|expected|waiting|requested)\b", re.I | re.S)


def enqueue_refused(err: str):
    """送不進 merge queue 時回 (結果, 理由)。必要檢查還沒跑完就等，下一次重排再送，不叫廠主（腳手架 #215）。"""
    if CHECKS_PENDING_RE.search(err) and not re.search(r"\bfail", err, re.I):
        return "wait", "必要檢查還沒跑完，下一次重排再送進 merge queue"
    return "stop", f"送不進 merge queue：{err}"


def merged_meanwhile(factory: Path, pr) -> bool:
    """要說「沒有合併」之前再看一次。列出 PR 之後、動手之前它可能合併了（腳手架 #215）。"""
    done = subprocess.run(["gh", "pr", "view", str(pr), "--json", "state", "--jq", ".state"],
                          cwd=factory, capture_output=True, text=True)
    return done.returncode == 0 and done.stdout.strip() == "MERGED"


def merge_group_runs(factory: Path, pr: str, since: str):
    """這個 PR 在 merge queue 裡跑過的 CI，since 之後的。merge group 的分支名是 gh-readonly-queue/<base>/pr-<N>-<sha>。
    讀不到回 None。"""
    done = subprocess.run(
        ["gh", "run", "list", "--event", "merge_group", "--limit", "100",
         "--json", "databaseId,status,conclusion,headBranch,createdAt,url"],
        cwd=factory, capture_output=True, text=True,
    )
    if done.returncode != 0:
        return None
    mark = f"/pr-{pr}-"
    return [r for r in json.loads(done.stdout or "[]")
            if mark in (r.get("headBranch") or "") and (r.get("createdAt") or "") >= since]


def kicked_by_front(factory: Path, run, base: str):
    """merge group 的 CI 紅了，那一組底下是不是疊著還沒合併的 PR（腳手架 #222）。

    分支名最後一段是這一組疊在哪個 commit 上。排第一的，那是當時的預設分支；
    排後面的，那是前一組合出來的 commit，前一筆合併了它才會進預設分支。
    它在預設分支裡，紅的就是這一筆跟現在的 base 合起來的樣子，合了 base 重現得出來。
    不在，就是前面那一筆也被踢了，紅的可能是它。認不出來或 fetch 失敗回 None。"""
    m = re.search(r"-([0-9a-f]{40})$", run.get("headBranch") or "")
    if not m or not fetch(factory):
        return None
    if git(["cat-file", "-e", f"{m.group(1)}^{{commit}}"], factory, check=False).returncode != 0:
        # 前一組沒合併，它的 commit 就不在任何分支上，fetch 不會帶回來。
        return True
    return git(["merge-base", "--is-ancestor", m.group(1), f"origin/{base}"], factory, check=False).returncode != 0


def queue_red(factory: Path, outcomes, held, number: int, d, run):
    """merge group 上的 CI 真的紅了：比照 autopilot_ci_red 退回實作站（腳手架 #222）。

    先合併的那一邊已經在預設分支上、過了關卡，要讓的是還沒合併的這一邊。
    同一個 head 退回過一次就停，計數跟衝突、CI 紅共用。"""
    head = d.get("headRefOid") or ""
    pr = str(d["number"])
    base = d.get("baseRefName") or default_branch(factory)
    reason = "merge queue 上的 CI 紅了"
    if head and reworked_on(held, number) == head:
        return "stop", f"{reason}。對 {head[:7]} 退回過一次了，還是不行"
    url = run.get("url") or ""
    lines = failed_lines(factory, [{"detailsUrl": url, "conclusion": "FAILURE"}])
    log = ("```\n" + "\n".join(lines) + "\n```") if lines else \
        f"派工讀不到失敗的那幾行。自己跑 `gh run view {run.get('databaseId')} --log-failed`。"
    body = (f"## autopilot 退回實作：PR #{pr} 在 merge queue 上的 CI 紅了\n\n"
            f"PR 自己的 CI 是綠的，跟現在的 `{base}` 合起來才紅。head 是 `{head[:7]}`。"
            f"**PR 的 checks 看不到原因**，紅的是這一次：{url}\n\n"
            f"失敗的那幾行：\n\n{log}\n\n"
            f"實作站：先把 `{base}` 合進這個 PR 分支。**git 不報衝突不代表沒事** —— 兩邊加在不同行，合得起來而型別或測試不過。"
            "合完跑 `checks.json` 的指令，重現上面那幾行，修到綠，推上去，換回 `fac-in-pr`。"
            f"`{base}` 上已經有的東西優先：同一個值有兩個名字，就改用先合併的那一個。"
            "**範圍只有讓它綠**，不加別的。**不要刪測試或放寬檢查讓它綠**。\n\n"
            "審查站與驗證站會對新的 head 重跑。同一個 head 再紅一次，autopilot 就停下來等廠主（腳手架 #222）。\n")
    return send_to_implement(factory, outcomes, held, number, head, reason, body)


def queue_kick(factory: Path, outcomes, held, number: int, d):
    """排進去的 head 不在隊列裡、也沒合併：被踢出來了。回 (結果, 理由)。

    merge group 上的 CI 是被取消的，不是紅的，就自己再排一次（腳手架 #168）。
    取消多半是有人直接推了預設分支：規格站的 push-spec.sh、監控站的 push-log.sh、控制台的核准。
    base 一變，隊列裡的 merge group 全部重建，跑到一半的 CI 被取消，GitHub 當成 failed_checks 踢人。
    那不是 code 的問題，也不是要廠主判斷的事。同一個 head 重排 REQUEUE_MAX 次還被踢才停。
    merge group 上真的紅了，退回實作站，見 queue_red（腳手架 #222）。
    底下疊著沒合併的 PR 時不算這一筆的，跟被取消一樣重排。"""
    pr = str(d["number"])
    head = (d.get("headRefOid") or "")[:7]
    mine = held.setdefault(str(number), {})
    runs = merge_group_runs(factory, pr, mine.get("queued_at", ""))
    if runs is None:
        return "stop", f"merge queue 把 {head} 退回來了，讀不到 merge group 上的 CI。推新的 commit，或自己再排一次"
    if any((r.get("status") or "").lower() != "completed" for r in runs):
        return "wait", f"{head} 被移出 merge queue，merge group 上的 CI 還沒停"
    ends = {(r.get("conclusion") or "").lower() for r in runs}
    if not runs:
        return "stop", (f"merge queue 把 {head} 退回來了：找不到 merge group 上的 CI，可能是有人把它移出隊列。"
                        "推新的 commit，或自己再排一次")
    what = "merge group 上的 CI 被取消"
    if ends - {"cancelled", "skipped", "success"}:
        # 重排過的話有好幾次，看最後紅的那一次。
        red = max((r for r in runs if (r.get("conclusion") or "").upper() in CI_RED),
                  key=lambda r: r.get("createdAt") or "", default=None)
        front = kicked_by_front(factory, red, d.get("baseRefName") or default_branch(factory)) if red else None
        if front is False:
            return queue_red(factory, outcomes, held, number, d, red)
        if front is None:
            return "stop", (f"merge queue 把 {head} 退回來了：merge group 上的 CI 紅了，"
                            "判斷不了是不是這一筆的問題。推新的 commit，或自己再排一次")
        what = "merge group 上的 CI 紅了，而排在前面的那一筆也沒合併，不一定是這一筆的問題"
    again = mine.get("requeued") or {}
    times = again.get("n", 0) if again.get("head") == head else 0
    if times >= REQUEUE_MAX:
        return "stop", (f"merge queue 把 {head} 退回來了，{what}。"
                        f"自己重排了 {times} 次還是被踢，停下來")
    asked = datetime.now(timezone.utc)
    err = enqueue(factory, pr)
    if err:
        verdict, why = enqueue_refused(err)
        return verdict, f"{what}，要重排。{why}"
    mine.update({"requeued": {"head": head, "n": times + 1},
                 "queued_at": asked.strftime("%Y-%m-%dT%H:%M:%SZ")})
    save_json(factory, OUTCOME_FILE, outcomes)
    print(f"       #{number} 被踢出隊列：{what}。重排 {head}（第 {times + 1} 次）")
    return "wait", f"{what}，重排了 {head}（第 {times + 1} 次）"


def autopilot_update_branch(factory: Path, outcomes, held, number: int, pr: str, head: str):
    """head 落後 base：跟上它，下一輪等 CI 對新的 head 跑完再合併。回 (結果, 理由)。

    一次只更新一筆。另一筆還在等 CI 的話先等它合併（腳手架 #125）。"""
    now = datetime.now(timezone.utc)
    other = held.get(UPDATING_KEY) or {}
    if other and other.get("number") != number:
        started = datetime.strptime(other.get("at", "1970-01-01T00:00:00Z"), "%Y-%m-%dT%H:%M:%SZ") \
            .replace(tzinfo=timezone.utc)
        fresh = (now - started).total_seconds() < UPDATING_MAX_MINUTES * 60
        if fresh and pr_state(factory, other["number"]) == "OPEN":
            return "wait", f"head 落後 base。#{other['number']} 先跟上、先合併，一次一筆"
    done = subprocess.run(["gh", "pr", "update-branch", pr], cwd=factory, capture_output=True, text=True)
    if done.returncode != 0:
        return "stop", f"head 落後 base，gh pr update-branch 失敗：{done.stderr.strip()[-300:]}"
    mine = held.setdefault(str(number), {})
    mine.setdefault("from", [])
    if head not in mine["from"]:
        mine["from"].append(head)
    held[UPDATING_KEY] = {"number": number, "from": head, "at": now.strftime("%Y-%m-%dT%H:%M:%SZ")}
    save_json(factory, OUTCOME_FILE, outcomes)
    return "wait", f"head 落後 base。跟上了，等 CI 對新的 head 跑完再合併（證據沿用 {head[:7]} 的）"


def autopilot_merge(factory: Path, ap, number: int, outcomes=None):
    """證據貼上了、CI 綠、不在右下角，就替廠主合併。回 (結果, 理由)：merged、wait、reworked 或 stop。

    右下角（難撤銷 × 大範圍）照樣停：廠主定的，那一格逐行讀 diff 沒有例外。
    風險說明讀不出落在哪一格，當成右下角 —— 跟審查站「判不出來就當難撤銷」同一條。

    head 落後 base 不是要廠主判斷的事。autopilot 自己 update-branch，一次一筆（腳手架 #125）。
    base 開了 merge queue 就不自己跟上，送進隊列，由隊列一次排好幾筆（腳手架 #157）。
    跟兄弟塊衝突也不是。派工退回實作站，見 autopilot_conflict（腳手架 #130）。
    CI 紅也不是。派工退回實作站，見 autopilot_ci_red（腳手架 #166）。
    規格拆出的一塊沒勾自己那一塊也不是。派工退回實作站，見 autopilot_unticked（腳手架 #173）。
    隊列裡的 CI 被取消也不是。派工自己重排，見 queue_kick（腳手架 #168）。
    隊列裡的 CI 紅了也不是。派工退回實作站，見 queue_red（腳手架 #222）。"""
    outcomes = outcomes if outcomes is not None else {}
    held = outcomes.setdefault(AUTOPILOT_KEY, {})
    done = subprocess.run(
        ["gh", "pr", "view", f"task/{number}", "--json",
         "number,state,isDraft,headRefOid,baseRefName,mergeable,mergeStateStatus,statusCheckRollup,comments"],
        cwd=factory, capture_output=True, text=True,
    )
    if done.returncode != 0:
        return "stop", "讀不到 PR"
    d = json.loads(done.stdout)
    if d.get("state") != "OPEN":
        return "stop", f"PR 是 {d.get('state')}"
    if d.get("isDraft"):
        return "stop", "PR 還是草稿"
    head_full = d.get("headRefOid") or ""
    head = head_full[:7]
    checks = d.get("statusCheckRollup") or []
    if not checks:
        return "stop", "PR 上沒有任何 CI。紅的不准上，沒跑的也一樣"
    for c in checks:
        if (c.get("status") or "COMPLETED").upper() != "COMPLETED" or \
                (c.get("state") or "").upper() in ("PENDING", "EXPECTED"):
            return "wait", "CI 還在跑"
    bad = [c.get("name") or c.get("context") or "?" for c in checks
           if (c.get("conclusion") or c.get("state") or "").upper() not in CI_OK]
    if bad:
        red = [c for c in checks if (c.get("conclusion") or "").upper() in CI_RED]
        if red:
            return autopilot_ci_red(factory, outcomes, held, number, d, bad)
        return "stop", f"CI 沒有全綠：{'、'.join(bad[:4])}"
    if d.get("mergeable") == "CONFLICTING":
        return autopilot_conflict(factory, outcomes, held, number, d)
    if d.get("mergeable") != "MERGEABLE":
        return "wait", "GitHub 還在算能不能合併"
    ticked = autopilot_unticked(factory, outcomes, held, number, d)
    if ticked:
        return ticked
    bodies = [c.get("body") or "" for c in d.get("comments") or []]
    risk = next((b for b in reversed(bodies) if b.startswith(RISK_HEAD)), "")
    evidence = next((b for b in reversed(bodies) if b.startswith(EVIDENCE_HEAD)), "")
    seen = reviewed_head(factory, head_full, risk, evidence, held.get(str(number)) or {})
    if seen is None:
        if not first_line_has(risk, head):
            return "stop", f"最新的風險說明不是對 head {head} 寫的"
        return "stop", f"最新的證據不是對 head {head} 錄的"
    m = QUADRANT_RE.search(risk)
    if not m:
        return "stop", "風險說明讀不出落在哪一格。判不出來就當右下角"
    if m.groups() == ("難撤銷", "大範圍"):
        return "stop", "落在難撤銷 × 大範圍。這一格要逐行讀 diff，autopilot 不合併。讀不了 diff 就找工程師看"
    method = ap.get("merge_method", "merge")
    if method not in ("merge", "squash", "rebase"):
        return "stop", f"merge_method 是 {method}，只認 merge、squash、rebase"
    pr = str(d["number"])
    queue = merge_queue_on(factory, d.get("baseRefName") or "main")
    if queue:
        # 送進隊列的就是現在這個 head，風險說明與證據上面剛對它確認過。
        # 隊列在 merge group 上合出來的 commit 不是 PR 的 head，不拿它比（腳手架 #157）。
        inside = in_merge_queue(factory, pr)
        if inside:
            return "wait", f"{head} 在 merge queue 裡"
        if (held.get(str(number)) or {}).get("queued") == head:
            if inside is None:
                return "wait", f"{head} 排進過 merge queue，讀不到它還在不在"
            if pr_state(factory, number) == "MERGED":
                return "merged", f"{m.group(1)} × {m.group(2)}"
            return queue_kick(factory, outcomes, held, number, d)
        # 時間在送之前記：merge group 的 CI 可能比這裡的下一行先建出來。queue_kick 只看這之後的。
        asked = datetime.now(timezone.utc)
        err = enqueue(factory, pr)
        if err:
            return enqueue_refused(err)
    else:
        if (held.get(str(number)) or {}).get("queued") == head:
            return "wait", f"{head} 已經排進 merge queue"
        asked = datetime.now(timezone.utc)
        if d.get("mergeStateStatus") == "BEHIND":
            return autopilot_update_branch(factory, outcomes, held, number, pr, head_full)
        done = subprocess.run(["gh", "pr", "merge", pr, f"--{method}"],
                              cwd=factory, capture_output=True, text=True)
        if done.returncode != 0:
            if "not up to date" in done.stderr:
                return autopilot_update_branch(factory, outcomes, held, number, pr, head_full)
            return "stop", f"gh pr merge 失敗：{done.stderr.strip()[-300:]}"
    queued = pr_state(factory, number) != "MERGED"
    if (held.get(UPDATING_KEY) or {}).get("number") == number:
        held.pop(UPDATING_KEY)
    if queued:
        # 開了 merge queue 的話，gh pr merge 是排進隊列，還沒合併（腳手架 #118）。
        # 記下來，下一輪不再排一次；合併了 pr_state 會是 MERGED，照常派上線站。
        held.setdefault(str(number), {}).update(
            {"queued": head, "queued_at": asked.strftime("%Y-%m-%dT%H:%M:%SZ")})
    save_json(factory, OUTCOME_FILE, outcomes)
    cell = f"{m.group(1)} × {m.group(2)}"
    seen_note = f"對 `{head}` 錄的" if seen == head_full else \
        (f"對 `{seen[:7]}` 錄的。之後 `{head}` 只多了 autopilot 跟上 base 的合併，"
         f"那一段沒有人看過證據；CI 對 `{head}` 全綠")
    body = (f"派工：autopilot {'把' if queued else '合併了'} `{head}`{'排進 merge queue' if queued else ''}。\n\n"
            f"| | |\n|---|---|\n| 落在哪一格 | {cell} |\n| CI | 全綠 |\n"
            f"| 證據 | {seen_note} |\n{basis_rows(ap)}\n"
            "這一筆沒有人在驗證關卡上看過。"
            + ("沒有畫面的子任務也要停下來看，開任務時在子任務自己貼模式標籤。" if ap.get("no_screen") else
               "要停下來看，把 factory.json 的 dispatch.gates.verify 改成 stop，或在任務上換一張模式標籤。"
               if ap.get("setting") else "要停掉 autopilot，把 factory.json 的 dispatch.autopilot.enabled 改成 false。"))
    tmp = factory / ".factory" / "tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    path = tmp / f"autopilot-{number}.md"
    path.write_text(body, encoding="utf-8")
    subprocess.run(["gh", "pr", "comment", pr, "--body-file", str(path)],
                   cwd=factory, capture_output=True, text=True)
    if queued:
        return "wait", f"排進 merge queue 了（{cell}）"
    return "merged", cell


def spec_pr_verdict(factory: Path, held, d):
    """一個規格 PR 能不能合併。回 (結果, 理由)：merged、wait 或 stop。

    這不是關卡：規格的關卡是 spec.json 的三道 approved，廠主或 autopilot 已經過了。
    合併只是把核准完的規格放進預設分支，讓子任務讀得到（腳手架 #172）。
    要廠主再按一次合併，等於核准要兩個動作 —— 那是 2026-12-02 不開 PR 的理由。
    所以不分 autopilot 開沒開，派工都合併。照樣查的：只碰 specs/、三道都核准、CI 綠、沒有衝突。"""
    pr = str(d["number"])
    number = int(SPEC_BRANCH_RE.match(d["headRefName"]).group(1))
    head = d.get("headRefOid") or ""
    if d.get("isDraft"):
        return "stop", "PR 是草稿"
    files = subprocess.run(["gh", "pr", "view", pr, "--json", "files", "--jq", "[.files[].path]"],
                           cwd=factory, capture_output=True, text=True)
    if files.returncode != 0:
        return "wait", "讀不到 PR 改了哪些檔案"
    outside = [f for f in json.loads(files.stdout or "[]") if not f.startswith("specs/")]
    if outside:
        return "stop", f"碰到 specs/ 以外：{'、'.join(outside[:4])}。規格 PR 只該改規格"
    if git(["rev-parse", f"refs/remotes/origin/spec/{number}"], factory, check=False).stdout.strip() != head:
        git(["fetch", "-q", "origin", f"spec/{number}"], factory, check=False)
    spec = spec_for(factory, number)
    if not spec:
        return "stop", f"spec/{number} 上找不到 issue 是 {number} 的 spec.json"
    missing = [st for st in SPEC_STAGES if not ((spec.get("approvals") or {}).get(st) or {}).get("approved")]
    if missing:
        return "wait", f"還沒核准：{'、'.join(missing)}"
    checks = d.get("statusCheckRollup") or []
    if not checks:
        return "wait", "還沒有 CI"
    if any((c.get("status") or "COMPLETED").upper() != "COMPLETED" or
           (c.get("state") or "").upper() in ("PENDING", "EXPECTED") for c in checks):
        return "wait", "CI 還在跑"
    bad = [c.get("name") or c.get("context") or "?" for c in checks
           if (c.get("conclusion") or c.get("state") or "").upper() not in CI_OK]
    if bad:
        return "stop", f"CI 沒有全綠：{'、'.join(bad[:4])}"
    if d.get("mergeable") == "CONFLICTING":
        return "stop", "PR 有衝突。規格分支跟預設分支改到同一個規格檔"
    if d.get("mergeable") != "MERGEABLE":
        return "wait", "GitHub 還在算能不能合併"
    mine = held.setdefault(str(number), {})
    if merge_queue_on(factory, d.get("baseRefName") or default_branch(factory)):
        inside = in_merge_queue(factory, pr)
        if inside or inside is None:
            return "wait", "在 merge queue 裡" if inside else "讀不到它在不在 merge queue 裡"
        # 不在隊列裡：第一次送，或被踢出來了。規格 PR 被踢多半是 merge group 的 CI 被取消，自己重排，上限同 queue_kick。
        times = mine.get("requeued", 0) if mine.get("head") == head else 0
        if times >= REQUEUE_MAX + 1:
            return "stop", f"送進 merge queue {times} 次都沒合併"
        err = enqueue(factory, pr)
        if err:
            return enqueue_refused(err)
        mine.update({"head": head, "requeued": times + 1})
        return "wait", "送進 merge queue 了" + (f"（第 {times + 1} 次）" if times else "")
    if d.get("mergeStateStatus") == "BEHIND":
        done = subprocess.run(["gh", "pr", "update-branch", pr], cwd=factory, capture_output=True, text=True)
        if done.returncode != 0:
            return "stop", f"head 落後 base，gh pr update-branch 失敗：{done.stderr.strip()[-200:]}"
        return "wait", "head 落後 base。跟上了，等 CI"
    done = subprocess.run(["gh", "pr", "merge", pr, "--merge", "--delete-branch"],
                          cwd=factory, capture_output=True, text=True)
    if done.returncode != 0:
        return "stop", f"gh pr merge 失敗：{done.stderr.strip()[-300:]}"
    return "merged", "三道都核准了"


def merge_spec_prs(factory: Path, outcomes):
    """規格 PR 核准完就合併（腳手架 #172）。停下來的在任務上說一次為什麼。"""
    done = subprocess.run(
        ["gh", "pr", "list", "--state", "open", "--limit", "100", "--json",
         "number,headRefName,headRefOid,baseRefName,isDraft,mergeable,mergeStateStatus,statusCheckRollup"],
        cwd=factory, capture_output=True, text=True,
    )
    if done.returncode != 0:
        print("規格PR 讀不到開著的 PR")
        return
    held = outcomes.setdefault(SPEC_PR_KEY, {})
    changed = False
    for d in json.loads(done.stdout or "[]"):
        m = SPEC_BRANCH_RE.match(d.get("headRefName") or "")
        if not m:
            continue
        number = m.group(1)
        verdict, why = spec_pr_verdict(factory, held, d)
        if verdict == "stop" and merged_meanwhile(factory, d["number"]):
            verdict = "merged"
        print(f"規格PR #{d['number']:<5} #{number} 的規格。{'合併了' if verdict == 'merged' else why}")
        changed = True
        mine = held.setdefault(number, {})
        if verdict != "stop":
            mine.pop("reason", None)
            continue
        if mine.get("reason") == why:
            continue
        mine["reason"] = why
        tmp = factory / ".factory" / "tmp"
        tmp.mkdir(parents=True, exist_ok=True)
        path = tmp / f"spec-pr-{number}.md"
        path.write_text(f"派工：規格 PR #{d['number']} 沒有合併，等你。\n\n理由：{why}\n\n"
                        "子任務要等它合併才開工 —— 它們從預設分支讀規格（腳手架 #172）。\n", encoding="utf-8")
        subprocess.run(["gh", "issue", "comment", number, "--body-file", str(path)],
                       cwd=factory, capture_output=True, text=True)
    if changed:
        save_json(factory, OUTCOME_FILE, outcomes)


def autopilot_hold(factory: Path, outcomes, number: int, reason: str):
    """autopilot 停下來，在任務上說一次為什麼。同一個理由不重貼 —— cron 每五分鐘看一次。"""
    held = outcomes.setdefault(AUTOPILOT_KEY, {})
    key = str(number)
    if (held.get(key) or {}).get("reason") == reason:
        return
    tmp = factory / ".factory" / "tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    path = tmp / f"autopilot-{number}.md"
    path.write_text(f"派工：autopilot 沒有合併這一筆，等你。\n\n理由：{reason}\n", encoding="utf-8")
    subprocess.run(["gh", "issue", "comment", key, "--body-file", str(path)],
                   cwd=factory, capture_output=True, text=True)
    held.setdefault(key, {}).update(
        {"reason": reason, "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")})
    if (held.get(UPDATING_KEY) or {}).get("number") == number:
        # 停下來的那一筆不再擋著別筆更新分支。
        held.pop(UPDATING_KEY)
    save_json(factory, OUTCOME_FILE, outcomes)


def feedback_items(tail):
    """工人最後的輸出裡的「工廠回饋」那一段。回 (有沒有那一段, [(種類, 一句話)])。

    那一段要在最後的輸出的最後，派工只留最後 TAIL_LINES 行。寫「沒有」就是有那一段、零條。"""
    start = None
    for i, line in enumerate(tail):
        if FEEDBACK_HEAD_RE.match(line.strip()):
            start = i
    if start is None:
        return False, []
    items = []
    for line in tail[start + 1:]:
        line = line.strip()
        if line.startswith("#"):
            break
        m = FEEDBACK_ITEM_RE.match(line)
        if m:
            items.append((m.group(1), m.group(2).strip()[:200]))
    return True, items


def norm(text):
    """合併用的鍵。數字換成 #，空白收成一個 —— 同一條指令帶不同的任務編號算同一件事。"""
    return re.sub(r"\s+", " ", re.sub(r"\d+", "#", text)).strip()[:160]


def collect_feedback(factory: Path, skill: str, task, result: str, code: int, tail, blocked):
    """收一輪的工廠回饋進本地佇列（腳手架 #138）。撞到用量上限的那一輪不收。

    三樣：工人自己寫的那一段、被擋下的動作、失敗。同一件事合成一條，記次數、站、任務、commit。
    合併只認字面：意思一樣、字不一樣的兩條由外迴圈合。派工是程式，不猜意思。"""
    has_block, items = feedback_items(tail)
    found = [(kind, text) for kind, text in items]
    found += [("擋", b[:200]) for b in blocked]
    if result == "failed":
        found.append(("失敗", f"結束碼 {code}"))
    head = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=factory,
                          capture_output=True, text=True).stdout.strip()
    at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with WRITE_LOCK:
        path = factory / FEEDBACK_FILE
        try:
            q = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            q = {}
        q.setdefault("note", "工廠回饋的佇列。派工每一輪寫，外迴圈開頭讀。出現兩次以上的才是訊號。腳手架 docs/factory.md 7.5")
        entries = {e["key"]: e for e in q.get("items", []) if isinstance(e, dict) and "key" in e}
        for kind, text in found:
            key = f"{kind}|{skill}|{norm(text)}"
            e = entries.setdefault(key, {"key": key, "kind": kind, "skill": skill, "text": text,
                                         "count": 0, "first": at, "tasks": [], "commits": []})
            e["count"] += 1
            e["last"] = at
            for field, v in (("tasks", task), ("commits", head)):
                if v and v not in e[field]:
                    e[field] = (e[field] + [v])[-FEEDBACK_KEEP:]
        if code == 0 and not has_block:
            # 工人沒寫那一段。漏要看得見：外迴圈看得到哪一站常常不寫。
            missing = q.setdefault("missing", {})
            missing[skill] = missing.get(skill, 0) + 1
        q["items"] = sorted(entries.values(), key=lambda e: e.get("last", ""))[-FEEDBACK_MAX:]
        save_json(factory, FEEDBACK_FILE, q)
    if found:
        print(f"       工廠回饋 {len(found)} 條收進 {FEEDBACK_FILE}")


def feedback_summary(factory: Path):
    """外迴圈提醒裡的那一段：出現兩次以上的幾條。沒有回空字串。"""
    try:
        q = json.loads((factory / FEEDBACK_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    hot = sorted((e for e in q.get("items", []) if e.get("count", 0) >= 2),
                 key=lambda e: -e["count"])[:15]
    missing = q.get("missing") or {}
    if not hot and not missing:
        return ""
    out = f"\n工廠回饋（`{FEEDBACK_FILE}`，出現兩次以上的，最多 15 條）：\n\n"
    if hot:
        out += "| 次數 | 站 | 種類 | 一句話 |\n|---|---|---|---|\n"
        for e in hot:
            text = str(e.get("text", "")).replace("|", "¦").replace("`", "ˋ").replace("\n", " ")[:120]
            out += f"| {e['count']} | `{e.get('skill')}` | {e.get('kind')} | {text} |\n"
    else:
        out += "沒有出現兩次以上的。\n"
    if missing:
        out += "\n沒寫「工廠回饋」那一段的輪數：" + "、".join(f"`{k}` {v}" for k, v in sorted(missing.items())) + "\n"
    out += ("\n入口、上線、監控沒有自己的外迴圈，它們的那幾條在對話裡跟廠主一起看。"
            "問題在共用零件的，廠主點頭之後對腳手架開 issue 或送 PR。\n")
    return out


def finish(factory: Path, conf, state, outcomes, job, prefix):
    """起一個工人，等它結束，判斷它怎麼結束的。並行時好幾個同時跑，寫檔要上鎖。"""
    number, skill, sig, argv, cwd, tree, rework, gate_labels = job
    key = str(number)
    work = None
    # 驗證站的 worktree 跑完就丟，先記下它停在哪個 commit（腳手架 #219）。
    checked = git(["rev-parse", "HEAD"], tree, check=False).stdout.strip() if tree and skill in VERIFY_TREE else ""
    try:
        code, tail, blocked = run_worker(argv, cwd, prefix, lambda pid: note_pid(factory, key, pid))
        if tree and skill == "fac-implement":
            work = committed_work(tree, number)
    finally:
        if tree and skill in VERIFY_TREE:
            drop_verify_tree(factory, tree)
        elif tree and (conf.get("isolation") or {}).get("remove_after", True):
            drop_worktree(factory, tree)

    # 工人怎麼結束的。看結束碼，也看任務有沒有往前（#6、#18）。
    at = now_utc()
    # 結果寫好才從 dispatch-running.json 拿掉。先拿掉的話，斷在這中間的那一筆沒有人記得（腳手架 #203）。
    started = (load_json(factory, RUNNING_FILE).get(key) or {}).get("started")
    before = outcomes.get(key) or {}
    # 先改回關卡標籤再判往前了沒：主迴圈下一次排任務就會照標籤放行。
    unclear = guard_gate_labels(factory, conf, number, gate_labels, prefix)
    sent_back = False
    now, counted = "", True
    if hit_limit(code, tail):
        # 用量上限發生在任何副作用之前。撤掉簽名，下一輪重派。
        result = "limit"
        counted = False
        with WRITE_LOCK:
            uncount_start(outcomes, key)
            state.pop(key, None)
            save_state(factory, state)
        print(f"{prefix}       撞到用量上限。撤掉簽名，冷卻之後重派")
    elif code < 0 or code in KILLED_CODES or (code and skill in container_skills(conf) and docker_down(conf)):
        # 從外面被砍掉，或關機時 Docker 比派工先死。工人沒有錯，不記成失敗（腳手架 #203）。
        counted = False
        result = cut_off(factory, state, outcomes, key, skill, sig, tail)
        print(f"{prefix}       工人跑到一半被砍掉了（結束碼 {code}）。"
              + ("放回隊列" if result == "cut" else f"連續 {CUT_MAX} 次，停下來等人看"))
    else:
        if skill == "fac-spec":
            # 規格站推到 spec/<n>。先跟上，簽名才讀得到它剛推的那一版（腳手架 #172）。
            fetch(factory)
        now = current_signature(factory, number)
        extra = ""
        if skill == "fac-implement" and code == 0 and now in (sig, "fac-in-pr"):
            stuck = now == sig or (rework and remote_head(factory, number) == rework[1])
            done, extra = finish_for_worker(factory, number, work, rework, now, tail) if stuck else (False, "")
            if done:
                print(f"{prefix}       實作站的 commit 做完了，卡在最後幾步。派工替它{extra}")
                now, extra = "fac-in-pr", ""
        if rework and code == 0 and now == "fac-in-pr" and remote_head(factory, number) == rework[1]:
            print(f"{prefix}       退回的一輪沒有新 commit 就換回 fac-in-pr。送到待決定")
            send_back(factory, number, rework[0], rework[1])
            now = current_signature(factory, number)
            sent_back = True
        redo, why = None, ""
        if code != 0:
            result = "failed"
        elif now == sig:
            result = "stopped"
            if skill == "fac-verify":
                back, said = verify_broken(factory, outcomes, number, sig.split("|")[0], checked, tail)
                if back == "reworked":
                    result = "reworked"
                    print(f"{prefix}       {said}。退回實作站，換成 fac-ready")
                elif back:
                    extra = f"{said}。派工沒有退回，等你看。"
        else:
            result = "advanced"
            if skill == "fac-review" and now in REVIEW_LABELS:
                redo = risk_mismatch(factory, number)
                if not redo:
                    (outcomes.get(REVIEW_REDO_KEY) or {}).pop(key, None)
        if redo:
            # 在這裡擋，不等證據貼完才由 autopilot 停下來（腳手架 #205）。
            head, line = redo
            wrote = f"第一行是「{line}」" if line else "PR 上沒有風險說明"
            with WRITE_LOCK:
                redone = outcomes.setdefault(REVIEW_REDO_KEY, {})
                again = redone.get(key) == head
                if again:
                    redone.pop(key)
                else:
                    redone[key] = head
            if again:
                # 重跑過還是對不上。再派只是繞圈，等人看。照停下來的那條路走。
                result, why = "stopped", "mismatch"
                extra = (f"風險說明對不上 PR 的 head `{head[:7]}`：{wrote}。審查站重跑過一次還是這樣。")
            elif edit_labels(factory, number, add=["fac-in-pr"], remove=[now]):
                result = "redo"
                with WRITE_LOCK:
                    state.pop(key, None)
                    save_state(factory, state)
                print(f"{prefix}       風險說明對不上 head {head[:7]}（{wrote}）。換回 fac-in-pr，審查站重跑一次")
            else:
                with WRITE_LOCK:
                    redone.pop(key, None)
                print(f"{prefix}       風險說明對不上 head {head[:7]}（{wrote}），但換不回 fac-in-pr。照舊往下走")
        if result in ("failed", "stopped"):
            moved = to_decision(factory, number, now if why else sig) if result == "stopped" else None
            if moved and why:
                moved = "fac-in-pr"  # 換回去是再審一次，不是拿著對不上的風險說明往下走
            if moved:
                with WRITE_LOCK:
                    state[key] = STOPPED_LABEL
                    save_state(factory, state)
            print(f"{prefix}       工人{'失敗了' if result == 'failed' else '停下來了'}。貼一則留言到 #{number}"
                  + (f"，換成 {STOPPED_LABEL}" if moved else ""))
            report(factory, number, skill, why or result, code, tail, blocked, moved, extra)
        elif blocked:
            print(f"{prefix}       工人被擋了 {len(blocked)} 次。貼一則留言到 #{number}")
            report(factory, number, skill, "advanced", code, tail, blocked)
        if skill == "fac-ship" and result == "advanced" and now is None:
            # 上線站先關任務再撕標籤（腳手架 #197）。撕的那一步失敗，關著的任務留著 fac-evidence，
            # 外迴圈算「從哪個標籤關掉」會被汙染（#104）。派工替它補撕，撕不掉也不影響派工。
            edit_labels(factory, number, remove=[SHIP_LABEL])
        if result == "advanced" and now and DISPATCH.get(now, (1,))[0] is None:
            # 停在不派工的標籤（例如 fac-needs-decision）也記下來，跟主迴圈看到它時一樣。
            # 不記的話，廠主在下一輪派工之前就回完、把標籤送回原站，
            # 簽名跟這一次一樣，派工以為派過了，任務卡住（腳手架 #94）。
            with WRITE_LOCK:
                state[key] = now
                save_state(factory, state)
        elif result == "advanced" and now and skill == "fac-spec":
            # 寫完一道、待核准，也當場記。廠主在下一次重排之前就退回的話，主迴圈看不到待核准那一段（腳手架 #216）。
            spec = spec_for(factory, number)
            if spec and spec_waiting(spec) and now == signature(now.split("|")[0], spec):
                note_waiting(factory, state, key, now)
    if unclear:
        # 往前了沒已經判完。在這裡才換標籤，上面那一段看到的是工人自己留下的狀態。
        gate_hold(factory, state, number, unclear, prefix)
    if sent_back:
        result = "no-commit"
    if result not in ("limit", "cut"):
        collect_feedback(factory, skill, number, result, code, tail, blocked)
    with WRITE_LOCK:
        stations = (outcomes.get(STATION_KEY) or {}).get(key) or {}
        if now is None:
            # 任務關了，次數用不到了。
            (outcomes.get(STATION_KEY) or {}).pop(key, None)
        elif counted:
            for rows in stations.values():
                if rows and "result" not in rows[-1]:
                    rows[-1]["result"] = result
        outcomes[key] = {"signature": sig, "skill": skill, "result": result,
                         "exit": code, "blocked": len(blocked), "started": started, "at": at}
        if result in ("limit", "cut"):
            # 這一輪不算數。上一輪停下來問的答案還沒有人讀到，重派時要再抄一次。
            if before.get("result") == "stopped" or before.get("answers"):
                outcomes[key]["answers"] = True
        else:
            (outcomes.get(CUTS_KEY) or {}).pop(key, None)
        save_json(factory, OUTCOME_FILE, outcomes)
        mark_done(factory, key)
    return result


def wakeup_gap(factory: Path, conf):
    """沒有東西會再叫醒派工的話，回一句為什麼。有就回 None（腳手架 #106）。

    factory.json 的 dispatch.poll 宣告叫醒派工的是什麼：cron 或 manual。
    宣告 cron 就看 crontab 裡有沒有跑這座工廠的 dispatch.py run。讀不到 crontab 也算沒有 ——
    不知道就當作沒有，跟 blocked-by 讀不到時一樣。"""
    poll = (conf.get("dispatch") or {}).get("poll") or "manual"
    if poll != "cron":
        return f"factory.json 的 dispatch.poll 是 {poll}：只有廠主再跑一次 run，派工才會再動"
    try:
        done = subprocess.run(["crontab", "-l"], capture_output=True, text=True)
    except OSError:
        return "dispatch.poll 是 cron，但這台機器沒有 crontab 指令"
    lines = [l for l in done.stdout.splitlines()
             if not l.lstrip().startswith("#") and "dispatch.py run" in l]
    if done.returncode != 0 or not lines:
        return "dispatch.poll 是 cron，但 crontab 裡沒有一行跑 dispatch.py run"
    if not any(str(factory) in l for l in lines):
        return f"dispatch.poll 是 cron，但 crontab 裡跑 dispatch.py run 的那幾行都不在 {factory}"
    return None


def outside_container(conf):
    """跑在廠主機器上、而且沒寫理由的站。回站名的清單（腳手架 #146）。

    每一站預設都該進 container。留在本機要在 worker.container.local 寫理由，
    不然漏掉的那一站跟刻意留下的分不出來。監控站讀陌生人寫的字，留在本機看得到廠主的家目錄。"""
    c = (conf.get("worker") or {}).get("container") or {}
    inside = set(c.get("skills") or [])
    local = {k for k, v in (c.get("local") or {}).items() if str(v).strip()}
    every = sorted({v[0] for v in DISPATCH.values() if v[0]} | {"fac-ship", "fac-monitor"})
    return [s for s in every if s not in inside and s not in local]


def limit_cooldown(conf, outcomes):
    """最近一次撞到用量上限之後，還要等幾分鐘。不用等回 0。"""
    minutes = (conf.get("dispatch") or {}).get("limit_cooldown_minutes", LIMIT_COOLDOWN_MINUTES)
    last = max((o.get("at", "") for o in outcomes.values()
                if isinstance(o, dict) and o.get("result") == "limit"), default="")
    if not last:
        return 0
    try:
        at = datetime.strptime(last, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return 0
    left = float(minutes) - (datetime.now(timezone.utc) - at).total_seconds() / 60
    return max(0, int(left + 0.999))


def main(argv):
    if len(argv) < 2 or argv[1] not in {"table", "plan", "run"}:
        die(__doc__)
    action = argv[1]
    if action == "table":
        print_table()
        return 0

    rest = argv[2:]
    only = None
    if "--only" in rest:
        i = rest.index("--only")
        if i + 1 >= len(rest) or not rest[i + 1].lstrip("#").isdigit():
            die("--only 後面要一個任務編號")
        only = int(rest[i + 1].lstrip("#"))
        del rest[i:i + 2]
    factory = Path(rest[0] if rest else ".").resolve()
    if not (factory / ".factory" / "manifest.json").is_file():
        die(f"{factory} 不是一座工廠。找不到 .factory/manifest.json")

    conf = load_factory(factory)

    held = None
    state = load_state(factory)
    outcomes = load_json(factory, OUTCOME_FILE)
    if action == "run":
        held = lock(factory)
        if held is None:
            print("另一輪派工正在跑。這一輪不做事。")
            return 0
        # 拿到鎖之後才讀：等鎖的那一刻，另一輪可能剛寫完。
        state = load_state(factory)
        outcomes = load_json(factory, OUTCOME_FILE)
        down = docker_down(conf)
        if down:
            # 先看這個再復原：Docker 沒起來就認不出 container 裡的工人還在不在。
            print(f"{down}。這一輪不派，等它起來")
            if only is None:
                log_round(factory, rate_limits(factory), 0, 0, "docker-down")
            return 0
        left = load_json(factory, RUNNING_FILE)
        alive = [f"#{k} {r.get('skill')}" for k, r in left.items()
                 if isinstance(r, dict) and still_alive(factory, conf, k, r)]
        if alive:
            # 派工被砍掉，工人還活著。現在復原會對同一筆起第二個工人。
            print(f"復原   上一輪派工不在了，但它起的工人還在跑：{'、'.join(alive)}。等它結束，這一輪不派")
            return 0
        recover(factory, state, outcomes)
        trim_rounds(factory, conf)

    worker = os.environ.get("FAC_WORKER_CMD") or conf["worker"]["command"]
    conf = fresh_conf(factory, conf)
    ap, ap_problem = autopilot(conf)
    mine = (conf.get("dispatch") or {}).get("gates")
    if mine is not None:
        problem = gates_problem(mine)
        print(f"關卡   {problem}。五格都停" if problem else f"關卡   {gates_line(mine)}。單一任務的模式標籤蓋過它")
    elif ap_problem:
        print(f"autopilot {ap_problem}")
    elif ap:
        print(f"autopilot 開著，範圍：{'整座工廠' if ap.get('when', 'all') == 'all' else '、'.join(ap['when']['labels'])}。"
              "規格預先核准、證據貼上就合併。右下角、待補充、待裁決的照樣停")

    # 接力（腳手架 #128）。以前一輪是一道柵欄：先把主 checkout 上的站一個一個跑完，
    # 再並行跑一批，等整批結束才重排。先做完的那一筆要陪最慢的那一筆等。
    # 現在一個工人結束就重排，空出的位子馬上補。還是同一個行程、同一把鎖，狀態檔只有它寫。
    # plan 只看一次。--only 是廠主點名一站：起那一個工人，等它結束，不重排。
    pool = ThreadPoolExecutor(max_workers=PARALLEL_MAX + 1) if action == "run" else None
    running = {}
    results = []
    starts = 0
    first = True
    # 接力會一直跑，而每一輪都 pull。升級進來的 dispatch.py 在磁碟上是新的，
    # 記憶體裡還是舊的，兩邊混著跑（腳手架 #176）。變了就不再派，等手上的工人結束換成新程式。
    code = code_hash()
    stale = False
    low = None
    down = None
    try:
        while True:
            # 主 checkout 上有工人在寫（分辨、規格、上線）就不 pull，不要從它腳下換檔（腳手架 #117）。
            main_busy = [f"#{job[0]} {job[1]}" for job in running.values() if job[1] not in PARALLEL_OK]
            synced = sync(factory, pull=(action == "run" and not main_busy),
                          busy="、".join(main_busy) if action == "run" else "")
            if action == "run" and not stale and code_hash() != code:
                stale = True
                print("\n接力   dispatch.py 換了新版。不再派新的工人，手上的結束之後換成新程式")
            # 每一次排任務記一行（腳手架 #199）。cron 叫起的下一輪拿不到鎖就什麼都不做，
            # 那幾分鐘由這一輪記：接力最晚 REPLAN_SECONDS 秒繞回來一次。--only 是廠主點名，不記。
            logging = action == "run" and only is None
            quota = rate_limits(factory)
            if stale or (only is not None and not first):
                # 不排新的一輪，也不再花 GitHub 額度。只等手上的工人。
                if logging:
                    log_round(factory, quota, len(running), 0, "code-changed" if stale else None)
                if not running:
                    break
                settle(running, results)
                continue
            # 廠主隨時會改設定。fetch 之後、排任務之前重讀（腳手架 #188）。
            conf = fresh_conf(factory, conf)
            ap, _ = autopilot(conf)
            now_low = github_budget(factory, conf, quota)
            if now_low:
                if logging:
                    log_round(factory, quota, len(running), 0, "github-quota")
                if now_low != low:
                    print(f"\n額度   {now_low}。不派新的工人，留給進行中的"
                          + (f"（{len(running)} 個）" if running else ""))
                low = now_low
                first = False
                if not running:
                    break
                settle(running, results)
                continue
            low = None
            was, down = down, docker_down(conf) if action == "run" else None
            if down:
                if logging:
                    log_round(factory, quota, len(running), 0, "docker-down")
                if not was:
                    print(f"\n{down}。不派新的工人")
                first = False
                if not running:
                    break
                settle(running, results)
                continue
            if action == "run" and only is None:
                with WRITE_LOCK:
                    merge_spec_prs(factory, outcomes)
            jobs = plan(factory)
            if only is not None:
                jobs = [j for j in jobs if j[0] == only]
                if not jobs and first:
                    print(f"#{only} 不在派工的清單上：任務關了，或者它沒有派工認得的狀態標籤。")
                    return 1
            if first and only is None:
                for line in due(factory, conf, outcomes):
                    if line:
                        print(f"排程   {line}")
            busy = {job[0] for job in running.values()}
            jobs = [j for j in jobs if j[0] not in busy]
            if not jobs and not running and first:
                print("沒有開著的任務。")
            halted = "limit" in results or starts >= MAX_STARTS or (only is not None and not first)
            new = 0
            if jobs and not halted:
                new = one_round(factory, conf, action, jobs, state, outcomes, worker, ap, synced,
                                pool=pool, running=running)
                starts += new
            if logging:
                why = ("max-starts" if starts >= MAX_STARTS else
                       "usage-limit" if "limit" in results or limit_cooldown(conf, outcomes) else None)
                log_round(factory, quota, len(running), new, why)
            first = False
            if not running:
                break
            if only is None and not halted:
                print(f"\n接力   {len(running)} 個工人在跑："
                      + "、".join(f"#{j[0]} {j[1]}" for j in running.values())
                      + f"。一個結束就重排，最晚 {REPLAN_SECONDS} 秒重排一次")
            settle(running, results)
        if starts >= MAX_STARTS:
            print(f"\n接力   這一次 run 起了 {starts} 個工人，到上限了。剩下的交給下一次被叫醒")
    finally:
        if pool:
            pool.shutdown(wait=True)

    if stale and only is None:
        # 鎖的檔案描述子不跨 exec（Python 開的 fd 預設不繼承），新程式自己再拿一次鎖。
        held.close()
        print("接力   換成新版的 dispatch.py 重來\n", flush=True)
        os.execv(sys.executable, [sys.executable, str(Path(__file__).resolve()), *argv[1:]])

    if only is None and action == "run" and not low and not down:
        # 監控與外迴圈等產品產線的工人都結束了才排：監控站也跑在主 checkout。
        # GitHub 額度低的時候不排，它們也要讀 GitHub。Docker 連不到也不排。
        scheduled(factory, conf, state, outcomes, worker)

    # 沒有東西會再叫醒派工就說出來。撞到用量上限的那一筆最需要它：
    # 冷卻只在有人再叫派工時才有用，沒有 cron 就停在那裡直到有人回來看（腳手架 #106）。
    gap = wakeup_gap(factory, conf)
    if gap:
        limited = [k for k, o in outcomes.items() if isinstance(o, dict) and o.get("result") == "limit"
                   and k.isdigit() and state.get(k) is None]
        if limited:
            ids = "、".join(f"#{k}" for k in limited)
            print(f"\n**{ids} 撞到用量上限，不會自己重派。** {gap}。"
                  "\n用量重置之後再跑一次 run，或照 docs/factory.md 5.5.5.1 裝 cron，"
                  "並把 dispatch.poll 改成 cron。")
        else:
            print(f"\n提醒：{gap}。要自己跑就照 docs/factory.md 5.5.5.1 裝 cron，並把 dispatch.poll 改成 cron。")

    bare = outside_container(conf)
    if bare:
        print(f"\n提醒：{'、'.join(bare)} 跑在你的機器上，而且沒寫理由。"
              "要進 container 就把站名加進 factory.json 的 worker.container.skills；"
              "要留在本機就在 worker.container.local 寫理由（docs/factory.md 5.5.5.6）。")

    if action != "run":
        print("\n這是 plan。要真的派工加 run。")
    return 0


def settle(running, results):
    """等到有一個工人結束，最多等 REPLAN_SECONDS。結束的從 running 移到 results。"""
    done, _ = wait(list(running), timeout=REPLAN_SECONDS, return_when=FIRST_COMPLETED)
    for f in done:
        running.pop(f)
        results.append(f.result())


def code_hash():
    """這支程式在磁碟上的內容。升級換掉它，接力就看得到（腳手架 #176）。"""
    import hashlib
    try:
        return hashlib.sha256(Path(__file__).resolve().read_bytes()).hexdigest()
    except OSError:
        return None


def parallel_of(conf):
    return min(PARALLEL_MAX, max(1, int((conf.get("dispatch") or {}).get("parallel", 1) or 1)))


def one_round(factory: Path, conf, action, jobs, state, outcomes, worker, ap=None, synced=True,
              pool=None, running=None):
    """照標籤看過一遍，該起的工人丟進 pool，不等它們結束。回起了幾個。

    running 是正在跑的工人（future → job），主迴圈一個結束就再叫這裡一次（腳手架 #128）。
    能並行的站最多 dispatch.parallel 個；跑在主 checkout 的站一次一個。
    synced 是 False 表示主 checkout 分岔了，跑在主 checkout 的站不派（腳手架 #119）。"""
    gaps = None
    repo = None
    parallel = parallel_of(conf)
    running = {} if running is None else running
    started = 0

    for number, label, skill, note, labels in jobs:
        key = str(number)
        ship = False
        if label == NO_LABEL:
            # 換標籤斷在一半的任務長得跟新任務一樣。先看它有沒有 PR，再決定派不派入口站（腳手架 #197）。
            back, why = orphan_label(factory, number)
            if back == "讀不到":
                print(f"#{number:<5} {label:22} 不派工。{why}。下一次重排再看")
                continue
            if back:
                if action != "run":
                    print(f"#{number:<5} {label:22} 不派入口站。{why}")
                    continue
                if edit_labels(factory, number, add=[back]):
                    # 上一次派它的簽名可能正好是補回去的那一個，不撤掉就判成派過了、卡住。
                    with WRITE_LOCK:
                        state.pop(key, None)
                        save_state(factory, state)
                    print(f"#{number:<5} {label:22} 不派入口站。{why}。下一次重排照標籤派")
                else:
                    print(f"#{number:<5} {label:22} 不派入口站。{why}，但補不上標籤。下一次重排再試")
                continue
        if label == SHIP_LABEL:
            # 上線站的觸發是「廠主合併了 PR」，不是標籤（腳手架 #110）。
            pr = pr_state(factory, number)
            rule = gates_for(factory, conf, ap, number, labels) if pr == "OPEN" else None
            passing, said = (rule["ap"], "") if rule and rule["gates"]["verify"] == "auto" else \
                nothing_to_see(factory, outcomes, number, rule) if rule else (None, "")
            if said:
                note = f"{said}。{note}"
            if pr == "OPEN" and not passing and action == "run":
                # 關卡停著，但 CI 紅了：廠主在那裡也只能退回（腳手架 #233）。
                back, why = evidence_ci_red(factory, outcomes, number)
                if back == "reworked":
                    note = f"派工退回實作站：{why}。換成 fac-ready，下一次重排派它"
                elif back:
                    note = f"{why}。派工沒有退回，等你看。{note}"
            if passing:
                if action != "run":
                    note = f"autopilot 會看能不能合併。{note}"
                else:
                    verdict, why = autopilot_merge(factory, passing, number, outcomes)
                    if verdict == "stop" and merged_meanwhile(factory, f"task/{number}"):
                        print(f"#{number:<5} {label:22} PR 剛剛合併了")
                        pr = "MERGED"
                        note = "autopilot 動手之前 PR 已經合併了"
                    elif verdict == "merged":
                        print(f"#{number:<5} {label:22} autopilot 合併了 PR（{why}）")
                        pr = "MERGED"
                        note = "autopilot 合併了 PR"
                    elif verdict == "wait":
                        note = f"autopilot 在等：{why}"
                    elif verdict == "reworked":
                        note = f"autopilot 退回實作站：{why}。換成 fac-ready，下一次重排派它"
                    else:
                        note = f"autopilot 停下來：{why}"
                        autopilot_hold(factory, outcomes, number, why)
            if pr == "MERGED":
                skill, ship = "fac-ship", True
                note = note if note.startswith("autopilot") else "廠主合併了 PR"
            elif pr is None:
                note = f"找不到 task/{number} 的 PR。{note}"
            elif pr == "CLOSED":
                note = f"PR 關了但沒有合併。{note}"
        if skill is None:
            print(f"#{number:<5} {label:22} 不派工。{note}")
            # 記下它停在這裡。等廠主處理完回到原本的標籤，簽名就不一樣，會再派一次。
            if action == "run" and state.get(key) != label:
                state[key] = label
                save_state(factory, state)
            continue
        spec = spec_for(factory, number) if skill == "fac-spec" else None
        waiting = spec_waiting(spec) if spec else None
        rule = gates_for(factory, conf, ap, number, labels) if waiting else None
        if waiting and spec.get("hold") and rule["gates"][waiting] == "auto":
            # 規格站要廠主逐條答的那一道（例如偏離原稿，fac-spec 3.4.1）。autopilot 不替他答（腳手架 #120）。
            print(f"#{number:<5} {label:22} 不派工。待核准 {waiting}：{spec['hold']}。autopilot 不替你答")
            if action == "run":
                note_waiting(factory, state, key, signature(label, spec))
            continue
        if waiting and action == "run" and not spec.get("preapproved") and rule["gates"][waiting] == "auto":
            # 這一道由派工替廠主核准。後面每一道也都是自動的，就預先核准，規格站一路寫完（fac-spec 6）；
            # 後面還有要停的，只核准這一道。
            rest = SPEC_STAGES[SPEC_STAGES.index(waiting):]
            every = all(rule["gates"][s] == "auto" for s in rest)
            print(f"#{number:<5} {label:22} 派工替廠主核准 {waiting}{'與後面的每一道' if every else ''}")
            if autopilot_preapprove(factory, rule["ap"], number, "all" if every else waiting):
                spec = spec_for(factory, number)
                waiting = spec_waiting(spec) if spec else None
        if waiting:
            print(f"#{number:<5} {label:22} 不派工。待核准 {waiting}")
            if action == "run":
                note_waiting(factory, state, key, signature(label, spec))
            continue
        if label in REVIEW_LABELS and gates_for(factory, conf, ap, number, labels)["gates"]["review"] == "stop" \
                and not review_passed(factory, outcomes, number, labels):
            print(f"#{number:<5} {label:22} 不派工。待核准：看風險說明。看過了貼 {reviewed_label(factory)}")
            if action == "run":
                with WRITE_LOCK:
                    hold_review(factory, outcomes, number, label)
            continue
        kids = ""
        if spec and spec.get("phase") == "implementing":
            # 拆完了，子任務在跑。全部關了才叫規格站回來收尾（fac-spec 6.2）。
            kids, got, blocks = children_mark(factory, number)
            if got is None:
                # 先看讀不讀得到。讀失敗當成 0 筆的話，gh 一時失敗就白起一個規格站去補開（腳手架 #163）。
                print(f"#{number:<5} {label:22} 不派工。implementing，但讀不到掛在它底下的子任務")
                continue
            total = got[1]
            if blocks and total < blocks:
                # 開子任務開到一半斷了。只等開出來的那幾筆，少的塊要到全部上線後才發現（腳手架 #122）。
                # 叫規格站回來補開。它照標題認得開過的那幾塊，不會重開（fac-spec 6）。
                note = f"子任務只開了 {total} 筆，tasks.md 有 {blocks} 塊。叫規格站補開"
            elif got[0]:
                ids = "、".join(f"#{n}" for n in got[0])
                print(f"#{number:<5} {label:22} 不派工。在等子任務 {ids}")
                continue
            else:
                late = merges_missing(factory, number)
                if late:
                    # 子任務關了，它的合併 commit 本機的預設分支還沒有。這時叫規格站收尾，
                    # 它讀到舊的 tasks.md，把做完的塊判成漏做（腳手架 #186）。下一次重排再看。
                    print(f"#{number:<5} {label:22} 不派工。子任務都關了，但 {late} 的合併還沒 fetch 到")
                    continue
        if skill in WAIT_FOR_BLOCKERS and (skill != "fac-spec" or spec_reads_code(spec)):
            repo = repo or repo_name(factory)
            blockers = waiting_on(factory, repo, number)
            if blockers is None:
                print(f"#{number:<5} {label:22} 不派工。讀不到 blocked-by，不知道它在不在等")
                continue
            if blockers:
                ids = "、".join(blockers)
                why = "。design 要照它們做完的樣子寫" if skill == "fac-spec" else ""
                print(f"#{number:<5} {label:22} 不派工。在等 {ids}{why}")
                continue
        if skill in NEEDS_DECLARATIONS:
            gaps = placeholders(factory) if gaps is None else gaps
            if gaps:
                print(f"#{number:<5} {label:22} 不派工。宣告沒填完：{'、'.join(gaps[:4])}"
                      + ("……" if len(gaps) > 4 else ""))
                continue
        sig = f"{label}|{MERGED_MARK}" if ship else signature(label, spec) + kids
        if not synced and skill not in OWN_TREE and state.get(key) != sig:
            print(f"#{number:<5} {label:22} 不派工。主 checkout 跟 GitHub 分岔了，{skill} 會讀到舊檔")
            continue
        if state.get(key) != sig:
            wait = limit_cooldown(conf, outcomes)
            if wait:
                print(f"#{number:<5} {label:22} 不派工。等用量上限解除，還要約 {wait} 分鐘。{skill}")
                continue
        if state.get(key) == sig:
            last = outcomes.get(key) or {}
            if last.get("signature") == sig and last.get("result") in ("failed", "stopped"):
                word = "失敗了" if last["result"] == "failed" else "停下來了"
                print(f"#{number:<5} {label:22} 派過，但工人{word}（{last.get('at', '')}）。要人出手。{skill}")
            else:
                print(f"#{number:<5} {label:22} 已經派過了，跳過。{skill}")
            continue
        station = station_of(skill, spec)
        if len(station_starts(outcomes, key, station)) >= station_max(conf):
            print(f"#{number:<5} {label:22} 不派工。在 {station} 起過 {station_max(conf)} 次了，換成 {STOPPED_LABEL} 等廠主")
            if action == "run":
                station_full(factory, state, outcomes, number, label, station, station_max(conf))
            continue
        if action == "run":
            if skill in PARALLEL_OK:
                if sum(1 for j in running.values() if j[1] in PARALLEL_OK) >= parallel:
                    print(f"#{number:<5} {label:22} 等位子。並行的 {parallel} 個位子都有工人。{skill}")
                    continue
            elif any(j[1] not in PARALLEL_OK for j in running.values()):
                print(f"#{number:<5} {label:22} 等主 checkout。上一個跑在主 checkout 的工人還沒結束。{skill}")
                continue
        print(f"#{number:<5} {label:22} → {skill}  {note}")
        if action != "run":
            continue
        argv = worker_argv(worker, skill, number)
        # 開始時間從派工決定派這一筆算起，包含準備 worktree 與裝依賴（腳手架 #145）。
        mark_started(factory, key, skill, sig)
        cwd = factory
        tree = None
        rework = None
        if skill in NEEDS_WORKTREE:
            tree = make_worktree(factory, conf, number, skill)
            if tree is None:
                mark_done(factory, key)
                continue
            cwd = tree
            if WORKTREE_START.get(str(tree)):
                # run-worker.sh 是工廠自己的，不改它。環境變數一路傳到它結束時叫的 trace.py。
                argv = ["env", f"FAC_WORKTREE_START={WORKTREE_START[str(tree)]}", *argv]
            print(f"       worktree {tree}")
            if skill == "fac-implement":
                block = block_of(factory, number)
                if block and not (tree / "specs" / block[0] / "tasks.md").is_file():
                    # 規格拆出的一塊，worktree 裡卻沒有那份規格：規格 PR 還沒合併，或 worktree 從舊的
                    # 預設分支開。派了實作站只會讀不到規格、停下來（腳手架 #183）。不記簽名，下一次重排再看。
                    print(f"       worktree 裡沒有 specs/{block[0]}/。等規格進預設分支，這一輪不派")
                    drop_worktree(factory, tree)
                    mark_done(factory, key)
                    continue
                if not install(factory, tree, conf, skill):
                    if (tree / MERGING_FILE).is_file():
                        # 合併中途裝依賴失敗多半是依賴清單衝突了。丟掉重開只會再衝突一次，每一輪繞圈（腳手架 #192）。
                        print(f"       worktree 停在合併中途，裝依賴失敗也照樣派。{MERGING_FILE} 寫了要先解衝突")
                    else:
                        drop_worktree(factory, tree)
                        mark_done(factory, key)
                        continue
                # 上一輪留下的 worktree 可能帶著舊的內文。留著的話，派工會拿它替這一輪開 PR（腳手架 #202）。
                (tree / PR_BODY_FILE).unlink(missing_ok=True)
                # 派工改寫成「不是退回的一輪」也寫在同一個檔案，所以先拿掉舊的。
                (tree / REWORK_FILE).unlink(missing_ok=True)
                pr = write_rework(factory, tree, number)
                if pr:
                    rework = (pr, remote_head(factory, number))
                rule = gates_for(factory, conf, ap, number, labels)
                # 廠主把技術設計交出去了，規格跟 code 對不上時才照建議做（fac-implement 3.1.3）。
                write_autopilot_note(tree, rule["ap"] if rule["gates"]["design"] == "auto" else None)
                write_block_note(tree, block)
        elif skill in VERIFY_TREE:
            tree = make_verify_tree(factory, conf, number)
            if tree is None:
                mark_done(factory, key)
                continue
            cwd = tree
        if skill in SUGGEST_SKILLS:
            write_suggest_note(cwd, number, gates_for(factory, conf, ap, number, labels))
        write_resumed(cwd, number, skill, sig, outcomes)
        last = outcomes.get(key) or {}
        if last.get("result") == "stopped" or last.get("answers"):
            write_answers(factory, cwd, number)
        if reviewed_label(factory) in labels:
            # 看過的是這一輪的風險說明。用掉就撕，下一輪要重看。撕不掉也沒關係，工人結束時會再撕一次。
            if label in REVIEW_LABELS:
                with WRITE_LOCK:
                    outcomes.setdefault(REVIEW_HOLD_KEY, {}).setdefault(key, {})["passed"] = remote_head(factory, number)
                    save_json(factory, OUTCOME_FILE, outcomes)
            edit_labels(factory, number, remove=[reviewed_label(factory)])
        # 起工人之前先記，不是之後。起到一半掛掉也不會被派第二次 ——
        # 開 PR、貼評論、部署都有副作用。見 docs/factory.md 5.5.4。
        with WRITE_LOCK:
            count_start(outcomes, key, station, skill)
            save_json(factory, OUTCOME_FILE, outcomes)
            state[key] = sig
            save_state(factory, state)
        job = (number, skill, sig, argv, cwd, tree, rework, labels)
        # 撞到用量上限的話，主迴圈不再叫這裡，上面的冷卻檢查也擋得住下一次 run。
        future = pool.submit(finish, factory, conf, state, outcomes, job, f"#{number} │ ")
        running[future] = job
        started += 1
    return started


def scheduled(factory: Path, conf, state, outcomes, worker):
    """監控與外迴圈。不由標籤觸發，由帳本算出來（腳手架 #112）。

    監控站上面沒有人，派工直接起它。外迴圈要廠主點頭，派工不替他起：
    開一筆 fac-needs-decision 的任務提醒他，一個週期一筆。"""
    monitor, improve = due(factory, conf, outcomes)
    if monitor:
        run_monitor(factory, conf, outcomes, worker)
    if improve:
        remind_improve(factory, conf, outcomes)


def run_monitor(factory: Path, conf, outcomes, worker):
    day = today().isoformat()
    last = outcomes.get(MONITOR_KEY) or {}
    if last.get("day") == day and last.get("result") != "limit":
        # 一天只起一次。監控站寫了帳本，明天之前就不到期；沒寫就是它卡住了，要人看，
        # 不要每五分鐘再起一次。
        if last.get("result") != "advanced":
            word = {"failed": "失敗了", "stopped": "沒有寫進帳本"}.get(last.get("result"), last.get("result"))
            print(f"監控   今天派過，但工人{word}（{last.get('at', '')}）。要人出手。明天再派")
        return
    wait = limit_cooldown(conf, outcomes)
    if wait:
        print(f"監控   不派工。等用量上限解除，還要約 {wait} 分鐘")
        return
    print(f"監控   → fac-monitor")
    before = ledger_last_day(factory, "量測")
    mark_started(factory, MONITOR_KEY, "fac-monitor")
    try:
        code, tail, blocked = run_worker(worker_argv(worker, "fac-monitor", MONITOR_TASK), factory,
                                         on_start=lambda pid: note_pid(factory, MONITOR_KEY, pid))
    finally:
        started = mark_done(factory, MONITOR_KEY)
    if hit_limit(code, tail):
        result = "limit"
        print("       撞到用量上限。冷卻之後重派")
    elif code != 0:
        result = "failed"
    elif ledger_last_day(factory, "量測") == before:
        # 監控站每輪一定記一列量測（fac-monitor 硬規則 5）。沒記就是停下來了。
        result = "stopped"
    else:
        result = "advanced"
    if result in ("failed", "stopped"):
        # 監控沒有任務可以貼留言。印出來，並記下來讓 plan 與控制台看得到。
        print(f"       工人{'失敗了' if result == 'failed' else '沒有寫進帳本'}（結束碼 {code}）。最後的輸出：")
        for line in tail[-10:]:
            print(f"       │ {line}")
    if result != "limit":
        collect_feedback(factory, "fac-monitor", None, result, code, tail, blocked)
    at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    outcomes[MONITOR_KEY] = {"skill": "fac-monitor", "result": result, "exit": code,
                             "blocked": len(blocked), "started": started, "at": at, "day": day}
    save_json(factory, OUTCOME_FILE, outcomes)


def remind_improve(factory: Path, conf, outcomes):
    """外迴圈到期。開一筆任務提醒廠主，不起工人（腳手架 #112）。

    外迴圈的四條硬規則有一條是「沒有廠主點頭不准改」，而 cron 起的工人上面沒有人。
    提醒貼 fac-needs-decision：派工不派它，控制台把它列在待決定。"""
    open_ones = subprocess.run(
        ["gh", "issue", "list", "--state", "open", "--search", f"{IMPROVE_TITLE} in:title",
         "--json", "number", "--jq", ".[].number"],
        cwd=factory, capture_output=True, text=True,
    )
    if open_ones.returncode == 0 and open_ones.stdout.strip():
        print(f"外迴圈 提醒還開著：#{open_ones.stdout.split()[0]}。待決定")
        return
    every = (conf.get("dispatch") or {}).get("improve_every_days", 7)
    names = "\n".join(f"- `{n}`" for n in IMPROVE_SKILLS)
    body = (f"派工：外迴圈到期了。帳本「帳」那一節的最後一列，或上一次提醒，距今超過 {every} 天。\n\n"
            "外迴圈要你點頭才改檔案，所以派工不替你起它。在對話裡一份一份跑：\n\n"
            f"{names}\n\n"
            "每一份撈訊號、提案，一次最多兩條。沒有值得提的就說沒有。跑完關掉這一筆。\n\n"
            f"下一次提醒是 {every} 天後，或帳本多一列之後的 {every} 天，取晚的。\n"
            + feedback_summary(factory))
    tmp = factory / ".factory" / "tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    path = tmp / "dispatch-improve.md"
    path.write_text(body, encoding="utf-8")
    done = subprocess.run(
        ["gh", "issue", "create", "--title", IMPROVE_TITLE,
         "--label", "fac-needs-decision", "--body-file", str(path)],
        cwd=factory, capture_output=True, text=True,
    )
    if done.returncode != 0:
        print(f"外迴圈 提醒開不了：{done.stderr.strip()}")
        return
    url = done.stdout.strip().splitlines()[-1] if done.stdout.strip() else ""
    print(f"外迴圈 開了提醒 {url}")
    at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    outcomes[IMPROVE_KEY] = {"skill": "fac-improve-*", "result": "reminded",
                             "issue": url.rsplit("/", 1)[-1], "at": at,
                             "day": today().isoformat()}
    save_json(factory, OUTCOME_FILE, outcomes)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
