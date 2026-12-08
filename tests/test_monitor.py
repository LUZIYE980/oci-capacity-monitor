import base64
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
from zipfile import ZipFile

import oci

from monitor.config import SHAPE, task_config
from monitor.oracle import TAG, Oracle, attempt, terraform_specs
from monitor.store import Store
from monitor.web import make_app


STACK = dict(mode='stack', region='mx-monterrey-1', interval=1200,
             stack='ocid1.ormstack.oc1.mx-monterrey-1.synthetic0000001')
ALG = b'ssh-ed25519'
DEMO_SSH = 'ssh-ed25519 ' + base64.b64encode(len(ALG).to_bytes(4, 'big') + ALG + b'\x00\x00\x00\x20' + b'x'*32).decode()
DIRECT = dict(mode='direct', region=STACK['region'], interval=1200, name='test-a1',
              compartment='ocid1.compartment.oc1..synthetic0000001',
              ad='ABCD:MX-MONTERREY-1-AD-1', image='ocid1.image.oc1.mx-monterrey-1.synthetic0000001',
              subnet='ocid1.subnet.oc1.mx-monterrey-1.synthetic0000001',
              ssh=DEMO_SSH, ocpus=2, memory=8, boot=100, public_ip=False)


class MonitorTests(TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.store = Store(Path(self.directory.name) / 'state.db')
        self.oracle = Mock()
        self.oracle.inspect.return_value = ('ready', '', None)
        self.oracle.submit.return_value = 'example-instance-or-job'

    def start(self, config=STACK):
        self.store.configure(task_config(config))
        self.store.control('resume')

    def tick(self):
        # Advance past the saved deadline while preserving the real database and state transitions.
        with patch('monitor.store.time.time', return_value=time.time()+30000):
            task = self.store.claim()
            self.assertIsNotNone(task)
            self.assertIsNone(self.store.claim())
        attempt(self.store, task, 'unused', 'DEFAULT', factory=lambda *args: self.oracle)
        return self.store.snapshot()[0]

    def test_both_modes_wait_for_oracle_success(self):
        for cfg in (STACK, DIRECT):
            with self.subTest(mode=cfg['mode']):
                self.oracle.reset_mock()
                self.oracle.inspect.return_value = ('ready', '', None)
                self.start(cfg)
                state = self.tick()
                self.assertEqual(state['level'], 'waiting')
                self.assertTrue(state['enabled'])
                self.assertEqual(state['resource'], 'example-instance-or-job')
                self.oracle.inspect.return_value = ('success', '已成功。', state['resource'])
                state = self.tick()
                self.assertFalse(state['enabled'])
                self.assertEqual(state['level'], 'success')
                self.oracle.submit.assert_called_once()

    def test_existing_job_blocks_submission(self):
        self.start()
        self.oracle.inspect.return_value = ('waiting', '已有作业。', None)
        self.assertEqual(self.tick()['level'], 'waiting')
        self.oracle.submit.assert_not_called()

    def test_ambiguous_timeout_reuses_token_after_restart(self):
        self.start(DIRECT)
        self.oracle.submit.side_effect = [TimeoutError(), 'new-instance']
        first = self.tick()
        self.assertIsNotNone(first['pending'])
        self.store = Store(self.store.path)
        second = self.tick()
        self.assertEqual(second['resource'], 'new-instance')
        self.assertEqual([call.args[1] for call in self.oracle.submit.call_args_list], [first['pending']['token']]*2)

    def test_expired_ambiguous_request_never_launches_again(self):
        self.start(DIRECT)
        self.oracle.submit.side_effect = TimeoutError()
        self.tick()
        with self.store.tx() as db:
            task = self.store.load(db)
            task['pending']['time'] -= 86400
            self.store.save(db, task)
        state = self.tick()
        self.assertFalse(state['enabled'])
        self.oracle.submit.assert_called_once()

    def test_rate_limit_preserves_token_and_uses_backoff(self):
        self.start()
        self.oracle.submit.side_effect = oci.exceptions.ServiceError(429, 'TooManyRequests', {}, 'test')
        state = self.tick()
        self.assertGreater(state['next'] - time.time(), 1750)
        self.assertIsNotNone(state['pending'])
        self.assertEqual(self.store.snapshot()[1][0]['kind'], 'rate')

    def test_capacity_error_retries_on_configured_interval_with_new_token(self):
        self.start(DIRECT)
        self.oracle.submit.side_effect = [oci.exceptions.ServiceError(500, 'InternalError', {}, 'Out of host capacity'), 'new-instance']
        state = self.tick()
        self.assertIsNone(state['pending'])
        self.assertGreater(state['next'] - time.time(), 1150)
        self.tick()
        first, second = self.oracle.submit.call_args_list
        self.assertNotEqual(first.args[1], second.args[1])

    def test_bad_credentials_pause_and_do_not_publish_error_payload(self):
        self.start()
        self.oracle.inspect.side_effect = oci.exceptions.ServiceError(401, 'NotAuthenticated', {}, 'payload should be private')
        self.assertFalse(self.tick()['enabled'])
        self.assertNotIn('payload should be private', str(self.store.snapshot()[1]))

    def test_pause_reset_and_interval(self):
        self.start()
        self.store.control('interval', 90)
        self.store.control('reset')
        self.assertGreater(self.store.snapshot()[0]['next'] - time.time(), 85)
        self.store.control('pause')
        self.assertIsNone(self.store.claim())
        self.store.control('resume')
        self.assertIsNotNone(self.store.claim())

    def test_runtime_starts_once_and_stops_after_success(self):
        app = make_app(self.store, user='monitor', password='synthetic-example-password',
                       origin='https://monitor.example.com', oci_path='unused', profile='DEFAULT')
        client = app.test_client()
        with patch('monitor.store.time.time', return_value=900):
            self.store.configure(task_config(STACK))
            self.assertIsNone(client.get('/api/state').json['runtime'])
        with patch('monitor.store.time.time', return_value=1000):
            self.store.control('resume')
        with patch('monitor.store.time.time', return_value=1100):
            self.store.control('pause')
        with patch('monitor.store.time.time', return_value=1200):
            self.assertEqual(client.get('/api/state').json['runtime'],
                             dict(started_at=1000, seconds=200, complete=False))
            self.store.control('resume')
        with patch('monitor.store.time.time', return_value=1300):
            claim = self.store.claim()
            self.store.finish(claim, level='success', message='Synthetic result')
        with patch('monitor.store.time.time', return_value=1400):
            self.assertEqual(client.get('/api/state').json['runtime'],
                             dict(started_at=1000, seconds=300, complete=True))

    def test_legacy_runtime_recovers_current_task_and_persists_at_next_check(self):
        with patch('monitor.store.time.time', return_value=500):
            self.start()
            self.store.control('pause')
        with patch('monitor.store.time.time', return_value=1000):
            self.start()
        with self.store.tx() as db:
            task = self.store.load(db)
            del task['started_at']
            self.store.save(db, task)
        self.assertEqual(self.store.snapshot()[0]['started_at'], 1000)
        with patch('monitor.store.time.time', return_value=1200):
            self.assertEqual(self.store.claim()['started_at'], 1000)
        self.store = Store(self.store.path)
        with self.store.tx() as db:
            self.assertEqual(self.store.load(db)['started_at'], 1000)

    def test_legacy_runtime_with_trimmed_history_is_unknown(self):
        self.start()
        with self.store.tx() as db:
            task = self.store.load(db)
            del task['started_at']
            task['level'] = 'waiting'
            self.store.save(db, task)
            db.execute('DELETE FROM event')
        self.store.control('resume')
        self.assertIsNone(self.store.snapshot()[0].get('started_at'))

    def test_web_auth_csrf_and_no_public_configuration(self):
        auth = 'Basic ' + base64.b64encode(b'monitor:synthetic-example-password').decode()
        headers = {'Authorization': auth, 'Origin': 'https://monitor.example.com', 'X-Monitor-Action': '1'}
        app = make_app(self.store, user='monitor', password='synthetic-example-password', origin=headers['Origin'],
                       oci_path='unused', profile='DEFAULT', oracle_factory=lambda *args: self.oracle)
        client = app.test_client()
        self.assertEqual(client.get('/manage/').status_code, 401)
        self.assertIn('新建任务', client.get('/manage/', headers=headers).get_data(as_text=True))
        self.assertEqual(client.post('/manage/task', headers={'Authorization': auth}, json=STACK).status_code, 403)
        self.assertEqual(client.post('/manage/task', headers=headers, json=dict(STACK, interval=10)).status_code, 400)
        self.assertEqual(client.post('/manage/check', headers=headers, json=DIRECT).status_code, 200)
        self.oracle.submit.assert_not_called()
        self.assertEqual(client.post('/manage/task', headers=headers, json=DIRECT).status_code, 201)
        view = client.get('/api/state')
        self.assertIn('no-store', view.headers['Cache-Control'])
        self.assertNotIn(DIRECT['compartment'], view.get_data(as_text=True))
        self.assertNotIn(DEMO_SSH, view.get_data(as_text=True))
        self.assertEqual(view.json['specs']['shape'], SHAPE)
        for url in ('/static/monitor.js', '/static/monitor.css', '/static/pico.min.css'):
            with client.get(url) as response:
                self.assertEqual(response.status_code, 200)

    def test_direct_sdk_request_uses_expected_network_size_and_identity(self):
        client = Mock()
        client.launch_instance.return_value.data.id = 'test-id'
        oracle = Oracle.__new__(Oracle)
        oracle.config = task_config(DIRECT)
        oracle.credentials = {}
        oracle.options = {}
        with patch('monitor.oracle.oci.core.ComputeClient', return_value=client):
            self.assertEqual(oracle.submit({'id': 'task-id'}, 'retry-id'), 'test-id')
        details = client.launch_instance.call_args.args[0]
        self.assertEqual(client.launch_instance.call_args.kwargs['opc_retry_token'], 'retry-id')
        self.assertEqual(details.create_vnic_details.subnet_id, DIRECT['subnet'])
        self.assertFalse(details.create_vnic_details.assign_public_ip)
        self.assertEqual(details.source_details.boot_volume_vpus_per_gb, 10)
        self.assertEqual(details.source_details.boot_volume_size_in_gbs, 100)
        self.assertEqual(details.freeform_tags[TAG], 'task-id')

    def test_stack_sdk_request_submits_apply_to_selected_stack(self):
        client = Mock()
        client.create_job.return_value.data = SimpleNamespace(id='test-id')
        oracle = Oracle.__new__(Oracle)
        oracle.config = task_config(STACK)
        oracle.credentials = {}
        oracle.options = {}
        with patch('monitor.oracle.oci.resource_manager.ResourceManagerClient', return_value=client):
            oracle.submit({'id': 'task-id'}, 'retry-id')
        details = client.create_job.call_args.args[0]
        self.assertEqual(details.stack_id, STACK['stack'])
        self.assertEqual(details.operation, 'APPLY')
        self.assertEqual(details.job_operation_details.execution_plan_strategy, 'AUTO_APPROVED')

    def test_stack_summary_only_exports_literal_instance_specs(self):
        data = BytesIO()
        with ZipFile(data, 'w') as archive:
            archive.writestr('example.tf', '''resource "oci_core_instance" "instance" {
    shape = "VM.Standard.A1.Flex"
    memory_in_gbs = 8
    ocpus = 2
    boot_volume_size_in_gbs = 100
    boot_volume_vpus_per_gb = 10
    ssh_authorized_keys = "example text outside of exported fields"
}''')
        self.assertEqual(terraform_specs(data.getvalue()),
                         dict(shape=SHAPE, memory=8, ocpus=2, boot=100, vpu=10))
