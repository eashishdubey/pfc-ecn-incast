# pfc-ecn-incast

**How much PFC headroom does a lossless RoCE fabric need, and what do PFC and ECN/DCQCN actually do during a storage incast?**

This is a small, dependency-free Python model with two parts:

1. **An analytical PFC headroom calculator.** It gives worst-case bytes in flight after XOFF as a function of link speed, cable length, MTU and device reaction times, and the share of a switch's shared buffer that headroom consumes.
2. **A packet-level discrete-event simulator.** A striped storage read (N targets → 1 client) passes through one shared-buffer switch. The switch has dynamic-threshold PFC, per-port headroom, RED-style ECN marking and DCQCN senders. One target also serves an unrelated client, the *victim*, which lets us measure PFC head-of-line blocking.

Everything is built from public literature: IEEE 802.1Qbb/802.3, the DCQCN paper and public dynamic-threshold work. All device parameters are explicit, round, illustrative numbers. None of them is a vendor or employer figure.

```bash
python3 -m unittest discover -s tests -t .   # 13 tests, < 1 s
python3 experiments/run_all.py               # all tables + figures, ~20 s
```

Python 3.9+, standard library only. Figures are generated as SVG.

---

## Key findings

The default setup is one 100 Gb/s switch with a 16 MiB shared buffer, headroom reserved for 32 ports, 10 m cables and 4 KiB frames. The workload is 32 targets each sending 2 MiB to one client (a 64 MiB read, ideally 5.37 ms at line rate). Full tables are in [`results/summary.md`](results/summary.md).

| Configuration | Read completion | Drops | Victim flow during the read | Victim's NIC paused |
|---|---|---|---|---|
| Lossy, no ECN | 9.16 ms | 85,503 | 94.8 Gb/s | 0 % |
| Lossy + DCQCN | 8.24 ms | 6,265 | 96.3 Gb/s | 0 % |
| **PFC only** | **5.37 ms** (ideal) | 0 | **19.9 Gb/s** | 77 % |
| **PFC + DCQCN** | 7.42 ms (+38 %) | 0 | **93.8 Gb/s** | 4 % |

1. **Without PFC, an incast at this scale is a retransmission storm.** Go-back-N turns 16k packets into roughly 97k retransmissions, and the read takes 1.7× longer. DCQCN alone does not fix it, because it cannot react inside the first round trip of a 32:1 burst.
2. **PFC alone gives perfect goodput, and someone else pays for it.** The link to the client stays 100 % busy, but every target's ingress port spends about 77 % of the read paused. That includes the port carrying the victim flow to an idle client. While target 0 is still sending its share of the read, the victim gets about 4 Gb/s, against a fair NIC share of 50. The 19.9 Gb/s in the table averages in the last 0.9 ms, when target 0 has finished and the victim has the NIC to itself. That is head-of-line blocking in one hop. Across more hops it becomes congestion spreading.
3. **DCQCN keeps the victim at about 94 Gb/s** and cuts pause events 6× (1312 → 201), but the read takes 38–47 % longer across 10 seeds. The 13 MiB queue built in the first ~100 µs stays above Kmax while it drains, so senders keep being told to slow down after they already have. They over-react and the link idles (see the incast-rate figure). Part of this is a stale signal: marking packets as they *leave* the queue instead of as they enter removes about 40 % of the extra time (E7). The rest remains even with an undelayed mark.
4. **The headroom formula holds, with little slack.** Over 3 / 100 / 300 m cables, the simulator's observed peak headroom use is 90 / 93 / 95 % of the analytical worst case. At 0.9× the formula, the "lossless" class drops packets on 100 m and 300 m links (not at 3 m), and read completion more than doubles from go-back-N. At 1.0× and above there are zero drops.
5. **ECN must fire well before XOFF.** With Kmin at or below 256 KiB the victim gets about 94 Gb/s. With Kmin at 4 MiB or more, PFC wins the race and the victim falls back to PFC-only behaviour (38 → 20 Gb/s).
6. **Headroom is a buffer tax that scales with speed × distance × ports × lossless classes.** It costs 5 % of a 16 MiB 32×100G switch on 3 m cables, but **44.5 %** of a 64 MiB 64×400G switch with 300 m cables and two lossless priorities. That is buffer no longer available to absorb the next incast.
7. **A very early XOFF recovers most of the lost time, at the victim's expense.** Dropping the dynamic-threshold α from 1/8 to 1/512 shrinks the peak queue from 12.9 to 1.7 MiB. PFC + DCQCN then completes within 2–8 % of ideal across 10 seeds, while the victim falls from 94 to 80 Gb/s. The shallower queue triggers a third as many rate cuts (about 840 CNPs instead of 2,500). Intermediate settings (1/32, 1/128) do not help.

### Figures

| | |
|---|---|
| ![queue](figures/e2_queue.svg) | ![victim](figures/e2_victim.svg) |
| ![incast rate](figures/e2_incast_rate.svg) | ![paused](figures/e2_paused.svg) |
| ![headroom](figures/e1_headroom_vs_cable.svg) | ![headroom drops](figures/e4_headroom_drops.svg) |
| ![kmin](figures/e5_kmin_victim.svg) | ![alpha](figures/e6_alpha_completion.svg) |
| ![fan-in victim](figures/e3_fanin_victim.svg) | ![fan-in completion](figures/e3_fanin_completion.svg) |

---

## Part 1: PFC headroom

After the switch decides to pause an ingress port, bytes keep arriving until the sender has *seen* and *acted on* the PAUSE. With the sender at line rate *C* throughout, the worst-case sequence is:

| Step | Time |
|---|---|
| Switch's egress toward the sender is busy with one max frame, so PAUSE waits | MTU / C |
| PAUSE frame serialisation | 64 B / C |
| Switch-internal XOFF detection → PAUSE scheduled | t_gen |
| Propagation to the sender | L · 5 ns/m |
| Sender reaction (IEEE 802.3 Annex 31B bounds this in pause quanta) | t_resp |
| Sender finishes the frame it already started | MTU / C |
| That frame's last bit propagates back | L · 5 ns/m |

```
headroom = 2·MTU + 64 B + C · (2·t_prop + t_gen + t_resp)        [× cell inflation]
```

At 100 G with 10 m cables this is 27.6 KiB; at 400 G with 100 m it is 130 KiB. The cable term is the only one that grows with distance, and every term except the two MTUs and the PAUSE frame grows with speed. See [`incastsim/headroom.py`](incastsim/headroom.py), or run `python3 -m incastsim 400 100` (Gb/s, metres, optional MTU).

Defaults are `t_gen = 500 ns` and `t_resp = 1 µs`. These are deliberately round, illustrative numbers. Real values come from the switch ASIC and NIC datasheets, and they dominate the result at short cable lengths. `quanta_to_ns()` converts 802.3 pause quanta (512 bit times) to nanoseconds.

## Part 2: the simulator

```
target 0 ──┐ (also carries a long flow to V)
target 1 ──┤                       ┌── R  client doing the striped read
   ...     ├── [ shared buffer ] ──┤
target N-1 ┘        switch         └── V  victim client (never congested)
```

- **Switch buffer.** Shared pool = total − (headroom × reserved ports × lossless priorities). Accounting is per ingress port.
  - XOFF fires when a port's shared usage exceeds `α · free shared buffer` (dynamic threshold).
  - After that, arrivals land in that port's headroom, and anything beyond headroom is dropped.
  - XON fires once headroom has drained and usage is `2·MTU` below the threshold.
  - PAUSE and RESUME take `t_gen + MTU/C + 64B/C + t_prop + t_resp` to take effect at the NIC.
- **Lossy mode.** No headroom is reserved. Drops are governed by a dynamic egress threshold (α = 8).
- **ECN.** RED on the instantaneous egress queue, at enqueue by default or at dequeue (Kmin 200 KiB, Kmax 800 KiB, Pmax 0.2).
- **DCQCN reaction point.** α starts at 1, g = 1/256, one CNP per flow per 50 µs, multiplicative decrease, and 55 µs timers for α decay. Rate increase runs 5 fast-recovery steps, then additive increase (0.5 Gb/s), then hyper increase. CNPs travel on an unqueued high-priority path.
- **NIC.** Round-robin across flows, with per-flow pacing at the DCQCN rate. A frame already on the wire always completes.
- **Loss recovery.** Go-back-N. The receiver NAKs on a sequence gap; a lost tail is recovered after a 500 µs RTO. Recovery is idealised, so there are no spurious timeouts.
- **Determinism.** A fixed seed gives identical results on every run (tested).

### Limitations (read before quoting numbers)

- **One switch, one lossless priority.** There is no multi-hop pause propagation, PFC storm, PFC deadlock or ECMP. HoL blocking is shown at a single hop only.
- **DCQCN is timer-driven only** (no byte counter) and **untuned**. The over-reaction in finding 3 depends strongly on parameters, as E5–E7 show, so treat it as this model's behaviour, not a measurement of real NICs.
- **The simulator and the formula share the same delay model.** E4 validates the *bookkeeping*: no bytes arrive that the formula did not count, and the bound is nearly tight. It does not validate the delay constants. Those need hardware or datasheet numbers.
- **The victim's fair share is about 50 Gb/s, not 100,** while its NIC round-robins with that target's own incast flow. It rises to 100 once that flow finishes or is slowed by DCQCN.
- **E2–E6 use one random seed.** Only E7 reports a spread, so small differences between neighbouring points elsewhere are not meaningful.
- **This is a toy-scale model.** Use it for intuition and for reasoning about trade-offs, not for capacity planning.

## Repository layout

```
incastsim/headroom.py   analytical headroom + buffer budget
incastsim/sim.py        discrete-event simulator (switch, NICs, DCQCN, go-back-N)
incastsim/svgplot.py    tiny SVG line charts (light/dark)
experiments/run_all.py  E1–E7 → results/*.csv, results/summary.md, figures/*.svg
tests/test_model.py     formula identities, losslessness, headroom bound, determinism
```

## What I would do next

- Port the event loop to C++ and add a second tier (leaf–spine) to show pause propagation, congestion spreading and the cyclic-buffer-dependency deadlock.
- Add the companion study: **ECMP vs. packet spraying** for the same storage traffic, covering flow-hash collisions vs. reordering cost.
- Compare DCQCN with delay- and INT-based control (Swift- and HPCC-style).
- Cross-check the single-switch results against an ns-3 RDMA model.

## References (all public)

- IEEE 802.1Qbb, *Priority-based Flow Control*; IEEE 802.3 Annex 31B, *MAC Control PAUSE operation*.
- Y. Zhu et al., *Congestion Control for Large-Scale RDMA Deployments* (DCQCN), SIGCOMM 2015.
- C. Guo et al., *RDMA over Commodity Ethernet at Scale*, SIGCOMM 2016.
- R. Mittal et al., *Revisiting Network Support for RDMA* (IRN), SIGCOMM 2018.
- Y. Li et al., *HPCC: High Precision Congestion Control*, SIGCOMM 2019.
- A. K. Choudhury, E. L. Hahne, *Dynamic Queue Length Thresholds for Shared-Memory Packet Switches*, IEEE/ACM ToN 1998.

## License

MIT. See [LICENSE](LICENSE).
