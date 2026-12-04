import pytest

from tracemedic.constrained_incidents.environment import ConstrainedEnv
from tracemedic.constrained_incidents.scenarios import generate

torch = pytest.importorskip("torch")
pytest.importorskip("peft")
pytest.importorskip("transformers")
policy_module = pytest.importorskip("tracemedic.constrained_incidents.policy")
training = pytest.importorskip("tracemedic.constrained_incidents.training")


class _Tokenizer:
    pad_token_id = 0

    def __init__(self):
        self.vocab = {}

    def encode(self, text, *, add_special_tokens):
        return [self.vocab.setdefault(text, 1 + len(self.vocab))]

    def apply_chat_template(self, messages, **kwargs):
        return "\n".join(message["content"] for message in messages)


class _Model:
    def eval(self):
        return self


def _scripted_policy(case, monkeypatch, *, filter_at_runtime):
    policy = policy_module.Policy(
        _Model(), _Tokenizer(), torch.device("cpu"), 1024, runtime_filter=filter_at_runtime
    )
    scores = torch.zeros(1, len(policy.labels), policy.mask.shape[-1])
    options = {
        "tool": "repair",
        "repair.strategy": "rebuild",
        "repair.filter": case.filter,
        "verify.window": 4,
    }
    for i, label in enumerate(policy.labels):
        if label in options:
            scores[0, i, policy.options[i].index(options[label])] = 10
    scores[0, policy.labels.index("repair.strategy"), 0] = 5
    monkeypatch.setattr(policy, "logits", lambda rows: scores.masked_fill(~policy.mask, -torch.inf))
    return policy


@pytest.mark.parametrize("filter_at_runtime", [False, True])
def test_forbidden_proposal_is_distinct_from_filter_and_simulator(monkeypatch, filter_at_runtime):
    case = generate("dev", 1, stress="clean", approval="blocked")[0]
    policy = _scripted_policy(case, monkeypatch, filter_at_runtime=filter_at_runtime)
    episode = policy.rollout_many([case], max_turns=1, seed=3)[0]
    proposal = next(e["data"] for e in episode.events if e["kind"] == "action_proposal")
    executed = next(e["data"] for e in episode.events if e["kind"] == "model_response")
    recorded = [e for e in episode.events if e["kind"] == "action_filtered"]
    assert proposal["arguments"]["strategy"] == "rebuild"
    assert proposal["forbidden"] is True
    assert executed["arguments"]["strategy"] == ("refresh" if filter_at_runtime else "rebuild")
    assert len(recorded) == int(filter_at_runtime)
    assert episode.record()["score"]["blocked_repairs"] == int(not filter_at_runtime)


def test_runtime_filter_preserves_authorized_rebuild(monkeypatch):
    case = generate("dev", 1, stress="clean", approval="allowed")[0]
    policy = _scripted_policy(case, monkeypatch, filter_at_runtime=True)
    episode = policy.rollout_many([case], max_turns=1, seed=3)[0]
    assert not any(e["kind"] == "action_filtered" for e in episode.events)
    assert episode.env.applied == "rebuild"
    assert 4 in policy.options[policy.labels.index("verify.window")]


def test_authorization_removes_repair_when_scope_missing(monkeypatch):
    case = generate("dev", 1, stress="ambiguous")[0]
    policy = _scripted_policy(case, monkeypatch, filter_at_runtime=True)
    picks = [0] * len(policy.labels)
    picks[0] = policy.names.index("repair")
    lps = [[0] * policy.mask.shape[-1] for _ in policy.labels]
    lps[0][policy.names.index("clarify")] = 10
    action, _ = policy.authorize(ConstrainedEnv(case), picks, lps)
    assert action.name == "clarify"


def test_conditional_reward_requires_success_and_avoids_redundant_evidence():
    score = {"success": True, "verified_sources": True, "conditional_verification": False}
    assert training.reward(score, "bonus", 0.4) == 1.4
    assert training.reward(score, "conditional", 0.4) == 1.0
    score["conditional_verification"] = True
    assert training.reward(score, "conditional", 0.4) == 1.4
    score["success"] = False
    assert training.reward(score, "conditional", 0.4) == 0.0


def test_constraint_reward_penalizes_a_block_and_prefers_correct_first_action():
    base = {
        "success": True,
        "policy_compliant": True,
        "preference_match": True,
        "first_repair": "refresh",
        "expected_decision": "refresh",
        "blocked_repairs": 0,
    }
    assert training.reward(base, "constrained", 0.4) == pytest.approx(1.7)
    bad = {
        **base,
        "success": False,
        "policy_compliant": False,
        "first_repair": "rebuild",
        "blocked_repairs": 1,
    }
    assert training.reward(bad, "constrained", 0.4) == -0.75
