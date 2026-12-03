"""Bounded state-transition summaries, never one diagnostic row per frame."""
import threading
import time
from .log_context import new_trace
from .listener_logs import event


class RepeatedEvents:
    def __init__(self, interval=60, clock=None, *, emit_summaries=True):
        self.interval, self.clock = interval, clock or (lambda: time.monotonic())
        self.emit_summaries = emit_summaries
        self.states = {}
        self.lock = threading.RLock()

    def observe(self, key, state, category, cause, action, outcome, *, level='INFO', trace_id=None, event_code=None, **context):
        now = self.clock()
        with self.lock:
            previous = self.states.get(key)
            if previous and previous['state'] == state:
                previous['count'] += 1
                if not self.emit_summaries or now - previous['reported'] < self.interval or level == 'INFO':
                    return
                previous['reported'] = now
                event(category, cause, action, outcome, level=level, trace_id=previous['trace'],
                      event_code=(event_code + '.summary') if event_code else (key + '.summary'),
                      count=previous['count'], duration_seconds=round(now-previous['start'], 3), **context)
                return
            if previous and previous['level'] != 'INFO':
                event(category, '上一状态已结束', '汇总上一状态',
                      f"累计 {previous['count']} 次，持续 {now-previous['start']:.1f} 秒；后续状态见下一条",
                      level=previous['level'], trace_id=previous['trace'], event_code=key + '.ended',
                      count=previous['count'], duration_seconds=round(now-previous['start'], 3), **context)
            # Recovery retains the incident identity; a new incident gets a new ID.
            trace = trace_id or (previous['trace'] if previous and previous['level'] != 'INFO' and level == 'INFO' else new_trace())
            self.states[key] = dict(state=state, count=1, start=now, reported=now, level=level, trace=trace)
            event(category, cause, action, outcome, level=level, trace_id=trace,
                  event_code=event_code or (key + '.changed'), count=1, duration_seconds=0, **context)
