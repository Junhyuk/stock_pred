// KST has no daylight saving transitions. Align checks with the Android foreground schedule.
export function nextCheck(now, complete) {
  const local = new Date(now.getTime() + 9 * 3600000);
  const midnight = Date.UTC(local.getUTCFullYear(), local.getUTCMonth(), local.getUTCDate()) - 9 * 3600000;
  const minute = local.getUTCHours() * 60 + local.getUTCMinutes();
  const opening = 8 * 60 + 10;
  let next = opening;
  if (minute >= opening) {
    const interval = minute < 600 ? 5 : 30;
    const tick = minute + interval - minute % interval;
    next = complete || tick >= 1440 ? 1440 + opening : tick;
  }
  return Math.max(1, midnight + next * 60000 - now.getTime());
}

// Re-evaluate archive and actual-close visibility even if the site revision stays the same.
export function clockPhase(now) {
  const local = new Date(now.getTime() + 9 * 3600000);
  const minute = local.getUTCHours() * 60 + local.getUTCMinutes();
  const phase = minute < 490 ? 'waiting' : minute < 930 ? 'open' : 'closed';
  return local.toISOString().slice(0, 10) + '-' + phase;
}
