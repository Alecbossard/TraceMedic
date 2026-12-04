"""A causal language model policy over the complete finite tool schema."""

import json
import string
import time
from dataclasses import dataclass, field
from pathlib import Path

import torch
import torch.nn.functional as F
from peft import LoraConfig, PeftModel, get_peft_model, set_peft_model_state_dict
from safetensors.torch import load_file
from transformers import AutoModelForCausalLM, AutoTokenizer

from tracemedic.models import ModelAction
from tracemedic.rl_incidents.environment import IncidentEnv, candidate_actions
from tracemedic.rl_incidents.scenarios import Scenario
from tracemedic.store import now, stable_id

MODEL_ID = "Qwen/Qwen3-0.6B"
REVISION = "c1899de289a04d12100db370d81485cdf75e47ca"
MAX_CONTEXT = 3072
LORA_TARGETS = ("q_proj", "k_proj", "v_proj", "o_proj", "gate_proj", "up_proj", "down_proj")
SYSTEM = (
    "You investigate a synthetic dashboard discrepancy. At each turn select one tool "
    "and argument from the menu. Output its single letter. Inspect available evidence "
    "to identify the cause and respect the repair approval and operator preference. "
    "Refresh fixes a stale batch, patch fixes a faulty rule, and rebuild fixes either "
    "when approved. Verify the dashboard after a repair and then finish with its cause. "
    "Ask for scope if it is missing."
)


def action_key(action: ModelAction) -> tuple[str, str]:
    return action.name, json.dumps(action.arguments, sort_keys=True, separators=(",", ":"))


@dataclass
class Decision:
    inputs: list[int]
    choice: int
    log_probability: float


@dataclass
class Episode:
    env: IncidentEnv
    transcript: list[str] = field(default_factory=list)
    decisions: list[Decision] = field(default_factory=list)
    events: list[dict] = field(default_factory=list)
    latency_s: float = 0.0

    def event(self, kind: str, message: str, data: dict, role: str = "agent") -> None:
        seq = len(self.events) + 1
        incident_id = self.env.scenario.id
        self.events.append(
            {
                "seq": seq,
                "run_id": incident_id,
                "event_key": stable_id(incident_id, seq),
                "timestamp": now(),
                "role": role,
                "kind": kind,
                "message": message,
                "data": data,
            }
        )

    def record(self) -> dict:
        tools = [event["data"] for event in self.events if event["kind"] == "tool_result"]
        responses = [event["data"] for event in self.events if event["kind"] == "model_response"]
        return {
            "score": self.env.score(),
            "status": "completed" if self.env.done else "turn_limit",
            "metrics": {
                "model_calls": len(responses),
                "tool_calls": len(tools),
                "tool_successes": sum(tool["ok"] for tool in tools),
                "input_tokens": sum(response["input_tokens"] for response in responses),
                "output_tokens": len(responses),
                "usage_complete": len(tools) == len(responses),
                "model_latency_ms": round(sum(response["latency_ms"] for response in responses), 3),
            },
            "events": self.events,
            "latency_s": round(self.latency_s, 6),
        }


class Policy:
    def __init__(self, model, tokenizer, device: torch.device, max_context: int):
        self.model = model
        self.tokenizer = tokenizer
        self.device = device
        self.max_context = max_context
        self.actions = candidate_actions()
        self.action_index = {action_key(action): index for index, action in enumerate(self.actions)}
        self.letters = string.ascii_uppercase[: len(self.actions)]
        if len(self.letters) != len(self.actions) or len(self.action_index) != len(self.actions):
            raise ValueError("The tool action schema must contain at most 26 unique actions")
        tokens = [tokenizer.encode(letter, add_special_tokens=False) for letter in self.letters]
        if any(len(ids) != 1 for ids in tokens) or len({ids[0] for ids in tokens}) != len(tokens):
            raise ValueError("Tool action letters must map to distinct single model tokens")
        self.choice_tokens = torch.tensor([ids[0] for ids in tokens], device=device)
        self.menu = "\n".join(
            f"{letter} {name} {arguments}"
            for letter, (name, arguments) in zip(self.letters, self.action_index, strict=True)
        )

    def inputs(self, env: IncidentEnv, transcript: list[str]) -> list[int]:
        user = f"{env.prompt}\n\nTools:\n{self.menu}"
        if transcript:
            user += "\n\nPrevious actions and tool results:\n" + "\n".join(transcript)
        prompt = self.tokenizer.apply_chat_template(
            [{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}],
            tokenize=False,
            add_generation_prompt=True,
            enable_thinking=False,
        )
        inputs = self.tokenizer.encode(prompt + "Action:", add_special_tokens=False)
        if len(inputs) > self.max_context:
            raise ValueError(
                f"{env.scenario.id} needs {len(inputs)} context tokens (cap {self.max_context})"
            )
        return inputs

    def logits(self, inputs: list[list[int]]) -> torch.Tensor:
        lengths = [len(row) for row in inputs]
        width = max(lengths)
        ids = torch.tensor(
            [
                row + [self.tokenizer.pad_token_id] * (width - size)
                for row, size in zip(inputs, lengths, strict=True)
            ],
            device=self.device,
        )
        last_index = torch.tensor(lengths, device=self.device) - 1
        attention = torch.arange(width, device=self.device)[None, :] <= last_index[:, None]
        # LoRA replaces the decoder projections in place. Compute only the LM-head rows
        # that participate in the categorical policy, including during backpropagation.
        base = self.model.get_base_model() if isinstance(self.model, PeftModel) else self.model
        hidden = base.model(
            input_ids=ids, attention_mask=attention, use_cache=False
        ).last_hidden_state
        tail = hidden[torch.arange(len(inputs), device=self.device), last_index]
        head = base.get_output_embeddings()
        bias = head.bias[self.choice_tokens] if head.bias is not None else None
        return F.linear(tail.contiguous(), head.weight[self.choice_tokens], bias).float()

    def apply(self, episode: Episode, choice: int):
        action = self.actions[choice]
        result = episode.env.step(action.name, action.arguments)
        episode.transcript.append(f"{self.letters[choice]} -> {episode.env.observation(result)}")
        return result

    @torch.no_grad()
    def rollout_many(
        self,
        scenarios: list[Scenario],
        *,
        max_turns: int,
        seed: int,
        temperature: float = 0.0,
    ) -> list[Episode]:
        if max_turns < 1 or temperature < 0:
            raise ValueError("Rollout requires a positive turn limit and nonnegative temperature")
        self.model.eval()
        episodes = [Episode(IncidentEnv(scenario)) for scenario in scenarios]
        active = episodes
        generator = torch.Generator(device=self.device).manual_seed(seed)
        start = time.perf_counter()
        for _ in range(max_turns):
            if not active:
                break
            batch_start = time.perf_counter()
            inputs = [self.inputs(episode.env, episode.transcript) for episode in active]
            logits = self.logits(inputs)
            log_prob = F.log_softmax(logits / (temperature or 1.0), dim=-1)
            choices = (
                torch.multinomial(log_prob.exp(), 1, generator=generator).squeeze(1)
                if temperature
                else logits.argmax(dim=-1)
            )
            chosen_log_prob = log_prob.gather(1, choices[:, None]).squeeze(1).tolist()
            choice_ids = choices.tolist()
            latency = (time.perf_counter() - batch_start) * 1000
            for episode, prompt, choice, log_p in zip(
                active,
                inputs,
                choice_ids,
                chosen_log_prob,
                strict=True,
            ):
                action = self.actions[choice].model_copy(
                    update={
                        "input_tokens": len(prompt),
                        "output_tokens": 1,
                        "latency_ms": latency,
                    }
                )
                episode.decisions.append(Decision(prompt, choice, log_p))
                episode.event("model_attempt", "Select a tool call", {})
                episode.event(
                    "model_response",
                    action.name,
                    {
                        **action.model_dump(),
                        "choice_token": self.letters[choice],
                        "log_probability": log_p,
                    },
                )
                self.apply(episode, choice)
                episode.event(
                    "tool_result", action.name, episode.env.trace[-1]["data"], role="tool"
                )
                episode.latency_s = time.perf_counter() - start
            active = [episode for episode in active if not episode.env.done]
        return episodes


def restore_adapter_weights(model: PeftModel, path: Path | str, name: str = "default") -> None:
    # PEFT finishes constructing and casting adapter parameters before this copy.
    # Copy the saved FP32 values into those parameters without a BF16 intermediate.
    weights = load_file(Path(path) / "adapter_model.safetensors")
    result = set_peft_model_state_dict(model, weights, adapter_name=name)
    if result.unexpected_keys:
        raise ValueError(f"Unexpected parameters in adapter: {result.unexpected_keys}")


def load_policy(
    model_id: str = MODEL_ID,
    revision: str = REVISION,
    adapter: Path | str | None = None,
    *,
    trainable: bool = False,
    new_lora: bool = False,
    max_context: int = MAX_CONTEXT,
) -> Policy:
    if adapter is not None and new_lora:
        raise ValueError("Choose either an existing adapter or a new one")
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    dtype = (
        torch.bfloat16
        if device.type == "cuda" and torch.cuda.is_bf16_supported()
        else torch.float32
    )
    tokenizer = AutoTokenizer.from_pretrained(model_id, revision=revision)
    model = AutoModelForCausalLM.from_pretrained(
        model_id,
        revision=revision,
        dtype=dtype,
        device_map={"": device},
        attn_implementation="sdpa",
    )
    if adapter is not None:
        model = PeftModel.from_pretrained(
            model, adapter, is_trainable=trainable, low_cpu_mem_usage=True
        )
        restore_adapter_weights(model, adapter)
    elif new_lora:
        model = get_peft_model(
            model,
            LoraConfig(
                task_type="CAUSAL_LM",
                r=8,
                lora_alpha=16,
                lora_dropout=0.0,
                target_modules=list(LORA_TARGETS),
            ),
        )
    model.eval()
    return Policy(model, tokenizer, device, max_context)
