from io import BytesIO
import re
import time
import uuid
from zipfile import BadZipFile, ZipFile

import oci


CAPACITY = ('out of host capacity', 'out of capacity', 'insufficient capacity')
ACTIVE_JOBS = ('ACCEPTED', 'IN_PROGRESS', 'CANCELING')
ACTIVE_INSTANCES = ('PROVISIONING', 'STARTING', 'MOVING')
TERMINAL_INSTANCES = ('TERMINATING', 'TERMINATED')
TAG = 'oci-capacity-monitor-task'
SPEC_FIELDS = {'shape': 'shape', 'ocpus': 'ocpus', 'memory_in_gbs': 'memory',
               'boot_volume_size_in_gbs': 'boot', 'boot_volume_vpus_per_gb': 'vpu'}


class Review(Exception):
    pass


def capacity(message):
    return any(word in str(message).lower() for word in CAPACITY)


def page_items(fn, *args, deadline, **kwargs):
    for index, page in enumerate(oci.pagination.list_call_get_all_results_generator(fn, 'response', *args, **kwargs)):
        if time.monotonic() > deadline or index >= 50:
            raise Review('查询范围超出安全上限，本轮已暂停。')
        yield from page.data


def terraform_specs(contents):
    with ZipFile(BytesIO(contents)) as archive:
        files = [info for info in archive.infolist() if info.filename.endswith(('.tf', '.tf.json'))]
        if not files or len(files) > 20 or sum(info.file_size for info in files) > 262144:
            return {}
        source = '\n'.join(archive.read(info).decode() for info in files)
    if len(re.findall(r'(?:resource\s+"oci_core_instance"|"oci_core_instance"\s*:)', source)) != 1:
        return {}
    specs = {}
    for key, label in SPEC_FIELDS.items():
        value = r'"(VM\.[a-zA-Z0-9.]+)"' if key == 'shape' else r'"?(\d{1,4}(?:\.\d{1,2})?)"?'
        found = re.findall(rf'^\s*"?{key}"?\s*[=:]\s*{value}\s*,?\s*$', source, re.M)
        if len(found) == 1:
            specs[label] = found[0] if key == 'shape' else float(found[0])
    return specs


class Oracle:
    def __init__(self, path, profile, config):
        self.config = config
        credentials = oci.config.from_file(path, profile)
        credentials['region'] = config['region']
        self.credentials = credentials
        self.options = {'timeout': (5, 10), 'retry_strategy': oci.retry.NoneRetryStrategy()}
        self.deadline = time.monotonic() + 100

    def pages(self, fn, *args, **kwargs):
        return page_items(fn, *args, deadline=self.deadline, **kwargs)

    def preflight(self):
        cfg = self.config
        if cfg['mode'] == 'stack':
            client = oci.resource_manager.ResourceManagerClient(self.credentials, **self.options)
            client.get_stack(cfg['stack'])
            try:
                with client.get_stack_tf_config(cfg['stack']).data as data:
                    contents = data.raw.read(1048577)
                if len(contents) <= 1048576:
                    return terraform_specs(contents)
            except (BadZipFile, OSError, UnicodeError, oci.exceptions.ServiceError, oci.exceptions.RequestException):
                return {}
        else:
            compute = oci.core.ComputeClient(self.credentials, **self.options)
            network = oci.core.VirtualNetworkClient(self.credentials, **self.options)
            subnet = network.get_subnet(cfg['subnet']).data
            if subnet.availability_domain and subnet.availability_domain != cfg['ad']:
                raise Review('子网所属可用域与配置不一致。')
            if cfg['public_ip'] and subnet.prohibit_public_ip_on_vnic:
                raise Review('此子网不允许为实例分配公网 IP。')
            if not any(shape.shape == cfg['shape'] for shape in self.pages(
                       compute.list_shapes, cfg['compartment'], availability_domain=cfg['ad'], image_id=cfg['image'])):
                raise Review('指定镜像与 A1 形状不兼容，或当前配置无法查看该形状。')

    def inspect(self, task):
        cfg = self.config
        if cfg['mode'] == 'stack':
            client = oci.resource_manager.ResourceManagerClient(self.credentials, **self.options)
            stack = cfg['stack']
            for state in ACTIVE_JOBS:
                active = next(self.pages(client.list_jobs, stack_id=stack, lifecycle_state=state, limit=100), None)
                if active:
                    return 'waiting', '资源栈已有排队或运行中的作业。', None
            resource = task['resource']
            if resource:
                job = client.get_job(resource).data
            else:
                jobs = self.pages(client.list_jobs, stack_id=stack, limit=100,
                                  sort_by='TIMECREATED', sort_order='DESC')
                job = next((job for job in jobs if job.operation == 'APPLY'), None)
            if not job:
                return 'ready', '', None
            if job.lifecycle_state == 'SUCCEEDED':
                return 'success', '甲骨文已确认资源栈应用成功。', job.id
            if job.lifecycle_state in ACTIVE_JOBS:
                return 'waiting', '资源栈作业正在处理。', job.id
            if job.lifecycle_state == 'FAILED':
                logs = self.pages(client.get_job_logs, job.id, limit=100)
                if any(capacity(entry.message) for entry in logs):
                    return 'capacity', '上一次资源栈作业因主机容量不足失败。', job.id
                if task['manual'] and not task['pending']:
                    return 'ready', '', job.id
                return 'blocked', '上一次资源栈作业失败，原因未确认为容量不足。请查阅甲骨文作业日志。', job.id
            if job.lifecycle_state == 'CANCELED' and task['manual'] and not task['pending']:
                return 'ready', '', job.id
            return 'blocked', '资源栈作业已取消或需要人工核对。', job.id

        client = oci.core.ComputeClient(self.credentials, **self.options)
        if task['resource']:
            instance = client.get_instance(task['resource']).data
        else:
            instance = None
            other = False
            for item in self.pages(client.list_instances, cfg['compartment'], display_name=cfg['name'], limit=100):
                if item.lifecycle_state in TERMINAL_INSTANCES:
                    continue
                if (item.freeform_tags or {}).get(TAG) == task['id']:
                    instance = item
                    break
                other = True
            if not instance and other:
                return 'blocked', '区间里已有同名实例。请核对后使用不同名称。', None
        if not instance:
            return 'ready', '', None
        if instance.lifecycle_state == 'RUNNING':
            return 'success', '甲骨文已确认目标实例正在运行。', instance.id
        if instance.lifecycle_state in ACTIVE_INSTANCES:
            return 'waiting', '甲骨文已接收创建请求，实例正在启动。', instance.id
        return 'blocked', '目标实例处于需要核对的状态，请查看甲骨文控制台。', instance.id

    def submit(self, task, token):
        cfg = self.config
        if cfg['mode'] == 'stack':
            client = oci.resource_manager.ResourceManagerClient(self.credentials, **self.options)
            models = oci.resource_manager.models
            details = models.CreateJobDetails(
                stack_id=cfg['stack'], display_name='OCI capacity monitor', operation='APPLY',
                job_operation_details=models.CreateApplyJobOperationDetails(
                    operation='APPLY', execution_plan_strategy='AUTO_APPROVED'))
            return client.create_job(details, opc_retry_token=token).data.id
        client = oci.core.ComputeClient(self.credentials, **self.options)
        models = oci.core.models
        details = models.LaunchInstanceDetails(
            compartment_id=cfg['compartment'], availability_domain=cfg['ad'], display_name=cfg['name'],
            shape=cfg['shape'], shape_config=models.LaunchInstanceShapeConfigDetails(
                ocpus=cfg['ocpus'], memory_in_gbs=cfg['memory']),
            create_vnic_details=models.CreateVnicDetails(subnet_id=cfg['subnet'], assign_public_ip=cfg['public_ip']),
            source_details=models.InstanceSourceViaImageDetails(source_type='image', image_id=cfg['image'],
                boot_volume_size_in_gbs=cfg['boot'], boot_volume_vpus_per_gb=cfg['vpu']),
            metadata={'ssh_authorized_keys': cfg['ssh']}, freeform_tags={TAG: task['id']})
        return client.launch_instance(details, opc_retry_token=token).data.id


def retry_error(error, interval, failures):
    code = str(error.code).lower()
    if capacity(error.message):
        return 'capacity', '目前主机容量不足，等待下一轮重试。', interval
    if error.status == 429 or code == 'toomanyrequests':
        return 'rate', '甲骨文请求限流，已延长等待时间。', max(interval, 1800)
    if error.status == 409:
        return 'routine', '甲骨文返回冲突，下一轮先重新核对。', interval
    if error.status >= 500 or error.status in (408, 425):
        return 'transient', '甲骨文服务暂时异常，已延长等待时间。', max(interval, min(14400, 60 * 2**min(failures, 8)))
    if error.status in (401, 403, 404):
        return 'problem', '甲骨文认证、权限或资源配置需要核对，已暂停。', None
    return 'problem', '甲骨文拒绝当前配置或配额不足，已暂停。', None


def attempt(store, task, path, profile, factory=Oracle):
    cfg = task['config']
    interval = cfg['interval']
    pending = task['pending']
    failures = task['failures'] + 1
    submitting = False

    def finish(level, message, delay=None, kind='routine', **changes):
        store.finish(task, level=level, message=message, delay=delay, kind=kind, changes=changes)

    try:
        client = factory(path, profile, cfg)
        result, message, reference = client.inspect(task)
        if result == 'success':
            return finish('success', message, pending=None, resource=None, failures=0)
        if result == 'waiting':
            return finish('waiting', message, min(60, interval), resource=reference or task['resource'],
                          pending=None if reference else pending, failures=0)
        if result == 'blocked':
            return finish('problem', message, kind='problem', pending=pending, resource=None)
        if result == 'capacity' and task['resource']:
            elapsed = max(0, time.time()-(task.get('submitted') or time.time()))
            return finish('waiting', message, max(15, interval-elapsed), kind='capacity',
                          resource=None, pending=None, submitted=None, failures=0)
        if pending:
            baseline = pending['baseline']
            if reference != baseline and reference:
                if result == 'capacity':
                    return finish('waiting', message, interval, kind='capacity', pending=None, resource=None, failures=0)
                return finish('problem', '上次请求结果需要核对，已暂停。', kind='problem')
            if time.time() - pending['time'] >= 23 * 3600:
                return finish('problem', '上次请求结果仍不明确，已暂停以免重复创建。', kind='problem')
        else:
            specs = client.preflight()
            pending = {'token': str(uuid.uuid4()), 'time': time.time(), 'baseline': reference}
            store.reserve(task, pending, specs if isinstance(specs, dict) else None)
        submitting = True
        resource = client.submit(task, pending['token'])
        if not resource:
            return finish('waiting', '创建请求结果待核对。', interval, failures=failures)
        finish('waiting', '甲骨文已接收创建请求，等待作业结果。', min(60, interval),
               resource=resource, pending=None, submitted=pending['time'], failures=0)
    except oci.exceptions.ServiceError as error:
        kind, message, delay = retry_error(error, interval, failures)
        changes = {'pending': None} if kind == 'capacity' and submitting else {}
        finish('waiting' if kind == 'capacity' else 'problem', message, delay, kind=kind, failures=failures, **changes)
    except Review as error:
        finish('problem', str(error), kind='problem')
    except (oci.exceptions.RequestException, TimeoutError):
        finish('problem', '请求超时或网络异常，下一轮先核对已有资源。', interval, kind='transient', failures=failures)
    except (oci.exceptions.ClientError, oci.exceptions.ConfigFileNotFound, ValueError, OSError):
        finish('problem', '本地甲骨文配置或密钥无法使用，已暂停。', kind='problem')
