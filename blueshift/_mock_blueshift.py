"""Shared mock of the blueshift.api module for local testing of ult_hybrid.py.

Provides a minimal importable namespace so the strategy module can be loaded
locally. Import this BEFORE importing blueshift/ult_hybrid.py.
"""

import sys
import types


def install_mock():
    api = types.ModuleType("blueshift.api")
    pkg = types.ModuleType("blueshift")

    def _dummy(*args, **kwargs):
        return None

    for name in [
        "symbol", "schedule_function", "order_target_percent",
        "get_open_orders", "cancel_order", "set_benchmark", "record",
        "log_info", "get_datetime", "get_open_positions",
    ]:
        setattr(api, name, _dummy)

    date_rules = types.ModuleType("blueshift.date_rules")
    for name in ["month_start", "month_end", "week_start", "week_end", "every_day"]:
        setattr(date_rules, name, _dummy)
    time_rules = types.ModuleType("blueshift.time_rules")
    for name in ["market_open", "market_close", "every_minute"]:
        setattr(time_rules, name, _dummy)

    api.date_rules = date_rules
    api.time_rules = time_rules

    sys.modules["blueshift"] = pkg
    sys.modules["blueshift.api"] = api
    sys.modules["blueshift.date_rules"] = date_rules
    sys.modules["blueshift.time_rules"] = time_rules
    return api
