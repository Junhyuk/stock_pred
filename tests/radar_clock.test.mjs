import assert from 'node:assert/strict';
import test from 'node:test';
import { clockPhase, nextCheck } from '../docs/radar/clock.js';

test('foreground checks follow KST boundaries on every day, including Sunday', () => {
  function next(time, complete = false) {
    const current = new Date('2026-12-06T' + time + '+09:00');
    return new Date(current.getTime() + nextCheck(current, complete)).toISOString();
  }
  assert.equal(next('08:09:55'), '2026-12-05T23:10:00.000Z');
  assert.equal(next('08:10:34'), '2026-12-05T23:15:00.000Z');
  assert.equal(next('09:59:59'), '2026-12-06T01:00:00.000Z');
  assert.equal(next('10:00:03'), '2026-12-06T01:30:00.000Z');
  assert.equal(next('23:59:59'), '2026-12-06T23:10:00.000Z');
  assert.equal(next('08:14:51', true), '2026-12-06T23:10:00.000Z');
  assert.equal(clockPhase(new Date('2026-12-07T06:29:59Z')), '2026-12-07-open');
  assert.equal(clockPhase(new Date('2026-12-07T06:30:00Z')), '2026-12-07-closed');
  assert.equal(clockPhase(new Date('2026-12-07T15:00:00Z')), '2026-12-08-waiting');
});
