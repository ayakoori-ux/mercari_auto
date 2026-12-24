import os
from dotenv import load_dotenv
import gspread

load_dotenv()
gc = gspread.service_account(filename="credentials.json")
sh = gc.open_by_key(os.getenv("SPREADSHEET_ID"))
print("読んでいるシート:", sh.title)
print("URL:", sh.url)

ws = sh.sheet1
for row in ws.get_all_records():
    if str(row.get("管理ID")) != "test01":
        continue
    print("ステータス:", repr(row.get("ステータス")))
    print("出品価格:", repr(row.get("出品価格")))
    found = False
    for col, value in row.items():
        text = str(value)
        if "要入力" in text:
            found = True
            print(f"\n【要入力】がある列: {col}")
            for line in text.splitlines():
                if "要入力" in line:
                    print("   ", line)
    if not found:
        print("\n【要入力】はどの列にもありません")
