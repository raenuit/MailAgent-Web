import pytest

from scripts.check_interview import CASES, TRUTH, score


def test_interview_latest_and_distinct_rounds():
    assert len(CASES) == 30 and len(TRUTH) == 10
    assert {13, 16, 20, 21, 22} <= TRUTH
    assert not TRUTH.intersection({4, 7, 14, 19})
    valid = " ".join(f"X{i:02}" for i in sorted(TRUTH))
    assert score(valid)["accuracy"] == 1
    mixed = score(valid.replace("X16", "X04 X04"))
    assert mixed["fp"] == [4] and mixed["fn"] == [16]
    assert mixed["recall"] == mixed["precision"] == .9
    assert mixed["accuracy"] == pytest.approx(28/30)
    with pytest.raises(ValueError):
        score("X99")
