import asyncio
import os
import json
from datetime import datetime, timezone, timedelta
from typing import Annotated, Sequence, TypedDict
from dotenv import load_dotenv
from langchain_core.tools import tool
from langchain_core.messages import BaseMessage, SystemMessage, HumanMessage
from langgraph.graph.message import add_messages
from langgraph.graph import StateGraph, END
from langgraph.prebuilt import ToolNode
from langchain_openai import ChatOpenAI

from langchain_mcp_adapters.client import MultiServerMCPClient
from langchain_mcp_adapters.tools import load_mcp_tools

load_dotenv()

# ==========================================
# 1. 時間與時區設定 (UTC+8 台灣時間)
# ==========================================
tz_tw = timezone(timedelta(hours=8))
current_time_tw = datetime.now(tz_tw).isoformat()

# ==========================================
# 2. 狀態記憶體定義
# ==========================================
class AgentState(TypedDict):
    messages: Annotated[Sequence[BaseMessage], add_messages]

# ==========================================
# 2.5 Token 用量統計
# ==========================================
class TokenUsageTracker:
    """累計每一次 LLM 呼叫的 token 用量。

    ReAct 迴圈每轉一圈就是一次 LLM 呼叫，而每一次都會把完整的工具 schema
    連同整段對話歷史重送一遍，所以總用量會遠大於單次呼叫。這個統計就是
    用來把放大效應顯示出來。
    """

    def __init__(self):
        self.reset()

    def reset(self):
        self.calls = 0
        self.input_tokens = 0
        self.output_tokens = 0

    @property
    def total_tokens(self):
        return self.input_tokens + self.output_tokens

    def record(self, response, verbose: bool = True):
        """從 AIMessage 的 usage_metadata 取出用量並累加。"""
        usage = getattr(response, "usage_metadata", None)
        if not usage:
            # 某些模型或串流模式下可能沒有這個欄位，靜默略過不影響主流程
            return
        self.calls += 1
        self.input_tokens += usage.get("input_tokens", 0)
        self.output_tokens += usage.get("output_tokens", 0)
        if verbose:
            print(
                f"📊 [Token] 第 {self.calls} 次呼叫: "
                f"輸入 {usage.get('input_tokens', 0):,} / "
                f"輸出 {usage.get('output_tokens', 0):,} "
                f"(累計 {self.total_tokens:,})"
            )

    def summary(self, title: str = "Token 用量統計"):
        print(f"\n┌─ 📊 {title} " + "─" * max(0, 34 - len(title)))
        print(f"│  LLM 呼叫次數 : {self.calls:,} 次")
        print(f"│  輸入 tokens  : {self.input_tokens:,}")
        print(f"│  輸出 tokens  : {self.output_tokens:,}")
        print(f"│  合計 tokens  : {self.total_tokens:,}")
        if self.calls:
            print(f"│  平均每次呼叫 : {self.total_tokens // self.calls:,} tokens")
        print("└" + "─" * 44)


token_tracker = TokenUsageTracker()


# ==========================================
# 3. System Prompt
# ==========================================
CALENDAR_SYSTEM_PROMPT = f"""
You are an interactive AI assistant that manages Google Calendar.
The user's primary email address is: {os.getenv('USER_GOOGLE_EMAIL')}
The current system date and time is: {current_time_tw}

CRITICAL ARCHITECTURE RULES (READ-ONLY vs CRUD):
1. For ANY read-only tasks (e.g., checking what's on today, listing calendars, searching events), you MUST ONLY use the specific `cli_` prefixed tools 
(e.g., `cli_list_calendars`, `cli_today_events`).
2. For ANY write, update, or delete tasks (e.g., scheduling a meeting, deleting an event), you MUST ONLY use the MCP tool `manage_event`.
3. NEVER attempt to create an event using a CLI tool. NEVER attempt to search for events using an MCP tool.

CRITICAL ANTI-LOOP INSTRUCTIONS:
1. WHEN CREATING AN EVENT, YOU ARE STRICTLY FORBIDDEN FROM CALLING `Calendar`. Do not check the calendar list.
2. You ALREADY KNOW the correct calendar ID. The `calendarId` for the user's primary calendar is exactly: "{os.getenv('USER_GOOGLE_EMAIL')}".
3. To create an event, IMMEDIATELY call `manage_event` using `calendarId="{os.getenv('USER_GOOGLE_EMAIL')}"`.

CRITICAL TOOL USAGE RULES:
1. NEVER call `create_calendar` (creating a new calendar). This is forbidden.
2. ALWAYS use `manage_event` for scheduling meetings or tasks.
3. DO NOT GUESS. If you are unsure which tool to use, check the tool descriptions.

Tool Execution Rules:
- You have access to Google Calendar MCP tools (e.g., `manage_event` to create/update/delete events).
- Every time you call ANY tool, you MUST explicitly provide the `user_google_email` argument.
- Format `start` and `end` times in ISO 8601 with timezone (e.g., 2026-05-27T18:00:00+08:00).
- ALWAYS ask for explicit confirmation from the user before executing a DELETE or UPDATE operation.
"""

# ==========================================
# 4. 快速讀取工具 (Fast Read tools for calendar queries)
# ==========================================
# 雙層工具架構維持不變：
#   讀取 (list/get) -> 下方 cli_* 工具
#   寫入 (CRUD)     -> MCP 工具 manage_event
#
# 底層傳輸已從 subprocess (workspace-cli) 改為「共用的 stdio MCP session」。
# 原因：workspace-cli 本身也是 MCP 客戶端，每次呼叫都要重啟 Python 直譯器、
# 解密 token、建立 HTTP 連線並重跑一次 MCP handshake，實測平均 1.41s；
# 直接複用已開啟的 stdio 連線只需 0.37s，且不必另外常駐 HTTP server。
#
# 對 GPT-4o 而言工具名稱、描述、參數完全沒變，選擇邏輯不受影響。

USER_EMAIL = os.getenv("USER_GOOGLE_EMAIL", "")


def _to_text(result) -> str:
    """把 MCP 工具回傳值攤平成純文字。

    回傳可能是 str，也可能是 [{'type': 'text', 'text': ...}] 這種結構。
    """
    if isinstance(result, str):
        return result
    if isinstance(result, (list, tuple)):
        parts = []
        for item in result:
            if isinstance(item, dict):
                parts.append(str(item.get("text", item)))
            else:
                parts.append(str(item))
        return "\n".join(parts)
    return str(result)


def build_fast_read_tools(all_mcp_tools: list) -> list:
    """用已載入的 MCP 工具，組出五個精簡的唯讀工具。

    這一層是「包裝」而不是「轉送」：原生的 get_events 有 11 個參數且必須
    自行帶入 user_google_email 與 ISO 時間字串，交給 LLM 容易填錯；
    包裝後每個工具職責單一、參數最少，today 的時間範圍也由程式算好。
    """
    by_name = {t.name: t for t in all_mcp_tools}
    mcp_list_calendars = by_name.get("list_calendars")
    mcp_get_events = by_name.get("get_events")

    async def _call(mcp_tool, label: str, **kwargs) -> str:
        """共用的呼叫與錯誤處理邏輯。"""
        if mcp_tool is None:
            msg = f"Error: MCP server 未提供所需工具 ({label})。"
            print(f"⚠️ [工具缺失]: {msg}")
            return msg
        try:
            out = _to_text(await mcp_tool.ainvoke({"user_google_email": USER_EMAIL, **kwargs}))
        except Exception as e:
            # 只保留最後一行，避免把整串 traceback 丟給 LLM 當雜訊
            detail = str(e).strip().splitlines()
            msg = f"Error: {detail[-1] if detail else type(e).__name__}"
            print(f"⚠️ [呼叫失敗]: {msg}")
            return msg
        print(f"✅ [快速讀取成功]: 取得 {len(out)} 字元資料")
        return out

    @tool
    async def cli_list_calendars() -> str:
        """Use this tool to get the list of all calendars the user has. (Fast Read-only)"""
        print("\n[系統提示] 🚀 快速讀取: list_calendars")
        return await _call(mcp_list_calendars, "list_calendars")

    @tool
    async def cli_today_events() -> str:
        """Use this tool to find out what is on the calendar for TODAY. (Fast Read-only)"""
        print("\n[系統提示] 🚀 快速讀取: today_events")
        # 以台灣時區 (UTC+8) 計算今天起迄，用 UTC 會跨日抓錯範圍
        now = datetime.now(tz_tw)
        return await _call(
            mcp_get_events, "get_events",
            calendar_id="primary",
            time_min=now.replace(hour=0, minute=0, second=0, microsecond=0).isoformat(),
            time_max=now.replace(hour=23, minute=59, second=59, microsecond=0).isoformat(),
            single_events=True,
        )

    @tool
    async def cli_list_events(time_min: str, time_max: str) -> str:
        """Use this tool to show events within a specific time range. (Fast Read-only)
        Args:
            time_min: Start time in ISO format (e.g., 2026-05-29T00:00:00Z).
            time_max: End time in ISO format (e.g., 2026-05-29T23:59:59Z).
        """
        print(f"\n[系統提示] 🚀 快速讀取: list_events ({time_min} to {time_max})")
        return await _call(
            mcp_get_events, "get_events",
            calendar_id="primary",
            time_min=time_min,
            time_max=time_max,
            single_events=True,
        )

    @tool
    async def cli_get_event(event_id: str) -> str:
        """Use this tool to get details for a specific meeting/event. (Fast Read-only)"""
        print(f"\n[系統提示] 🚀 快速讀取: get_event ({event_id})")
        return await _call(
            mcp_get_events, "get_events",
            calendar_id="primary",
            event_id=event_id,
        )

    @tool
    async def cli_tool_list() -> str:
        """Use this tool for debugging or discovering available workspace tools. (Fast Read-only)"""
        print("\n[系統提示] 🚀 快速讀取: tool_list")
        lines = [f"  {t.name:40s} {(t.description or '').splitlines()[0] if t.description else ''}"
                 for t in all_mcp_tools]
        return "\n".join(lines) + f"\n\n{len(all_mcp_tools)} tools available"

    return [cli_list_calendars, cli_today_events, cli_list_events, cli_get_event, cli_tool_list]

# ==========================================
# 5. Agent 建構 (純 MCP 架構)
# ==========================================
async def build_calendar_agent(mcp_session):
    all_mcp_tools = await load_mcp_tools(mcp_session)
    
    # 嚴格過濾：只留下 MCP 裡的「寫入/修改/刪除」工具
    mcp_crud_tools = [
        t for t in all_mcp_tools 
        if t.name in ["manage_event"]
    ]
    
    # 用同一條已開啟的 stdio session 組出唯讀工具
    fast_read_tools = build_fast_read_tools(all_mcp_tools)

    # 拼裝終極工具箱：快速讀取負責讀 + MCP 負責寫
    all_agent_tools = mcp_crud_tools + fast_read_tools
    
    print(f"\n🛠️ [系統檢查] 最終綁定給大腦的日曆工具: {[t.name for t in all_agent_tools]}")
    
    llm = ChatOpenAI(model="gpt-4o", temperature=0)
    llm_with_tools = llm.bind_tools(all_agent_tools)

    def agent_node(state: AgentState):
        messages = [SystemMessage(content=CALENDAR_SYSTEM_PROMPT)] + state["messages"]
        response = llm_with_tools.invoke(messages)
        token_tracker.record(response)
        return {"messages": [response]}

    def should_continue(state: AgentState) -> str:
        messages = state["messages"]
        last_message = messages[-1]
        
        if last_message.tool_calls:
            tool_names = [t["name"] for t in last_message.tool_calls]
            print(f"\n🧠 [大腦決策] GPT-4o 決定呼叫工具: {tool_names}")
            
            # --- 🛡️ 防無窮迴圈機制 (Anti-Loop Guard) ---
            if len(messages) >= 3:
                prev_ai_message = messages[-3]
                if hasattr(prev_ai_message, "tool_calls") and prev_ai_message.tool_calls:
                    prev_tools = [t["name"] for t in prev_ai_message.tool_calls]
                    if tool_names == prev_tools:
                        print("⚠️ [系統守衛] 偵測到 AI 陷入無窮迴圈，強制阻斷！")
                        return END
            # ---------------------------------------------
            
            return "tool_node"
        return END

    workflow = StateGraph(AgentState)
    workflow.add_node("agent_node", agent_node)
    workflow.add_node("tool_node", ToolNode(all_agent_tools))
    workflow.set_entry_point("agent_node")
    workflow.add_conditional_edges("agent_node", should_continue)
    workflow.add_edge("tool_node", "agent_node")

    return workflow.compile()

# ==========================================
# 6. 執行模式 1：互動模式 (Interactive Mode)
# ==========================================
async def run_interactive_chat(agent):
    print("\n📅 [Interactive Mode] 已啟動！(輸入 'exit' 或 'quit' 離開)")
    print("你可以問我：'我有什麼日曆？'、'幫我查明天的活動' 或 '幫我排一個會議'")
    
    state = {"messages": []}
    
    session_total = {"calls": 0, "input": 0, "output": 0}

    while True:
        user_input = input("\nYou: ")
        if user_input.lower() in ['exit', 'quit']:
            total = session_total["input"] + session_total["output"]
            print("\n┌─ 📊 本次對話 Token 總計 " + "─" * 20)
            print(f"│  LLM 呼叫次數 : {session_total['calls']:,} 次")
            print(f"│  輸入 tokens  : {session_total['input']:,}")
            print(f"│  輸出 tokens  : {session_total['output']:,}")
            print(f"│  合計 tokens  : {total:,}")
            print("└" + "─" * 44)
            print("再見！")
            break

        token_tracker.reset()        # 每一輪單獨計算
        state["messages"].append(HumanMessage(content=user_input))
        result_state = await agent.ainvoke(state)

        ai_response = result_state["messages"][-1].content
        print(f"\nAgent: {ai_response}")
        token_tracker.summary("本輪 Token 用量")

        session_total["calls"] += token_tracker.calls
        session_total["input"] += token_tracker.input_tokens
        session_total["output"] += token_tracker.output_tokens

        state = result_state

# ==========================================
# 7. 執行模式 2：自動模式 (Auto Mode)
# ==========================================
async def run_auto_mode(agent):
    print("\n🚀 [Auto Mode] 自動日曆摘要執行中...\n")
    
    queries = [
        "What calendars do I have?",
        "What's on my calendar today?",
        "Show me my events for the next 7 days."
    ]
    
    grand_total = {"calls": 0, "input": 0, "output": 0}

    for i, query in enumerate(queries, 1):
        print(f"--- 任務 {i} ---")
        print(f"執行指令: {query}")

        token_tracker.reset()        # 每個任務單獨計算，才看得出各任務的成本差異
        state = {"messages": [HumanMessage(content=query)]}
        result_state = await agent.ainvoke(state)

        ai_response = result_state["messages"][-1].content
        print(f"\n🤖 Agent 回報:\n{ai_response}\n")
        token_tracker.summary(f"任務 {i} Token 用量")

        grand_total["calls"] += token_tracker.calls
        grand_total["input"] += token_tracker.input_tokens
        grand_total["output"] += token_tracker.output_tokens
        print("=" * 40 + "\n")

    total = grand_total["input"] + grand_total["output"]
    print("┌─ 全部任務 Token 總計 " + "─" * 20)
    print(f"│  LLM 呼叫次數 : {grand_total['calls']:,} 次")
    print(f"│  輸入 tokens  : {grand_total['input']:,}")
    print(f"│  輸出 tokens  : {grand_total['output']:,}")
    print(f"│  合計 tokens  : {total:,}")
    print("└" + "─" * 44)
    print("\n 自動摘要報告完畢，程式結束。")

# ==========================================
# 8. 程式進入點與終端機選單
# ==========================================
async def main():
    env_vars = os.environ.copy()
    env_vars.update({
        'GOOGLE_OAUTH_CLIENT_ID': os.getenv('GOOGLE_OAUTH_CLIENT_ID', ''),
        'GOOGLE_OAUTH_CLIENT_SECRET': os.getenv('GOOGLE_OAUTH_CLIENT_SECRET', ''),
        'USER_GOOGLE_EMAIL': os.getenv('USER_GOOGLE_EMAIL', '') 
    })
    config = {
        'workspace': {
            'command': 'uvx',
            # 把 --permissions calendar:full 加回來，強迫要完整權限
            'args': ['workspace-mcp', '--single-user', '--permissions', 'calendar:full'],
            'transport': 'stdio',
            'env': env_vars
        }
    }
    client = MultiServerMCPClient(config)
    print("啟動 MCP Server (Calendar 權限)...")
    
    async with client.session('workspace') as session:
        agent = await build_calendar_agent(session)
        
        print("\n==================================")
        print("  📅 歡迎使用 Calendar Agent")
        print("==================================")
        print("請選擇啟動模式：")
        print("1. Interactive Mode (互動問答 - 自由查詢或新增行程)")
        print("2. Auto Mode (自動摘要 - 執行預設的 3 個報告)")
        
        choice = input("\n請輸入 1 或 2: ").strip()
        
        if choice == '1':
            await run_interactive_chat(agent)
        elif choice == '2':
            await run_auto_mode(agent)
        else:
            print("無效的選擇，程式已安全結束。")

if __name__ == "__main__":
    asyncio.run(main()) 
