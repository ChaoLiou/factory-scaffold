#!/usr/bin/env bash
#
# 預覽指令。起預覽、重置初始資料、收掉預覽。驗證站碰得到產品指令只有這一條路；實作站也用它重現（腳手架 #218）。
# **整檔共用，腳手架維護。雜湊守它。**
#
# 為什麼包成一支腳本，不直接給驗證站 Bash(npm:*) 之類：
# 合約宣告裡的指令是產品技術，每座工廠不一樣，允許清單寫不出來。
# 給寬了（Bash(*)），驗證站就什麼都能跑。包成一支只讀 contract.json 的腳本，
# 驗證站能跑的就只有合約宣告寫的那幾條。跟 push-spec.sh 同一個道理：架構層，不是 skill 層。
#
# 它跑的指令只從 .factory/contract.json 讀，不收任何指令當參數。
# 驗證站的寫檔只開到 .factory/evidence/ 與 .factory/tmp/（tools.json 的 Edit 規則），所以它改不了 contract.json。
#
# 預覽跟這支腳本跑在同一個一次性 container 裡（工人的 container）。
# 沒有發布任何 port，外面連不到；container 跑完就丟掉。見 fac-verify 第 2 節。
#
# 用法：
#   .factory/preview.sh up      跑 preview.up_command（背景），等 preview.address 回應
#   .factory/preview.sh reset   跑 seed.reset_command，再跑 seed.ready_check
#   .factory/preview.sh down    收掉 up 起的那一組行程
#
# 失敗就非零，並說是哪一步、合約的哪一格。不重試，不猜。

set -euo pipefail

fail() { echo "preview：$*" >&2; exit 1; }

[[ $# -eq 1 ]] || fail "用法：$0 up|reset|down"
here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
root=$(cd -- "$here/.." && pwd)
cd -- "$root"

contract=.factory/contract.json
[[ -f $contract ]] || fail "找不到 $contract"
mkdir -p .factory/tmp
log=.factory/tmp/preview.log
pidfile=.factory/tmp/preview.pid

# 讀合約的一格。空的或還是 {{...}} 佔位字就停：合約宣告沒寫的事不猜。
field() {
  python3 - "$contract" "$1" <<'PY'
import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
v = d
for k in sys.argv[2].split("."):
    v = v.get(k) if isinstance(v, dict) else None
if v is None or (isinstance(v, str) and (not v.strip() or "{{" in v)):
    sys.exit(f"preview：contract.json 的 {sys.argv[2]} 還沒寫。合約宣告沒寫的事不猜")
print(v)
PY
}

case $1 in
  up)
    cmd=$(field preview.up_command)
    address=$(field preview.address)
    timeout=$(field preview.ready_timeout_seconds)
    [[ -f $pidfile ]] && kill -0 "$(<"$pidfile")" 2>/dev/null && fail "預覽已經在跑（pid $(<"$pidfile")）。先 down"
    echo "preview：起預覽：$cmd"
    # setsid：自成一個行程組，down 才收得乾淨；也不會跟著這一次 Bash 呼叫結束。
    setsid bash -c "$cmd" > "$log" 2>&1 < /dev/null &
    echo $! > "$pidfile"
    case $address in
      http://*|https://*) ;;
      *) echo "preview：address 不是網址（$address），不等回應"; exit 0 ;;
    esac
    for ((i = 0; i < timeout; i += 2)); do
      if curl -fsS -o /dev/null "$address" 2>/dev/null; then echo "preview：$address 回應了"; exit 0; fi
      kill -0 "$(<"$pidfile")" 2>/dev/null || { tail -20 "$log" >&2; fail "preview.up_command 在 $address 回應之前就結束了。log 在 $log"; }
      sleep 2
    done
    tail -20 "$log" >&2
    fail "等了 ${timeout} 秒，$address 沒有回應（preview.ready_timeout_seconds）。log 在 $log"
    ;;
  reset)
    reset=$(field seed.reset_command)
    check=$(field seed.ready_check)
    echo "preview：重置初始資料：$reset"
    bash -c "$reset" || fail "seed.reset_command 失敗"
    bash -c "$check" > /dev/null || fail "seed.ready_check 失敗：重置之後產品沒有回到已知狀態"
    echo "preview：初始資料就緒"
    ;;
  down)
    [[ -f $pidfile ]] || { echo "preview：沒有在跑"; exit 0; }
    pid=$(<"$pidfile")
    kill -TERM -- "-$pid" 2>/dev/null || true
    rm -f "$pidfile"
    echo "preview：收掉了"
    ;;
  *) fail "不認得「$1」。只有 up、reset、down" ;;
esac
