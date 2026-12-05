"""Offline rankers and identity clustering for causal access graph examples."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, replace
from itertools import combinations
from typing import TYPE_CHECKING

import numpy as np
from numpy.typing import NDArray
from sklearn.cluster import KMeans
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.metrics import adjusted_rand_score
from sklearn.preprocessing import StandardScaler
from threadpoolctl import threadpool_limits

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from .features import Case

FloatArray = NDArray[np.float64]
IntArray = NDArray[np.int64]

CLASSES = ("normal", "rule", "behavior")
METHODS = ("rules", "tabular", "graph", "ablation")
EMBEDDING_WIDTH = 16
MESSAGE_WIDTH = 16
EPOCHS = 36
BATCH_SIZE = 128
LEARNING_RATE = 0.008


def _softmax(logits: FloatArray) -> FloatArray:
    exponentials = np.exp(logits - logits.max(axis=1, keepdims=True))
    return exponentials / exponentials.sum(axis=1, keepdims=True)


@dataclass(slots=True)
class NeighborhoodClassifier:
    """One typed message-passing layer followed by a supervised event readout."""

    center_scaler: StandardScaler
    neighbor_scaler: StandardScaler | None
    weights: dict[str, FloatArray]
    include_neighbors: bool

    def _pack(self, cases: Sequence[Case]) -> tuple[FloatArray, FloatArray, FloatArray]:
        center = self.center_scaler.transform([case.table for case in cases])
        width = self.weights["message"].shape[0]
        sizes = [len(case.neighbors) for case in cases] if self.include_neighbors else [0]
        neighbors = np.zeros((len(cases), max(sizes), width))
        mask = np.zeros(neighbors.shape[:2])
        if self.include_neighbors:
            for index, case in enumerate(cases):
                size = sizes[index]
                if size:
                    neighbors[index, :size] = case.neighbors
                    mask[index, :size] = 1.0 / size
            if self.neighbor_scaler is not None:
                observed = mask > 0
                if observed.any():
                    neighbors[observed] = self.neighbor_scaler.transform(neighbors[observed])
        return center, neighbors, mask

    def _forward(
        self, center: FloatArray, neighbors: FloatArray, mask: FloatArray
    ) -> tuple[FloatArray, FloatArray, FloatArray, FloatArray]:
        weights = self.weights
        flat_neighbors = neighbors.reshape(-1, neighbors.shape[2])
        messages = np.tanh(flat_neighbors @ weights["message"] + weights["message_bias"])
        messages = messages.reshape(*mask.shape, MESSAGE_WIDTH)
        pooled = np.einsum("bn,bnm->bm", mask, messages)
        embedding = np.tanh(
            center @ weights["center"] + pooled @ weights["fusion"] + weights["embedding_bias"]
        )
        return (
            messages,
            pooled,
            embedding,
            _softmax(embedding @ weights["output"] + weights["bias"]),
        )

    def _gradients(
        self,
        center: FloatArray,
        neighbors: FloatArray,
        mask: FloatArray,
        labels: IntArray,
        sample_weights: FloatArray,
    ) -> dict[str, FloatArray]:
        messages, pooled, embedding, probabilities = self._forward(center, neighbors, mask)
        loss_gradient = probabilities
        loss_gradient[np.arange(len(labels)), labels] -= 1.0
        loss_gradient *= (sample_weights / sample_weights.sum())[:, None]
        embedding_gradient = (loss_gradient @ self.weights["output"].T) * (1.0 - embedding**2)
        pooled_gradient = embedding_gradient @ self.weights["fusion"].T
        message_gradient = (
            mask[:, :, None] * pooled_gradient[:, None, :] * (1.0 - messages**2)
        ).reshape(-1, MESSAGE_WIDTH)
        flat_neighbors = neighbors.reshape(-1, neighbors.shape[2])
        return {
            "message": flat_neighbors.T @ message_gradient,
            "message_bias": message_gradient.sum(axis=0),
            "center": center.T @ embedding_gradient,
            "fusion": pooled.T @ embedding_gradient,
            "embedding_bias": embedding_gradient.sum(axis=0),
            "output": embedding.T @ loss_gradient,
            "bias": loss_gradient.sum(axis=0),
        }

    def infer(self, cases: Sequence[Case]) -> tuple[FloatArray, FloatArray]:
        if not cases:
            return np.empty((0, EMBEDDING_WIDTH)), np.empty((0, len(CLASSES)))
        center, neighbors, mask = self._pack(cases)
        _, _, embedding, probabilities = self._forward(center, neighbors, mask)
        return embedding, probabilities


def _fit_graph(
    cases: Sequence[Case],
    table: FloatArray,
    labels: IntArray,
    *,
    include_neighbors: bool,
    seed: int,
) -> NeighborhoodClassifier:
    rng = np.random.default_rng(seed)
    neighbor_rows = [neighbor for case in cases for neighbor in case.neighbors]
    neighbor_width = len(neighbor_rows[0]) if neighbor_rows else 1
    center_width = table.shape[1]
    weights = {
        "message": rng.normal(0.0, neighbor_width**-0.5, (neighbor_width, MESSAGE_WIDTH)),
        "message_bias": np.zeros(MESSAGE_WIDTH),
        "center": rng.normal(0.0, center_width**-0.5, (center_width, EMBEDDING_WIDTH)),
        "fusion": rng.normal(0.0, MESSAGE_WIDTH**-0.5, (MESSAGE_WIDTH, EMBEDDING_WIDTH)),
        "embedding_bias": np.zeros(EMBEDDING_WIDTH),
        "output": rng.normal(0.0, EMBEDDING_WIDTH**-0.5, (EMBEDDING_WIDTH, len(CLASSES))),
        "bias": np.zeros(len(CLASSES)),
    }
    neighbor_scaler = None
    if include_neighbors and neighbor_rows:
        neighbor_scaler = StandardScaler().fit(neighbor_rows)
    classifier = NeighborhoodClassifier(
        StandardScaler().fit(table),
        neighbor_scaler,
        weights,
        include_neighbors and bool(neighbor_rows),
    )
    center, neighbors, mask = classifier._pack(cases)
    sample_weights = (len(labels) / (len(CLASSES) * np.bincount(labels)))[labels]

    first_moments = {name: np.zeros_like(value) for name, value in weights.items()}
    second_moments = {name: np.zeros_like(value) for name, value in weights.items()}
    step = 0
    for _ in range(EPOCHS):
        order = rng.permutation(len(labels))
        for offset in range(0, len(labels), BATCH_SIZE):
            batch = order[offset : offset + BATCH_SIZE]
            gradients = classifier._gradients(
                center[batch], neighbors[batch], mask[batch], labels[batch], sample_weights[batch]
            )
            step += 1
            for name, gradient in gradients.items():
                first_moments[name] = 0.9 * first_moments[name] + 0.1 * gradient
                second_moments[name] = 0.999 * second_moments[name] + 0.001 * gradient**2
                mean = first_moments[name] / (1.0 - 0.9**step)
                second_moment = second_moments[name] / (1.0 - 0.999**step)
                weights[name] -= LEARNING_RATE * mean / (np.sqrt(second_moment) + 1e-8)
    return classifier


def _rule_scores(cases: Sequence[Case]) -> FloatArray:
    return np.array(
        [
            (
                float(case.rule.status == "violation"),
                case.behavior_score if case.rule.status == "allowed" else 0.0,
            )
            for case in cases
        ],
        dtype=float,
    ).reshape(-1, 2)


@dataclass(slots=True)
class AccessModels:
    tabular: HistGradientBoostingClassifier
    graph: NeighborhoodClassifier
    ablation: NeighborhoodClassifier

    def score(self, cases: Sequence[Case]) -> dict[str, FloatArray]:
        """Return [rule, behavior] ranks. Evidence sufficiency is checked by the caller."""
        if not cases:
            return {method: np.empty((0, 2)) for method in METHODS}
        with threadpool_limits(limits=1):
            return {
                "rules": _rule_scores(cases),
                "tabular": self.tabular.predict_proba([case.table for case in cases])[:, 1:],
                "graph": self.graph.infer(cases)[1][:, 1:],
                "ablation": self.ablation.infer(cases)[1][:, 1:],
            }

    def graph_scores_without_neighbors(self, cases: Sequence[Case]) -> FloatArray:
        """Score the same event inputs with graph messages zeroed in the fitted graph model."""
        with threadpool_limits(limits=1):
            without_messages = replace(self.graph, include_neighbors=False)
            return without_messages.infer(cases)[1][:, 1:]

    def representations(self, cases: Sequence[Case]) -> tuple[FloatArray, FloatArray]:
        """Return the event table and the graph encoder's event embeddings."""
        width = self.graph.center_scaler.n_features_in_
        with threadpool_limits(limits=1):
            return np.asarray([case.table for case in cases]).reshape(-1, width), self.graph.infer(
                cases
            )[0]


def fit_models(cases: Sequence[Case], labels: Sequence[str], *, seed: int = 1729) -> AccessModels:
    """Fit learning methods on labeled training cases supplied by the caller."""
    if len(cases) != len(labels) or set(labels) != set(CLASSES):
        raise ValueError(f"Aligned training labels must contain each of {CLASSES}.")
    target = np.asarray([CLASSES.index(label) for label in labels])
    table = np.asarray([case.table for case in cases], dtype=float)
    with threadpool_limits(limits=1):
        tabular = HistGradientBoostingClassifier(
            max_iter=70,
            max_leaf_nodes=15,
            min_samples_leaf=15,
            l2_regularization=0.5,
            early_stopping=False,
            class_weight="balanced",
            random_state=seed,
        ).fit(table, target)
        graph = _fit_graph(cases, table, target, include_neighbors=True, seed=seed)
        ablation = _fit_graph(cases, table, target, include_neighbors=False, seed=seed)
    return AccessModels(tabular, graph, ablation)


def _identity_vectors(matrix: FloatArray, groups: Sequence[list[int]]) -> FloatArray:
    """Summarize observed behavior using the mean and variation of each event feature."""
    return np.stack(
        [np.concatenate((matrix[rows].mean(axis=0), matrix[rows].std(axis=0))) for rows in groups]
    )


def cluster_profiles(
    bundle: AccessModels,
    cases: Sequence[Case],
    profiles: Mapping[str, str],
    *,
    n_clusters: int,
    seeds: Sequence[int],
) -> dict:
    """Cluster identities within each org and measure ARI to hidden profiles and across seeds."""
    if n_clusters < 2 or len(set(seeds)) < 2 or len(set(seeds)) != len(seeds):
        raise ValueError("Clustering needs at least two clusters and two distinct seeds.")
    visible = [case for case in cases if case.rule.status != "abstain"]
    table, embeddings = bundle.representations(visible)
    groups: dict[str, dict[str, list[int]]] = defaultdict(lambda: defaultdict(list))
    for index, case in enumerate(visible):
        groups[case.org_id][case.identity_id].append(index)

    results: dict[str, dict] = {}
    skipped: dict[str, str] = {}
    for org in sorted({case.org_id for case in cases}):
        identities = sorted(groups[org])
        if len(identities) < n_clusters:
            skipped[org] = f"Only {len(identities)} identities have sufficient evidence."
            continue
        members = [groups[org][identity] for identity in identities]
        result: dict = {
            "identities": len(identities),
            "observations": sum(map(len, members)),
        }
        with threadpool_limits(limits=1):
            for name, matrix in (("tabular", table), ("graph", embeddings)):
                vectors = StandardScaler().fit_transform(_identity_vectors(matrix, members))
                assignments = [
                    KMeans(n_clusters=n_clusters, n_init=1, random_state=seed).fit_predict(vectors)
                    for seed in seeds
                ]
                truth = [profiles[identity] for identity in identities]
                ari = [float(adjusted_rand_score(truth, assignment)) for assignment in assignments]
                stability = [
                    float(adjusted_rand_score(first, second))
                    for first, second in combinations(assignments, 2)
                ]
                result[name] = {
                    "ari": float(np.mean(ari)),
                    "stability": float(np.mean(stability)),
                    "ari_by_seed": dict(zip(seeds, ari, strict=True)),
                }
        results[org] = result

    means = {
        name: {
            metric: float(np.mean([result[name][metric] for result in results.values()]))
            if results
            else None
            for metric in ("ari", "stability")
        }
        for name in ("tabular", "graph")
    }
    return {
        "n_clusters": n_clusters,
        "seeds": list(seeds),
        "organizations": results,
        "skipped_organizations": skipped,
        "mean": means,
    }
