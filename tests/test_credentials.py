"""Offline tests for user-scoped credential persistence and session restoration."""

import json
import os
import queue
import tempfile
import tkinter as tk
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from app import credentials
from app import main as gui


class CredentialTempTest(unittest.TestCase):
    def setUp(self):
        preferred = Path(os.environ.get('LOCALAPPDATA', '')) / 'Temp' / 'opencode'
        self.temp = tempfile.TemporaryDirectory(dir=preferred if preferred.is_dir() else None)
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        self.path = self.folder/'api_key.dpapi'
        self.secrets = {}
        self.backend = Mock()
        self.backend.get_password.side_effect = lambda service, account: self.secrets.get((service, account))
        self.backend.set_password.side_effect = lambda service, account, token: self.secrets.__setitem__((service, account), token)
        self.backend.delete_password.side_effect = lambda service, account: self.secrets.pop((service, account), None)
        self.backend_patch = patch('app.credentials._secure_backend',return_value=self.backend)
        self.backend_patch.start(); self.addCleanup(self.backend_patch.stop)


class CredentialTests(CredentialTempTest):
    def test_missing_key_and_forgetting_remove_both_stores(self):
        self.assertEqual(credentials.load_api_key(self.path), '')
        self.path.write_bytes(b'old protected data')
        self.secrets[(credentials.SERVICE, credentials.ACCOUNT)] = 'synthetic key'
        with patch('app.credentials._crypt', side_effect=AssertionError('should not encrypt')):
            credentials.save_api_key(self.path, '')
            credentials.save_api_key(self.path, '   ')
        self.assertFalse(self.path.exists())
        self.assertEqual(self.secrets, {})

    def test_keyring_roundtrip_writes_no_local_token_file(self):
        credentials.save_api_key(self.path, 'synthetic-test-token')
        self.assertEqual(credentials.load_api_key(self.path), 'synthetic-test-token')
        self.assertEqual(list(self.folder.iterdir()), [])

    @unittest.skipUnless(os.name == 'nt', 'Windows DPAPI integration test')
    def test_real_dpapi_key_migrates_to_keyring_only_after_verification(self):
        token = 'synthetic-test-token-not-a-real-secret'
        data = credentials._crypt(token.encode())
        self.path.write_bytes(data)
        self.assertNotIn(token.encode(), data)
        self.assertEqual(credentials.load_api_key(self.path), token)
        self.assertEqual(self.secrets[(credentials.SERVICE, credentials.ACCOUNT)], token)
        self.assertFalse(self.path.exists())

    def test_crypto_failure_never_falls_back_to_plaintext_or_replaces_old_key(self):
        self.path.write_bytes(b'previous encrypted key')
        self.backend.set_password.side_effect = RuntimeError('unavailable')
        with self.assertRaises(OSError):
            credentials.save_api_key(self.path, 'new secret')
        self.assertEqual(self.path.read_bytes(), b'previous encrypted key')

    def test_corrupt_key_reports_safe_error_and_preserves_file(self):
        self.path.write_bytes(b'invalid encrypted file')
        with self.assertRaises(OSError):
            credentials.load_api_key(self.path)
        self.assertEqual(self.path.read_bytes(), b'invalid encrypted file')

    def test_migration_failure_preserves_legacy_file(self):
        self.path.write_bytes(b'encrypted legacy')
        self.backend.set_password.side_effect = RuntimeError('locked')
        with patch('app.credentials._crypt', return_value=b'legacy-token'), self.assertRaises(OSError):
            credentials.load_api_key(self.path)
        self.assertEqual(self.path.read_bytes(), b'encrypted legacy')

    def test_locked_keyring_failure_is_sanitized(self):
        self.backend.get_password.side_effect = RuntimeError('secret-must-not-leak')
        with self.assertRaises(OSError) as caught:
            credentials.load_api_key(self.path)
        self.assertNotIn('secret-must-not-leak',str(caught.exception))

    def test_failed_verification_keeps_legacy_copy(self):
        self.path.write_bytes(b'encrypted legacy')
        self.backend.get_password.side_effect = [None, None]
        with patch('app.credentials._crypt', return_value=b'legacy-token'), self.assertRaises(OSError):
            credentials.load_api_key(self.path)
        self.assertTrue(self.path.exists())


class SessionSettingsTests(CredentialTempTest):
    def setUp(self):
        super().setUp()
        self.settings = self.folder/'settings.json'
        self.patcher = patch.object(gui, 'SETTINGS_FILE', self.settings)
        self.patcher.start(); self.addCleanup(self.patcher.stop)
        self.legacy = patch.object(gui, 'LEGACY_SETTINGS_FILE', self.folder/'legacy.json')
        self.legacy.start(); self.addCleanup(self.legacy.stop)
        self.interpreters = []

    def state(self):
        interpreter = tk.Tcl()
        self.interpreters.append(interpreter)
        app = object.__new__(gui.App)
        app.q = queue.Queue(); app.root = Mock()
        app.up_auth = tk.StringVar(interpreter)
        app.up_course = tk.StringVar(interpreter)
        app.up_assign = tk.StringVar(interpreter)
        app.remember_api_key = tk.BooleanVar(interpreter, value=True)
        return app

    def test_api_key_course_and_assignment_restored_in_new_session(self):
        first = self.state()
        first.up_auth.set('synthetic-session-key')
        first.up_course.set('123456')
        first.up_assign.set('789012')
        with patch('app.main.messagebox.showwarning') as warning:
            first._save_upload_fields()
            warning.assert_not_called()
        saved = json.loads(self.settings.read_text())
        self.assertNotIn('synthetic-session-key', self.settings.read_text())
        self.assertTrue(saved['remember_api_key'])
        second = self.state()
        second._restore_upload_fields()
        self.assertEqual(second.up_auth.get(), 'synthetic-session-key')
        self.assertEqual(second.up_course.get(), '123456')
        self.assertEqual(second.up_assign.get(), '789012')

    def test_unchecking_remember_removes_saved_key_and_keeps_current_session(self):
        app = self.state(); app.up_auth.set('session-only'); app.up_course.set('123456')
        self.path.write_bytes(b'protected previous key')
        app.remember_api_key.set(False)
        app._remember_changed()
        self.assertFalse(self.path.exists())
        self.assertEqual(app.up_auth.get(), 'session-only')
        second = self.state()
        with patch('app.main.load_api_key') as load:
            second._restore_upload_fields()
            load.assert_not_called()
        self.assertFalse(second.remember_api_key.get())
        self.assertEqual(second.up_auth.get(), '')
        self.assertEqual(second.up_course.get(), '123456')

    def test_save_failure_is_visible_and_does_not_clear_current_key(self):
        app = self.state(); app.up_auth.set('session-key')
        with patch('app.main.save_api_key', side_effect=OSError('storage error')), patch('app.main.messagebox.showwarning') as warning:
            app._save_upload_fields()
            warning.assert_called_once()
            self.assertNotIn('session-key', str(warning.call_args))
        self.assertEqual(app.up_auth.get(), 'session-key')

    def test_locked_saved_key_does_not_prevent_launch(self):
        app = self.state()
        with patch('app.main.load_api_key', side_effect=OSError('unavailable')):
            app._restore_upload_fields()
        self.assertEqual(app.up_auth.get(), '')
        self.assertIn('could not be unlocked', app.q.get_nowait()[1])

    def test_session_only_mode_does_not_require_keyring_on_every_save(self):
        app = self.state(); app.remember_api_key.set(False)
        with patch('app.main.save_api_key') as save:
            app._save_upload_fields()
            save.assert_not_called()


class BackendSelectionTests(unittest.TestCase):
    def backend(self, module):
        return type('TestBackend', (), {'__module__':module,'priority':5})()

    def test_accepts_native_windows_macos_and_linux_stores(self):
        for module in credentials.SECURE_BACKENDS:
            backend = self.backend(module)
            with self.subTest(module=module), patch('app.credentials.keyring.get_keyring', return_value=backend):
                self.assertIs(credentials._secure_backend(),backend)

    def test_rejects_plaintext_null_and_unknown_backends(self):
        for module in ('keyrings.alt.file','keyring.backends.null','keyring.backends.fail','unknown'):
            with self.subTest(module=module), patch('app.credentials.keyring.get_keyring',return_value=self.backend(module)):
                with self.assertRaises(OSError):
                    credentials._secure_backend()

    def test_chain_uses_secure_backend_not_plaintext_fallback(self):
        chain = self.backend('keyring.backends.chainer')
        secure = self.backend('keyring.backends.SecretService')
        chain.backends = [self.backend('keyrings.alt.file'),secure]
        with patch('app.credentials.keyring.get_keyring',return_value=chain):
            self.assertIs(credentials._secure_backend(),secure)


if __name__ == '__main__':
    unittest.main()
