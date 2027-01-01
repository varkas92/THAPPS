"""Check workbook units, hierarchy and input consistency."""

import math
import unittest
import warnings
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pandas as pd
import xlsxwriter

from thapps.inputs import (
    PATTERN_TIME_HEADER,
    PIPE_HEADERS,
    VALVE_HEADERS,
    NetworkInputs,
    build_interpolators,
    classify_network,
    describe_heaters,
    load_network_properties,
    load_physical_property_tables,
    validate_network_ids,
)
from thapps.properties import get_pipe_properties


def raw(headers, rows):
    return pd.DataFrame([headers] + rows, dtype=object)


def fixture():
    return {
        "Pipes": raw(
            PIPE_HEADERS,
            [
                [
                    "P",
                    21,
                    26,
                    "cu",
                    1,
                    0.037,
                    20,
                    0,
                    0,
                    "pipe",
                    None,
                    None,
                    "rock wool",
                    "",
                ]
            ],
        ),
        "Patterns": raw([PATTERN_TIME_HEADER, "B1", "PUMP"], [[0, 6, 2], [5, 0, 2]]),
        "Valves": raw(
            VALVE_HEADERS,
            [
                ["CENTRAL", 65, "LOCAL;PUMP", "automatic"],
                ["LOCAL", 38, "BASIN", "automatic"],
                ["BASIN", 25, "B1", "automatic"],
            ],
        ),
    }


def read_fixture(sheets):
    """Exercise Excel serialisation as well as the in-memory field checks."""
    with TemporaryDirectory() as tmp:
        path = Path(tmp) / "fixture.xlsx"
        with pd.ExcelWriter(path, engine="openpyxl") as writer:
            for sheet, frame in sheets.items():
                frame.to_excel(writer, sheet_name=sheet, index=False, header=False)
        return load_network_properties(path)


class InputChecks(unittest.TestCase):
    def test_lengths_and_flows_are_converted_once(self):
        inputs = read_fixture(fixture())
        row = inputs.pipes.loc["P"]
        self.assertEqual(row.e_pipe_m, 0.001)
        self.assertEqual(row.e_insulator_m, 0.020)
        self.assertEqual(row.room_T_C, 21)
        self.assertAlmostEqual(inputs.patterns.loc[0, "B1"], 0.0001)
        self.assertAlmostEqual(inputs.patterns.loc[0, "PUMP"], 2 / 60000)
        self.assertEqual(get_pipe_properties("P", inputs.pipes)[3], 0.001)

    def test_hierarchy_keeps_physical_children_and_pump_reference(self):
        inputs = read_fixture(fixture())
        self.assertEqual(inputs.tmv_order, ("BASIN", "LOCAL", "CENTRAL"))
        self.assertEqual(inputs.valves.loc["CENTRAL", "supplies"], ("LOCAL", "PUMP"))
        self.assertEqual(inputs.valves.loc["BASIN", "target_T_C"], 25)

    def test_zero_is_preserved_and_blank_flow_is_rejected(self):
        sheets = fixture()
        self.assertEqual(read_fixture(sheets).patterns.loc[5, "B1"], 0)
        sheets["Patterns"].iloc[2, 1] = None
        with self.assertRaisesRegex(ValueError, "numeric value is required"):
            read_fixture(sheets)

    def test_patterns_require_explicit_units_and_time_zero(self):
        for header, time in [("Time (s)", 0), (PATTERN_TIME_HEADER, 5)]:
            with self.subTest(header=header, time=time):
                sheets = fixture()
                sheets["Patterns"].iloc[0, 0] = header
                sheets["Patterns"].iloc[1, 0] = time
                with self.assertRaises(ValueError):
                    read_fixture(sheets)

    def test_duplicate_ids_and_wrong_thickness_units_are_rejected(self):
        for change in ["duplicate", "units"]:
            sheets = fixture()
            if change == "duplicate":
                sheets["Pipes"] = pd.concat(
                    [sheets["Pipes"], sheets["Pipes"].iloc[1:]], ignore_index=True
                )
            else:
                sheets["Pipes"].iloc[0, 4] = "e_pipe (m)"
            with self.subTest(change=change):
                with self.assertRaises(ValueError):
                    read_fixture(sheets)

    def test_cycle_missing_child_and_double_parent_are_rejected(self):
        for supplies in ["CENTRAL", "missing", "B1"]:
            sheets = fixture()
            sheets["Valves"].iloc[2, 2] = supplies
            with self.subTest(supplies=supplies):
                with self.assertRaises(ValueError):
                    read_fixture(sheets)

    def test_forced_mode_can_omit_target_but_automatic_needs_it(self):
        sheets = fixture()
        sheets["Valves"].iloc[3, 1] = None
        sheets["Valves"].iloc[3, 3] = "full_cold"
        inputs = read_fixture(sheets)
        self.assertEqual(inputs.valves.loc["BASIN", "mode"], "full_cold")
        sheets["Valves"].iloc[3, 3] = "automatic"
        with self.assertRaisesRegex(ValueError, "numeric value is required"):
            read_fixture(sheets)

    def test_heater_target_and_boundary_temperature_are_separate_from_ambient(self):
        sheets = fixture()
        sheets["Pipes"] = raw(
            PIPE_HEADERS,
            [
                [
                    "HWH_1",
                    26,
                    70,
                    "stainless_steel",
                    0,
                    0,
                    0,
                    0,
                    0,
                    "heater",
                    70,
                    None,
                    "",
                    "",
                ],
                [
                    "VIRTUAL",
                    None,
                    None,
                    "virtual",
                    0,
                    0,
                    0,
                    0,
                    0,
                    "boundary",
                    None,
                    6,
                    "",
                    "",
                ],
            ],
        )
        inputs = read_fixture(sheets)
        self.assertEqual(inputs.pipes.loc["HWH_1", "heater_T_C"], 70)
        self.assertEqual(inputs.pipes.loc["HWH_1", "room_T_C"], 26)
        self.assertEqual(inputs.pipes.loc["VIRTUAL", "source_T_C"], 6)
        with self.assertRaisesRegex(ValueError, "not a physical thermal element"):
            get_pipe_properties("VIRTUAL", inputs.pipes)

    def test_missing_property_header_cannot_silently_discard_first_measurement(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "properties.xlsx"
            values = pd.DataFrame([[0, 100], [20, 86], [50, 60]], dtype=object)
            for first in ([0, 100], ["0", "100"], ["T", None]):
                with self.subTest(first=first):
                    values.iloc[0] = first
                    values.to_excel(path, sheet_name="cu_k", index=False, header=False)
                    with self.assertRaisesRegex(ValueError, "cu_k.*header"):
                        load_physical_property_tables(path)

    def test_boolean_property_value_is_rejected_with_cell_address(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "properties.xlsx"
            frame = pd.DataFrame({"T": [0, 20], "k": [True, False]})
            frame.to_excel(path, sheet_name="cu_k", index=False)
            with self.assertRaisesRegex(ValueError, "cu_k!B2"):
                load_physical_property_tables(path)

    def test_material_codes_do_not_include_booleans(self):
        sheets = fixture()
        for code in (True, False):
            with self.subTest(code=code):
                sheets["Pipes"].iloc[1, 3] = code
                with self.assertRaisesRegex(ValueError, "pipe_material"):
                    read_fixture(sheets)

    def test_material_aliases_and_custom_prefix(self):
        sheets = fixture()
        for code, prefix in [(" Copper ", "cu"), (" PEX ", "pex"), (0, "cu"),
                             (1, "pex"), ("Other", "other")]:
            with self.subTest(code=code):
                sheets["Pipes"].iloc[1, 3] = code
                self.assertEqual(read_fixture(sheets).pipes.at["P", "pipe_material"], prefix)

    def test_physical_property_interpolation_and_invalid_tables(self):
        table = pd.DataFrame([[0, 4000], [100, 4200]], columns=["T", "cp"])
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "properties.xlsx"
            table.to_excel(path, sheet_name="w_cp", index=False)
            loaded = load_physical_property_tables(path)
            interpolate = build_interpolators(loaded)["w_cp"]
            self.assertEqual(float(interpolate(50)), 4100)
            self.assertEqual(float(interpolate(-1)), 4000)
            table.iloc[1, 0] = 0
            table.to_excel(path, sheet_name="w_cp", index=False)
            with self.assertRaisesRegex(ValueError, "strictly increasing"):
                load_physical_property_tables(path)

    def test_identifiers_and_annotations_survive_excel_import(self):
        sheets = fixture()
        sheets["Pipes"].iloc[1, 0] = "NA"
        sheets["Pipes"].iloc[1, 13] = "N/A"
        sheets["Patterns"].iloc[0, 1] = "001"
        sheets["Valves"].iloc[3, 2] = "001"
        sheets["Patterns"].iloc[0, 2] = "NULL"
        sheets["Valves"].iloc[1, 2] = "LOCAL;NULL"
        model = read_fixture(sheets)
        self.assertEqual(model.pipes.at["NA", "notes"], "N/A")
        self.assertEqual(list(model.patterns), ["001", "NULL"])
        self.assertEqual(model.valves.at["BASIN", "supplies"], ("001",))

    def test_blank_and_zero_remain_valid_in_optional_layers(self):
        for entry in (None, 0):
            with self.subTest(entry=entry):
                sheets = fixture()
                sheets["Pipes"].iloc[1, 6] = entry
                self.assertEqual(read_fixture(sheets).pipes.at["P", "e_insulator_m"], 0)

    def test_excel_errors_are_distinct_from_optional_blanks(self):
        for sheet, row, column, address in [
            ("Pipes", 1, 6, "Pipes!G2"), ("Patterns", 2, 1, "Patterns!B3"),
            ("Valves", 3, 1, "Valves!B4"),
        ]:
            with self.subTest(sheet=sheet):
                sheets = fixture()
                sheets[sheet].iloc[row, column] = "#DIV/0!"
                with self.assertRaisesRegex(ValueError, address + ".*#DIV/0!"):
                    read_fixture(sheets)

    def test_missing_value_text_is_invalid_in_a_numeric_cell(self):
        sheets = fixture()
        row = sheets["Pipes"].iloc[1].tolist()
        row[6] = "NA"
        sheets["Pipes"] = raw(PIPE_HEADERS, [[None] * len(row), row])
        with self.assertRaisesRegex(ValueError, "Pipes row 3.*e_insulator.*NA"):
            read_fixture(sheets)

    def test_uncalculated_formula_is_not_an_uninsulated_pipe(self):
        sheets = fixture()
        sheets["Pipes"].iloc[1, 6] = "=10+10"
        with self.assertRaisesRegex(ValueError, "Pipes!G2.*no saved formula result"):
            read_fixture(sheets)

    def test_cached_formula_values_and_errors(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "network.xlsx"
            for formula, result in [("=10+10", 20), ("=0+0", 0), ("=1/0", "#DIV/0!")]:
                with self.subTest(result=result):
                    with xlsxwriter.Workbook(path) as book:
                        for name, frame in fixture().items():
                            sheet = book.add_worksheet(name)
                            for index, row in enumerate(frame.values):
                                sheet.write_row(index, 0, row.tolist())
                            if name == "Pipes":
                                sheet.write_formula("G2", formula, None, result)
                    if isinstance(result, str):
                        with self.assertRaisesRegex(ValueError, "Pipes!G2.*#DIV/0!"):
                            load_network_properties(path)
                    else:
                        pipes = load_network_properties(path).pipes
                        self.assertEqual(pipes.at["P", "e_insulator_m"], result / 1000)

    def test_errors_on_documentation_sheets_are_ignored(self):
        sheets = fixture()
        sheets["Notes"] = raw(["Working notes"], [["#DIV/0!"]])
        self.assertEqual(read_fixture(sheets).pipes.at["P", "e_insulator_m"], 0.020)

    def test_invalid_property_cannot_be_replaced_by_the_notes_column(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "physical.xlsx"
            for value in (None, "NA", "#DIV/0!"):
                with self.subTest(value=value):
                    frame = pd.DataFrame({"T": [0, 20], "cp": [value, value], "notes": [1, 2]})
                    frame.to_excel(path, sheet_name="w_cp", index=False, engine="openpyxl")
                    with self.assertRaisesRegex(ValueError, "w_cp!B2"):
                        load_physical_property_tables(path)


class NetworkInputChecks(unittest.TestCase):
    """Check small layouts independently of any particular building."""

    def test_valve_separation_is_advisory_and_excludes_pipe_check_valves(self):
        import wntr

        sheets = fixture()
        sheets["Patterns"] = raw([PATTERN_TIME_HEADER, "D"], [[0, 6]])
        sheets["Valves"] = raw(VALVE_HEADERS, [])
        inputs = read_fixture(sheets)
        wn = wntr.network.WaterNetworkModel()
        wn.add_junction("A", coordinates=(0, 0))
        wn.add_junction("B", coordinates=(2, 1), elevation=3)
        wn.add_junction("D", coordinates=(2, 1), elevation=3)
        wn.add_pipe("P", "A", "B", check_valve=True)
        wn.add_valve("Trim", "B", "D", diameter=0.02, valve_type="TCV", initial_setting=1.0)
        with warnings.catch_warnings():
            warnings.simplefilter("error", UserWarning)
            validate_network_ids(inputs, wn)
        for xy, z in [((2.1, 1), 3), ((2, 1.1), 3), ((2, 1), 3.1)]:
            with self.subTest(xy=xy, z=z):
                wn.get_node("D").coordinates = xy
                wn.get_node("D").elevation = z
                with self.assertWarnsRegex(UserWarning, r"Trim \(B to D\)"):
                    validate_network_ids(inputs, wn)
                self.assertEqual(wn.get_link("Trim").initial_setting, 1.0)
                self.assertEqual(tuple(wn.get_node("D").coordinates), xy)
                self.assertEqual(wn.get_node("D").elevation, z)

    def test_grouped_heater_uses_named_reference_nodes_and_all_member_volumes(self):
        nodes = {"Feed": (1, 0, 0), "Store_A_bottom": (1, 1, 1),
                 "Store_A_top": (1, 1, 3), "Delivery": (1, 2, 4)}
        links = [
            dict(ID="Store_A__" + suffix, from_node=a, to_node=b, length_m=length,
                 diameter_m=0.2, heater_T_C=55)
            for suffix, a, b, length in [
                ("inlet", "Feed", "Store_A_bottom", 1),
                ("body__lower", "Store_A_bottom", "Store_A_top", 2),
                ("outlet", "Store_A_top", "Delivery", 1),
            ]
        ]
        heater, = describe_heaters(links, nodes)
        self.assertEqual(heater["id"], "Store_A")
        self.assertEqual(heater["height_m"], 2)
        self.assertEqual(set(heater["ports"]), {"Feed", "Delivery"})
        self.assertAlmostEqual(heater["volume_m3"], math.pi * 0.1**2 * 4)
        with self.assertRaisesRegex(ValueError, "one common thermostat"):
            describe_heaters([*links[:-1], dict(links[-1], heater_T_C=60)], nodes)
        with self.assertRaisesRegex(ValueError, "top must be above bottom"):
            describe_heaters(links, dict(nodes, Store_A_top=(1, 1, 1)))

    def test_pattern_id_must_select_one_user(self):
        import wntr

        wn = wntr.network.WaterNetworkModel()
        wn.add_reservoir("source", base_head=30)
        wn.add_junction("A")
        wn.add_junction("D")
        wn.add_pipe("P", "A", "D")
        wn.add_pump("D", "source", "A", pump_type="POWER", pump_parameter=100)
        sheets = fixture()
        sheets["Valves"] = raw(VALVE_HEADERS, [])
        sheets["Patterns"] = raw([PATTERN_TIME_HEADER, "D"], [[0, 6]])
        with self.assertRaisesRegex(ValueError, "junction.*pump.*D"):
            validate_network_ids(read_fixture(sheets), wn)
        # The collision does not affect a column identifying a different junction.
        sheets["Patterns"].iloc[0, 1] = "A"
        validate_network_ids(read_fixture(sheets), wn)

    def test_direct_draw_at_heater_inlet_keeps_the_shared_main_cold(self):
        import wntr

        wn = wntr.network.WaterNetworkModel()
        wn.add_reservoir("source", base_head=30)
        for node in ("inlet", "outlet", "tap"):
            wn.add_junction(node)
        wn.add_pipe("trunk", "source", "inlet")
        wn.add_pipe("heater", "inlet", "outlet")
        wn.add_pipe("hot", "outlet", "tap")
        pipes = pd.DataFrame({"element_type": ["pipe", "heater", "pipe"]},
                             index=["trunk", "heater", "hot"])
        for draw in (None, 0.0, 0.0001):
            with self.subTest(draw=draw):
                flows = {"tap": [0.0001]}
                if draw is not None:
                    flows["inlet"] = [draw]
                data = NetworkInputs(pipes, pd.DataFrame(flows),
                                     pd.DataFrame(columns=["supplies"]), ())
                result = classify_network(wn, data)
                result.require_complete()
                shared = draw is not None
                self.assertEqual(result.roles["trunk"], "cold_main" if shared else "heater_feed")
                self.assertEqual(result.domains["trunk"],
                                 "cold_water_distribution" if shared else "production")
                self.assertEqual(result.roles["hot"], "hot_supply")
                self.assertEqual(result.domains["heater"], "production")


class FileModelChecks(unittest.TestCase):
    """Use a single-pipe model with a plain demand and no mixing valve."""

    def test_prepare_and_forward_a_model_without_example_settings(self):
        from thapps.coupled import load_model

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            network = root / "network.inp"
            network.write_text(
                "[JUNCTIONS]\nD 0 1\n[RESERVOIRS]\nR 30\n"
                "[PIPES]\nP R D 3 20 100 0 OPEN\n"
                "[OPTIONS]\nUNITS LPM\n[END]\n", encoding="ascii"
            )
            workbook = root / "network_properties.xlsx"
            tables = fixture()
            tables["Patterns"] = raw([PATTERN_TIME_HEADER, "D"], [[0, 3], [5, 0]])
            tables["Valves"] = raw(VALVE_HEADERS, [])
            with pd.ExcelWriter(workbook, engine="openpyxl") as writer:
                for sheet, frame in tables.items():
                    frame.to_excel(writer, sheet_name=sheet, index=False, header=False)
            physical = root / "physical_properties.xlsx"
            constants = dict(
                w_rho=1000, w_cp=4180, w_k=0.6, w_mu=0.001, w_beta=0.0002,
                cu_rho=8900, cu_cp=385, cu_k=390,
                a_rho=1.2, a_cp=1000, a_k=0.026, a_mu=0.000018,
            )
            with pd.ExcelWriter(physical, engine="openpyxl") as writer:
                for name, value in constants.items():
                    pd.DataFrame({"T": [0, 100], "value": [value, value]}).to_excel(
                        writer, sheet_name=name, index=False
                    )

            with self.assertRaisesRegex(ValueError, "no boundary rows.*source_temperature_C"):
                load_model(network, workbook, physical)
            model = load_model(network, workbook, physical, source_temperature_C=7)
            self.assertTrue(model.inputs.valves.empty)
            self.assertAlmostEqual(model.inputs.patterns.at[0, "D"], 3 / 60000)
            self.assertEqual(len(model.paths), 3)
            with patch("thapps.coupled.run_coupled") as solve:
                self.assertIs(model.run(duration_s=5, time_step_s=1), solve.return_value)
                self.assertIs(solve.call_args.args[0], model.network)
                self.assertEqual(solve.call_args.kwargs["source_temperature_C"], 7)
                self.assertIsNone(solve.call_args.kwargs["result_sink"])
                network.write_text("[END]\n", encoding="ascii")
                with self.assertRaisesRegex(RuntimeError, "changed after preparation"):
                    model.run(duration_s=5, time_step_s=1)
                solve.assert_called_once()


if __name__ == "__main__":
    unittest.main()
