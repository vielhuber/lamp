import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]


class AuditTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.projects = self.root / 'projects'
        self.projects.mkdir()
        self.config = self.root / 'env.yaml'
        self.config.write_text('[]\n')
        self.setup = self.root / 'setup.yaml'
        self.setup.write_text('domain: example.test\n')
        (self.root / 'bin').mkdir()
        source = (ROOT / 'docker/scripts/audit.sh').read_text()
        self.script = source.replace('/var/www', str(self.projects)).replace('/etc/lamp-config/env.yaml', str(self.config))
        self.script = self.script.replace('/etc/lamp-config/setup.yaml', str(self.setup)).replace('/tmp/lamp-audit.log', str(self.root / 'audit.log'))
        self.script = self.script.replace('python3 /opt/lamp/control.py audit-settings', 'printf \'%s\' "$TEST_AUDIT_SETTINGS"')
        self.environment = {**os.environ, 'PATH': str(self.root / 'bin') + ':' + os.environ['PATH'],
                            'TEST_ROOT': str(self.root), 'TEST_LOGIN': 'developer', 'TEST_AUDIT_SETTINGS': '{}', 'TEST_REPOSITORIES': '', 'TEST_ORGANIZATIONS': '',
                            'TEST_ORGANIZATION_REPOSITORIES': '', 'TEST_DIRTY': '',
                            'TEST_BEHIND': '0', 'TEST_DIVERGED': '0', 'TEST_FETCH': '0'}
        self.executable('gh', '''
if [[ "$1 $2" = 'api user' ]]; then
    printf '%s\\n' "$TEST_LOGIN"
elif [[ "$1 $2" = 'org list' ]]; then
    printf '%s\\n' "$TEST_ORGANIZATIONS"
elif [[ "$3" = "$TEST_LOGIN" ]]; then
    printf '%s\\n' "$TEST_REPOSITORIES"
else
    printf '%s\\n' "$TEST_ORGANIZATION_REPOSITORIES"
fi
''')
        self.executable('sleep', 'printf \"%s\\n\" \"$*\" >> \"$TEST_ROOT/retry-delays\"')
        self.executable('npm', 'printf \'{"metadata":{"vulnerabilities":{"total":0}}}\'')
        self.executable('git', '''
project=$2
shift 2
printf '%s %s\\n' "$(basename "$project")" "$1" >> "$TEST_ROOT/git-calls"
case "$1" in
    remote) cat "$project/.origin" 2>/dev/null || exit 2 ;;
    rev-parse) exit 0 ;;
    status) printf '%s' "$TEST_DIRTY" ;;
    fetch) exit "$TEST_FETCH" ;;
    rev-list)
        if [[ "$*" = *--left-only* ]]; then printf '%s' "$TEST_DIVERGED"
        elif [[ -f "$TEST_ROOT/pulled" ]]; then printf 0
        else printf '%s' "$TEST_BEHIND"; fi ;;
    pull)
        [[ "$*" = 'pull --ff-only --no-rebase --no-autostash' ]] || exit 90
        [[ "$TEST_DIVERGED" = 0 ]] || exit 1
        touch "$TEST_ROOT/pulled" ;;
esac
''')

    def executable(self, name, body):
        path = self.root / 'bin' / name
        path.write_text('#!/bin/bash\nset -eu\n' + body + '\n')
        path.chmod(0o755)

    def project(self, name, registered=True):
        project = self.projects / name
        project.mkdir()
        (project / '.git').write_text('gitdir: fixture\n')
        if registered:
            entries = json.loads(self.config.read_text())
            entries.append({'subdomain': name, 'directory': str(project)})
            self.config.write_text(json.dumps(entries))
        return project

    def invoke(self, *arguments, **environment):
        result = subprocess.run(['bash', '-c', self.script, 'audit', *arguments], env={**self.environment, **environment},
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(0, result.returncode, result.stderr)
        return result.stdout

    def test_empty_sections_and_static_heading_are_hidden(self):
        output = self.invoke()
        self.assertNotIn('🔎', output)
        self.assertNotIn('Missing environments are included', output)
        self.assertIn('Analyzing 0 projects', output)

    def test_mapping_exclusions_worktrees_hidden_folders_and_missing_lamp(self):
        (self.project('developer') / '.origin').write_text('git@github.com:developer/developer.de.git')
        self.project('.hidden', registered=False)
        self.project('_archive', registered=False)
        (self.projects / '.plain').mkdir()
        output = self.invoke(TEST_AUDIT_SETTINGS=json.dumps({'ignore_missing': ['github.com/developer/setup', 'github.com/developer/developer']}),
                             TEST_REPOSITORIES='setup git@github.com:developer/setup.git\ndeveloper git@github.com:developer/developer.git\ndeveloper.de git@github.com:developer/developer.de.git\nforgotten git@github.com:developer/forgotten.git')
        self.assertIn('forgotten [not cloned]', output)
        self.assertIn('1 repositories missing locally.', output)
        self.assertIn('.plain [no git]', output)
        self.assertIn('1 folders without a Git repository.', output)
        self.assertIn('Analyzing 2 projects', output)
        self.assertRegex(output, r'\.hidden\s+\[lamp missing\]')
        self.assertIn('1 projects are up to date.', output)

    def test_ignored_folders_skip_every_check_but_still_count_as_cloned(self):
        (self.project('mirror', registered=False) / '.origin').write_text('git@github.com:developer/mirror.git')
        (self.projects / 'uploads').mkdir()
        self.project('checked')
        self.setup.write_text('domain: example.test\nignore_from_audit:\n    - mirror\n    - uploads\n')
        output = self.invoke(TEST_REPOSITORIES='mirror git@github.com:developer/mirror.git', TEST_DIRTY=' M file')
        self.assertNotIn('mirror', output)
        self.assertNotIn('uploads', output)
        self.assertIn('Analyzing 1 projects', output)
        self.assertRegex(output, r'checked\s+\[modified\]')
        calls = (self.root / 'git-calls').read_text()
        self.assertIn('checked status', calls)
        self.assertNotIn('mirror status', calls)

    def test_missing_clone_exceptions_match_full_origins_and_do_not_skip_existing_clones(self):
        project = self.project('renamed-config')
        (project / '.origin').write_text('git@github.com:developer/config.git')
        output = self.invoke(TEST_AUDIT_SETTINGS=json.dumps({'ignore_missing': ['github.com/developer/config']}),
                             TEST_ORGANIZATIONS='example-org',
                             TEST_REPOSITORIES='config git@github.com:developer/config.git',
                             TEST_ORGANIZATION_REPOSITORIES='config git@github.com:example-org/config.git',
                             TEST_DIRTY=' M file')
        self.assertIn('1 repositories missing locally.', output)
        self.assertRegex(output, r'renamed-config\s+\[modified\]')
        self.assertIn('renamed-config status', (self.root / 'git-calls').read_text())

    def test_default_audit_has_no_repository_name_exceptions(self):
        output = self.invoke(TEST_REPOSITORIES='setup git@github.com:developer/setup.git\ndeveloper git@github.com:developer/developer.git')
        self.assertIn('setup [not cloned]', output)
        self.assertIn('developer [not cloned]', output)
        self.assertIn('2 repositories missing locally.', output)

    def test_authenticated_account_is_used_instead_of_a_fixed_owner(self):
        (self.project('own') / '.origin').write_text('git@github.com:Another-Account/own.git')
        (self.project('foreign') / '.origin').write_text('git@github.com:developer/foreign.git')
        output = self.invoke(TEST_LOGIN='Another-Account', TEST_DIRTY=' M file',
                             TEST_REPOSITORIES='missing git@github.com:Another-Account/missing.git')
        self.assertIn('missing [not cloned]', output)
        self.assertIn('Analyzing 1 projects', output)
        self.assertRegex(output, r'own\s+\[modified\]')
        self.assertNotIn('foreign status', (self.root / 'git-calls').read_text())

    def test_failed_account_lookup_remains_visible_and_local_checks_continue(self):
        (self.project('own') / '.origin').write_text('git@github.com:developer/own.git')
        self.executable('gh', 'exit 1')
        output = self.invoke(TEST_DIRTY=' M file')
        self.assertIn('GitHub repository check failed', output)
        self.assertRegex(output, r'own\s+\[modified\]')

    def test_unreadable_setup_is_reported(self):
        self.setup.write_text('domain: [\n')
        self.assertIn('⚠️ ignore_from_audit in setup.yaml could not be read.', self.invoke())

    def test_repeated_exclusions_combine_with_configured_folders_and_security_flag(self):
        for name in ('project-one', 'project-two', 'configured'):
            project = self.project(name, registered=False)
            (project / '.origin').write_text(f'git@github.com:developer/{name}.git')
            (project / 'package.json').write_text('{}')
        (self.projects / 'uploads').mkdir()
        self.project('checked')
        self.setup.write_text('ignore_from_audit:\n    - configured\n')
        self.executable('npm', 'touch "$TEST_ROOT/security-called"; printf "{}"')
        output = self.invoke('--exclude', 'project-one', '--no-npm-vulnerabilities',
                             '--exclude', 'project-two', '--exclude', 'uploads',
                             TEST_REPOSITORIES='project-one git@github.com:developer/project-one.git', TEST_DIRTY=' M file')
        self.assertIn('Analyzing 1 projects', output)
        self.assertRegex(output, r'checked\s+\[modified\]')
        calls = (self.root / 'git-calls').read_text()
        for name in ('project-one', 'project-two', 'configured', 'uploads'):
            self.assertNotIn(name, output)
            self.assertNotIn(f'{name} status', calls)
            self.assertNotIn(f'{name} fetch', calls)
        self.assertFalse((self.root / 'security-called').exists())

    def test_invalid_audit_options_fail_before_checks(self):
        for arguments in (['--exclude'], ['--exclude', ''], ['--exclude', '--no-npm-vulnerabilities'],
                          ['--include'], ['--include', ''], ['--include', '--exclude'], ['--unknown']):
            with self.subTest(arguments=arguments):
                result = subprocess.run(['bash', '-c', self.script, 'audit', *arguments],
                                        env=self.environment, capture_output=True, text=True, timeout=10)
                self.assertEqual(2, result.returncode)
                self.assertFalse((self.root / 'git-calls').exists())

    def test_repeated_inclusions_limit_all_project_checks(self):
        for name in ('foo', 'bar', 'other'):
            (self.project(name) / 'package.json').write_text('{}')
        (self.projects / 'unrelated-files').mkdir()
        self.executable('ncu', 'printf "%s\\n" "$PWD" >> "$TEST_ROOT/npm-calls"; printf "{}"')
        output = self.invoke('--include', 'foo', '--include', 'bar', '--include', 'foo',
                             TEST_DIRTY=' M tracked', TEST_REPOSITORIES='unrelated git@github.com:developer/unrelated.git')
        self.assertIn('Analyzing 2 projects', output)
        self.assertRegex(output, r'foo\s+\[modified\]')
        self.assertRegex(output, r'bar\s+\[modified\]')
        self.assertNotIn('unrelated', output)
        calls = (self.root / 'git-calls').read_text().splitlines()
        self.assertIn('foo fetch', calls)
        self.assertIn('bar fetch', calls)
        self.assertNotIn('other status', calls)
        self.assertNotIn('other fetch', calls)
        self.assertFalse(any(call.startswith('other ') for call in calls))
        self.assertEqual([str(self.projects / name) for name in ('bar', 'foo')],
                         (self.root / 'npm-calls').read_text().splitlines())

    def test_exclusions_take_precedence_over_inclusions(self):
        for name in ('configured', 'excluded', '.selected project'):
            (self.project(name) / 'package.json').write_text('{}')
        self.setup.write_text('ignore_from_audit:\n    - configured\n')
        self.executable('npm', 'touch "$TEST_ROOT/security-called"; printf "{}"')
        self.executable('ncu', 'printf "{}"')
        output = self.invoke('--include', 'configured', '--exclude', 'excluded', '--include', 'excluded',
                             '--include', '.selected project', '--include', 'missing-excluded', '--exclude', 'missing-excluded',
                             '--no-npm-vulnerabilities', TEST_DIRTY=' M tracked',
                             TEST_REPOSITORIES='missing-excluded git@github.com:developer/missing-excluded.git')
        self.assertIn('Analyzing 1 projects', output)
        self.assertRegex(output, r'\.selected project\s+\[modified\]')
        self.assertNotIn('configured', output)
        self.assertNotIn('excluded', output)
        self.assertFalse((self.root / 'security-called').exists())
        calls = (self.root / 'git-calls').read_text().splitlines()
        for name in ('configured', 'excluded'):
            self.assertNotIn(f'{name} status', calls)
            self.assertNotIn(f'{name} fetch', calls)

    def test_inclusions_limit_missing_git_and_missing_clone_reports(self):
        self.project('other')
        (self.projects / 'plain').mkdir()
        (self.projects / 'unrelated-files').mkdir()
        output = self.invoke('--include', 'plain', '--include', 'missing',
                             TEST_REPOSITORIES='missing git@github.com:developer/missing.git\nunrelated git@github.com:developer/unrelated.git')
        self.assertIn('plain [no git]', output)
        self.assertIn('missing [not cloned]', output)
        self.assertNotIn('unrelated', output)
        self.assertIn('Analyzing 0 projects', output)

    def test_clean_behind_repository_is_pulled_before_dependency_checks(self):
        project = self.project('clean')
        (project / 'package.json').write_text('{}')
        self.executable('ncu', 'if [[ -f "$TEST_ROOT/pulled" ]]; then touch "$TEST_ROOT/pulled-before-npm"; fi; printf "{}"')
        output = self.invoke(TEST_BEHIND='1')
        self.assertTrue((self.root / 'pulled').exists())
        self.assertTrue((self.root / 'pulled-before-npm').exists())
        self.assertNotIn('behind/ahead', output)
        self.assertIn('1 projects are up to date.', output)

    def test_foreign_repositories_are_excluded_before_fetch_and_project_checks(self):
        for name, remote in [('phpmyadmin', 'https://github.com/phpmyadmin/phpmyadmin.git'),
                             ('foreign-ssh', 'git@github.com:another-owner/project.git'),
                             ('foreign-uri', 'ssh://git@github.com/another-owner/project.git')]:
            project = self.project(name, registered=False)
            (project / '.origin').write_text(remote)
        output = self.invoke(TEST_BEHIND='1')
        self.assertIn('Analyzing 0 projects', output)
        self.assertNotIn('lamp missing', output)
        self.assertNotIn('no git', output)
        calls = (self.root / 'git-calls').read_text()
        self.assertNotIn('fetch', calls)
        self.assertNotIn('status', calls)
        self.assertFalse((self.root / 'pulled').exists())

    def test_own_public_private_and_unknown_origins_remain_in_audit(self):
        for name, remote in [('private', 'git@github.com:developer/private.git'),
                             ('public', 'https://github.com/developer/public.git'),
                             ('ssh-uri', 'ssh://git@github.com/Developer/project.git'),
                             ('self-hosted', 'git@example.test:private/project.git')]:
            project = self.project(name, registered=False)
            (project / '.origin').write_text(remote)
        self.project('no-origin', registered=False)
        output = self.invoke()
        self.assertIn('Analyzing 5 projects', output)
        self.assertEqual(5, output.count('[lamp missing]'))

    def test_organization_repositories_are_listed_and_checked(self):
        project = self.project('local-project', registered=False)
        (project / '.origin').write_text('git@github.com:Example-Org/project.git')
        output = self.invoke(TEST_ORGANIZATIONS='example-org',
                             TEST_ORGANIZATION_REPOSITORIES='project git@github.com:example-org/project.git\nmissing git@github.com:example-org/missing.git')
        self.assertIn('missing [not cloned]', output)
        self.assertIn('1 repositories missing locally.', output)
        self.assertIn('Analyzing 1 projects', output)
        self.assertRegex(output, r'local-project\s+\[lamp missing\]')
        self.assertIn('local-project fetch', (self.root / 'git-calls').read_text())

    def test_renamed_repositories_are_matched_by_origin_across_github_url_formats(self):
        repositories = []
        for index, remote in enumerate(['git@github.com:example-org/project-0.git',
                                        'https://github.com/Example-Org/project-1',
                                        'ssh://git@github.com/example-org/project-2.git',
                                        'https://github.com/example-org/project-3.git/']):
            project = self.project(f'local-folder-{index}')
            (project / '.origin').write_text(remote)
            repositories.append(f'project-{index} git@github.com:example-org/project-{index}.git')
        output = self.invoke(TEST_ORGANIZATIONS='example-org',
                             TEST_ORGANIZATION_REPOSITORIES='\n'.join(repositories))
        self.assertNotIn('not cloned', output)
        self.assertIn('4 projects are up to date.', output)

    def test_matching_folder_names_do_not_hide_missing_origins_or_different_owners(self):
        project = self.project('project')
        (project / '.origin').write_text('git@github.com:another-owner/project.git')
        self.project('without-origin')
        output = self.invoke(TEST_REPOSITORIES='project git@github.com:developer/project.git\nwithout-origin git@github.com:developer/without-origin.git')
        self.assertIn('project [not cloned]', output)
        self.assertIn('without-origin [not cloned]', output)
        self.assertIn('2 repositories missing locally.', output)

    def test_missing_repository_check_excludes_archived_personal_and_organization_repositories(self):
        self.executable('gh', '''
if [[ "$1 $2" = 'api user' ]]; then
    printf '%s\\n' "$TEST_LOGIN"
elif [[ "$1 $2" = 'org list' ]]; then
    printf 'example-org\\n'
else
    printf '%s-active url\\n' "$3"
    if [[ " $* " != *' --no-archived '* ]]; then printf '%s-archived url\\n' "$3"; fi
fi
''')
        output = self.invoke()
        self.assertIn('developer-active [not cloned]', output)
        self.assertIn('example-org-active [not cloned]', output)
        self.assertNotIn('archived', output)
        self.assertIn('2 repositories missing locally.', output)

    def test_failed_organization_repository_lookup_remains_visible(self):
        self.executable('gh', '''
if [[ "$1 $2" = 'api user' ]]; then
    printf '%s\\n' "$TEST_LOGIN"
elif [[ "$1 $2" = 'org list' ]]; then printf 'example-org\\n';
elif [[ "$3" = example-org ]]; then exit 1;
fi
''')
        self.assertIn('GitHub repository check failed', self.invoke())

    def test_dynamic_environment_directory_is_not_a_missing_repository(self):
        self.project('project')
        (self.projects / '_environments' / 'dynamic-project').mkdir(parents=True)
        output = self.invoke()
        self.assertNotIn('_environments', output)
        self.assertNotIn('Folders without a Git repository', output)
        self.assertIn('Analyzing 1 projects...', output)
        self.assertIn('1 projects are up to date.', output)

    def test_dirty_and_failed_fetch_repositories_are_never_pulled(self):
        self.project('project')
        for changes in (' M tracked', 'M  staged', '?? untracked'):
            with self.subTest(changes=changes):
                output = self.invoke(TEST_BEHIND='1', TEST_DIRTY=changes)
                self.assertIn('modified, behind/ahead', output)
                self.assertFalse((self.root / 'pulled').exists())
        for status, warning in [('1', 'fetch failed'), ('124', 'fetch timeout')]:
            output = self.invoke(TEST_BEHIND='1', TEST_FETCH=status)
            self.assertIn(warning, output)
            self.assertFalse((self.root / 'pulled').exists())

    def test_fetch_recovers_on_retry_before_pulling(self):
        self.project('project')
        self.executable('git', (self.root / 'bin/git').read_text().split('set -eu\n', 1)[1].replace(
            'fetch) exit "$TEST_FETCH" ;;', '''
fetch)
        printf x >> "$TEST_ROOT/fetch-attempts"
        if [[ "$(cat "$TEST_ROOT/fetch-attempts")" != xx ]]; then
            printf "fatal: Could not resolve host: github.com\\n" >&2
            exit 128
        fi ;;'''))
        output = self.invoke(TEST_BEHIND='1')
        self.assertIn('1 projects are up to date.', output)
        self.assertNotIn('fetch failed', output)
        self.assertTrue((self.root / 'pulled').exists())
        self.assertEqual('xx', (self.root / 'fetch-attempts').read_text())
        log = (self.root / 'audit.log').read_text()
        self.assertIn('Could not resolve host', log)
        self.assertIn('git-fetch ./project attempt=1 exit=128', log)
        self.assertIn('git-fetch ./project attempt=2 exit=0', log)
        self.assertEqual(['5'], (self.root / 'retry-delays').read_text().splitlines())

    def test_persistent_fetch_failures_are_bounded_and_never_pulled(self):
        self.project('project')
        output = self.invoke(TEST_BEHIND='1', TEST_FETCH='128')
        self.assertIn('fetch failed', output)
        self.assertFalse((self.root / 'pulled').exists())
        calls = (self.root / 'git-calls').read_text().splitlines()
        self.assertEqual(5, calls.count('project fetch'))
        self.assertEqual(['5'] * 4, (self.root / 'retry-delays').read_text().splitlines())

    def test_diverged_repository_stays_flagged_without_merging(self):
        self.project('project')
        output = self.invoke(TEST_BEHIND='1', TEST_DIVERGED='1')
        self.assertIn('behind/ahead, pull failed', output)
        self.assertFalse((self.root / 'pulled').exists())

    def test_configuration_and_github_failures_remain_visible(self):
        self.project('project')
        self.config.write_text('{}')
        self.executable('gh', 'exit 1')
        output = self.invoke()
        self.assertIn('GitHub repository check failed', output)
        self.assertIn('LAMP environment configuration could not be read', output)
        self.assertIn('lamp check failed', output)
        self.assertIn('0 projects are up to date.', output)

    def test_dependency_checks_and_wordpress_runtime_files(self):
        project = self.project('project')
        theme = project / 'wp-content/themes/project'
        theme.mkdir(parents=True)
        for name, value in [('package.json', '{"devDependencies":{"dependency":"^1.1.0"}}'), ('composer.json', '{}'), ('.phprc', '8.4'), ('.nvmrc', '20')]:
            (theme / name).write_text(value)
        ignored = project / 'node_modules/dependency'
        ignored.mkdir(parents=True)
        (ignored / 'package.json').write_text('{}')
        self.executable('ncu', '''printf '%s\\n' "$PWD" >> "$TEST_ROOT/npm-calls"
printf '{"dependency":"^2.0.0"}'
''')
        self.executable('composer', 'exit 99')
        self.executable('php8.5', 'exit 1')
        output = self.invoke()
        self.assertIn('npm, composer check failed, php, nvm', output)
        self.assertEqual([str(theme)], (self.root / 'npm-calls').read_text().splitlines())

    def test_configured_repository_skips_only_npm_version_checks(self):
        project = self.project('legacy-lessons', registered=False)
        (project / '.origin').write_text('https://github.com/developer/old-lessons.git')
        lesson = project / '04 - cli/my-project'
        lesson.mkdir(parents=True)
        (lesson / 'package.json').write_text('{"dependencies":{"vue":"^2.0.0"}}')
        (lesson / 'composer.json').write_text('{}')
        self.executable('ncu', 'touch "$TEST_ROOT/ncu-called"; printf \'{"vue":"^3.0.0"}\'')
        self.executable('composer', 'exit 1')
        self.executable('php8.5', 'exit 1')
        self.executable('npm', 'touch "$TEST_ROOT/security-called"; printf \'{"metadata":{"vulnerabilities":{"total":0}}}\'')
        output = self.invoke(TEST_DIRTY=' M tracked', TEST_BEHIND='1',
                             TEST_AUDIT_SETTINGS=json.dumps({'skip_npm_versions': ['github.com/Developer/old-lessons']}))
        self.assertIn('[lamp missing, composer check failed, modified, behind/ahead]', output)
        self.assertFalse((self.root / 'ncu-called').exists())
        self.assertTrue((self.root / 'security-called').exists())

    def test_uninstalled_dev_dependencies_are_checked_without_upgrading(self):
        project = self.project('boilerplate')
        manifest = '{"devDependencies":{"critical":"^8.0.0"}}'
        (project / 'package.json').write_text(manifest)
        self.executable('ncu', '''
[[ "$*" = *--no-upgrade* && "$*" = *'--install never'* && "$*" = *'--timeout 10000'* ]] || exit 2
printf '{"critical":"^9.0.0"}'
''')
        output = self.invoke()
        self.assertRegex(output, r'boilerplate\s+\[npm\]')
        self.assertEqual(manifest, (project / 'package.json').read_text())
        self.assertFalse((project / 'node_modules').exists())

    def test_minor_and_patch_updates_do_not_trigger_npm_warning(self):
        project = self.project('project')
        (project / 'package.json').write_text('{"dependencies":{"minor":"^2.0.0","patch":"~1.0.0"}}')
        self.executable('ncu', 'printf \'{"minor":"^2.1.0","patch":"~1.0.1"}\'')
        self.assertIn('1 projects are up to date.', self.invoke())

    def test_wordpress_security_findings_are_reported_without_major_updates(self):
        project = self.project('project')
        theme = project / 'wp-content/themes/project'
        theme.mkdir(parents=True)
        (theme / 'package.json').write_text('{}')
        self.executable('ncu', "printf '{}'")
        self.executable('npm', '''
[[ "$1" = audit ]] || exit 1
printf '%s\\n' "$PWD" > "$TEST_ROOT/security-directory"
printf '{"metadata":{"vulnerabilities":{"total":8}}}'
exit 1
''')
        output = self.invoke()
        self.assertIn('[npm vulnerabilities (8)]', output)
        self.assertIn('0 projects are up to date.', output)
        self.assertEqual(str(theme), (self.root / 'security-directory').read_text().strip())

    def test_npm_update_preview_resolves_findings_without_modifying_project(self):
        project = self.project('project')
        manifest = '{"dependencies":{"example":"^1.0.0","local":"file:vendor/local"}}'
        lock = '{"lockfileVersion":3}'
        (project / 'package.json').write_text(manifest)
        (project / 'package-lock.json').write_text(lock)
        (project / '.npmrc').write_text('fund=false\n')
        local = project / 'vendor/local'
        local.mkdir(parents=True)
        (local / 'package.json').write_text('{"name":"local","version":"1.0.0"}')
        self.executable('ncu', "printf '{}'")
        self.executable('npm', '''
if [[ "$PWD" = "$TEST_ROOT/projects/project" ]]; then
    [[ "$1" = audit ]] || exit 90
    printf '{"metadata":{"vulnerabilities":{"total":2}},"vulnerabilities":{"example":{"via":[{"source":1}]},"parent":{"via":["example"]}}}'
    exit 1
fi
if [[ "$1" = update ]]; then
    [[ "$*" = *--package-lock-only* && "$*" = *--ignore-scripts* && "${!#}" = example ]] || exit 91
    [[ -f .npmrc && -f vendor/local/package.json ]] || exit 92
    printf '%s' "$PWD" > "$TEST_ROOT/preview-directory"
    printf '{"updated":true}' > package-lock.json
else
    [[ "$1" = audit && "$(cat package-lock.json)" = '{"updated":true}' ]] || exit 93
    printf '{"metadata":{"vulnerabilities":{"total":0}}}'
fi
''')
        output = self.invoke()
        self.assertIn('1 projects are up to date.', output)
        self.assertNotIn('npm vulnerabilities', output)
        self.assertEqual(manifest, (project / 'package.json').read_text())
        self.assertEqual(lock, (project / 'package-lock.json').read_text())
        self.assertEqual('fund=false\n', (project / '.npmrc').read_text())
        self.assertFalse((project / 'node_modules').exists())
        self.assertFalse(Path((self.root / 'preview-directory').read_text()).exists())
        self.executable('ncu', "printf '{\"example\":\"^2.0.0\"}'")
        output = self.invoke()
        self.assertIn('[npm]', output)
        self.assertNotIn('npm vulnerabilities', output)

    def test_npm_preview_falls_back_to_full_update_and_reports_remaining_findings(self):
        project = self.project('project')
        (project / 'package.json').write_text('{"dependencies":{"example":"^1.0.0"}}')
        self.executable('ncu', "printf '{}'")
        self.executable('npm', '''
if [[ "$PWD" = "$TEST_ROOT/projects/project" ]]; then
    printf '{"metadata":{"vulnerabilities":{"total":8}},"vulnerabilities":{"example":{"via":[{"source":1}]}}}'
    exit 1
fi
if [[ "$1" = update ]]; then
    [[ "${!#}" != example ]] || exit 1
    printf '{}' > package-lock.json
else
    printf '{"metadata":{"vulnerabilities":{"total":2}}}'
    exit 1
fi
''')
        output = self.invoke()
        self.assertIn('[npm vulnerabilities (2)]', output)
        self.assertFalse((project / 'package-lock.json').exists())

    def test_unsuccessful_or_manifest_changing_npm_previews_keep_original_warning(self):
        project = self.project('project')
        (project / 'package.json').write_text('{}')
        self.executable('ncu', "printf '{}'")
        self.executable('npm', '''
if [[ "$PWD" = "$TEST_ROOT/projects/project" ]]; then
    printf '{"metadata":{"vulnerabilities":{"total":8}}}'
    exit 1
fi
if [[ "$1" = update ]]; then
    [[ "$PREVIEW" != failed ]] || exit 1
    printf '{}' > package-lock.json
    if [[ "$PREVIEW" = changed ]]; then printf '{"changed":true}' > package.json; fi
else
    if [[ "$PREVIEW" = invalid ]]; then printf '{"error":{"code":"ENOLOCK"}}'; exit 1; fi
    printf '{"metadata":{"vulnerabilities":{"total":0}}}'
fi
''')
        for result in ('failed', 'changed', 'invalid'):
            with self.subTest(result=result):
                self.assertIn('[npm vulnerabilities (8)]', self.invoke(PREVIEW=result))
        self.assertEqual('{}', (project / 'package.json').read_text())
        self.assertFalse((project / 'package-lock.json').exists())

    def test_failed_security_audit_is_not_reported_as_clean(self):
        (self.project('project') / 'package.json').write_text('{}')
        self.executable('ncu', "printf '{}'")
        self.executable('npm', 'printf \'{"error":{"code":"ENOLOCK"}}\'; exit 1')
        output = self.invoke()
        self.assertIn('[npm audit failed (ENOLOCK)]', output)
        self.assertIn('0 projects are up to date.', output)

    def test_nested_dependency_findings_identify_their_manifests(self):
        project = self.project('project')
        for folder, manifest in [('editor', 'package.json'), ('bot', 'package.json'), ('legacy', 'composer.json')]:
            directory = project / folder
            directory.mkdir()
            (directory / manifest).write_text('{}')
        self.executable('npm', '''
if [[ "$PWD" = */bot ]]; then printf '{"error":{"code":"EALLOWREMOTE"}}';
else printf '{"metadata":{"vulnerabilities":{"total":68}}}'; fi
exit 1
''')
        self.executable('ncu', 'if [[ "$PWD" = */editor ]]; then exit 1; fi; printf "{}"')
        self.executable('composer', 'exit 99')
        self.executable('php8.5', 'exit 1')
        output = self.invoke()
        self.assertIn('editor/package.json: npm vulnerabilities (68)', output)
        self.assertIn('editor/package.json: npm check failed', output)
        self.assertIn('bot/package.json: npm audit failed (EALLOWREMOTE)', output)
        self.assertIn('legacy/composer.json: composer check failed', output)

    def test_composer_separates_major_updates_from_failed_checks(self):
        for name in ('major', 'failed', 'invalid', 'current', 'empty'):
            (self.project(name) / 'composer.json').write_text('{}')
        self.executable('composer', ':')
        self.executable('php8.5', '''
shift
[[ "$*" = 'outdated -D --major-only --format=json --no-interaction' ]] || exit 90
case "$PWD" in
    */major) printf '{"installed":[{"name":"vendor/package","version":"1.0.0","latest":"2.0.0"}]}' ;;
    */failed) printf '{"installed":[{"name":"vendor/package"}]}'; exit 1 ;;
    */invalid) printf '{"installed":"unknown"}' ;;
    */current) printf '{"installed":[]}' ;;
    */empty) printf '[]' ;;
esac
''')
        output = self.invoke()
        self.assertRegex(output, r'major\s+\[composer major updates\]')
        self.assertRegex(output, r'failed\s+\[composer check failed\]')
        self.assertRegex(output, r'invalid\s+\[composer check failed\]')
        self.assertEqual(1, output.count('composer.json: composer major updates'))
        self.assertEqual(2, output.count('composer.json: composer check failed'))
        self.assertIn('2 projects are up to date.', output)

    def test_composer_update_preview_resolves_only_majors_allowed_by_manifest(self):
        project = self.project('project')
        manifest = '{"require":{"vendor/example":">=1.0"}}'
        (project / 'composer.json').write_text(manifest)
        (project / 'composer.lock').write_text('{}')
        self.executable('composer', ':')
        self.executable('php8.5', '''
shift
if [[ "$PWD" = "$TEST_ROOT/projects/project" ]]; then
    [[ "$1" = outdated ]] || exit 90
    printf '{"installed":[{"name":"vendor/example","version":"1.0.0","latest":"2.0.0"}]}'
elif [[ "$1" = update ]]; then
    [[ "$*" = *--no-install* && "$*" = *--no-scripts* && "$*" = *--no-plugins* ]] || exit 91
    [[ "$PREVIEW" != failed ]] || exit 1
    printf '%s' "$PWD" > "$TEST_ROOT/composer-preview"
    printf '{"updated":true}' > composer.lock
    if [[ "$PREVIEW" = changed ]]; then printf '{}' > composer.json; fi
else
    [[ "$1" = outdated && "$*" = *--locked* && "$(cat composer.lock)" = '{"updated":true}' ]] || exit 92
    if [[ "$PREVIEW" = remaining ]]; then
        printf '{"locked":[{"name":"vendor/example","version":"1.1.0","latest":"2.0.0"}]}'
    else
        printf '{"locked":[]}'
    fi
fi
''')
        self.assertIn('1 projects are up to date.', self.invoke(PREVIEW='resolved'))
        for result in ('failed', 'changed', 'remaining'):
            with self.subTest(result=result):
                self.assertIn('[composer major updates]', self.invoke(PREVIEW=result))
        self.assertEqual(manifest, (project / 'composer.json').read_text())
        self.assertEqual('{}', (project / 'composer.lock').read_text())
        self.assertFalse(Path((self.root / 'composer-preview').read_text()).exists())
        self.assertFalse((project / 'vendor').exists())

    def test_no_npm_vulnerabilities_skips_security_for_all_manifests_but_checks_versions(self):
        project = self.project('project')
        theme = project / 'wp-content/themes/project'
        theme.mkdir(parents=True)
        for directory in (project, theme):
            (directory / 'package.json').write_text('{"dependencies":{"example":"^1.0.0"}}')
        self.executable('npm', 'touch "$TEST_ROOT/security-called"; printf \'{"metadata":{"vulnerabilities":{"total":8}}}\'; exit 1')
        self.executable('ncu', 'printf x >> "$TEST_ROOT/ncu-calls"; printf \'{"example":"^2.0.0"}\'')
        output = self.invoke('--no-npm-vulnerabilities')
        self.assertFalse((self.root / 'security-called').exists())
        self.assertEqual('xx', (self.root / 'ncu-calls').read_text())
        self.assertIn('[npm]', output)
        self.assertNotIn('npm vulnerabilities', output)
        self.assertNotIn('npm audit failed', output)
        self.assertIn('project fetch', (self.root / 'git-calls').read_text())

    def test_security_audit_without_lockfile_uses_supported_resolution(self):
        project = self.project('project')
        (project / 'package.json').write_text('{}')
        self.executable('ncu', "printf '{}'")
        self.executable('npm', '''
printf '%s\\n' "$@" > "$TEST_ROOT/security-arguments"
printf '{"metadata":{"vulnerabilities":{"total":0}}}'
''')
        self.assertIn('1 projects are up to date.', self.invoke())
        self.assertIn('--no-package-lock', (self.root / 'security-arguments').read_text().splitlines())
        self.assertFalse((project / 'package-lock.json').exists())

    def test_security_audit_preserves_existing_lockfiles(self):
        project = self.project('project')
        (project / 'package.json').write_text('{}')
        self.executable('ncu', "printf '{}'")
        self.executable('npm', '''
printf '%s\\n' "$@" > "$TEST_ROOT/security-arguments"
printf '{"metadata":{"vulnerabilities":{"total":0}}}'
''')
        for name in ['package-lock.json', 'npm-shrinkwrap.json']:
            with self.subTest(lockfile=name):
                lockfile = project / name
                lockfile.write_text('{}')
                self.assertIn('1 projects are up to date.', self.invoke())
                self.assertNotIn('--no-package-lock', (self.root / 'security-arguments').read_text().splitlines())
                self.assertEqual('{}', lockfile.read_text())
                lockfile.unlink()

    def test_failed_npm_check_is_not_reported_as_up_to_date(self):
        project = self.project('project')
        (project / 'package.json').write_text('{}')
        self.executable('ncu', 'printf x >> "$TEST_ROOT/ncu-attempts"; exit 1')
        output = self.invoke()
        self.assertIn('[npm check failed]', output)
        self.assertIn('0 projects are up to date.', output)
        self.assertEqual('xxxxx', (self.root / 'ncu-attempts').read_text())
        self.assertEqual(5, sum('attempt=' in line and 'git-fetch' not in line for line in (self.root / 'audit.log').read_text().splitlines()))

    def test_stalled_npm_check_is_retried(self):
        project = self.project('project')
        (project / 'package.json').write_text('{}')
        self.executable('ncu', '''
printf x >> "$TEST_ROOT/ncu-attempts"
[[ "$(cat "$TEST_ROOT/ncu-attempts")" = xx ]] || exit 1
printf '{}'
''')
        self.assertIn('1 projects are up to date.', self.invoke())

    def test_host_dispatches_audit_inside_container_without_builds(self):
        (self.root / 'lamp').write_text((ROOT / 'lamp').read_text())
        (self.root / '.config').mkdir()
        (self.root / '.config/setup.yaml').write_text('domain: example.test\n')
        (self.root / 'docker').mkdir()
        (self.root / 'docker/docker-compose.override.yml').write_text('services: {}\n')
        self.executable('docker', 'printf "%s\\n" "$*" >> "$TEST_ROOT/docker-calls"\nif [[ "$1" = image ]]; then exit 1; fi')
        for arguments in ([], ['--no-npm-vulnerabilities'],
                          ['--no-npm-vulnerabilities', '--exclude', 'project-one', '--exclude', 'project-two'],
                          ['--exclude', 'project-one', '--no-npm-vulnerabilities'],
                          ['--include', 'foo', '--include', 'bar'],
                          ['--include', 'foo', '--exclude', 'bar', '--no-npm-vulnerabilities']):
            with self.subTest(arguments=arguments):
                (self.root / 'docker-calls').write_text('')
                result = subprocess.run(['bash', str(self.root / 'lamp'), 'audit', *arguments], env=self.environment,
                                        capture_output=True, text=True, timeout=10)
                self.assertEqual(0, result.returncode, result.stderr)
                calls = (self.root / 'docker-calls').read_text().splitlines()
                self.assertEqual(4, len(calls))
                self.assertEqual(['info', 'image inspect ghcr.io/vielhuber/lamp:latest', 'info'], calls[:3])
                self.assertTrue(calls[3].endswith('exec -T app bash /opt/lamp/audit.sh' + (' ' + ' '.join(arguments) if arguments else '')))
                self.assertNotIn('build', calls[3])
        for arguments in (['--include'], ['--include', ''], ['--include', '--exclude']):
            with self.subTest(invalid_arguments=arguments):
                (self.root / 'docker-calls').write_text('')
                result = subprocess.run(['bash', str(self.root / 'lamp'), 'audit', *arguments], env=self.environment,
                                        capture_output=True, text=True, timeout=10)
                self.assertEqual(2, result.returncode, result.stderr)
                self.assertNotIn('exec', (self.root / 'docker-calls').read_text())


if __name__ == '__main__':
    unittest.main()
