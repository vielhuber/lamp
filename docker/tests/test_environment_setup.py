import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('lamp_control', Path(__file__).parents[1] / 'scripts/control.py')
control = importlib.util.module_from_spec(spec)
spec.loader.exec_module(control)


class EnvironmentSetupTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        for name in ('CONFIGURATION', 'SETUP', 'STATE', 'PROJECTS', 'SITES', 'ENABLED'):
            path = root / name
            path.mkdir()
            mocked = patch.object(control, name, path)
            mocked.start()
            self.addCleanup(mocked.stop)
        (root / 'hosts').write_text('127.0.0.1 localhost\n')
        for name, path in [('HOSTS', root / 'hosts')]:
            mocked = patch.object(control, name, path)
            mocked.start()
            self.addCleanup(mocked.stop)
        for name, arguments in [('run', {'return_value': ''}), ('sync_visibility', {}),
                                ('connector', {'return_value': True}),
                                ('vhost', {}), ('reload_apache', {}), ('ensure_vpn', {})]:
            mocked = patch.object(control, name, **arguments)
            setattr(self, name, mocked.start())
            self.addCleanup(mocked.stop)
        previous_umask = os.umask(0o022)
        self.addCleanup(os.umask, previous_umask)
        (control.STATE / 'environments').mkdir()
        (control.STATE / 'secrets').mkdir()
        (control.STATE / 'secrets' / 'database-password').write_text('rootpw\n')
        (control.SETUP / 'setup.yaml').write_text('domain: example.test\n')
        nvm = root / 'nvm'
        nvm.mkdir()
        (nvm / 'nvm.sh').write_text('nvm_find_nvmrc() { :; }\n')
        nvm_environment = patch.dict(os.environ, {'NVM_DIR': str(nvm)})
        nvm_environment.start()
        self.addCleanup(nvm_environment.stop)
        self.settings = {'domain': 'example.test'}
        self.identity = 'abcdef012345'

    def invoke(self, *arguments):
        exists = Path.exists
        output = io.StringIO()
        with patch.object(control.sys, 'argv', ['control', *arguments]), \
             patch.object(Path, 'exists', lambda path: str(path) == '/.dockerenv' or exists(path)), \
             contextlib.redirect_stdout(output):
            control.main()
        return output.getvalue()

    def test_unknown_subdomain_is_reported_as_one_line(self):
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors), self.assertRaises(SystemExit) as raised:
            self.invoke('show', 'nowhere')
        self.assertEqual(2, raised.exception.code)
        self.assertEqual('❌ No environment has the subdomain nowhere; see ./lamp help\n', errors.getvalue())

    def test_normal_repository_clone_keeps_history_and_streams_progress(self):
        self.invoke('add', '--git', 'git@example.test:owner/project.git', '--branch', 'main', '--subdomain', 'project')
        clone = next(call for call in self.run.call_args_list if call.args[0][:2] == ['git', 'clone'])
        self.assertIn('--progress', clone.args[0])
        self.assertNotIn('--depth', clone.args[0])
        self.assertIs(control.sys.stderr, clone.kwargs.get('output'))

    def test_git_add_derives_static_name_and_directory(self):
        result = json.loads(self.invoke('add', '--git', 'git@example.test:owner/My_Project.git'))
        environment = control.load_environment(result['id'])
        self.assertEqual('my-project.example.test', environment['hostname'])
        self.assertEqual(str(control.PROJECTS / 'My_Project'), environment['path'])
        self.assertEqual('My_Project', environment['directory'])
        self.assertEqual(1, len(control.read_desired()[0]))
        with self.assertRaisesRegex(ValueError, 'my-project.example.test already exists'):
            self.invoke('add', '--git', 'git@example.test:owner/My_Project.git')

    def test_duplicate_static_add_preserves_configuration_and_does_not_build(self):
        arguments = ('--git', 'git@example.test:owner/project.git', '--subdomain', 'project', '--build', ':')
        result = json.loads(self.invoke('add', *arguments))
        paths = [control.SETUP / 'env.yaml', control.STATE / 'environments' / result['id'] / 'environment.json']
        before = [path.read_bytes() for path in paths]
        self.run.reset_mock()
        with patch.object(control, 'add') as add, self.assertRaisesRegex(ValueError, 'project.example.test already exists'):
            self.invoke('add', *arguments)
        add.assert_not_called()
        self.run.assert_not_called()
        self.assertEqual(before, [path.read_bytes() for path in paths])

    def test_git_add_preserves_explicit_names(self):
        for number, extra in enumerate((['--subdomain', 'custom'], ['--directory', 'custom-folder'],
                                       ['--subdomain', 'custom', '--directory', 'custom-folder'])):
            extra = [item.replace('custom', f'custom-{number}') for item in extra]
            with self.subTest(extra=extra):
                remote = f'https://example.test/owner/project-{number}.git'
                result = json.loads(self.invoke('add', '--git', remote, *extra))
                environment = control.load_environment(result['id'])
                self.assertEqual(f'custom-{number}' if '--subdomain' in extra else f'project-{number}', environment['subdomain'])
                self.assertEqual(str(control.PROJECTS / (f'custom-{number}-folder' if '--directory' in extra else f'custom-{number}')), environment['path'])

    def test_dynamic_flag_and_existing_id_calls_keep_isolated_environments(self):
        remote = 'git@example.test:owner/project.git'
        first = json.loads(self.invoke('add', '--dynamic', '--git', remote))
        second = json.loads(self.invoke('add', '--dynamic', '--git', remote))
        legacy = json.loads(self.invoke('add', '--id', self.identity, '--git', remote))
        self.assertNotEqual(first['id'], second['id'])
        for result in (first, second, legacy):
            environment = control.load_environment(result['id'])
            self.assertIsNone(environment['subdomain'])
            self.assertEqual(str(control.PROJECTS / '_environments' / result['id']), environment['path'])
        self.assertEqual([], control.read_desired()[0])

    def test_dynamic_flag_rejects_static_names(self):
        for extra in (['--subdomain', 'custom'], ['--directory', 'custom']):
            with self.subTest(extra=extra), self.assertRaisesRegex(ValueError, 'dynamic'):
                self.invoke('add', '--dynamic', '--git', 'git@example.test:owner/project.git', *extra)

    def test_empty_repository_can_be_added_and_built_without_creating_commits(self):
        repository = control.PROJECTS.parent / 'empty.git'
        subprocess.run(['git', 'init', '--bare', '-b', 'main', str(repository)], capture_output=True, check=True)
        remote = 'git@example.test:owner/empty.git'
        def run_git(arguments, **kwargs):
            if arguments[0] != 'git':
                return ''
            result = subprocess.run([str(repository) if item == remote else item for item in arguments],
                                    cwd=kwargs.get('cwd'), capture_output=True, text=True)
            if result.returncode:
                raise RuntimeError(f'git failed (exit {result.returncode})')
            return result.stdout

        self.run.side_effect = run_git
        for extra in ([], ['--dynamic', '--branch', 'feature/new', '--base-branch', 'main', '--restore-worktree-after-build']):
            with self.subTest(extra=extra):
                result = json.loads(self.invoke('add', '--git', remote, '--build', ':', *extra))
                environment = control.load_environment(result['id'])
                project = Path(environment['path'])
                self.assertEqual('ready', environment['status'])
                self.assertIsNone(environment['commit'])
                self.assertEqual('feature/new' if extra else 'main', environment['branch'])
                self.assertEqual('', subprocess.run(['git', '-C', str(project), 'for-each-ref'], capture_output=True, text=True, check=True).stdout)
                self.invoke('build', result['id'])
                if not extra:
                    with self.assertRaisesRegex(ValueError, 'empty.example.test already exists'):
                        self.invoke('add', '--git', remote, '--build', ':')

    def test_invalid_head_in_nonempty_repository_is_not_treated_as_empty(self):
        self.run.side_effect = [RuntimeError('invalid HEAD'), 'refs/heads/main\n']
        with self.assertRaisesRegex(RuntimeError, 'invalid HEAD'):
            control.head_commit(control.PROJECTS)

    def test_phpmyadmin_clone_only_downloads_the_selected_branch_tip(self):
        self.run.side_effect = lambda arguments, **kwargs: 'abc\trefs/heads/STABLE\n' if arguments[:2] == ['git', 'ls-remote'] else ''
        for number, repository in enumerate(('https://github.com/phpmyadmin/phpmyadmin.git',
                                             'git@github.com:phpmyadmin/phpmyadmin.git')):
            with self.subTest(repository=repository):
                self.run.reset_mock()
                self.invoke('add', '--git', repository, '--branch', 'STABLE', '--subdomain', f'phpmyadmin-{number}')
                clone = next(call for call in self.run.call_args_list if call.args[0][:2] == ['git', 'clone'])
                arguments = clone.args[0]
                self.assertIn('--progress', arguments)
                self.assertIn('--depth', arguments)
                self.assertEqual('1', arguments[arguments.index('--depth') + 1])
                self.assertIn('--single-branch', arguments)
                self.assertIn('--no-tags', arguments)
                self.assertEqual('STABLE', arguments[arguments.index('--branch') + 1])
                self.assertIs(control.sys.stderr, clone.kwargs.get('output'))

    def test_existing_directory_is_adopted_without_build_until_build_is_requested(self):
        project = control.PROJECTS / 'existing'
        project.mkdir()
        original = project / 'original.txt'
        original.write_text('keep')
        build = 'test "$DB_PASSWORD" = rootpw && test "$DB_DATABASE" = existing && test "$DB_USERNAME" = root && printf built > build-result.txt'
        self.invoke('add', '--id', self.identity, '--subdomain', 'existing', '--db-name', 'existing', '--db-engine', 'mysql', '--build', build)
        environment = control.load_environment(self.identity)
        self.assertFalse((project / 'build-result.txt').exists())
        self.assertEqual('ready', environment['status'])
        self.invoke('build', self.identity)
        self.assertEqual('built', (project / 'build-result.txt').read_text())
        self.assertFalse(environment['project_owned'])
        self.assertTrue(environment['databases_ready'])
        self.assertFalse(environment.get('mysql_owned'))
        self.assertEqual(('mysql', 'existing'), (environment['engine'], environment['database']))
        self.assertIn('CREATE DATABASE IF NOT EXISTS `existing`;', ''.join(call.kwargs.get('input', '') for call in self.run.call_args_list))
        self.assertTrue(Path(environment['setup_environment']).is_file())
        self.assertEqual('keep', original.read_text())
        self.run.reset_mock()
        self.invoke('add', '--id', self.identity)
        control.reconcile(self.settings, control.desired_state(control.read_desired()[0]))
        self.assertFalse(any(call.args[0][0] in ('bash', 'chown', 'mysql', 'psql') for call in self.run.call_args_list))

    def test_new_static_environment_and_failed_build_only_build_on_explicit_request(self):
        project = control.PROJECTS / 'manual'
        self.invoke('add', '--id', self.identity, '--subdomain', 'manual', '--build', 'printf built > build-result.txt')
        self.assertFalse((project / 'build-result.txt').exists())
        self.assertEqual('ready', control.load_environment(self.identity)['status'])
        self.assertIsNone(control.load_environment(self.identity)['build_hash'])
        self.vhost.assert_called()
        self.invoke('build', 'manual')
        self.assertEqual('built', (project / 'build-result.txt').read_text())
        value = control.validate_specification({'subdomain': 'manual', 'build': 'exit 7'})
        _, original = control.read_desired()
        control.write_desired([value], original)
        control.reconcile(self.settings, {self.identity: value})
        self.assertEqual('built', (project / 'build-result.txt').read_text())
        with self.assertRaisesRegex(RuntimeError, 'bash failed'):
            self.invoke('build', 'manual')
        self.assertEqual('failed', control.load_environment(self.identity)['status'])
        control.reconcile(self.settings, {self.identity: value})
        self.assertEqual('ready', control.load_environment(self.identity)['status'])
        self.assertEqual('built', (project / 'build-result.txt').read_text())

    @unittest.skipUnless(os.geteuid() == 0, 'Changing project ownership requires root, as in the container.')
    def test_owned_projects_keep_container_root_ownership_before_and_after_build(self):
        def run_file_commands(arguments, **kwargs):
            if arguments[0] == 'chown':
                subprocess.run(arguments, check=True)
            return ''

        self.run.side_effect = run_file_commands
        self.vhost.side_effect = lambda environment: self.assertEqual(
            (0, 0), (Path(environment['path']).stat().st_uid, Path(environment['path']).stat().st_gid))
        for extra in (['--subdomain', 'manual'], ['--dynamic']):
            with self.subTest(extra=extra):
                result = json.loads(self.invoke('add', *extra, '--build', 'mkdir -p assets && printf built > assets/result.txt'))
                if '--subdomain' in extra:
                    self.invoke('build', result['id'])
                project = Path(result['path'])
                for path in (project, project / 'assets', project / 'assets/result.txt', Path(result['data_path'])):
                    self.assertEqual((0, 0), (path.stat().st_uid, path.stat().st_gid))

    def test_build_arguments_reach_the_build_as_positional_parameters(self):
        project = control.PROJECTS / 'manual'
        self.invoke('add', '--id', self.identity, '--subdomain', 'manual', '--build', 'printf "%s|" "$#" "$@" > build-result.txt')
        self.invoke('build', 'manual', '--', '--db-clone', 'first second', '--build')
        self.assertEqual('3|--db-clone|first second|--build|', (project / 'build-result.txt').read_text())
        self.invoke('build', '--directory', str(project))
        self.assertEqual('0|', (project / 'build-result.txt').read_text())

    def test_existing_site_is_available_during_build_and_failed_build_disables_it(self):
        site = control.ENABLED / ('lamp-' + self.identity + '.conf')
        self.vhost.side_effect = lambda environment: site.write_text(environment['document_root'])
        build = 'test -f ' + str(site) + ' && test ! -f fail-build && printf built > build-result.txt'
        self.invoke('add', '--id', self.identity, '--subdomain', 'manual', '--build', build)
        self.invoke('build', 'manual')
        self.assertEqual('built', (control.PROJECTS / 'manual/build-result.txt').read_text())
        self.assertTrue(site.exists())
        (control.PROJECTS / 'manual/fail-build').touch()
        with self.assertRaisesRegex(RuntimeError, 'bash failed'):
            self.invoke('build', 'manual')
        self.assertFalse(site.exists())

    def test_shared_script_changes_do_not_rebuild_or_reconfigure_static_environments(self):
        remote = 'git@example.test:owner/project.git'
        script = control.build_script(remote)
        script.parent.mkdir()
        script.write_text('printf automatic > build-result.txt\n')
        value = control.validate_specification({'git': remote, 'subdomain': 'manual'})
        control.reconcile(self.settings, {self.identity: value})
        project = control.PROJECTS / 'manual'
        self.assertFalse((project / 'build-result.txt').exists())
        self.vhost.reset_mock()
        script.write_text('exit 1\n')
        with patch.object(control, 'resolve_build', side_effect=AssertionError('Static startup must not load a build script')):
            control.reconcile(self.settings, {self.identity: value})
        self.vhost.assert_not_called()
        self.assertFalse((project / 'build-result.txt').exists())

    def test_new_dynamic_environment_still_builds_automatically(self):
        self.invoke('add', '--id', self.identity, '--build', 'printf dynamic > build-result.txt')
        project = control.PROJECTS / '_environments' / self.identity
        self.assertEqual('dynamic', (project / 'build-result.txt').read_text())

    def test_new_dynamic_site_and_local_hostname_are_available_during_build(self):
        site = control.ENABLED / ('lamp-' + self.identity + '.conf')
        self.vhost.side_effect = lambda environment: site.write_text(environment['document_root'])
        hostname = self.identity + '.example.test'
        build = f'test -f {site} && grep -q "127.0.0.1 {hostname} # lamp" {control.HOSTS} && printf built > build-result.txt'
        self.invoke('add', '--id', self.identity, '--build', build)
        project = control.PROJECTS / '_environments' / self.identity
        self.assertEqual('built', (project / 'build-result.txt').read_text())
        self.assertEqual(str(project), site.read_text())

    def test_failed_initial_build_disables_the_prepared_site(self):
        site = control.ENABLED / ('lamp-' + self.identity + '.conf')
        self.vhost.side_effect = lambda environment: site.write_text(environment['document_root'])
        with self.assertRaisesRegex(RuntimeError, r'bash failed \(exit 7\)'):
            self.invoke('add', '--id', self.identity, '--build', f'test -f {site} && exit 7')
        self.assertFalse(site.exists())
        self.assertEqual('failed', control.load_environment(self.identity)['status'])

    def test_webroot_created_by_the_build_is_configured_afterwards(self):
        site = control.ENABLED / ('lamp-' + self.identity + '.conf')
        self.vhost.side_effect = lambda environment: site.write_text(environment['document_root'])
        build = f'test ! -f {site} && mkdir htdocs && printf index > htdocs/index.php'
        self.invoke('add', '--id', self.identity, '--webroot', 'htdocs', '--build', build)
        project = control.PROJECTS / '_environments' / self.identity
        self.assertEqual(str(project / 'htdocs'), site.read_text())

    def test_initial_build_uses_detected_and_explicit_webroots(self):
        for number, directory in enumerate(('_public', 'public', 'web', 'htdocs')):
            with self.subTest(directory=directory):
                identity = f'{number + 1:012x}'
                site = control.ENABLED / ('lamp-' + identity + '.conf')
                self.vhost.side_effect = lambda environment: site.write_text(environment['document_root'])

                def clone(arguments, **kwargs):
                    if arguments[:2] == ['git', 'clone']:
                        project = Path(arguments[-1])
                        root = project / directory
                        root.mkdir()
                        (root / ('index.html' if directory == '_public' else 'index.php')).write_text('index')
                        if directory == '_public':
                            (project / 'public').mkdir()
                            (project / 'public' / 'index.php').write_text('index')
                        elif directory == 'htdocs':
                            (project / '_public').mkdir()
                    return ''

                self.run.side_effect = clone
                build = f'test "$(cat {site})" = "$PWD/{directory}" && printf built > build-result.txt'
                arguments = ['add', '--id', identity, '--git', 'git@example.test:owner/project.git', '--build', build]
                if directory == 'htdocs':
                    arguments += ['--webroot', directory]
                self.invoke(*arguments)
                project = control.PROJECTS / '_environments' / identity
                self.assertEqual('built', (project / 'build-result.txt').read_text())

    def test_document_root_cannot_follow_a_symlink_outside_the_project(self):
        project = control.PROJECTS / 'project'
        project.mkdir()
        outside = control.PROJECTS / 'outside'
        outside.mkdir()
        (outside / 'index.php').write_text('index')
        (project / 'public').symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, 'inside the project'):
            control.resolve_document_root(project, None)

    def prepare_restore_repository(self):
        repository = control.PROJECTS.parent / 'repository'
        repository.mkdir()
        subprocess.run(['git', 'init', '-b', 'main', str(repository)], capture_output=True, check=True)
        for name, contents in [('generated.txt', 'original'), ('deleted.txt', 'original'),
                               ('user.txt', 'original'), ('.gitignore', '.env\nnode_modules/\n')]:
            (repository / name).write_text(contents)
        subprocess.run(['git', '-C', str(repository), 'add', '.'], check=True)
        subprocess.run(['git', '-C', str(repository), '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
                        'commit', '-m', 'Initial fixture'], capture_output=True, check=True)
        remote = 'git@example.test:owner/restore.git'

        def run_git(arguments, **kwargs):
            if arguments[0] != 'git':
                return ''
            arguments = [str(repository) if argument == remote else argument for argument in arguments]
            return subprocess.run(arguments, cwd=kwargs.get('cwd'), capture_output=True, text=True, check=True).stdout

        self.run.side_effect = run_git
        script = control.build_script(remote)
        script.parent.mkdir()
        script.write_text('printf built > generated.txt\ngit add generated.txt\nrm -f deleted.txt\n'
                          'printf new > untracked.txt\nprintf configuration > .env\n'
                          'mkdir -p node_modules\nprintf dependency > node_modules/package.txt\n')
        return remote, script

    def test_restore_after_build_only_cleans_the_first_successful_clone(self):
        remote, script = self.prepare_restore_repository()
        script.write_text(script.read_text() + 'mkdir -p vendor/new\nprintf build > vendor/new/result.php\n')
        self.invoke('add', '--id', self.identity, '--git', remote, '--branch', 'main', '--restore-worktree-after-build')
        project = control.PROJECTS / '_environments' / self.identity
        self.assertEqual('original', (project / 'generated.txt').read_text())
        self.assertEqual('original', (project / 'deleted.txt').read_text())
        self.assertFalse((project / 'untracked.txt').exists())
        self.assertFalse((project / 'vendor').exists())
        self.assertEqual('', self.run(['git', 'status', '--porcelain', '--untracked-files=all'], cwd=project))
        self.assertEqual('configuration', (project / '.env').read_text())
        self.assertEqual('dependency', (project / 'node_modules/package.txt').read_text())
        self.assertEqual('', subprocess.run(['git', 'diff', '--cached'], cwd=project, capture_output=True, text=True, check=True).stdout)
        self.assertNotIn('restore_worktree_after_build', control.load_environment(self.identity))
        (project / 'user.txt').write_text('user changes')
        subprocess.run(['git', 'add', 'user.txt'], cwd=project, check=True)
        self.invoke('add', '--id', self.identity, '--restore-worktree-after-build')
        self.invoke('build', self.identity)
        self.assertEqual('new', (project / 'untracked.txt').read_text())
        self.assertEqual('build', (project / 'vendor/new/result.php').read_text())
        self.assertEqual('user changes', (project / 'user.txt').read_text())
        self.assertEqual('built', (project / 'generated.txt').read_text())
        self.assertFalse((project / 'deleted.txt').exists())
        self.assertIn('user changes', subprocess.run(['git', 'show', ':user.txt'], cwd=project, capture_output=True, text=True, check=True).stdout)

    def test_initial_build_without_restore_flag_keeps_its_changes(self):
        remote, _ = self.prepare_restore_repository()
        self.invoke('add', '--id', self.identity, '--git', remote, '--branch', 'main')
        project = control.PROJECTS / '_environments' / self.identity
        self.assertEqual('built', (project / 'generated.txt').read_text())
        self.assertFalse((project / 'deleted.txt').exists())

    def test_failed_initial_build_and_later_retry_never_restore_changes(self):
        remote, script = self.prepare_restore_repository()
        script.write_text(script.read_text() + 'test -f retry-ready\n')
        with self.assertRaisesRegex(RuntimeError, 'bash failed'):
            self.invoke('add', '--id', self.identity, '--git', remote, '--branch', 'main', '--restore-worktree-after-build')
        project = control.PROJECTS / '_environments' / self.identity
        self.assertEqual('built', (project / 'generated.txt').read_text())
        (project / 'user.txt').write_text('recovery changes')
        (project / 'retry-ready').touch()
        self.invoke('build', self.identity)
        self.assertEqual('recovery changes', (project / 'user.txt').read_text())
        self.assertEqual('built', (project / 'generated.txt').read_text())

    def test_restore_flag_does_not_touch_an_adopted_checkout(self):
        remote, _ = self.prepare_restore_repository()
        project = control.PROJECTS / '_environments' / self.identity
        project.parent.mkdir()
        self.run(['git', 'clone', remote, str(project)])
        (project / 'user.txt').write_text('existing changes')
        self.invoke('add', '--id', self.identity, '--git', remote, '--branch', 'main', '--restore-worktree-after-build')
        self.assertEqual('original', (project / 'generated.txt').read_text())
        self.invoke('build', self.identity)
        self.assertEqual('existing changes', (project / 'user.txt').read_text())
        self.assertEqual('built', (project / 'generated.txt').read_text())

    def test_restore_flag_is_not_applied_to_static_environments(self):
        remote, _ = self.prepare_restore_repository()
        self.invoke('add', '--id', self.identity, '--git', remote, '--branch', 'main', '--subdomain', 'static',
                    '--restore-worktree-after-build')
        project = control.PROJECTS / 'static'
        (project / 'user.txt').write_text('existing changes')
        self.invoke('build', self.identity)
        self.assertEqual('existing changes', (project / 'user.txt').read_text())
        self.assertEqual('built', (project / 'generated.txt').read_text())

    def test_build_rejects_the_old_init_option(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
            self.invoke('build', '--init', self.identity)
        self.assertEqual(2, raised.exception.code)

    def test_build_restores_tracked_and_removes_new_files_on_request(self):
        remote, script = self.prepare_restore_repository()
        self.invoke('add', '--id', self.identity, '--git', remote, '--branch', 'main', '--subdomain', 'static')
        project = control.PROJECTS / 'static'
        script.write_text(script.read_text() + 'mkdir -p output\nprintf build > output/result.txt\n'
                          'printf staged > added.txt\ngit add added.txt\nprintf "%s" "$1" > .env\n')
        self.invoke('build', '--restore-worktree-after-build', '--directory', str(project), '--', 'argument with spaces')
        self.assertEqual('original', (project / 'generated.txt').read_text())
        self.assertEqual('original', (project / 'deleted.txt').read_text())
        self.assertFalse((project / 'untracked.txt').exists())
        self.assertFalse((project / 'added.txt').exists())
        self.assertFalse((project / 'output').exists())
        self.assertEqual('argument with spaces', (project / '.env').read_text())
        self.assertEqual('dependency', (project / 'node_modules/package.txt').read_text())
        self.assertEqual('', self.run(['git', 'status', '--porcelain'], cwd=project))
        self.invoke('build', self.identity, '--', 'ordinary build')
        self.assertEqual('built', (project / 'generated.txt').read_text())
        self.assertEqual('new', (project / 'untracked.txt').read_text())

    def test_build_restore_rejects_existing_changes_before_running_the_build(self):
        remote, script = self.prepare_restore_repository()
        self.invoke('add', '--id', self.identity, '--git', remote, '--branch', 'main', '--subdomain', 'static')
        project = control.PROJECTS / 'static'
        script.write_text('touch build-ran\n')
        for path, contents in (('user.txt', 'modified'), ('untracked.txt', 'user file'), ('empty', None)):
            with self.subTest(path=path):
                entry = project / path
                if contents is None:
                    entry.mkdir()
                else:
                    entry.write_text(contents)
                with self.assertRaisesRegex(ValueError, 'requires a clean Git checkout'):
                    self.invoke('build', '--restore-worktree-after-build', self.identity)
                self.assertFalse((project / 'build-ran').exists())
                if contents is None:
                    entry.rmdir()
                else:
                    self.assertEqual(contents, entry.read_text())
                    if path == 'user.txt':
                        entry.write_text('original')
                    else:
                        entry.unlink()
                self.assertEqual('ready', control.load_environment(self.identity)['status'])

    def test_failed_build_restore_keeps_its_changes(self):
        remote, script = self.prepare_restore_repository()
        self.invoke('add', '--id', self.identity, '--git', remote, '--branch', 'main', '--subdomain', 'static')
        project = control.PROJECTS / 'static'
        script.write_text(script.read_text() + 'exit 3\n')
        with self.assertRaisesRegex(RuntimeError, 'bash failed'):
            self.invoke('build', '--restore-worktree-after-build', self.identity)
        self.assertEqual('built', (project / 'generated.txt').read_text())
        self.assertEqual('new', (project / 'untracked.txt').read_text())

    def test_build_restore_does_not_restore_after_a_branch_switch_at_the_same_commit(self):
        remote, script = self.prepare_restore_repository()
        self.invoke('add', '--id', self.identity, '--git', remote, '--branch', 'main', '--subdomain', 'static')
        project = control.PROJECTS / 'static'
        script.write_text(script.read_text() + 'git switch -c build-branch\n')
        with self.assertRaisesRegex(ValueError, 'HEAD changed'):
            self.invoke('build', '--restore-worktree-after-build', self.identity)
        self.assertEqual('built', (project / 'generated.txt').read_text())
        self.assertEqual('new', (project / 'untracked.txt').read_text())

    def test_add_refuses_to_clean_after_switching_branches_at_the_same_commit(self):
        remote, script = self.prepare_restore_repository()
        script.write_text(script.read_text() + 'git switch -c build-branch\n')
        with self.assertRaisesRegex(ValueError, 'HEAD changed'):
            self.invoke('add', '--id', self.identity, '--git', remote, '--branch', 'main', '--restore-worktree-after-build')
        project = control.PROJECTS / '_environments' / self.identity
        self.assertEqual('built', (project / 'generated.txt').read_text())
        self.assertEqual('new', (project / 'untracked.txt').read_text())

    def test_restore_refuses_a_build_that_changed_head(self):
        remote, script = self.prepare_restore_repository()
        script.write_text(script.read_text() + 'git -c user.name=Test -c user.email=test@example.invalid commit -m "Build commit"\n')
        with self.assertRaisesRegex(ValueError, 'HEAD changed'):
            self.invoke('add', '--id', self.identity, '--git', remote, '--branch', 'main', '--restore-worktree-after-build')
        project = control.PROJECTS / '_environments' / self.identity
        self.assertEqual('built', (project / 'generated.txt').read_text())

    def test_restore_requires_a_clean_initial_clone(self):
        remote, _ = self.prepare_restore_repository()
        run_git = self.run.side_effect

        def dirty_clone(arguments, **kwargs):
            result = run_git(arguments, **kwargs)
            if arguments[:2] == ['git', 'clone']:
                (Path(arguments[-1]) / 'user.txt').write_text('unexpected changes')
            return result

        self.run.side_effect = dirty_clone
        with self.assertRaisesRegex(ValueError, 'initial clone is not clean'):
            self.invoke('add', '--id', self.identity, '--git', remote, '--branch', 'main', '--restore-worktree-after-build')
        project = control.PROJECTS / '_environments' / self.identity
        self.assertEqual('unexpected changes', (project / 'user.txt').read_text())
        self.assertEqual('original', (project / 'generated.txt').read_text())

    def test_restore_flag_allows_an_empty_environment_without_git(self):
        self.invoke('add', '--id', self.identity, '--restore-worktree-after-build', '--build', 'printf built > result.txt')
        project = control.PROJECTS / '_environments' / self.identity
        self.assertEqual('built', (project / 'result.txt').read_text())
        self.assertFalse(any(call.args[0][0] == 'git' for call in self.run.call_args_list))

    def test_yaml_add_uses_repository_script_without_changing_existing_git_checkout(self):
        project = control.PROJECTS / 'existing'
        project.mkdir()
        remote = 'git@example.test:owner/project.git'
        script = control.build_script(remote)
        script.parent.mkdir()
        script.write_text('printf built > build-result.txt\n')
        value = control.validate_specification({'git': remote, 'subdomain': 'existing'})
        control.write_desired([value], None)
        control.reconcile(self.settings, control.desired_state(control.read_desired()[0]))
        self.assertFalse((project / 'build-result.txt').exists())
        self.assertFalse(any(call.args[0][0] in ('git', 'chown', 'bash') for call in self.run.call_args_list))
        script.write_text('printf changed > build-result.txt\n')
        control.reconcile(self.settings, control.desired_state(control.read_desired()[0]))
        self.assertFalse((project / 'build-result.txt').exists())
        identity = control.environments()[0]['id']
        self.invoke('build', identity)
        self.assertEqual('changed', (project / 'build-result.txt').read_text())
        self.assertEqual('ready', control.load_environment(identity)['status'])

    def test_failed_project_build_retries_without_recreating_databases(self):
        project = control.PROJECTS / 'created'
        remote = 'git@example.test:owner/project.git'
        script = control.build_script(remote)
        script.parent.mkdir()
        script.write_text('exit 1\n')
        self.invoke('add', '--id', self.identity, '--git', remote, '--subdomain', 'created')
        with self.assertRaisesRegex(RuntimeError, 'bash failed'):
            self.invoke('build', 'created')
        self.assertEqual('failed', control.load_environment(self.identity)['status'])
        script.write_text('printf recovered > build-result.txt\n')
        self.run.reset_mock()
        self.invoke('build', 'created')
        self.assertEqual('recovered', (project / 'build-result.txt').read_text())
        self.assertFalse(any(call.args[0][0] in ('mysql', 'psql') for call in self.run.call_args_list))

    def test_reconciliation_keeps_static_directories_even_after_builds(self):
        for adopted in (True, False):
            with self.subTest(adopted=adopted):
                label = 'existing' if adopted else 'created'
                project = control.PROJECTS / label
                if adopted:
                    project.mkdir()
                value = control.validate_specification({'subdomain': [label, label + '-alias'], 'build': 'printf built > keep.txt'})
                control.reconcile(self.settings, {self.identity: value})
                if not adopted:
                    control.write_desired([value], None)
                    self.invoke('build', label)
                self.run.reset_mock()
                control.reconcile(self.settings, {})
                if adopted:
                    self.assertFalse((project / 'keep.txt').exists())
                else:
                    self.assertEqual('built', (project / 'keep.txt').read_text())
                self.assertTrue(project.is_dir())
                self.assertEqual(0, len(control.environments()))
                self.assertEqual(0, sum('DROP DATABASE' in call.kwargs.get('input', '') for call in self.run.call_args_list))

    def test_explicit_remove_deletes_a_lamp_created_static_directory(self):
        self.invoke('add', '--subdomain', 'bruno')
        project = control.PROJECTS / 'bruno'
        (project / 'build-result.txt').write_text('built')
        self.invoke('remove', 'bruno')
        self.assertFalse(project.exists())
        self.assertEqual([], control.read_desired()[0])

    def test_explicit_remove_keeps_a_project_used_by_another_environment(self):
        self.invoke('add', '--subdomain', 'bruno')
        self.invoke('add', '--subdomain', 'second', '--directory', 'bruno/nested')
        self.invoke('remove', 'bruno')
        self.assertTrue((control.PROJECTS / 'bruno' / 'nested').is_dir())
        self.assertEqual(['second'], [environment['subdomain'] for environment in control.environments()])

    def test_dynamic_directories_are_deleted_whether_created_or_adopted(self):
        for adopted in (True, False):
            with self.subTest(adopted=adopted):
                project = control.PROJECTS / '_environments' / self.identity
                if adopted:
                    project.mkdir(parents=True)
                control.reconcile(self.settings, {self.identity: control.validate_specification({})})
                (project / 'temporary.txt').write_text('temporary data')
                control.remove(self.identity)
                self.assertFalse(project.exists())
                self.assertTrue(project.parent.is_dir())

    def test_replaced_adopted_dynamic_directory_cannot_be_deleted(self):
        project = control.PROJECTS / '_environments' / self.identity
        project.mkdir(parents=True)
        control.reconcile(self.settings, {self.identity: control.validate_specification({})})
        project.rename(project.with_name('original'))
        project.mkdir()
        source = project / 'keep.txt'
        source.write_text('foreign replacement')
        with self.assertRaisesRegex(ValueError, 'replaced'):
            control.remove(self.identity)
        self.assertEqual('foreign replacement', source.read_text())

    def test_managed_directory_survives_device_renumbering(self):
        self.invoke('add', '--id', self.identity, '--subdomain', 'managed')
        environment = control.load_environment(self.identity)
        project = Path(environment['path'])
        original_stat = Path.stat

        def remounted(path, *args, **kwargs):
            status = original_stat(path, *args, **kwargs)
            if path == project:
                values = list(status)
                values[2] += 32
                return os.stat_result(values)
            return status

        with patch.object(Path, 'stat', remounted):
            self.assertEqual(project, control.environment_project(environment))

    def test_managed_directory_on_another_filesystem_is_rejected(self):
        self.invoke('add', '--id', self.identity, '--subdomain', 'managed')
        environment = control.load_environment(self.identity)
        filesystem = os.statvfs(environment['path']).f_fsid
        with patch.object(control.os, 'statvfs') as status:
            status.return_value.f_fsid = filesystem + 1
            with self.assertRaisesRegex(ValueError, 'managed.example.test.*replaced'):
                control.environment_project(environment)

    def test_verified_legacy_project_identity_is_migrated(self):
        self.invoke('add', '--id', self.identity, '--subdomain', 'managed')
        environment = control.load_environment(self.identity)
        project = Path(environment['path'])
        status = project.stat()
        environment['project_identity'] = [status.st_dev, status.st_ino]
        control.save_environment(environment)
        self.assertEqual(project, control.environment_project(environment))
        self.assertEqual({'filesystem': os.statvfs(project).f_fsid, 'inode': status.st_ino},
                         control.load_environment(self.identity)['project_identity'])

    def test_unverified_legacy_project_identity_is_not_migrated(self):
        self.invoke('add', '--id', self.identity, '--subdomain', 'managed')
        environment = control.load_environment(self.identity)
        status = Path(environment['path']).stat()
        environment['project_identity'] = [status.st_dev + 32, status.st_ino]
        control.save_environment(environment)
        with self.assertRaisesRegex(ValueError, 'managed.example.test.*replaced'):
            control.environment_project(environment)
        self.assertEqual(environment['project_identity'], control.load_environment(self.identity)['project_identity'])

    def test_legacy_adopted_environment_does_not_build_on_unchanged_start(self):
        project = control.PROJECTS / 'legacy'
        project.mkdir()
        value = control.validate_specification({'subdomain': 'legacy', 'build': 'printf setup'})
        control.reconcile(self.settings, {self.identity: value})
        environment = control.load_environment(self.identity)
        for key in ('engine', 'database', 'setup_environment', 'build_hash', 'mysql_database', 'postgres_database'):
            environment[key] = None
        environment['mysql_owned'] = environment['postgres_owned'] = environment['databases_ready'] = False
        control.save_environment(environment)
        with patch.object(control, 'add') as add:
            control.reconcile(self.settings, {self.identity: value})
        add.assert_not_called()

    def test_build_command_reruns_configured_build_for_legacy_adopted_environment(self):
        project = control.PROJECTS / 'legacy'
        project.mkdir()
        value = control.validate_specification({'subdomain': 'legacy', 'build': 'printf built > build-result.txt'})
        control.write_desired([value], None)
        control.reconcile(self.settings, control.desired_state(control.read_desired()[0]))
        environment = control.environments()[0]
        identity = environment['id']
        for key in ('engine', 'database', 'setup_environment', 'build_hash', 'mysql_database', 'postgres_database'):
            environment[key] = None
        environment['mysql_owned'] = environment['postgres_owned'] = environment['databases_ready'] = False
        control.save_environment(environment)
        self.assertEqual('', self.invoke('build', identity))
        environment = control.load_environment(identity)
        self.assertEqual('built', (project / 'build-result.txt').read_text())
        self.assertEqual('ready', environment['status'])
        self.assertTrue(environment['databases_ready'])
        self.assertTrue(Path(environment['setup_environment']).is_file())
        (project / 'build-result.txt').unlink()
        self.run.reset_mock()
        control.reconcile(self.settings, control.desired_state(control.read_desired()[0]))
        self.assertFalse((project / 'build-result.txt').exists())
        self.assertFalse(any(call.args[0][0] in ('bash', 'mysql', 'psql') for call in self.run.call_args_list))
        self.invoke('build', identity)
        self.assertEqual('built', (project / 'build-result.txt').read_text())
        self.assertFalse(any(call.args[0][0] in ('mysql', 'psql') for call in self.run.call_args_list))

    def test_static_databases_are_fixed_never_dropped_and_imported_with_root(self):
        (control.PROJECTS / 'shop').mkdir()
        self.assertEqual('shop', json.loads(self.invoke('add', '--subdomain', 'shop', '--db-name', 'shop', '--db-engine', 'postgres'))['database'])
        environment = control.environments()[0]
        inputs = ''.join(call.kwargs.get('input', '') for call in self.run.call_args_list)
        self.assertIn("SELECT datname FROM pg_database WHERE datname='shop';", inputs)
        self.assertIn('CREATE DATABASE "shop";', inputs)
        self.assertNotIn('lamp_', inputs)
        setup = Path(environment['setup_environment']).read_text()
        self.assertIn("export DB_CONNECTION=pgsql\n", setup)
        self.assertIn('export PATH=' + str(control.STATE / 'environments' / environment['id'] / 'bin') + ':"$PATH"\n', setup)
        self.assertNotIn('export PATH=/', setup.replace('export PATH=' + str(control.STATE), ''))
        self.assertIn("export PGDATABASE=shop\n", setup)
        self.assertIn("export PGUSER=postgres\n", setup)
        self.assertIn("export DB_PASSWORD=rootpw\n", setup)
        (control.CONFIGURATION / 'syncdb').mkdir()
        (control.CONFIGURATION / 'syncdb' / 'shop.json').write_text(json.dumps({'engine': 'mysql', 'source': {}}))
        with patch.object(control, 'run_sync') as sync, self.assertRaisesRegex(ValueError, 'profile is for mysql'):
            control.sync_database(environment, 'shop')
        sync.assert_not_called()
        self.run.reset_mock()
        control.remove(environment['id'])
        self.assertNotIn('DROP DATABASE', ''.join(call.kwargs.get('input', '') for call in self.run.call_args_list))
        (control.PROJECTS / 'blog').mkdir()
        self.invoke('add', '--subdomain', 'blog', '--db-name', 'blog', '--db-engine', 'mysql')
        environment = control.environments()[0]
        (control.CONFIGURATION / 'syncdb' / 'blog.json').write_text(json.dumps({'engine': 'mysql', 'source': {}}))
        with patch.object(control, 'run_sync') as sync:
            control.sync_database(environment, 'blog')
        self.assertEqual({'host': 'localhost', 'port': '3306', 'database': 'blog', 'username': 'root', 'password': 'rootpw',
                          'ssh': False, 'cmd': 'mysql', 'sql_log_bin': False}, sync.call_args.args[1]['target'])
        for arguments in (['--subdomain', 'x', '--db-name', 'x'], ['--db-name', 'x', '--db-engine', 'mysql'], ['--subdomain', 'x', '--db-name', 'a b', '--db-engine', 'mysql']):
            with self.subTest(arguments=arguments), self.assertRaises((ValueError, SystemExit)):
                self.invoke('add', *arguments)
        dynamic = json.loads(self.invoke('add'))
        environment = [item for item in control.environments() if item['id'] == dynamic['id']][0]
        (control.CONFIGURATION / 'syncdb' / 'blog-production-local.json').write_text(json.dumps({'engine': 'mysql', 'source': {}, 'replace': {
            'https://www.blog.com': 'https://blog.other.test', '@blog.other.test': '@www.blog.com', 'shop.blog.com': 'blog-shop.other.test',
            'smtp.blog.com': 'sslout.provider.test', 'wp-fastest-cache': 'wpfastestcache.off', 'blog.sub.production.com': 'blog.other.test'}}))
        with patch.object(control, 'run_sync') as sync:
            control.sync_database(environment, 'blog-production-local')
        hostname = dynamic['id'] + '.example.test'
        self.assertEqual({'https://www.blog.com': 'https://' + hostname, '@' + hostname: '@www.blog.com', 'shop.blog.com': dynamic['id'] + '-shop.example.test',
                          'smtp.blog.com': 'sslout.provider.test', 'wp-fastest-cache': 'wpfastestcache.off', 'blog.sub.production.com': hostname},
                         sync.call_args.args[1]['replace'])
        self.assertEqual('lamp_' + dynamic['id'], sync.call_args.args[1]['target']['database'])
        self.assertEqual(360, sync.call_args.args[1]['cache'])
        self.assertEqual(min(16, os.cpu_count() or 1), sync.call_args.args[1]['threads'])
        (control.CONFIGURATION / 'syncdb' / 'fresh-production-local.json').write_text(json.dumps({'engine': 'mysql', 'source': {}, 'cache': 0, 'threads': 1}))
        with patch.object(control, 'run_sync') as sync:
            control.sync_database(environment, 'fresh-production-local')
        self.assertEqual((0, 1), (sync.call_args.args[1]['cache'], sync.call_args.args[1]['threads']))
        (control.PROJECTS / 'plain').mkdir()
        self.invoke('add', '--subdomain', 'plain')
        plain = [item for item in control.environments() if item['subdomain'] == 'plain'][0]
        self.assertNotIn('DB_', Path(plain['setup_environment']).read_text())
        self.assertIsNone(plain['database'])

    def test_a_build_switches_a_dynamic_environment_to_postgres(self):
        dynamic = json.loads(self.invoke('add'))
        with patch.dict(os.environ, {'LAMP_ID': dynamic['id']}):
            self.assertEqual('export DB_CONNECTION=pgsql\nexport DB_PORT=5432\n', self.invoke('db_engine', 'postgres'))
        setup = Path(control.load_environment(dynamic['id'])['setup_environment']).read_text()
        self.assertIn('export DB_CONNECTION=pgsql\n', setup)
        self.assertIn('export DB_PORT=5432\n', setup)
        self.assertIn('export DB_DATABASE=lamp_' + dynamic['id'] + '\n', setup)
        self.assertIn('db_engine() {', setup)
        (control.PROJECTS / 'shop').mkdir()
        static = json.loads(self.invoke('add', '--subdomain', 'shop', '--db-name', 'shop', '--db-engine', 'mysql'))
        with patch.dict(os.environ, {'LAMP_ID': static['id']}):
            self.assertEqual('', self.invoke('db_engine', 'mysql'))
            with self.assertRaisesRegex(ValueError, 'env.yaml sets db_engine mysql'):
                self.invoke('db_engine', 'postgres')

    def test_reset_removes_only_the_dynamic_environments(self):
        (control.PROJECTS / 'shop').mkdir()
        self.invoke('add', '--subdomain', 'shop')
        first, second = json.loads(self.invoke('add'))['id'], json.loads(self.invoke('add'))['id']
        output = self.invoke('reset')
        self.assertIn('2 dynamic environment(s) removed', output)
        self.assertEqual(['shop'], [item['subdomain'] for item in control.environments()])
        self.assertTrue((control.PROJECTS / 'shop').is_dir())
        for identity in (first, second):
            self.assertFalse((control.PROJECTS / '_environments' / identity).exists())
        self.assertIn('0 dynamic environment(s) removed', self.invoke('reset'))

    def test_commands_accept_a_subdomain_instead_of_the_id(self):
        (control.PROJECTS / 'site').mkdir()
        identity = json.loads(self.invoke('add', '--subdomain', ['site', 'shop'][0], '--alias', 'shop'))['id']
        self.assertEqual(identity, json.loads(self.invoke('show', 'site'))['id'])
        self.assertEqual(identity, control.resolve_identity(identity))
        for value in ('missing', 'shop', 'Site', 'a b'):
            with self.subTest(value=value), self.assertRaises((ValueError, SystemExit)):
                self.invoke('show', value)
        self.invoke('remove', 'site')
        self.assertEqual([], control.environments())

    def test_syncdb_command_runs_the_profile_unchanged(self):
        (control.CONFIGURATION / 'syncdb').mkdir()
        (control.STATE / 'syncdb').mkdir()
        with self.assertRaisesRegex(ValueError, 'No syncdb profile'):
            self.invoke('sync', 'shop-production-local')
        (control.CONFIGURATION / 'syncdb' / 'shop-production-local.json').write_text('{"target": {"database": "shop", "password": "root"}}')
        seen = {}
        def capture(arguments, **options):
            if arguments[:1] == ['php8.5']:
                seen['arguments'] = arguments
                seen['profile'] = (control.STATE / 'syncdb' / 'shop-production-local.json').read_text()
            return ''
        self.run.side_effect = capture
        self.assertEqual('✅ shop-production-local imported\n', self.invoke('sync', 'shop-production-local'))
        self.assertEqual('shop-production-local', seen['arguments'][-1])
        self.assertEqual('{"target": {"database": "shop", "password": "root"}}', seen['profile'])
        self.assertFalse((control.STATE / 'syncdb' / 'shop-production-local.json').exists())
        with self.subTest('traversal'), self.assertRaises((ValueError, SystemExit)):
            self.invoke('sync', '../settings')

    def test_hosts_file_lists_every_environment_hostname(self):
        (control.PROJECTS / 'site').mkdir()
        identity = json.loads(self.invoke('add', '--subdomain', 'site', '--alias', 'shop'))['id']
        self.assertEqual(['127.0.0.1 localhost', '127.0.0.1 site-shop.example.test # lamp', '127.0.0.1 site.example.test # lamp'],
                         control.HOSTS.read_text().splitlines())
        self.invoke('remove', identity)
        self.assertEqual(['127.0.0.1 localhost'], control.HOSTS.read_text().splitlines())

    def test_certificate_is_requested_once_and_renewed_afterwards(self):
        settings = {'domain': 'example.test', 'cloudflare': {'token': 'test-token', 'email': 'jane@example.test'}}
        with self.assertRaisesRegex(ValueError, 'cloudflare.token'):
            control.ensure_certificate({'domain': 'example.test'})
        with patch.object(control, 'LETSENCRYPT', control.STATE / 'letsencrypt'):
            control.ensure_certificate(settings)
            certbot = [call.args[0] for call in self.run.call_args_list if call.args[0][0] == 'certbot']
            self.assertEqual(['certbot', 'certonly', '--non-interactive', '--agree-tos', '--email', 'jane@example.test', '--dns-cloudflare',
                              '--dns-cloudflare-credentials', str(control.STATE / 'secrets' / 'cloudflare.ini'), '--dns-cloudflare-propagation-seconds', '30',
                              '--cert-name', 'example.test', '-d', 'example.test', '-d', '*.example.test'], certbot[-1])
            self.assertEqual('dns_cloudflare_api_token = test-token\n', (control.STATE / 'secrets' / 'cloudflare.ini').read_text())
            self.assertEqual(0o600, (control.STATE / 'secrets' / 'cloudflare.ini').stat().st_mode & 0o777)
            (control.STATE / 'letsencrypt' / 'live' / 'example.test').mkdir(parents=True)
            (control.STATE / 'letsencrypt' / 'live' / 'example.test' / 'fullchain.pem').write_text('cert')
            self.run.reset_mock()
            control.ensure_certificate(settings)
            self.assertEqual([['certbot', 'renew', '--non-interactive', '--quiet']], [call.args[0] for call in self.run.call_args_list if call.args[0][0] == 'certbot'])

    def test_build_output_is_written_to_a_private_log_named_in_the_failure(self):
        project = control.PROJECTS / 'logged'
        value = control.validate_specification({'subdomain': 'logged', 'build': 'echo progress; echo problem >&2; exit 3'})
        self.invoke('add', '--id', self.identity, '--subdomain', 'logged', '--build', value['build'])
        with patch.object(control, 'print', create=True) as messages, \
             self.assertRaisesRegex(RuntimeError, 'Build log: .*/environments/abcdef012345/build.log') as raised:
            self.invoke('build', 'logged')
        self.assertIn('logged.example.test (abcdef012345): bash failed (exit 3)', str(raised.exception))
        messages.assert_any_call('❌ logged.example.test (abcdef012345) failed; fix the reported error and retry',
                                 file=control.sys.stderr)
        log = control.STATE / 'environments' / self.identity / 'build.log'
        self.assertIn('+ echo progress\nprogress\n', log.read_text())
        self.assertIn('problem\n', log.read_text())
        self.assertEqual(0o600, log.stat().st_mode & 0o777)
        value['build'] = 'echo fixed'
        _, original = control.read_desired()
        control.write_desired([value], original)
        control.reconcile(self.settings, {self.identity: value})
        self.invoke('build', 'logged')
        self.assertIn('fixed\n', log.read_text())
        self.assertEqual('ready', control.load_environment(self.identity)['status'])

    def test_build_command_requires_configured_build_and_known_environment(self):
        control.write_desired([control.validate_specification({'subdomain': 'plain'})], None)
        (control.PROJECTS / 'plain').mkdir()
        control.reconcile(self.settings, control.desired_state(control.read_desired()[0]))
        with self.assertRaisesRegex(ValueError, 'has no build'):
            self.invoke('build', control.environments()[0]['id'])
        with self.assertRaisesRegex(ValueError, 'not found'):
            self.invoke('build', 'abcdef012346')

    def test_cli_server_admin_matches_apache_configuration_and_default(self):
        for admin in ('admin@example.test', None):
            with self.subTest(admin=admin):
                (control.CONFIGURATION / 'settings.yaml').write_text(control.yaml.safe_dump({'apache': {'admin': admin}} if admin else {}))
                self.invoke('add', '--id', self.identity, '--subdomain', 'cli-admin')
                environment = control.load_environment(self.identity)
                control.write_setup(environment)
                result = subprocess.run(['bash', '-c', 'source "$1"; printf "%s" "$SERVER_ADMIN"',
                                         'bash', environment['setup_environment']], capture_output=True, text=True)
                self.assertEqual(0, result.returncode, result.stderr)
                self.assertEqual(admin or 'webmaster@localhost', result.stdout)

    def test_node_access_preload_keeps_existing_node_options_without_credentials(self):
        with patch.dict(os.environ, {'NODE_OPTIONS': '--max-old-space-size=2048'}):
            self.invoke('add', '--id', self.identity, '--subdomain', 'browser')
            environment = control.load_environment(self.identity)
            variables = control.build_environment(environment)
        self.assertEqual('--max-old-space-size=2048 --require=/opt/lamp/node-access.cjs', variables['NODE_OPTIONS'])
        setup = Path(environment['setup_environment']).read_text()
        self.assertIn('export NODE_OPTIONS=', setup)
        self.assertIn('--require=/opt/lamp/node-access.cjs', setup)
        self.assertNotIn('CF-Access-Client-Secret', setup)
        with patch.dict(os.environ, {'NODE_OPTIONS': variables['NODE_OPTIONS']}):
            self.assertEqual(variables['NODE_OPTIONS'], control.build_environment(environment)['NODE_OPTIONS'])

    def test_build_by_directory_uses_registered_environment_from_root_or_subfolder(self):
        project = control.PROJECTS / 'project-folder'
        (project / 'folder with spaces').mkdir(parents=True)
        self.invoke('add', '--subdomain', 'different-name', '--directory', project.name,
                    '--build', 'printf built >> build-result.txt')
        self.invoke('build', '--directory', str(project))
        self.invoke('build', '--directory', str(project / 'folder with spaces'))
        self.assertEqual('builtbuilt', (project / 'build-result.txt').read_text())

    def test_build_by_unregistered_directory_does_not_build_other_projects(self):
        project = control.PROJECTS / 'project'
        project.mkdir()
        self.invoke('add', '--subdomain', 'project', '--build', 'touch build-result.txt')
        with self.assertRaisesRegex(ValueError, 'No environment.*directory'):
            self.invoke('build', '--directory', str(control.PROJECTS / 'project-other'))
        self.assertFalse((project / 'build-result.txt').exists())

    def test_build_by_directory_selects_closest_project_root(self):
        project = control.PROJECTS / 'parent'
        child = project / 'child'
        child.mkdir(parents=True)
        self.invoke('add', '--subdomain', 'parent', '--build', 'touch build-result.txt')
        self.invoke('add', '--subdomain', 'child', '--directory', 'parent/child',
                    '--build', 'touch build-result.txt')
        self.invoke('build', '--directory', str(child))
        self.assertTrue((child / 'build-result.txt').exists())
        self.assertFalse((project / 'build-result.txt').exists())

    def test_exec_by_directory_selects_project_and_loads_its_setup(self):
        project = control.PROJECTS / 'parent'
        child = project / 'child'
        folder = child / 'folder with spaces # $(false)'
        folder.mkdir(parents=True)
        self.invoke('add', '--subdomain', 'parent')
        self.invoke('add', '--subdomain', 'different-name', '--directory', 'parent/child')
        environment = next(item for item in control.environments() if item['path'] == str(child))
        for arguments in (('--directory', str(child)), ('--directory', str(folder)), ('different-name',)):
            with self.subTest(arguments=arguments), patch.object(control.os, 'chdir') as change_directory, \
                 patch.object(control.os, 'execvp', side_effect=SystemExit(0)) as execute, \
                 patch.object(control, 'read_desired', side_effect=AssertionError('exec must not reconcile')), \
                 self.assertRaises(SystemExit):
                self.invoke('exec', *arguments, 'printf "%s" "$LAMP_ID" && false')
            change_directory.assert_called_once_with(Path(arguments[1]) if arguments[0] == '--directory' else child)
            shell, command = execute.call_args.args
            self.assertEqual('bash', shell)
            self.assertEqual(['bash', '-c'], command[:2])
            self.assertIn(environment['setup_environment'], command[2])
            self.assertIn('export SERVER_ADMIN=webmaster@localhost\n', command[2])
            self.assertIn('nvm use --silent', command[2])
            self.assertTrue(command[2].endswith('printf "%s" "$LAMP_ID" && false'))

    def test_exec_creates_web_readable_files_without_exposing_setup_or_logs(self):
        project = control.PROJECTS / 'project'
        (project / 'nested').mkdir(parents=True)
        self.invoke('add', '--id', self.identity, '--subdomain', 'project')
        environment = control.load_environment(self.identity)
        log = control.STATE / 'environments' / self.identity / 'build.log'
        log.write_text('private build output')
        self.addCleanup(os.chdir, os.getcwd())

        def execute(shell, command):
            result = subprocess.run(command, capture_output=True, text=True)
            self.assertEqual(0, result.returncode, result.stderr)
            raise SystemExit(result.returncode)

        for selection in ((self.identity,), ('project',), ('--directory', str(project)),
                          ('--directory', str(project / 'nested'))):
            for inherited_umask in (0o022, 0o077):
                with self.subTest(selection=selection, inherited_umask=inherited_umask):
                    os.umask(inherited_umask)
                    folder = Path(selection[1]) if selection[0] == '--directory' else project
                    directory = folder / f'assets-{len(list(folder.glob("assets-*")))}'
                    script = f'mkdir {directory.name} && printf bundle > {directory.name}/bundle.js'
                    with patch.object(control.os, 'execvp', side_effect=execute), self.assertRaises(SystemExit):
                        self.invoke('exec', *selection, script)
                    self.assertEqual(0o755, directory.stat().st_mode & 0o777)
                    self.assertEqual(0o644, (directory / 'bundle.js').stat().st_mode & 0o777)
                    self.assertEqual(0o600, Path(environment['setup_environment']).stat().st_mode & 0o777)
                    self.assertEqual(0o600, log.stat().st_mode & 0o777)

    def test_exec_outside_registered_projects_keeps_generic_container_shell(self):
        (control.PROJECTS / 'project').mkdir()
        folder = control.PROJECTS / 'project-other'
        folder.mkdir()
        self.invoke('add', '--subdomain', 'project')
        os.umask(0o022)
        with patch.object(control.os, 'chdir') as change_directory, \
             patch.object(control.os, 'execvp', side_effect=SystemExit(0)) as execute, \
             self.assertRaises(SystemExit):
            self.invoke('exec', '--directory', str(folder), 'exit 7')
        change_directory.assert_called_once_with(folder)
        shell, command = execute.call_args.args
        self.assertEqual('bash', shell)
        self.assertEqual(['bash', '-lc'], command[:2])
        self.assertIn('export SERVER_ADMIN=webmaster@localhost\n', command[2])
        self.assertIn('nvm use --silent', command[2])
        self.assertTrue(command[2].endswith('exit 7'))
        self.assertEqual(0o022, os.umask(0o022))

    def test_exec_selects_node_before_command_and_stops_on_missing_version(self):
        project = control.PROJECTS / 'project'
        project.mkdir()
        self.invoke('add', '--subdomain', 'project')
        outside = control.PROJECTS / 'outside'
        outside.mkdir()
        (Path(os.environ['NVM_DIR']) / 'nvm.sh').write_text(
            'nvm_find_nvmrc() { printf "%s" "$PWD/.nvmrc"; }\n'
            'nvm() { [[ $(cat .nvmrc) != missing ]] || return 127; export SELECTED_NODE=$(cat .nvmrc); }\n'
        )
        self.addCleanup(os.chdir, os.getcwd())

        def execute(shell, command):
            result = subprocess.run(command, capture_output=True, text=True)
            self.assertEqual('26.11.1' if version == '26.11.1' else '', result.stdout)
            raise SystemExit(result.returncode)

        for folder in (project, outside):
            for version in ('26.11.1', 'missing'):
                with self.subTest(folder=folder, version=version):
                    (folder / '.nvmrc').write_text(version)
                    with patch.object(control.os, 'execvp', side_effect=execute), self.assertRaises(SystemExit) as raised:
                        self.invoke('exec', '--directory', str(folder), 'printf "%s" "$SELECTED_NODE"')
                    self.assertEqual(0 if version == '26.11.1' else 127, raised.exception.code)

    def test_exec_rejects_unready_or_ambiguous_environment_without_running_command(self):
        project = control.PROJECTS / 'project'
        project.mkdir()
        self.invoke('add', '--id', self.identity, '--subdomain', 'project')
        environment = control.load_environment(self.identity)
        environment['status'] = 'failed'
        control.save_environment(environment)
        with patch.object(control.os, 'execvp') as execute, self.assertRaisesRegex(ValueError, 'not ready'):
            self.invoke('exec', '--directory', str(project), 'echo must-not-run')
        execute.assert_not_called()
        with patch.object(control, 'environments', return_value=[environment, environment]), \
             patch.object(control.os, 'execvp') as execute, \
             self.assertRaisesRegex(ValueError, 'Multiple environments match'):
            self.invoke('exec', '--directory', str(project), 'echo must-not-run')
        execute.assert_not_called()

    def test_host_exec_forwards_directory_and_script_unchanged_and_preserves_exit_status(self):
        root = control.PROJECTS.parent
        folder = root / 'folder with spaces # $(false)'
        folder.mkdir()
        (root / '.git').mkdir()
        (root / '.config').mkdir()
        (root / '.config/setup.yaml').write_text('domain: example.test\n')
        (root / 'docker').mkdir()
        (root / 'docker/docker-compose.override.yml').write_text('services: {}\n')
        (root / 'lamp').write_text((Path(__file__).parents[2] / 'lamp').read_text())
        (root / 'bin').mkdir()
        docker = root / 'bin/docker'
        docker.write_text('#!/usr/bin/env python3\nimport json, sys\nif sys.argv[1] == "info": sys.exit(0)\nprint(json.dumps(sys.argv[1:]))\nsys.exit(7)\n')
        docker.chmod(0o755)
        script = 'printf "%s" "$LAMP_ID" && false'
        for selection, expected in (([], ['--directory', str(folder), '--']), (['demo'], ['demo'])):
            with self.subTest(selection=selection):
                result = subprocess.run(['bash', str(root / 'lamp'), 'exec', *selection, script],
                                        cwd=folder, env={**os.environ, 'PATH': f'{root / "bin"}:{os.environ["PATH"]}'},
                                        capture_output=True, text=True, timeout=10)
                self.assertEqual(7, result.returncode, result.stderr)
                arguments = json.loads(result.stdout)
                self.assertEqual(['exec', '-T', 'app', 'python3', '/opt/lamp/control.py', 'exec', *expected, script],
                                 arguments[arguments.index('exec'):])

    def test_list_search_filters_environments_by_any_value(self):
        other = 'abcdef012346'
        (control.PROJECTS / 'alpha').mkdir()
        control.reconcile(self.settings, {self.identity: control.validate_specification({'subdomain': ['alpha', 'beta']}),
                                          other: control.validate_specification({'php': '8.3'})})
        self.assertEqual(2, len(json.loads(self.invoke('list'))))
        self.assertEqual([self.identity], [item['id'] for item in json.loads(self.invoke('list', '--search', 'ALPHA'))])
        self.assertEqual([self.identity], [item['id'] for item in json.loads(self.invoke('list', '--search', 'beta.example.test'))])
        self.assertEqual([other], [item['id'] for item in json.loads(self.invoke('list', '--search', '8.3'))])
        self.assertEqual([self.identity, other], [item['id'] for item in json.loads(self.invoke('list', '--search', 'abcdef01234'))])
        self.assertEqual([], json.loads(self.invoke('list', '--search', 'missing')))


if __name__ == '__main__':
    unittest.main()
