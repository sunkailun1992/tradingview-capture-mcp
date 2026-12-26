// Standalone: opens one layout in a new tab, as a link on this page would, and leaves this page as it is. Only
// reopen-layout runs it. The address is always this site's own /chart/<layout>/, never one from the caller.
const layout = ARGS.layout;
const onSite =
  window.location.protocol === 'https:' && /(^|\.)tradingview\.com$/.test(window.location.hostname);
if (!onSite || typeof layout !== 'string' || !/^[A-Za-z0-9]{4,32}$/.test(layout)) return { requested: false };
// TradingView Desktop opens the tab itself and gives the page no window, so the result says nothing: the caller
// finds the new tab in the DevTools target list.
window.open(`${window.location.origin}/chart/${layout}/`, '_blank');
return { requested: true };
