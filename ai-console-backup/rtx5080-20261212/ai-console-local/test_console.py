"""Check exclusive transitions and explicit sharing with an already-running miner."""
import threading
import unittest
from unittest.mock import patch
from types import SimpleNamespace
from console import Machine, Switch


class FakeMachine:
    def __init__(self, failing=None):
        self.job = None
        self.profile = 'ai'
        self.cancel = threading.Event()
        self.calls = []
        self.failing = failing

    def call(self, name):
        self.calls.append(name)
        if self.failing == name:
            raise RuntimeError(name)

    def model_ready(self):
        self.call('preflight')

    def prepare_model_memory(self, say):
        self.call('memory')

    def stop_mining(self, say):
        self.call('stop_mining')

    def start_model(self, say):
        self.call('start_model')

    def stop_model(self, say):
        self.call('stop_model')

    def start_mining(self, say):
        self.call('start_mining')


class SwitchTests(unittest.TestCase):
    def test_shared_model_requires_an_existing_miner(self):
        machine = FakeMachine()
        with patch('console.miners', return_value=[]), self.assertRaises(RuntimeError):
            Switch(machine).run('shared35', lambda _: None)
        self.assertEqual(machine.calls, [])

    def test_shared_model_leaves_miner_running_even_if_model_fails(self):
        for failing in (None, 'start_model'):
            with self.subTest(failing=failing), patch('console.miners', return_value=[12]):
                machine = FakeMachine(failing)
                if failing:
                    with self.assertRaises(RuntimeError):
                        Switch(machine).run('shared35', lambda _: None)
                else:
                    Switch(machine).run('shared35', lambda _: None)
                self.assertEqual(machine.shared, failing is None)
                self.assertEqual(machine.calls, ['preflight', 'memory', 'start_model'])

    def test_memory_check_precedes_gpu_changes(self):
        machine = FakeMachine('memory')
        with self.assertRaises(RuntimeError):
            Switch(machine).run('ai', lambda _: None)
        self.assertEqual(machine.calls, ['preflight', 'memory'])

    def test_online_album_pauses_before_model_ram_check(self):
        with patch('console.album_online', return_value=True), patch('console.control_album') as control, \
                patch('console.psutil.virtual_memory', return_value=SimpleNamespace(available=41 * 1024**3)):
            Machine().prepare_model_memory(lambda _: None)
            control.assert_called_once_with('Pause')

    def test_offline_album_and_insufficient_memory(self):
        with patch('console.album_online', return_value=False), patch('console.control_album') as control, \
                patch('console.psutil.virtual_memory', return_value=SimpleNamespace(available=27 * 1024**3)):
            with self.assertRaisesRegex(RuntimeError, '28 GiB'):
                Machine().prepare_model_memory(lambda _: None)
            control.assert_not_called()

    def test_missing_model_leaves_mining_untouched(self):
        machine = FakeMachine('preflight')
        with self.assertRaises(RuntimeError):
            Switch(machine).run('ai', lambda _: None)
        self.assertEqual(machine.calls, ['preflight'])

    def test_switch_to_other_model_unloads_before_launch(self):
        machine = FakeMachine()
        machine.job = object()
        Switch(machine).run('ai35', lambda _: None)
        self.assertEqual(machine.calls, ['stop_model', 'preflight', 'memory', 'stop_mining', 'start_model'])
        self.assertEqual(machine.profile, 'ai35')

    def test_album_can_start_alongside_qwen_only(self):
        machine = FakeMachine()
        machine.job = object()
        with patch('console.control_album') as control:
            with self.assertRaisesRegex(RuntimeError, '125B'):
                Switch(machine).run('album_start', lambda _: None)
            machine.profile = 'ai35'
            Switch(machine).run('album_start', lambda _: None)
            control.assert_called_once_with('Start')

    def test_miner_stop_failure_prevents_model_start(self):
        machine = FakeMachine('stop_mining')
        switch = Switch(machine)
        with self.assertRaises(RuntimeError):
            switch.run('ai', lambda _: None)
        self.assertNotIn('start_model', machine.calls)
        self.assertFalse(switch.lock.locked())

    def test_model_stop_failure_prevents_mining_start(self):
        machine = FakeMachine('stop_model')
        with self.assertRaises(RuntimeError):
            Switch(machine).run('mining', lambda _: None)
        self.assertNotIn('start_mining', machine.calls)

    def test_reentrant_switch_refused(self):
        machine = FakeMachine()
        switch = Switch(machine)
        switch.lock.acquire()
        with self.assertRaises(RuntimeError):
            switch.run('mining', lambda _: None)
        self.assertEqual(machine.calls, [])

    def test_already_running_model_does_not_recheck_ram_or_restart(self):
        machine = FakeMachine()
        machine.job = object()
        Switch(machine).run('ai', lambda _: None)
        self.assertEqual(machine.calls, [])

    def test_mining_only_starts_after_ai_exit(self):
        machine = FakeMachine()
        with patch('console.miners', return_value=[]):
            Switch(machine).run('mining', lambda _: None, allow_start=True)
        self.assertEqual(machine.calls, ['stop_model', 'start_mining'])

    def test_mode_changes_do_not_restart_a_running_miner(self):
        with patch('console.miners', return_value=[12]):
            for action in ('mining', 'light'):
                machine = FakeMachine()
                Switch(machine).run(action, lambda _: None)
                self.assertEqual(machine.calls, ['stop_model'])
            machine = FakeMachine()
            Switch(machine).run('daily', lambda _: None)
            self.assertEqual(machine.calls, ['preflight', 'memory', 'start_model'])

    def test_shared_start_needs_consent_if_miner_disappeared(self):
        for action in ('daily', 'light', 'mining'):
            machine = FakeMachine()
            with patch('console.miners', return_value=[]), self.assertRaises(RuntimeError):
                Switch(machine).run(action, lambda _: None)
            self.assertNotIn('start_mining', machine.calls)

    def test_game_and_quiet_release_both(self):
        for action in ('game', 'quiet'):
            machine = FakeMachine()
            Switch(machine).run(action, lambda _: None)
            self.assertEqual(machine.calls, ['stop_model', 'stop_mining'])


if __name__ == '__main__':
    unittest.main()
