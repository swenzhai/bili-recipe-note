export type Timer = { id: string; label: string; deadline: number; paused?: number };

export function remaining(timer: Timer, now: number) {
  return timer.paused ?? Math.max(0, timer.deadline - now);
}

export function toggleTimer(timer: Timer, now: number): Timer {
  return timer.paused === undefined ? { ...timer, paused: remaining(timer, now) }
    : { ...timer, deadline: now + timer.paused, paused: undefined };
}

export function restoreTimers(raw: string | null): Timer[] {
  try {
    const timers = JSON.parse(raw || '[]');
    if (Array.isArray(timers)) return timers.filter(timer => timer && typeof timer.id === 'string' && typeof timer.label === 'string'
      && Number.isFinite(timer.deadline) && (timer.paused === undefined || (Number.isFinite(timer.paused) && timer.paused >= 0)));
  } catch { return []; }
  return [];
}
