"""Unit tests for the end-to-end QA eval prompts and sampling (no network)."""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "evals"))

from e2e_qa import build_answer_messages, judge_prompt, parse_judge, select_cases  # noqa: E402


def test_answer_prompt_includes_context_and_abstention_guard():
    msgs = build_answer_messages("What is my hamster's name?", "(no relevant memories found)", "2024-01-01")
    user = msgs[1]["content"]
    assert "Memory excerpts" in user and "What is my hamster's name?" in user
    assert "Current date: 2024-01-01" in user
    assert "not mentioned" in msgs[0]["content"].lower()
    assert "Do not guess" in msgs[0]["content"]


def test_judge_prompt_abstention_template():
    p = judge_prompt("multi-session", "Q?", "Explanation text", "model says not mentioned", abstention=True)
    assert "unanswerable" in p and "Explanation: Explanation text" in p
    assert "model says not mentioned" in p


def test_judge_prompt_preference_uses_rubric():
    p = judge_prompt("single-session-preference", "Q?", "Rubric text", "answer")
    assert "Rubric: Rubric text" in p and "personal information correctly" in p


def test_judge_prompt_knowledge_update_accepts_updated_answer():
    p = judge_prompt("knowledge-update", "Q?", "gold", "answer")
    assert "updated answer is the required answer" in p


def test_parse_judge():
    assert parse_judge("Yes") and parse_judge("yes.")
    assert not parse_judge("No") and not parse_judge("")


def test_select_cases_is_stratified_and_deterministic():
    data = []
    for i in range(40):
        data.append({"question_id": f"q{i}", "question_type": "temporal-reasoning" if i % 2 else "multi-session"})
    a = select_cases(data, 10, seed=42)
    b = select_cases(data, 10, seed=42)
    assert len(a) == 10
    assert [x["question_id"] for x in a] == [x["question_id"] for x in b]
    assert {x["question_type"] for x in a} == {"temporal-reasoning", "multi-session"}


def test_select_cases_keeps_abs_separate():
    data = []
    for i in range(20):
        data.append({"question_id": f"f{i}", "question_type": "multi-session"})
    for i in range(5):
        data.append({"question_id": f"a{i}_abs", "question_type": "multi-session"})
    picked = select_cases(data, 5, seed=1, max_abs=2)
    assert len(picked) == 7
    assert sum(1 for x in picked if "_abs" in x["question_id"]) == 2
    assert sum(1 for x in picked if "_abs" not in x["question_id"]) == 5


def test_answer_prompt_stays_conservative():
    import sys
    sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parents[1] / "evals"))
    from e2e_qa import build_answer_messages
    msgs = build_answer_messages("What is the average age?", "a: 20\nb: 30", "2026-01-01")
    system = msgs[0]["content"]
    assert "using ONLY the provided memory excerpts" in system
    assert "not mentioned in the memory" in system
    assert "2026-01-01" in msgs[1]["content"]


def test_should_use_extended_heuristics():
    import sys
    from pathlib import Path as _P
    sys.path.insert(0, str(_P(__file__).resolve().parents[1] / "evals"))
    from e2e_qa import should_use_extended
    assert should_use_extended("What is the average age of me and my parents?")
    assert should_use_extended("Which event happened first?")
    assert not should_use_extended("At which university did I present a poster?")
    assert not should_use_extended("How many engineers do I lead?")


def test_summary_counts_adaptive_extended_cases():
    import sys
    from pathlib import Path as _P
    sys.path.insert(0, str(_P(__file__).resolve().parents[1] / "evals"))
    from e2e_qa import summarize
    rows = [
        {"abstention": False, "judge_label": True, "category": "multi-session", "retrieval_hit": True,
         "context_chars": 100, "answer_latency_ms": 10, "adaptive_extended": True},
        {"abstention": False, "judge_label": False, "category": "temporal-reasoning", "retrieval_hit": False,
         "context_chars": 50, "answer_latency_ms": 5, "adaptive_extended": False},
    ]
    s = summarize(rows, 5, False)
    assert s["adaptive_extended_cases"] == 1
    assert s["fact_accuracy"] == 0.5
