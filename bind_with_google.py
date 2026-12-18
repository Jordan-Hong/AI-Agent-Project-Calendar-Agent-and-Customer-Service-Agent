import asyncio
import os
import re
import glob
import webbrowser
from langchain_mcp_adapters.client import MultiServerMCPClient
from langchain_mcp_adapters.tools import load_mcp_tools
from dotenv import load_dotenv

load_dotenv()

# 憑證存放位置（workspace-mcp 的預設路徑）
CREDS_DIR = os.path.expanduser('~/.google_workspace_mcp/credentials')
# 這個檔案只是「待辦的授權狀態」，不是真正的憑證，判斷時要排除
STATE_FILE = 'oauth_states.json'

# 授權目標信箱：優先讀 .env，沒有才用預設值
TARGET_EMAIL = os.getenv('USER_GOOGLE_EMAIL') or 'jordan104026@gmail.com'


def _result_to_text(result) -> str:
    """把 MCP 工具的回傳值攤平成純文字，方便做字串判斷。

    langchain-mcp-adapters 可能回傳 str，也可能回傳
    [{'type': 'text', 'text': '...'}] 這種 list，所以兩種都要處理。
    """
    if isinstance(result, str):
        return result
    if isinstance(result, (list, tuple)):
        parts = []
        for item in result:
            if isinstance(item, dict):
                parts.append(str(item.get('text', item)))
            else:
                parts.append(str(item))
        return '\n'.join(parts)
    return str(result)


def _needs_auth(text: str) -> bool:
    """判斷這次回傳到底是「成功拿到資料」還是「其實需要授權」。

    關鍵修正：授權失敗不會丟出例外，而是以正常回傳值送回來，
    所以必須檢查內容，不能只靠 try/except。
    """
    return ('ACTION REQUIRED' in text) or ('Authorization URL' in text)


def _extract_auth_url(text: str):
    """從回傳內容裡抓出 Google 授權網址。"""
    match = re.search(r'https://accounts\.google\.com/o/oauth2/auth\?\S+', text)
    return match.group(0).rstrip('*') if match else None


def _credential_files():
    """列出真正的憑證檔（排除 oauth_states.json）。"""
    if not os.path.isdir(CREDS_DIR):
        return []
    return [
        p for p in glob.glob(os.path.join(CREDS_DIR, '*.json'))
        if os.path.basename(p) != STATE_FILE
    ]


async def _wait_for_credentials(timeout_seconds: int = 300) -> bool:
    """保持接收站開啟，輪詢憑證目錄直到授權完成或逾時。

    原版的問題是程式在這裡就結束了，導致 port 8000 的接收站被關掉，
    Google 回送授權碼時無處可送。這裡改成主動等待憑證出現。
    """
    before = set(_credential_files())
    for remaining in range(timeout_seconds, 0, -1):
        new_files = set(_credential_files()) - before
        if new_files:
            print(f"\n\n✅ 偵測到憑證已寫入：{os.path.basename(new_files.pop())}")
            return True
        print(
            f"🛡️ 接收站運作中 (port 8000)，等待授權完成... 剩餘 {remaining:3d} 秒",
            end='\r',
            flush=True,
        )
        await asyncio.sleep(1)
    print("\n\n⏰ 等待逾時，授權未完成。")
    return False


async def test_auth_full():
    config = {
        'workspace': {
            'command': 'uvx',
            'args': [
                'workspace-mcp',
                '--single-user',
                '--tool-tier', 'core',
                '--permissions', 'calendar:full', 'gmail:full'       # 已經於console.cloud.google設定好scope了，這邊直接給full權限就好
            ],
            'transport': 'stdio',
            'env': {
                'GOOGLE_OAUTH_CLIENT_ID': os.getenv('GOOGLE_OAUTH_CLIENT_ID', ''),
                'GOOGLE_OAUTH_CLIENT_SECRET': os.getenv('GOOGLE_OAUTH_CLIENT_SECRET', ''),
                'USER_GOOGLE_EMAIL': TARGET_EMAIL,
            }
        }
    }

    # 先確認金鑰有讀到，避免拿空字串去跟 Google 要授權
    missing = [
        k for k in ('GOOGLE_OAUTH_CLIENT_ID', 'GOOGLE_OAUTH_CLIENT_SECRET')
        if not os.getenv(k)
    ]
    if missing:
        print(f".env 缺少必要變數：{', '.join(missing)}")
        return

    client = MultiServerMCPClient(config)
    print('正在拉起 MCP Server（日曆 + Gmail）...')

    async with client.session('workspace') as session:
        tools = await load_mcp_tools(session)
        print(f"\n🛠️ 已載入 {len(tools)} 個工具：{[t.name for t in tools]}")

        calendar_tool = next(t for t in tools if t.name == 'list_calendars')
        request_args = {"user_google_email": TARGET_EMAIL}

        print(f"\n準備向 Google 請求真實資料！(帳號: {TARGET_EMAIL})")
        result = await calendar_tool.ainvoke(request_args)
        text = _result_to_text(result)

        # --- 關鍵修正：用內容判斷，而不是等例外 ---
        if not _needs_auth(text):
            print('\n【驗證成功】成功取得你的日曆資料！')
            print('回傳內容：', text[:300], '...')
            return

        print('\n【需要授權】尚未取得憑證，請完成下方授權流程：\n')
        auth_url = _extract_auth_url(text)

        if not auth_url:
            # 抓不到網址就把原文印出來，至少讓使用者看得到指示
            print(text)
            return

        print('👉 請在瀏覽器開啟以下網址完成授權：\n')
        print(auth_url)
        print()

        try:
            if webbrowser.open(auth_url):
                print('（已嘗試自動開啟瀏覽器）\n')
        except Exception:
            pass

        # 保持 session 開啟，接收站才活著，才收得到 Google 回送的授權碼
        if not await _wait_for_credentials(300):
            print('請重新執行本程式再試一次。')
            return

        # 憑證到手，立刻重試一次驗證是否真的可用
        print('\n🔄 憑證已取得，重新驗證中...')
        retry = _result_to_text(await calendar_tool.ainvoke(request_args))

        if _needs_auth(retry):
            print('憑證已寫入，但仍回報需要授權，請重新執行本程式。')
            print(retry[:300])
        else:
            print('\n【驗證成功】成功取得你的日曆資料！')
            print('回傳內容：', retry[:300], '...')


if __name__ == "__main__":
    asyncio.run(test_auth_full())






#try:
        #tools = await client.get_tools()
        #print(f'\n【大成功】完全體連線成功！共載入 {len(tools)} 個工具！')
        #print('可用工具清單：', [t.name for t in tools])

        # 測試工具
        # 1. 拿菜單
        #tools = await client.get_tools()
        
        # 2. 從菜單裡找到「查詢日曆 (list_calendars)」這個工具
        #calendar_tool = next(t for t in tools if t.name == 'list_calendars')
        
        # 3. 真實點餐 (執行工具)
        #print('\n🚨 準備向 Google 請求真實資料！')
        #print('👉 請注意你的螢幕，瀏覽器應該要彈出來了！')
        #request_args = {
         #   "user_google_email": "jordan104026@gmail.com"  # <--- 請在這裡填入你剛才設定的測試信箱
        #}
        # ainvoke 是 LangChain 非同步執行工具的方法
        #result = await calendar_tool.ainvoke(request_args) 
        
        #print('\n【🎉 驗證大成功】成功取得你的日曆資料！')
        #print('回傳內容擷取：', str(result)[:200], '...') # 只印前200字免得洗版

        
    #except Exception as e:
        #for i in range(120, 0, -1):
          #  print(f"接收站關閉倒數: {i} 秒... (若瀏覽器顯示授權成功即可關閉終端機)", end='\r')
           # await asyncio.sleep(1)
        #print("\n時間到，接收站已關閉。")
        #print(f'連線發生錯誤: {e}')*/
