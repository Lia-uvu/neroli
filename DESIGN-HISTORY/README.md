# Neroli Design History & Experiments

This folder archives past design iterations, rejected alternatives, and empirical notes. They explain how parts of Neroli evolved, **not** the current specification.

1. [v1: Event memory and vector-space clustering](design-v1.html) — original Card model, rolling freeze/refeed generation, and early vector-clustering experiments.
2. [v2: Leiden graph index and Midlayer](design-leiden-v2.html) — move from vector thresholds to a rebuildable graph index, entity resolution, recursive Leiden, and the first Midlayer design.
3. [Experiments and corpus audits](experiments-and-audits.md) — 2026-11-26 salience/LOO causal gain experiments and the Claude Code structural corpus audit behind `neroli-conversation-tree-v1`.
4. [Retired designs and postmortems](retired-designs.md) — interim designs later retired or reshaped after real-world trade-offs (starting with v20 → v22 curator pin notes).

For the current system, read [ARCHITECTURE.md](../ARCHITECTURE.md), [schema.md](../schema.md), [docs/conversation-tree-contract.md](../docs/conversation-tree-contract.md), code, and tests. Resolved runtime incident postmortems live in [../skills/ops/incidents-archive.md](../skills/ops/incidents-archive.md).
