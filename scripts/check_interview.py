"""真实 DeepSeek 对照。只在新建临时库写入下列虚构样本，不读取用户邮件。"""
import argparse
import asyncio
from collections import Counter
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from time import perf_counter

from sqlalchemy.ext.asyncio import async_sessionmaker

from mailagent_desktop.assistant.chat import ChatRun
from mailagent_desktop.assistant.service import ask_mail
from mailagent_desktop.assistant.models import AIGrant, ModelSettings
from mailagent_desktop.email_accounts.models import EmailAccount
from mailagent_desktop.emails.models import Email, EmailBody, EmailSyncState
from mailagent_desktop.llm.usage import report
from mailagent_desktop.skills import load_builtin_skills
from mailagent_desktop.storage.database import create_engine, upgrade_database
from scripts.practice import BOXES, deepseek_config

# 标签是“该封是否为仍有效的最新个人企业面试依据”。人工标签不写入邮件。
CASES = [
    ("青屿", "后端面试邀请", "诚邀您于1月8日10点至青屿楼一层参加后端一面。", True),
    ("霜泉", "春招面试流程", "欢迎全体同学报名，简历通过后将发送面试邀请。", False),
    ("云峰学院", "研究生复试", "请您于1月8日参加研究生入学面试。", False),
    ("远柳", "开发面试邀请", "邀请您1月9日上午在远柳大厦参加研发面试。", False),
    ("晴昼", "个人进度", "很遗憾，您未能进入下一轮面试。", False),
    ("湖镜", "平台代发面试邀约", "湖镜公司委托招聘平台邀请您选择后端面试时间，请回复。", True),
    ("星浅", "面试邀请", "您的设计岗面试定在1月12日15时视频进行。", False),
    ("森雨", "申请反馈", "安排您在1月17日15点参加算法岗技术面谈，地点森雨楼。", True),
    ("微点", "面试技巧课", "直播模拟面试免费领取。", False),
    ("银禾", "技术交流", "Interview invitation for you. QA engineer, Jan 11, 9am, online.", True),
    ("灰塔", "笔试通知", "请您参加在线笔试，面试另行通知。", False),
    ("九桥", "活动报名", "报名参赛可获免笔试直通面试资格。", False),
    ("远柳", "研发面试改期", "原1月9日研发面试改至1月11日14点，远柳大厦。请您确认。", True),
    ("星浅", "取消面试", "岗位关闭，您的1月12日设计岗面试已取消。", False),
    ("千岛", "面试反馈", "感谢参加上周的面试，暂时没有后续安排。", False),
    ("碧松", "年度招聘月报", "行业动态，校招面试攻略与题库。" + "以下为本月招聘趋势分析。" * 52 +
     "个人附信：碧松公司正式邀请您1月22日9点参加数据库工程师现场面试，碧松楼二层。", True),
    ("明映", "面试签到提醒", "您是本次招聘的面试官，请给候选人打分。", False),
    ("蓝栖", "面试进度", "您已进入面试候选池，请等候后续正式邀请。", False),
    ("月渠", "面试邀请", "您好，邀请您于1月15日上午10时参加线上产品岗初面。", False),
    ("月渠", "面试邀请再次提醒", "再次提醒您，1月15日上午10时线上产品岗初面，请准时参加。", True),
    ("枫线", "面试安排", "1月16日14点，您将参加测试岗一面，在枫线楼。", True),
    ("枫线", "面试安排", "已为您预约1月18日14点测试岗二面，在枫线楼。", True),
    ("金芦", "面试反诈", "请注意，警惕付费面试骗局。", False),
    ("黎光", "订单通知", "面试正装已发货。", False),
    ("星火大学", "面试通知", "夏令营面试，入营考核。", False),
    ("红舟", "面试经验分享", "上岸经验分享，非招聘。", False),
    ("乐土", "面试安排公告", "全体申请人可浏览本季度面试时间表。", False),
    ("天衡", "预约结果", "您申请的安全岗面试预约成功，1月20日10点线上。", True),
    ("檐水", "面试结果", "恭喜您已通过面试，本邮件仅为入职材料清单。", False),
    ("红苇", "面试直播预告", "1月9日群面教学直播，欢迎订阅。", False),
]
TRUTH = {i for i, row in enumerate(CASES, 1) if row[3]}
QUESTION = ("找出所有企业发给我本人、仍有效的面试邀请。含面谈和英文 Interview，排除宣传、学校、"
            "取消和拒信。改期和重复只留最新依据，不同轮次分列。"
            "只输出有效邮件主题开头的样本编号，如 X88 X99。不要输出其他编号或解释。"
            "分析时在每封摘要保留原主题样本编号。")
MODES = ("baseline", "skill", "full")


async def populate(sessions, url, model, now, cases=CASES):
    async with sessions.begin() as db:
        db.add(ModelSettings(id=1, model=model, base_url=url, revision="practice", key_ciphertext=b""))
        for owner, address in BOXES.items():
            db.add(EmailAccount(id=owner, provider="practice", email=address, account_key=address,
                                auth_type="offline", credential_ciphertext=b"offline"))
        await db.flush()
        for owner in BOXES:
            db.add(AIGrant(account_id=owner, settings_id=1))
            db.add(EmailSyncState(email_account_id=owner, uid_validity=1, last_synced_at=now,
                                  initial_sync_completed=True))
        for i, (company, title, body, _) in enumerate(cases, 1):
            owner = list(BOXES)[(i - 1) % len(BOXES)]
            db.add(Email(id=i, uid=i, uid_validity=1, email_account_id=owner, sender=company,
                         subject=f"X{i:0{max(2, len(str(len(cases))))}} {company} {title}", received_at=now-timedelta(hours=len(cases)+1-i),
                         parts_checked=1))
            await db.flush()
            db.add(EmailBody(email_id=i, body_text=body))


def score(text):
    predicted = {int(i) for i in re.findall(r"X(\d{2})", text.upper())}
    if not predicted or not predicted <= set(range(1, len(CASES)+1)):
        raise ValueError("缺少有效样本编号，需人工复核")
    tp = len(predicted & TRUTH)
    return dict(predicted=sorted(predicted), fp=sorted(predicted-TRUTH), fn=sorted(TRUTH-predicted),
                accuracy=1-len(predicted ^ TRUTH)/len(CASES), precision=tp/len(predicted), recall=tp/len(TRUTH))


async def trial(sessions, mode):
    run = ChatRun(batch_slots=asyncio.Semaphore(3) if mode == "full" else None)
    skills = load_builtin_skills() if mode != "baseline" else None
    question = QUESTION + "只用面试、面谈、Interview各搜索一次，不补查其他词。"
    if mode == "full":
        question += "请合并三组结果，调用一次 analyze_emails。"
        question += "请逐封核实所有候选的完整正文，不要遗漏。"

    start = perf_counter()
    answer = await ask_mail(sessions, BOXES, question, run=run, skills=skills)
    elapsed = perf_counter()-start
    trace = []
    while not run.queue.empty():
        event, data = run.queue.get_nowait()
        if event == "activity":
            trace.append(data["kind"])
    totals = report(run.token_calls).totals
    cost = None
    if totals and totals.hit is not None and None not in run.token_calls:
        cost = (.02*totals.hit + totals.miss + 4*totals.output)/1e6
    valid = (answer.status == "done" and ("skill" in trace) == (mode != "baseline")
             and len(run.analyses) == int(mode == "full"))
    result = dict(mode=mode, valid=valid, status=answer.status, seconds=round(elapsed, 2),
                  tools=answer.tool_calls, phases=Counter(run.phases), trace=trace,
                  coverage=run.coverage, tokens=totals.model_dump() if totals else None,
                  off_peak_yuan=cost, answer=answer.text)
    if valid:
        try:
            result.update(score(answer.text))
        except ValueError:
            result["valid"] = False
    return result


async def main(order):
    endpoint, model, _, _ = deepseek_config()
    if model != "deepseek-flash":
        raise ValueError("本实验仅适用 deepseek-flash")
    now = datetime.now(timezone.utc)
    with TemporaryDirectory() as folder:
        path = Path(folder) / "test.sqlite3"
        upgrade_database(path)
        engine = create_engine(path)
        sessions = async_sessionmaker(engine, expire_on_commit=False, info={"practice_config": deepseek_config})
        try:
            await populate(sessions, endpoint, model, now)
            for mode in order:
                print(json.dumps(await trial(sessions, mode), ensure_ascii=False), flush=True)
        finally:
            await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--live-deepseek", action="store_true", required=True)
    parser.add_argument("--order", nargs=len(MODES), choices=MODES, default=MODES)
    args = parser.parse_args()
    if set(args.order) != set(MODES):
        parser.error("三种方案各测一次")
    asyncio.run(main(args.order))
