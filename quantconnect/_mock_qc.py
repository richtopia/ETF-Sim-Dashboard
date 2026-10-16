"""Shared mock of the QuantConnect (LEAN) snake_case API for local testing.

Import BEFORE importing quantconnect/ult_hybrid.py. Provides a minimal
QCAlgorithm base class plus the QuantConnect package surface the strategy uses.
"""

import sys
import types

import pandas as pd

# ---------------------------------------------------------------------------
# QuantConnect package
# ---------------------------------------------------------------------------
qc_pkg = types.ModuleType("QuantConnect")


class Resolution(object):
    DAILY = "DAILY"
    MINUTE = "MINUTE"


class DataNormalizationMode(object):
    ADJUSTED = "ADJUSTED"
    RAW = "RAW"


qc_pkg.Resolution = Resolution
qc_pkg.DataNormalizationMode = DataNormalizationMode

alg_pkg = types.ModuleType("QuantConnect.Algorithm")
alg_pkg.__path__ = []


class FakeSymbol(object):
    def __init__(self, ticker):
        self.value = ticker

    def __hash__(self):
        return hash(self.value)

    def __eq__(self, other):
        return isinstance(other, FakeSymbol) and other.value == self.value

    def __repr__(self):
        return "Symbol(%s)" % self.value


class FakeSecurity(object):
    def __init__(self, ticker):
        self.symbol = FakeSymbol(ticker)

    def set_leverage(self, x):
        pass

    def set_data_normalization_mode(self, x):
        pass


class FakeTransactions(object):
    def __init__(self):
        self.orders = []

    def get_open_orders(self):
        return list(self.orders)

    def cancel_order(self, order_id):
        self.orders = [o for o in self.orders if o.id != order_id]


class FakePosition(object):
    def __init__(self, invested):
        self.invested = invested


class FakePortfolio(object):
    """dict-like with .keys, .invested positions."""

    def __init__(self):
        self._data = {}

    def __getitem__(self, symbol):
        if symbol not in self._data:
            self._data[symbol] = FakePosition(False)
        return self._data[symbol]

    @property
    def keys(self):
        return list(self._data.keys())

    def set_invested(self, symbol, invested):
        self._data[symbol] = FakePosition(invested)


class QCAlgorithm(object):
    """Minimal mock covering the QC API surface used by ult_hybrid.py."""

    def __init__(self):
        self._securities = {}
        self._symbols = []
        self.transactions = FakeTransactions()
        self._portfolio = FakePortfolio()
        self._orders = []
        self._log = []
        self._plots = []
        self.time = None  # set by tests
        self.settings = types.SimpleNamespace()
        self._price_df = None  # wide DataFrame served by history
        self._scheduled = []
        self._benchmark = None

    # --- API surface ---------------------------------------------------
    def add_equity(self, ticker, resolution=None):
        security = FakeSecurity(ticker)
        self._securities[ticker] = security
        return security

    def set_benchmark(self, ticker):
        self._benchmark = ticker

    def set_start_date(self, *a):
        pass

    def set_end_date(self, *a):
        pass

    def set_cash(self, *a):
        pass

    @property
    def portfolio(self):
        return self._portfolio

    @property
    def date_rules(self):
        return types.SimpleNamespace(
            month_start=lambda *a, **k: "month_start",
            month_end=lambda *a, **k: "month_end")

    @property
    def time_rules(self):
        return types.SimpleNamespace(
            after_market_open=lambda *a, **k: "after_market_open",
            before_market_open=lambda *a, **k: "before_market_open",
            at=lambda *a, **k: "at")

    @property
    def schedule(self):
        return types.SimpleNamespace(on=lambda *a: self._scheduled.append(a))

    def history(self, symbols, periods, resolution):
        wide = self._price_df
        if wide is None:
            raise ValueError("mock price data not set")
        sub = wide.iloc[-periods:]
        # LEAN keys the returned columns by Symbol objects
        rename = {}
        for ticker, security in self._securities.items():
            if ticker in sub.columns:
                rename[ticker] = security.symbol
        sub = sub.rename(columns=rename)
        stacked = sub.stack()
        df = pd.DataFrame({"close": stacked})
        df.index.names = ["time", "symbol"]
        return df

    def set_holdings(self, symbol, weight):
        self._orders.append((symbol.value, weight))
        self._portfolio.set_invested(symbol, weight > 0)

    def log(self, msg):
        self._log.append(msg)

    def plot(self, *a):
        self._plots.append(a)

    def symbol(self, ticker):
        return FakeSymbol(ticker)


def install_mock():
    alg_pkg.QCAlgorithm = QCAlgorithm
    sys.modules["QuantConnect"] = qc_pkg
    sys.modules["QuantConnect.Algorithm"] = alg_pkg
    return QCAlgorithm
