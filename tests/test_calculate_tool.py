import json

import pytest

from mailagent_desktop.agent.tools import ToolError
from mailagent_desktop.assistant.tools.calculate import calculate


def test_calculate_numbers_exact_decimal_sum():
    nums = [100 + i * 50 for i in range(1, 29)]
    res = calculate(json.dumps({"numbers": nums}))
    data = json.loads(res.content)
    assert data["count"] == 28
    assert data["sum"] == "23100"
    assert data["min"] == "150"
    assert data["max"] == "1500"
    assert data["avg"] == "825"


def test_calculate_decimal_strings_with_commas_and_expression():
    res = calculate(json.dumps({"numbers": ["1,280.10", "0.20", 10]}))
    assert json.loads(res.content)["sum"] == "1290.3"

    expr = calculate(json.dumps({"expression": "28 * (150 + 1500) / 2"}))
    assert json.loads(expr.content)["result"] == "23100"

    fp = calculate(json.dumps({"expression": "0.1 + 0.2"}))
    assert json.loads(fp.content)["result"] == "0.3"


@pytest.mark.parametrize("payload", [
    {},
    {"numbers": [1, 2], "expression": "1 + 2"},
    {"expression": "2 ** 100"},
    {"expression": "__import__('os').system('echo 1')"},
    {"expression": "10 / 0"},
    {"numbers": [True, 1]},
    {"numbers": ["NaN"]},
    {"expression": "1e50"},
])
def test_calculate_rejects_invalid_or_unsafe_inputs(payload):
    with pytest.raises(ToolError):
        calculate(json.dumps(payload))
