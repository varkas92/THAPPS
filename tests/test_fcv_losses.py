"""Physical FCV open resistance must remain present during regulation."""
import unittest

import pandas as pd
import wntr

from thapps.hydraulics import (
    HydraulicStepper,
    epanet22_open_loss_head_m,
    move_fcv_open_losses_to_approach_pipes,
)
from thapps.inputs import sample_patterns


class FCVLossChecks(unittest.TestCase):
    def network(self):
        w = wntr.network.WaterNetworkModel()
        w.options.hydraulic.headloss = 'D-W'
        w.options.hydraulic.accuracy = 1e-8
        w.options.hydraulic.trials = 200
        w.add_reservoir('R1', base_head=1.)
        w.add_reservoir('R2', base_head=0.)
        w.add_junction('A', elevation=0.)
        w.add_junction('B', elevation=0.)
        w.add_pipe('IN', 'R1', 'A', length=.1, diameter=.02, roughness=1.5e-6, minor_loss=2.)
        w.add_valve('V', 'A', 'B', diameter=.01, valve_type='FCV', minor_loss=100., initial_setting=3/60000)
        w.add_pipe('OUT', 'B', 'R2', length=.1, diameter=.02, roughness=1.5e-6)
        return w

    def solve(self, w, settings):
        schedule = sample_patterns(pd.DataFrame([{'B': 0.}], index=[0]), 1, 0, note=None)
        with HydraulicStepper(w, schedule, detailed_status=True, numerical_length_scale=10) as step:
            return step.solve(settings)

    def test_active_request_cannot_remove_the_fixed_open_resistance(self):
        original = self.network()
        corrected, _ = move_fcv_open_losses_to_approach_pipes(original)
        state = self.solve(corrected, {'V': 3/60000})
        flow = state.link_flow_m3_s['V']
        self.assertLess(flow*60000, 2.2)
        self.assertNotEqual(state.link_status['V'], 'ACTIVE')
        self.assertGreaterEqual(1.+1e-5, epanet22_open_loss_head_m(flow, .01, 100.))
        self.assertEqual(original.get_link('V').minor_loss, 100.)

    def test_open_state_preserves_flow_and_exterior_heads_without_double_counting(self):
        original = self.network()
        original.get_link('V').initial_status = 'OPEN'
        corrected, _ = move_fcv_open_losses_to_approach_pipes(original)
        a, b = self.solve(original, {}), self.solve(corrected, {})
        self.assertAlmostEqual(a.link_flow_m3_s['V'], b.link_flow_m3_s['V'], delta=1e-9)
        for node in ('R1', 'B', 'R2'):
            self.assertAlmostEqual(a.node_head_m[node], b.node_head_m[node], delta=1e-5)

    def test_internal_diameter_conversion_is_exact_and_second_application_is_idempotent(self):
        original = self.network()
        corrected, rows = move_fcv_open_losses_to_approach_pipes(original)
        self.assertEqual(rows[0]['valve_internal_diameter_mm'], 10.)
        self.assertEqual(rows[0]['approach_internal_diameter_mm'], 20.)
        self.assertEqual(rows[0]['added_approach_K'], 1600.)
        self.assertEqual(corrected.get_link('IN').minor_loss, 1602.)
        self.assertEqual(corrected.get_link('V').minor_loss, 0.)
        for q in (0., .00002, .0001):
            self.assertAlmostEqual(
                epanet22_open_loss_head_m(q, .02, 1600.),
                epanet22_open_loss_head_m(flow_m3_s=q, internal_diameter_m=.01, loss_K=100.),
            )
        again, audit = move_fcv_open_losses_to_approach_pipes(corrected)
        self.assertFalse(audit)
        self.assertEqual(again.get_link('IN').minor_loss, 1602.)

    def test_branching_demand_and_emitter_cannot_be_silently_relocated(self):
        for kind in ('branch', 'demand', 'emitter'):
            w = self.network()
            if kind == 'branch':
                w.add_junction('C')
                w.add_pipe('EXTRA', 'A', 'C', length=1., diameter=.01, roughness=1e-6)
            elif kind == 'demand':
                w.get_node('A').demand_timeseries_list[0].base_value = .0001
            else:
                w.get_node('A').emitter_coefficient = .00001
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                move_fcv_open_losses_to_approach_pipes(w)
            self.assertEqual(w.get_link('V').minor_loss, 100.)


if __name__ == '__main__':
    unittest.main()
