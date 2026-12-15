import base64
import json
import os
import subprocess
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import benchmark_support as benchmark
import hpc_command
import embed_helpers
import integration_suite
import pr_integration
import select_suites


class BenchmarkTests(unittest.TestCase):
    def test_written_suites_need_a_valid_unique_name_and_a_rule(self):
        rules = [{'match': '* PID', 'alert_threshold': '130%'}, {'match': '* efficiency'}]
        named = {'name': 'GPU', 'archive': 'gpu.zip', 'file': 'benchmark.json'}
        with tempfile.TemporaryDirectory() as directory:
            def archive(name, members):
                with zipfile.ZipFile(Path(directory) / name, 'w') as target:
                    for member in members:
                        target.writestr(member, '[]')
            archive('first.zip', ['hpc-benchmarks/CPU PID.json'])
            statuses = {'first.zip': 'success', 'second.zip': 'success', 'gpu.zip': 'failed'}
            archive('second.zip', ['hpc-benchmarks/CPU efficiency.json', 'results/hpc-benchmarks/ignored.json'])
            selected, notes = select_suites.select(rules + [named], statuses, directory)
            self.assertEqual(selected, [
                {'alert_threshold': '130%', 'name': 'CPU PID', 'archive': 'first.zip', 'file': 'hpc-benchmarks/CPU PID.json'},
                {'name': 'CPU efficiency', 'archive': 'second.zip', 'file': 'hpc-benchmarks/CPU efficiency.json'}])
            self.assertEqual(notes[0], 'Benchmark suite GPU skipped, the job of archive gpu.zip finished with failed.')
            self.assertEqual(notes[-1], 'Found 2 written benchmark suites in 2 archives of successful jobs.')
            self.assertEqual(select_suites.select([named], statuses | {'gpu.zip': 'success'}, directory), ([named], []))
            for members, suites, message in [(['hpc-benchmarks/CPU PID.json'], rules, 'defined more than once'),
                                             (['hpc-benchmarks/GPU.json'], rules + [named], 'defined more than once'),
                                             (['hpc-benchmarks/Other.json'], rules, 'No suite rule matches'),
                                             (['hpc-benchmarks/_hidden PID.json'], rules, 'invalid suite name'),
                                             ([f'hpc-benchmarks/Case {index} PID.json' for index in range(100)], rules,
                                              'at most 100')]:
                archive('second.zip', members)
                with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                    select_suites.select(suites, statuses, directory)

    def test_parts_of_several_archives_form_one_suite(self):
        rules = [{'match': '* PID'}, {'match': 'Julia *', 'tool': 'julia'}]
        with tempfile.TemporaryDirectory() as directory:
            def archive(name, members):
                with zipfile.ZipFile(Path(directory) / name, 'w') as target:
                    for member in members:
                        target.writestr(member, '[]')
            archive('eight.zip', ['hpc-benchmarks/MPI PID/ranks=8.json'])
            archive('one.zip', ['hpc-benchmarks/MPI PID/ranks=1.json'])
            archive('failed.zip', ['hpc-benchmarks/MPI PID/ranks=2.json'])
            statuses = {'eight.zip': 'success', 'one.zip': 'success', 'failed.zip': 'failed'}
            selected, notes = select_suites.select(rules, statuses, directory)
            self.assertEqual(selected, [{'name': 'MPI PID', 'parts': [
                {'archive': 'one.zip', 'file': 'hpc-benchmarks/MPI PID/ranks=1.json'},
                {'archive': 'eight.zip', 'file': 'hpc-benchmarks/MPI PID/ranks=8.json'}]}])
            self.assertEqual(notes, ['Benchmark suite MPI PID found as 2 parts in 2 archives, rule * PID.',
                                     'Found 1 written benchmark suites in 2 archives of successful jobs.'])
            for name, members, message in [('second.zip', ['hpc-benchmarks/MPI PID.json'], 'defined more than once'),
                                           ('a.zip', ['hpc-benchmarks/MPI PID.json'], 'defined more than once'),
                                           ('second.zip', ['hpc-benchmarks/MPI PID/ranks=8.json'], 'written more than once'),
                                           ('second.zip', ['hpc-benchmarks/MPI PID/_hidden.json'], 'invalid part name'),
                                           ('second.zip', ['hpc-benchmarks/Julia solve/cpu.json'], 'need a custom tool')]:
                archive(name, members)
                with self.subTest(name=name, message=message), self.assertRaisesRegex(ValueError, message):
                    select_suites.select(rules, statuses | {name: 'success'}, directory)
                (Path(directory) / name).unlink()

    def test_api_failures_include_github_validation_details_without_credentials(self):
        cases = [
            ('gh: Resource not accessible by personal access token (HTTP 403)',
             {'message': 'Resource not accessible by personal access token'}),
            ('gh: Validation Failed (HTTP 422)',
             {'message': 'Validation Failed', 'errors': [{'field': 'head', 'code': 'invalid'}]}),
        ]
        env = dict(GH_TOKEN='automatic-secret', CB_TEST_TOKEN='personal-secret')
        for stderr, body in cases:
            result = subprocess.CompletedProcess([], 1, json.dumps(body),
                                                 stderr + '\nautomatic-secret personal-secret')
            with self.subTest(body=body), patch.dict(os.environ, env), \
                 patch.object(pr_integration.subprocess, 'run', return_value=result):
                with self.assertRaises(RuntimeError) as error:
                    pr_integration.api('repos/pc2/test/pulls', {'head': 'fixture'}, token='personal-secret')
                message = str(error.exception)
                self.assertIn('POST repos/pc2/test/pulls', message)
                self.assertIn(stderr, message)
                self.assertIn(json.dumps(body), message)
                self.assertNotIn('automatic-secret', message)
                self.assertNotIn('personal-secret', message)

    def test_api_success_preserves_json_and_empty_responses(self):
        for response, expected in [(' {"number": 7}', {'number': 7}), ('', None)]:
            with self.subTest(response=response), patch.dict(os.environ, {'GH_TOKEN': 'test-token'}), \
                 patch.object(pr_integration.subprocess, 'run',
                              return_value=subprocess.CompletedProcess([], 0, response, '')):
                self.assertEqual(pr_integration.api('repos/pc2/test/pulls'), expected)

    def test_custom_measurements_reject_duplicate_names_and_invalid_values(self):
        measurement = dict(name='solve', unit='seconds', value=1)
        self.assertEqual(benchmark.validate_results([measurement]), [measurement])
        for data in ([], [measurement, measurement], [dict(measurement, value=float('nan'))],
                     [dict(measurement, value=-1)], [dict(measurement, value=True)]):
            with self.subTest(data=data), self.assertRaises(ValueError):
                benchmark.validate_results(data)

    def test_archive_paths_cannot_escape_the_artifact_directory(self):
        for path in ('/etc/passwd', '../result.json', 'results/../../file', 'a\\b', ''):
            with self.subTest(path=path), self.assertRaises(ValueError):
                benchmark.relative_path(path)

    def command(self, body, commits, role='maintain', fail_dispatch_after=None, reject=None,
                permission='write', workflow='hpc.yml'):
        head = commits[-1]
        pr = dict(state='open', head=dict(sha=head, ref='feature', repo=dict(full_name='pc2/test')),
                  user=dict(login='author'), title='Feature')
        calls = []

        def api(path, data=None):
            calls.append((path, data))
            if path.endswith('/pulls/7'):
                return pr
            if '/pulls/7/commits' in path:
                page = int(path.rsplit('page=', 1)[1])
                return [dict(sha=sha) for sha in commits[(page - 1) * 100:page * 100]]
            if path.endswith('/permission'):
                return dict(role_name=role, permission=permission)
            if path.endswith('/dispatches'):
                dispatched = sum(call[0].endswith('/dispatches') for call in calls)
                if reject and dispatched > reject[0]:
                    raise subprocess.CalledProcessError(1, 'gh', stderr=reject[1])
                if fail_dispatch_after is not None and dispatched > fail_dispatch_after:
                    raise RuntimeError('dispatch failed')
                return dict(workflow_run_id=dispatched)
            return {}

        with tempfile.TemporaryDirectory() as directory:
            event = Path(directory) / 'event.json'
            event.write_text(json.dumps(dict(
                issue=dict(number=7, pull_request={}), repository=dict(default_branch='main'),
                comment=dict(id=99, body=body, user=dict(login='maintainer')))))
            env = dict(GITHUB_EVENT_PATH=str(event), GITHUB_REPOSITORY='pc2/test', CB_COMMAND_WORKFLOW=workflow)
            error = None
            with patch.dict(os.environ, env), patch.object(hpc_command, 'api', side_effect=api):
                try:
                    hpc_command.main()
                except (ValueError, RuntimeError, subprocess.CalledProcessError) as raised:
                    error = raised
        self.inputs = [data['inputs'] for path, data in calls if path.endswith('/dispatches')]
        self.paths = [path for path, _ in calls]
        rejected = reject[0] if reject else len(self.inputs)
        dispatched = [inputs['source_sha'] for inputs in self.inputs[:rejected]]
        replies = [data['body'] for path, data in calls if path.endswith('/issues/7/comments')]
        self.reactions = [data['content'] for path, data in calls if path.endswith('/comments/99/reactions')]
        return dispatched, replies, error

    def test_command_reacts_to_started_and_refused_commands(self):
        sha = 'c' * 40
        for body, permission, reactions in [(f'/hpc {sha}', 'write', ['rocket']), ('/hpc', 'write', ['confused']),
                                            (f'/hpc {sha}', 'read', ['-1']), ('please run /hpc', 'write', [])]:
            with self.subTest(body=body, permission=permission):
                self.command(body, [sha], permission=permission)
                self.assertEqual(self.reactions, reactions)

    def test_command_options_reach_every_dispatch_as_inputs(self):
        commits = ['a' * 40, 'c' * 40]
        dispatched, replies, error = self.command(f'/hpc suite=gpu {"a" * 40} {"c" * 40} threads=4', commits)
        self.assertIsNone(error)
        self.assertEqual(dispatched, commits)
        self.assertTrue(all(inputs['suite'] == 'gpu' and inputs['threads'] == '4' for inputs in self.inputs))
        self.assertTrue(all(inputs['command_comment'] == '99' for inputs in self.inputs))
        self.assertEqual(replies[0].count('with suite=gpu threads=4'), 2)

    def test_command_refuses_invalid_options_without_dispatching(self):
        for body, reason in [(f'/hpc {"c" * 40} source_sha={"d" * 40}', 'set by the command itself'),
                             (f'/hpc {"c" * 40} context_run_id=5', 'set by the command itself'),
                             (f'/hpc {"c" * 40} command_comment=5', 'set by the command itself'),
                             (f'/hpc {"c" * 40} suite=cpu suite=gpu', 'given twice'),
                             (f'/hpc {"c" * 40} suite=a;b', 'name=value'), (f'/hpc {"c" * 40} 1suite=a', 'name=value'),
                             (f'/hpc {"c" * 40} suite=', 'name=value'), ('/hpc suite=gpu', 'Name the reviewed commits')]:
            with self.subTest(body=body):
                dispatched, replies, error = self.command(body, ['c' * 40])
                self.assertIsInstance(error, ValueError)
                self.assertEqual(self.inputs, [])
                self.assertIn('Not dispatched', replies[0])
                self.assertIn(reason, replies[0])
                self.assertNotIn(';', replies[0])

    def test_command_relays_a_rejection_of_the_first_dispatch(self):
        dispatched, replies, error = self.command(
            f'/hpc {"a" * 40} {"c" * 40} undeclared=1', ['a' * 40, 'c' * 40],
            reject=(0, 'gh: Unexpected inputs provided: ["undeclared"] (HTTP 422)\n'))
        self.assertIsInstance(error, ValueError)
        self.assertEqual(dispatched, [])
        self.assertEqual(len(self.inputs), 1)
        self.assertEqual(len(replies), 1)
        self.assertIn('Not dispatched', replies[0])
        self.assertIn('Unexpected inputs provided', replies[0])

    def test_command_announces_started_runs_when_a_later_dispatch_is_rejected(self):
        dispatched, replies, error = self.command(f'/hpc {"a" * 40} {"c" * 40}', ['a' * 40, 'c' * 40],
                                                  reject=(1, 'gh: Server Error (HTTP 500)'))
        self.assertIsInstance(error, subprocess.CalledProcessError)
        self.assertEqual(dispatched, ['a' * 40])
        self.assertEqual(len(replies), 1)
        self.assertIn(f'Authorized commit {"a" * 40}', replies[0])
        self.assertNotIn('Not dispatched', replies[0])

    def test_command_dispatches_each_named_commit_of_the_pr(self):
        commits = ['a' * 40, 'b' * 40, 'c' * 40]
        for body, expected in [(f'/hpc {"c" * 40}', ['c' * 40]), (f'  /hpc {"c" * 40}\n', ['c' * 40]),
                               (f'/hpc {"a" * 40} {"c" * 40} {"a" * 40}', ['a' * 40, 'c' * 40])]:
            with self.subTest(body=body):
                dispatched, replies, error = self.command(body, commits)
                self.assertIsNone(error)
                self.assertEqual(dispatched, expected)
                self.assertEqual(len(replies), 1)
                self.assertTrue(replies[0].startswith('<!-- hpc-command:99 -->'))
                for sha in expected:
                    self.assertIn(f'Authorized commit {sha}', replies[0])

    def test_command_refuses_commits_outside_the_pr_without_dispatching_any(self):
        commits = ['a' * 40, 'a' * 7 + 'b' * 33, 'd' * 40]
        for body, reason in [(f'/hpc {"d" * 40} {"e" * 40}', 'matches no commit'),
                             ('/hpc', 'Name the reviewed commits'), ('/hpc please', 'full 40 character')]:
            with self.subTest(body=body):
                dispatched, replies, error = self.command(body, commits)
                self.assertIsInstance(error, ValueError)
                self.assertEqual(dispatched, [])
                self.assertEqual(len(replies), 1)
                self.assertIn('Not dispatched', replies[0])
                self.assertIn(reason, replies[0])
                self.assertNotIn('please', replies[0])

    def test_command_rejects_incomplete_hashes_without_dispatching_any_commit(self):
        sha = 'c' * 40
        for name in [sha[:length] for length in range(1, 40)] + [sha + 'c', 'g' * 40]:
            with self.subTest(name=name):
                dispatched, replies, error = self.command(f'/hpc {sha} {name}', [sha])
                self.assertIsInstance(error, ValueError)
                self.assertEqual(dispatched, [])
                self.assertEqual(self.inputs, [])
                self.assertIn('full 40 character', replies[0])

    def test_command_approval_cannot_select_a_replacement_with_the_same_prefix(self):
        reviewed = 'b12dfc7bc9e9ee2b5c37be4e2b40f58b0c8e7630'
        replacement = 'b12dfc7ea13956dab968787fcf9db88b3f524adc'
        dispatched, _, error = self.command(f'/hpc {reviewed}', [reviewed, replacement])
        self.assertIsNone(error)
        self.assertEqual(dispatched, [reviewed])
        for name in (reviewed, reviewed[:7]):
            with self.subTest(name=name):
                dispatched, _, error = self.command(f'/hpc {name}', [replacement])
                self.assertIsInstance(error, ValueError)
                self.assertEqual(dispatched, [])
                self.assertEqual(self.inputs, [])

    def test_command_without_commits_suggests_the_full_head_hash(self):
        sha = 'c' * 40
        _, replies, error = self.command('/hpc', [sha])
        self.assertIsInstance(error, ValueError)
        self.assertIn(f'`/hpc {sha}`', replies[0])

    def test_command_searches_all_pages_of_pr_commits(self):
        commits = [f'{index:040x}' for index in range(1, 231)]
        dispatched, _, error = self.command(f'/hpc {commits[0]}', commits)
        self.assertIsNone(error)
        self.assertEqual(dispatched, [commits[0]])

    def test_command_announces_started_runs_when_a_later_dispatch_fails(self):
        commits = ['a' * 40, 'b' * 40]
        dispatched, replies, error = self.command(f'/hpc {"a" * 40} {"b" * 40}', commits, fail_dispatch_after=1)
        self.assertIsInstance(error, RuntimeError)
        self.assertEqual(len(replies), 1)
        self.assertIn(f'Authorized commit {"a" * 40}', replies[0])
        self.assertNotIn('b' * 40, replies[0])

    def test_command_ignores_other_comments(self):
        for body in ('/hpcfoo', 'please run /hpc'):
            with self.subTest(body=body):
                dispatched, replies, error = self.command(body, ['c' * 40])
                self.assertEqual(dispatched, [])
                self.assertEqual(replies, [])
                self.assertIsNone(error)

    def test_command_accepts_repository_writers_regardless_of_role_name(self):
        for role, permission in [('write', 'write'), ('maintain', 'write'), ('admin', 'admin'),
                                 ('custom_writer', 'write')]:
            with self.subTest(role=role):
                dispatched, _, error = self.command(f'/hpc {"c" * 40}', ['c' * 40],
                                                    role=role, permission=permission)
                self.assertIsNone(error)
                self.assertEqual(dispatched, ['c' * 40])

    def test_command_dispatches_the_named_caller_workflow_only(self):
        dispatched, _, error = self.command(f'/hpc {"c" * 40}', ['c' * 40])
        self.assertIsNone(error)
        self.assertTrue(any(path.endswith('/workflows/hpc.yml/dispatches') for path in self.paths))
        for workflow in ('', 'hpc', '../hpc.yml', 'a b.yml'):
            with self.subTest(workflow=workflow):
                dispatched, replies, error = self.command(f'/hpc {"c" * 40}', ['c' * 40], workflow=workflow)
                self.assertEqual(dispatched, [])
                self.assertRegex(str(error), 'caller workflow file')

    def test_command_rejects_users_without_write_access(self):
        for role, permission in [('read', 'read'), ('triage', 'read'), ('none', 'none'),
                                 ('custom_reader', 'read'), ('admin', None)]:
            with self.subTest(role=role):
                dispatched, replies, error = self.command(f'/hpc {"c" * 40}', ['c' * 40],
                                                        role=role, permission=permission)
                self.assertEqual(dispatched, [])
                self.assertEqual(replies, [])
                self.assertRegex(str(error), 'needs repository write access')

    def test_run_title_waits_until_github_evaluates_the_run_name(self):
        titles = iter(['PR benchmark', 'PR benchmark', 'PR benchmark 7 abc none'])
        with patch.object(pr_integration, 'api', side_effect=lambda path: dict(display_title=next(titles))), \
             patch.object(pr_integration.time, 'sleep') as sleep:
            self.assertEqual(pr_integration.run_title('pc2/test', 5), 'PR benchmark 7 abc none')
        self.assertEqual(sleep.call_count, 2)

    def test_waiting_tolerates_a_job_list_that_lags_behind_the_completed_run(self):
        run = dict(id=5, status='completed', conclusion='failure', run_attempt=2, html_url='run',
                   created_at='2026-11-06T10:00:00Z')
        report = 'hpc / benchmark (fixture) / report'
        lists = iter([[dict(name=report, status='in_progress', conclusion=None, run_attempt=2)],
                      [dict(name=report, status='completed', conclusion='failure', run_attempt=1)],
                      [dict(name=report, status='completed', conclusion='failure', run_attempt=2)]])
        with patch.object(pr_integration, 'api', return_value=run), \
             patch.object(pr_integration, 'items', side_effect=lambda *args: next(lists)), \
             patch.object(pr_integration.time, 'sleep') as sleep:
            self.assertEqual(pr_integration.wait_run('pc2/test', 5, 'failure', 2), run)
        self.assertEqual(sleep.call_count, 2)

    def test_waiting_lists_only_runs_created_after_the_original_run(self):
        runs = {5: dict(id=5, status='completed', conclusion='success', run_attempt=1, html_url='origin',
                        created_at='2026-11-06T10:00:00Z'),
                9: dict(id=9, status='completed', conclusion='success', run_attempt=1, html_url='resume',
                        created_at='2026-11-06T10:06:00Z')}
        paths = []
        def items(path, key):
            paths.append(path)
            if key == 'jobs':
                name = 'hpc / benchmark (fixture) / report' if '/runs/9/' in path else 'hpc / Monitor GitLab jobs'
                return [dict(name=name, status='completed', conclusion='success', run_attempt=1)]
            return [dict(id=9, display_title='PR benchmark resume 5')]
        with patch.object(pr_integration, 'api', side_effect=lambda path: runs[int(path.rsplit('/', 1)[1])]), \
             patch.object(pr_integration, 'items', side_effect=items), patch.object(pr_integration.time, 'sleep'):
            self.assertEqual(pr_integration.wait_run('pc2/test', 5, 'success')['id'], 9)
        listings = [path for path in paths if '/workflows/' in path]
        self.assertEqual(listings, ['repos/pc2/test/actions/workflows/hpc-pr.yml/runs?event=workflow_dispatch'
                                    '&created=%3E%3D2026-11-06T10%3A00%3A00Z'])

    def test_pr_creation_uses_the_test_token_without_granting_it_branch_access(self):
        class CreatedPR(Exception):
            pass

        requests = []
        def api(path, body=None, method=None, token=None):
            requests.append((path, token))
            if path == 'user':
                return {'login': 'user'}
            if path == 'repos/pc2/test':
                return {'default_branch': 'main'}
            if path.endswith('/dispatches'):
                return {'workflow_run_id': 1}
            if path.endswith('/git/ref/heads/hpc-test-results'):
                return {'object': {'sha': 'baseline'}}
            if path.endswith('/contents/bench/data.js?ref=hpc-test-results'):
                benches = [{'name': name} for name in pr_integration.SUITES['Parts fixture']]
                history = {'entries': {'Parts fixture': [{'benches': benches}]}}
                return {'content': base64.b64encode(f'window.BENCHMARK_DATA = {json.dumps(history)}'.encode()).decode()}
            if '/git/commits/' in path:
                return {'tree': {'sha': 'tree'}}
            if path.endswith(('/git/trees', '/git/commits')):
                return {'sha': 'fixture'}
            if path.endswith('/git/refs'):
                return {}
            if path.endswith('/pulls'):
                raise CreatedPR()
            self.fail(f'Unexpected request {path}.')

        env = dict(CB_TEST_TOKEN='test-token', CB_TEST_ACTOR='user',
                   GITHUB_REPOSITORY='pc2/test', GITHUB_SHA='a' * 40,
                   GITHUB_RUN_ID='12', GITHUB_RUN_ATTEMPT='1')
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, env), \
             patch.object(pr_integration, 'api', side_effect=api), patch.object(pr_integration, 'wait_run'):
            with self.assertRaises(CreatedPR):
                pr_integration.run(Path(directory) / 'state.json')
        self.assertIn(('repos/pc2/test/pulls', 'test-token'), requests)
        self.assertTrue(all(token is None for path, token in requests if '/git/' in path))

    def test_regression_reports_cover_every_suite_and_its_measurements(self):
        sha = 'c' * 40
        def report(suite, names):
            rows = ''.join(f'| {name} | 90 | 100 | seconds | 0.900 | ok |\n' for name in names)
            return {'id': suite, 'user': {'login': 'github-actions[bot]'},
                    'body': f'<!-- hpc-benchmark:1:2:{suite} -->\n\nBenchmark suite {suite}.\n\n{rows}\n'
                            f'Baseline commit {"a" * 40}.\n\nMeasured commit {sha}, benchmark result success.\n'}
        reports = [report(suite, names) for suite, names in pr_integration.SUITES.items()]
        checks = {'check_runs': [{'name': f'HPC benchmark / {suite}', 'conclusion': 'success'}
                                 for suite in pr_integration.SUITES]}
        with patch.object(pr_integration, 'api', return_value=checks):
            with patch.object(pr_integration, 'comments', return_value=reports):
                self.assertEqual(pr_integration.verify_report('pc2/test', 7, sha, 'success'),
                                 {suite: suite for suite in pr_integration.SUITES})
            missing_part = reports[:1] + [report('Parts fixture', ['controlled measurement first'])]
            for found, message in [(missing_part, 'did not compare'), (reports[:1], 'report of Parts fixture')]:
                with self.subTest(message=message), patch.object(pr_integration, 'comments', return_value=found), \
                     self.assertRaisesRegex(AssertionError, message):
                    pr_integration.verify_report('pc2/test', 7, sha, 'success')

    def test_failed_reads_are_repeated_and_writes_are_not(self):
        for stderr, read, calls in [('gh: Bad Gateway (HTTP 502)', True, 4), ('connection reset', True, 4),
                                    ('gh: Not Found (HTTP 404)', True, 4), ('gh: Bad Gateway (HTTP 502)', False, 1)]:
            for module in (hpc_command, benchmark, integration_suite):
                failed = subprocess.CompletedProcess([], 1, '', stderr)
                with self.subTest(stderr=stderr, read=read, module=module.__name__), \
                        patch.object(module.subprocess, 'run', return_value=failed) as run, \
                        patch.object(module.time, 'sleep') as sleep:
                    self.assertEqual(module.run_gh(['gh'], read, text=True).returncode, 1)
                    self.assertEqual(run.call_count, calls)
                    self.assertEqual([call.args[0] for call in sleep.call_args_list], [10, 20, 30][:calls - 1])
        recovered = [subprocess.CompletedProcess([], 1, b'', b'timeout'), subprocess.CompletedProcess([], 0, b'data', b'')]
        with patch.object(integration_suite.subprocess, 'run', side_effect=recovered), \
                patch.object(integration_suite.time, 'sleep'):
            self.assertEqual(integration_suite.run_gh(['gh'], True).stdout, b'data')

    def test_reusable_workflows_embed_the_tested_helpers(self):
        embedded = {}
        for workflow in (embed_helpers.ROOT / '.github/workflows').glob('*.yml'):
            text = workflow.read_text()
            self.assertEqual(embed_helpers.render(text), text, workflow.name)
            for helper in ('benchmark_support.py', 'hpc_command.py', 'select_suites.py'):
                if f'# BEGIN EMBED {helper}' in text:
                    embedded[helper] = workflow.name
                    source = (embed_helpers.ROOT / 'scripts' / helper).read_text().splitlines()[-1]
                    self.assertIn(source, text)
        self.assertEqual(embedded, {'benchmark_support.py': 'benchmark.yml', 'hpc_command.py': 'hpc-command.yml',
                                    'select_suites.py': 'hpc-pipeline.yml'})
        stale = '  # BEGIN EMBED hpc_command.py\n  outdated\n  # END EMBED hpc_command.py\n'
        self.assertNotIn('outdated', embed_helpers.render(stale))
        self.assertIn('  def ', embed_helpers.render(stale))
        with self.assertRaisesRegex(ValueError, 'Missing the line'):
            embed_helpers.render('# BEGIN EMBED hpc_command.py\n')

    def test_recording_retry_preserves_verdict_without_writing_history(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = dict(context=dict(sha='a' * 40), suite=dict(name='CPU'), record=True,
                         key='1/2/CPU', previous=dict(verdict='failure', summary='Recorded regression.'))
            (root / 'benchmark-state.json').write_text(json.dumps(state))
            env = dict(RUNNER_TEMP=str(root), GITHUB_OUTPUT=str(root / 'output'),
                       GITHUB_STEP_SUMMARY=str(root / 'summary'), OUTCOME='skipped')
            with patch.dict(os.environ, env), patch.object(benchmark, 'command') as command, \
                 patch.object(benchmark, 'report') as report:
                benchmark.finish()
                command.assert_not_called()
                report.assert_called_once_with(state['context'], state['suite'], 'failure', 'Recorded regression.', 0)
                self.assertIn('verdict=failure', (root / 'output').read_text())

    def test_report_marks_measurements_between_the_warning_and_failure_thresholds(self):
        values = {'smaller': ('customSmallerIsBetter', [(100, 90, 'ok'), (100, 130, 'warning'), (100, 200, 'failure')]),
                  'bigger': ('customBiggerIsBetter', [(100, 120, 'ok'), (100, 80, 'warning'), (100, 50, 'failure')])}
        for direction, (tool, cases) in values.items():
            with self.subTest(direction=direction), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                baseline = dict(commit=dict(id='a' * 40), tool=tool,
                                benches=[dict(name=f'm{i}', unit='s', value=old) for i, (old, _, _) in enumerate(cases)])
                current = dict(commit=dict(id='b' * 40), tool=tool,
                               benches=[dict(name=f'm{i}', unit='s', value=new) for i, (_, new, _) in enumerate(cases)])
                (root / 'data.js').write_text('window.BENCHMARK_DATA = ' + json.dumps(dict(entries={'CPU': [baseline, current]})))
                state = dict(context=dict(sha='b' * 40), suite=dict(name='CPU'), record=False, directory=str(root),
                             previous=None, entries=1, baseline_data=baseline, baseline='a' * 40, key='1/2/CPU')
                (root / 'benchmark-state.json').write_text(json.dumps(state))
                env = dict(RUNNER_TEMP=str(root), OUTCOME='failure', GITHUB_OUTPUT=str(root / 'output'),
                           GITHUB_STEP_SUMMARY=str(root / 'summary'))
                with patch.dict(os.environ, env), patch.object(benchmark, 'report') as report:
                    benchmark.finish()
                _, _, verdict, summary, warnings = report.call_args.args
                self.assertEqual(warnings, 1)
                for index, (_, _, status) in enumerate(cases):
                    self.assertRegex(summary, rf'\| m{index} \|.*\| {status} \|')
                self.assertIn('benchmark result failure with 1 warning.', summary)
                self.assertEqual(json.loads((root / 'receipt.json').read_text())['warnings'], 1)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = dict(context=dict(sha='a' * 40), suite=dict(name='CPU'), record=True, key='1/2/CPU',
                         previous=dict(verdict='success', summary='Recorded.', warnings=2))
            (root / 'benchmark-state.json').write_text(json.dumps(state))
            env = dict(RUNNER_TEMP=str(root), OUTCOME='skipped', GITHUB_OUTPUT=str(root / 'output'),
                       GITHUB_STEP_SUMMARY=str(root / 'summary'))
            with patch.dict(os.environ, env), patch.object(benchmark, 'report') as report:
                benchmark.finish()
            self.assertEqual(report.call_args.args[4], 2)

    def test_check_title_names_the_warnings(self):
        calls = []
        with patch.dict(os.environ, dict(GITHUB_REPOSITORY='pc2/test')), \
             patch.object(benchmark, 'command', return_value='[{"check_runs": []}]'), \
             patch.object(benchmark, 'api', side_effect=lambda path, body=None, method=None: calls.append(body)):
            context = dict(project_id=1, pipeline_id=2, sha='a' * 40, pull_request='')
            benchmark.report(context, dict(name='CPU'), 'success', 'Summary.', 2)
            benchmark.report(context, dict(name='CPU'), 'success', 'Summary.')
        self.assertEqual([call['output']['title'] for call in calls],
                         ['Benchmark success with 2 warnings', 'Benchmark success'])

    def test_fresh_measurement_requires_the_action_to_attribute_the_correct_commit(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for entries, recorded in [(0, 'a'), (1, 'b'), (2, 'b')]:
                with self.subTest(entries=entries, recorded=recorded):
                    state = dict(context=dict(sha='b' * 40), suite=dict(name='CPU'), record=True,
                                 directory=str(root), previous=None, entries=entries)
                    (root / 'benchmark-state.json').write_text(json.dumps(state))
                    history = [dict(commit=dict(id='b' * 40))] * (entries - 1) + [dict(commit=dict(id=recorded * 40))]
                    data = dict(entries={'CPU': history})
                    (root / 'data.js').write_text('window.BENCHMARK_DATA = ' + json.dumps(data))
                    with patch.dict(os.environ, dict(RUNNER_TEMP=str(root), OUTCOME='failure')), \
                         patch.object(benchmark, 'command') as command:
                        with self.assertRaisesRegex(ValueError, 'expected measurement'):
                            benchmark.finish()
                        command.assert_not_called()

    def test_prepare_selects_a_comparable_baseline_and_blocks_missing_metrics(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            old = Path.cwd()
            os.chdir(root)
            try:
                (root / 'bench').mkdir()
                context = dict(sha='b' * 40, pull_request='7', project_id=1, pipeline_id=2, ref='main')
                (root / 'context.json').write_text(json.dumps(context))
                measurement = dict(name='solve', unit='seconds', value=110)
                with zipfile.ZipFile(root / 'job.zip', 'w') as archive:
                    archive.writestr('results.json', json.dumps([measurement]))
                history = dict(entries={'CPU': [dict(commit=dict(id='a' * 40), tool='customSmallerIsBetter', benches=[measurement])]})
                (root / 'bench/data.js').write_text('window.BENCHMARK_DATA = ' + json.dumps(history))
                env = dict(CONFIG='{}', SUITE=json.dumps(dict(name='CPU', archive='job.zip', file='results.json')),
                           CONTEXT=str(root / 'context.json'), ARTIFACTS=str(root), DEFAULT_BRANCH='main',
                           RUNNER_TEMP=str(root), GITHUB_OUTPUT=str(root / 'output'),
                           GITHUB_REPOSITORY='pc2/test', GITHUB_RUN_ID='10')
                with patch.dict(os.environ, env), patch.object(benchmark, 'command', return_value='exists'), \
                     patch.object(benchmark, 'api', return_value={'artifacts': []}):
                    benchmark.prepare()
                    state = json.loads((root / 'benchmark-state.json').read_text())
                    self.assertFalse(state['record'])
                    self.assertEqual(state['baseline'], 'a' * 40)
                    history['entries']['CPU'][0]['benches'][0]['name'] = 'different'
                    (root / 'bench/data.js').write_text('window.BENCHMARK_DATA = ' + json.dumps(history))
                    with self.assertRaisesRegex(ValueError, 'baseline are missing: different'):
                        benchmark.prepare()
            finally:
                os.chdir(old)

    def prepare_with(self, root, measurements, baseline, suite=None):
        (root / 'bench').mkdir(exist_ok=True)
        (root / 'output').write_text('')
        context = dict(sha='b' * 40, pull_request='7', project_id=1, pipeline_id=2, ref='main')
        (root / 'context.json').write_text(json.dumps(context))
        if measurements is not None:
            with zipfile.ZipFile(root / 'job.zip', 'w') as archive:
                archive.writestr('results.json', json.dumps(measurements))
        history = dict(entries={'CPU': [dict(commit=dict(id='a' * 40), tool='customSmallerIsBetter', benches=baseline)]})
        (root / 'bench/data.js').write_text('window.BENCHMARK_DATA = ' + json.dumps(history))
        env = dict(CONFIG='{}', SUITE=json.dumps(dict(name='CPU', archive='job.zip', file='results.json') | (suite or {})),
                   CONTEXT=str(root / 'context.json'), ARTIFACTS=str(root), DEFAULT_BRANCH='main',
                   RUNNER_TEMP=str(root), GITHUB_OUTPUT=str(root / 'output'), GITHUB_STEP_SUMMARY=str(root / 'summary'),
                   GITHUB_REPOSITORY='pc2/test', GITHUB_RUN_ID='10', GH_TOKEN='test-token')
        with patch.dict(os.environ, env), patch.object(benchmark, 'command', return_value='exists'), \
             patch.object(benchmark, 'api', return_value={'artifacts': []}):
            benchmark.prepare()
        return (root / 'output').read_text()

    def test_suites_accept_new_measurements_but_not_missing_ones_or_changed_units(self):
        solve = dict(name='solve', unit='s', value=1)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            old = Path.cwd()
            os.chdir(root)
            try:
                self.prepare_with(root, [solve, dict(name='scaling', unit='s', value=2)], [solve])
                self.assertEqual(json.loads((root / 'benchmark-state.json').read_text())['baseline'], 'a' * 40)
                with self.assertRaisesRegex(ValueError, 'baseline are missing: solve'):
                    self.prepare_with(root, [dict(name='scaling', unit='s', value=2)], [solve])
                with self.assertRaisesRegex(ValueError, 'units must match'):
                    self.prepare_with(root, [dict(solve, unit='ms')], [solve])
            finally:
                os.chdir(old)

    def test_a_collected_archive_must_contain_the_measurement(self):
        solve = dict(name='solve', unit='s', value=1)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            old = Path.cwd()
            os.chdir(root)
            try:
                with self.assertRaisesRegex(ValueError, 'lacks the measurement other.json'):
                    self.prepare_with(root, [solve], [solve], dict(file='other.json'))
            finally:
                os.chdir(old)

    def test_parts_are_joined_into_one_list_of_measurements(self):
        eight = dict(name='ranks=8', unit='s', value=1)
        one = dict(eight, name='ranks=1')
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            old = Path.cwd()
            os.chdir(root)
            try:
                def part(name, measurements):
                    with zipfile.ZipFile(root / name, 'w') as target:
                        target.writestr('point.json', json.dumps(measurements))
                    return dict(archive=name, file='point.json')
                parts = [part('eight.zip', [eight]), part('one.zip', [one])]
                self.prepare_with(root, None, [eight], dict(parts=parts))
                self.assertEqual(json.loads((root / 'benchmark-input.json').read_text()), [eight, one])
                for suite, message in [(dict(parts=[parts[0], part('copy.zip', [eight])]), 'Duplicate benchmark name'),
                                       (dict(parts=parts[1:]), 'baseline are missing: ranks=8'),
                                       (dict(parts=[]), 'Missing suite parts'),
                                       (dict(parts=parts, tool='julia'), 'need a custom tool'),
                                       (dict(parts=[dict(parts[0], file='other.json')]), 'lacks the measurement other.json')]:
                    with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                        self.prepare_with(root, None, [eight], suite)
            finally:
                os.chdir(old)

    def test_only_the_default_branch_records_and_other_branches_compare(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            old = Path.cwd()
            os.chdir(root)
            try:
                (root / 'bench').mkdir()
                history = dict(entries={'CPU': [dict(commit=dict(id='a' * 40), tool='customSmallerIsBetter',
                                                     benches=[dict(name='solve', unit='seconds', value=1)])]})
                (root / 'bench/data.js').write_text('window.BENCHMARK_DATA = ' + json.dumps(history))
                context = dict(sha='b' * 40, pull_request='', project_id=1, pipeline_id=2, ref='trunk')
                (root / 'context.json').write_text(json.dumps(context))
                with zipfile.ZipFile(root / 'job.zip', 'w') as archive:
                    archive.writestr('results.json', json.dumps([dict(name='solve', unit='seconds', value=1)]))
                env = dict(CONFIG='{}', SUITE=json.dumps(dict(name='CPU', archive='job.zip', file='results.json')),
                           CONTEXT=str(root / 'context.json'), ARTIFACTS=str(root), DEFAULT_BRANCH='',
                           RUNNER_TEMP=str(root), GITHUB_OUTPUT=str(root / 'output'),
                           GITHUB_REPOSITORY='pc2/test', GITHUB_RUN_ID='10')
                for default, record in [('main', False), ('trunk', True)]:
                    responses = {'repos/pc2/test': dict(default_branch=default),
                                 'repos/pc2/test/actions/runs/10/artifacts?per_page=100': dict(artifacts=[])}
                    with self.subTest(default=default), patch.dict(os.environ, env), \
                         patch.object(benchmark, 'command', return_value='exists'), \
                         patch.object(benchmark, 'api', side_effect=responses.__getitem__):
                        benchmark.prepare()
                        state = json.loads((root / 'benchmark-state.json').read_text())
                        self.assertEqual(state['record'], record)
                        self.assertEqual(state['baseline'], 'a' * 40)
            finally:
                os.chdir(old)

if __name__ == '__main__':
    unittest.main()
