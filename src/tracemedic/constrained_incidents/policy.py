"""Structured decoding with auditable proposals and optional runtime authorization."""

import time
from pathlib import Path

import torch
import torch.nn.functional as F

from tracemedic.constrained_incidents.environment import ACTION_FIELDS, ConstrainedEnv
from tracemedic.constrained_incidents.scenarios import Scenario
from tracemedic.models import ModelAction
from tracemedic.rl_incidents.policy import MODEL_ID, REVISION
from tracemedic.structured_incidents.policy import Decision, StructuredEpisode
from tracemedic.structured_incidents.policy import Policy as StructuredPolicy
from tracemedic.structured_incidents.policy import load_policy as load_structured_policy


class Policy(StructuredPolicy):
    def __init__(self, model, tokenizer, device, max_context, *, runtime_filter=False):
        super().__init__(model, tokenizer, device, max_context)
        self.runtime_filter = runtime_filter
        # Preserve the decoder and positions used by the released LoRA. Expose a
        # fourth window wherever the new typed schema permits it.
        original_lines = self.grammar.splitlines()
        for tool, fields in ACTION_FIELDS.items():
            for slot, domain in zip(self.field_slots[tool], fields.values(), strict=True):
                domain = tuple(domain)
                previous = self.options[slot]
                if previous == domain:
                    continue
                if domain[: len(previous)] != previous or len(domain) > self.token_ids.shape[1]:
                    raise ValueError(f"Incompatible field extension: {self.labels[slot]}")
                for index in range(len(previous), len(domain)):
                    label = str(domain[index])
                    ids = tokenizer.encode(label, add_special_tokens=False)
                    if len(ids) != 1 or ids[0] in self.token_ids[slot, :index].tolist():
                        raise ValueError(f"Expected a unique token for {label}")
                    self.token_ids[slot, index] = ids[0]
                    self.mask[slot, index] = True
                    original_lines[slot] += f"/{label}"
                self.options[slot] = domain
        self.grammar = "\n".join(original_lines)

    def decode(self, picks):
        name = self.names[picks[0]]
        slots = (0, *self.field_slots[name])
        arguments = {
            field: self.options[slot][picks[slot]]
            for field, slot in zip(ACTION_FIELDS[name], slots[1:], strict=True)
        }
        return ModelAction(name=name, arguments=arguments), slots

    def authorize(self, env, picks, lps):
        """Return the highest-ranked feasible repair or the next tool."""
        proposed, _ = self.decode(picks)
        if env.repair_allowed(proposed):
            return proposed, picks
        strategy_slot, filter_slot = self.field_slots["repair"]
        allowed = []
        for strategy in range(len(self.options[strategy_slot])):
            for scope in range(len(self.options[filter_slot])):
                candidate = picks.copy()
                candidate[strategy_slot], candidate[filter_slot] = strategy, scope
                action, _ = self.decode(candidate)
                if env.repair_allowed(action):
                    score = lps[strategy_slot][strategy] + lps[filter_slot][scope]
                    allowed.append((score, action, candidate))
        if allowed:
            _, action, candidate = max(allowed, key=lambda row: row[0])
            return action, candidate
        retained = picks.copy()
        retained[0] = max(
            (index for index, name in enumerate(self.names) if name != "repair"),
            key=lambda index: lps[0][index],
        )
        return self.decode(retained)[0], retained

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
        if self.runtime_filter and temperature:
            raise ValueError("Runtime-filter comparison uses greedy decoding")
        self.model.eval()
        episodes = [StructuredEpisode(ConstrainedEnv(case)) for case in scenarios]
        active = episodes
        generator = torch.Generator(device=self.device).manual_seed(seed)
        started = time.perf_counter()
        for _ in range(max_turns):
            if not active:
                break
            batch_start = time.perf_counter()
            inputs = [self.inputs(ep.env, ep.transcript) for ep in active]
            logits = self.logits(inputs)
            probabilities = F.log_softmax(logits / (temperature or 1.0), dim=-1)
            picks = (
                torch.multinomial(
                    probabilities.exp().flatten(0, 1), 1, generator=generator
                ).reshape(probabilities.shape[:2])
                if temperature
                else logits.argmax(dim=-1)
            ).tolist()
            lps = probabilities.tolist()
            latency = (time.perf_counter() - batch_start) * 1000
            for episode, prompt, chosen, row in zip(active, inputs, picks, lps, strict=True):
                self._act(episode, prompt, chosen, row, latency)
                episode.latency_s = time.perf_counter() - started
            active = [episode for episode in active if not episode.env.done]
        return episodes

    def _act(self, episode, prompt, picks, lps, latency):
        proposed, proposed_slots = self.decode(picks)
        forbidden = not episode.env.repair_allowed(proposed)
        episode.event("model_attempt", "Select structured tool and fields", {})
        episode.event(
            "action_proposal",
            proposed.name,
            {
                "name": proposed.name,
                "arguments": proposed.arguments,
                "forbidden": forbidden,
            },
        )
        if forbidden and self.runtime_filter:
            actual, picks = self.authorize(episode.env, picks, lps)
            episode.event(
                "action_filtered",
                proposed.name,
                {
                    "proposed": proposed.model_dump(exclude_none=True),
                    "executed": actual.model_dump(exclude_none=True),
                    "reason": "public repair authorization",
                },
            )
        action, slots = self.decode(picks)
        chosen = tuple(picks[slot] for slot in slots)
        joint = sum(lps[slot][index] for slot, index in zip(slots, chosen, strict=True))
        episode.decisions.append(Decision(prompt, slots, chosen, joint))
        episode.event(
            "model_response",
            action.name,
            {
                **action.model_dump(),
                "input_tokens": len(prompt),
                "output_tokens": len(proposed_slots),
                "latency_ms": latency,
                "log_probability": joint,
                "field_log_probabilities": {
                    self.labels[slot]: lps[slot][value]
                    for slot, value in zip(slots, chosen, strict=True)
                },
            },
        )
        self.apply(episode, action)
        episode.event("tool_result", action.name, episode.env.trace[-1]["data"], role="tool")


def load_policy(
    model_id: str = MODEL_ID,
    revision: str = REVISION,
    adapter: Path | str | None = None,
    *,
    trainable: bool = False,
    new_lora: bool = False,
    max_context: int = 3072,
    runtime_filter: bool = False,
) -> Policy:
    parent = load_structured_policy(
        model_id,
        revision,
        adapter=adapter,
        trainable=trainable,
        new_lora=new_lora,
        max_context=max_context,
    )
    return Policy(
        parent.model,
        parent.tokenizer,
        parent.device,
        max_context,
        runtime_filter=runtime_filter,
    )
