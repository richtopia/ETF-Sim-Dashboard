/* Run with node tests/test_dashboard.js. Exercise actual browser metric code. */
const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const context = vm.createContext({document: {addEventListener() {}}, window: {}, console});
vm.runInContext(fs.readFileSync('dashboard/app.js', 'utf8'), context);
const result = vm.runInContext(`
    DATA = {risk_free_daily: {'2025-01-02': .0001, '2025-01-03': .0002, '2025-01-06': .0003, '2025-01-07': .0004}};
    const item = {timeseries: {dates: ['2025-01-02', '2025-01-03', '2025-01-06', '2025-01-07'], values: [10000, 10200, 9900, 10300]}};
    const m = recalculateMetricsJS(item, null, null);
    const long = {timeseries: {dates: Array.from({length: 1500}, (_,i) => new Date(Date.UTC(2020,0,1+i)).toISOString().slice(0,10)),
        values: Array.from({length:1500},(_,i)=>10000+i)}};
    const normalized = performanceData(long, Date.parse(long.timeseries.dates[4]), null, true);
    const drawdown = drawdownData(item, Date.parse('2025-01-06'), null);
    const monthly = selectedMonthlyReturns(item, null, null);
    const empty = recalculateMetricsJS(item, Date.parse('2026-01-01'), null);
    ({m, normalized: normalized[0], drawdown: drawdown[0], monthly:monthly[0], empty});
`, context);
const daily = [10200/10000-1-.0002,9900/10200-1-.0003,10300/9900-1-.0004];
const mean = daily.reduce((a,b)=>a+b)/daily.length;
const std = Math.sqrt(daily.reduce((a,b)=>a+(b-mean)**2,0)/(daily.length-1));
assert.equal(result.m.sharpe_ratio, Number((mean/std*Math.sqrt(252)).toFixed(2)));
assert.equal(result.m._peakDate, '2025-01-03');
assert.equal(result.m._troughDate, '2025-01-06');
assert.equal(result.normalized.x, '2020-01-05');
assert.ok(Math.abs(result.normalized.y-10000) < 1e-9);
assert.equal(result.drawdown.y, 0);
assert.ok(Math.abs(result.monthly.return-3) < 1e-9);
assert.equal(result.empty._noData, true);
console.log('Dashboard regressions passed');
