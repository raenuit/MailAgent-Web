"""运行独立的临时演示收件箱，退出时清理。不向用户库写入。"""
import asyncio
from datetime import UTC, datetime, timedelta
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from sqlalchemy.ext.asyncio import async_sessionmaker

from mailagent_desktop.email_accounts.models import EmailAccount
from mailagent_desktop.emails.attachments import cache_path
from mailagent_desktop.emails.models import Attachment, Email, EmailBody, EmailSyncState
from mailagent_desktop.storage.database import create_engine, upgrade_database

ROOT = Path(__file__).resolve().parents[1]
MESSAGES = [
    ("林晓", "周三下午的产品设计面试邀请",
     "你好！\n\n谢谢你投递产品设计师岗位。我们想邀请你参加第一轮线上面试，时间是本周三下午 14:00–14:45（北京时间）。\n\n请准备一个你主导的项目，用十分钟介绍设计思路和取舍。如果时间不合适，请回复两个方便的时段，我来协调。\n\n林晓\n招聘团队"),
    ("GitHub", "MailAgent · 收件箱页面合并请求",
     "收件箱页面的合并请求 #18 有一条新评论。\n\n小陈：切换邮箱以后，能否把页码重置为第一页？我在第二页切换到只有三封邮件的账户时，列表是空的。\n\n你收到了这封通知，因为你参与了这次讨论。"),
    ("陈予安", "项目例会改到本周四上午",
     "大家好，\n\n原定周三下午的项目例会改到周四上午 10:00，会议室还是三楼松林厅。\n\n这次只讨论两件事：收件箱的分页体验和离线阅读。请各位会前把待确认的问题写进共享文档。\n\n陈予安"),
    ("设计周刊", "本周精选｜如何让信息更易读",
     "本期我们做了一个小实验：让读者在十秒内找到一封指定的邮件。\n\n给发件人加粗、让时间右对齐，比给每一行加上彩色标签更有效。下次设计长列表时，可以先去掉一半装饰，再看看哪些信息真正需要强调。"),
    ("周宁", "回复：下个月的出行安排",
     "我看过车次了，下个月 8 号上午那班比较合适，到站后刚好可以一起吃午饭。\n\n你要是也觉得可以，我就按这个时间订民宿。返程我们周末再商量。\n\n周宁"),
    ("云图书馆", "你预约的《设计心理学》已到馆",
     "你预约的《设计心理学》已送达中心馆。\n\n请在收到通知后的三天内，凭读者证前往一楼自助取书区 B-12 领取。若暂时无法到馆，可在预约记录中取消。"),
    ("王明", "请查收新版产品原型",
     "新版原型已经放在项目空间的「收件箱 / 第二版」里。\n\n这次调整了分隔线的拖动范围，给空收件箱加了提示。请重点试一下小窗口下的阅读体验，明天下午前把意见发给我就好。\n\n王明"),
    ("技术社区", "本周六线下分享会报名成功",
     "报名成功！本周六的主题是「用 SQLite 构建离线应用」。\n\n签到时间：13:30–14:00\n分享地点：创意园 2 号楼报告厅\n\n有动手练习，建议带上电脑。"),
    ("方圆", "会议纪要与跟进事项",
     "今天的讨论有三项结论：\n\n1. 邮件列表只读基本信息。\n2. 点击邮件后再加载正文。\n3. 正文为空和未下载要分别提示。\n\n我负责整理验收场景，周五前发给大家。\n\n方圆"),
    ("南山书店", "十二月新书推荐",
     "十二月的书架留给了城市与自然。\n\n本月推荐《街角观察笔记》和《一条河的四季》。周日下午三点，我们会在店里举办读书会，欢迎带一本喜欢的书来交换。"),
    ("徐晴", "关于周末徒步的集合地点",
     "周六早上 8:30 在北门游客中心集合，认准门口的蓝色路牌。\n\n全程大约六公里，中途没有补给点，记得带水。如果前一晚下大雨，我们就在群里另约时间。\n\n徐晴"),
    ("开源小组", "开发者月报已发布",
     "本月社区合并了 12 个改动，其中 4 个来自首次参与的贡献者。\n\n下个月我们会集中整理入门文档和测试样例。欢迎回复这封邮件，告诉我们哪一步最容易卡住。"),
    ("刘嘉", "用户调研问卷初稿",
     "问卷初稿一共八道题，预计三分钟填完。\n\n我想把「你喜欢智能分类吗」换成「上一次找不到邮件时，你做了什么」。你觉得这样能否得到更具体的反馈？\n\n刘嘉"),
    ("城市剧院", "演出时间提醒",
     "你预约的周五晚场演出将于 19:30 开始，提前 40 分钟开放入场。\n\n请从剧院东门进入，提前准备电子票。演出期间请将手机调至静音。"),
    ("吴越", "下周培训日程确认",
     "下周二上午的培训安排已确定。\n\n09:30 开发环境准备\n10:00 邮件数据模型介绍\n11:00 本地接口练习\n\n地点是二楼培训室，请提前安装好 Python。\n\n吴越"),
    ("摄影社", "秋季采风作品集",
     "秋季采风作品集已整理完成，共收录 36 张照片。\n\n请在周日前核对作品标题和署名。若希望调整展示顺序，回复照片编号即可。"),
    ("张晨", "接口联调问题汇总",
     "联调还剩两个问题：\n\n一是无主题邮件需要显示占位文字，二是请求不存在的邮件时应返回 404。请确认这两项的处理方式，我会据此补充测试。\n\n张晨"),
    ("数据简报", "十一月趋势报告",
     "十一月共有 238 份问卷反馈。与上月相比，使用关键词查找邮件的比例从 42% 上升到了 48%。\n\n受访者最常提到的两个检索条件是发件人和收件日期。"),
    ("李华", "活动场地已确认",
     "周日下午的活动场地已经订好，地点是社区中心 201 室，可容纳 30 人。\n\n现场有投影仪和白板。我会提前半小时到场，麻烦你带一下转接线。\n\n李华"),
    ("学习中心", "课程回放已开放",
     "《数据库基础》第二讲回放已开放，本节介绍索引和查询计划。\n\n课后练习：用 EXPLAIN QUERY PLAN 比较创建索引前后的查询结果，并记录你的观察。"),
    ("MailAgent", "欢迎使用本地演示收件箱",
     "欢迎体验 MailAgent！\n\n这里有两个虚构邮箱和 21 封示例邮件。你可以切换账户、翻页，也可以拖动分隔线调整各栏宽度。\n\n这些邮件保存在临时演示库中，不会写入你的正式收件箱。"),
]


async def seed(path: Path):
    upgrade_database(path)
    engine = create_engine(path)
    now = datetime.now(UTC)
    try:
        async with async_sessionmaker(engine).begin() as session:
            for owner, name in enumerate(("work", "personal"), 1):
                session.add(EmailAccount(id=owner, provider="demo", email=f"{name}@example.org",
                                         account_key=name, auth_type="demo", credential_ciphertext=b"demo"))
            await session.flush()
            for owner in (1, 2):
                session.add(EmailSyncState(email_account_id=owner, uid_validity=1,
                                           last_uid=10 if owner == 2 else 11,
                                           oldest_uid=1, last_synced_at=now))
            for i, (sender, subject, body) in enumerate(MESSAGES):
                message = Email(email_account_id=i % 2 + 1, uid_validity=1,
                                  recipients=["personal@example.org" if i % 2 else "work@example.org"],
                                  uid=(len(MESSAGES) - i + 1) // 2, sender=sender, subject=subject,
                                  received_at=now - timedelta(minutes=5 + i * 48))
                session.add(message)
                await session.flush()
                session.add(EmailBody(email_id=message.id, body_text=body))
                message.parts_checked = 1
                samples = {0: ["面试安排.txt", "准备清单.txt"], 2: ["会议记录.txt"], 6: ["说明.txt"]}
                for number, name in enumerate(samples.get(i, []), 2):
                    data = (name + "\n\n" + body).encode("utf8")
                    file = Attachment(email_id=message.id, filename=name, part_id=str(number),
                                      content_type="text/plain", encoding="8bit", size_bytes=len(data),
                                      downloaded_at=now)
                    session.add(file)
                    await session.flush()
                    local = cache_path(path.parent, file, message.email_account_id)
                    local.parent.mkdir(parents=True, exist_ok=True)
                    local.write_bytes(data)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    directory = ROOT / "data"
    directory.mkdir(exist_ok=True)
    with TemporaryDirectory(prefix="demo-", dir=directory) as tmp:
        asyncio.run(seed(Path(tmp) / "mailagent.sqlite3"))
        try:
            sys.exit(subprocess.call(
                [sys.executable, str(ROOT / "start.py"), "--port", "8766", *sys.argv[1:]],
                env={**os.environ, "MAILAGENT_DATA_DIR": tmp},
            ))
        except KeyboardInterrupt:
            pass
