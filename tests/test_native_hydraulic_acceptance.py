"""EPANET outcomes, rather than additional THAPPS tolerances, govern hydraulics."""
import unittest
from unittest.mock import patch

import pandas as pd

from tests.support.coupled_tmvs import hierarchical_case
from tests.support.hydraulic_steps import regulated_mixer_network as mixer
from thapps.coupled import CouplingOptions, run_coupled
from thapps.hydraulics import HydraulicConvergenceError, HydraulicStepper
from thapps.inputs import sample_patterns
from thapps.temperature import ThermalOptions
from thapps.tmv import FeasibilityIssues


class NativeHydraulicAcceptanceChecks(unittest.TestCase):
    def test_all_temperature_modes_keep_hydraulic_diagnostics_without_aborting(self):
        issues=FeasibilityIssues(['VH: insufficient differential head for requested port flow',
            'J: hydraulic mass balance not achieved', 'VC: requested port flow not achieved'],
            ['D: required fixture pressure not achieved'])
        for mode in ('endpoint','upstream_volume','interval_stream','upstream_hybrid'):
            with self.subTest(mode=mode):
                wn,inputs,props=hierarchical_case()
                options=CouplingOptions(tmv_temperature_mode=mode,stop_on_infeasible=True,
                    zero_fcv_mode='closed',tmv_fcv_control='single_regulated')
                with patch('thapps.coupled._feasibility',return_value=(issues,1e-4,0.,40.)):
                    run=run_coupled(wn,inputs,props,duration_s=1,time_step_s=1,note=None,
                        coupling_options=options,thermal_options=ThermalOptions(
                            radial=False,axial_conduction=False,axial_convection=False))
                self.assertEqual(run.summary['duration_s'],1)
                self.assertEqual(run.summary['thermal_transport_steps'],1)
                self.assertEqual(run.summary['hydraulic_acceptance'],'epanet')
                self.assertEqual(run.summary['status'], 'PASS_COUPLED')
                self.assertEqual(run.summary['extra_hydraulic_checks'], 'diagnostic_only')
                self.assertEqual(run.summary['hydraulic_restart_count'],0)
                self.assertEqual(run.summary['hydraulic_pressure_reference_count'],0)
                self.assertEqual(run.summary['hydraulic_diagnostic_examples'][0]['issues'],issues)

    def test_diagnostic_only_head_failure_never_changes_cached_inlet_selection(self):
        wn=mixer()
        schedule=sample_patterns(pd.DataFrame({'D':[6/60000]},index=[0]),1,0,note=None)
        with HydraulicStepper(wn,schedule,zero_fcv_mode='closed',detailed_status=True) as step:
            step.configure_single_regulated_tmvs({'M':('D',)})
            step._tmv_fcv_control.cached['M']='VC_M'
            state=step.solve_checked({'VH_M':3/60000,'VC_M':3/60000},
                feasibility=lambda s,v:(['VH_M: insufficient differential head for requested port flow'],0,0,40))
            self.assertEqual(state.tmv_fcv_control['open_ports'],{'M':'VC_M'})
            self.assertEqual(state.tmv_fcv_control['candidate_solves'],1)
            self.assertFalse(step.recovery_events)

    def test_native_inability_to_regulate_still_reselects_the_other_inlet(self):
        wn=mixer(hot_head=35,cold_head=40)
        schedule=sample_patterns(pd.DataFrame({'D':[6/60000]},index=[0]),1,0,note=None)
        with HydraulicStepper(wn,schedule,zero_fcv_mode='closed',detailed_status=True) as step:
            step.configure_single_regulated_tmvs({'M':('D',)})
            step._tmv_fcv_control.cached['M']='VC_M'
            state=step.solve_checked({'VH_M':3/60000,'VC_M':3/60000})
            self.assertEqual(state.tmv_fcv_control['open_ports'],{'M':'VH_M'})
            self.assertEqual(state.link_status['VC_M'],'ACTIVE')
            self.assertGreater(state.tmv_fcv_control['candidate_solves'],1)
            self.assertFalse(state.warnings)

    def test_native_error_is_not_hidden_by_diagnostic_only_policy(self):
        wn=mixer()
        schedule=sample_patterns(pd.DataFrame({'D':[6/60000]},index=[0]),1,0,note=None)
        error=HydraulicConvergenceError(0,110,{},'native report','native INP')
        with HydraulicStepper(wn,schedule,zero_fcv_mode='closed') as step, \
             patch.object(step,'solve',side_effect=error):
            with self.assertRaises(HydraulicConvergenceError) as caught:
                step.solve_checked({'VH_M':3/60000,'VC_M':3/60000},
                    feasibility=lambda s,v:([],0,0,40))
            self.assertEqual(caught.exception.native_code,110)


if __name__=='__main__':unittest.main()
