<!--
  Project:   dfe-engine
  File:      docs/data-plane/hunt-schedule-smoothing-evidence.md
  Purpose:   The tests and the load run behind hunt schedule smoothing
  License:   BUSL-1.1
  Copyright: (c) 2026 HYPERI PTY LIMITED
-->
<!-- doc-age: history -->

# Hunt schedule smoothing - how we know it works

Three readings, each proving one thing. None of them needs PB/day. The loop itself is in [hunt schedule smoothing](hunt-schedule-smoothing.md).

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

## What this does not prove

The size of the benefit at PB/day and the code 241 cliff under a real server memory limit. Those wait for a cycle at scale, and the beta label is what lets this ship without them.

One move per cycle across the fleet also means settling time grows with fleet size. 30 colliding hunts took about two hours at the 5 minute cycle, so a fleet of hundreds settles over days at the defaults.

The settling period that the maths section on the main page describes is not built: no setting or code reads it.
