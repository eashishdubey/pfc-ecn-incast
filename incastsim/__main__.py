"""Headroom CLI: python3 -m incastsim [gbps] [cable_m] [mtu_bytes]"""
import sys

from .headroom import HeadroomParams, format_breakdown, pfc_headroom

args = [float(a) for a in sys.argv[1:4]]
kw = dict(zip(("gbps", "cable_m", "mtu_bytes"), args))
if "mtu_bytes" in kw:
    kw["mtu_bytes"] = int(kw["mtu_bytes"])
print(format_breakdown(pfc_headroom(HeadroomParams(**kw))))
