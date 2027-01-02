<!--
  Project:   dfe-engine
  File:      docs/data-plane/hunt-schedule-smoothing.md
  Purpose:   Adaptive load-smoothing for rate (loop-query) hunts on ClickHouse
  License:   BUSL-1.1
  Copyright: (c) 2026 HYPERI PTY LIMITED
-->

# Hunt schedule smoothing

Hunts run on the simple schedule unless somebody chooses otherwise: each rate hunt fires at a fixed point inside its interval. The auto leveller, called smoothing below, moves those points to spread the load. The largest run had 108 hunts on five runners against one ClickHouse server at its memory limit ([how we know it works](hunt-schedule-smoothing-evidence.md)). It has not been run at PB/day.

On the simple schedule each rate hunt fires at an offset hashed from its id, within the first `hunts.phase_spread_fraction` of its interval (default 0.8, see [hunt-runner-scaling.md](hunt-runner-scaling.md#why-keda-and-a-worker-agree)). Every hunt query is tagged with a JSON `log_comment` naming the hunt and its fire, so ClickHouse attributes its cost to the hunt.

Rate hunts (`schedule.mode: rate`, the default) fire on fixed intervals. Left alone, the heavy ones stack into ClickHouse CPU and memory peaks. Smoothing learns what each hunt costs and drifts WHEN it fires, never how often, so the sum flattens over time. Anchored hunts and one-off monsters are meant to spike, so the loop leaves them alone.

Still design only: the ClickHouse `WORKLOAD 'hunts'` backstop and promoting a settled schedule into git. Auto-disable works on either schedule and is described in the [reference](hunt-schedule-smoothing-reference.md#auto-disable).

## Choosing the schedule

A platform admin changes it while the engine runs, with no restart, and it moves every org's hunts. Anyone who reads hunts sees the mode, how flat the load is and each hunt's next run.

| Where | How |
| --- | --- |
| Console | the **Schedule** button on the Hunts page |
| API | `GET` and `PUT /api/v1/governance/hunt-schedule`, `{"mode": "simple"}` or `{"mode": "auto_level"}`. `PUT` takes the `ETag` of the `GET` in `If-Match` |
| CLI | `dfe governance hunt-schedule get`, then `dfe governance hunt-schedule apply --mode auto_level --if-match '*'` |

`--if-match '*'` writes over whatever is stored, so read it first. The CLI doesn't print the `ETag`: use the API where another admin's change has to refuse yours. The `ETag` stands for the stored mode alone. It doesn't refuse a `PUT` over a change that waits on review, or over one made and then undone.

The choice is one audited commit to `governance/settings/hunts.yaml` in the deploy repo. In production with `DFE_ENGINE_GITOPS_MODE=team` it goes to a review branch, and nothing changes until that merges. A deployment with no deploy repo stays on the simple schedule.

The hunt runner reads the file from the checkout its hunts come from, so that checkout has to include `governance/settings/`. A runner that can't see the file keeps the simple schedule. A file that isn't YAML, holds no mapping or names no known mode gives the simple schedule too. Where the whole checkout is missing for a moment, as while it is swapped, or a read of the file is rejected, the reader keeps the mode it last read. A broken file or a rejected read is logged as an error, the `GET` says why in `mode_error` and a `PUT` writes the file even where the mode matches.

A switch loses no rows and stores no detection twice, though in the interval of the switch a hunt may run once more or once less. A change merged through review while no runner is up takes effect when KEDA next starts one on the old offsets, which publishes the new schedule.

## The picture

Hunts whose hash offsets land close together stack their cost pulses. The loop drifts them apart: same coverage, same freshness, no pile-up.

![Aggregate ClickHouse pressure P(b) per bucket across one hyperperiod H. Before smoothing three tall spikes stand over a low floor, peak over mean 4.6. After, the bars sit close to the mean, peak over mean 1.2.](images/hunt-smoothing-before-after.svg)

The one number to watch is `dfe_hunt_smoothing_flatness`, peak over mean, falling toward 1.0. What a hunt costs, the settings and the metrics are in the [settings and metrics reference](hunt-schedule-smoothing-reference.md).

## Why memory gets special treatment

CPU and memory fail differently. A CPU peak slows queries. A memory peak crosses the server limit and ClickHouse throws `MEMORY_LIMIT_EXCEEDED` (code 241) at whatever is allocating right then, so one spike fails many co-running queries, innocent ones included. A slope and a cliff.

![Left, CPU: p95 latency rises on a soft slope as load grows, so queries just slow down. Right, memory: query success stays flat until the server memory limit, then drops at once as code 241 fails many queries.](images/hunt-smoothing-cpu-vs-memory.svg)

So the loop weights both, and memory is also a hard constraint: no move may push any bucket's summed memory over the cap.

## How it works

1. The operator's interval is untouched. Only the offset into it moves.
2. Every hunt query carries a JSON `log_comment` naming the hunt and its fire. ClickHouse records that in `system.query_log`, and the `query_log_archive` view keeps it with the real cost columns.
3. One runner leads each cycle, through a lease in the schema lock table that lasts the whole cycle, so the fleet runs one cycle per window whichever runner wins. The leader:
   - reads every hunt's trailing cost from the archive
   - sums the pulses into a load curve over the hyperperiod
   - moves ONE hunt from a bucket above the mean by a bounded step, to the offset that lowers the objective most
   - keeps the move only if it lowers the variance of the curve by more than the hysteresis margin
   - leaves a hunt just moved to sit out a cool-down

   Ties between offsets break on the curve blurred 3, 7 and 15 buckets wide, which slopes toward a hole several buckets away, so a hunt stuck in a pack of alike hunts still walks out one step per cycle.
4. The new offset is written to `hunt_schedule`. The runner, the API's next-due and the KEDA due count all read that one table, so every reader agrees on the next fire.

## What a move touches

A move writes one row in `hunt_schedule` and touches nothing a running hunt holds: not its lease, not its watermark, not an operator's run-now. Every window starts at the last watermark, so coverage stays contiguous whatever the move. The cost is one odd window: moved later, the hunt runs one extra short window, moved earlier before its fire it runs one shorter window, moved earlier after its fire one longer window. A hunt mid-run finishes under its lease, and the lease check runs before any claim, so a move never double-runs a fire.

On the simple schedule nothing leads and every offset is the hash. Choosing the simple schedule again rewrites `hunt_schedule` back to the hash offsets.

## Derek's maths geek section

> With apologies for Derek's maths-geek section here. This is Derek's hand-written maths, scanned from his notebook and set in type, and the optimiser in `hunts/smoothing_model.py` is built from it.

### Setup

Index the rate hunts $i = 1, \dots, N$. Each has period $T_i$ (seconds) and a phase offset
$\varphi_i \in [0, T_i)$ - the free variable we control. The **hyperperiod** is
$H = \operatorname{lcm}(T_1, \dots, T_N)$. For the usual harmonic periods (300, 900, 3600 s) that is
just 3600 s. Discretise $H$ into $B$ buckets of width $\Delta = H / B$ (e.g. $\Delta = 30$ s). Within
$H$, hunt $i$ fires $H / T_i$ times, at bucket positions $\bigl\lfloor (\varphi_i + k T_i) / \Delta \bigr\rfloor \bmod B$ for
$k = 0, 1, \dots$.

From `system.query_log` (per hunt, p95) we learn a **cost pulse**: a duration $d_i$
buckets wide carrying a CPU magnitude $c_i$ and a peak-memory magnitude $m_i$. A fire at
offset $\varphi$ deposits that pulse across the $d_i$ buckets it covers (wrapping around $H$).

### Aggregate curves

For each bucket $b = 0, \dots, B-1$, summing every fire of every hunt that covers $b$:

$$
C(b) = \sum_i \sum_k c_i \cdot \mathbb{1}\bigl[\text{fire } (i,k) \text{ covers } b\bigr] \quad \text{(CPU)}
\qquad
M(b) = \sum_i \sum_k m_i \cdot \mathbb{1}\bigl[\text{fire } (i,k) \text{ covers } b\bigr] \quad \text{(memory)}
$$

```text
C = [0] * B
M = [0] * B
for each hunt i:
    for k in 0 .. H/T_i - 1:                      # every fire of hunt i in the hyperperiod
        first = floor((phi_i + k * T_i) / Delta)
        for j in 0 .. d_i - 1:                    # the d_i buckets the fire covers
            b = (first + j) mod B                 # wrap around H
            C[b] += c_i
            M[b] += m_i
```

Normalise each by cluster capacity: $\tilde{c}(b) = C(b) / C_{\text{cap}}$, $\tilde{m}(b) = M(b) / M_{\text{cap}}$.
The **composite pressure** in bucket $b$, with weights $w_c + w_m = 1$:

$$
P(b) = w_c \, \tilde{c}(b) + w_m \, \tilde{m}(b)
$$

```text
for b in 0 .. B-1:
    P[b] = w_c * C[b] / C_cap + w_m * M[b] / M_cap
```

### Objective

Minimise the sum of squares of the composite pressure over the hyperperiod:

$$
\begin{aligned}
\text{minimise} \quad & J(\varphi) = \sum_{b=0}^{B-1} P(b)^2 \\
\text{subject to} \quad & \varphi_i \in [0, T_i) \quad \text{for all } i && \text{(full-period slack)} \\
& M(b) \le M_{\text{cap}} \quad \text{for all } b && \text{(keep concurrent memory under the server limit)}
\end{aligned}
$$

```text
J(phi) = sum(P[b] ** 2 for b in 0 .. B-1)
a schedule phi is allowed only if
    0 <= phi_i < T_i   for every hunt i
    M[b] <= M_cap      for every bucket b
pick the allowed phi with the smallest J
```

**Why sum-of-squares is the flattening objective.** The total pressure
$T = \sum_b P(b)$ is *invariant* under phase changes - moving $\varphi_i$ only shifts where a
hunt's pulses land, not their total ($H$ is periodic, so pulses wrap, nothing falls
off the edge). Since

$$
\sum_b P(b)^2 = \frac{T^2}{B} + \sum_b \bigl(P(b) - \bar{P}\bigr)^2 = \text{const} + B \cdot \operatorname{Var}(P),
$$

```text
T     = sum(P)                  # the same for every phi
P_bar = T / B                   # the mean bucket
J     = T**2 / B + sum((P[b] - P_bar) ** 2 for b in 0 .. B-1)
      = const    + B * Var(P)   # the only part phi can change is the variance
```

minimising J is *exactly* minimising the variance of the load curve - i.e.
flattening it. And by Cauchy-Schwarz, $J \ge T^2/B$ with equality iff $P(b)$ is constant
(perfectly flat). This is the same objective the two source fields use (resource
smoothing's $\sum_t R_t^2$, and valley-filling's $\ell_2$-norm minimisation).

### The optimiser - damped, one-at-a-time water-filling

We do NOT globally re-solve (that thrashes and risks the herding "avalanche" the
demand-response literature warns of, where every load jumps to the same valley and
makes a new peak). Instead, each control cycle:

```text
1. Observe C, M from CH; refresh (c_i, m_i, d_i) from query_log p95.
2. Compute P(b) for the current φ.
3. b*  ← argmax_b P(b)                              (the current peak)
4. i*  ← the hunt firing into b* with the largest marginal term in J
5. φ*  ← the offset for i* that most reduces J (toward the deepest feasible
         trough), CLAMPED to a bounded step |φ* − φ_{i*}| ≤ Δφ_max, and
         rejecting any move with M(b) > M_cap in any bucket
6. If ΔJ < −θ (improves by more than the hysteresis margin): commit φ* for i*
7. Wait one cycle (let observation catch up); repeat.
```

Moving one hunt at a time, by a bounded step, with a hysteresis margin $\theta$ and a
per-hunt cool-down, is what makes it the gentle "drift" - and what prevents
oscillation and avalanche.

**Convergence.** Every accepted move strictly decreases $J$, and $J \ge 0$ is bounded
below, so $J$ converges monotonically. This is coordinate descent on $J$, and it reaches a
local minimum, which - as the resource-leveling heuristics find in practice - is
where nearly all the benefit lives (the first few moves kill the worst peaks).

### Settling and promotion

Let the effective (learned) schedule for hunt $i$ live in a gitcrud overlay separate
from the operator's committed def. Hunt $i$ is **settled** when no move has been
accepted for it in a window $\ge X$ (the settling period). On settling, if promotion is
enabled (default), commit the settled ($\varphi_i$, and any backed-off $T_i$ from the
runs-into-itself loop) *over* the operator's original values in git - with an audit
message - and clear $i$'s overlay entry. Future drift then starts from the settled
baseline. This keeps the committed config truthful (it reflects what actually runs
well, not the initial hash guess) and bounds overlay growth.

---

## Useful Links and References

- Resource smoothing (operations research / project scheduling): shift tasks
  within slack to flatten a resource histogram. The classic objective is the sum over t of R_t squared, via
  right/left-shift heuristics and MINSLK -
  [PMI](https://www.pmi.org/learning/library/time-constrained-approach-resource-leveling-1737).
- Valley-filling / demand response (smart grid): flatten aggregate demand by
  minimising the L2 norm. Decentralised water-filling one load at a time against a
  shared signal, with the avalanche caveat - this one is pretty cool, sometimes
  a side study pays off in places you least expect -
  [decentralised EV charging](https://arxiv.org/pdf/1710.05533),
  [survey](https://arxiv.org/pdf/1911.06500).
- Adaptive periodic spreading (systems): APIO spreads periodic I/O and extends
  the period under contention (our interval-backoff) -
  [APIO](https://www.mdpi.com/2079-9292/11/9/1318).
- ClickHouse-native workload / CPU-slot scheduling + concurrency/memory caps -
  the reactive backstop, not the arrival-time shaper -
  [CH docs](https://clickhouse.com/docs/operations/workload-scheduling).
