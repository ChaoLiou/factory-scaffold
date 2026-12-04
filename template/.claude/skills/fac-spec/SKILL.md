---
name: fac-spec
description: 規格站。把一筆複雜任務寫成功能層級規格：requirements、design、tasks 三份，三道核准各自是一個關卡。簡單任務不進這一站。帶 fac-needs-spec 標籤的任務用它。
---

# 規格站

這一站把一筆複雜任務寫成規格。

**三道核准依序推進。一次只推一道。** 每一道都是關卡。

<!-- fac:shared:start -->
<!-- 這一份由腳手架維護。不要改。改了升級會停下來回報。 -->

## 0. 先讀

| 讀什麼 | 拿什麼 |
|---|---|
| `CONTEXT.md` 的「工廠運作」那一節 | 名詞 |
| 這筆任務的內文 | 廠主要什麼 |
| `SPEC.md` | 不變量、核心能力、不做的事 |
| `docs/tech-spec.md` | 架構規則與目前的形狀 |
| `.factory/security.md` 第 3 節 | 碰資料之前 |

## 1. 邊界

| 做 | 不做 |
|---|---|
| 寫 `requirements.md`、`design.md`、`tasks.md` | 寫 code |
| 寫完一道就 commit 並 push `specs/<feature>/` | 動 `specs/<feature>/` 以外的檔案 |
| 把需求對到設計 | 自己設 `approved` |
| 標出還沒決定的事 | 一次產出三份 |
| 拆出可以派工的任務 | 改 `SPEC.md` 的不變量 |

**`approved` 只有廠主能設。** 你只設 `generated`。

改不變量是產品決定。要改就另開一筆任務。

## 2. 產出的四個檔案

```
specs/<feature>/
  spec.json        狀態與三道核准
  requirements.md  要達成什麼
  design.md        怎麼做
  tasks.md         做哪些事
```

`spec.json`：

```json
{
  "feature_name": "<feature>",
  "issue": <任務編號>,
  "language": "zh-TW",
  "created_at": "<ISO 8601>",
  "updated_at": "<push-spec.sh 蓋>",
  "phase": "initialized",
  "approvals": {
    "requirements": { "generated": false, "approved": false },
    "design":       { "generated": false, "approved": false },
    "tasks":        { "generated": false, "approved": false }
  }
}
```

`phase` 依序：`initialized` → `requirements-generated` → `design-generated` → `tasks-generated` → `implementing` → `done`。

**`issue` 一定要填。** 派工靠它找到這筆任務的 `spec.json`：產出了還沒核准就不派工，那是關卡。

**`updated_at` 不要寫。** `push-spec.sh` 在 commit 之前蓋上。你沒有時鐘，寫了也是猜的。

### 2.1 寫完就推

**GitHub 上的 `specs/<feature>/` 是唯一的真相。** 廠主在控制台核准或退回，那一下落成預設分支上的 commit。你寫的東西只留在工作目錄，廠主看不到，派工也會讀到舊的。

所以每一道寫完、`spec.json` 改好之後，跑這一行：

```
.factory/push-spec.sh <feature>
```

| | |
|---|---|
| 它做什麼 | 只 commit `specs/<feature>/`，然後 push 到預設分支。commit 訊息由 `spec.json` 組，`updated_at` 由它蓋 |
| 寫法 | **就是上面那一行。** 不要加 `bash`、`./`，也不要跟別的指令用 `&&` 或 `;` 串在一起 —— 那樣會被權限擋下 |
| 沒有改動 | 它什麼都不做。重跑是安全的 |
| 失敗 | 它會說為什麼：不在預設分支、本機有別的還沒推的 commit、跟 GitHub 上的改動衝突、繞過了廠主沒接受過的規則。**停下來，在任務上留言照實回報。** 不要自己修 |
| 繞過規則 | 它會印「繞過了預設分支的規則」。「要走 PR」與「要過 `factory-checks`」那兩條是廠主接受過的，照常往下走 |

你拿不到其他 git 指令。這是刻意的：這一站只該推規格。

它直接推到預設分支，繞過「要走 PR」的分支保護。這是廠主同意的，理由見 `.factory/tools.json` 的 `spec_push`。

## 3. 第一道：requirements.md

```markdown
# 需求文件 — <feature>

## 專案描述
<一到三段。為什麼要做，以及要達成什麼>

## 範圍界定

**本次範圍包含：**
- <一條一行>

**本次範圍不包含（相鄰但不擁有）：**
- <那個東西>：<為什麼不做>

## Requirement 1: <標題>

**User Story:** 身為<角色>，我希望<能力>，以便<目的>。

#### Acceptance Criteria

1. The <主體> shall <行為>。
2. When <條件>, the <主體> shall <行為>。
3. If <條件>, then the <主體> shall <行為>。
```

### 3.1 驗收條件只有三種句型

| 句型 | 什麼時候用 |
|---|---|
| `The X shall Y` | 永遠成立的性質 |
| `When A, the X shall Y` | 事件觸發的行為 |
| `If A, then the X shall Y` | 條件成立時的行為 |

**寫不進這三種句型的，通常是願望，不是驗收條件。**

一條驗收條件只講一件事。要用「並且」就拆成兩條。

### 3.2 「不包含」那一節要寫理由

它防止範圍蔓延，而且它是實作站的禁區 —— `fac-implement` 只做寫明的事。

沒有理由的那一條，下一輪沒有人敢守。

### 3.3 驗收條件與不變量的關係

不變量在 `SPEC.md`，很少變。驗收條件在這裡，一個功能一組。

| | 哪裡 | 誰驗 |
|---|---|---|
| 不變量 | `SPEC.md` | 驗證站。它是證據的判準來源 |
| 驗收條件 | `requirements.md` | 審查站。它是「做到了沒」的判準 |

這次改動會動到不變量的時候，停下來。那是產品決定，要廠主先點頭。

## 4. 第二道：design.md

十二節，依序：

| | 節 | 內容 |
|---|---|---|
| 1 | Overview | 一段。要改什麼 |
| 2 | Goals / Non-Goals | 做與不做 |
| 3 | **Boundary Commitments** | 這次改動切成哪幾塊 |
| 4 | Architecture | 架構 |
| 5 | File Structure Plan | 哪些檔案會被改或新增 |
| 6 | Components & Interfaces | 每塊的介面 |
| 7 | Data Models | 資料模型 |
| 8 | System Flows | 一筆請求怎麼走 |
| 9 | Testing Strategy | 怎麼驗 |
| 10 | Integration & Migration Notes | 上線順序 |
| 11 | Open Questions / Risks | 還沒決定的、有風險的 |
| 12 | **Requirements Traceability** | 每條驗收條件對到哪一塊 |

### 4.1 Boundary Commitments

把這次改動切成幾塊，每塊是一個可以獨立完成的單位。

**沒有 Boundary，大功能拆不成能派工的任務。** 它的用途在 `tasks.md`：一個 Boundary 可以拆成一筆子任務。

### 4.2 Full Block 與 Summary Only

第 6 節的每一塊標一個深度：

| 深度 | 寫到什麼程度 | 哪些塊 |
|---|---|---|
| Full Block | 介面、型別、邊界條件都寫清楚 | 碰資料、碰授權、碰金流、有多種做法的 |
| Summary Only | 一段話說明意圖 | 其他 |

**不要全部寫 Full Block。** 那會把設計寫成實作，而且廠主在關卡上讀不完。

### 4.3 Requirements Traceability

一張表，把第 3 節的每條驗收條件對到第 6 節的某一塊。

| 對不到的東西 | 意思 |
|---|---|
| 驗收條件對不到塊 | **設計漏了** |
| 塊對不到驗收條件 | **在做沒人要的東西** |

這張表是這一道唯一的自檢。不要跳過它。

## 5. 第三道：tasks.md

```markdown
# 實作任務 — <feature>

- [ ] 1. <Boundary 名稱>
- [ ] 1.1 <任務標題>
  - <要做的事，一條一行>
  - 可觀察完成狀態：<做完之後，從外面看得到什麼>
  - _Requirements: 1.1, 1.2_
  - _Boundary: <Boundary 名稱>_
```

### 5.1 可觀察完成狀態

**這一行是這一道最重要的東西。**

它寫「做完之後，從外面看得到什麼」。不是「寫好了」，是一個可以被檢查的狀態。

| | 例子 |
|---|---|
| 好 | 「migration 內容包含 rename、add column、逐列 backfill，而且 NOT NULL 的順序在 backfill 之後」 |
| 壞 | 「migration 寫好了」—— 檢查不了 |

它是 `fac-implement` 開 PR 之前的自檢輸入。沒有它，「做完了」只是工人的自述。

### 5.2 兩個標籤都要寫

- `_Requirements: …_` —— 這個任務滿足哪幾條驗收條件。
- `_Boundary: …_` —— 這個任務屬於哪一塊。

它們讓三份文件互相咬住。少一個，`tasks.md` 就變成一張沒有來源的清單。

### 5.3 一塊一筆子任務，而每一塊要合併得了

`tasks.md` 的每一個 Boundary 會變成一筆子任務，各自走實作、審查、驗證、合併。所以拆法要過兩關。

**一、每一塊合併之後，CI 還是綠的。** 照依賴順序一塊一塊想：合併到這一塊為止，`.factory/checks.json` 裡 `red_blocks_merge: true` 的那幾條過不過得了？過不了就調整拆法，或讓前面那一塊先放一個最小的空殼。不然廠主在第一塊就要選：合併紅的，讓「紅了不能合併」從第一天起變成假的；或者不合，後面全卡住。

**二、實作站做不到的事，不排給它。** 子任務帶 `fac-ready`，接手的是實作站。它做不到的那幾類要寫明由誰做：

| 做不到的 | 為什麼 | 寫給誰 |
|---|---|---|
| 產生二進位檔：圖片、錄影、字型 | 它只寫得了文字 | 驗證站用 Playwright 截或錄，或廠主提供。寫成「要有人補」，不寫成完成狀態 |
| 要真瀏覽器才看得到的完成狀態 | 它的執行環境不保證有瀏覽器 | 寫成驗證站的證據項目。實作站的完成狀態寫成測試看得到的那一半 |
| 改 `.factory/` 底下除了 `contract.json`、`checks.json` 以外的東西 | 共用的檔案走外迴圈；`factory.json`、`run-worker.sh` 決定工人怎麼被起，工人不改 | 廠主。在「要廠主回答」那張表列出來 |
| 改 `fac-*` | 共用層 | 外迴圈 |

依賴一塊做不到的東西的後面那幾塊，會在那裡卡住，而那時離寫下它已經隔了好幾輪。

### 5.4 推之前自檢

每一道寫完、跑 `push-spec.sh` 之前，對自己與前一道各看一次：

| 看什麼 | 撞到的話 |
|---|---|
| 同一題有沒有兩個答案。例如前半句說「不列」，後半句說「每一筆回 X」 | 選一個，或列進「要廠主回答」 |
| design 的每一個決定，在 tasks 裡有沒有一條**做得到**的完成狀態 | 補一條，或把那個決定移進「要廠主回答」 |
| 完成狀態有沒有對象。「每一筆」在沒有任何一筆時是什麼 | 寫明空的時候長什麼樣 |
| 有沒有一塊落進 5.3 那張表 | 照那張表改寫 |

矛盾在這裡被發現最便宜。到了實作站，它會在實作與審查之間來回兩輪。

## 6. 三道核准怎麼走

| 一道寫完 | 你做 | 然後 |
|---|---|---|
| requirements | `generated: true`，`phase` 推一格，跑 `push-spec.sh` | **停下來。等廠主設 `approved`** |
| design | 同上 | 同上 |
| tasks | 同上 | 同上 |

三道都 `approved` 之後：`phase` 改成 `implementing` 並跑 `push-spec.sh`，然後**一次開出全部子任務**。

一筆子任務一條指令，關係直接掛在 GitHub 上：

```
gh issue create --title "<標題>" --body-file .factory/tmp/<feature>-<塊>.md --parent <這一筆任務> --blocked-by <前面那幾塊> --label fac-ready
```

| | |
|---|---|
| `--parent` | 掛成這一筆的 sub-issue。控制台與派工讀得到，不用從內文猜 |
| `--blocked-by` | 它在等哪幾塊。**先開被等的那一塊**，才拿得到編號。沒有就省略 |
| `--label fac-ready` | 派工看 blocked-by 自己等，前面那一塊合併了才開工。所以全部一起貼 |
| 內文 | **直接寫成** `.factory/tmp/` 底下的一個檔案。一筆一個檔案。**不要寫腳本去產生內文或批次開任務** —— 執行腳本不在你的清單上，會被擋下來 |

內文照樣寫來源（「這是 #N 的第 K 塊」），但關係以 GitHub 的欄位為準。

**這一筆任務留在 `fac-needs-spec`，不要改成 `fac-ready`，也不要關。** 改成 `fac-ready` 的話派工會對整個功能起一個實作工人，跟子任務撞在一起。`phase` 是 `implementing` 的時候，派工只看子任務關了沒。

### 6.2 子任務都關了之後

派工看到 `implementing` 的任務底下的子任務全部關了，會再叫你一次。

1. 確認每一筆子任務都關了。`gh issue view <這一筆> --json subIssues` 看得到。
2. 把 `tasks.md` 裡還沒勾的列出來。有的話**停下來**，在任務上留言列出來 —— 那是漏了的一塊，不是做完了。
3. 都勾了：`phase` 改成 `done`，跑 `push-spec.sh`，然後關掉這一筆，留言列出每一筆子任務。

你不需要知道 PR 合併了沒。子任務關了就是合併並上線了 —— 那是上線站的事。

**前一道沒核准，不要產出下一道。** 設計建在沒核准的需求上，被退回的時候兩份一起重寫。

### 6.1 廠主怎麼退回

退回跟核准一樣是關卡上的動作。廠主做兩件事：

1. 在任務上留言，寫哪裡不對。
2. 把那一道的 `generated` 改回 `false`，`phase` 退回前一格。

派工看到 `spec.json` 變了，會再叫你一次。**重寫之前先讀廠主最新的那則留言，照它改。** 留言裡的原話照實引用進去，不要改寫。重寫完一樣跑 `push-spec.sh`。

退回 design 的時候，requirements 仍然是核准的，不要動它。

## 7. 硬規則

1. **一次只推進一道。**
2. **`approved` 只有廠主能設。** 你設了就是繞過關卡。
3. **驗收條件只用那三種句型。**
4. **「不包含」那一節每一條都要寫理由。**
5. **不要全部寫 Full Block。**
6. **不改 `SPEC.md` 的不變量。** 要改就另開一筆任務。
7. **不寫 code。** 連一行示範都不要寫進 `design.md` 之外的地方。
8. **寫完一道就跑 `push-spec.sh`。** 沒推上去的那一道，廠主在關卡上看不到。
9. **實作站做不到的事不排進子任務。** 見 5.3。
10. **拆完的這一筆留在 `fac-needs-spec`。** 不改 `fac-ready`。

## 8. 修正訊號

| 廠主改了什麼 | 意思 |
|---|---|
| 退回 requirements | 「要什麼」理解錯了。看是哪一類需求一直寫歪 |
| 退回 design，但 requirements 過了 | 深度判斷錯了。Full Block 標太多或太少 |
| 自己改掉驗收條件的句型 | 那條寫成了願望 |
| 補上「不包含」的條目 | 範圍界定一直漏同一種相鄰的東西 |
| `tasks.md` 的「可觀察完成狀態」被改寫 | 那一行寫得檢查不了 |

`fac-implement` 在 `tasks.md` 寫的 `_偏離原計畫_` 也是這一站的訊號。一直偏離同一個地方，表示設計漏了一塊。

<!-- fac:shared:end -->
