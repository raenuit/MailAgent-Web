"""限制每次请求的序列化输入。按 UTF-8 字节计量，不假设不同模型的分词器相同。"""
import json

from mailagent_desktop.llm.client import check_request

# 统一上下文治理预算单位：Token（无真实 usage 时按保守口径 3 UTF-8 字节 ≈ 1 Token 估算）。
BYTES_PER_TOKEN = 3
MAX_INPUT_TOKENS = 116_000
CLEAR_TRIGGER_TOKENS = 64_000
CLEAR_MIN_TOKENS = 10_000
KEEP_BATCHES = 5
# 底层 HTTP 请求序列化防爆上限（与 MAX_INPUT_TOKENS * 3 ≈ 360 KiB 对齐），用于工具字节分配与兜底硬裁剪。
INPUT_BYTES = 360 * 1024
DEFAULT_INPUT_BYTES = INPUT_BYTES
OUTPUT_TOKENS = 8192
EXCLUDE_TOOLS = frozenset({"load_skill", "describe_mcp_tool"})
CLEARED_PREFIX = "[cleared]"
CLEARED_READ_NOTICE = "[cleared] 早期邮件正文已清理，如需核实请用 ref 重新 read_mail。"
CLEARED_SEARCH_NOTICE = "[cleared] 早期搜索预览已清理，如需核实请用 ref 读取正文。"
CLEARED_DRAFT_NOTICE = "[cleared] 草稿正文已清理，如需修改请重新 read_draft。"
CLEARED_GENERIC = "[cleared] 早期工具结果已清理。"
CLEARED_REVOKED = "[cleared] 该邮件已失效或取消授权。"
NOTICE = {"role": "system", "content": "早期记录已裁剪。只依据仍可见的证据回答，注明未核实的部分。"}


class BudgetExceeded(Exception):
    """固定的预算提示，不携带邮件、模型参数或异常原文。"""


def _size(value):
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def request_size(messages, tools):
    return _size({"messages": messages, "tools": tools})


def message_bytes(message):
    """向已有的消息数组追加一条消息的开销，含 JSON 分隔逗号。"""
    return _size(message) + 1


def estimate_tokens(num_bytes: int) -> int:
    """将 UTF-8 字节数保守折算为 Token（仅在缺少服务商真实 usage 或计算增量收益时使用）。"""
    if num_bytes <= 0:
        return 0
    return (num_bytes + BYTES_PER_TOKEN - 1) // BYTES_PER_TOKEN


def message_tokens(message) -> int:
    return estimate_tokens(message_bytes(message))


def _question_start(user, previous):
    # 点选信息和当前问题一起计费、一起保留，不能作为上一轮历史裁掉。
    if user and previous.get("name") in ("pinned_mail", "pinned_draft"):
        return user - 1
    return user


def tool_content_budget(messages, tools, *, protected=(), allow_trim=True):
    """本批尚未执行的工具均分剩余字节。预留消息外壳及必要时的裁剪提示。"""
    batch = next(i for i in reversed(range(len(messages))) if messages[i]["role"] == "assistant")
    completed = len(messages) - batch - 1
    pending = messages[batch]["tool_calls"][completed:]
    shells = [{"role": "tool", "tool_call_id": call["id"], "content": ""} for call in pending]
    remaining = INPUT_BYTES - request_size(messages + shells, tools)
    # 历史消息快占满时，按 fit_context 的规则允许移除旧批次，保证续页能前进。
    if allow_trim and remaining < len(pending) * 8192:
        user = next(i for i in reversed(range(batch)) if messages[i]["role"] == "user")
        prefix = [m for m in messages if m["role"] in ("system", "developer") and m != NOTICE]
        required = []
        for i in range(user + 1, batch):
            if id(messages[i]) in protected:
                # 已完成的 assistant 调用和它的全部 tool 结果必须一起保留。
                required.extend(messages[i:i + 1 + len(messages[i]["tool_calls"])])
        question = messages[_question_start(user, messages[user - 1]):user + 1]
        minimal = prefix + [NOTICE] + question + required + messages[batch:] + shells
        remaining = INPUT_BYTES - request_size(minimal, tools)
    return remaining // len(pending)


def _clear_payload(name, content, *, revoked=False):
    """生成原位清理占位文本；保留配对结构与可重读定位信息。"""
    if revoked:
        return CLEARED_REVOKED
    if name in EXCLUDE_TOOLS:
        return None
    if isinstance(content, str) and content.startswith(CLEARED_PREFIX):
        return None
    if name in ("search_mail", "read_mail", "read_draft", "save_draft"):
        try:
            data = json.loads(content)
        except (ValueError, TypeError):
            return None
        if not isinstance(data, dict) or "context_notice" in data:
            return None
        if name == "read_mail" and "body" in data:
            del data["body"]
            data["context_notice"] = CLEARED_READ_NOTICE
        elif name == "search_mail" and isinstance(data.get("items"), list):
            for item in data["items"]:
                if not isinstance(item, dict):
                    return None
                item.pop("snippet", None)
            data["context_notice"] = CLEARED_SEARCH_NOTICE
        elif name in ("read_draft", "save_draft") and "body" in data:
            del data["body"]
            data["context_notice"] = CLEARED_DRAFT_NOTICE
        else:
            return None
        return json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return CLEARED_GENERIC


def scrub_draft_content(name, content):
    """持久化前立刻擦除草稿正文，避免明文草稿进入聊天上下文历史。"""
    if name not in ("read_draft", "save_draft"):
        return content
    short = _clear_payload(name, content)
    return short if short is not None else content


def _locator(name, message):
    short = _clear_payload(name, message.get("content"))
    if short is None:
        return None
    return {**message, "content": short}


def _completed_batches(messages):
    """仅返回工具结果完整紧邻的批次位置 (assistant_idx, call_names)。"""
    result = []
    i = 0
    total = len(messages)
    while i < total:
        msg = messages[i]
        calls = msg.get("tool_calls") if msg.get("role") == "assistant" else None
        if calls:
            names = {c["id"]: c.get("function", {}).get("name") for c in calls}
            end = i + 1 + len(names)
            if end <= total and all(messages[j].get("role") == "tool"
                                    and messages[j].get("tool_call_id") in names
                                    for j in range(i + 1, end)):
                result.append((i, names))
                i = end
                continue
        i += 1
    return result


def clear_tools(messages, size, protected, *, token_count=None, sticky_indices=(),
                clear_trigger_tokens=None, clear_min_tokens=None,
                keep_batches=None, cleared_out=None):
    """低频大清 + 粘性原位占位（统一按 Token 决策）；绝不删除消息节点或破坏 tool_calls 配对。"""
    if clear_trigger_tokens is None:
        clear_trigger_tokens = CLEAR_TRIGGER_TOKENS
    if clear_min_tokens is None:
        clear_min_tokens = CLEAR_MIN_TOKENS
    if keep_batches is None:
        keep_batches = KEEP_BATCHES
    batches = _completed_batches(messages)
    replacements = {}
    # 1. 粘性重放：已清理过的索引无论水位是否低于触发线，均无条件保持占位。
    if sticky_indices:
        sticky_set = set(sticky_indices)
        for i, names in batches:
            for j in range(i + 1, i + 1 + len(names)):
                if j in sticky_set:
                    msg = messages[j]
                    short = _locator(names[msg["tool_call_id"]], msg)
                    if short is not None:
                        replacements[j] = short
    # 2. 双闸门评估（统一 Token 口径）：取真实上报与本地估算的较大值，防止新增大消息被旧水位掩盖。
    estimated_tokens = estimate_tokens(size)
    current_tokens = max(token_count, estimated_tokens) if token_count is not None else estimated_tokens
    max_tokens = estimate_tokens(INPUT_BYTES) if INPUT_BYTES != DEFAULT_INPUT_BYTES else MAX_INPUT_TOKENS
    under_pressure = current_tokens >= clear_trigger_tokens or size > INPUT_BYTES
    if under_pressure and keep_batches >= 0:
        eligible_batches = batches[:-keep_batches] if keep_batches else batches
        candidates = {}
        saved_tokens = 0
        for i, names in eligible_batches:
            if id(messages[i]) in protected:
                continue
            for j in range(i + 1, i + 1 + len(names)):
                if j in replacements:
                    continue
                msg = messages[j]
                name = names[msg["tool_call_id"]]
                if name in EXCLUDE_TOOLS:
                    continue
                short = _locator(name, msg)
                if short is not None:
                    gain = message_tokens(msg) - message_tokens(short)
                    if gain > 0:
                        candidates[j] = short
                        saved_tokens += gain
        if saved_tokens and (saved_tokens >= clear_min_tokens or current_tokens > max_tokens or size > INPUT_BYTES):
            replacements.update(candidates)
            if cleared_out is not None:
                cleared_out.update(candidates)
    if not replacements:
        return messages
    return [replacements.get(i, m) for i, m in enumerate(messages)]


def fit_context(messages, tools, *, protected=(), reserve=0, clear=True,
                token_count=None, sticky_indices=(), cleared_out=None):
    """先粘性清理可重读的工具正文（不插头部 NOTICE）。仍超限时才按完整问答和批次兜底裁剪。"""
    check_request(messages, OUTPUT_TOKENS)
    size = request_size(messages, tools) + reserve
    if clear:
        projected = clear_tools(
            messages, size, protected, token_count=token_count,
            sticky_indices=sticky_indices, cleared_out=cleared_out,
        )
        if projected is not messages:
            messages = projected
            size = request_size(messages, tools) + reserve
    if size <= INPUT_BYTES:
        return messages

    instructions, groups = [], []
    for message in messages:
        role = message["role"]
        if role in ("system", "developer"):
            if message != NOTICE:
                instructions.append(message)
        elif role == "tool":
            groups[-1].append(message)
        else:
            groups.append([message])

    current = next((i for i in reversed(range(len(groups))) if groups[i][0]["role"] == "user"), None)
    if current is None:
        raise BudgetExceeded("上下文超限")
    # 原始记录可能含有旧问答，整个移除，避免只留下没有问题的旧答案。
    start = _question_start(current, groups[current - 1][0])
    question = [m for group in groups[start:current + 1] for m in group]
    prefix = instructions + [NOTICE] + question
    batches = groups[current + 1:]
    remaining = INPUT_BYTES - reserve - request_size(prefix, tools)
    if remaining < 0:
        raise BudgetExceeded("系统指令和当前问题过长")
    # 先为受保护的批次和最新一批留够空间，再从近到远保留其他整批。
    costs = [sum(message_bytes(m) for m in batch) for batch in batches]
    keep = {i for i, batch in enumerate(batches) if id(batch[0]) in protected}
    if batches:
        keep.add(len(batches) - 1)
    remaining -= sum(costs[i] for i in keep)
    if remaining < 0:
        if protected:
            raise BudgetExceeded("技能说明和最新工具结果无法同时放入上下文")
        raise BudgetExceeded("最新一批工具结果超出上下文")
    for i in reversed(range(len(batches))):
        if i in keep:
            continue
        if costs[i] > remaining:
            break
        keep.add(i)
        remaining -= costs[i]
    # 当前问题和它的工具结果优先。剩余空间从近到远保留完整的历史轮次。
    history = []
    if len(keep) == len(batches):
        # 记忆和摘要是独立资料块，不与相邻的历史问答配对或拆分。
        first = 0
        background = []
        while first < start and groups[first][0].get("name") in ("user_memory", "history_summary"):
            block = groups[first][0]
            cost = message_bytes(block)
            if cost <= remaining:
                background.append(block)
                remaining -= cost
            first += 1
        end = start
        for i in range(start - 1, first - 1, -1):
            if groups[i][0]["role"] != "user":
                continue
            # 前置记忆因预算被裁掉时，同步移除依赖它的更正提示。
            if (groups[i][0].get("name") == "memory_correction"
                    and not any(m.get("name") == "user_memory" for m in background)):
                end = i
                continue
            pair = [m for group in groups[i:end] for m in group]
            cost = sum(message_bytes(m) for m in pair)
            if cost > remaining:
                break
            history[:0] = pair
            remaining -= cost
            end = i
        history[:0] = background
    result = instructions + [NOTICE] + history + question + [
        m for i, batch in enumerate(batches) if i in keep for m in batch
    ]
    check_request(result, OUTPUT_TOKENS)
    return result
