"""Opt-in CPU smoke test for native TRL tool dispatch."""

import os
from dataclasses import asdict
from unittest.mock import patch

import pytest

from tracemedic.rl_incidents.scenarios import generate
from tracemedic.rl_incidents.trl_factory import IncidentToolFactory


@pytest.mark.skipif(
    os.environ.get("TRACEMEDIC_TRL_NATIVE_TESTS") != "1",
    reason="use the isolated OpenEnv and TRL environment for this test",
)
def test_native_trl_dispatches_tool_calls_across_turns(tmp_path):
    import torch
    from datasets import Dataset
    from transformers import AutoTokenizer, Qwen3Config, Qwen3ForCausalLM
    from trl import GRPOConfig, GRPOTrainer

    tokenizer = AutoTokenizer.from_pretrained(
        "Qwen/Qwen3-0.6B",
        revision="c1899de289a04d12100db370d81485cdf75e47ca",
        local_files_only=True,
    )
    model = Qwen3ForCausalLM(
        Qwen3Config(
            vocab_size=len(tokenizer),
            hidden_size=16,
            intermediate_size=32,
            num_hidden_layers=1,
            num_attention_heads=2,
            num_key_value_heads=1,
            head_dim=8,
            eos_token_id=tokenizer.eos_token_id,
            pad_token_id=tokenizer.pad_token_id,
        )
    )
    case = generate("train", 1, stress="missing")[0]
    data = Dataset.from_list(
        [
            {
                "prompt": [{"role": "user", "content": "Investigate the synthetic incident."}],
                "scenario": asdict(case),
            },
        ]
    )
    settings = GRPOConfig(
        output_dir=str(tmp_path),
        use_cpu=True,
        bf16=False,
        gradient_checkpointing=False,
        per_device_train_batch_size=2,
        num_generations=2,
        max_steps=1,
        max_completion_length=100,
        report_to="none",
        disable_tqdm=True,
        save_strategy="no",
    )
    trainer = GRPOTrainer(
        model=model,
        args=settings,
        train_dataset=data,
        processing_class=tokenizer,
        environment_factory=IncidentToolFactory,
    )
    assert {tool.__name__ for tool in trainer.tools} == {
        "inspect",
        "apply",
        "verify",
        "clarify",
        "finish",
    }

    inspect_output = (
        '<tool_call>\n{"name":"inspect","arguments":{"source":"catalog"}}\n</tool_call><|im_end|>'
    )
    clarify_output = (
        '<tool_call>\n{"name":"clarify","arguments":{"field":"scope"}}\n</tool_call><|im_end|>'
    )
    terminal_output = "Done.<|im_end|>"
    first_decisions = iter((inspect_output, terminal_output))
    after_catalog = 0
    after_clarification = 0

    def scripted_generate(input_ids, attention_mask, **kwargs):
        nonlocal after_catalog, after_clarification
        texts = tokenizer.batch_decode(
            [ids[mask.bool()].tolist() for ids, mask in zip(input_ids, attention_mask, strict=True)]
        )
        completions = []
        for text in texts:
            if "Asked the owner for scope." in text:
                answer = terminal_output
                after_clarification += 1
            elif "catalog: ticket scope missing." in text:
                answer = clarify_output
                after_catalog += 1
            else:
                answer = next(first_decisions)
            completions.append(tokenizer(answer, add_special_tokens=False).input_ids)
        width = max(map(len, completions))
        padded = [ids + [tokenizer.pad_token_id] * (width - len(ids)) for ids in completions]
        return torch.cat((input_ids, torch.tensor(padded, device=input_ids.device)), dim=-1)

    with patch.object(model, "generate", scripted_generate):
        trainer.train()
    assert after_catalog == after_clarification == 1
    assert trainer.state.log_history[-1]["reward"] == pytest.approx(0.5)
