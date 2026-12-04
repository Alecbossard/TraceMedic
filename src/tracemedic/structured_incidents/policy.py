"""Use the Qwen LM head to choose a tool name and its individual typed arguments."""

import json
import time
from dataclasses import dataclass
from pathlib import Path

import torch
import torch.nn.functional as F
from peft import PeftModel

from tracemedic.models import ModelAction
from tracemedic.rl_incidents.policy import MODEL_ID, REVISION, Episode
from tracemedic.rl_incidents.policy import load_policy as load_backbone
from tracemedic.structured_incidents.environment import ACTION_FIELDS, StructuredEnv
from tracemedic.structured_incidents.scenarios import Scenario

MAX_CONTEXT = 3072
# These surface tokens let each categorical value occupy one Qwen vocabulary position.
TOKEN_ALIASES = {"clarify": "ask", "rebuild": "reset", "stale": "lag"}
SYSTEM = (
    "Investigate the synthetic data incident. Query the affected filter and the relevant "
    "window. Combine the record marker with the history mapping to diagnose the cause. "
    "Read another relevant source when a record is missing or contradicts another. "
    "Apply a repair allowed by policy and matching the operator preference. "
    "Check every required window after repair before finishing. "
    "Ask for scope when the affected filter is unknown."
)


@dataclass(frozen=True)
class Decision:
    inputs: list[int]
    slots: tuple[int, ...]
    values: tuple[int, ...]
    log_probability: float = 0.0


class StructuredEpisode(Episode):
    def record(self) -> dict:
        result = super().record()
        responses = [event["data"] for event in self.events if event["kind"] == "model_response"]
        metrics = result["metrics"]
        metrics["output_tokens"] = sum(row["output_tokens"] for row in responses)
        metrics["decoder_forwards"] = len(responses)
        metrics["context_peak_tokens"] = max((row["input_tokens"] for row in responses), default=0)
        metrics["valid_arguments"] = result["score"].get("valid_arguments", metrics["tool_calls"])
        return result


class Policy:
    """The joint probability factors into a tool and its fields given the incident history."""

    def __init__(self, model, tokenizer, device: torch.device, max_context: int):
        self.model = model
        self.tokenizer = tokenizer
        self.device = device
        self.max_context = max_context
        self.names = tuple(ACTION_FIELDS)
        self.field_slots: dict[str, tuple[int, ...]] = {}
        self.options: list[tuple] = [self.names]
        self.labels = ["tool"]
        for tool, fields in ACTION_FIELDS.items():
            slots = []
            for name, options in fields.items():
                slots.append(len(self.options))
                self.options.append(tuple(options))
                self.labels.append(f"{tool}.{name}")
            self.field_slots[tool] = tuple(slots)

        encoded = []
        grammar = []
        for label, options in zip(self.labels, self.options, strict=True):
            aliases = [TOKEN_ALIASES.get(str(value), str(value)) for value in options]
            bins = [tokenizer.encode(value, add_special_tokens=False) for value in aliases]
            if any(len(ids) != 1 for ids in bins) or len({ids[0] for ids in bins}) != len(bins):
                raise ValueError(f"{label} needs distinct single-token options: {bins!r}")
            encoded.append([ids[0] for ids in bins])
            grammar.append(f"{label} " + "/".join(aliases))
        width = max(map(len, encoded))
        self.token_ids = torch.tensor(
            [row + [row[0]] * (width - len(row)) for row in encoded],
            device=device,
        )
        self.mask = (
            torch.arange(width, device=device)[None, :]
            < torch.tensor([len(row) for row in encoded], device=device)[:, None]
        )
        self.grammar = "\n".join(grammar)
        suffix = []
        positions = []
        for label in self.labels:
            suffix.extend(tokenizer.encode(f"\n{label}:", add_special_tokens=False))
            positions.append(len(suffix) - 1)
        self.suffix = suffix
        self.offsets = torch.tensor([index - len(suffix) for index in positions], device=device)

    def inputs(self, env: StructuredEnv, transcript: list[str]) -> list[int]:
        user = f"{env.prompt}\n\nTool schema:\n{self.grammar}"
        if transcript:
            user += "\n\nTranscript:\n" + "\n".join(transcript)
        prompt = self.tokenizer.apply_chat_template(
            [{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}],
            tokenize=False,
            add_generation_prompt=True,
            enable_thinking=False,
        )
        inputs = self.tokenizer.encode(prompt, add_special_tokens=False) + self.suffix
        if len(inputs) > self.max_context:
            raise ValueError(
                f"{env.scenario.id} needs {len(inputs)} tokens (cap {self.max_context})"
            )
        return inputs

    def logits(self, inputs: list[list[int]]) -> torch.Tensor:
        lengths = [len(row) for row in inputs]
        width = max(lengths)
        ids = torch.tensor(
            [row + [self.tokenizer.pad_token_id] * (width - len(row)) for row in inputs],
            device=self.device,
        )
        sizes = torch.tensor(lengths, device=self.device)
        attention = torch.arange(width, device=self.device)[None, :] < sizes[:, None]
        base = self.model.get_base_model() if isinstance(self.model, PeftModel) else self.model
        hidden = base.model(
            input_ids=ids, attention_mask=attention, use_cache=False
        ).last_hidden_state
        positions = sizes[:, None] + self.offsets[None, :]
        tails = hidden[torch.arange(len(inputs), device=self.device)[:, None], positions]
        head = base.get_output_embeddings()
        logits = torch.einsum("bsd,scd->bsc", tails, head.weight[self.token_ids]).float()
        if head.bias is not None:
            logits = logits + head.bias[self.token_ids]
        return logits.masked_fill(~self.mask, -torch.inf)

    def demonstration(self, episode: StructuredEpisode, action: ModelAction) -> Decision:
        slots = (0, *self.field_slots[action.name])
        values = (
            self.names.index(action.name),
            *(
                self.options[slot].index(action.arguments[field])
                for field, slot in zip(ACTION_FIELDS[action.name], slots[1:], strict=True)
            ),
        )
        decision = Decision(self.inputs(episode.env, episode.transcript), slots, values)
        self.apply(episode, action)
        return decision

    @staticmethod
    def apply(episode: StructuredEpisode, action: ModelAction):
        result = episode.env.step(action.name, action.arguments)
        args = json.dumps(action.arguments, separators=(",", ":"), sort_keys=True)
        episode.transcript.append(f"{action.name}{args} -> {episode.env.observation(result)}")
        return result

    @torch.no_grad()
    def rollout_many(
        self,
        scenarios: list[Scenario],
        *,
        max_turns: int,
        seed: int,
        temperature: float = 0.0,
    ) -> list[StructuredEpisode]:
        if max_turns < 1 or temperature < 0:
            raise ValueError("Invalid rollout budget or temperature")
        self.model.eval()
        episodes = [StructuredEpisode(StructuredEnv(scenario)) for scenario in scenarios]
        active = episodes
        generator = torch.Generator(device=self.device).manual_seed(seed)
        start = time.perf_counter()
        for _ in range(max_turns):
            if not active:
                break
            batch_start = time.perf_counter()
            inputs = [self.inputs(episode.env, episode.transcript) for episode in active]
            logits = self.logits(inputs)
            log_probs = F.log_softmax(logits / (temperature or 1.0), dim=-1)
            selected = (
                torch.multinomial(log_probs.exp().flatten(0, 1), 1, generator=generator).reshape(
                    log_probs.shape[:2]
                )
                if temperature
                else logits.argmax(dim=-1)
            )
            values = selected.tolist()
            likelihoods = log_probs.gather(-1, selected.unsqueeze(-1)).squeeze(-1).tolist()
            latency = (time.perf_counter() - batch_start) * 1000
            for episode, prompt, picks, lps in zip(
                active, inputs, values, likelihoods, strict=True
            ):
                name = self.names[picks[0]]
                slots = (0, *self.field_slots[name])
                args = {
                    field: self.options[slot][picks[slot]]
                    for field, slot in zip(ACTION_FIELDS[name], slots[1:], strict=True)
                }
                prob = sum(lps[slot] for slot in slots)
                decision = Decision(prompt, slots, tuple(picks[slot] for slot in slots), prob)
                action = ModelAction(
                    name=name,
                    arguments=args,
                    input_tokens=len(prompt),
                    output_tokens=len(slots),
                    latency_ms=latency,
                )
                episode.decisions.append(decision)
                episode.event("model_attempt", "Select structured tool and fields", {})
                episode.event(
                    "model_response",
                    name,
                    {
                        **action.model_dump(),
                        "log_probability": prob,
                        "field_log_probabilities": {self.labels[slot]: lps[slot] for slot in slots},
                    },
                )
                self.apply(episode, action)
                episode.event("tool_result", name, episode.env.trace[-1]["data"], role="tool")
                episode.latency_s = time.perf_counter() - start
            active = [episode for episode in active if not episode.env.done]
        return episodes


def load_policy(
    model_id: str = MODEL_ID,
    revision: str = REVISION,
    adapter: Path | str | None = None,
    *,
    trainable: bool = False,
    new_lora: bool = False,
    max_context: int = MAX_CONTEXT,
) -> Policy:
    base = load_backbone(
        model_id,
        revision,
        adapter=adapter,
        trainable=trainable,
        new_lora=new_lora,
        max_context=max_context,
    )
    return Policy(base.model, base.tokenizer, base.device, max_context)
