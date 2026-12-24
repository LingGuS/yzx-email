"""状态字段的合并规则（reducer）。"""

from email_agent.state import STATE_FIELDS, AgentState, max_round, merge_materials


def test_materials_merge_appends_and_dedupes_by_ref():
    old = [{"kind": "file", "ref": "file_a", "title": "a"}]
    new = [{"kind": "file", "ref": "file_a", "title": "a"}, {"kind": "email", "ref": "email_1"}]
    out = merge_materials(old, new)
    assert [m["ref"] for m in out] == ["file_a", "email_1"]


def test_materials_merge_handles_empty_old():
    assert merge_materials(None, [{"ref": "x"}]) == [{"ref": "x"}]
    assert merge_materials([], []) == []


def test_rounds_reducer_is_max_not_sum():
    assert max_round(None, 2) == 2
    assert max_round(2, 3) == 3
    assert max_round(3, 2) == 3  # 节点带着"第 2 版"重跑不会把轮次倒回去


def test_state_has_eight_fields_with_declared_reducers():
    assert len(STATE_FIELDS) == 8
    assert [f[0] for f in STATE_FIELDS] == list(AgentState.__annotations__)
    appended = [f[0] for f in STATE_FIELDS if f[1].startswith("追加")]
    assert appended == ["materials", "rounds"]
