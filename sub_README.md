# 工具傳輸層實驗筆記：subprocess vs MCP

> 本文記錄 `calendar_agent.py` 雙層工具架構的一次重構與量測。
> 結論先講：**subprocess 輸在速度，但贏在 token；最後的作法是「用 MCP 的連線跑 CLI 的介面」，兩邊的好處都拿到。**

---

## 1. 背景：為什麼會有兩層工具

`calendar_agent.py` 採用讀寫分離的雙層工具架構：

| 層 | 負責 | 原始設計 |
|---|---|---|
| 唯讀 (Fast Read) | 查日曆、查今日行程、查區間事件 | `cli_*` 工具，透過 subprocess 呼叫 CLI |
| 增刪改 (Full CRUD) | 建立、修改、刪除事件 | MCP 工具 `manage_event` |

當初選 subprocess 的理由很直覺：**MCP 要經過協定層層轉送，直接開一個行程去跑指令「理論上」應該更快。**

這個假設值得驗證，於是有了這次實驗。

---

## 2. 實驗一：速度

### 2.1 量測結果

同樣呼叫 `list_calendars`，各跑三次：

| 路徑 | 實測 | 平均 |
|---|---|---|
| subprocess (`workspace-cli`) | 1.22s / 1.78s / 1.22s | **1.41s** |
| MCP stdio 連線內 | 0.33s / 0.39s / 0.38s | **0.37s** |

**subprocess 慢了約 3.8 倍**，與原本的假設相反。

### 2.2 時間花在哪裡

把 subprocess 的開銷拆開：

```
workspace-cli --help（完全不連網，純啟動 + 載入套件）: 0.70s
python3 -c "pass"（對照組，純直譯器啟動）            : 0.008s
```

純直譯器只要 8 毫秒，所以那 0.7 秒幾乎全花在載入 fastmcp、google-api-client、
cryptography 這些重量級函式庫。加上後續的 OAuth token 解密、TCP 連線、
MCP handshake，一次呼叫就吃掉約 1.4 秒。

### 2.3 關鍵：連線的生命週期

理論落空的原因，在於**行程的生命週期**而不是協定本身。

MCP 的 stdio 模式下，`MultiServerMCPClient` 在程式啟動時 spawn 一次 server 子行程，
再用 `async with` 一直握著它。父子行程之間的 stdin/stdout 管線在整個 session
期間都不會關閉：

```python
async with client.session('workspace') as session:   # server 在這裡啟動一次
    ...                                               # 期間所有呼叫都複用這條連線
                                                      # 離開 with 區塊才關閉
```

每次呼叫工具，只是往一條**已經開著的管線**丟一個 JSON-RPC 訊息，沒有任何啟動成本。

subprocess 則相反，它是一次性的命令列程式，做完就 `exit`。
每次 `subprocess.run()` 都是全新的 OS 行程，前面那 1.4 秒的流程必須從頭跑一遍。

> 打個比方：MCP 像是通話中電話一直沒掛，要講話直接講；
> subprocess 則是每講一句就掛斷，下次要講再重新撥號、等接通、重新自我介紹。

### 2.3.1 為什麼 CLI 不能直連 Google API

還有一個反直覺的發現：`workspace-cli` **本身就是一個 MCP 客戶端**，不是 Google API 客戶端。

它的 import 只有 `fastmcp.Client` 與 `fastmcp.client.auth.OAuth`；整支 `core/cli.py` 裡，
`googleapiclient` / `google.oauth2` / `build()` **一次都沒有出現**。
真正打 Google API 的幾千行邏輯全在 server 那一側：

| 檔案 | 行數 | 內容 |
|---|---|---|
| `gcalendar/calendar_tools.py` | 2,260 | `list_calendars` / `get_events` 的實作 |
| `gcalendar/calendar_helpers.py` | 1,349 | 含 `from googleapiclient.errors import HttpError` |
| `core/cli.py` | **161** | 只是個傳聲筒 |

所以「CLI 直連 Google API」不是選項，是它根本沒有那個能力 ——
scope 管理、建 service、分頁、輸出格式化，一行都不在它身上。

而連線方式它也只有一種：`--url`（預設 `http://localhost:8000/mcp`）。
原始碼中搜不到 `stdio` / `spawn` / `Popen`，代表它**無法自行啟動 server 子行程**，
只能連一個已經在跑的 URL —— 這就是為什麼那條路徑必須額外常駐一個 HTTP server。

### 2.3.2 三條路徑攤開來看

```
subprocess 路徑（3 跳，每次呼叫整條重建）

  Agent ──► [新 OS 行程] workspace-cli ──HTTP──► MCP server ──► Google API
                         └ 0.70s 啟動           └ TCP + handshake
                         呼叫結束即 exit，下次從頭再跑一遍 ⟳


stdio 路徑（2 跳，連線常駐）             ← 目前採用

  Agent ──JSON-RPC over pipe──► MCP server（常駐子行程） ──► Google API
         └ 管線在整個 session 期間都開著，單次呼叫只是丟一個訊息（0.37s）


假想的「自己直連」路徑（2 跳，但仍每次重建）

  Agent ──► [新 OS 行程] 自寫 script ──► Google API
                         └ 一樣得載入 googleapiclient，0.7s 啟動費照付
```

繞 CLI 不但沒有比較近，反而**多一跳**，而且那一跳每次都要重新建立。

至於第三條：技術上可行，但要把 server 那幾千行邏輯重寫一遍，
而且省掉 HTTP 那一跳大概只能回收 0.1~0.2 秒，啟動的 0.7 秒依舊要付，
仍然輸給連線常駐的 stdio。

> **真正的分水嶺不是用什麼協定，而是「連線能不能重複使用」。**
> 只要每次呼叫都重開一個行程，不管它連的是 MCP 還是 Google 本尊，都得從頭付一次啟動費。

### 2.3.3 寫入路徑：`manage_event` 與授權節點

寫入（建立 / 修改 / 刪除事件）一律走原生 MCP 工具 `manage_event`。
它在 server 端的裝飾器是這兩層（外層先接到錯誤，內層先處理授權）：

```python
@handle_http_errors("manage_event", service_type="calendar")   # 外層
@require_google_service("calendar", "calendar_events")         # 內層
async def manage_event(...):
```

授權節點分成兩段：**一次性的取得憑證**，與**每次呼叫都會經過的憑證檢查**。

#### A. 一次性授權（`bind_with_google.py`，整個專案只跑一次）

```
  bind_with_google.py
        │
        │ ① 開 stdio session，隨便呼叫一個工具試水溫
        ▼
  MCP server
        │ ② 讀 ~/.google_workspace_mcp/credentials/<email>.json → 不存在
        │
        ├─③ 啟動 Minimal OAuth server（localhost:8000/oauth2callback）
        │
        └─④ 回傳「ACTION REQUIRED + Authorization URL」
               ⚠ 這是**正常回傳值**，不是 exception ← 當初 bind 失敗的根因
        │
        │ ⑤ 使用者在瀏覽器登入、同意 12 項 scope
        ▼
  accounts.google.com
        │ ⑥ 302 轉回 redirect_uri=http://localhost:8000/oauth2callback
        ▼
  Minimal OAuth server（還活著才接得到 ← 所以要等，不能提早 exit）
        │ ⑦ 拿 code 去 oauth2.googleapis.com/token 換 access + refresh token
        ▼
  ~/.google_workspace_mcp/credentials/<email>.json   （chmod 600）
```

這條路徑**只在第一次、或 scope 不足時**才會出現。
原本 `bind_with_google.py` 會失敗，是因為第 ④ 步用 `try/except` 去接一個根本不會丟出的例外，
於是程式在第 ⑤ 步之前就結束，連帶把第 ⑥ 步的接收站一起關掉。

#### B. 每次寫入（執行期，連線與憑證都已經在了）

```
  GPT-4o 決定呼叫 manage_event
        │
        │ ① JSON-RPC over pipe（stdio，常駐，無啟動成本）
        ▼
  MCP server ─ @require_google_service("calendar", "calendar_events")
        │
        ├─② get_credentials() 讀憑證檔
        │      ├ credentials.valid ─────────────── 是 ──┐
        │      └ 否，但有 refresh_token                  │
        │           └─③ credentials.refresh(Request())  │
        │                  → oauth2.googleapis.com/token │
        │                  → 回寫憑證檔（換發的 refresh  │
        │                     token 也一併保存）         │
        │                                                │
        ├─④ has_required_scopes()？ ◄──────────────────┘
        │      └ 不足 → 回傳 ACTION REQUIRED（回到流程 A）
        │
        ├─⑤ build_google_service("calendar", "v3", credentials)
        │      └ httplib2 連線池（_idle_http，閒置 60 秒內的 TLS 連線可重用）
        │
        │ ⑥ events().insert() / patch() / delete()
        ▼
  www.googleapis.com/calendar/v3
        │
        │ ⑦ 結果（或 HttpError）
        ▼
  @handle_http_errors ──► ToolMessage ──► 回到 GPT-4o 繼續 ReAct
```

幾個值得注意的點：

- **②③④ 是授權在執行期唯一的痕跡。** 憑證有效時這三步幾乎零成本（讀一個本地檔案）；
  access token 過期才會多一次 ③ 的 token 交換，大約百毫秒等級，而且會順手把
  Google 換發的新 refresh token 寫回檔案，所以重開程式不必重新授權。
- **⑤ 的連線池是 server 端的「第二層連線重用」。** 第一層是 Agent ↔ server 的 stdio 管線，
  第二層是 server ↔ Google 的 TLS 連線。兩層都常駐，寫入才會快。
- **讀寫共用同一條管線、同一份憑證。** `cli_*` 唯讀工具與 `manage_event` 的差別只在
  ①～⑤ 之間那層包裝，⑤ 之後完全一樣。
- 若改走 subprocess，②～⑦ 這整段**仍然發生在 server 端**，CLI 只是在 ① 的位置
  多塞一個「新行程 + HTTP」而已 —— 這也是它多一跳卻不可能更快的原因。

### 2.4 作法：讓 CLI 介面跑在 MCP 的連線上

既然慢的是行程啟動而不是工具介面，那就**把兩者拆開**：
保留 `cli_*` 這層工具介面，底層改用已經開啟的 stdio session。

```python
def build_fast_read_tools(all_mcp_tools: list) -> list:
    """用已載入的 MCP 工具，組出五個精簡的唯讀工具。"""
```

工具名稱、docstring、參數簽名完全不變，所以 system prompt 不用改，
GPT-4o 的選擇邏輯也不受影響。改完的實測：

| 工具 | 改之前 (subprocess) | 改之後 (stdio) |
|---|---|---|
| `cli_list_calendars` | 1.41s | 0.35s |
| `cli_today_events` | 1.15s | 0.27s |
| `cli_list_events` | 1.15s | 0.65s |
| `cli_tool_list` | 0.86s | **0.00s** |

`cli_tool_list` 歸零，是因為它現在只讀取記憶體中已載入的工具清單，連網路都不必碰。

附帶的好處：**不再需要常駐 HTTP server**，`workspace-cli` 也不再是必要相依。

---

## 3. 完整流程：一次查詢從頭到尾

前面兩節分別講了傳輸層與介面層，但它們實際上是在同一條流程的**不同位置**生效。
這一節把使用者輸入「我今天有什麼行程？」到真的打到 `www.googleapis.com` 的全程攤開，
並標出 LLM 讀取工具 schema 的確切時機。

> 先講結論：**工具 schema 不是在 `bind_tools()` 時送出的，而是在每一次
> `llm_with_tools.invoke()` 隨 HTTP request body 一起送出 —— 也就是 ReAct 的每一輪都重送一次。**
> `bind_tools()` 不碰網路，它只負責「裝訂」。

### T0 啟動（整個 session 只發生一次）

```
第 394 行   async with client.session('workspace') as session:
              └ spawn: uvx workspace-mcp --single-user --permissions calendar:full
              └ stdio 管線打開，MCP handshake 完成            ⏱ 1.36s

第 239 行   all_mcp_tools = await load_mcp_tools(session)
              └ 取得 7 個「已接上管線」的工具物件

第 247 行   fast_read_tools = build_fast_read_tools(all_mcp_tools)
              └ 閉包生成，捕獲 mcp_get_events / mcp_list_calendars 的參照

第 251 行   all_agent_tools = [manage_event] + 5 個 cli_*

第 256 行   llm_with_tools = llm.bind_tools(all_agent_tools)
              └ schema 裝訂完成，但一個字都還沒送給 OpenAI
                 這一行不發出任何網路請求
```

### T1 使用者輸入

```
You: 我今天有什麼行程？

第 317 行   token_tracker.reset()
第 318 行   state["messages"].append(HumanMessage(...))
第 319 行   await agent.ainvoke(state)        ← 圖開始跑，進入 agent_node
```

### T2 第 1 次送出 schema ← 關鍵時機

```python
# 第 258-260 行
messages = [SystemMessage(content=CALENDAR_SYSTEM_PROMPT)] + state["messages"]
response = llm_with_tools.invoke(messages)      # ← 就是這裡
```

`.invoke()` 這一刻，LangChain 把綁定的 schema 序列化進 request body，POST 到 `api.openai.com`：

```json
{
  "model": "gpt-4o",
  "messages": [
    { "role": "system", "content": "...CALENDAR_SYSTEM_PROMPT..." },
    { "role": "user",   "content": "我今天有什麼行程？" }
  ],
  "tools": [
    { "function": { "name": "manage_event",       "parameters": {...} } },
    { "function": { "name": "cli_list_calendars", "parameters": {}     } },
    { "function": { "name": "cli_today_events",   "parameters": {}     } },
    { "function": { "name": "cli_list_events",    "parameters": {...}  } },
    { "function": { "name": "cli_get_event",      "parameters": {...}  } },
    { "function": { "name": "cli_tool_list",      "parameters": {}     } }
  ]
}
```

`"tools"` 這個陣列就是模型的全部視野。
**原生的 `get_events` / `list_calendars` 不在裡面** —— 它們只存在於 Python 的
`all_mcp_tools` 變數中，模型從頭到尾不知道它們存在，自然也選不到。

### T3 模型決定

```
response.tool_calls = [{"name": "cli_today_events", "args": {}}]
第 261 行   token_tracker.record(response)
```

輸出只有工具名加一個空參數物件。「今天是幾號」「時區」「要不要展開重複事件」
模型完全不必處理，所以輸出 token 極少。

### T4 路由

`should_continue`（第 264-282 行）看到 `tool_calls`，檢查防迴圈守衛
（上上一輪不是同一個工具），放行 → `return "tool_node"`。

### T5 執行：跨過 token 邊界，進入 Python

```
ToolNode 查表找到 cli_today_events，await 它

第 192 行   now = datetime.now(tz_tw)                      ← 程式自己算今天
第 194-196  time_min = "2026-12-18T00:00:00+08:00"
            time_max = "2026-12-18T23:59:59+08:00"
            single_events = True

第 169 行   await mcp_tool.ainvoke({
                "user_google_email": USER_EMAIL,           ← 程式自己帶
                "calendar_id": "primary",
                "time_min": ..., "time_max": ...,
                "single_events": True,
            })
            └ 閉包捕獲的 mcp_get_events，往 T0 開好的管線丟一個 JSON-RPC 訊息
```

**這五個參數模型沒看過、也沒寫過，所以它們不計入任何 token。**
這是整個包裝層真正省下 token 的那一步。

### T6 Server 端 → 真實 API

訊息沿管線抵達 `workspace-mcp` 子行程，觸發
`@require_google_service("calendar", "calendar_events")`：

```
① get_credentials() → 讀 ~/.google_workspace_mcp/credentials/<email>.json
② credentials.valid？
       是 → 直接通過
       否 → credentials.refresh(Request())
             → POST oauth2.googleapis.com/token
             → 取得新 access token，並回寫憑證檔
③ has_required_scopes()？ → 通過
④ build_google_service("calendar", "v3", credentials)
       └ httplib2 連線池（閒置 60 秒內的 TLS 連線直接重用）
⑤ service.events().list(calendarId="primary", timeMin=..., timeMax=...)
       → GET www.googleapis.com/calendar/v3/calendars/primary/events   ★ 真實 API
```

### T7 回程

```
Google 回 JSON
  → server 格式化成人類可讀文字
  → 沿管線回傳
  → _to_text() 攤平（第 169 行）
  → 若失敗，只留 traceback 最後一行（第 173 行）
  → ToolNode 包成 ToolMessage 塞進 state["messages"]
  → 第 290 行 add_edge("tool_node", "agent_node") 交回控制權
```

### T8 第 2 次送出 schema —— 整本重送

回到 `agent_node`，第 260 行的 `.invoke()` 再執行一次。這次的 request body：

```json
{
  "messages": [
    { "role": "system",    "content": "...CALENDAR_SYSTEM_PROMPT..." },   ← 重送
    { "role": "user",      "content": "我今天有什麼行程？" },              ← 重送
    { "role": "assistant", "tool_calls": [cli_today_events] },            ← 新增
    { "role": "tool",      "content": "15:00 團隊會議\n19:00 ..." }        ← 新增
  ],
  "tools": [ ...與 T2 完全相同的 6 個工具... ]                             ← 整本重送
}
```

模型沒有記憶，第二輪對它而言是全新的一次閱讀。
這次它判斷資料已足夠，不再呼叫工具 → `should_continue` 回傳 `END`，迴圈結束。

### T9 輸出

```
第 321 行   ai_response = result_state["messages"][-1].content
第 323 行   token_tracker.summary("本輪 Token 用量")
```

### 這一輪的統計

| 項目 | 次數 |
|---|---|
| LLM 呼叫 | **2 次**（T2 決定用工具、T8 整理答案） |
| schema 送出 | **2 次** ← 與 LLM 呼叫次數永遠相等 |
| Google API 呼叫 | 1 次 |
| 管線建立 | **0 次**（複用 T0 開好的） |
| 行程啟動 | **0 次** |

同類查詢的實測是 **2 次呼叫、輸入 3,835 / 輸出 96 tokens**，輸入佔 97.6% ——
因為那兩次各把 schema 與對話歷史完整讀了一遍。

> **「LLM 什麼時候讀 schema」＝「`invoke()` 被呼叫幾次」＝「ReAct 轉幾圈」。**

### 兩層優化各自作用在哪一格

舊版 subprocess 與現行版本的差別，**只在 T5 那一格**：
它不是 `await ainvoke`，而是 `subprocess.run()` 開一個新 OS 行程、
載入 0.7 秒的套件、再走 HTTP 連到另一個常駐 server。
T2 與 T8 的 schema 成本兩版完全相同。

| 優化 | 作用位置 | 省下什麼 |
|---|---|---|
| 換傳輸層（subprocess → stdio） | **T5** | 時間（1.41s → 0.37s） |
| 換介面層（原生 → `cli_*` 包裝） | **T2 / T3 / T8** | token（schema、參數、回傳值） |

這也是為什麼兩件事必須分開談：**一個省時間，一個省 token，作用在流程的不同位置。**

---

## 4. 實驗二：Token

速度問題解決後，第二個問題是：這層包裝除了好寫，還有別的價值嗎？

### 4.1 工具 schema 的大小

用 `tiktoken` 計算綁給 GPT-4o 的工具 schema：

| | tokens |
|---|---|
| 5 個包裝後的 `cli_*` 工具 | **376** |
| 2 個原生 MCP 讀取工具 | **970** |
| └ `list_calendars` | 143 |
| └ `get_events` | 827 |

`get_events` 一個就要 827 tokens，因為它有 11 個參數
（`user_google_email`、`calendar_id`、`event_id`、`time_min`、`time_max`、
`max_results`、`query`、`detailed`、`include_attachments`、`single_events`、`page_token`）。

包裝後每個工具職責單一、參數最少，**每次 LLM 呼叫省下 594 tokens**。

> **關於這組數字的性質**：以上是用 `tiktoken` 對 `convert_to_openai_tool()`
> 輸出的 JSON 做的**靜態估算**。OpenAI 實際計費時對工具 schema 另有內部表示法，
> 靜態估算通常偏高，不會剛好等於帳單數字。
> 拿來做版本間的相對比較（376 vs 970）是有效的；要談絕對值，
> 應以 `AIMessage.usage_metadata` 回報的數字為準 —— 那也是 `TokenUsageTracker` 在抓的東西。

### 4.2 公平對照：完整對話

只比 schema 不夠公平，因為原生工具需要更多 prompt 說明。
因此另外寫了一份**與包裝版一對一對應**的原生工具 system prompt
（同樣的架構規則、防迴圈規則、確認規則，只替換工具名稱並補上程式原本代勞的部分），
兩版跑相同的兩個問題：

| | 包裝版 (`cli_*`) | 原生版 (MCP) | 差異 |
|---|---|---|---|
| system prompt | 444 tokens | 546 tokens | +102 |
| LLM 呼叫次數 | 4 次 | 4 次 | 持平 |
| 輸入 tokens | 7,568 | 10,228 | +2,660 |
| 輸出 tokens | 137 | 218 | +81 |
| **合計** | **7,705** | **10,446** | **+2,741 (+35.6%)** |

兩版答案一致、迴圈輪數相同，差距純粹來自 token 效率。

值得注意的是**原生版的 system prompt 反而更大** —— 因為得額外教 LLM
自己算今天的 ISO 時間範圍、記得帶 `user_google_email`、記得設 `single_events=true`。
這些在包裝版裡都是程式做掉的。

所以包裝層省下的不只是 schema，而是 **schema + prompt 說明 + 輸出時填參數的字數**。

### 4.3 Tool message 與 traceback

包裝層還有一個容易被忽略的 token 來源：**工具的回傳值**。

工具回傳會以 `ToolMessage` 形式進入對話歷史，而**一旦進入歷史，後面每一輪都會重送一次**。

CLI 失敗時會吐出完整的 Python traceback，只有最後一行是有用的。
把它擷取出來的效果：

| | tokens |
|---|---|
| 未擷取（完整 traceback） | 465 |
| 擷取後（只留最後一行） | **71** |
| 單次省下 | 394 |
| 若錯誤後還要跑 4 輪 | **約 1,970** |

擷取後丟給 LLM 的訊息反而更清楚：

```
Error: ToolError: API error in get_events: <HttpError 404 ... returned "Not Found">
```

這正是 CLI 這層的價值所在：**因為是我們自己寫的包裝，所以回傳什麼、回傳多少，完全可控。**
原生 MCP 工具回傳什麼就是什麼，沒有這個調整空間。

### 4.4 Token 從哪裡來

實測中一個明顯的現象：**輸入佔 98%、輸出只佔 2%**（7,568 vs 137）。

原因是 ReAct 迴圈每轉一圈，都要把完整工具 schema 加上整段對話歷史重送一次：

| 項目 | 由什麼決定 | 重送頻率 |
|---|---|---|
| 工具 schema (376) | 工具名稱 + docstring + 參數定義 | 每輪 |
| System prompt (444) | 自己寫的規則 | 每輪 |
| 工具回傳值 | 實際資料量、traceback 是否擷取 | 產生後每輪 |
| 對話歷史 | 累積的所有訊息 | 全部 |

所以要壓成本，該下手的是「每輪重送的東西」，不是模型的回答。

### 4.5 docstring 的成本

既然 docstring 每輪都重送，它的大小就值得關注：

| 工具 | 總計 | 名稱 | docstring | 參數 |
|---|---|---|---|---|
| `cli_list_calendars` | 56 | 5 | 19 | 10 |
| `cli_today_events` | 54 | 3 | 19 | 10 |
| `cli_list_events` | **146** | 3 | **76** | 41 |
| `cli_get_event` | 69 | 3 | 17 | 27 |
| `cli_tool_list` | 51 | 3 | 16 | 10 |

`cli_list_events` 佔了將近四成，因為 docstring 裡有 `Args:` 區塊和 ISO 格式範例。

這是**取捨而非浪費** —— 那段說明正是讓 GPT-4o 填對時間格式的原因。
砍掉會省 token，但可能換來參數填錯、多跑一輪重試，反而更貴。

---

## 5. 結論

1. **subprocess 理論上該更快，實測卻慢 3.8 倍。**
   原因不在協定，而在行程生命週期 —— MCP 的連線在 session 結束前一直活著，
   subprocess 每次呼叫都得重開一個獨立 OS 行程，光啟動就 0.7 秒。

2. **最後的作法是用 MCP 的連線快取，讓 CLI 介面的速度追上 MCP。**
   `cli_*` 工具的外觀完全不變，底層改用已開啟的 stdio session，
   0.37s 取代 1.41s，還省掉常駐 HTTP server 的維運負擔。

3. **CLI 這層並非沒有好處。**
   在花時間理解工具的行為之後，我們能精準控制 tool message 的內容與
   traceback 的長度，把工具 schema 從 970 壓到 376 tokens、
   把錯誤訊息從 465 壓到 71 tokens。
   在多輪 ReAct 之下（每輪都重送），這些節省會被放大 ——
   實測完整對話比原生 MCP **少用 35.6% 的 token**。

> 一句話總結：**速度交給 MCP 的持久連線，token 交給 CLI 層的精準包裝。**

---

## 附錄：量測方法

- **延遲**：`time.perf_counter()` 包住工具呼叫，各跑 3~4 次取平均。
- **Schema token**：`tiktoken.encoding_for_model("gpt-4o")` 對
  `convert_to_openai_tool()` 輸出的 JSON 計算。
- **執行時 token**：`AIMessage.usage_metadata`，由 `calendar_agent.py` 的
  `TokenUsageTracker` 在 `agent_node` 累加，Interactive / Auto 兩種模式都會輸出統計。
