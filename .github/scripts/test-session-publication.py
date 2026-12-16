"""Exercise the actual dispatch request and run binding without contacting GitHub or a builder."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
NU = shutil.which('nu')


FAKE_GH = '''#!/usr/bin/env python3
import json,os,sys
from pathlib import Path
root=Path(os.environ['FIXTURE']);args=sys.argv[1:]
with (root/'commands').open('a') as output:output.write(json.dumps(args)+'\\n')
if args[:1]==['auth']:sys.exit(int(os.environ.get('AUTH_EXIT','0')))
if args[:1]==['api'] and '--input' in args:
 (root/'dispatch-args').write_text(json.dumps(args));(root/'dispatch-body').write_text(sys.stdin.read())
 if os.environ.get('DISPATCH_FAILS'):sys.exit(1)
 sys.stdout.write(os.environ.get('DISPATCH_RESPONSE',''))
elif args[:2]==['api','repos/fixture/builders']:print('main')
elif args[:2]==['run','list']:print(os.environ.get('RUN_LIST','[]'))
elif args[:2]==['run','view']:
 session=json.loads((root/'dispatch-body').read_text())['inputs']['session_id'] if (root/'dispatch-body').exists() else 'bnone00'
 print(json.dumps({'databaseId':int(args[2]),'status':'completed','conclusion':'failure',
  'displayTitle':os.environ.get('VIEW_TITLE','nix-remote [%s]'%session)}))
else:sys.exit('unexpected fake gh call: '+str(args))
'''
CAPTURE_BASH = '#!/bin/sh\nprintf "%s\\0" "$@" > "$FIXTURE/reaper-args"\nexit 0\n'


def fixture(root, config_text, **variables):
    commands = root/'bin'
    commands.mkdir()
    (commands/'gh').write_text(FAKE_GH)
    (commands/'bash').write_text(CAPTURE_BASH)
    for name in ['ssh', 'tailscale']:
        (commands/name).write_text('#!/bin/sh\nexit "${%s_EXIT:-0}"\n' % name.upper())
    for command in commands.iterdir():
        command.chmod(0o755)
    system = root/'system.toml'
    system.write_text(config_text)
    return {**os.environ, 'PATH': str(commands)+os.pathsep+os.environ['PATH'], 'HOME': str(root),
            'XDG_CONFIG_HOME': str(root/'config'), 'XDG_STATE_HOME': str(root/'state'),
            'NIX_REMOTE_SYSTEM_CONFIG': str(system), 'FIXTURE': str(root), **variables}


def nu(env, script, timeout=30):
    return subprocess.run([NU, '--no-config-file', '-c', 'source '+json.dumps(str(ROOT/'src/nix-remote.nu'))+'; '+script],
                          env=env, capture_output=True, text=True, timeout=timeout)


START = ('let s = resolve-settings null null null null; '
         'start-session "gha" $s {x86: 0, arm: 0, darwin: 1} "private-target" '
         '{startup: 1200, idle: 900, linger: 0} 0')


@unittest.skipUnless(NU, 'Nushell required')
class SessionPublication(unittest.TestCase):
    def test_userspace_opt_in_is_boolean_and_only_forwarded_when_enabled(self):
        for configured, forwarded in [('', False), ('false', False), ('true', True),
                                       ('"true"', None), ('1', None)]:
            with self.subTest(configured=configured), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                env = fixture(root, 'repo = "fixture/builders"\nwait_for_log = true\n'
                              + (f'experimental_darwin_userspace = {configured}\n' if configured else ''),
                              DISPATCH_FAILS='1')
                result = nu(env, START)
                self.assertNotEqual(result.returncode, 0)
                if forwarded is None:
                    self.assertFalse((root/'dispatch-body').exists())
                    self.assertIn('must be a boolean', result.stderr)
                else:
                    inputs = json.loads((root/'dispatch-body').read_text())['inputs']
                    self.assertEqual(inputs.get('experimental_darwin_userspace') == 'true', forwarded)

    def test_completion_budget_defaults_and_invalid_values(self):
        for value,expected in [('',600),('3600',3600),('"3600"',None),('0',None),('7201',None)]:
            with self.subTest(value=value),tempfile.TemporaryDirectory() as temporary:
                root=Path(temporary);config=root/'system.toml'
                config.write_text('repo = "fixture/builders"\n'+(f'completion_timeout = {value}\n' if value else ''))
                env={**os.environ,'HOME':temporary,'XDG_CONFIG_HOME':str(root/'config'),
                     'NIX_REMOTE_SYSTEM_CONFIG':str(config)}
                script=('source '+json.dumps(str(ROOT/'src/nix-remote.nu'))+'; '
                        'resolve-settings null null null null | get completion_timeout | to json')
                result=subprocess.run([NU,'--no-config-file','-c',script],env=env,capture_output=True,text=True)
                if expected is None:self.assertNotEqual(result.returncode,0)
                else:self.assertEqual(json.loads(result.stdout),expected,result.stderr)

    def test_session_override_default_compatibility_and_invalid_mode(self):
        for system, user, selected in [('', '', None), ('built', '', 'built'),
                                      ('all', 'built', 'built'), ('all', '', 'all'),
                                      ('invalid', '', 'rejected')]:
            with self.subTest(system=system, user=user), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                (root/'config/nix-remote').mkdir(parents=True)
                (root/'config/nix-remote/config.toml').write_text(f'push_paths = "{user}"\n' if user else '')
                env = fixture(root, 'repo = "fixture/builders"\nwait_for_log = true\n' +
                              (f'push_paths = "{system}"\nworkflow_ref = "reviewed-provider-v1"\n' if system else ''),
                              DISPATCH_FAILS='1')
                result = nu(env, START)
                self.assertNotEqual(result.returncode, 0)
                if selected == 'rejected':
                    self.assertFalse((root/'dispatch-body').exists())
                    self.assertIn("push_paths must be 'built' or 'all'", result.stderr)
                    continue
                request = json.loads((root/'dispatch-body').read_text())
                arguments = json.loads((root/'dispatch-args').read_text())
                self.assertIn('repos/fixture/builders/actions/workflows/nix-builder.yml/dispatches', arguments)
                self.assertIn('X-GitHub-Api-Version: 2026-03-10', arguments)
                self.assertEqual(request['inputs']['target'], '')
                self.assertNotIn('private-target', json.dumps(request))
                self.assertEqual(request['ref'], 'reviewed-provider-v1' if system else 'main')
                self.assertEqual(request['inputs'].get('push_paths'), selected)
                self.assertEqual(set(map(type, request['inputs'].values())), {str})

    def test_dispatch_response_run_id_binds_failure_report_and_reaper(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            env = fixture(root, 'repo = "fixture/builders"\nwait_for_log = true\n',
                          DISPATCH_RESPONSE='{"workflow_run_id": 321, "run_url": "u", "html_url": "h"}')
            result = nu(env, START)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(result.stdout.count('  Dispatched run: 321\n'), 1, result.stdout)
            self.assertIn('View logs: https://github.com/fixture/builders/actions/runs/321', result.stderr)
            reaper = (root/'reaper-args').read_text().split('\0')[:-1]
            self.assertEqual(reaper[-1], '321')
            self.assertEqual(reaper[-7], 'fixture/builders')
            commands = [json.loads(line) for line in (root/'commands').read_text().splitlines()]
            self.assertFalse([c for c in commands if c[:2] in (['run', 'cancel'], ['run', 'delete'])])
            # Nothing but the dispatched run ID is looked up for state decisions.
            views = [c for c in commands if c[:2] == ['run', 'view']]
            self.assertTrue(views and all(c[2] == '321' for c in views), views)

    def test_a_run_id_with_another_sessions_title_is_not_selected(self):
        for title, expected in [('nix-remote [bnone00]', 321), ('nix-remote [bother1]', None)]:
            with self.subTest(title=title), tempfile.TemporaryDirectory() as temporary:
                env = fixture(Path(temporary), 'repo = "fixture/builders"\n', VIEW_TITLE=title)
                result = nu(env, 'session-run "fixture/builders" "bnone00" 321 | to json')
                self.assertEqual((json.loads(result.stdout) or {}).get('databaseId'), expected, result.stderr)

    def test_a_session_token_never_selects_a_run(self):
        # Exactly one listed run carries the token. It is still not this
        # launch's run: only an ID the dispatch returned can name one.
        listing = [{'databaseId': 5, 'status': 'completed', 'conclusion': 'failure',
                    'displayTitle': 'nix-remote [bsame01]'}]
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            env = fixture(root, 'repo = "fixture/builders"\n', RUN_LIST=json.dumps(listing))
            result = nu(env, 'session-run "fixture/builders" "bsame01" null | to json')
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse((root/'commands').exists())

    def test_dispatch_without_a_run_id_fails_closed_and_acts_on_no_run(self):
        listing = json.dumps([{'databaseId': 5, 'status': 'completed', 'conclusion': 'failure',
                               'displayTitle': 'nix-remote [bnone00]'}])
        for response, variables in [('', {}), ('{}', {}), ('not json', {}), ('{"workflow_run_id": "99"}', {}),
                                    ('{"workflow_run_id": 0}', {}), ('', {'DISPATCH_FAILS': '1'})]:
            with self.subTest(response=response, variables=variables), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                env = fixture(root, 'repo = "fixture/builders"\nwait_for_log = true\n',
                              DISPATCH_RESPONSE=response, RUN_LIST=listing, **variables)
                result = nu(env, START)
                self.assertEqual(result.returncode, 70, result.stderr)
                self.assertIn('Dispatch outcome unknown: a workflow may have been dispatched; no run was acted on.',
                              result.stderr.splitlines())
                self.assertNotIn('Dispatched run', result.stdout)
                self.assertNotIn('View logs', result.stderr)
                # No reaper starts and no run is listed, viewed, cancelled or deleted.
                self.assertFalse((root/'reaper-args').exists())
                commands = [json.loads(line) for line in (root/'commands').read_text().splitlines()]
                self.assertFalse([c for c in commands if c[:1] == ['run']], commands)
                self.assertFalse([c for c in commands if 'DELETE' in c], commands)

    def test_dispatch_response_must_carry_a_positive_integer_run_id(self):
        settings = '{repo: "fixture/builders", workflow_ref: "ref"}'
        for response, ok, run_id in [('{"workflow_run_id": 99}', True, 99), ('', True, None),
                                     ('{"workflow_run_id": "99"}', True, None), ('{"workflow_run_id": 0}', True, None),
                                     ('{"workflow_run_id": -5}', True, None), ('not json', True, None),
                                     ('{"workflow_run_id": 99.5}', True, None)]:
            with self.subTest(response=response), tempfile.TemporaryDirectory() as temporary:
                env = fixture(Path(temporary), '', DISPATCH_RESPONSE=response)
                result = nu(env, f'dispatch-workflow {settings} {{session_id: "bone001"}} | to json')
                self.assertEqual(json.loads(result.stdout), {'ok': ok, 'run_id': run_id, 'error': ''}, result.stderr)
        with tempfile.TemporaryDirectory() as temporary:
            env = fixture(Path(temporary), '', DISPATCH_FAILS='1')
            result = nu(env, f'dispatch-workflow {settings} {{session_id: "bone001"}} | get ok | to json')
            self.assertEqual(json.loads(result.stdout), False)

    def test_failed_prerequisites_exit_with_the_pre_dispatch_status_and_never_dispatch(self):
        checks = {'gh': ('{ gh auth status }', {'AUTH_EXIT': '1'}),
                  'tailscale': ('{ tailscale status }', {'TAILSCALE_EXIT': '1'})}
        for name, (check, variables) in checks.items():
            with self.subTest(check=name), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                env = fixture(root, 'repo = "fixture/builders"\n', **variables)
                result = nu(env, f'check-cmd {check} "Error: prerequisite {name} failed."')
                self.assertEqual(result.returncode, 69, result.stderr)
                self.assertEqual(result.stderr.splitlines(), [f'Error: prerequisite {name} failed.',
                                 'Pre-dispatch failure: no workflow was dispatched.'])
                self.assertFalse((root/'dispatch-body').exists())
        with tempfile.TemporaryDirectory() as temporary:
            env = fixture(Path(temporary), 'repo = "fixture/builders"\n')
            self.assertEqual(nu(env, 'check-cmd { gh auth status } "unused"').returncode, 0)

    def test_every_prerequisite_check_precedes_dispatch_in_each_entry_point(self):
        source = (ROOT/'src/nix-remote.nu').read_text()
        for command in ['def "main exec"', 'def "main up"', 'def main [']:
            body = source.split(command, 1)[1].split('\ndef ', 1)[0]
            self.assertLess(body.index('check-cmd { gh auth status }'), body.index('start-session'), command)
            self.assertLess(body.index('check-cmd { tailscale status }'), body.index('start-session'), command)

    def test_darwin_os_selection_defaults_overrides_and_rejects_invalid_labels(self):
        cases = [
            ('', None, 'macos-latest'),
            ('"macos-15"', None, 'macos-15'),
            ('"macos-15"', '"macos-26"', 'macos-26'),
            ('"macos-26"', None, 'macos-26'),
            ('1', None, None),
            ('true', None, None),
            ('"ubuntu-latest"', None, None),
            ('"macos-26-intel"', None, None),
            ('"macos-26; id"', None, None),
            ('', '"macos-15-intel"', None),
        ]
        for configured, flag, expected in cases:
            with self.subTest(configured=configured, flag=flag), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                env = fixture(root, 'repo = "fixture/builders"\nwait_for_log = true\n'
                              + (f'darwin_os = {configured}\n' if configured else ''),
                              DISPATCH_FAILS='1')
                flag_arg = flag if flag is not None else 'null'
                script = (f'let s = resolve-settings null null null null {flag_arg}; '
                          'start-session "gha" $s {x86: 0, arm: 0, darwin: 1} "private-target" '
                          '{startup: 1200, idle: 900, linger: 0} 0')
                result = nu(env, script)
                self.assertNotEqual(result.returncode, 0)
                if expected is None:
                    self.assertFalse((root/'dispatch-body').exists())
                    self.assertIn('darwin_os', result.stderr)
                else:
                    request = json.loads((root/'dispatch-body').read_text())
                    matrix = json.loads(request['inputs']['matrix'])
                    self.assertEqual(matrix['include'], [{'id': 'darwin-0', 'os': expected}])
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            env = fixture(root, 'repo = "fixture/builders"\nwait_for_log = true\n', DISPATCH_FAILS='1')
            result = subprocess.run(
                [NU, '--no-config-file', str(ROOT/'src/nix-remote.nu'), 'exec', '--darwin', '1',
                 '--darwin-os', 'macos-26', '--', '/usr/bin/true'],
                env=env, capture_output=True, text=True, timeout=30)
            self.assertNotEqual(result.returncode, 0)
            matrix = json.loads(json.loads((root/'dispatch-body').read_text())['inputs']['matrix'])
            self.assertEqual(matrix['include'], [{'id': 'darwin-0', 'os': 'macos-26'}])


if __name__ == '__main__':
    unittest.main()
