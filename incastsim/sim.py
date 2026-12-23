"""Packet-level discrete-event model of storage incast through one shared-buffer switch.

Topology (single lossless priority, all links `link_gbps`, all cables `cable_m`):

    target 0 ──┐                       ┌── R  (client issuing a striped read)
    target 1 ──┤                       │
       ...     ├── [ shared-buffer ] ──┤
    target N-1 ┘       switch          └── V  (unrelated client: the "victim")

Every target sends `incast_bytes` to R at roughly the same moment, which is a striped
storage read. Targets listed in `victim_senders` also carry a long-lived flow to V. That
flow shares the target's NIC queue and the switch ingress port with the incast traffic,
but its egress port (V) is never congested. When PFC pauses that ingress port, the
victim flow stops too. That is head-of-line blocking.

What is modelled:
  * NIC: round-robin across flows, per-flow pacing at the DCQCN rate, PFC pause/resume
    with a configurable reaction time; a frame already on the wire always completes.
  * Switch: one shared buffer with per-ingress-port accounting. Dynamic-threshold XOFF
    (threshold = alpha * free shared buffer), XON hysteresis, and per-port headroom
    reserved for `reserve_ports` ports. Arrivals beyond headroom are dropped. Lossy mode
    instead uses a dynamic egress-queue threshold and drops.
  * ECN: RED-style marking on the egress queue (Kmin, Kmax, Pmax), at enqueue
    by default or at dequeue.
  * DCQCN (Zhu et al., SIGCOMM 2015): CNP pacing at the receiver, multiplicative
    decrease, alpha EWMA, timer-driven fast recovery, then additive and hyper increase.
  * Loss recovery: go-back-N. The receiver NAKs on a gap; a lost tail is recovered
    after `rto_ns`. Recovery is idealised: there are no spurious timeouts.

What is not modelled: multi-hop pause propagation, multiple priorities, PFC storms or
deadlock, ECMP, the DCQCN byte counter, and per-packet switch latency. See the README.
"""
from __future__ import annotations

import heapq
import math
import random
from collections import deque
from dataclasses import dataclass, field, asdict

from .headroom import HeadroomParams, pfc_headroom, PAUSE_FRAME_BYTES

KiB = 1024
MiB = 1024 * 1024
INF = float("inf")


@dataclass
class SimConfig:
    # topology
    n_senders: int = 32
    link_gbps: float = 100.0
    cable_m: float = 10.0
    ns_per_m: float = 5.0
    mtu_bytes: int = 4096
    # workload
    incast_bytes: int = 2 * MiB          # per target
    incast_start_ns: float = 50_000.0
    incast_jitter_ns: float = 2_000.0
    victim_senders: tuple = (0,)
    # switch buffer / PFC
    buffer_bytes: int = 16 * MiB
    reserve_ports: int = 32               # ports with headroom carved out
    lossless_priorities: int = 1
    pfc: bool = True
    headroom_bytes: float | None = None   # None -> analytical worst case
    headroom_scale: float = 1.0
    dt_alpha: float = 1 / 8               # ingress dynamic threshold (lossless)
    xon_offset_bytes: float | None = None  # None -> 2 * MTU
    pfc_gen_ns: float = 500.0
    response_ns: float = 1000.0
    pause_wait_ns: float | None = None    # None -> one MTU serialisation (worst case)
    # lossy mode
    egress_dt_alpha: float = 8.0
    # ECN / DCQCN
    ecn: bool = False
    kmin_bytes: float = 200 * KiB
    kmax_bytes: float = 800 * KiB
    pmax: float = 0.2
    ecn_mark_at: str = "enqueue"         # or "dequeue": the mark skips the queueing delay
    dcqcn_g: float = 1 / 256
    rate_ai_gbps: float = 0.5
    rate_hai_gbps: float = 5.0
    rate_timer_ns: float = 55_000.0
    alpha_timer_ns: float = 55_000.0
    cnp_interval_ns: float = 50_000.0
    fast_recovery_steps: int = 5
    min_rate_gbps: float = 0.1
    # loss recovery
    rto_ns: float = 500_000.0
    # run control
    max_time_ns: float = 100e6
    sample_ns: float = 5_000.0
    seed: int = 1

    # derived ---------------------------------------------------------------
    @property
    def prop_ns(self) -> float:
        return self.cable_m * self.ns_per_m

    def ser_ns(self, nbytes: float) -> float:
        return nbytes * 8.0 / self.link_gbps

    def headroom_params(self) -> HeadroomParams:
        return HeadroomParams(gbps=self.link_gbps, cable_m=self.cable_m,
                              mtu_bytes=self.mtu_bytes, ns_per_m=self.ns_per_m,
                              pfc_gen_ns=self.pfc_gen_ns, response_ns=self.response_ns)

    def formula_headroom(self) -> float:
        return pfc_headroom(self.headroom_params()).buffer_bytes

    def effective_headroom(self) -> float:
        base = self.headroom_bytes if self.headroom_bytes is not None else self.formula_headroom()
        return base * self.headroom_scale


class Packet:
    __slots__ = ("flow", "seq", "size", "ce", "port")

    def __init__(self, flow, seq, size, port):
        self.flow, self.seq, self.size, self.port, self.ce = flow, seq, size, port, False


class Flow:
    __slots__ = ("fid", "src", "dst", "size", "npkts", "start", "victim", "next_seq",
                 "next_tx", "rate", "target", "alpha", "inc_stage", "inc_gen",
                 "alpha_gen", "rcv_expected", "nak_for", "rto_gen", "done",
                 "last_cnp", "drops_pending", "retx", "rx_bytes", "cnps")

    def __init__(self, fid, src, dst, size, start, victim, line_gbps, mtu):
        self.fid, self.src, self.dst, self.size = fid, src, dst, size
        self.npkts = 10 ** 12 if victim else math.ceil(size / mtu)
        self.start, self.victim = start, victim
        self.next_seq = 0
        self.next_tx = start
        self.rate = self.target = line_gbps
        self.alpha = 1.0
        self.inc_stage = self.inc_gen = self.alpha_gen = 0
        self.rcv_expected = 0
        self.nak_for = -1
        self.rto_gen = 0
        self.done = None
        self.last_cnp = -INF
        self.drops_pending = 0
        self.retx = 0
        self.rx_bytes = 0
        self.cnps = 0


@dataclass
class SimResult:
    config: dict
    headroom_per_port: float
    formula_headroom: float
    completed: bool
    incast_completion_us: float
    fct_us: list
    drops: int
    retx_pkts: int
    xoff_events: int
    paused_us_total: float          # summed over all sender NICs
    paused_us_victim_nic: float
    max_egress_queue_kib: float
    max_headroom_used_kib: float
    ecn_marks: int
    cnps: int
    victim_gbps_during_incast: float
    incast_goodput_gbps: float
    series: dict = field(default_factory=dict)

    def summary(self) -> dict:
        d = asdict(self)
        d.pop("series"); d.pop("config"); d.pop("fct_us")
        return d


class _Engine:
    def __init__(self):
        self.now = 0.0
        self._q = []
        self._n = 0

    def at(self, t, fn, *args):
        heapq.heappush(self._q, (t, self._n, fn, args))
        self._n += 1


class SenderNIC:
    def __init__(self, sim, idx):
        self.sim, self.idx = sim, idx
        self.flows: list[Flow] = []
        self.rr = 0
        self.busy = False
        self.paused = False
        self.wake_at = INF
        self.paused_since = 0.0
        self.paused_total = 0.0

    def try_send(self):
        if self.busy or self.paused:
            return
        sim, eng = self.sim, self.sim.eng
        now = eng.now
        flows = self.flows
        n = len(flows)
        chosen, earliest = None, INF
        for k in range(n):
            f = flows[(self.rr + k) % n]
            if f.next_seq >= f.npkts:
                continue
            ready = max(f.next_tx, f.start)
            if ready <= now + 1e-9:
                chosen = f
                self.rr = (self.rr + k + 1) % n
                break
            earliest = min(earliest, ready)
        if chosen is None:
            if earliest < self.wake_at:
                self.wake_at = earliest
                eng.at(earliest, self._wake)
            return
        f = chosen
        cfg = sim.cfg
        seq = f.next_seq
        f.next_seq += 1
        size = cfg.mtu_bytes if f.victim else min(cfg.mtu_bytes, f.size - seq * cfg.mtu_bytes)
        pkt = Packet(f, seq, size, self.idx)
        ser = cfg.ser_ns(size)
        f.next_tx = now + size * 8.0 / f.rate
        self.busy = True
        eng.at(now + ser, self._tx_done)
        eng.at(now + ser + cfg.prop_ns, sim.switch.arrive, pkt)
        if f.next_seq == f.npkts:
            f.rto_gen += 1
            eng.at(now + cfg.rto_ns, sim.rto_check, f, f.rto_gen)

    def _wake(self):
        self.wake_at = INF
        self.try_send()

    def _tx_done(self):
        self.busy = False
        self.try_send()

    def set_paused(self, on: bool):
        now = self.sim.eng.now
        if on and not self.paused:
            self.paused = True
            self.paused_since = now
        elif not on and self.paused:
            self.paused = False
            self.paused_total += now - self.paused_since
            self.try_send()


class EgressPort:
    def __init__(self, sim, name):
        self.sim, self.name = sim, name
        self.q = deque()
        self.bytes = 0
        self.busy = False
        self.max_bytes = 0

    def enqueue(self, pkt):
        self.q.append(pkt)
        self.bytes += pkt.size
        if self.bytes > self.max_bytes:
            self.max_bytes = self.bytes
        if not self.busy:
            self._start()

    def _start(self):
        pkt = self.q.popleft()
        if self.sim.cfg.ecn and self.sim.cfg.ecn_mark_at == "dequeue":
            self.sim.switch.maybe_mark(pkt, self.bytes)
        self.busy = True
        self.sim.eng.at(self.sim.eng.now + self.sim.cfg.ser_ns(pkt.size), self._done, pkt)

    def _done(self, pkt):
        sim = self.sim
        self.bytes -= pkt.size
        sim.switch.release(pkt)
        sim.eng.at(sim.eng.now + sim.cfg.prop_ns, sim.receive, pkt)
        self.busy = False
        if self.q:
            self._start()


class Switch:
    def __init__(self, sim):
        cfg = sim.cfg
        if cfg.ecn_mark_at not in ("enqueue", "dequeue"):
            raise ValueError("ecn_mark_at must be 'enqueue' or 'dequeue'")
        self.sim, self.cfg = sim, cfg
        n = cfg.n_senders
        self.hr = cfg.effective_headroom() if cfg.pfc else 0.0
        reserved = self.hr * cfg.reserve_ports * cfg.lossless_priorities if cfg.pfc else 0.0
        if reserved >= cfg.buffer_bytes:
            raise ValueError("headroom reservation exceeds the whole buffer")
        self.shared_size = cfg.buffer_bytes - reserved
        self.shared_used = 0.0
        self.in_shared = [0.0] * n
        self.in_hr = [0.0] * n
        self.xoff = [False] * n
        self.xoff_events = 0
        self.max_hr_used = 0.0
        self.drops = 0
        self.ecn_marks = 0
        self.xon_offset = cfg.xon_offset_bytes if cfg.xon_offset_bytes is not None else 2 * cfg.mtu_bytes
        wait = cfg.pause_wait_ns if cfg.pause_wait_ns is not None else cfg.ser_ns(cfg.mtu_bytes)
        # time from XOFF/XON decision until the sender NIC acts on it
        self.pfc_delay = (cfg.pfc_gen_ns + wait + cfg.ser_ns(PAUSE_FRAME_BYTES)
                          + cfg.prop_ns + cfg.response_ns)
        self.egress = {"R": EgressPort(sim, "R"), "V": EgressPort(sim, "V")}
        self.rng = random.Random(cfg.seed * 7919 + 1)

    def threshold(self) -> float:
        return self.cfg.dt_alpha * (self.shared_size - self.shared_used)

    def arrive(self, pkt: Packet):
        cfg, p, size = self.cfg, pkt.port, pkt.size
        eg = self.egress[pkt.flow.dst]
        if cfg.pfc:
            if not self.xoff[p] and self.shared_used + size <= self.shared_size:
                self.in_shared[p] += size
                self.shared_used += size
                if self.in_shared[p] > self.threshold():
                    self._set_xoff(p, True)
            else:
                if not self.xoff[p]:
                    self._set_xoff(p, True)
                if self.in_hr[p] + size > self.hr:
                    self._drop(pkt)
                    return
                self.in_hr[p] += size
                if self.in_hr[p] > self.max_hr_used:
                    self.max_hr_used = self.in_hr[p]
        else:
            free = self.shared_size - self.shared_used
            if size > free or eg.bytes + size > cfg.egress_dt_alpha * free:
                self._drop(pkt)
                return
            self.in_shared[p] += size
            self.shared_used += size
        if cfg.ecn and cfg.ecn_mark_at == "enqueue":
            self.maybe_mark(pkt, eg.bytes)
        eg.enqueue(pkt)

    def maybe_mark(self, pkt: Packet, q: float):
        cfg = self.cfg
        if q > cfg.kmin_bytes:
            prob = 1.0 if q >= cfg.kmax_bytes else cfg.pmax * (q - cfg.kmin_bytes) / (cfg.kmax_bytes - cfg.kmin_bytes)
            if self.rng.random() < prob:
                pkt.ce = True
                self.ecn_marks += 1

    def release(self, pkt: Packet):
        p, size = pkt.port, pkt.size
        from_hr = min(size, self.in_hr[p])
        self.in_hr[p] -= from_hr
        rest = size - from_hr
        self.in_shared[p] -= rest
        self.shared_used -= rest
        if self.xoff[p] and self.in_hr[p] <= 0 and \
                self.in_shared[p] <= max(self.threshold() - self.xon_offset, 0.0):
            self._set_xoff(p, False)

    def _set_xoff(self, p: int, on: bool):
        self.xoff[p] = on
        if on:
            self.xoff_events += 1
        eng = self.sim.eng
        eng.at(eng.now + self.pfc_delay, self.sim.nics[p].set_paused, on)

    def _drop(self, pkt: Packet):
        self.drops += 1
        pkt.flow.drops_pending += 1


class Simulation:
    def __init__(self, cfg: SimConfig):
        self.cfg = cfg
        self.eng = _Engine()
        self.rng = random.Random(cfg.seed)
        self.nics = [SenderNIC(self, i) for i in range(cfg.n_senders)]
        self.switch = Switch(self)
        self.flows: list[Flow] = []
        self.incast: list[Flow] = []
        fid = 0
        for i in range(cfg.n_senders):
            if i in cfg.victim_senders:
                f = Flow(fid, i, "V", 0, 0.0, True, cfg.link_gbps, cfg.mtu_bytes)
                self.nics[i].flows.append(f); self.flows.append(f); fid += 1
            start = cfg.incast_start_ns + self.rng.uniform(0, cfg.incast_jitter_ns)
            f = Flow(fid, i, "R", cfg.incast_bytes, start, False, cfg.link_gbps, cfg.mtu_bytes)
            self.nics[i].flows.append(f); self.flows.append(f); self.incast.append(f); fid += 1
        self.remaining = len(self.incast)
        self.retx = 0
        self.cnps = 0
        self.victim_bytes_window = 0
        self.r_bytes = 0
        self.end_ns = None
        self.series = {"t_us": [], "r_queue_kib": [], "shared_used_kib": [],
                       "paused_nics": [], "victim_gbps": [], "incast_gbps": []}
        self._last_v = 0
        self._last_r = 0

    # control-plane delay for CNP / NAK: back over two links, never queued (high priority)
    @property
    def ctrl_delay(self) -> float:
        return 2 * (self.cfg.prop_ns + self.cfg.ser_ns(64))

    def receive(self, pkt: Packet):
        f, now, cfg = pkt.flow, self.eng.now, self.cfg
        if pkt.seq == f.rcv_expected:
            f.rcv_expected += 1
            f.rx_bytes += pkt.size
            if f.victim:
                if self.end_ns is None and now >= cfg.incast_start_ns:
                    self.victim_bytes_window += pkt.size
            else:
                self.r_bytes += pkt.size
                if f.rcv_expected == f.npkts:
                    f.done = now
                    self.remaining -= 1
                    if self.remaining == 0:
                        self.end_ns = now
        elif pkt.seq > f.rcv_expected and f.nak_for != f.rcv_expected:
            f.nak_for = f.rcv_expected
            self.eng.at(now + self.ctrl_delay, self._go_back, f, f.rcv_expected)
        if pkt.ce and cfg.ecn and now - f.last_cnp >= cfg.cnp_interval_ns:
            f.last_cnp = now
            f.cnps += 1
            self.cnps += 1
            self.eng.at(now + self.ctrl_delay, self._on_cnp, f)

    # ---- loss recovery ---------------------------------------------------
    def _go_back(self, f: Flow, seq: int):
        if f.next_seq > seq:
            self.retx += f.next_seq - seq
            f.next_seq = seq
            f.drops_pending = 0
            f.rto_gen += 1
            self.nics[f.src].try_send()

    def rto_check(self, f: Flow, gen: int):
        if gen == f.rto_gen and f.done is None and f.drops_pending:
            f.nak_for = -1
            self._go_back(f, f.rcv_expected)

    # ---- DCQCN reaction point -------------------------------------------
    def _on_cnp(self, f: Flow):
        cfg = self.cfg
        f.target = f.rate
        f.rate = max(f.rate * (1 - f.alpha / 2), cfg.min_rate_gbps)
        f.alpha = (1 - cfg.dcqcn_g) * f.alpha + cfg.dcqcn_g
        f.inc_stage = 0
        f.inc_gen += 1
        f.alpha_gen += 1
        self.eng.at(self.eng.now + cfg.rate_timer_ns, self._rate_timer, f, f.inc_gen)
        self.eng.at(self.eng.now + cfg.alpha_timer_ns, self._alpha_timer, f, f.alpha_gen)

    def _alpha_timer(self, f: Flow, gen: int):
        if gen != f.alpha_gen or f.done is not None or self.end_ns is not None:
            return
        f.alpha *= (1 - self.cfg.dcqcn_g)
        self.eng.at(self.eng.now + self.cfg.alpha_timer_ns, self._alpha_timer, f, gen)

    def _rate_timer(self, f: Flow, gen: int):
        cfg = self.cfg
        if gen != f.inc_gen or f.done is not None or self.end_ns is not None:
            return
        f.inc_stage += 1
        F = cfg.fast_recovery_steps
        if f.inc_stage > 2 * F:
            f.target += cfg.rate_hai_gbps * (f.inc_stage - 2 * F)
        elif f.inc_stage > F:
            f.target += cfg.rate_ai_gbps
        f.target = min(f.target, cfg.link_gbps)
        f.rate = min((f.rate + f.target) / 2, cfg.link_gbps)
        # re-pace the next packet at the new rate
        f.next_tx = min(f.next_tx, self.eng.now + cfg.ser_ns(cfg.mtu_bytes) * cfg.link_gbps / f.rate)
        self.nics[f.src].try_send()
        if f.rate < cfg.link_gbps - 1e-9:
            self.eng.at(self.eng.now + cfg.rate_timer_ns, self._rate_timer, f, gen)

    # ---- sampling ----------------------------------------------------------
    def _sample(self):
        cfg, s = self.cfg, self.series
        dt = cfg.sample_ns
        v = sum(f.rx_bytes for f in self.flows if f.victim)
        s["t_us"].append(self.eng.now / 1000)
        s["r_queue_kib"].append(self.switch.egress["R"].bytes / KiB)
        s["shared_used_kib"].append(self.switch.shared_used / KiB)
        s["paused_nics"].append(sum(1 for n in self.nics if n.paused))
        s["victim_gbps"].append((v - self._last_v) * 8 / dt)
        s["incast_gbps"].append((self.r_bytes - self._last_r) * 8 / dt)
        self._last_v, self._last_r = v, self.r_bytes
        if self.end_ns is None:
            self.eng.at(self.eng.now + dt, self._sample)

    # ---- run -----------------------------------------------------------------
    def run(self) -> SimResult:
        cfg, eng = self.cfg, self.eng
        for nic in self.nics:
            eng.at(0.0, nic.try_send)
        eng.at(0.0, self._sample)
        q = eng._q
        while q:
            t, _, fn, args = heapq.heappop(q)
            if t > cfg.max_time_ns or self.end_ns is not None:
                break
            eng.now = t
            fn(*args)
        end = self.end_ns if self.end_ns is not None else eng.now
        for nic in self.nics:
            if nic.paused:
                nic.paused_total += end - nic.paused_since
                nic.paused_since = end
        window = max(end - cfg.incast_start_ns, 1.0)
        fcts = [(f.done - f.start) / 1000 for f in self.incast if f.done is not None]
        victim_nics = [self.nics[i] for i in cfg.victim_senders if i < cfg.n_senders]
        return SimResult(
            config=asdict(cfg),
            headroom_per_port=self.switch.hr,
            formula_headroom=cfg.formula_headroom(),
            completed=self.end_ns is not None,
            incast_completion_us=(end - cfg.incast_start_ns) / 1000,
            fct_us=fcts,
            drops=self.switch.drops,
            retx_pkts=self.retx,
            xoff_events=self.switch.xoff_events,
            paused_us_total=sum(n.paused_total for n in self.nics) / 1000,
            paused_us_victim_nic=sum(n.paused_total for n in victim_nics) / 1000,
            max_egress_queue_kib=self.switch.egress["R"].max_bytes / KiB,
            max_headroom_used_kib=self.switch.max_hr_used / KiB,
            ecn_marks=self.switch.ecn_marks,
            cnps=self.cnps,
            victim_gbps_during_incast=self.victim_bytes_window * 8 / window,
            incast_goodput_gbps=cfg.incast_bytes * cfg.n_senders * 8 / window,
            series=self.series,
        )


def run(cfg: SimConfig | None = None, **overrides) -> SimResult:
    cfg = cfg or SimConfig()
    if overrides:
        cfg = SimConfig(**{**asdict(cfg), **overrides})
    return Simulation(cfg).run()
