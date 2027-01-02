// The only script that changes the chart: it sets the resolution and the symbol.
const target = ARGS.symbol;
const timeframe = ARGS.timeframe;
const waitMs = ARGS.waitMs || 20000;

// Waits until the chart calls back or the promise it returns settles, whichever comes first, so a chart API that
// answers only with the promise does not wait out every switch. timedOut is true when neither happens within
// waitMs. answer is the true or false the promise resolved to, and null when the chart only called back, said
// something else or said nothing: the chart's own yes or no to the change (TradingView Desktop 3.5.1, probed
// 2027-01-02: false when it refuses, and then it does not call back).
function settle(start) {
  return new Promise((resolve) => {
    let timer = null;
    const finish = (timedOut, answer) => {
      if (timer === null) return;
      clearTimeout(timer);
      timer = null;
      resolve({ timedOut, answer });
    };
    timer = setTimeout(() => finish(true, null), waitMs);
    const returned = start(() => finish(false, null));
    if (returned && typeof returned.then === 'function') {
      returned.then((value) => finish(false, typeof value === 'boolean' ? value : null), () => finish(false, null));
    }
  });
}

const before = { symbol: chart.symbol(), resolution: chart.resolution() };
let timedOut = false;
// What the chart said when asked for another resolution; null when it was not asked.
let resolutionAnswer = null;
if (timeframe && chart.resolution() !== timeframe) {
  const asked = await settle((done) => chart.setResolution(timeframe, done));
  timedOut = asked.timedOut;
  resolutionAnswer = asked.answer;
}
if (chart.symbol() !== target) {
  timedOut = (await settle((done) => chart.setSymbol(target, done))).timedOut || timedOut;
}
return {
  before,
  after: { symbol: chart.symbol(), listedSymbol: listedSymbol(), resolution: chart.resolution() },
  timedOut,
  resolutionAnswer,
};
