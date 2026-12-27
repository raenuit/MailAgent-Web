"""可重复打开的模拟邮箱体验库，路径由启动器固定，与正式库隔离。"""
from collections import Counter
from contextlib import closing
from datetime import timedelta
import asyncio
from pathlib import Path
import sqlite3

from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import async_sessionmaker

from mailagent_desktop.assistant.history import HistoryScope, create_conversation, save_turn
from mailagent_desktop.assistant.models import AIGrant, ModelSettings
from mailagent_desktop.assistant.tools import MailSource
from mailagent_desktop.email_accounts.models import EmailAccount
from mailagent_desktop.emails.attachments import cache_path
from mailagent_desktop.emails.models import Attachment, Email, EmailBody, EmailSyncState
from mailagent_desktop.llm.practice import ENDPOINT
from mailagent_desktop.storage.database import create_engine, upgrade_database, utc_now
from mailagent_desktop.web.app import create_app

from .seed_demo import MESSAGES

BOXES = {1: "career@example.test", 2: "home@example.test", 3: "campus@example.test"}


def examples(now):
    def day(offset):
        return (now + timedelta(days=offset)).strftime("%m月%d日")

    yield from [
        (1, "青山科技 · 招聘组", "后端开发工程师面试邀请", f"面试时间为{day(2)}上午 10:00，青山大厦 301。请带一份简历，提前十分钟到场。", "到访说明.txt"),
        (2, "云杉驿站", "快递已入库", "取件点在桂花路 12 号，开放时间 08:00–21:00。请在三天内领取图书包裹。", ""),
        (3, "研究生院", "毕业论文答辩通知", f"{day(5)} 14:30 在信息楼 405 答辩，请于前一天提交演示文稿及论文终稿。", "答辩流程.txt"),
        (1, "白云软件 · 校园招聘", "测试工程师面试邀请", f"线上面试定于{day(3)} 14:00，请准备一个自动化测试案例，会议室为线上松林厅。", "面试准备清单.txt"),
        (2, "星桥银行", "信用卡账单与还款提醒", f"本期账单 836.20 元，最晚还款日为{day(8)}。本信为虚构练习样本。", "账单明细.txt"),
        (1, "求职周刊", "推广｜面试技巧公开课", "校招季课程限时优惠，报名可获取简历模板。此邮件为广告，并非面试邀请。", ""),
        (3, "校图书馆", "图书馆借阅到期提醒", f"《数据库系统概论》需在{day(4)}前归还，可在一楼服务台续借。", ""),
        (2, "青旅票务", "火车行程确认", f"{day(6)} 09:28 从云城南站出发，11:05 到达林海站，二等座 06 车 08A。", "出行清单.txt"),
        (1, "远帆研究院", "算法实习生笔试通知", f"线上笔试时间为{day(1)} 19:00–20:30，题型包括 SQL、Python 和算法。", ""),
        (2, "生活缴费", "家庭宽带账单", f"本月应付 79 元，请在{day(9)}前缴费。", ""),
        (3, "教务处", "春季课程选课通知", "请核对学分，选课开放时间为下周一 09:00 至周三 18:00。", "课程安排.txt"),
        (1, "远山数据", "Python 工程师面试邀请", f"面试安排在{day(4)}下午 15:30，地点为科创园 2 号楼 501。请准备数据库项目介绍。", ""),
        (2, "星光文具", "电子发票已开具", "订单为办公文具，含税总额 156.80 元，可作报销练习。", "发票信息.txt"),
        (1, "财务组", "差旅报销待补材料", "请补交返程车票和住宿发票。已提交的 328 元交通费用审核通过。", ""),
        (3, "就业中心", "招聘宣讲会通知", "本周五在大学生活动中心举办春招宣讲会，请自愿报名。", ""),
    ]
    for i, (sender, subject, body) in enumerate(MESSAGES[1:-1]):
        yield (i % 3 + 1, sender, subject, body, "")
    for i in range(1, 13):
        yield (1, "工程团队", f"项目周报 · 第 {i} 期", f"已完成 {i+2} 个需求，下次会议讨论第 {i} 期回归结果。", "")
        yield (2, "林间书店", f"图书快递签收通知 · 订单 {100+i}", f"包裹已由前台签收，共 {i%3+1} 本书。请核对外包装。", "")
        yield (3, "计算机学院", f"数据库课程 · 第 {i} 次作业", f"请完成教材第 {i} 章练习，附上实验记录和 SQL 查询结果。", "")


async def seed(path: Path, *, endpoint=ENDPOINT, model="offline"):
    if path.exists():
        # 已存在的文件必须是本脚本创建的练习库，拒绝改写其他数据库。
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            boxes = db.execute("SELECT id,email FROM email_accounts WHERE provider='practice'").fetchall()
            if (dict(boxes) != BOXES or db.execute("SELECT count(*) FROM email_accounts").fetchone()[0] != 3
                    or db.execute("SELECT base_url FROM model_settings").fetchall() != [(endpoint,)]):
                raise RuntimeError("目录中已有其他数据库，已停止启动")
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    upgrade_database(path)
    engine = create_engine(path)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    now = utc_now()
    messages = list(examples(now))
    counts = Counter(row[0] for row in messages)
    try:
        async with sessions.begin() as db:
            db.add(ModelSettings(id=1, model=model, base_url=endpoint, revision="practice", key_ciphertext=b""))
            for owner, address in BOXES.items():
                db.add(EmailAccount(id=owner, provider="practice", email=address, account_key=address,
                                    auth_type="offline", credential_ciphertext=b"offline"))
            await db.flush()
            for owner in BOXES:
                db.add(AIGrant(account_id=owner, settings_id=1))
                db.add(EmailSyncState(email_account_id=owner, uid_validity=1, last_uid=counts[owner],
                                      oldest_uid=1, last_synced_at=now, initial_sync_completed=True))
            for i, (owner, sender, subject, body, filename) in enumerate(messages, 1):
                age = timedelta(hours=i * 2) if i <= 15 else timedelta(days=i - 14)
                db.add(Email(id=i, email_account_id=owner, uid_validity=1, uid=counts[owner],
                             sender=sender, subject=subject, recipients=[BOXES[owner]],
                             reply_headers_checked=True, reply_from=f"contact{i}@example.test",
                             received_at=now - age, parts_checked=1))
                counts[owner] -= 1
                await db.flush()
                db.add(EmailBody(email_id=i, body_text=body))
                if filename:
                    data = ("离线练习材料 · " + subject + "\n" + body).encode("utf8")
                    file = Attachment(email_id=i, part_id="2", filename=filename, content_type="text/plain",
                                      encoding="8bit", size_bytes=len(data), downloaded_at=now)
                    db.add(file)
                    await db.flush()
                    local = cache_path(path.parent, file, owner)
                    local.parent.mkdir(parents=True, exist_ok=True)
                    with local.open("xb") as out:
                        out.write(data)
        for question, ids in [("毕业要准备什么？", [3]), ("有哪些待付账单？", [5, 10]),
                              ("帮我找面试邀请，排除广告", [1, 4, 12])]:
            scope = HistoryScope(frozenset(BOXES), "practice")
            key = await create_conversation(sessions, scope)
            answer = "\n".join(f"{i}. {messages[mid-1][1]} · {messages[mid-1][3]}" for i,mid in enumerate(ids,1))
            await save_turn(sessions, scope, key, request_id=key, expected_last_turn_id=None,
                            question=question, answer=answer,
                            sources=tuple(MailSource(messages[mid-1][0], mid, 1) for mid in ids))
    finally:
        await engine.dispose()


DIRECTORY = Path(__file__).resolve().parents[1] / "data" / "practice"


MODEL_DB = DIRECTORY.parent / "mailagent.sqlite3"


def deepseek_config():
    """只读正常版的模型配置，不读取邮件、授权表或会话，也不复制密钥至体验库。"""
    try:
        with closing(sqlite3.connect(MODEL_DB.as_uri() + "?mode=ro", uri=True)) as db:
            row = db.execute("SELECT base_url, model, revision, key_ciphertext FROM model_settings WHERE id=1").fetchone()
    except sqlite3.Error:
        row = None
    if not row or row[0] not in ("https://api.deepseek.com", "https://api.deepseek.com/v1") or not row[3]:
        raise PermissionError("请先在正式版配置 DeepSeek 官方地址、模型和密钥")
    return row


async def practice_app(port, *, deepseek=False):
    directory = DIRECTORY.with_name("practice-deepseek") if deepseek else DIRECTORY
    path = directory / "mailagent.sqlite3"
    if directory.resolve() != directory or path.resolve() != path:
        raise RuntimeError("体验目录不允许重定向")
    app = create_app(port)
    app.state.practice_file = path
    if deepseek:
        url, model, _, _ = await asyncio.to_thread(deepseek_config)
        await seed(path, endpoint=url, model=model)
        app.state.practice_config = deepseek_config
    else:
        await seed(path)

    @app.middleware("http")
    async def restrict_practice(request, call_next):
        url = request.url.path
        if (url.startswith("/api/assistant/settings") or
                (url.startswith("/api/email-accounts") and request.method != "GET")):
            return JSONResponse({"detail": "模拟邮箱不支持绑定、同步或更改模型"}, status_code=403)
        response = await call_next(request)
        if url == "/api/email-accounts":
            response.headers["X-MailAgent-Mode"] = "practice-deepseek" if deepseek else "practice"
        return response

    return app
