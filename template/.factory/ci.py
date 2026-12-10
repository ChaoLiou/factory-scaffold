#!/usr/bin/env python3
"""合併前檢查。**整檔共用，腳手架維護。雜湊守它。**

要擋什麼是共用的：這一份與 .github/workflows/factory-checks.yml。
怎麼擋由工廠宣告：.factory/checks.json。所以換技術棧不用改這一份。

跑之前先查 contract.json 的 allowance 形狀：每一條三個欄位，kind 對得上產品型態。
形狀不對的容許清單驗證站不認，逐像素比對會紅，看起來像初始資料沒重置乾淨（腳手架 #83）。

它跑 checks.json 的三樣，依序：
    1. commands.install、commands.test、commands.build
    2. ci 的每一條
    3. ci_when_personal_data 的每一條（ci_when_personal_data_applicable 是 true 才跑）

不適用的跳過：物件帶 "applicable": false。
紅了而 red_blocks_merge 是 true → 結束碼 1，擋合併。false → 印出來，不擋。
還有 {{ 佔位字串 → 結束碼 1。宣告沒填完的工廠不准綠。

指令跑在工人的映像裡，產品技術的執行環境由 .factory/worker/Dockerfile 的基底映像帶。
CI 機器上什麼都沒裝，映像裡有什麼就是什麼。

只改文件的改動走快速通道（腳手架 #172）：改動全部在 specs/ 與 docs/ 底下時，
不建映像、不跑 checks.json，只跑 docs 那幾條檢查，幾秒鐘結束。required check 照樣回報。
規格與帳本一天改幾十次，每次補跑整套 build 和測試，約佔 CI 四成。

用法：
    ci.py scope --event <事件> --base <sha>  判斷走哪一條。把 full=true／false 寫進 $GITHUB_OUTPUT
    ci.py docs                              快速通道：specs/ 底下的 json 解析得了，spec.json 形狀對
    ci.py build [--claude-version <版本>]   建工人的映像。基底讀 factory.json
    ci.py build --github-output             不建，把映像名、build context、build args 寫進 $GITHUB_OUTPUT。
                                            factory-checks.yml 拿它們給 buildx，用 GitHub Actions 的快取建（腳手架 #126）
    ci.py run   [--image]                   跑 checks.json。--image 表示每一條在映像裡跑
"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CHECKS = ROOT / ".factory" / "checks.json"
FACTORY = ROOT / ".factory" / "factory.json"
CONTRACT = ROOT / ".factory" / "contract.json"
MANIFEST = ROOT / ".factory" / "manifest.json"
# 有畫面的三種跳過畫面上的區域，沒有畫面的兩種跳過回應裡的欄位。腳手架 docs/product-contract.md 7.4。
ALLOWANCE_KIND = {"web": "selector", "pwa": "selector", "native": "selector",
                  "service": "field", "cron": "field"}
WORKER_DIR = ROOT / ".factory" / "worker"


def die(msg):
    print(f"ci：{msg}", file=sys.stderr)
    sys.exit(1)


def container_conf():
    d = json.loads(FACTORY.read_text(encoding="utf-8"))
    c = (d.get("worker") or {}).get("container") or {}
    image = c.get("image") or "factory-worker"
    base = c.get("base_image") or ""
    if not base or "{{" in base:
        die("factory.json 的 worker.container.base_image 還沒填。"
            "照 docs/tech-spec.md 選一個 Debian 系的映像，產品技術的執行環境由它帶")
    return image, base


def build(argv):
    image, base = container_conf()
    version = "latest"
    if "--claude-version" in argv:
        version = argv[argv.index("--claude-version") + 1]
    else:
        # 本機有 claude 就用同一版：允許清單的行為會隨版本變。
        done = subprocess.run(["claude", "--version"], capture_output=True, text=True) \
            if shutil.which("claude") else None
        if done and done.returncode == 0:
            version = done.stdout.split()[0]
    args = [f"BASE_IMAGE={base}", f"CLAUDE_VERSION={version}"]
    # 驗證站的瀏覽器跟 factory.json 宣告的同一版。沒宣告就用 Dockerfile 的預設值。
    browser = (json.loads(FACTORY.read_text(encoding="utf-8")).get("browser") or {}).get("version") or ""
    if browser and "{{" not in browser:
        args.append(f"PLAYWRIGHT_VERSION={browser}")
    if "--github-output" in argv:
        # 映像只由 .factory/worker/ 與這幾個 build arg 決定，大多數 PR 都沒動到它們。
        # 每次從頭建要 96 秒，約佔 CI 六成（腳手架 #126）。快取由 buildx 管，這裡只交出參數。
        # 注意：CI 機器上沒有 claude，CLAUDE_VERSION 是 latest，快取命中時 claude 不會更新。
        # 合併前檢查不跑 claude，所以不影響。之後的驗證 job 要跑 claude 就傳 --claude-version。
        out = os.environ.get("GITHUB_OUTPUT")
        if not out:
            die("--github-output 只在 GitHub Actions 裡用")
        with open(out, "a", encoding="utf-8") as f:
            f.write(f"image={image}\ncontext={WORKER_DIR}\nbuild-args<<FAC_EOF\n" + "\n".join(args) + "\nFAC_EOF\n")
        print("ci：映像 " + image + "，build args：" + " ".join(args), flush=True)
        return 0
    cmd = ["docker", "build"]
    for a in args:
        cmd += ["--build-arg", a]
    cmd += ["-t", image, str(WORKER_DIR)]
    print("ci：" + " ".join(cmd), flush=True)
    return subprocess.run(cmd).returncode


def steps():
    """checks.json 攤成一串 (名字, 指令, 紅了擋不擋)。佔位字串直接回報。"""
    d = json.loads(CHECKS.read_text(encoding="utf-8"))
    out, gaps = [], []

    def add(name, cmd, blocks):
        if not isinstance(cmd, str) or not cmd:
            gaps.append(name)
        elif "{{" in cmd:
            gaps.append(name)
        else:
            out.append((name, cmd, blocks))

    for key in ("install", "test", "build"):
        add(f"commands.{key}", (d.get("commands") or {}).get(key), True)

    groups = [("ci", d.get("ci") or [])]
    flag = d.get("ci_when_personal_data_applicable")
    if isinstance(flag, str) and "{{" in flag:
        gaps.append("ci_when_personal_data_applicable")
    elif flag is True:
        groups.append(("ci_when_personal_data", d.get("ci_when_personal_data") or []))

    for group, items in groups:
        for i, item in enumerate(items):
            if item.get("applicable") is False:
                print(f"ci：跳過 {group}[{i}]（不適用）：{item.get('blocks', '')}")
                continue
            add(f"{group}[{i}] {item.get('blocks', '')}", item.get("command"),
                bool(item.get("red_blocks_merge")))
    return out, gaps


def allowance_gaps():
    """contract.json 的 allowance 每一條要有 kind、value、why，kind 對得上產品型態。"""
    if not CONTRACT.exists():
        return []
    items = json.loads(CONTRACT.read_text(encoding="utf-8")).get("allowance", [])
    if not isinstance(items, list):
        return ["allowance 要是一個清單"]
    form = None
    if MANIFEST.exists():
        form = json.loads(MANIFEST.read_text(encoding="utf-8")).get("product_form")
    want = ALLOWANCE_KIND.get(form)
    gaps = []
    for i, item in enumerate(items):
        name = f"allowance[{i}]"
        if not isinstance(item, dict):
            gaps.append(f"{name} 要是一個物件")
            continue
        extra = set(item) - {"kind", "value", "why"}
        if extra:
            gaps.append(f"{name} 多了 {'、'.join(sorted(extra))}。只有 kind、value、why")
        for key in ("kind", "value", "why"):
            v = item.get(key)
            if not isinstance(v, str) or not v.strip():
                gaps.append(f"{name}.{key} 是空的")
            elif "{{" in v:
                gaps.append(f"{name}.{key} 還是佔位字串")
        kind = item.get("kind")
        if isinstance(kind, str) and "{{" not in kind and want and kind != want:
            gaps.append(f"{name}.kind 是 {kind}，產品型態 {form} 要用 {want}")
    return gaps


def run(argv):
    in_image = "--image" in argv
    image = container_conf()[0] if in_image else None
    shape = allowance_gaps()
    if shape:
        die("contract.json 的容許清單形狀不對：" + "；".join(shape))
    plan, gaps = steps()
    if gaps:
        die("宣告沒填完，不准綠：" + "、".join(gaps))

    rows, red = [], False
    for name, cmd, blocks in plan:
        print(f"\n== {name}\n$ {cmd}", flush=True)
        if image:
            argv_ = ["docker", "run", "--rm", "--user", f"{os.getuid()}:{os.getgid()}",
                     "-e", "HOME=/tmp", "-e", "CI=true",
                     "-v", f"{ROOT}:/w", "-w", "/w", "--entrypoint", "bash", image, "-c", cmd]
        else:
            argv_ = ["bash", "-c", cmd]
        code = subprocess.run(argv_, cwd=ROOT).returncode
        if code == 0:
            rows.append((name, "綠"))
        elif blocks:
            rows.append((name, f"**紅（{code}），擋合併**"))
            red = True
        else:
            rows.append((name, f"紅（{code}），不擋"))
        if code != 0 and name == "commands.install":
            break

    table = "| 檢查 | 結果 |\n|---|---|\n" + "\n".join(f"| {n} | {r} |" for n, r in rows)
    print("\n" + table)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write("## 合併前檢查\n\n" + table + "\n")
    return 1 if red else 0


# 只改這兩處就走快速通道。其他任何一個檔案（包括 .factory/ 與 .github/）都跑整套。
DOCS_ONLY = ("specs/", "docs/")
# push 到預設分支的改動，PR 或 merge queue 已經跑過整套。只有工人的映像要在預設分支上建一次，
# 快取才給之後的每一個 PR 用（腳手架 #126）。所以 push 只在動到這幾處時跑整套。
PUSH_FULL = (".factory/worker/", ".factory/factory.json")
SPEC_STAGES = ("requirements", "design", "tasks")


def changed(base):
    """base 到 HEAD 改了哪些檔案。算不出來回 None。"""
    if not base or set(base) == {"0"}:
        return None
    done = subprocess.run(["git", "diff", "--name-only", base, "HEAD"], cwd=ROOT, capture_output=True, text=True)
    if done.returncode != 0:
        print(f"ci：算不出 {base[:7]} 到 HEAD 改了什麼：{done.stderr.strip()}", flush=True)
        return None
    return [l for l in done.stdout.splitlines() if l.strip()]


def scope(argv):
    """走整套還是快速通道。算不出來一律整套 —— 不確定就走貴的那一條。"""
    event = argv[argv.index("--event") + 1] if "--event" in argv else ""
    base = argv[argv.index("--base") + 1] if "--base" in argv else ""
    files = changed(base) if event in ("pull_request", "merge_group", "push") else None
    if files is None:
        full, why = True, f"{event or '手動'}：算不出改了什麼"
    elif event == "push":
        hit = [f for f in files if f.startswith(PUSH_FULL)]
        full = bool(hit)
        why = f"push 動到工人的映像：{'、'.join(hit[:3])}" if hit else \
            f"push 的 {len(files)} 個檔案已經在 PR 或 merge queue 跑過整套"
    else:
        other = [f for f in files if not f.startswith(DOCS_ONLY)]
        full = bool(other) or not files
        why = f"改到 {'、'.join(other[:3])}" + ("……" if len(other) > 3 else "") if other else \
            (f"{len(files)} 個檔案全部在 specs/、docs/ 底下" if files else "沒有改動")
    print(f"ci：{'整套' if full else '快速通道'}。{why}", flush=True)
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as f:
            f.write(f"full={'true' if full else 'false'}\n")
    return 0


def docs(argv):
    """快速通道的檢查。specs/ 底下每一個 json 解析得了，spec.json 的形狀對。

    「approved 只有廠主能設」不在這裡查：CI 看不出誰改的。那一條擋在 push-spec.sh 與 approve-spec.sh，
    規格站推得上去的只有那一支（腳手架 #52）。"""
    bad = []
    for path in sorted((ROOT / "specs").rglob("*.json")):
        rel = path.relative_to(ROOT)
        try:
            d = json.loads(path.read_text(encoding="utf-8"))
        except ValueError as e:
            bad.append(f"{rel} 解析不了：{e}")
            continue
        if path.name != "spec.json":
            continue
        if not isinstance(d.get("issue"), int):
            bad.append(f"{rel} 少了 issue，或它不是數字")
        if not isinstance(d.get("phase"), str) or not d.get("phase"):
            bad.append(f"{rel} 少了 phase")
        approvals = d.get("approvals")
        if not isinstance(approvals, dict):
            bad.append(f"{rel} 少了 approvals")
            continue
        for stage in SPEC_STAGES:
            a = approvals.get(stage) or {}
            if a.get("approved") and not a.get("generated"):
                bad.append(f"{rel} 的 {stage} 核准了，卻還沒寫出來")
    for b in bad:
        print(f"ci：{b}", flush=True)
    print(f"ci：快速通道{'紅' if bad else '綠'}。" + ("" if bad else "specs/ 的 json 都解析得了，spec.json 形狀對"))
    return 1 if bad else 0


def main(argv):
    cmds = {"build": build, "run": run, "scope": scope, "docs": docs}
    if len(argv) < 2 or argv[1] not in cmds:
        print(__doc__)
        return 2
    return cmds[argv[1]](argv[2:])


if __name__ == "__main__":
    sys.exit(main(sys.argv))
