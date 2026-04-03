from database import create_tables
import models  # 這一行很重要，必須 import models 才能讓程式知道有哪些資料表要建

print("正在直接建立全新的資料庫與資料表...")
create_tables()
print("建立完成！您現在有一個全新、全空的 posts.db 了！")
