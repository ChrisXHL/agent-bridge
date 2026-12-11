"""Skills bound to the assistant (not the CLI): library, prompt index, export/import."""
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import assistant_skills as skills
import test_feishu_groups as fixtures
from feishu_groups import GroupSettings, atomic_write, revision
from feishu_settings import load


def make_skill(root, name, description='做某件事', extra=None):
    folder = Path(root) / name
    (folder / 'scripts').mkdir(parents=True, exist_ok=True)
    (folder / 'SKILL.md').write_text('---\nname: %s\ndescription: %s\n---\n# body\n' % (name, description))
    (folder / 'scripts' / 'run.sh').write_text(extra or '#!/bin/sh\necho hi\n')
    return folder


class SkillLibraryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home, self.state = self.root / 'home', self.root / 'state'
        self.state.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def test_discovers_every_cli_and_plugin_and_dedupes_symlinks(self):
        shared = make_skill(self.home / '.agents/skills', 'lark-im', '飞书消息')
        (self.home / '.claude/skills').mkdir(parents=True)
        os.symlink(shared, self.home / '.claude/skills/lark-im')
        make_skill(self.home / '.codex/plugins/dubbing/skills', 'dub', '配音')
        make_skill(self.home / '.gemini/skills', 'gem', 'g')
        found = {s['name']: s for s in skills.discover(self.state, self.home)}
        self.assertEqual(set(found), {'lark-im', 'dub', 'gem'})
        self.assertEqual(found['dub']['origin'], 'Codex 插件 dubbing')
        self.assertEqual(found['lark-im']['description'], '飞书消息')

    def test_binding_is_a_reference_not_a_copy(self):
        source = make_skill(self.home / '.claude/skills', 'writer', '写作')
        entry = skills.reference(self.state, source, skills.discover(self.state, self.home))
        self.assertEqual(entry, str(source))
        self.assertFalse(skills.library(self.state).exists())
        block = skills.prompt_block({'skills': [entry]}, self.state)
        self.assertIn('writer：写作', block)
        self.assertIn(str(source / 'SKILL.md'), block)
        # Edits to the original are seen immediately; there is no copy to refresh.
        (source / 'SKILL.md').write_text('---\nname: writer\ndescription: 新说明\n---\n')
        self.assertIn('writer：新说明', skills.prompt_block({'skills': [entry]}, self.state))
        # Through a symlink, the panel's own path is stored, so the picker shows it ticked.
        os.symlink(source, self.root / 'link')
        self.assertEqual(skills.reference(self.state, self.root / 'link', skills.discover(self.state, self.home)),
                         str(source))

    def test_reference_follows_a_plugin_update_into_its_new_version_folder(self):
        old = make_skill(self.root / 'cache/plug/0.1.0/skills', 'supervise', '旧')
        entry = str(old)
        import shutil
        shutil.rmtree(self.root / 'cache/plug/0.1.0')
        new = make_skill(self.root / 'cache/plug/0.2.0/skills', 'supervise', '新版')
        self.assertEqual(skills.entry_folder(self.state, entry), new)
        self.assertIn('supervise：新版', skills.prompt_block({'skills': [entry]}, self.state))

    def test_startup_migration_replaces_old_copies_with_references(self):
        source = make_skill(self.home / '.claude/skills', 'writer', '写作')
        old = skills.adopt(self.state, source)
        imported = skills.unpack([{'name': 'far', 'files': {'SKILL.md': __import__('base64').b64encode(
            b'---\nname: far\ndescription: x\n---\n').decode()}}], self.state)
        settings = self.root / 'cfg' / 'feishu.json'
        atomic_write(settings, {'connection_id': 'c', 'skills': [old, *imported]})
        with patch.object(skills, 'source_roots', lambda home=None: [('Claude Code', self.home / '.claude/skills')]):
            self.assertEqual(skills.migrate_copies(self.state, settings), 1)
        self.assertEqual(load(settings)['skills'], [str(source), 'far'])
        self.assertFalse((skills.library(self.state) / old).exists())
        self.assertTrue((skills.library(self.state) / 'far' / 'SKILL.md').is_file())
        self.assertEqual(skills.migrate_copies(self.state, settings), 0)

    def test_unpack_references_an_identical_local_skill_instead_of_copying(self):
        source = make_skill(self.home / '.claude/skills', 'report', '周报')
        packed = skills.pack({'skills': [str(source)]}, self.state)
        with patch.object(skills, 'source_roots', lambda home=None: [('Claude Code', self.home / '.claude/skills')]):
            self.assertEqual(skills.unpack(packed, self.state), [str(source)])
        self.assertFalse(skills.library(self.state).exists())

    def test_legacy_copy_reads_its_original_then_falls_back_to_the_copy(self):
        source = make_skill(self.home / '.claude/skills', 'writer', '写作')
        name = skills.adopt(self.state, source)
        copied = skills.library(self.state) / name / 'SKILL.md'
        self.assertTrue(copied.is_file())
        block = skills.prompt_block({'skills': [name]}, self.state)
        self.assertIn('writer：写作', block)
        self.assertIn(str(source / 'SKILL.md'), block)
        # Original removed (CLI uninstalled) -> the assistant falls back to its old copy.
        import shutil
        shutil.rmtree(source)
        block = skills.prompt_block({'skills': [name]}, self.state)
        self.assertIn(str(copied), block)
        # Library entries are listed once, not again from the source root.
        self.assertEqual([s['name'] for s in skills.discover(self.state, self.home)], ['writer'])

    def test_same_name_from_different_source_gets_its_own_slot(self):
        a = skills.adopt(self.state, make_skill(self.root / 'a', 'tool', 'A'))
        b = skills.adopt(self.state, make_skill(self.root / 'b', 'tool', 'B', extra='other'))
        self.assertEqual((a, b), ('tool', 'tool-2'))
        self.assertEqual(skills.adopt(self.state, self.root / 'b' / 'tool'), 'tool-2')

    def test_pack_unpack_round_trip_to_another_machine(self):
        name = skills.adopt(self.state, make_skill(self.home / '.agents/skills', 'report', '周报'))
        packed = skills.pack({'skills': [name]}, self.state)
        other = self.root / 'other-state'
        self.assertEqual(skills.unpack(packed, other), ['report'])
        self.assertEqual(skills.unpack(packed, other), ['report'])  # identical content: no duplicate
        script = skills.library(other) / 'report/scripts/run.sh'
        self.assertTrue(os.access(script, os.X_OK))
        self.assertIn('report：周报', skills.prompt_block({'skills': ['report']}, other))

    def test_unpack_rejects_path_escape(self):
        bad = [{'name': 'x', 'files': {'SKILL.md': '', '../evil': ''}}]
        with self.assertRaises(Exception):
            skills.unpack(bad, self.state)
        self.assertFalse((self.root / 'evil').exists())

    def test_no_skills_means_no_prompt_change(self):
        self.assertEqual(skills.prompt_block({}, self.state), '')
        self.assertEqual(skills.prompt_block({'skills': ['missing']}, self.state), '')


class SkillBindingApiTests(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.GroupTests(); self.f.setUp()
        self.manager, self.settings_path, self.store = self.f.manager, self.f.settings_path, self.f.store
        self.state = Path(self.store.db_path).parent
        self.source = make_skill(self.f.root / 'src', 'helper', '帮手')

    def tearDown(self):
        self.f.tearDown()

    def bind(self, items):
        return self.manager.dispatch('/api/feishu/apps/skills', 'POST', {
            'app_ref': 'default', 'revision': revision(load(self.settings_path)), 'skills': items})

    def test_unbinding_by_hand_restarts_the_use_count(self):
        skills.count_use(self.state, 'feishu:default', [str(self.source)], times=7)
        self.bind([str(self.source)])
        self.bind([])
        self.assertEqual(skills.uses(self.state, 'feishu:default'), {})

    def test_bind_survives_backend_switch_and_shows_in_catalog(self):
        self.assertEqual(self.bind([str(self.source)]), {'skills': [str(self.source)]})
        cfg = load(self.settings_path)
        self.assertEqual(cfg['skills'], [str(self.source)])
        self.store.set_execution_backend([cfg['connection_id']], 'gemini')
        self.assertIn('helper：帮手', skills.prompt_block(load(self.settings_path), self.state))
        app = next(a for a in self.manager.catalog()['apps'] if a['ref'] == 'default')
        self.assertEqual(app['skills'], [str(self.source)])
        self.assertFalse(skills.library(self.state).exists())
        self.assertEqual(self.bind([]), {'skills': []})

    def test_template_export_apply_carries_skills(self):
        from assistant_template import apply_template, export_template
        self.bind([str(self.source)])
        source = load(self.settings_path)
        bundle = export_template(self.manager, {'ref': 'default', 'revision': revision(source)})['bundle']
        self.assertEqual([s['name'] for s in bundle['assistant']['skills']], ['helper'])
        target_ref = self.f.new_app()
        _, target_path, _ = self.manager.resolve(target_ref)
        result = apply_template(self.manager, {'bundle': bundle, 'target_ref': target_ref,
                                               'revision': revision(load(target_path)), 'project_id': 'project-2'})
        self.assertEqual(result['skills'], ['helper'])
        self.assertEqual(load(target_path)['skills'], ['helper'])

    def test_migration_export_import_carries_skills(self):
        from feishu_migration import export_bundle, import_bundle
        self.bind([str(self.source)])
        original = load(self.settings_path)
        original['app_id'] = 'cli_aaaaaaaaaaaaaaaa'
        atomic_write(self.settings_path, original)
        package = export_bundle(self.manager, {'selected': [{'ref': 'default', 'revision': revision(original)}]})['bundle']
        self.assertEqual([s['name'] for s in package['apps'][0]['skills']], ['helper'])
        target = self.f.root / 'mig-target'; target.mkdir()
        other = GroupSettings(target / 'feishu.json', target / 'inbox.sqlite3', self.store)
        with patch('feishu_groups.probe', return_value={'bot_ready': True, 'bot_open_id': 'ou_bot', 'bot_name': 'Bot'}):
            result = import_bundle(other, {'bundle': package, 'project_id': 'project-2'})
        imported = load(other.resolve(result['created'][0]['ref'])[1])
        self.assertEqual(imported['skills'], ['helper'])


class ChatChannelSkillTests(unittest.TestCase):
    """WeChat and platform-plugin assistants bind skills the same way as Feishu bots."""
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.state = self.root / 'state'; self.state.mkdir()
        self.source = make_skill(self.root / 'src', 'helper', '帮手')

    def tearDown(self):
        self.tmp.cleanup()

    def channels(self):
        from weixin_bridge import WeixinChannel
        from platform_channel import load_platform_classes
        plugins = self.root / 'plugins'; plugins.mkdir(exist_ok=True)
        from test_platform_channel import DEMO
        (plugins / 'demo.py').write_text(DEMO, encoding='utf-8')
        demo = load_platform_classes([plugins])['demo'](self.state, 'http://127.0.0.1:1', None)
        return [WeixinChannel(self.state, 'http://127.0.0.1:1', None), demo]

    def test_bind_and_prompt_for_weixin_and_platform(self):
        for channel in self.channels():
            with self.subTest(channel=type(channel).__name__):
                channel._write({'accounts': [{'id': 'acct', 'name': 'A', 'enabled': True, 'prompt': '{{message}}',
                                              'owner_user_id': 'owner', 'connection_id': 'c', 'connection_key': 'k'}]})
                status = channel.patch('acct', {'skills': [str(self.source)]})
                self.assertEqual(status['accounts'][0]['skills'], [str(self.source)])
                self.assertEqual(channel.account('acct')['skills'], [str(self.source)])
                sent = []
                channel._connection = lambda aid: None
                channel._rule_instruction = lambda a, row: ''
                channel._send = lambda *a, **k: None
                channel._set = lambda *a, **k: None

                def bridge(aid, method, path, payload=None):
                    sent.append(payload)
                    return {'id': 'task_1', 'status': '执行中'}
                channel._bridge = bridge
                row = {'conv': 'acct:u', 'reset': 0, 'text': '你好', 'message_id': 'm1', 'chat_type': 'p2p',
                       'account': 'acct', 'from_user': 'owner', 'context_token': None}
                try:
                    channel._submit(row, channel.account('acct'))
                except Exception:
                    pass
                self.assertTrue(sent)
                self.assertIn('helper：帮手', sent[0]['message'])
                with self.assertRaises(Exception):
                    channel.patch('acct', {'skills': ['not-in-library']})


    def test_long_task_is_never_cut(self):
        import json
        from assistant_prompt import fit_task_message
        long = '规则' * 20000 + 'END'
        short = fit_task_message(long, self.root / 'req', 'm1')
        self.assertLess(len(short), 12000)
        path = short.split('本机文件：')[1].split('。')[0]
        self.assertEqual(json.loads(Path(path).read_text())['current_request'], long)
        self.assertEqual(fit_task_message('你好', self.root / 'req', 'm2'), '你好')

    def test_many_skills_and_long_descriptions_are_kept(self):
        desc = '长' * 3000
        names = skills.resolve_items(self.state, [str(make_skill(self.root / 'many', 'ski%d' % i, desc)) for i in range(600)])
        self.assertEqual(len(names), 600)
        self.assertIn(desc, skills.prompt_block({'skills': names[:1]}, self.state))


if __name__ == '__main__':
    unittest.main()


class AutoBindTests(unittest.TestCase):
    """Local patch: skills an assistant uses in a task are bound to it automatically."""
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home, self.state = self.root / 'home', self.root / 'state'
        self.state.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def test_detects_skill_tool_and_skill_md_reads_but_not_searches_or_edits(self):
        refs = skills.refs_from_tool
        self.assertEqual(refs('Skill', {'skill': 'motion-film:style', 'args': 'x'}), [('name', 'motion-film:style')])
        self.assertEqual(refs('Read', {'file_path': '/a b/skills/w/SKILL.md', 'limit': 12}),
                         [('path', '/a b/skills/w/SKILL.md')])
        self.assertEqual(refs('Bash', {'command': 'sed -n 1,120p ~/.claude/skills/ego/SKILL.md'}),
                         [('path', '~/.claude/skills/ego/SKILL.md')])
        self.assertEqual(refs('run_command', {'CommandLine': 'cat "/x y/skills/k/SKILL.md"; ls'}),
                         [('path', '/x y/skills/k/SKILL.md')])
        self.assertEqual(refs('view_file', {'Path': '/s/k/SKILL.md'}), [('path', '/s/k/SKILL.md')])
        self.assertEqual(refs('shell', '/bin/zsh -lc "sed -n 1,80p \'/x y/k/SKILL.md\' && ls"'),
                         [('path', '/x y/k/SKILL.md')])
        self.assertEqual(refs('Bash', {'command': 'find / -path "*/lark/SKILL.md"'}), [])
        self.assertEqual(refs('Edit', {'file_path': '/s/k/SKILL.md', 'old_string': 'a'}), [])
        self.assertEqual(refs('Bash', {'command': 'ls'}), [])

    def test_bindable_resolves_paths_and_names_and_skips_missing_or_bridge_skills(self):
        used = make_skill(self.home / '.claude/skills', 'writer', '写作')
        make_skill(self.home / '.claude/plugins/cache/mf/skills', 'style', '样式')
        installed = self.home / '.claude/plugins/installed_plugins.json'
        installed.write_text('{"plugins": {"motion-film@x": [{"installPath": "%s"}]}}'
                             % (self.home / '.claude/plugins/cache/mf'))
        bridge_own = next((Path(skills.__file__).resolve().parent / 'skills').glob('*/SKILL.md'), None)
        refs = [('path', str(used / 'SKILL.md')), ('name', 'motion-film:style'), ('name', 'not-installed'),
                ('path', str(self.root / 'gone/SKILL.md')), ('path', str(used / 'SKILL.md'))]
        if bridge_own:
            refs.append(('path', str(bridge_own)))
        names = skills.bindable(self.state, refs, home=self.home)
        self.assertEqual(names, [str(used), str(self.home / '.claude/plugins/cache/mf/skills/style')])
        self.assertFalse(skills.library(self.state).exists())  # references only, nothing copied
        # A skill imported into the library maps back to its library name.
        lib = make_skill(skills.library(self.state), 'far', 'x') / 'SKILL.md'
        self.assertEqual(skills.bindable(self.state, [('path', str(lib))], home=self.home), ['far'])

    def test_bind_feishu_updates_only_the_owning_assistant_and_keeps_existing(self):
        root = self.root / 'cfg'
        apps = root / 'feishu-apps'
        atomic_write(root / 'feishu.json', {'connection_id': 'conn_other'})
        atomic_write(apps / 'app_a/config.json', {'connection_id': 'conn_a', 'skills': ['old'],
                                                  'group_configs': {'oc_1': {'connection_id': 'conn_group'}}})
        atomic_write(apps / 'app_b/config.json', {'connection_id': 'conn_b'})
        bind = lambda names: skills.bind_feishu(root / 'feishu.json', 'conn_group', names, self.state)
        # Used fewer than five times: counted, not bound.
        for _ in range(4):
            self.assertEqual(bind(['new']), 0)
        self.assertEqual(load(apps / 'app_a/config.json')['skills'], ['old'])
        self.assertEqual(bind(['old', 'new']), 1)  # fifth use of "new"
        self.assertEqual(load(apps / 'app_a/config.json')['skills'], ['old', 'new'])
        self.assertNotIn('skills', load(apps / 'app_b/config.json'))
        self.assertNotIn('skills', load(root / 'feishu.json'))
        self.assertEqual(bind(['new']), 0)
        self.assertEqual(skills.uses(self.state, 'feishu:app_a'), {'new': 6, 'old': 1})
        self.assertEqual(skills.uses(self.state, 'feishu:app_b'), {})

    def test_bind_accounts_for_weixin_and_platforms(self):
        class Channel:
            def __init__(self):
                self.items = [{'id': 'a1', 'connection_id': 'c1'}, {'id': 'a2', 'connection_id': 'c2'}]
            def accounts(self):
                return self.items
            def update_account(self, aid, **kw):
                next(a for a in self.items if a['id'] == aid).update(kw)
        channel = Channel()
        channel.config_path = self.root / 'weixin.json'
        for _ in range(4):
            self.assertEqual(skills.bind_accounts(channel, 'c1', ['x'], self.state), 0)
        self.assertNotIn('skills', channel.items[0])
        self.assertEqual(skills.bind_accounts(channel, 'c1', ['x'], self.state), 1)
        self.assertEqual(channel.items[0]['skills'], ['x'])
        self.assertNotIn('skills', channel.items[1])
        self.assertEqual(skills.uses(self.state, 'weixin.json:a1'), {'x': 5})
