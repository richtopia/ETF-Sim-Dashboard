"""Exercise the actual CLI without patching any loader or network provider."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np
import pandas as pd
import pandas_market_calendars as mcal


class LocalDataTest(unittest.TestCase):
    def test_local_provider_all_strategies(self):
        start,end = "2025-01-15","2025-04-30"
        idx = mcal.get_calendar("NYSE").schedule("2023-12-12",end).index
        groups = {u: [f"{u.upper()}{i}" for i in range(12)] for u in ("sp500","efa","eem")}
        equities = sum(groups.values(),[])
        tickers = equities + ["SPY","^VIX","IEF","EFA","EEM","VT","OEF","IAU"]
        rng=np.random.default_rng(17)
        prices = pd.DataFrame(50*np.exp(np.cumsum(rng.normal(.0009,.008,(len(idx),len(tickers))),axis=0)),index=idx,columns=tickers)
        prices["^VIX"]=np.where(np.arange(len(idx))%30<10,31,15)
        with tempfile.TemporaryDirectory() as tmp:
            directory=Path(tmp)
            prices.to_csv(directory/"adjusted_close.csv")
            prices.to_csv(directory/"close.csv")
            pd.DataFrame([{"date":idx[0], "universe":u, "ticker":t, "sector":str(i%6)}
                for u,ts in groups.items() for i,t in enumerate(ts)]).to_csv(directory/"membership.csv",index=False)
            price_caps=prices[equities]*1e8
            price_caps.index.name="available_date"
            price_caps.columns.name="ticker"
            price_caps.stack().rename("market_cap_usd").reset_index().to_csv(directory/"market_caps.csv",index=False)
            dates=idx.strftime("%Y-%m-%d").tolist()
            scores=np.where(np.arange(len(idx))%32<16,65,20).tolist()
            risk={"meta":{"macro_vintage":"point_in_time"},"dates":dates,"composite":scores,
                  "components":{"curve_resteepening":scores},
                  "defensive_sleeve":{"gold_weight":[.5]*len(idx),"gold_price_series":{"dates":dates,"values":prices.IAU.tolist()},
                                      "dtb3_series":{"dates":dates,"values":[4]*len(idx)}}}
            (directory/"risk.json").write_text(json.dumps(risk))
            args=[sys.executable,"run_backtest.py","--start",start,"--end",end,
                  "--market-data-dir",str(directory),"--risk-kpi-file",str(directory/"risk.json"),
                  "--output",str(directory/"results.json"),"--min-coverage","1","--allow-biased-data","--no-cache"]
            done=subprocess.run(args,text=True,capture_output=True)
            self.assertEqual(done.returncode,0,done.stderr)
            data=json.loads((directory/"results.json").read_text())
            self.assertEqual(len(data["etfs"]),8)
            self.assertEqual(len(data["benchmarks"]),6)
            self.assertEqual(data["meta"]["coverage"]["source"],"supplied local historical files")
            self.assertTrue(all(row["price_coverage"]==1
                                for rows in data["meta"]["coverage"]["rebalances"].values() for row in rows))
            self.assertTrue(all(row.get("capitalization_coverage",1)==1
                                for rows in data["meta"]["coverage"]["rebalances"].values() for row in rows))
            self.assertTrue(all(item["timeseries"]["values"][0]==10000 for item in data["etfs"]+data["benchmarks"]))


if __name__ == "__main__":
    unittest.main()
