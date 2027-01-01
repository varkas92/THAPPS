"""Small real coupled runs: bounded storage must preserve reported values."""
import gzip
import json
import tempfile
import unittest
import warnings
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pandas as pd

from tests.support.coupled_tmvs import circulation_case
from thapps.coupled import CouplingOptions, run_coupled
from thapps.heat_loss import (
    build_coupled_heat_loss_tables,
    build_heat_loss_tables,
    export_heat_loss_results,
    export_heat_loss_tables,
)
from thapps.hydraulics import HydraulicStepper
from thapps.inputs import sample_patterns
from thapps.results import (
    ChunkedResultStore,
    atomic_json,
    build_design_tables,
    build_result_tables,
    export_coupled_run,
    read_result_table,
    write_csv_tables,
)

OPTIONS=CouplingOptions(zero_fcv_mode='closed',circulation_mode='demand_compensated',
    tmv_temperature_mode='interval_stream',record_tmv_streams=True)


class StreamingStorageChecks(unittest.TestCase):
    def test_transient_windows_directory_lock_retries_without_changing_results(self):
        memory,inputs=self.run_case();original=Path.rename;blocked=[]
        def locked(path,target):
            if path.name.endswith('.pending') and path.is_dir() and len(blocked)<2:
                blocked.append(str(path));raise PermissionError(13,'simulated Windows directory lock')
            return original(path,target)
        with tempfile.TemporaryDirectory() as tmp,patch.object(Path,'rename',new=locked),patch('thapps.results.time.sleep'):
            saved,_=self.run_case(Path(tmp)/'run')
            actual=saved.read_window(0,7)
            pd.testing.assert_frame_equal(actual.results.node['pressure'],memory.results.node['pressure'])
            record=json.loads((saved.storage_path/'run_summary.json').read_text())
            pd.testing.assert_frame_equal(read_result_table(saved.storage_path,record,'Heat Loss Summary (kJ)',group='heat'),
                build_coupled_heat_loss_tables(memory)['Heat Loss Summary (kJ)'],check_dtype=False,rtol=1e-12)
            self.assertEqual(saved.summary['result_storage']['report_frames'],8)
            self.assertEqual(len(blocked),2)
            self.assertFalse(list((saved.storage_path/'chunks').glob('*.pending')))

    def test_persistent_lock_can_resume_same_prepared_chunk_without_duplicate_heat_or_index(self):
        batch,inputs=self.run_case()
        with tempfile.TemporaryDirectory() as tmp:
            sink=ChunkedResultStore(Path(tmp)/'run',inputs,chunk_frames=8)
            with patch.object(Path,'rename',side_effect=PermissionError(13,'sharing lock')),patch('thapps.results.time.sleep'):
                with self.assertRaises(PermissionError):sink.append(batch)
            self.assertEqual(sink.frames,0);self.assertEqual(sink.parts,0)
            self.assertIsNone(sink.heat_totals)
            self.assertEqual(sink.table_rows,{'results':{},'heat':{}})
            self.assertTrue((sink.folder/'chunks/part_000000.pending').exists())
            sink.append(batch);heat=sink.heat_totals.copy()
            sink.append(batch)
            self.assertEqual(sink.frames,8);self.assertEqual(sink.parts,1)
            pd.testing.assert_series_equal(sink.heat_totals,heat)
            self.assertEqual(len((sink.folder/'chunks.jsonl').read_text().splitlines()),1)
            saved=sink.finish(batch.summary,batch.network)
            self.assertEqual(list(saved.read_window(0,7).results.node['demand'].index),list(range(8)))

    def test_index_fsync_lock_after_write_does_not_append_duplicate_record(self):
        batch,inputs=self.run_case();real_fsync=__import__('os').fsync;calls=[]
        def once(fd):
            calls.append(1)
            if len(calls)==1:raise PermissionError(13,'lock after index write')
            return real_fsync(fd)
        with tempfile.TemporaryDirectory() as tmp:
            sink=ChunkedResultStore(Path(tmp)/'run',inputs,chunk_frames=8)
            with patch('thapps.results.os.fsync',side_effect=once),patch('thapps.results.time.sleep'):
                sink.append(batch)
            self.assertEqual(sink.frames,8)
            self.assertEqual(len((sink.folder/'chunks.jsonl').read_text().splitlines()),1)

    def test_unexpected_pending_chunk_is_never_overwritten_or_counted(self):
        batch,inputs=self.run_case()
        with tempfile.TemporaryDirectory() as tmp:
            sink=ChunkedResultStore(Path(tmp)/'run',inputs,chunk_frames=8)
            folder=sink.folder/'chunks/part_000000.pending';folder.mkdir();(folder/'evidence').write_text('keep')
            with self.assertRaises(FileExistsError):sink.append(batch)
            self.assertEqual((folder/'evidence').read_text(),'keep')
            self.assertEqual(sink.frames,0);self.assertIsNone(sink.heat_totals)

    def test_atomic_status_file_retries_access_lock(self):
        original=Path.replace;blocked=[]
        def locked(path,target):
            if len(blocked)<2:blocked.append(1);raise PermissionError(13,'status file lock')
            return original(path,target)
        with tempfile.TemporaryDirectory() as tmp,patch.object(Path,'replace',new=locked),patch('thapps.results.time.sleep'):
            path=Path(tmp)/'status.json';atomic_json(path,{'frames':7})
            self.assertEqual(json.loads(path.read_text()),{'frames':7})
            self.assertEqual(len(blocked),2)

    def test_permanent_directory_lock_finalises_the_committed_prefix_as_failed(self):
        original=Path.rename
        def locked(path,target):
            if path.name=='part_000001.pending':raise PermissionError(13,'persistent sharing lock')
            return original(path,target)
        with tempfile.TemporaryDirectory() as tmp,patch.object(Path,'rename',new=locked),patch('thapps.results.time.sleep'):
            folder=Path(tmp)/'run'
            with self.assertRaises(PermissionError):self.run_case(folder)
            record=json.loads((folder/'run_summary.json').read_text())
            self.assertFalse(record['metadata']['complete'])
            self.assertEqual(record['summary']['report_frames'],3)
            self.assertEqual(list(read_result_table(folder,record,'Node Pressure (m)').index),[0,1,2])
            status=json.loads((folder/'stream_status.json').read_text())
            self.assertEqual(status['status'],'FAILED')
            self.assertEqual(status['pending_chunk'],'part_000001')

    def test_no_tmv_example_and_off_grid_pattern_changes_keep_normal_report_values(self):
        from tests.support.two_pipe_fixture import (
            build_network,
            material_properties,
            pipe_properties,
        )
        from thapps.inputs import NetworkInputs
        wn=build_network()
        inputs=NetworkInputs(pipe_properties(),pd.DataFrame({'D':[0.,6/60000,3/60000,0.]},index=[0,1.5,3.5,7.]),
            pd.DataFrame(columns=['TMV','target_T_C','supplies','mode']),())
        kwargs=dict(duration_s=8,time_step_s=3,note=None,coupling_options=CouplingOptions(hydraulic_interval_s=1))
        memory=run_coupled(wn,inputs,material_properties(),**kwargs)
        with tempfile.TemporaryDirectory() as tmp:
            sink=ChunkedResultStore(Path(tmp)/'run',inputs,chunk_frames=2)
            saved=run_coupled(wn,inputs,material_properties(),result_sink=sink,**kwargs)
            window=saved.read_window(0,8)
            for field in ('demand','head','pressure'):
                pd.testing.assert_frame_equal(window.results.node[field],memory.results.node[field],rtol=1e-12)
            self.assertEqual(list(window.results.node['demand'].index),[0,3,6,8])
            self.assertTrue(window.tmvs.empty);self.assertTrue(window.pumps.empty)

    def test_off_grid_early_stop_is_saved_with_finer_internal_hydraulics(self):
        wn,inputs,props=circulation_case()
        with tempfile.TemporaryDirectory() as tmp:
            sink=ChunkedResultStore(Path(tmp)/'run',inputs,chunk_frames=2)
            saved=run_coupled(wn,inputs,props,duration_s=8,time_step_s=3,note=None,result_sink=sink,
                coupling_options=replace(OPTIONS,hydraulic_interval_s=1),stop_when=lambda view:view.time_s==4)
            self.assertEqual(list(saved.read_window(0,8).results.node['demand'].index),[0,3,4])
            self.assertTrue(saved.summary['terminated_early'])

    def run_case(self,folder=None,**kwargs):
        wn,inputs,props=circulation_case()
        sink=ChunkedResultStore(folder,inputs,chunk_frames=3) if folder else None
        run=run_coupled(wn,inputs,props,duration_s=kwargs.pop('duration_s',7),
            time_step_s=kwargs.pop('time_step_s',1),note=None,coupling_options=OPTIONS,
            result_sink=sink,**kwargs)
        return run,inputs

    def test_plotting_skips_heat_and_controls_but_keeps_hydraulics_and_all_temperatures(self):
        from thapps.results import _ResultReader

        with tempfile.TemporaryDirectory() as tmp:
            saved, _ = self.run_case(Path(tmp) / "run")
            full = saved.read_window(2, 6).for_plotting()
            calls = []
            read = _ResultReader.read

            def tracked(reader, table, group="results", *args, **kwargs):
                calls.append((table, group))
                return read(reader, table, group, *args, **kwargs)

            with patch.object(_ResultReader, "read", tracked):
                plot = saved.for_plotting("Preview", start_time_s=2, end_time_s=6)
            self.assertEqual(plot["legend"], "Preview")
            self.assertEqual(plot["fixture_ids"], ["S1"])
            self.assertEqual(plot["temperatures"], full["temperatures"])
            self.assertTrue(all(g == "results" for _, g in calls))
            self.assertFalse(any("History" in t or "Diagnostics" in t for t, _ in calls))
            for kind in ("node", "link"):
                for key, frame in getattr(full["results"], kind).items():
                    pd.testing.assert_frame_equal(frame, getattr(plot["results"], kind)[key])

    def test_heat_workbook_uses_the_short_final_interval_and_explicit_heater(self):
        run, _ = self.run_case(duration_s=7, time_step_s=5)
        tables = build_coupled_heat_loss_tables(run)
        from_records = build_heat_loss_tables(run.heat, duration=7, time_step=5)
        self.assertEqual(set(tables), set(from_records))
        for label, table in tables.items():
            pd.testing.assert_frame_equal(from_records[label], table)
        energy = tables["Radial Heat Transferred (J)"]
        power = tables["Radial Heat Flowrate (W)"]
        self.assertEqual(energy.index.tolist(), [0, 5, 7])
        self.assertTrue(energy.loc[0].eq(0).all())
        for end, seconds in ((5, 5), (7, 2)):
            pd.testing.assert_series_equal(energy.loc[end], power.loc[end] * seconds)

        totals = tables["Aggregated Heat Transferred (J)"]
        heater = run.heat["HWH_1"]["heater_heat_added"]
        self.assertGreater(heater[-1], 0)
        self.assertNotIn("HWH_1", energy)
        self.assertEqual(totals["Explicit heater input (J)"].tolist(), heater)
        with tempfile.TemporaryDirectory() as folder:
            path = export_heat_loss_tables(tables, "short", folder)
            restored = pd.read_excel(path, sheet_name="Aggregated Heat Transferred (J)", index_col=0)
            pd.testing.assert_frame_equal(restored, totals, check_dtype=False, rtol=1e-12)
            older_call = export_heat_loss_results(run.heat, "records", 7, 5, folder)
            restored = pd.read_excel(older_call, sheet_name="Heat Loss Summary (kJ)", index_col=0)
            pd.testing.assert_frame_equal(restored, tables["Heat Loss Summary (kJ)"], rtol=1e-12)

    def test_pipe_heat_dictionary_includes_the_last_report_only_once(self):
        from tests.support.two_pipe_fixture import run_case

        _, _, _, records = run_case(duration=10, time_step=5, demand=0)
        tables = build_heat_loss_tables(records, 10, 5)
        radial = tables["Radial Heat Transferred (J)"]
        for name, row in records.items():
            self.assertEqual(radial[name].tolist(), row["radial_heat_transferred"])
            self.assertAlmostEqual(radial[name].sum(), row["sum_pos"] + row["sum_neg"])
        self.assertGreater(radial.loc[10].sum(), 0)

    def test_interval_only_records_and_reversals_keep_both_directions(self):
        pipe = dict(heat_flow=[0., 2., -1.], radial_heat_transferred=[10., -2.],
                    net_heat_change=[-8., 3.], radial_reversals_J={5: 3.})
        tables = build_heat_loss_tables({"P": pipe}, duration=7, time_step=5)
        self.assertEqual(pipe["radial_heat_transferred"], [10., -2.])
        totals = tables["Aggregated Heat Transferred (J)"]
        self.assertEqual(totals["Pipes to room (J)"].tolist(), [0., 13., 0.])
        self.assertEqual(totals["Room to pipes (J)"].tolist(), [0., 3., 2.])
        self.assertEqual(totals["Explicit heater input (J)"].tolist(), [0., 0., 0.])

    def test_incomplete_heat_records_do_not_silently_shift_the_last_report(self):
        pipe = dict(heat_flow=[0., 2., -1.], radial_heat_transferred=[0., 10., -2.],
                    net_heat_change=[0., -8., 3.])
        for change in (
            dict(radial_heat_transferred=[0., 10.]),
            dict(radial_heat_transferred=[0., 10.], net_heat_change=[0., -8.]),
            dict(heat_flow=[0., 2., -1., 4.]),
            dict(radial_reversals_J={6: 3.}),
            dict(element_type="heater"),
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                build_heat_loss_tables({"P": dict(pipe, **change)}, duration=7, time_step=5)

    def test_heat_loss_in_a_network_without_heaters(self):
        from tests.support.two_pipe_fixture import build_network, material_properties, pipe_properties
        from thapps.inputs import NetworkInputs
        from thapps.temperature import ThermalOptions

        inputs = NetworkInputs(
            pipe_properties(initial=40, ambient=20),
            pd.DataFrame({"D": [0.]}, index=[0]),
            pd.DataFrame(columns=["TMV", "target_T_C", "supplies", "mode"]),
            (),
        )
        run = run_coupled(
            build_network(demand=0), inputs, material_properties(),
            duration_s=7, time_step_s=5, note=None,
            thermal_options=ThermalOptions(separate_pipe_wall=True, integration_method="implicit"),
        )
        tables = build_coupled_heat_loss_tables(run)
        totals = tables["Aggregated Heat Transferred (J)"]
        self.assertEqual(tables["Heater Heat Added (J)"].shape, (3, 0))
        self.assertTrue(totals["Explicit heater input (J)"].eq(0).all())
        self.assertGreater(totals["Pipes to room (J)"].sum(), 0)
        self.assertAlmostEqual(
            totals["Net radial out (J)"].sum(),
            sum(row["sum_pos"] + row["sum_neg"] for row in run.heat.values()),
        )

    def test_every_report_heat_and_control_value_matches_memory_mode(self):
        memory,inputs=self.run_case()
        with tempfile.TemporaryDirectory() as tmp:
            saved,_=self.run_case(Path(tmp)/'run')
            folder=saved.storage_path;record=json.loads((folder/'run_summary.json').read_text())
            expected=build_result_tables(memory,{})
            expected.pop('Ri Diagnostics')
            pd.testing.assert_frame_equal(
                expected["TMV Stream History (SI)"], memory.tmv_streams.set_index(["start_time_s", "name"])
            )
            for label,table in expected.items():
                with self.subTest(table=label):
                    actual=read_result_table(folder,record,label)
                    pd.testing.assert_frame_equal(actual,table,check_dtype=False,rtol=1e-12,atol=1e-10)
            for label,table in build_coupled_heat_loss_tables(memory).items():
                with self.subTest(heat=label):
                    pd.testing.assert_frame_equal(read_result_table(folder,record,label,group='heat'),
                        table,check_dtype=False,rtol=1e-12,atol=1e-10)
            design,summary=build_design_tables(memory,inputs)
            for label in ('Fixtures','Pipes','TMV Summary','Pump Summary'):
                pd.testing.assert_frame_equal(read_result_table(folder,record,label),design[label],check_dtype=False)
            self.assertEqual(record['summary'],summary)
            self.assertEqual(saved.summary['result_storage']['maximum_buffer_frames'],3)
            self.assertEqual(saved.summary['result_storage']['report_frames'],8)
            self.assertEqual(saved.summary['result_storage']['committed_chunks'],3)
            self.assertFalse(list(folder.rglob('*.xlsx')))
            loaded=saved.read_window(2,5)
            pd.testing.assert_frame_equal(loaded.results.node['pressure'],memory.results.node['pressure'].loc[2:5])
            self.assertEqual(loaded.summary['loaded_window_s'],[2,5])
            self.assertEqual(saved.summary['thermal_transport_steps'],memory.summary['thermal_transport_steps'])
            self.assertEqual(saved.summary['heat_substeps'],memory.summary['heat_substeps'])
            with self.assertRaisesRegex(ValueError,'explicit'):saved.for_plotting()
            # Final export only updates metadata; it never materialises history.
            updated,_=export_coupled_run(saved,inputs,folder,metadata={'test':True},export_format='csv',note=None)
            self.assertTrue(updated['metadata']['test'])

    def test_window_and_column_selection_skip_unrelated_chunks(self):
        with tempfile.TemporaryDirectory() as tmp:
            saved,_=self.run_case(Path(tmp)/'run')
            record=json.loads((saved.storage_path/'run_summary.json').read_text())
            original=pd.read_csv
            with patch('thapps.results.pd.read_csv',wraps=original) as reader:
                frame=read_result_table(saved.storage_path,record,'Node Pressure (m)',
                    start_time_s=6,end_time_s=7,columns=['S1'])
            self.assertEqual(list(frame.index),[6,7]);self.assertEqual(list(frame),['S1'])
            self.assertEqual(reader.call_count,1)
            self.assertEqual(len(saved.read_window(1,4).results.node['pressure']),4)

    def test_same_selection_in_excel_and_csv_including_heat_and_tmv_history(self):
        run, inputs = self.run_case()
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "run"
            record, _ = export_coupled_run(run, inputs, folder, export_format="both")
            books = {"files": {key: record["files"][key] for key in ("results", "heat")}}
            for table, group, cols in (
                ("Node Pressure (m)", "results", ["S1"]),
                ("TMV History (SI)", "results", ["cold_inlet_T_C", "target_T_C"]),
                ("TMV Stream History (SI)", "results", ["end_time_s"]),
                ("Aggregated Heat Transferred (J)", "heat", ["Explicit heater input (J)"]),
            ):
                with self.subTest(table=table):
                    selection = dict(group=group, columns=cols, start_time_s=2, end_time_s=5)
                    csv = read_result_table(folder, record, table, **selection)
                    excel = read_result_table(folder, books, table, **selection)
                    self.assertEqual(csv.index.get_level_values(0).unique().tolist(), [2, 3, 4, 5])
                    self.assertEqual(csv.columns.tolist(), cols)
                    pd.testing.assert_frame_equal(excel, csv, check_dtype=False, rtol=1e-12)

    def test_missing_report_table_is_not_an_optional_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "run"
            saved, _ = self.run_case(folder)
            record = json.loads((folder / "run_summary.json").read_text())
            manifest = folder / "chunks/part_000001/results/tables.json"
            data = json.loads(manifest.read_text())
            del data["tables"]["Node Pressure (m)"]
            manifest.write_text(json.dumps(data))
            with self.assertRaisesRegex(ValueError, "Node Pressure"):
                read_result_table(folder, record, "Node Pressure (m)", columns=["S1"])
            with self.assertRaisesRegex(ValueError, "Node Pressure"):
                saved.read_window(2, 5)
            valid = read_result_table(folder, record, "Node Pressure (m)", end_time_s=1)
            self.assertEqual(valid.index.tolist(), [0, 1])

    def test_missing_or_repeated_chunk_is_detected(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "run"
            saved, _ = self.run_case(folder)
            index = folder / "chunks.jsonl"
            first, middle, last = index.read_text().splitlines()
            for parts in ((first, last), (first, first, last), (first, middle, middle, last)):
                with self.subTest(parts=len(parts)):
                    index.write_text("\n".join(parts))
                    with self.assertRaisesRegex(ValueError, "chunk|report"):
                        saved.read_window(0, 7)

    def test_misdated_heat_or_temperature_cannot_be_paired_by_position(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "run"
            saved, _ = self.run_case(folder)
            for group, key in (
                ("heat", "Radial Heat Transferred (J)"),
                ("results", "Node Temperature (C)"),
            ):
                part = folder / "chunks/part_000001" / group
                entry = json.loads((part / "tables.json").read_text())["tables"][key]
                path = part / entry["file"]
                original = path.read_bytes()
                table = pd.read_csv(path, index_col=0, float_precision="round_trip")
                for times in ([5, 4, 3], [3, 3, 5], [2, 4, 5]):
                    with self.subTest(table=key, times=times):
                        table.index = pd.Index(times, name=table.index.name)
                        table.to_csv(path)
                        with self.assertRaisesRegex(ValueError, "time|report"):
                            saved.read_window(2, 5)
                path.write_bytes(original)

    def test_window_filters_and_names_cover_single_points_and_empty_windows(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "run"
            self.run_case(folder)
            r = json.loads((folder / "run_summary.json").read_text())
            record = {"files": {"results_csv": r["files"]["results_csv"]}}

            def read(**options):
                return read_result_table(folder, record, "Node Pressure (m)", **options)

            single = read(columns="S1", start_time_s=3, end_time_s=3)
            self.assertEqual(single.shape, (1, 1))
            self.assertEqual(single.index.tolist(), [3])
            with self.assertRaises(KeyError):
                read(columns=["unknown"])
            for bounds in ((4, 3), (-1, 3), (0, float("nan"))):
                with self.assertRaises(ValueError):
                    read(start_time_s=bounds[0], end_time_s=bounds[1])
            with patch("thapps.results.pd.read_csv", side_effect=AssertionError("extra CSV read")):
                result = read(start_time_s=9, columns=["S1"])
                self.assertEqual(result.shape, (0, 1))
                self.assertEqual(result.index.names, single.index.names)

    def test_stream_intervals_can_start_at_the_previous_chunk_boundary(self):
        wn, inputs, props = circulation_case()
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "run"
            sink = ChunkedResultStore(folder, inputs, chunk_frames=1)
            saved = run_coupled(wn, inputs, props, duration_s=7, time_step_s=3,
                                note=None, result_sink=sink, coupling_options=OPTIONS)
            record = json.loads((folder / "run_summary.json").read_text())
            table = "TMV Stream History (SI)"
            full = read_result_table(folder, record, table)
            self.assertEqual(full.index.get_level_values(0).unique().tolist(), [0, 3, 6])
            with patch("thapps.results.pd.read_csv", wraps=pd.read_csv) as reader:
                point = read_result_table(folder, record, "Node Pressure (m)",
                                          start_time_s=6, end_time_s=6)
                self.assertEqual(point.index.tolist(), [6])
                self.assertEqual(reader.call_count, 1)
            self.assertEqual(saved.read_window(6, 6).tmv_streams.start_time_s.unique().tolist(), [6])
            self.assertTrue(saved.read_window(7, 7).tmv_streams.empty)
            outside = read_result_table(folder, record, table, start_time_s=8)
            self.assertTrue(outside.empty)
            self.assertEqual(outside.index.names, full.index.names)

    def test_empty_and_mixed_csv_columns_keep_their_types(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tables = {
                "Empty": pd.DataFrame({"Temperature": pd.Series(dtype="float64")}),
                "Mixed": pd.DataFrame({
                    "label": ["NA", "001", "2", "False", "1.0"],
                    "value": [None, True, 0.1, 5, "001"],
                }),
                "Numeric": pd.DataFrame({"value": [0.12345678912345678, -3.0, float("nan")]}),
            }
            for name, schema in (("plain", None), ("shared", root / "schemas")):
                path = write_csv_tables(tables, root / name, schema_directory=schema)
                for label, expected in tables.items():
                    with self.subTest(name=name, label=label), warnings.catch_warnings():
                        warnings.filterwarnings("error", message="The copy keyword is deprecated")
                        actual = read_result_table(root, {"files": {"results": path}}, label)
                        pd.testing.assert_frame_equal(actual, expected, check_exact=True)

    def test_circulation_loop_without_fixtures_can_write_multiple_chunks(self):
        from tests.support.coupled_tmvs import _Case

        loop = _Case()
        loop.source()
        loop.node("RETURN", 1, 0, 0)
        loop.node("SUPPLY", 1, 1, 0)
        loop.pipe("A", "J", "RETURN", diameter=0.015, initial=45)
        loop.wn.add_curve("CURVE", "HEAD", [(0, 3), (0.00005, 2), (0.00012, 0.2)])
        loop.wn.add_pump("P_CIRC", "RETURN", "SUPPLY", pump_type="HEAD", pump_parameter="CURVE")
        loop.pipe("B", "SUPPLY", "J", diameter=0.015, initial=50)
        wn, inputs, props = loop.finish({"P_CIRC": {0: 1}})
        options = dict(duration_s=4, time_step_s=1, note=None)
        memory = run_coupled(wn, inputs, props, **options)
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "run"
            sink = ChunkedResultStore(folder, inputs, chunk_frames=2)
            saved = run_coupled(wn, inputs, props, result_sink=sink, **options)
            window = saved.read_window(0, 4)
            pd.testing.assert_frame_equal(window.pumps, memory.pumps, check_dtype=False)
            record = json.loads((folder / "run_summary.json").read_text())
            self.assertEqual(record["summary"]["fixtures"], 0)
            self.assertTrue(read_result_table(folder, record, "Fixtures").empty)
            expected, summary = build_design_tables(memory, inputs)
            self.assertEqual(record["summary"], summary)
            pd.testing.assert_frame_equal(
                read_result_table(folder, record, "Pipes"), expected["Pipes"], check_dtype=False
            )

    def test_short_final_interval_and_early_stop_keep_only_actual_frames(self):
        with tempfile.TemporaryDirectory() as tmp:
            saved,_=self.run_case(Path(tmp)/'partial',duration_s=7,time_step_s=3)
            self.assertEqual(list(saved.read_window(0,7).results.node['pressure'].index),[0,3,6,7])
            stopped,_=self.run_case(Path(tmp)/'early',stop_when=lambda view:view.time_s==4)
            self.assertEqual(stopped.summary['duration_s'],4)
            self.assertTrue(stopped.summary['stop_condition_met'])
            metadata = json.loads((stopped.storage_path / 'run_summary.json').read_text())['metadata']
            self.assertFalse(metadata['complete'])
            self.assertEqual(metadata['duration_s'], 4)
            self.assertEqual(metadata['time_step_s'], 1)
            self.assertEqual(list(stopped.read_window(0,7).results.node['pressure'].index),list(range(5)))

    def test_failed_run_commits_accepted_buffer_and_labels_it_incomplete(self):
        original=HydraulicStepper.solve
        def fail(step,*args,**kwargs):
            if step.time_s>=4:raise RuntimeError('injected failure after accepted reports')
            return original(step,*args,**kwargs)
        with tempfile.TemporaryDirectory() as tmp:
            folder=Path(tmp)/'run'
            with patch.object(HydraulicStepper,'solve',new=fail):
                with self.assertRaisesRegex(RuntimeError,'injected failure'):self.run_case(folder)
            record=json.loads((folder/'run_summary.json').read_text())
            self.assertFalse(record['metadata']['complete'])
            self.assertEqual(record['summary']['model_status'],'INCOMPLETE')
            self.assertEqual(list(read_result_table(folder,record,'Node Pressure (m)').index),[0,1,2,3])
            self.assertEqual(json.loads((folder/'stream_status.json').read_text())['status'],'FAILED')

    def test_native_evidence_is_spilled_once_without_changing_budget_counts(self):
        _,inputs,_=circulation_case()
        with tempfile.TemporaryDirectory() as tmp:
            sink=ChunkedResultStore(Path(tmp)/'run',inputs,chunk_frames=3)
            events=[{'time_s':2,'original_failure':{'large':'native trace','requested':.1},'recovered':True}]
            sink.save_events(events,'native');sink.save_events(events,'native')
            self.assertEqual(len(events),1);self.assertEqual(sink.event_files,1)
            self.assertNotIn('original_failure',events[0])
            with gzip.open(sink.folder/events[0]['evidence_file'],'rt') as f:full=json.load(f)
            self.assertEqual(full['original_failure']['large'],'native trace')

    def test_compact_request_schedule_is_identical_at_every_report_time(self):
        patterns=pd.DataFrame({'D':[0.,1.,2.,0.,3.]},index=[0,1.5,2.2,6.,10.])
        for dt in (1,3,7):
            for duration in (0,2,8,13):
                dense=sample_patterns(patterns,dt,duration,note=None)
                compact=sample_patterns(patterns,dt,duration,note=None,compact=True)
                restored=compact.flows.reindex(dense.flows.index,method='ffill')
                pd.testing.assert_frame_equal(restored,dense.flows)
        compact=sample_patterns(patterns,1,432000,note=None,compact=True)
        self.assertLessEqual(len(compact.flows),len(patterns)+1)



    def test_one_second_map_preserves_opposite_substep_heat_flows(self):
        from thapps.heat_loss import reduce_radial

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            indicator = root / "indicators"
            indicator.mkdir()
            status = dict(status="COMPLETED", report_frames=3, last_report_time_s=2,
                          pending_chunk=None, chunk_frames=3, committed_chunks=1)
            (root/"stream_status.json").write_text(json.dumps(status))
            (root/"run_summary.json").write_text(json.dumps(dict(
                metadata=dict(duration_s=2, time_step_s=1, complete=True))))
            (root/"chunks.jsonl").write_text(json.dumps(dict(frames=3)))
            # The first second gains 5 J and loses 4 J, the second loses 6 J.
            series = pd.DataFrame({"a":[0.,-1.,6.]}, index=[0,1,2])
            (indicator/"radial_reversals.csv").write_text(
                "time_s,ID,each_direction_J\n1,a,4\n", encoding="utf-8")
            (indicator/"indicator_summary.json").write_text(json.dumps(dict(
                radial_reversal_rows=1,Q_r_in_J=5,Q_r_out_J=10,Q_r_gross_J=15)))
            with patch("thapps.heat_loss._read_energy",return_value=series):
                row=reduce_radial(root,"test",{"a":2.},2,note=None).loc["a"]
                self.assertEqual(row["Q_in_J"], 5)
                self.assertEqual(row["Q_out_J"], 10)
                self.assertEqual(row["peak_gross_W"], 9)
                self.assertEqual(row["peak_gross_time_s"], 1)
                self.assertEqual(row["peak_loss_time_s"], 2)
                self.assertEqual(row["peak_gain_time_s"], 1)
                (indicator/"radial_reversals.csv").write_text(
                    "time_s,ID,each_direction_J\n1,a,4\n1,a,4\n", encoding="utf-8")
                with self.assertRaises(ValueError):
                    reduce_radial(root,"test",{"a":2.},2,note=None)

if __name__=='__main__':unittest.main()
