"""只有当前安装实际启动的服务才能被认领。"""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import psutil


class ServiceCommonTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def test_reused_pid_rejected(self):
        from capy.service import common
        spec = common.ServiceSpec(self.root, Path(sys.executable), self.root, 'user')
        record = common.Instance(os.getpid(), psutil.Process().create_time() - 30, 8765, 'f' * 32)
        path = self.root / '.capy/runtime/service.json'
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(vars(record)), encoding='utf8')
        with patch.object(psutil.Process, 'cmdline', return_value=spec.argv()):
            self.assertIsNone(common.read_instance(spec))

    def test_other_root_rejected(self):
        from capy.service import common
        spec = common.ServiceSpec(self.root, Path(sys.executable), self.root, 'user')
        other = common.ServiceSpec(self.root / 'second', spec.python, self.root, 'user')
        with self.assertRaises(common.ServiceError):
            common.require_owned(spec, common.Registration(other, True, True))
        with self.assertRaises(common.ServiceError):
            common.require_owned(spec, common.Registration(None, True, False))

    def test_wrong_nonce_ignored(self):
        from capy.service import common
        spec = common.ServiceSpec(self.root, Path(sys.executable), self.root, 'user')
        record = common.Instance(123, 100, 8765, 'a' * 32)
        old = common.Instance(123, 100, 8765, 'b' * 32)
        directory = self.root / '.capy/runtime'
        directory.mkdir(parents=True)
        common.stop_path(spec, old).touch()
        self.assertFalse(common.stop_path(spec, record).exists())
        self.assertEqual(common.stop_path(spec, record).parent, directory)

    def test_log_rejects_hardlink_on_initial_open_and_reopen(self):
        from capy.service.logs import file_handler
        from capy.storage import private_dir
        target = private_dir(self.root / '.capy/logs') / 'capy.log'
        other = self.root / 'untouched.json'
        other.write_text('{}', encoding='utf8')
        os.link(other, target)
        with self.assertRaises(OSError):
            file_handler(target, 128, 1).close()
        target.unlink()
        handler = file_handler(target, 128, 1)
        self.addCleanup(handler.close)
        handler.close()
        target.unlink()
        os.link(other, target)
        with self.assertRaises(OSError):
            handler._open().close()
        self.assertEqual(other.read_bytes(), b'{}')

    def test_log_rotates_diagnostics(self):
        import logging
        from capy.service.logs import file_handler

        target = self.root / 'capy.log'
        handler = file_handler(target, 128, 2)
        logger = logging.Logger('capy.test')
        logger.addHandler(handler)
        try:
            for i in range(30):
                logger.info('diagnostic %d', i)
        finally:
            handler.close()
        latest = target.read_text(encoding='utf8')
        self.assertIn('diagnostic 29', latest)
        self.assertNotIn('diagnostic 0', latest)
        self.assertTrue(target.with_name('capy.log.1').exists())
        self.assertFalse(target.with_name('capy.log.3').exists())
