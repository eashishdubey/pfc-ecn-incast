"""Analytical PFC headroom model.

When a switch ingress queue for a lossless priority crosses its XOFF threshold,
the switch sends a PFC PAUSE upstream. Bytes keep arriving until the upstream
sender has seen the PAUSE, reacted to it, and finished the frame it was in the
middle of sending. Those in-flight bytes must fit in *headroom* reserved per
(ingress port, lossless priority). If they do not, the "lossless" class drops.

Worst case, with the sender transmitting at line rate C the whole time:

    t_wait   switch's egress toward the sender is busy with one max frame,
             so the PAUSE waits:                        MTU / C
    t_pause  PAUSE frame serialisation:                 64 B / C
    t_gen    switch-internal XOFF detection -> PAUSE scheduling
    t_prop   cable propagation, switch -> sender:       L * ns_per_m
    t_resp   sender MAC/NIC reaction time to PAUSE
    t_last   sender finishes the frame it already started: MTU / C
    t_prop   last bit of that frame travels back:       L * ns_per_m

    headroom = C * (sum of the above)
             = 2*MTU + 64 + C * (2*t_prop + t_gen + t_resp)

On top of that, shared-buffer ASICs store packets in fixed-size cells, so a
packet of size p consumes ceil(p / cell) * cell bytes. `cell_bytes` lets you
apply that inflation for a chosen packet size.

All delay parameters are explicit inputs because they are device-specific.
IEEE 802.3 Annex 31B expresses the reaction limit in pause quanta (512 bit
times); `quanta_to_ns` converts. Defaults here are round, illustrative numbers,
not any vendor's figures.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

PAUSE_FRAME_BYTES = 64
PAUSE_QUANTUM_BITS = 512


def quanta_to_ns(quanta: float, gbps: float) -> float:
    """Convert IEEE 802.3 pause quanta (512 bit times each) to nanoseconds."""
    return quanta * PAUSE_QUANTUM_BITS / gbps


def cell_inflation(packet_bytes: int, cell_bytes: int | None) -> float:
    """Buffer bytes consumed per wire byte for a packet stored in fixed cells."""
    if not cell_bytes:
        return 1.0
    return math.ceil(packet_bytes / cell_bytes) * cell_bytes / packet_bytes


@dataclass
class HeadroomParams:
    gbps: float = 100.0
    cable_m: float = 10.0
    mtu_bytes: int = 4096
    ns_per_m: float = 5.0          # ~4.9 ns/m in fibre, a bit less in copper DAC
    pfc_gen_ns: float = 500.0      # switch: threshold crossing -> PAUSE queued
    response_ns: float = 1000.0    # peer: PAUSE received -> stops starting frames
    cell_bytes: int | None = None  # e.g. 256 to model cell-based buffers
    cell_packet_bytes: int | None = None  # packet size to evaluate cell waste at


@dataclass
class HeadroomBreakdown:
    params: HeadroomParams
    components: dict = field(default_factory=dict)
    wire_bytes: float = 0.0
    buffer_bytes: float = 0.0

    @property
    def kib(self) -> float:
        return self.buffer_bytes / 1024


def pfc_headroom(p: HeadroomParams) -> HeadroomBreakdown:
    """Worst-case bytes that can arrive after XOFF, per port per lossless priority."""
    bytes_per_ns = p.gbps / 8.0
    t_prop = p.cable_m * p.ns_per_m
    comp = {
        "rx_frame_in_progress": float(p.mtu_bytes),
        "pause_frame": float(PAUSE_FRAME_BYTES),
        "pfc_generation": bytes_per_ns * p.pfc_gen_ns,
        "propagation_round_trip": bytes_per_ns * 2 * t_prop,
        "peer_response": bytes_per_ns * p.response_ns,
        "tx_frame_in_progress": float(p.mtu_bytes),
    }
    wire = sum(comp.values())
    infl = cell_inflation(p.cell_packet_bytes or p.mtu_bytes, p.cell_bytes)
    return HeadroomBreakdown(params=p, components=comp, wire_bytes=wire,
                             buffer_bytes=wire * infl)


@dataclass
class BufferBudget:
    total_bytes: float
    headroom_per_pg: float
    ports: int
    lossless_priorities: int

    @property
    def reserved_bytes(self) -> float:
        return self.headroom_per_pg * self.ports * self.lossless_priorities

    @property
    def shared_bytes(self) -> float:
        return max(self.total_bytes - self.reserved_bytes, 0.0)

    @property
    def reserved_fraction(self) -> float:
        return self.reserved_bytes / self.total_bytes


def budget(total_bytes: float, p: HeadroomParams, ports: int,
           lossless_priorities: int = 1) -> BufferBudget:
    return BufferBudget(total_bytes, pfc_headroom(p).buffer_bytes, ports,
                        lossless_priorities)


def format_breakdown(b: HeadroomBreakdown) -> str:
    p = b.params
    lines = [f"PFC headroom @ {p.gbps:g} Gb/s, {p.cable_m:g} m, MTU {p.mtu_bytes} B"]
    for k, v in b.components.items():
        lines.append(f"  {k:<24} {v:>10.0f} B")
    lines.append(f"  {'total (wire)':<24} {b.wire_bytes:>10.0f} B")
    if b.buffer_bytes != b.wire_bytes:
        lines.append(f"  {'total (cell-inflated)':<24} {b.buffer_bytes:>10.0f} B")
    return "\n".join(lines)

