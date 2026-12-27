"""离线练习用的规则回复。只处理工具实际返回的数据，不连接模型服务。"""
import asyncio
import json
import re
from uuid import uuid4

from openai.types.chat import ChatCompletion

ENDPOINT = "practice://offline"
TOPICS = ("面试", "笔试", "快递", "账单", "发票", "会议", "毕业", "课程", "图书馆", "火车", "报销", "招聘", "通知")


def _reply(text=None, tool=None, **args):
    message = {"role": "assistant", "content": text}
    if tool:
        message["tool_calls"] = [dict(id=uuid4().hex, type="function", function=dict(
            name=tool, arguments=json.dumps(args, ensure_ascii=False)))]
    return ChatCompletion.model_validate(dict(
        id=uuid4().hex, object="chat.completion", created=0, model="offline",
        choices=[dict(index=0, finish_reason="tool_calls" if tool else "stop", message=message)]))


def _cite_to_ref(messages):
    mapping = {}
    for m in messages:
        if m.get("role") != "tool" or not isinstance(m.get("content"), str) or not m["content"].startswith("{"):
            continue
        try:
            data = json.loads(m["content"])
        except (ValueError, TypeError):
            continue
        if isinstance(data, dict):
            if "cite" in data and "ref" in data:
                mapping[data["cite"]] = data["ref"]
            for item in data.get("items") or ():
                if isinstance(item, dict) and "cite" in item and "ref" in item:
                    mapping[item["cite"]] = item["ref"]
    return mapping


def _target(messages, question):
    if messages and messages[-1].get("name") == "pinned_mail":
        return messages[-1]["content"]
    ordinal = re.search(r"第([一二三四五六七八九]|[0-9]{1,3})(?:封|个|条|项)", question)
    if not ordinal:
        return None
    token = ordinal[1]
    n = int(token) if token.isdigit() else "一二三四五六七八九".index(token) + 1
    topic = next((t for t in TOPICS if t in question), None)
    cite_refs = _cite_to_ref(messages)
    for i in range(len(messages) - 1, 0, -1):
        m = messages[i]
        if m["role"] != "assistant" or not (m.get("content") or "").strip():
            continue
        content = m["content"]
        if content.startswith("{"):
            history = json.loads(content)
            prev_q = messages[i - 1].get("content") or ""
            if topic and topic not in prev_q + history["answer"]:
                continue
            cards = history["cards"]
            if groups := history.get("groups"):
                if not 1 <= n <= len(groups):
                    return ""
                indices = set(groups[n - 1])
                if len(indices) != 1:
                    return ""
                n = indices.pop()
            if cards:
                return cards[n - 1] or "" if 1 <= n <= len(cards) else ""
            continue
        # 统一会话流：按编号行中的 [[cite]] 或前一轮问题匹配主题并反查 ref。
        prev_q = next((messages[j].get("content") or "" for j in range(i - 1, -1, -1)
                       if messages[j]["role"] == "user" and not messages[j].get("name")), "")
        if topic and topic not in prev_q + content:
            continue
        item_cites = []
        for line in content.splitlines():
            if re.match(r"^\s*\d+[.、)）]\s*", line):
                cites = [int(c) for c in re.findall(r"\[\[(\d+)\]\]", line)]
                if cites:
                    item_cites.append(cites)
        if not item_cites:
            cites = [int(c) for c in re.findall(r"\[\[(\d+)\]\]", content)]
            if cites:
                item_cites = [[c] for c in cites]
        if item_cites:
            if not 1 <= n <= len(item_cites):
                return ""
            unique = {cite_refs.get(c, "") for c in item_cites[n - 1]}
            if len(unique) != 1:
                return ""
            return unique.pop()
    return ""


def _calls(name, items):
    if not items:
        return _reply("已完成练习。")
    result = _reply(tool=name, **items[0])
    for item in items[1:]:
        result.choices[0].message.tool_calls.extend(_reply(tool=name, **item).choices[0].message.tool_calls)
    return result

def _chat_example(messages):
    """离线固定练习，统一聊天的真实工具和数据库仍由主循环执行。"""
    pos = max(i for i, m in enumerate(messages) if m["role"] == "user")
    question = messages[pos]["content"]
    editing = messages[pos - 1].get("name") == "pinned_draft"
    shorten = "第二封" in question and "改短" in question
    compose = "面试" in question and "回复" in question and "三封" in question
    if not (editing or shorten or compose):
        return None
    results = [json.loads(m["content"]) for m in messages[pos+1:] if m["role"] == "tool"
               and m["content"].startswith("{")]
    saved = sum(bool(r.get("saved")) for r in results)
    if saved or (pos + 1 < len(messages) and not messages[-1]["content"].startswith("{")):
        return _reply(f"练习已保存 {saved} 份本机草稿，未发送。")
    if editing or shorten:
        if results:
            current = results[-1]
            return _reply(tool="save_draft", draft_ref=current["draft_ref"], version=current["version"],
                          subject=current["subject"], body="感谢邀请，我会准时参加。")
        if editing:
            return _reply(tool="read_draft", draft_ref=messages[pos - 1]["content"])
        # 统一会话流：优先从上一轮保存的 save_draft 工具结果读取稳定 draft_ref。
        prior_saved = []
        for message in messages[:pos]:
            if message["role"] == "tool" and (message.get("content") or "").startswith("{"):
                data = json.loads(message["content"])
                if data.get("saved") and data.get("draft_ref"):
                    prior_saved.append(data["draft_ref"])
        if len(prior_saved) >= 2:
            return _reply(tool="read_draft", draft_ref=prior_saved[1])
        for message in reversed(messages[:pos]):
            if message["role"] == "assistant" and (message.get("content") or "").startswith("{"):
                drafts = json.loads(message["content"]).get("drafts", {})
                if drafts:
                    if drafts.get("2"):
                        return _reply(tool="read_draft", draft_ref=drafts["2"])
                    break
        return _reply("请点选要修改的练习草稿。")
    if not results:
        return _reply(tool="search_mail", q="面试", limit=20)
    targets = [i for i in results[0]["items"] if "面试邀请" in i["subject"] and "推广" not in i["subject"]][:3]
    if len(results) == 1:
        return _calls("read_mail", [dict(ref=i["ref"]) for i in targets])
    if not any("version" in r for r in results):
        return _calls("read_draft", [dict(original_ref=i["ref"]) for i in targets])
    versions = {r["original_ref"]: r["version"] for r in results if "version" in r}
    return _calls("save_draft", [dict(original_ref=i["ref"], version=versions[i["ref"]],
                  subject="Re: " + i["subject"], body="您好，感谢您的面试邀请。我会按照通知的时间准时参加。祝好！")
                  for i in targets if i["ref"] in versions])


def _batch_example(messages, question):
    """离线演示同一条 assistant 消息内返回多次函数调用。"""
    targets = json.loads(question.splitlines()[0].removeprefix("批量回复目标："))
    pos = max(i for i, m in enumerate(messages) if m["role"] == "user" and not m.get("name"))
    turn_msgs = messages[pos + 1:]
    if not turn_msgs:
        return _reply(tool="load_skill", name="email-writing")
    if turn_msgs[-1]["content"].startswith("【内置技能"):
        return _calls("read_draft", [{"ref": item["ref"]} for item in targets])
    results = [json.loads(m["content"]) for m in turn_msgs if m["role"] == "tool"
               and m["content"].startswith("{")]
    drafts = {r["original_ref"]: r for r in results if r.get("original_ref")}
    bodies = [r for r in results if r.get("ref") and r.get("body")]
    if any(r.get("saved") for r in results):
        return _reply("练习完成。")
    if not bodies:
        return _calls("read_mail", [{"ref": ref} for ref in drafts])
    return _calls("save_draft", [
        dict(ref=m["ref"], version=drafts[m["ref"]]["version"], subject="Re: " + m["subject"],
             body=(drafts[m["ref"]]["body"] or "您好，") + "\n" + question.partition("用户要求：")[2])
        for m in bodies if m["ref"] in drafts
    ])


class PracticeClient:
    def __init__(self):
        self.answer = ""

    async def aclose(self):
        pass

    @staticmethod
    def write_example(messages):
        """只用模拟邮件演示主 Agent 的工具顺序，不请求外部服务。"""
        last = messages[-1]
        if last["role"] == "user":
            return _reply(tool="load_skill", name="email-writing")
        if last["content"].startswith("【内置技能"):
            return _reply(tool="read_draft")
        if not last["content"].startswith("{"):
            return _reply("暂时无法生成练习草稿。")
        result = json.loads(last["content"])
        if result.get("prepared"):
            return _reply("练习建议已生成，请在编辑器核对。")
        if result.get("saved"):
            return _reply("练习草稿已保存到本机，请核对内容。")
        if result.get("original_ref"):
            return _reply(tool="read_mail", ref=result["original_ref"])
        draft = result
        if "ref" in result:
            draft = json.loads(messages[-3]["content"])
        question = next(m["content"] for m in reversed(messages) if m["role"] == "user")
        subject = draft["subject"] or ("Re: " + result["subject"] if "ref" in result else "事项沟通")
        body = (draft["body"] or "您好，").removesuffix("\n\n祝好！")
        return _reply(tool="save_draft", version=draft["version"], subject=subject,
                      body=body + "\n\n" + question + "\n\n祝好！")

    def respond(self, messages):
        last = messages[-1]
        if last["role"] == "user":
            q = last["content"]
            target = _target(messages[:-1], q)
            if target is not None:
                if not target:
                    return _reply("无法唯一确定这封信，请点原信旁边的「追问」。")
                return _reply(tool="read_mail", ref=target)
            topic = next((t for t in TOPICS if t in q), "")
            if not topic and not any(t in q for t in ("多少", "几封", "全部", "最近")):
                return _reply("离线练习支持关键词检索和指定原信追问。试试「查找面试邀请」「查看快递」或「列出账单」。")
            args = {"q": topic, "limit": 100}
            if "最近七天" in q or "最近7天" in q:
                args["days"] = 7
            if "最近一个月" in q:
                args["days"] = 30
            return _reply(tool="search_mail", **args)

        if not last["content"].startswith("{"):
            return _reply("本次工具未能完成，请检查练习邮件是否仍可用。")
        result = json.loads(last["content"])
        if "selected_count" in result:
            return _reply(self.answer)
        if "body" in result:
            self.answer = result["subject"] + "：" + result["body"]
            if "cite" in result:
                self.answer += f"[[{result['cite']}]]"
        else:
            q = next(m["content"] for m in reversed(messages) if m["role"] == "user")
            if "多少" in q or "几封" in q:
                return _reply(f"本地检索共命中 {result['total']} 封邮件（未筛除推广）。")
            items = result["items"]
            if "面试" in q:
                items = [i for i in items if "面试邀请" in i["subject"] and "推广" not in i["subject"]]
            if not items:
                return _reply("当前范围没有匹配的练习邮件。")
            self.answer = "根据本地预览，找到以下邮件：\n" + "\n".join(
                f"{n}. {i['subject']} · {i['snippet'] or '暂无预览'}" + (f"[[{i['cite']}]]" if "cite" in i else "")
                for n, i in enumerate(items, 1))
        return _reply(self.answer)

    async def chat(self, messages, *, tools=None, max_tokens=1024, on_delta=None):
        if not tools:
            if messages[0]["content"].startswith("你是长期记忆分析员"):
                facts = [dict(turn_id=r["turn_id"], kind="fact", quote=r["user_question"])
                         for r in json.loads(messages[-1]["content"])
                         if r["user_question"].startswith("我喜欢") and len(r["user_question"]) <= 500]
                return _reply(json.dumps(dict(facts=facts[:20])))
            if messages[0]["content"].startswith("你是个人邮件写作风格分析员"):
                return _reply(json.dumps(dict(habits=[])))
            if messages[0]["content"].startswith("你是长期记忆整理员"):
                data = json.loads(messages[-1]["content"])
                seen = {r["content"] for r in data["memories"]}
                items = []
                for fact in data["facts"]:
                    if fact["quote"] not in seen:
                        seen.add(fact["quote"])
                        items.append(dict(op="add", targets=[], evidence=[fact["turn_id"]], reason="离线偏好示例",
                                          draft=dict(title="展示偏好", category="preference", content=fact["quote"])))
                return _reply(json.dumps(dict(items=items[:25])))
            if messages[-1]["content"].startswith("【引用修正】"):
                return _reply(self.answer)
            if messages[-1]["role"] == "user" and messages[-1]["content"].startswith("【程序收尾提醒】"):
                return _reply("离线练习已达到本轮预算，未核实全部邮件。")
            if messages[0]["content"].startswith("整理较早的邮箱问答"):
                return _reply(json.dumps(dict(goal="离线模拟摘要", constraints=[], open_questions=[],
                                              progress=["已整理模拟记录，事实请重新核对原信。"]), ensure_ascii=False))
            return _reply("离线摘录 · " + json.loads(messages[-1]["content"])["body"][:160])
        if any(t["function"]["name"] == "save_draft"
               and "original_ref" not in t["function"]["parameters"]["properties"] for t in tools):
            question = next(m["content"] for m in reversed(messages) if m["role"] == "user")
            if any(t["function"]["name"] == "read_draft" and "ref" in t["function"]["parameters"]["properties"]
                   for t in tools):
                return _batch_example(messages, question)
            return self.write_example(messages)
        if any(t["function"]["name"] == "save_draft" for t in tools):
            example = _chat_example(messages)
            if example is not None:
                return example
        last = messages[-1]
        # 仅用固定场景演示按需加载。真实客户端由模型选择，后端不做关键词路由。
        if any(t["function"]["name"] == "load_skill" for t in tools):
            if (last["role"] == "user" and "面试邀请" in last["content"]
                    and '"interview-search"' in messages[0]["content"]
                    and not re.search(r"第[一二三四五六七八九0-9]", last["content"])):
                return _reply(tool="load_skill", name="interview-search")
            if (last["role"] == "tool" and last["content"].startswith("【内置技能 interview-search】")):
                # 用原问题继续执行模拟查信，不更改 Agent 持有的消息。
                messages = messages[:-2]
        response = self.respond(messages)
        text = response.choices[0].message.content
        if on_delta and text:
            for i in range(0, len(text), 12):
                await asyncio.sleep(0.06)
                await on_delta(text[i:i + 12])
        return response
