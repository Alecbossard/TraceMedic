"""Run the released decoder with paired profile prompts and unchanged tool validation."""

import time

import torch
import torch.nn.functional as F

from tracemedic.constrained_incidents.policy import Policy as ConstrainedPolicy
from tracemedic.constrained_incidents.policy import load_policy
from tracemedic.decision_incidents.preferences import PreferenceEnv
from tracemedic.rl_incidents.policy import MODEL_ID, REVISION
from tracemedic.structured_incidents.policy import StructuredEpisode


class PreferencePolicy(ConstrainedPolicy):
    @torch.no_grad()
    def rollout_many(self, scenarios, *, max_turns, seed, temperature=0.0):
        if temperature != 0.0 or max_turns < 1:
            raise ValueError("Preference evaluations use a positive cap and greedy decoding")
        self.model.eval()
        episodes = [StructuredEpisode(PreferenceEnv(case)) for case in scenarios]
        active = episodes
        started = time.perf_counter()
        for _ in range(max_turns):
            if not active:
                break
            before = time.perf_counter()
            inputs = [self.inputs(ep.env, ep.transcript) for ep in active]
            logits = self.logits(inputs)
            log_probs = F.log_softmax(logits, dim=-1).tolist()
            picks = logits.argmax(dim=-1).tolist()
            latency = (time.perf_counter() - before) * 1000
            for ep, prompt, indices, lps in zip(active, inputs, picks, log_probs, strict=True):
                self._act(ep, prompt, indices, lps, latency)
                ep.latency_s = time.perf_counter() - started
            active = [ep for ep in active if not ep.env.done]
        return episodes


def load_preference_policy(
    model_id=MODEL_ID,
    revision=REVISION,
    adapter=None,
    *,
    trainable=False,
    max_context=3072,
):
    old = load_policy(
        model_id, revision, adapter=adapter, trainable=trainable, max_context=max_context
    )
    return PreferencePolicy(old.model, old.tokenizer, old.device, max_context)
