import pytest

from tracemedic.structured_incidents.scenarios import generate

torch = pytest.importorskip("torch")
pytest.importorskip("peft")
transformers = pytest.importorskip("transformers")
policy_module = pytest.importorskip("tracemedic.structured_incidents.policy")
training = pytest.importorskip("tracemedic.structured_incidents.training")


class TinyTokenizer:
    pad_token_id = 0

    def __init__(self):
        self.dictionary = {}

    def encode(self, text, *, add_special_tokens):
        return [self.dictionary.setdefault(text, 1 + len(self.dictionary))]

    def apply_chat_template(self, messages, **kwargs):
        return "\n".join(message["content"] for message in messages)


def test_field_projections_equal_full_lm_head_with_right_padding():
    torch.manual_seed(7)
    model = transformers.Qwen3ForCausalLM(
        transformers.Qwen3Config(
            vocab_size=128,
            hidden_size=32,
            intermediate_size=64,
            num_hidden_layers=1,
            num_attention_heads=2,
            num_key_value_heads=1,
            head_dim=16,
        )
    ).eval()
    policy = policy_module.Policy(model, TinyTokenizer(), torch.device("cpu"), 1024)
    rows = [[1, 2, *policy.suffix], [3, *policy.suffix]]
    expected = []
    for row in rows:
        logits = model(torch.tensor([row])).logits[0]
        heads = logits[len(row) + policy.offsets]
        expected.append(heads.gather(1, policy.token_ids))
    expected = torch.stack(expected).masked_fill(~policy.mask, -torch.inf)
    torch.testing.assert_close(policy.logits(rows), expected)


def test_projection_selects_only_fields_of_the_chosen_tool():
    logits = torch.tensor([[[1.0, 0.0], [0.0, 2.0], [0.0, 9.0]]], requires_grad=True)

    class Model:
        device = torch.device("cpu")

        def logits(self, rows):
            return logits

    decision = policy_module.Decision([12, 14], (0, 1), (0, 1))
    selected, rows = training._selected(Model(), [decision], 1.0)
    expected = torch.log_softmax(logits, dim=-1)[0, (0, 1), (0, 1)]
    torch.testing.assert_close(selected, expected)
    assert rows.tolist() == [0, 0]
    (-selected.mean()).backward()
    assert torch.count_nonzero(logits.grad[0, 2]) == 0


def test_model_chosen_name_and_arguments_form_a_traceable_call(monkeypatch):
    class Model:
        def eval(self):
            return self

    policy = policy_module.Policy(Model(), TinyTokenizer(), torch.device("cpu"), 1024)
    scenario = generate("dev", 1, stress="clean")[0]
    selected = {
        "tool": "query",
        "query.source": "table",
        "query.window": 1,
        "query.filter": scenario.filter,
    }
    choice_logits = torch.zeros(1, len(policy.labels), policy.mask.shape[-1])
    for slot, label in enumerate(policy.labels):
        if label in selected:
            choice_logits[0, slot, policy.options[slot].index(selected[label])] = 100
    monkeypatch.setattr(
        policy, "logits", lambda rows: choice_logits.masked_fill(~policy.mask, -torch.inf)
    )
    episode = policy.rollout_many([scenario], max_turns=1, seed=2)[0]
    assert episode.record()["metrics"]["output_tokens"] == 4
    assert episode.record()["metrics"]["valid_arguments"] == 1
    action = episode.events[1]["data"]
    assert action["name"] == "query"
    assert action["arguments"] == {"source": "table", "window": 1, "filter": scenario.filter}
    assert set(action["field_log_probabilities"]) == set(selected)
