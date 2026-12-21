"""Interpret accepted native results without solves, optimization or rejection."""
import unittest
from copy import deepcopy
from unittest.mock import patch

import pandas as pd
import wntr

from thapps.indicators import HISTORY, IndicatorTracker
from thapps.temperature import (
    SimulationContext,
    ThermalOptions,
    TransportOptions,
    advance_thermal_interval,
    clean_transport_flows,
    init_heat_tracking,
    initialise_temperature,
    preview_advection,
)


def context(initial=6):
    wn=wntr.network.WaterNetworkModel();wn.options.hydraulic.headloss='D-W'
    wn.add_reservoir('SOURCE',base_head=40,coordinates=(-1,0))
    for n,x in [('J',0),('K',1),('OUT',2)]:wn.add_junction(n,elevation=0,coordinates=(x,0))
    rows=[]
    for n,a,b,kind,t in [('BOUNDARY','SOURCE','J','boundary',6),('A','J','K','pipe',initial),('B','K','OUT','pipe',initial)]:
        wn.add_pipe(n,a,b,length=1,diameter=.02,roughness=1.5e-6)
        rows.append(dict(ID=n,room_T_C=20.,initial_T_C=t,pipe_material='cu',e_pipe_m=.001,k_insulator_W_mK=.036,
            e_insulator_m=.02,k_wall_W_mK=0.,z_wall_m=0.,element_type=kind,heater_T_C=None,source_T_C=6.))
    constants=dict(w_rho=1000.,w_cp=4180.,w_k=.6,w_mu=.001,w_beta=.0002,cu_rho=8900.,cu_cp=385.,cu_k=390.,a_rho=1.2,a_cp=1000.,a_k=.026,a_mu=.000018)
    props={n:lambda t,v=v:v for n,v in constants.items()}
    ctx=SimulationContext(wn,pd.DataFrame(rows).set_index('ID',drop=False),100,1,props,.00025,init_heat_tracking(wn.link_name_list),6.,
        thermal_options=ThermalOptions(radial=False,axial_conduction=False,axial_convection=False,internal_axial_conduction=False,internal_axial_convection=False))
    initialise_temperature(ctx);return ctx


def indicator_options(ctx):
    return dict(wall_cardinal_C=[15.,38.5,45.],bulk_cardinal_C=[15.,38.5,45.],
        inactivation=dict(temperature_C=[50.,55.,60.,70.],log10_per_s=[4/(825*60),4/(50*60),4/(5*60),4/(.61*60)],above_range='cap'),
        domains={n:'cold_water_distribution' for n in ['A','B']},reset_outlets={})


def two_sources(cv=True):
    wn=wntr.network.WaterNetworkModel()
    wn.add_reservoir('COLD',base_head=40);wn.add_reservoir('HOT',base_head=40)
    wn.add_junction('USE',elevation=0)
    wn.add_pipe('FEED','COLD','USE',length=1,diameter=.02,roughness=1e-6)
    wn.add_pipe('ONE_WAY','HOT','USE',length=1,diameter=.02,roughness=1e-6,check_valve=cv)
    return wn


class DirectionalTransportChecks(unittest.TestCase):
    def test_only_forbidden_flow_changes_native_map_and_feed_are_untouched(self):
        wn=two_sources();q=6/60000;r=.146/60000
        raw=dict(FEED=q+r,ONE_WAY=-r);saved=raw.copy()
        actual,_=clean_transport_flows(wn,raw,TransportOptions(),demands_m3_s={'USE':q})
        self.assertEqual(raw,saved);self.assertEqual(actual['ONE_WAY'],0.)
        self.assertEqual(actual['FEED'],raw['FEED'])
        self.assertFalse(actual.guard_diagnostics['other_link_flows_adjusted'])

    def test_ordinary_reverse_flow_remains_valid(self):
        wn=two_sources(cv=False);raw=dict(FEED=6.146/60000,ONE_WAY=-.146/60000)
        actual,_=clean_transport_flows(wn,raw,TransportOptions(),demands_m3_s={'USE':6/60000})
        self.assertEqual(actual,raw);self.assertFalse(actual.guard_diagnostics['corrected'])

    def test_pump_is_one_way_without_redistributing_other_flow(self):
        wn=two_sources(cv=False);wn.remove_link('ONE_WAY')
        wn.add_pump('P','HOT','USE',pump_type='POWER',pump_parameter=1.)
        actual,_=clean_transport_flows(wn,dict(FEED=6.1/60000,P=-.1/60000),TransportOptions(),demands_m3_s={'USE':6/60000})
        self.assertEqual(actual['P'],0.);self.assertEqual(actual['FEED'],6.1/60000)

    def test_ordinary_signed_feed_is_never_reversed_to_force_a_balance(self):
        wn=two_sources();q=.003/60000
        actual,_=clean_transport_flows(wn,dict(FEED=-q,ONE_WAY=-q),TransportOptions(),demands_m3_s={'USE':q})
        self.assertEqual(actual['ONE_WAY'],0.);self.assertEqual(actual['FEED'],-q)

    def test_multiple_reverse_CVs_leave_independent_paths_unchanged(self):
        wn=two_sources();wn.add_reservoir('HOT2',base_head=40)
        wn.add_pipe('CV2','HOT2','USE',length=1,diameter=.02,roughness=1e-6,check_valve=True)
        wn.add_reservoir('OTHER',base_head=40);wn.add_junction('TINY',elevation=0)
        wn.add_pipe('SMALL','OTHER','TINY',length=1,diameter=.02,roughness=1e-6)
        raw=dict(FEED=6.2/60000,ONE_WAY=-.1/60000,CV2=-.1/60000,SMALL=1e-6)
        actual,_=clean_transport_flows(wn,raw,TransportOptions(),demands_m3_s={'USE':6/60000})
        self.assertEqual(actual['ONE_WAY'],0);self.assertEqual(actual['CV2'],0)
        self.assertEqual(actual['FEED'],raw['FEED']);self.assertEqual(actual['SMALL'],raw['SMALL'])

    def test_existing_magnitude_cutoff_is_unchanged(self):
        wn=two_sources(cv=False);options=TransportOptions()
        raw=dict(FEED=options.zero_flow_tolerance_m3_s*.99,ONE_WAY=-options.zero_flow_tolerance_m3_s*1.01)
        actual,_=clean_transport_flows(wn,raw,options)
        self.assertEqual(actual['FEED'],0);self.assertEqual(actual['ONE_WAY'],raw['ONE_WAY'])

    def test_changed_demands_do_not_change_native_flow_interpretation(self):
        wn=two_sources();raw=dict(FEED=6.1/60000,ONE_WAY=-.1/60000)
        first,_=clean_transport_flows(wn,raw,TransportOptions(),demands_m3_s={'USE':6/60000})
        second,_=clean_transport_flows(wn,raw,TransportOptions(),demands_m3_s={'USE':5/60000})
        self.assertEqual(first,second);self.assertEqual(second['FEED'],raw['FEED'])

    def test_no_new_path_is_created_when_all_native_feeds_are_zero(self):
        actual,_=clean_transport_flows(two_sources(),dict(FEED=0.,ONE_WAY=-6/60000),TransportOptions(),demands_m3_s={'USE':6/60000})
        self.assertEqual(actual,dict(FEED=0.,ONE_WAY=0.))

    def test_filter_and_transport_never_call_optimizer_or_hydraulic_solver(self):
        ctx=context();ctx.wn.get_link('A').check_valve=True
        raw=dict(BOUNDARY=0.,A=-.146/60000,B=0.)
        with patch('scipy.optimize.linprog',side_effect=AssertionError('No optimization allowed')), \
             patch('thapps.hydraulics.HydraulicStepper.solve',side_effect=AssertionError('No new hydraulic solve allowed')):
            for _ in range(10):
                advance_thermal_interval(ctx,raw,{},1.)
        stats=ctx.transport_check_valve_guard
        self.assertEqual(stats['reconciliation_solver']['calls'],0)
        self.assertEqual(stats['additional_hydraulic_solves'],0)

    def test_residual_is_diagnostic_only_for_both_transport_backends(self):
        for method in ['sequential','residence_reference']:
            ctx=context();ctx.wn.get_link('A').check_valve=True
            raw=dict(BOUNDARY=-.146/60000,A=-.146/60000,B=-.146/60000)
            result=advance_thermal_interval(ctx,raw,{},1.,options=TransportOptions(advection_method=method))
            self.assertGreater(result.maximum_node_flow_imbalance_m3_s,0.)
            for _,pipe in ctx.wn.pipes():
                if pipe.thermal_kind=='pipe':
                    self.assertAlmostEqual(sum(p['volume'] for p in pipe.packages),pipe.volume,places=14)
                    self.assertAlmostEqual(pipe.temperature,6.,places=12)

    def test_no_history_or_age_crosses_CV_and_previews_do_not_count(self):
        ctx=context();wn=ctx.wn;wn.get_link('A').check_valve=True
        ctx.indicators=IndicatorTracker(ctx,indicator_options(ctx))
        b=wn.get_link('B');b.packages[0][HISTORY]=((3600.,7200.,3.,5.),);b.packages[0]['water_age_s']=900.
        raw=dict.fromkeys(wn.link_name_list,-.146/60000)
        before=deepcopy(b.packages)
        preview_advection(ctx,raw,{},1,nodes=['J','K'],prepare=True)
        self.assertEqual(before,b.packages);self.assertFalse(hasattr(ctx,'transport_check_valve_guard'))
        advance_thermal_interval(ctx,raw,{},1)
        a=wn.get_link('A').packages[0]
        self.assertEqual(max(h[0] for h in a[HISTORY]),0.)
        self.assertEqual(max(h[3] for h in a[HISTORY]),0.)
        self.assertEqual(a['water_age_s'],1.)
        stats=ctx.transport_check_valve_guard
        self.assertEqual(stats['committed_intervals'],1);self.assertEqual(stats['corrected_intervals'],1)
        self.assertEqual(stats['check_valves']['A']['transport_reverse_volume_L'],0.)
        self.assertAlmostEqual(stats['check_valves']['A']['raw_reverse_volume_L'],.146/60)

    def test_filtered_result_equals_manually_zeroed_CV_for_all_packages(self):
        contexts=[context(),context()]
        for ctx in contexts:
            ctx.wn.get_link('A').check_valve=True
            ctx.indicators=IndicatorTracker(ctx,indicator_options(ctx))
            ctx.wn.get_link('B').packages[0][HISTORY]=((3600.,7200.,3.,5.),)
        q=.003/60000
        for _ in range(10):
            for index,ctx in enumerate(contexts):
                advance_thermal_interval(ctx,dict(BOUNDARY=-q,A=-q if index==0 else 0.,B=-q),{},1.)
        for name in ['A','B']:
            self.assertEqual(contexts[0].wn.get_link(name).packages,contexts[1].wn.get_link(name).packages)

    def test_explicit_source_heat_boundary_option(self):
        from thapps.temperature import advance_heat_exchange
        for conducting in [False,True]:
            ctx=context(initial=60.)
            ctx.thermal_options=ThermalOptions(radial=False,axial_conduction=True,axial_convection=False,
                internal_axial_conduction=False,internal_axial_convection=False,source_boundary_axial_conduction=conducting)
            heat=advance_heat_exchange(ctx,dict.fromkeys(ctx.wn.link_name_list,0.),1.)
            self.assertEqual(abs(heat.boundary_heat_J)>0,conducting)


if __name__=='__main__':unittest.main()
