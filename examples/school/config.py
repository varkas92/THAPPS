"""Settings read by run.py. Keep these values to reproduce the five-day S0 example.

For another building, copy the two scripts, supply your three files in inputs/
and edit your copy. See "Configure your project" in docs/input_workbooks.md.
"""

# 1. Project and files -------------------------------------------------------
# Output goes to RESULTS_ROOT / project / UTC timestamp / CASE.
PROJECT = None                # None uses the folder holding run.py, or set e.g. "hospital".
CASE = "S0"                   # Short folder and dashboard filename, e.g. "Baseline".
LABEL = "School example"      # Description after the case name in the dashboard.
RESULTS_ROOT = "results"      # Relative to the working directory, or an absolute path.
FREE_SPACE_RESERVE_GIB = 10.6  # Pause at this level for runs of at least a day. 0 disables.

# Filenames are relative to inputs/ beside run.py. Match spelling and capitalisation.
INP_FILE = "network.inp"                         # EPANET network.
NETWORK_PROPERTIES_FILE = "network_properties.xlsx"  # Pipes, Patterns and Valves.
PHYSICAL_PROPERTIES_FILE = "physical_properties.xlsx"  # Water, air and materials.

# 2. Simulation -------------------------------------------------------------
DURATION_S = 5 * 24 * 60 * 60  # Positive whole seconds. For example, 3600 is one hour.
TIME_STEP_S = 1                # Base step and saved report interval in whole seconds.
CLOCK_START = "Thursday 06:00"  # Dashboard time at t=0. None uses INP clock if available.
# Water entering the network always needs a temperature. None reads the
# common source_T from boundary rows in Pipes (SRC_CONNECTOR in S0, 6 °C).
# Without a common value, enter the reservoir temperature here in °C.
# Each boundary connector still uses its own source_T.
SOURCE_TEMPERATURE_C = None
PLAN_UNITS_PER_METRE = 100     # Plan coordinates only. Metres 1, cm 100, mm 1000.

# 3. Circulation -----------------------------------------------------------
# Patterns gives the scheduled pump flow in L/min. Choose one rule for the run.
# In S0, hot-water demand is the sum of the six local mixers' hot requests.
# "demand_compensated" (S0) subtracts this loop's hot-water demand, down to zero.
# "additive" keeps the full scheduled request during draws. Use for standalone pumps.
# "idle_only" stops circulation while this loop has hot-water demand.
# Cold-only draws leave the scheduled request unchanged in all three modes.
# For "idle_only" and "demand_compensated", list each scheduled pump in one
# mixer's supplies cell in Valves. The rule applies to every scheduled pump.
# With no scheduled pump, leave this setting unchanged.
CIRCULATION_MODE = "demand_compensated"

# 4. Original-run exposure indicators ----------------------------------------
# Minimum, optimum and maximum in °C for the bulk water and the inner surface.
# This sets TWBE and TWPE. The separate TLRP curve lives in thapps/indicators.py.
# Set heater and mixing-valve targets in the network workbook.
CTMI_CARDINAL_C = (9.7, 38.5, 48.3)

# 5. Hot-water system flows and volumes ------------------------------------
# To include this table, supply fresh and outlet. Add only the other rows
# that apply to your network. Set HEATER_BOUNDARIES = None for no table.
# Enter link IDs only. Check the start -> end nodes in python run.py --validate.
# Each link must point in the intended flow direction in the INP. The table
# counts reverse flow as negative. Use a list of IDs only for parallel paths.
# See "Which pipes does the flow table measure?" in the main README.
HEATER_BOUNDARIES = {
    # Required. HWH_1, HWH_2 and HWH_3 are in series. Measure each end once.
    "fresh": "HWH_1__inlet",           # Fresh feed entering the first heater.
    "outlet": "HWH_3__outlet",         # Last outlet includes the return to HWH_3.

    # S0 has a central thermostatic mixing valve (TMV).
    "bypass": "C0220-C_CENTRAL_JOIN",  # Fresh water before the return joins.
    "central_tmv_outlet": "TMV_CENTRAL-H0001",  # Mixed water leaving the TMV.

    # S0 has a circulation loop. Measure its total before the two branches.
    "circulation_return": "P_CIRC_OUT-R0005",
    "return_to_heaters": "HP_S0_25_000",       # Return to heater 3 only.
    "return_to_tmv": "R0007-C_CENTRAL_JOIN",  # Before joining the fresh bypass.
}
# S0 needs no separate central_tmv_hot or central_tmv_cold measurements.
# Only the TMV receives the heater outlet. Its cold port receives bypass
# plus return_to_tmv. No independent distribution measurement is needed.
