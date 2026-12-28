"""纯本地精确计算工具：使用 Decimal 与受限 AST，杜绝 eval 与浮点误差。"""
import ast
from decimal import Decimal, InvalidOperation, localcontext
import json
import operator
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from mailagent_desktop.agent.tools import ToolError, ToolResult, function_spec

_MAX_ITEMS = 500
_MAX_AST_NODES = 200
_MAX_ABS_EXP = 20
_OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
}
_UNARY_OPS = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
}


def _to_decimal(value: Any) -> Decimal:
    if isinstance(value, bool):
        raise ToolError("数值不能是布尔值")
    if isinstance(value, str):
        cleaned = value.strip().replace(",", "")
        if not cleaned:
            raise ToolError("数值字符串不能为空")
        raw = cleaned
    elif isinstance(value, (int, float)):
        raw = str(value)
    else:
        raise ToolError("仅支持整数、小数或数字字符串")
    try:
        dec = Decimal(raw)
    except InvalidOperation:
        raise ToolError(f"无效数值：{value!r}") from None
    if not dec.is_finite():
        raise ToolError("不支持 NaN 或无穷大")
    if abs(dec.adjusted()) > _MAX_ABS_EXP:
        raise ToolError("数值超出允许范围")
    return dec


def _format_decimal(value: Decimal) -> str:
    if value == 0:
        return "0"
    quantized = value.normalize()
    text = format(quantized, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _eval_node(node: ast.AST) -> Decimal:
    if isinstance(node, ast.Expression):
        return _eval_node(node.body)
    if isinstance(node, ast.Constant) and not isinstance(node.value, bool) and isinstance(node.value, (int, float)):
        return _to_decimal(node.value)
    if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY_OPS:
        return _UNARY_OPS[type(node.op)](_eval_node(node.operand))
    if isinstance(node, ast.BinOp) and type(node.op) in _OPS:
        left = _eval_node(node.left)
        right = _eval_node(node.right)
        if isinstance(node.op, ast.Div) and right == 0:
            raise ToolError("不能除以 0")
        result = _OPS[type(node.op)](left, right)
        if not result.is_finite() or abs(result.adjusted()) > _MAX_ABS_EXP:
            raise ToolError("计算结果超出允许范围")
        return result
    raise ToolError("表达式仅支持数字与 + - * / ( ) 四则运算")


def eval_expression(expression: str) -> Decimal:
    cleaned = expression.strip().replace(",", "")
    if not cleaned:
        raise ToolError("表达式不能为空")
    try:
        tree = ast.parse(cleaned, mode="eval")
    except SyntaxError:
        raise ToolError("表达式语法无效") from None
    if sum(1 for _ in ast.walk(tree)) > _MAX_AST_NODES:
        raise ToolError("表达式过于复杂")
    with localcontext() as ctx:
        ctx.prec = 34
        return _eval_node(tree)


class CalculateArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    numbers: list[int | float | str] | None = Field(
        default=None, min_length=1, max_length=_MAX_ITEMS,
        description="用于汇总统计的数字列表（最多 500 项，如 [150, 200, 250.5]），返回精确 count/sum/min/max/avg",
    )
    expression: str | None = Field(
        default=None, min_length=1, max_length=500,
        description="仅支持数字与 + - * / ( ) 的四则运算表达式（如 '28 * (150 + 1500) / 2'）",
    )

    @model_validator(mode="after")
    def exactly_one(self):
        if (self.numbers is None) == (self.expression is None):
            raise ValueError("numbers 与 expression 必须且只能传一个")
        return self


SPEC = function_spec(
    "calculate",
    "本地精确十进制计算器。凡涉及 3 个及以上数值求和、含小数点的金额汇总、乘除或百分比统计时必须调用本工具，禁止心算。numbers（列表汇总）与 expression（四则表达式）二选一。",
    CalculateArgs,
)


def calculate(raw_arguments: str) -> ToolResult:
    try:
        args = CalculateArgs.model_validate_json(raw_arguments)
    except ValidationError:
        raise ToolError("calculate 参数无效：请传 numbers（数字列表）或 expression（四则表达式），二者选一") from None

    with localcontext() as ctx:
        ctx.prec = 34
        if args.numbers is not None:
            values = [_to_decimal(v) for v in args.numbers]
            total = sum(values, Decimal(0))
            avg = total / Decimal(len(values))
            payload = {
                "mode": "numbers",
                "count": len(values),
                "sum": _format_decimal(total),
                "min": _format_decimal(min(values)),
                "max": _format_decimal(max(values)),
                "avg": _format_decimal(round(avg, 6)),
            }
            return ToolResult(json.dumps(payload, ensure_ascii=False), {"kind": "calculate", "mode": "numbers"})

        assert args.expression is not None
        result = eval_expression(args.expression)
        payload = {
            "mode": "expression",
            "expression": args.expression.strip(),
            "result": _format_decimal(round(result, 10)),
        }
        return ToolResult(json.dumps(payload, ensure_ascii=False), {"kind": "calculate", "mode": "expression"})
