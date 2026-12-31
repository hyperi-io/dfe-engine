<!--
  Project:   dfe-engine
  File:      docs/data-plane/hunt-schedule-smoothing-evidence.md
  Purpose:   The tests and the load run behind hunt schedule smoothing
  License:   BUSL-1.1
  Copyright: (c) 2026 HYPERI PTY LIMITED
-->
<!-- doc-age: history -->

# Hunt schedule smoothing - how we know it works

Four readings, each proving one thing. None of them needs PB/day. The loop itself is in [hunt schedule smoothing](hunt-schedule-smoothing.md).

## The maths, with no ClickHouse

The optimiser is handed fleets built to hurt: ten identical hunts stacked on one offset, random fleets, a fleet whose only legal moves swap a 2 for a 1. The tests check what the design claims:

- The total load never changes when an offset moves.
- Every accepted move lowers the objective and never raises it.
- No move leaves its bound or its step.
- Hysteresis holds a tiny gain, cool-down holds a hunt just moved, the memory cap holds a move that would stack memory.
- A hundred identical hunts move one per cycle and never herd.
- The stacked ten go from a peak 20 times the mean to twice the mean, the best the window allows and then the loop stops on its own.

## The scheduler on a real ClickHouse

Time is driven by a clock the test owns so nothing races a real second.

- On the simple schedule the table holds exactly the hash offsets, and choosing it again puts them back.
- Materialise keeps a learned offset for an unchanged hunt and drops it when the interval changes.
- Real hunt fires leave the archive rows the cost model reads, grouped per fire.
- A cycle moves one of two colliding hunts and leaves a hunt with no cost where it is.
- Two runners race for the lease and exactly one leads. The lease lasts a whole cycle so a second runner ticking seconds later does not run another.

## Real load

The run was on a shared 3-replica ClickHouse, on 2026-11-16. It had 30 hunts on 300, 900, 1800 and 3600 s intervals, 16 of them heavy GROUP BYs over 20 million rows. Their ids were picked so every hash offset landed in the same 30 s of its interval. The leveller stayed off for an hour, then on.

The gate is two numbers the leader itself emits, read from the archive and not from the model:

- With the leveller off, the busiest 30 s bucket held 12 hunt queries and their summed peak memory reached 8.1 GB.
- Over the next three hours with it on, the summed peak memory per hour fell to 6.5, then 5.0, then 3.3 GB.
- The busiest bucket fell to 9, 7 and 8 queries.
- The model's own flatness fell from 23.7 to 2.3 over 34 moves, each by its 10% step.

Memory is the one that tracks the model. The overlap count weighs a light hunt the same as a heavy one, so light hunts that barely move the objective can keep finishing together and hold it up while memory falls.

## At the memory limit

This run held one ClickHouse server to a fixed memory limit, on 2026-12-31. It had 96 rule hunts over four orgs and 12 heavy GROUP BYs over 1 to 24 hours of history, on 300 and 900 s intervals. Five runners shared them while 600 rows a second loaded into about 19 million held rows. Each schedule ran for the same time on the same stack.

| Memory limit, minutes a schedule | Hunts failed with code 241, simple / leveller | Peak memory in the busiest 30 s, GiB | Server peak, GiB | Flatness |
| --- | --- | --- | --- | --- |
| 1.8 GiB, 45 | 10 / 2 | 2.18 / 2.08 | 1.76 / 1.70 | 4.4 / 1.6 |
| 2.0 GiB, 30 | 2 / 1 | 2.09 / 1.99 | 1.69 / 1.48 | 4.9 / 1.9 |
| 2.4 GiB, 30 | 3 / 0 | 2.69 / 2.43 | 2.31 / 1.67 | 5.5 / 1.7 |

- Events planted for every hunt at known times were each found once, on both schedules at every limit. One runner was killed part way through each leveller run.
- The leveller reduces code 241 and can't rule it out. At 1.8 and 2.0 GiB a few hunts still failed and a later fire read the same window.
- One fire in the 1.8 GiB run was 12 s past its interval, on a hunt the leveller had not moved.
- The leveller ran a cycle every 10 s here. The default is 300 s, so a real fleet settles more slowly.

## What this does not prove

The size of the benefit at PB/day.

One move per cycle across the fleet also means settling time grows with fleet size. 30 colliding hunts took about two hours at the 5 minute cycle, so a fleet of hundreds settles over days at the defaults.

The settling period that the maths section on the main page describes is not built: no setting or code reads it.
