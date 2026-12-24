"""Run with: python -m unittest discover tests"""
import sys
import threading
import unittest
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'app'))
import jobs  # noqa: E402

NOW = datetime(2026, 12, 24, 12, 0)


class DueTest(unittest.TestCase):
    def test_each_job_follows_its_own_interval(self):
        intervals = jobs.intervals({'scheduler_interval_minutes': 10, 'job_intervals': {'orphaned': 1440}})
        last_runs = {key: NOW - timedelta(minutes=10) for key in jobs.JOBS}
        self.assertEqual(jobs.due(last_runs, intervals, NOW), [key for key in jobs.JOBS if key != 'orphaned'])

    def test_never_run_job_is_due(self):
        last_runs = {key: NOW for key in jobs.JOBS if key != 'rules'}
        self.assertEqual(jobs.due(last_runs, jobs.intervals({}), NOW), ['rules'])

    def test_slightly_early_tick_counts(self):
        last_runs = {key: NOW - timedelta(minutes=9, seconds=58) for key in jobs.JOBS}
        self.assertEqual(jobs.due(last_runs, jobs.intervals({}), NOW), list(jobs.JOBS))


class JobQueueTest(unittest.TestCase):
    def setUp(self):
        self.queue = jobs.JobQueue()
        self.passes = []

    def test_requested_and_due_jobs_run_together_in_order(self):
        self.queue.request(['rules', 'unknown'])
        self.assertTrue(self.queue.run(self.passes.append, find_due=lambda: ['orphaned', 'nohl', 'rules']))
        self.assertEqual(self.passes, [['nohl', 'rules', 'orphaned']])
        self.assertFalse(self.queue.run(self.passes.append))

    def test_request_during_a_pass_runs_after_it(self):
        started, finish = threading.Event(), threading.Event()

        def slow_pass(keys):
            self.passes.append(keys)
            started.set()
            finish.wait(5)

        self.queue.request(['nohl', 'rules'])
        first = threading.Thread(target=self.queue.run, args=(slow_pass,))
        first.start()
        self.assertTrue(started.wait(5))
        self.assertEqual([self.queue.state(k) for k in ('nohl', 'rules', 'orphaned')], ['running', 'queued', None])
        self.queue.request(['rules'])  # still to come in this pass, so not run again after it
        self.queue.done('nohl')
        self.assertEqual([self.queue.state(k) for k in ('nohl', 'rules')], [None, 'running'])

        self.queue.request(['nohl'])
        self.assertEqual(self.queue.state('nohl'), 'queued')
        self.assertFalse(self.queue.run(self.passes.append, find_due=lambda: ['orphaned']))  # a tick doesn't wait
        second = threading.Thread(target=self.queue.run, args=(self.passes.append,), kwargs={'wait': True})
        second.start()
        finish.set()
        first.join(5)
        second.join(5)
        self.assertEqual(self.passes, [['nohl', 'rules'], ['nohl']])

    def test_failed_pass_does_not_block_the_next(self):
        def failing_pass(keys):
            raise RuntimeError('database is locked')

        self.queue.request(['rules'])
        with self.assertRaises(RuntimeError):
            self.queue.run(failing_pass)
        self.assertIsNone(self.queue.state('rules'))
        self.queue.request(['rules'])
        self.assertTrue(self.queue.run(self.passes.append))


class JobResultTest(unittest.TestCase):
    def test_changes_of_all_instances_are_added_up(self):
        result = jobs.JobResult()
        result.enabled = True
        result.add({'tagged': 2, 'untagged': 0})
        self.assertEqual(result.add({'tagged': 1, 'error': 'timed out'}), 'timed out')
        self.assertEqual(result.as_dict(1.23), {'state': 'ok', 'message': '3 tagged.', 'errors': [], 'seconds': 1.2})

    def test_errors_win_over_other_states(self):
        result = jobs.JobResult()
        self.assertEqual(result.as_dict(0)['state'], 'off')
        result.errors.append('timed out')
        self.assertEqual((result.as_dict(0)['state'], result.as_dict(0)['message']), ('error', 'No changes.'))


if __name__ == '__main__':
    unittest.main()
