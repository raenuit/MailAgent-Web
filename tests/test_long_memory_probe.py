"""离线验证 3.5.9 对照实验，不连接模型。"""
from decimal import Decimal

import pytest

from mailagent_desktop.llm.usage import Tokens
from scripts.check_long_memory import batch, job_id, number_only, off_peak_yuan, position


def test_only_memory_moves_before_current_question():
    messages = [
        {"role": "system"}, {"role": "user", "name": "user_memory"},
        {"role": "user", "content": "旧问题"}, {"role": "assistant"},
        {"role": "user", "content": "新问题"}, {"role": "assistant"}, {"role": "tool"},
    ]
    original = list(messages)
    assert position(messages, False) == original
    assert position(messages, True) == [original[i] for i in (0, 2, 3, 1, 4, 5, 6)]
    assert messages == original
    assert position(messages[2:], True) == messages[2:]


def test_flash_off_peak_estimate():
    tokens = Tokens(input=89337, output=400, hit=64640, miss=24697)
    assert off_peak_yuan(tokens) == Decimal("0.0275898")
    with pytest.raises(ValueError):
        off_peak_yuan(Tokens(input=1, output=1, hit=None, miss=None))


def test_continuous_experiment_only_normalizes_the_envelope():
    assert number_only('{"answer": "37", "cards": []}') == number_only("37\n") == "37"
    assert number_only("35") != "37"
    for n in range(1, 13):
        lines = batch(n).splitlines()[1:]
        assert len({line.split()[0] for line in lines}) == 8
        for city, suffix in (("南京", 7), ("苏州", 5)):
            choices = [line.split()[0] for line in lines if f"{city} 后端" in line]
            assert choices == [str(job_id(n, suffix))]
