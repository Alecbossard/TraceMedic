import pytest

from tracemedic.rl_incidents.scenarios import generate

torch = pytest.importorskip("torch")
peft = pytest.importorskip("peft")
transformers = pytest.importorskip("transformers")
Policy = pytest.importorskip("tracemedic.rl_incidents.policy").Policy
training = pytest.importorskip("tracemedic.rl_incidents.training")


class TinyTokenizer:
    pad_token_id = 0

    def encode(self, text, *, add_special_tokens):
        return [ord(character) % 120 + 1 for character in text]

    def apply_chat_template(self, messages, **kwargs):
        return "\n".join(message["content"] for message in messages)


def test_candidate_logits_match_full_lm_head_with_right_padding():
    torch.manual_seed(5)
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
    policy = Policy(model, TinyTokenizer(), torch.device("cpu"), 1024)
    rows = [[1, 2, 3], [4, 5]]
    expected = torch.stack(
        [model(torch.tensor([row])).logits[0, -1, policy.choice_tokens] for row in rows]
    )
    torch.testing.assert_close(policy.logits(rows), expected)


def test_rollout_executes_model_selected_tools_and_counts_a_token_per_turn(monkeypatch):
    class Model:
        def eval(self):
            pass

    policy = Policy(Model(), TinyTokenizer(), torch.device("cpu"), 4096)
    clarify = next(index for index, action in enumerate(policy.actions) if action.name == "clarify")
    logits = torch.zeros((2, len(policy.actions)))
    logits[:, clarify] = 100
    monkeypatch.setattr(policy, "logits", lambda rows: logits[: len(rows)])
    scenarios = generate("train", 1, stress="missing")[:2]
    records = [episode.record() for episode in policy.rollout_many(scenarios, max_turns=2, seed=3)]
    for record in records:
        assert record["metrics"]["model_calls"] == record["metrics"]["tool_calls"]
        assert record["metrics"]["output_tokens"] == record["metrics"]["model_calls"]
        assert record["metrics"]["model_calls"] >= 1
        assert record["events"][1]["data"]["name"] == "clarify"
        assert record["events"][2]["kind"] == "tool_result"


def test_checkpoint_delta_reports_actual_changes_and_detects_nonfinite_tensors():
    start = {"first": torch.ones(3), "second": torch.ones(2)}
    finish = {"first": torch.zeros(3), "second": torch.ones(2)}
    result = training._change_stats(start, finish)
    assert result["changed_tensors"] == 1
    assert result["parameters"] == 5
    assert result["l2_parameter_change"] == pytest.approx(3**0.5)
    with pytest.raises(ValueError, match="non-finite"):
        training._change_stats(start, {**finish, "first": torch.full((3,), float("nan"))})


def test_saved_adapter_reloads_fp32_tensors_on_a_bfloat16_backbone(tmp_path):
    base = transformers.Qwen3ForCausalLM(
        transformers.Qwen3Config(
            vocab_size=128,
            hidden_size=32,
            intermediate_size=64,
            num_hidden_layers=1,
            num_attention_heads=2,
            num_key_value_heads=1,
            head_dim=16,
        )
    ).to(torch.bfloat16)
    model = peft.get_peft_model(
        base, peft.LoraConfig(task_type="CAUSAL_LM", r=2, target_modules=["q_proj"])
    ).eval()
    policy = Policy(model, TinyTokenizer(), torch.device("cpu"), 1024)
    before = training._adapter_tensors(policy)
    with torch.no_grad():
        for param in model.parameters():
            if param.requires_grad:
                param.add_(0.01234567)
    result = training._save_and_verify(policy, tmp_path, before, [1, 2, 3])
    assert result["changed_tensors"] > 0
    assert result["reload_exact_tensors"]
    assert result["reload_max_probe_logit_delta"] == 0
