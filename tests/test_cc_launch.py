import json
import os
import stat
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from capy.cc_switch import CCSwitch, SwitchError
from capy import cc_launch, config, launch_preview


class CcLaunchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cwd = self.root / 'project'
        self.cwd.mkdir()
        self.claude = self.root / 'claude'
        self.claude.mkdir()
        for context in (patch.object(config, 'CLAUDE_DIR', self.claude),
                        patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': str(self.claude),
                                                'HTTPS_PROXY': 'proxy', 'ANTHROPIC_API_KEY': 'old',
                                                'claude_code_subagent_model': 'old'})):
            context.start()
            self.addCleanup(context.stop)
        self.cc = CCSwitch(self.claude)

    def plan(self, profile='glm', args=(), model=None, **kwargs):
        choice = dict(profile=profile, mode='profile' if profile else 'native', model=model,
                      source='session', model_source='session' if model else None, ignored_model=False)
        return cc_launch.resolve_launch(self.cc, cwd=str(self.cwd), choice=choice, args=list(args), **kwargs)

    def init(self):
        self.cc.init('SECRET-TOKEN-VALUE', 'https://example.invalid')
        self.cc.sync()

    def test_preview_does_not_override_launch(self):
        (self.claude / 'settings.json').write_text('{"model":"model-a"}', encoding='utf8')
        (self.cwd / '.claude').mkdir()
        (self.cwd / '.claude/settings.local.json').write_text('{"enabledPlugins":{}}', encoding='utf8')
        with patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': str(self.claude)}, clear=True):
            ctx = cc_launch.launch_context(self.cc, cwd=str(self.cwd), args=[])
            before = self.plan(None, context=ctx)
            item = cc_launch.native_preview(ctx)
            after = self.plan(None, context=ctx)
        self.assertEqual(item['model'], dict(value='model-a', source='user', state='estimated'))
        self.assertEqual(item['source'], 'user')
        self.assertIsNone(after.model)
        self.assertEqual((before.args, before.fingerprint, before.host_fingerprint),
                         (after.args, after.fingerprint, after.host_fingerprint))

    def test_mixed_preview_hides_url_and_token(self):
        (self.claude / 'settings.json').write_text('{"model":"model-a"}', encoding='utf8')
        (self.cwd / '.claude').mkdir()
        local = self.cwd / '.claude/settings.local.json'
        with patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': str(self.claude)}, clear=True):
            for url, expected in [('https://example.invalid/private?token=secret', 'example.invalid'),
                                  ('https://user:secret@example.invalid/path', None),
                                  ('https://sk-ant-api03-abcdefghijklmnopqrstuvwxyz.invalid', None),
                                  ('ftp://example.invalid', None)]:
                local.write_text(json.dumps({'env': {'ANTHROPIC_BASE_URL': url}}), encoding='utf8')
                item = cc_launch.native_preview(cc_launch.launch_context(self.cc, cwd=str(self.cwd), args=[]))
                self.assertEqual(item['host']['value'], expected)
                self.assertNotIn('secret', str(item))
                self.assertNotIn('/private', str(item))
            self.assertEqual(item['host']['state'], 'unknown')
            local.write_text('{"env":{"ANTHROPIC_BASE_URL":"https://example.invalid/path"}}', encoding='utf8')
            item = cc_launch.native_preview(cc_launch.launch_context(self.cc, cwd=str(self.cwd), args=[]))
            self.assertEqual(item['source'], 'mixed')
            self.assertEqual(item['host']['source'], 'local')

    def test_preview_respects_setting_sources(self):
        (self.claude / 'settings.json').write_text('{"model":"user-model","effortLevel":"high"}', encoding='utf8')
        (self.cwd / '.claude').mkdir()
        (self.cwd / '.claude/settings.json').write_text('{"model":"project-model"}', encoding='utf8')
        with patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': str(self.claude)}, clear=True):
            args = ['--setting-sources=user', '--settings={"model":"sonnet"}', '--effort=low']
            item = cc_launch.native_preview(cc_launch.launch_context(self.cc, cwd=str(self.cwd), args=args))
            self.assertEqual(item['model'], dict(value='sonnet', source='settings', state='estimated'))
            self.assertEqual(item['effort'], dict(value='low', source='args', state='estimated'))
            item = cc_launch.native_preview(cc_launch.launch_context(self.cc, cwd=str(self.cwd), args=['--setting-sources=project']))
            self.assertEqual(item['model']['value'], 'project-model')
            self.assertEqual(item['effort']['source'], 'claude')

    def test_preview_precedence_matches_cli_and_unreadable_layers_are_unknown(self):
        user = self.claude / 'settings.json'
        local = self.cwd / '.claude' / 'settings.local.json'
        local.parent.mkdir()
        user.write_text('{"model":"model-a","env":{"ANTHROPIC_MODEL":"model-b"}}', encoding='utf8')
        with patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': str(self.claude)}, clear=True):
            # 设置层 env.ANTHROPIC_MODEL 压过同层或其它层的顶层 model。
            item = cc_launch.native_preview(cc_launch.launch_context(self.cc, cwd=str(self.cwd), args=[]))
            self.assertEqual(item['model'], dict(value='model-b', source='user', state='estimated'))
            item = cc_launch.native_preview(cc_launch.launch_context(self.cc, cwd=str(self.cwd), args=['--model=chosen']))
            self.assertEqual(item['model'], dict(value='chosen', source='args', state='estimated'))
        # 本地 env 压过全局 model；设置层 env 压过父环境和本地顶层 model。
        user.write_text(json.dumps({'model': 'user-model', 'env': {
            'ANTHROPIC_MODEL': 'user-env', 'ANTHROPIC_BASE_URL': 'https://user.invalid'}}), encoding='utf8')
        local.write_text(json.dumps({'model': 'local-model',
                                     'env': {'ANTHROPIC_MODEL': 'local-env'}}), encoding='utf8')
        with patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': str(self.claude)}, clear=True):
            item = cc_launch.native_preview(cc_launch.launch_context(self.cc, cwd=str(self.cwd), args=[]))
            self.assertEqual(item['model'], dict(value='local-env', source='local', state='estimated'))
            self.assertEqual(item['host'], dict(value='user.invalid', source='user', state='estimated'))
            self.assertEqual(item['source'], 'mixed')
        # 设置层 env 接口地址压过父环境；设置层没有该键时父环境生效。
        with patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': str(self.claude),
                                     'ANTHROPIC_BASE_URL': 'https://parent.invalid'}, clear=True):
            item = cc_launch.native_preview(cc_launch.launch_context(self.cc, cwd=str(self.cwd), args=[]))
            self.assertEqual(item['host'], dict(value='user.invalid', source='user', state='estimated'))
        user.write_text(json.dumps({'model': 'user-model'}), encoding='utf8')
        with patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': str(self.claude),
                                     'ANTHROPIC_BASE_URL': 'https://parent.invalid'}, clear=True):
            item = cc_launch.native_preview(cc_launch.launch_context(self.cc, cwd=str(self.cwd), args=[]))
            self.assertEqual(item['host'], dict(value='parent.invalid', source='env', state='estimated'))
        user.write_text(json.dumps({'model': 'user-model'}), encoding='utf8')
        with patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': str(self.claude)}, clear=True):
            item = cc_launch.native_preview(cc_launch.launch_context(self.cc, cwd=str(self.cwd), args=[]))
            self.assertEqual(item['model'], dict(value='local-env', source='local', state='estimated'))
        # 没有 env.ANTHROPIC_MODEL 时顶层 model 按 local > user 合并；父环境变量又压过顶层 model。
        local.write_text(json.dumps({'model': 'local-model'}), encoding='utf8')
        with patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': str(self.claude)}, clear=True):
            item = cc_launch.native_preview(cc_launch.launch_context(self.cc, cwd=str(self.cwd), args=[]))
            self.assertEqual(item['model'], dict(value='local-model', source='local', state='estimated'))
        with patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': str(self.claude), 'ANTHROPIC_MODEL': 'parent-model'}, clear=True):
            item = cc_launch.native_preview(cc_launch.launch_context(self.cc, cwd=str(self.cwd), args=[]))
            self.assertEqual(item['model'], dict(value='parent-model', source='env', state='estimated'))
        local.write_text(json.dumps({'env': {'ANTHROPIC_MODEL': 'local-env'}}), encoding='utf8')
        with patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': str(self.claude), 'ANTHROPIC_MODEL': 'parent-model'}, clear=True):
            item = cc_launch.native_preview(cc_launch.launch_context(self.cc, cwd=str(self.cwd), args=[]))
            self.assertEqual(item['model'], dict(value='local-env', source='local', state='estimated'))
        # 空的设置层 env 遮蔽父环境，回落到顶层 model。
        local.write_text(json.dumps({'env': {'ANTHROPIC_MODEL': ''}}), encoding='utf8')
        with patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': str(self.claude), 'ANTHROPIC_MODEL': 'parent-model'}, clear=True):
            item = cc_launch.native_preview(cc_launch.launch_context(self.cc, cwd=str(self.cwd), args=[]))
            self.assertEqual(item['model'], dict(value='user-model', source='user', state='estimated'))
        # 额外 --settings 优先级最高。
        with patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': str(self.claude)}, clear=True):
            item = cc_launch.native_preview(cc_launch.launch_context(
                self.cc, cwd=str(self.cwd), args=['--settings={"env":{"ANTHROPIC_MODEL":"extra-env"}}']))
            self.assertEqual(item['model'], dict(value='extra-env', source='settings', state='estimated'))
        # 思考档位同样按设置层 env > 顶层字段解析。
        user.write_text(json.dumps({'effortLevel': 'high'}), encoding='utf8')
        local.write_text(json.dumps({'effortLevel': 'low'}), encoding='utf8')
        with patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': str(self.claude)}, clear=True):
            item = cc_launch.native_preview(cc_launch.launch_context(self.cc, cwd=str(self.cwd), args=[]))
            self.assertEqual(item['effort'], dict(value='low', source='local', state='estimated'))
        local.write_text(json.dumps({'effortLevel': 'low', 'env': {'CLAUDE_CODE_EFFORT_LEVEL': 'high'}}), encoding='utf8')
        with patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': str(self.claude)}, clear=True):
            item = cc_launch.native_preview(cc_launch.launch_context(self.cc, cwd=str(self.cwd), args=[]))
            self.assertEqual(item['effort'], dict(value='high', source='local', state='estimated'))
        # 读取失败的文件仍保守标 unknown。
        with patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': str(self.claude)}, clear=True):
            user.write_text('{broken', encoding='utf8')
            item = cc_launch.native_preview(cc_launch.launch_context(self.cc, cwd=str(self.cwd), args=[]))
            self.assertEqual(item['source'], 'unknown')
            self.assertEqual(item['model']['state'], 'unknown')

    def test_preview_parent_environment_and_invalid_values(self):
        path = self.claude / 'settings.json'
        with patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': str(self.claude),
                                     'ANTHROPIC_MODEL': 'env-model'}, clear=True):
            path.write_text('{"model":"file-model"}', encoding='utf8')
            ctx = cc_launch.launch_context(self.cc, cwd=str(self.cwd), args=[])
            path.unlink()
            item = cc_launch.native_preview(ctx)
            self.assertEqual(item['model'], dict(value='env-model', source='env', state='estimated'))
            ctx = cc_launch.launch_context(self.cc, cwd=str(self.cwd), args=[])
            self.assertEqual(cc_launch.native_preview(ctx)['model'],
                             dict(value='env-model', source='env', state='estimated'))
        with patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': str(self.claude)}, clear=True):
            for model in ('bad value', 'https://example.invalid/key', 'sk-ant-api03-abcdefghijklmnopqrstuvwxyz'):
                path.write_text(json.dumps({'model': model}), encoding='utf8')
                item = cc_launch.native_preview(cc_launch.launch_context(self.cc, cwd=str(self.cwd), args=[]))
                self.assertIsNone(item['model']['value'])
                self.assertNotIn(model, str(item))
            path.unlink()
            item = cc_launch.native_preview(cc_launch.launch_context(self.cc, cwd=str(self.cwd), args=[]))
            self.assertEqual(item['source'], 'claude')
            self.assertEqual(item['model'], dict(value=None, source='claude', state='unknown'))

    def test_safe_model_public_projection(self):
        for model in ('glm-5.4[1m]', 'gpt-6.2-sol[1m]', 'kimi-k3.1-pro[1m]',
                      'provider/model-name[1m]', 'provider/model', 'sonnet'):
            with self.subTest(model=model):
                self.assertEqual(launch_preview.safe_model(model), model)
                with patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': str(self.claude)}, clear=True):
                    (self.claude / 'settings.json').write_text(json.dumps({'model': model}), encoding='utf8')
                    ctx = cc_launch.launch_context(self.cc, cwd=str(self.cwd), args=[])
                    self.assertEqual(cc_launch.native_preview(ctx)['model']['value'], model)
        for model in (None, 'https://example.invalid/key', '/etc/passwd', '../private',
                      'folder/sub/file', 'C:\\private\\file', 'file.json', 'folder/file.json',
                      'sk-ant-api03-abcdefghijklmnopqrstuvwxyz', 'model[2m]', 'bad value'):
            with self.subTest(model=model):
                self.assertIsNone(launch_preview.safe_model(model))

    def test_context_reuses_sources_and_supplied_bundle(self):
        self.init()
        bundle = self.cc.bundle('glm')
        path = self.root / 'extra.json'
        path.write_text('{"env":{"EXTRA":"PRIVATE-VALUE"}}', encoding='utf-8')
        args = ['--settings', str(path), '--effort=low']
        expected = self.plan(args=args, effort='high')
        context = cc_launch.launch_context(self.cc, cwd=str(self.cwd), args=args)
        path.unlink()
        with patch.object(self.cc, 'bundle', side_effect=AssertionError('重复读取模型库')):
            plan = self.plan(args=args, context=context, bundle=bundle, effort='high')
            native = self.plan(None, args=args, context=context, bundle=None)
        self.assertEqual(plan.fingerprint, expected.fingerprint)
        self.assertEqual(plan.default_effort, bundle.effort or 'low')
        self.assertEqual(plan.bundle_fingerprint, bundle.fingerprint)
        self.assertNotIn(bundle.fingerprint, str(plan.public()))
        self.assertNotIn('PRIVATE-VALUE', repr(context))
        self.assertEqual(native.default_effort, 'low')
        self.assertIsNone(native.bundle_fingerprint)
        self.assertEqual(native.settings['env'], {'EXTRA': 'PRIVATE-VALUE'})
        self.assertEqual(native.env['ANTHROPIC_API_KEY'], 'old')
        with self.assertRaises(SwitchError):
            self.plan(args=args, context=context, bundle=None)
        with self.assertRaises(SwitchError):
            self.plan(None, args=args, context=context, bundle=bundle)
        with self.assertRaises(SwitchError):
            self.plan(args=[], context=context, bundle=bundle)

    def test_context_prepares_expensive_sources_once_and_isolates_plans(self):
        self.init()
        bundles = [self.cc.bundle(name) for name in ('gpt', 'glm', 'kimi')]
        args = ['--settings={"env":{"EXTRA":"original"}}']
        with patch.object(cc_launch, '_digest', wraps=cc_launch._digest) as digest, \
                patch.object(cc_launch, 'read_layers', wraps=cc_launch.read_layers) as layers, \
                patch.object(cc_launch, '_read_extra', wraps=cc_launch._read_extra) as extra, \
                patch.object(cc_launch.util, 'child_env', wraps=cc_launch.util.child_env) as env, \
                patch.object(cc_launch, 'model_env_key', wraps=cc_launch.model_env_key) as check:
            context = cc_launch.launch_context(self.cc, cwd=str(self.cwd), args=args)
            digest.reset_mock()
            first = self.plan('gpt', args=args, context=context, bundle=bundles[0])
            checks = check.call_count
            first.env.clear()
            first.settings['env']['EXTRA'] = 'changed'
            for bundle in bundles[1:]:
                plan = self.plan(bundle.name, args=args, context=context, bundle=bundle)
                self.assertEqual(plan.settings['env']['EXTRA'], 'original')
                self.assertEqual(plan.env['HTTPS_PROXY'], 'proxy')
            self.assertNotIn('HTTPS_PROXY', repr(digest.call_args_list))
            self.assertEqual(check.call_count, checks)
            self.assertEqual((layers.call_count, extra.call_count, env.call_count), (1, 1, 1))
        self.assertEqual(plan.host_fingerprint, self.plan('kimi', args=args).host_fingerprint)

    def test_no_cross_provider(self):
        self.init()
        for first in ('gpt', 'glm', 'kimi'):
            for second in ('gpt', 'glm', 'kimi'):
                with self.subTest(first=first, second=second):
                    prior = self.plan(first)
                    with patch.dict(os.environ, prior.settings['env']):
                        plan = self.plan(second)
                    self.assertEqual(plan.settings['env'], self.cc.bundle(second).env)
                    self.assertNotIn('ANTHROPIC_API_KEY', plan.env)
                    self.assertEqual(plan.env['HTTPS_PROXY'], 'proxy')
                    self.assertNotIn('CLAUDE_CODE_SUBAGENT_MODEL', plan.env)
        glm = self.cc.bundle('glm')
        self.assertNotIn('CLAUDE_CODE_SUBAGENT_MODEL', glm.env)
        path = self.claude / 'settings.json'
        old_env = dict(self.cc.bundle('kimi').env, CLAUDE_CODE_SUBAGENT_MODEL='legacy-model',
                       ANTHROPIC_SMALL_FAST_MODEL='old-small')
        path.write_text(json.dumps({'env': old_env}), encoding='utf-8')
        plan = self.plan()
        self.assertEqual(plan.settings['env'], self.cc.bundle('glm').env)
        self.assertNotIn('CLAUDE_CODE_SUBAGENT_MODEL', plan.settings['env'])
        self.assertNotIn('ANTHROPIC_SMALL_FAST_MODEL', plan.settings['env'])
        self.plan(args=['--setting-sources=project,local'])
        path.write_text(json.dumps({'env': {'ANTHROPIC_API_KEY': 'old'}}), encoding='utf-8')
        plan = self.plan()
        self.assertNotIn('ANTHROPIC_API_KEY', plan.settings['env'])
        self.assertNotIn('ANTHROPIC_API_KEY', plan.env)

    def test_profile_preserves_non_model_environment_and_rejects_other_model_sources(self):
        self.init()
        unrelated = {'CLAUDE_CODE_USE_POWERSHELL_TOOL': '1', 'MODEL': 'project-domain',
                     'AWS_REGION': 'example-region', 'GOOGLE_CLOUD_PROJECT': 'test-only'}
        with patch.dict(os.environ, unrelated):
            child = self.plan().env
            self.assertEqual({k: child.get(k) for k in unrelated}, unrelated)
        for field, value in [('modelSettings', {'example': {'effort': 'low'}}),
                             ('fallbackModel', 'other'), ('modelPicker', []),
                             ('env', {'CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST': '1'})]:
            with self.subTest(field=field), self.assertRaises(SwitchError):
                self.plan(args=['--settings', json.dumps({field: value})])

    def test_settings_identity_conflict(self):
        self.init()
        secret = 'SECRET-TOKEN-VALUE'
        raw = '{"env":{"ANTHROPIC_BASE_URL":"https://example.invalid/' + secret + '"}}'
        path = self.root / 'extra.json'
        path.write_text(raw, encoding='utf-8')
        cases = [['--settings', raw], ['--settings=' + raw], ['--settings', str(path)],
                 ['--settings={"env":{"anthropic_api_key":"old"}}'],
                 ['--settings={"apiKeyHelper":"private"}'], ['--settings={"model":"other"}'],
                 ['--settings={"env":{},"env":{}}'], ['--settings', 'missing.json'],
                 ['--settings', '{}', '--settings={}'], ['--settings'], ['--settings='],
                 ['--model', 'x', '--model=y'], ['--setting-sources=unknown'],
                 ['--settings', '{"env": {"ANTHROPIC_AUTH_TOKEN": "' + secret + '",']]
        for args in cases:
            with self.subTest(args=args), self.assertRaises(SwitchError) as ctx:
                self.plan(args=args)
            self.assertNotIn(secret, str(ctx.exception))
        text = ['--', '--settings', raw, '--model=other']
        plan = self.plan(args=text)
        self.assertEqual(plan.args[-len(text):], text)
        self.assertEqual(cc_launch.materialize(plan, self.claude)[0][-len(text):], text)

    def test_plan_no_write(self):
        self.init()
        user = {'matcher': 'Bash', 'hooks': [{'type': 'command', 'command': 'USER-PRIVATE'}]}
        own = {'matcher': 'AskUserQuestion', 'hooks': [{'type': 'command', 'command': 'PRIVATE'}]}
        extra = {'enabledPlugins': {'p@market': False}, 'hooks': {'PreToolUse': [user, own]}}
        path = self.root / 'extra.json'
        path.write_text(json.dumps(extra), encoding='utf-8')
        args = ['--settings=extra.json', '--model=static', '--effort', 'low']
        hook = {'hooks': {'PreToolUse': [own]}}
        with patch.object(Path, 'cwd', return_value=self.root):
            plan = self.plan(args=args, hook=hook, model='selected', effort='high')
            base = self.plan(args=args)
            terminal = self.plan(args=args, terminal=True)
        self.assertEqual(terminal.model, 'static')
        self.assertEqual(terminal.effort, 'low')
        self.assertEqual(plan.host_fingerprint, base.host_fingerprint)
        self.assertNotEqual(plan.fingerprint, base.fingerprint)
        self.assertEqual(plan.settings['hooks']['PreToolUse'], [user, own])
        self.assertFalse(plan.settings['enabledPlugins']['p@market'])
        self.assertNotIn('PRIVATE', str(plan.public()) + repr(plan))
        self.assertNotIn('SECRET-TOKEN-VALUE', str(plan.public()) + repr(plan))
        self.assertFalse((self.claude / '.capy' / 'runtime').exists())
        path.unlink()
        argv, env, temp = cc_launch.materialize(plan, self.claude)
        self.assertEqual(argv.count('--settings'), 1)
        self.assertEqual(json.loads(temp.read_text(encoding='utf-8')), plan.settings)
        self.assertEqual(env, plan.env)
        if os.name != 'nt':
            self.assertEqual(stat.S_IMODE(temp.stat().st_mode), 0o600)
        cc_launch.remove_temp_settings(temp)
        cc_launch.remove_temp_settings(temp)
        self.assertFalse(temp.exists())

    def test_replace_only_owned_question_commands(self):
        def rule(*commands):
            return {'matcher': 'AskUserQuestion', 'hooks': [
                {'type': 'command', 'command': cmd} for cmd in commands]}

        old = 'python -I -m capy hook --port 8765 --token old'
        user = old + ' && user-command'
        current = rule('python -I -m capy hook --port 8766 --token new')
        other = dict(rule(old), matcher='Bash')
        pre = [rule(old), rule(old, user), other, rule()]
        hook = {'hooks': {'PreToolUse': [current]}}
        extra = {'hooks': {'PreToolUse': pre}}
        plan = self.plan(None, args=['--settings', json.dumps(extra)], hook=hook)
        self.assertEqual(plan.settings['hooks']['PreToolUse'], [rule(user), other, rule(), current])
        extra['allowManagedHooksOnly'] = True
        disabled = self.plan(None, args=['--settings', json.dumps(extra)], hook=hook)
        self.assertEqual(disabled.settings, extra)
        self.assertTrue(disabled.warnings)

    def test_disabled_hooks_and_source_versions(self):
        self.init()
        path = self.claude / 'settings.json'
        path.write_text('{"disableAllHooks":true}', encoding='utf-8')
        hook = {'hooks': {'PreToolUse': [{'matcher': 'AskUserQuestion', 'hooks': []}]}}
        plan = self.plan(hook=hook)
        self.assertNotIn('hooks', plan.settings)
        self.assertTrue(plan.warnings)
        path.write_text('{}', encoding='utf-8')
        self.assertNotEqual(plan.host_fingerprint, self.plan().host_fingerprint)
        self.assertEqual(self.plan().fingerprint, self.plan(hook=hook).fingerprint)
        path.write_text('{"env":{},"env":{}}', encoding='utf-8')
        with self.assertRaises(SwitchError):
            self.plan()
        self.plan(args=['--setting-sources', 'local'])

    def test_fingerprint_uses_settings_content_not_file_identity(self):
        path = self.claude / 'settings.json'
        path.write_text('{"env":{"CUSTOM":"value"}}', encoding='utf-8')
        compact = self.plan(None)
        path.write_text(json.dumps({'env': {'CUSTOM': 'value'}}, indent=2) + '\n', encoding='utf-8')
        pretty = self.plan(None)
        self.assertEqual((compact.args, compact.fingerprint, compact.host_fingerprint),
                         (pretty.args, pretty.fingerprint, pretty.host_fingerprint))
        path.write_text('{"env":{"CUSTOM":"other"}}', encoding='utf-8')
        self.assertNotEqual(compact.host_fingerprint, self.plan(None).host_fingerprint)
        path.unlink()
        missing = self.plan(None)
        path.write_text('{}', encoding='utf-8')
        self.assertEqual(missing.host_fingerprint, self.plan(None).host_fingerprint)
        path.write_text('{"env":{}}', encoding='utf-8')
        self.assertEqual(missing.host_fingerprint, self.plan(None).host_fingerprint)

    def test_extra_settings_fingerprint_ignores_file_identity(self):
        path = self.root / 'extra.json'
        path.write_text('{"env":{"CUSTOM":"value"}}', encoding='utf-8')
        args = ['--settings', str(path)]
        first = self.plan(None, args=args)
        path.write_text(json.dumps({'env': {'CUSTOM': 'value'}}, indent=2) + '\n', encoding='utf-8')
        second = self.plan(None, args=args)
        self.assertEqual((first.fingerprint, first.host_fingerprint),
                         (second.fingerprint, second.host_fingerprint))
        path.write_text('{"env":{"CUSTOM":"other"}}', encoding='utf-8')
        self.assertNotEqual(first.host_fingerprint, self.plan(None, args=args).host_fingerprint)

    def test_profile_fingerprint_ignores_native_fields_profile_overrides(self):
        self.init()
        path = self.claude / 'settings.json'
        overridden = {
            'model': 'user-model', 'effortLevel': 'low',
            'env': {'ANTHROPIC_AUTH_TOKEN': 'user-token', 'ANTHROPIC_BASE_URL': 'https://user.invalid',
                    'ANTHROPIC_MODEL': 'user-env-model', 'ANTHROPIC_DEFAULT_OPUS_MODEL': 'user-opus',
                    'CUSTOM_FLAG': 'one'},
        }
        path.write_text(json.dumps(overridden), encoding='utf-8')
        glossary = self.plan('glm')
        native = self.plan(None)
        self.assertNotEqual(glossary.host_fingerprint, native.host_fingerprint)
        changed = {
            'model': 'other-model', 'effortLevel': 'max',
            'env': {'ANTHROPIC_AUTH_TOKEN': 'other-token', 'ANTHROPIC_BASE_URL': 'https://other.invalid',
                    'ANTHROPIC_MODEL': 'other-env-model', 'ANTHROPIC_DEFAULT_OPUS_MODEL': 'other-opus',
                    'CUSTOM_FLAG': 'one'},
        }
        path.write_text(json.dumps(changed), encoding='utf-8')
        self.assertEqual(glossary.host_fingerprint, self.plan('glm').host_fingerprint)
        self.assertNotEqual(native.host_fingerprint, self.plan(None).host_fingerprint)
        changed['env']['CUSTOM_FLAG'] = 'two'
        path.write_text(json.dumps(changed), encoding='utf-8')
        self.assertNotEqual(glossary.host_fingerprint, self.plan('glm').host_fingerprint)

    def test_profile_without_own_effort_still_tracks_native_effort(self):
        self.init()
        path = self.claude / 'settings.json'
        path.write_text(json.dumps({'effortLevel': 'low'}), encoding='utf-8')
        kimi = self.plan('kimi')
        path.write_text(json.dumps({'effortLevel': 'high'}), encoding='utf-8')
        self.assertNotEqual(kimi.host_fingerprint, self.plan('kimi').host_fingerprint)

    def test_profile_own_effort_overrides_native_effort_env(self):
        self.init()
        path = self.claude / 'settings.json'
        path.write_text(json.dumps({'env': {'CLAUDE_CODE_EFFORT_LEVEL': 'low'}}), encoding='utf-8')
        glm = self.plan('glm')
        path.write_text(json.dumps({'env': {'CLAUDE_CODE_EFFORT_LEVEL': 'high'}}), encoding='utf-8')
        self.assertEqual(glm.host_fingerprint, self.plan('glm').host_fingerprint)
        kimi = self.plan('kimi')
        path.write_text(json.dumps({'env': {'CLAUDE_CODE_EFFORT_LEVEL': 'low'}}), encoding='utf-8')
        self.assertNotEqual(kimi.host_fingerprint, self.plan('kimi').host_fingerprint)

    def test_profile_filters_project_and_local_overridden_fields(self):
        self.init()
        (self.cwd / '.claude').mkdir()
        project = self.cwd / '.claude' / 'settings.json'
        local = self.cwd / '.claude' / 'settings.local.json'
        project.write_text(json.dumps({'model': 'project-model',
                                       'env': {'ANTHROPIC_MODEL': 'project-model'}}), encoding='utf-8')
        local.write_text(json.dumps({'model': 'local-model',
                                     'env': {'ANTHROPIC_AUTH_TOKEN': 'local-token', 'KEEP': 'one'}}),
                         encoding='utf-8')
        first = self.plan('glm')
        project.write_text(json.dumps({'model': 'other-project',
                                       'env': {'ANTHROPIC_MODEL': 'other-project'}}), encoding='utf-8')
        local.write_text(json.dumps({'model': 'other-local',
                                     'env': {'ANTHROPIC_AUTH_TOKEN': 'other-token', 'KEEP': 'one'}}),
                         encoding='utf-8')
        self.assertEqual(first.host_fingerprint, self.plan('glm').host_fingerprint)
        local.write_text(json.dumps({'model': 'other-local',
                                     'env': {'ANTHROPIC_AUTH_TOKEN': 'other-token', 'KEEP': 'two'}}),
                         encoding='utf-8')
        self.assertNotEqual(first.host_fingerprint, self.plan('glm').host_fingerprint)

    def test_invalid_settings_raw_changes_stay_distinct(self):
        path = self.claude / 'settings.json'
        path.write_text('{bad one', encoding='utf-8')
        first = self.plan(None)
        path.write_text('{bad two', encoding='utf-8')
        second = self.plan(None)
        self.assertNotEqual(first.host_fingerprint, second.host_fingerprint)
        path.write_text('{}', encoding='utf-8')
        self.assertNotEqual(second.host_fingerprint, self.plan(None).host_fingerprint)

    def test_fingerprint_uses_effective_plugin_overrides(self):
        (self.cwd / '.claude').mkdir()
        user = self.claude / 'settings.json'
        local = self.cwd / '.claude' / 'settings.local.json'
        user.write_text(json.dumps({'enabledPlugins': {'demo@market': True}}), encoding='utf-8')
        local.write_text(json.dumps({'enabledPlugins': {'demo@market': False}}), encoding='utf-8')
        first = self.plan(None)
        user.write_text(json.dumps({'enabledPlugins': {'demo@market': False}}), encoding='utf-8')
        self.assertEqual(first.host_fingerprint, self.plan(None).host_fingerprint)
        local.write_text(json.dumps({'enabledPlugins': {'demo@market': True}}), encoding='utf-8')
        self.assertNotEqual(first.host_fingerprint, self.plan(None).host_fingerprint)

    def test_native_without_catalog(self):
        plan = self.plan(None)
        self.assertIsNone(plan.model)
        self.assertEqual(plan.env['ANTHROPIC_API_KEY'], 'old')
        self.assertIsNone(cc_launch.materialize(plan, self.claude)[2])
        plan = self.plan(None, args=['--settings={"env":{"ANTHROPIC_API_KEY":"other"}}'])
        self.assertEqual(plan.settings['env']['ANTHROPIC_API_KEY'], 'other')

    def test_launch_defaults_share_launch_validation(self):
        args = ['--settings=not-read.json', '--model', 'example', '--effort=default',
                '--', '--model=ignored', '--effort=low']
        self.assertEqual(cc_launch.launch_defaults(args), ('example', None))
        self.assertEqual(cc_launch.launch_defaults([]), (None, None))
        self.assertEqual(cc_launch.launch_defaults(['--effort', 'high']), (None, 'high'))
        for args in (['--model=bad value'], ['--effort=invalid'], ['--effort'],
                     ['--settings={}', '--settings={}'], ['--setting-sources=user,user'],
                     ['--model=x', '--model', 'x'], ['--effort=low', '--effort=high']):
            with self.subTest(args=args):
                with self.assertRaises(SwitchError) as shown:
                    cc_launch.launch_defaults(args)
                with self.assertRaises(SwitchError) as actual:
                    self.plan(None, args=args)
                self.assertEqual(str(shown.exception), str(actual.exception))

    def test_strip_settings_args_removes_both_forms(self):
        args = ['-p', '--settings', 'a.json', '--settings={"x":1}', '--model', 'm']
        cleaned, values = cc_launch.strip_settings_args(args)
        self.assertEqual(cleaned, ['-p', '--model', 'm'])
        self.assertEqual(values, ['a.json', '{"x":1}'])
        self.assertEqual(args[1], '--settings')

    def test_sweep(self):
        old = cc_launch.write_temp_settings({})
        fresh = cc_launch.write_temp_settings({})
        self.addCleanup(cc_launch.remove_temp_settings, old)
        self.addCleanup(cc_launch.remove_temp_settings, fresh)
        os.utime(old, (0, 0))
        future = time.time() + 120
        os.utime(fresh, (future, future))
        self.assertGreaterEqual(cc_launch.sweep_stale_settings(0), 1)
        self.assertFalse(old.exists())
        self.assertTrue(fresh.exists())
        self.assertEqual(cc_launch.sweep_stale_settings(), 0)

    def test_resolution_helpers_precedence(self):
        self.assertEqual(cc_launch.project_root_cwd(None, ''), '')
        self.assertEqual(cc_launch.project_root_cwd(
            SimpleNamespace(project_map=lambda: {}),
            str(self.root / 'a' / '.claude' / 'worktrees' / 'w')), str(self.root / 'a'))
        roots = cc_launch.normalized_project_map({
            str(self.cwd): str(self.cwd), str(self.cwd / 'web'): str(self.cwd)})
        no_map = SimpleNamespace(project_map=lambda: (_ for _ in ()).throw(
            AssertionError('不应重新计算 project_map')))
        self.assertEqual(cc_launch.project_root_cwd(
            no_map, str(self.cwd / 'web' / 'sub'), roots=roots), str(self.cwd))
        self.assertEqual(cc_launch.project_root_from_roots(roots, ''), '')


if __name__ == '__main__':
    unittest.main()
