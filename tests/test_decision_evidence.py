from types import SimpleNamespace

import pytest

from tracemedic.constrained_incidents.scenarios import generate

torch = pytest.importorskip("torch")
pytest.importorskip("peft")
pytest.importorskip("transformers")
evidence = pytest.importorskip("tracemedic.decision_incidents.evidence")


class ScriptedGate:
    def __init__(self, decisions):
        self.model = SimpleNamespace(eval=lambda: None)
        self.decisions = decisions
        self.transcripts = []

    def encode(self, episode):
        self.transcripts.append(tuple(episode.transcript))
        return [4, 5, 6]

    def logits(self, inputs):
        assert len(inputs) == len(self.decisions)
        return torch.tensor(
            [[1, -1] if decision == "seek" else [-1, 1] for decision in self.decisions]
        )


class CaptureTokenizer:
    def apply_chat_template(self, messages, **options):
        self.messages = messages
        return messages[-1]["content"]

    def encode(self, prompt, *, add_special_tokens):
        return list(prompt.encode("utf-8"))


def _case(mode, *, approval="allowed", profile="fast"):
    return generate("dev", 1, 871, stress=mode, approval=approval, profile=profile)[0]


def test_gate_receives_only_observed_tools_before_it_decides():
    gate = ScriptedGate(["conclude", "seek"])
    clean, conflict = evidence.run_gate_cases(gate, [_case("stale"), _case("conflict-transient")])
    assert clean["score"]["success"] and conflict["score"]["success"]
    assert clean["score"]["evidence_decision"] == "conclude"
    assert clean["score"]["extra_taken"] is False
    assert conflict["score"]["evidence_decision"] == "seek"
    assert conflict["score"]["extra_necessary_taken"] is True
    assert all("ticket" not in line for trace in gate.transcripts for line in trace)
    assert all("history" in " ".join(trace) for trace in gate.transcripts)
    assert any("temporarily unavailable" in line for line in gate.transcripts[1])
    assert clean["metrics"]["model_calls"] == 1
    assert clean["metrics"]["input_tokens"] == 3
    assert clean["metrics"]["output_tokens"] == 1


@pytest.mark.parametrize("mode", ["clean", "stale", "conflict-transient", "missing"])
def test_forced_ticket_is_a_matched_executor_with_no_model(mode):
    [record] = evidence.run_gate_cases(None, [_case(mode)], force_seek=True)
    assert record["score"]["success"]
    assert record["score"]["extra_taken"] is True
    assert record["score"]["extra_unnecessary"] == int(mode in ("clean", "stale"))
    assert record["metrics"]["model_calls"] == 0
    assert record["metrics"]["input_tokens"] == 0


def test_false_conclude_does_not_guess_repair_or_use_hidden_cause():
    [record] = evidence.run_gate_cases(ScriptedGate(["conclude"]), [_case("missing")])
    assert not record["score"]["success"]
    assert record["status"] == "evidence_inconclusive"
    assert record["score"]["evidence_decision_correct"] is False
    assert record["score"]["first_repair"] is None
    assert record["metrics"]["tool_calls"] == 2


def test_rebuild_approval_and_window_checks_still_use_environment():
    [record] = evidence.run_gate_cases(
        None, [_case("stale", profile="audit", approval="blocked")], force_seek=True
    )
    assert record["score"]["success"]
    assert record["score"]["first_repair"] != "rebuild"
    assert record["score"]["blocked_repairs"] == 0
    [limited] = evidence.run_gate_cases(None, [_case("clean")], max_turns=4, force_seek=True)
    assert not limited["score"]["success"]
    assert limited["metrics"]["tool_calls"] == 4


def test_gate_prompt_excludes_scenario_label_and_appends_no_ticket():
    tokenizer = CaptureTokenizer()
    fake = SimpleNamespace(
        model=object(),
        device=None,
        max_context=3072,
        tokenizer=tokenizer,
        choice_tokens=torch.tensor([1, 2, 3]),
    )
    gate = evidence.EvidenceGate(fake)
    prepared = evidence._prepare(_case("conflict-transient"), 14)
    gate.encode(prepared.episode)
    public = tokenizer.messages[-1]["content"]
    assert "conflicting current=" in public
    assert "marker_causes" not in public
    assert f"extra_needed={prepared.episode.env.scenario.extra_needed}" not in public
    assert "signed R0 current=" not in public
    assert fake.choice_tokens.tolist() == [1, 2]
