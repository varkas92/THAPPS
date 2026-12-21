"""Native hydraulic regression at the school S1 shower stop (Friday 10:10).

These are the recorded controller inputs in m³/s. Replaying three consecutive
hydraulic instants avoids a five-day thermal run. The whole demand pattern
and the actual EPANET network come from the distributed assessment inputs.
"""
import unittest
from pathlib import Path

import wntr

from examples.school import config
from thapps.hydraulics import HydraulicStepper
from thapps.inputs import load_network_properties, sample_patterns


BASIN = "TMV_B11"
GROUP = "TMV_LOCAL_6"
CENTRAL = "TMV_CENTRAL"
EVENT = 101400
INLETS = {
    EVENT - 1: {
        "TMV_LOCAL_2": (0.00021581286491626988, 0.00018418713508373013),
        "TMV_LOCAL_3": (0.00032350338276444584, 0.0002764966172355542),
        "TMV_LOCAL_4": (0.00010782141445493257, 9.217858554506744e-05),
        BASIN: (5.959027301038963e-05, 4.0409726989610376e-05),
        GROUP: (0.00024747724850666643, 0.0002121130245037232),
        CENTRAL: (0.0008398662604123305, 5.47486502299843e-05),
    },
    EVENT: {
        BASIN: (5.9605364055551326e-05, 4.039463594444868e-05),
        GROUP: (3.2080632852937695e-05, 2.752473120261363e-05),
        CENTRAL: (4.381212300780835e-05, 2.854543658858312e-06),
    },
    EVENT + 1: {
        BASIN: (5.963002257753765e-05, 4.0369977422462357e-05),
        GROUP: (3.2280421199551165e-05, 2.7349601377986483e-05),
        CENTRAL: (4.385255567817241e-05, 2.8141109884942576e-06),
    },
}
PUMP = {EVENT - 1: 0.0, EVENT: 1.458603381372897e-05, EVENT + 1: 1.43862454671155e-05}
PRIOR_OPEN = {
    "TMV_LOCAL_2": "VC_TMV_LOCAL_2", "TMV_LOCAL_3": "VC_TMV_LOCAL_3",
    "TMV_LOCAL_4": "VH_TMV_LOCAL_4", BASIN: "VH_" + BASIN,
    GROUP: "VC_" + GROUP, CENTRAL: "VH_" + CENTRAL,
}


def commands(step):
    ports = INLETS[step.time_s]
    settings = {
        name: ports.get(name[3:], (0.0, 0.0))[0 if name.startswith("VH_") else 1]
        for name in step.wn.valve_name_list
    }
    return settings, {"P_CIRC": PUMP[step.time_s]}


def school_stepper(start):
    folder = Path(config.SCHOOL) / "inputs" / "s1"
    network = wntr.network.WaterNetworkModel(str(folder / "network.inp"))
    inputs = load_network_properties(folder / "network_properties_assessment.xlsx")
    options = config.coupling_options("S1", True, inputs.patterns)
    network.options.hydraulic.accuracy = options.hydraulic_accuracy
    pattern = sample_patterns(inputs.patterns, 1, EVENT + 1, compact=True, note=None)
    step = HydraulicStepper(
        network, pattern, detailed_status=True,
        numerical_length_scale=options.hydraulic_length_scale,
        boundary_links=tuple(inputs.pipes.index[inputs.pipes.element_type == "boundary"]),
        zero_fcv_mode=options.zero_fcv_mode,
        failure_recovery=options.hydraulic_failure_recovery,
        max_restarts_per_step=options.hydraulic_max_restarts_per_step,
        isolated_reference=options.hydraulic_isolated_reference,
        recovery_order=options.hydraulic_recovery_order,
        reuse_circulation_reference=options.hydraulic_reuse_circulation_reference,
    )
    step.time_s = step._native_time_origin_s = start
    step.configure_single_regulated_tmvs(inputs.valves.supplies.to_dict())
    step._tmv_fcv_control.cached.update(PRIOR_OPEN)
    return step


class SchoolValveRecovery(unittest.TestCase):
    def assert_delivered(self, state):
        self.assertEqual(state.native_warning_code, 0)
        self.assertFalse(state.warnings)
        self.assertAlmostEqual(state.node_demand_m3_s["B11"] * 60000, 6, places=5)
        for mixer, flows in INLETS[state.time_s].items():
            for side, requested in zip(("VH_", "VC_"), flows):
                self.assertAlmostEqual(state.link_flow_m3_s[side + mixer] * 60000,
                                       requested * 60000, delta=0.0012)
        self.assertAlmostEqual(state.link_flow_m3_s["P_CIRC"] * 60000,
                               PUMP[state.time_s] * 60000, delta=0.0012)

    def test_recorded_b11_warning_and_one_warm_retry(self):
        # Initialise with the preceding free ports, then reproduce the
        # terminal warning. The full native iteration history is unavailable.
        with school_stepper(EVENT) as step:
            settings, pump = commands(step)
            step._tmv_open_ports = {n: PRIOR_OPEN[n] for n in (BASIN, GROUP, CENTRAL)}
            step.solve(settings, pump_requests_m3_s=pump)
            blocked = {BASIN: "VC_" + BASIN, GROUP: "VH_" + GROUP}
            previous = {BASIN: "VH_" + BASIN, GROUP: "VH_" + GROUP}
            step._tmv_open_ports = blocked
            warned = step.solve(settings, pump_requests_m3_s=pump)
            self.assertEqual(warned.native_warning_code, 5)
            self.assertIn("VH_TMV_B11", warned.native_warning_fcvs)
            for link, flow in (("VH_TMV_B11", 2.633608), ("VH_TMV_LOCAL_6", 0.982101),
                               ("P_CIRC", 1.817977)):
                self.assertAlmostEqual(warned.link_flow_m3_s[link] * 60000, flow, delta=0.0012)
            seen = {tuple(sorted(p.items())) for p in (previous, blocked)}
            state, plan, event = step._retry_warning5_inlet(warned, settings, pump, blocked, seen)
            self.assertEqual(state.time_s, EVENT)
            self.assertEqual(plan, previous)
            self.assertEqual(event["mixer"], BASIN)
            self.assertTrue(event["recovered"])
            self.assertEqual(step._tmv_fcv_control.statistics["warning5_retries"], 1)
            self.assert_delivered(state)

    def test_shower_stop_and_next_actual_report(self):
        # Solver builds can take different recovery paths. Check the actual
        # delivered state and time, independently of native iteration count.
        with school_stepper(EVENT - 1) as step:
            for sec in (EVENT - 1, EVENT, EVENT + 1):
                settings, pump = commands(step)
                state = step.solve_checked(settings, pump_requests_m3_s=pump)
                self.assertEqual(state.time_s, sec)
                if sec >= EVENT:
                    self.assert_delivered(state)
                    plan = state.tmv_fcv_control["open_ports"]
                    self.assertNotIn(CENTRAL, plan)
                    self.assertTrue(all(isinstance(p, str) for p in plan.values()))
                    self.assertEqual(state.link_status["VC_TMV_B11"], "ACTIVE")
                if sec < EVENT + 1:
                    self.assertEqual(step.advance(), 1)
            stats = step._tmv_fcv_control.statistics
            self.assertEqual(stats["unresolved_calls"], 0)
            self.assertLessEqual(stats["warning5_retries"], 1)
            self.assertLessEqual(step.maximum_restarts_at_one_time, step.max_restarts_per_step)


if __name__ == "__main__":
    unittest.main()
