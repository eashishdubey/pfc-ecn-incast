import unittest

from incastsim import HeadroomParams, budget, pfc_headroom, quanta_to_ns, run
from incastsim.headroom import cell_inflation
from incastsim.sim import KiB, MiB

# Small, fast configuration that still overloads the buffer.
SMALL = dict(n_senders=8, incast_bytes=512 * KiB, buffer_bytes=2 * MiB, reserve_ports=8,
             incast_start_ns=10_000)


class HeadroomFormula(unittest.TestCase):
    def test_components_sum(self):
        b = pfc_headroom(HeadroomParams())
        self.assertAlmostEqual(b.wire_bytes, sum(b.components.values()))

    def test_closed_form(self):
        p = HeadroomParams(gbps=100, cable_m=100, mtu_bytes=4096, pfc_gen_ns=0, response_ns=0)
        # 2*MTU + pause frame + 12.5 B/ns * 2 * 500 ns
        self.assertAlmostEqual(pfc_headroom(p).wire_bytes, 2 * 4096 + 64 + 12.5 * 1000)

    def test_linear_in_cable_and_speed(self):
        h = lambda **kw: pfc_headroom(HeadroomParams(**kw)).wire_bytes
        d1 = h(cable_m=200) - h(cable_m=100)
        d2 = h(cable_m=300) - h(cable_m=200)
        self.assertAlmostEqual(d1, d2)
        self.assertGreater(h(gbps=400), 3.5 * (h(gbps=100) - 2 * 4096 - 64))

    def test_quanta(self):
        self.assertAlmostEqual(quanta_to_ns(1, 100), 5.12)

    def test_cells(self):
        self.assertEqual(cell_inflation(4096, None), 1.0)
        self.assertAlmostEqual(cell_inflation(257, 256), 512 / 257)

    def test_budget(self):
        bud = budget(16 * MiB, HeadroomParams(), ports=32, lossless_priorities=2)
        self.assertAlmostEqual(bud.reserved_bytes, 64 * pfc_headroom(HeadroomParams()).buffer_bytes)
        self.assertAlmostEqual(bud.reserved_bytes + bud.shared_bytes, 16 * MiB)


class Simulation(unittest.TestCase):
    def test_single_sender_is_line_rate(self):
        r = run(n_senders=1, victim_senders=(), incast_bytes=1 * MiB, incast_jitter_ns=0)
        self.assertTrue(r.completed)
        self.assertEqual((r.drops, r.xoff_events), (0, 0))
        ideal_us = 1 * MiB * 8 / 100 / 1000
        self.assertLess(r.incast_completion_us, ideal_us * 1.02)

    def test_pfc_is_lossless_and_headroom_bound_holds(self):
        for cable in (2, 100, 300):
            r = run(cable_m=cable, **SMALL)
            self.assertTrue(r.completed)
            self.assertEqual(r.drops, 0, cable)
            self.assertGreater(r.xoff_events, 0)
            self.assertLessEqual(r.max_headroom_used_kib * KiB, r.formula_headroom)

    def test_undersized_headroom_drops_but_recovers(self):
        r = run(cable_m=300, headroom_scale=0.5, **SMALL)
        self.assertGreater(r.drops, 0)
        self.assertGreater(r.retx_pkts, 0)
        self.assertTrue(r.completed)

    def test_lossy_drops_and_recovers(self):
        r = run(pfc=False, **SMALL)
        self.assertGreater(r.drops, 0)
        self.assertTrue(r.completed)
        self.assertEqual(len(r.fct_us), SMALL["n_senders"])

    def test_dcqcn_reduces_pauses_and_protects_victim(self):
        base = run(**SMALL)
        ecn = run(ecn=True, kmin_bytes=50 * KiB, kmax_bytes=200 * KiB, **SMALL)
        self.assertGreater(ecn.cnps, 0)
        self.assertLess(ecn.paused_us_victim_nic, base.paused_us_victim_nic)
        self.assertGreater(ecn.victim_gbps_during_incast, base.victim_gbps_during_incast)

    def test_dequeue_marking(self):
        kw = dict(ecn=True, kmin_bytes=50 * KiB, kmax_bytes=200 * KiB, **SMALL)
        r = run(ecn_mark_at="dequeue", **kw)
        self.assertTrue(r.completed)
        self.assertGreater(r.cnps, 0)
        with self.assertRaises(ValueError):
            run(ecn_mark_at="egress", **kw)

    def test_deterministic(self):
        a, b = run(ecn=True, **SMALL), run(ecn=True, **SMALL)
        self.assertEqual(a.summary(), b.summary())


if __name__ == "__main__":
    unittest.main()
