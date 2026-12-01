import base64
import binascii
import re


SHAPE = 'VM.Standard.A1.Flex'


def text(source, field, pattern, label):
    value = source.get(field)
    if not isinstance(value, str) or not re.fullmatch(pattern, value.strip()):
        raise ValueError(f'{label}格式不正确。')
    return value.strip()


def integer(source, field, low, high, label):
    value = source.get(field)
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f'{label}必须是 {low} 至 {high} 之间的整数。')
    return value


def ocid(source, field, resource, label):
    return text(source, field, rf'ocid1\.{resource}\.oc[0-9]+\.[a-z0-9.-]{{10,220}}', label)


def ssh_public_key(source):
    key = text(source, 'ssh', r'(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(?:256|384|521)) [A-Za-z0-9+/=]{20,2000}(?: [^\r\n]{1,100})?', 'SSH 登录公钥')
    algorithm, encoded, *_ = key.split(' ', 2)
    try:
        packed = base64.b64decode(encoded, validate=True)
        size = int.from_bytes(packed[:4], 'big')
        if size != len(algorithm) or packed[4:4+size] != algorithm.encode() or len(packed) <= 4+size:
            raise ValueError
    except (ValueError, binascii.Error) as exc:
        raise ValueError('SSH 登录公钥无效。') from exc
    return f'{algorithm} {encoded}'


def task_config(source):
    mode = source.get('mode')
    if mode not in ('stack', 'direct'):
        raise ValueError('请选择资源栈或直接创建模式。')
    region = text(source, 'region', r'[a-z]{2,8}(?:-[a-z0-9]+){1,5}-[1-9][0-9]?', '区域')
    config = {'mode': mode, 'region': region,
              'interval': integer(source, 'interval', 60, 86400, '重试间隔（秒）')}
    if mode == 'stack':
        stack = ocid(source, 'stack', 'ormstack', '资源栈标识')
        if stack.split('.')[3] != region:
            raise ValueError('资源栈标识中的区域必须与所选区域一致。')
        return dict(config, stack=stack)

    compartment = text(source, 'compartment', r'ocid1\.(?:compartment|tenancy)\.oc[0-9]+\.[a-z0-9.-]{10,220}', '区间标识')
    public_ip = source.get('public_ip', False)
    if type(public_ip) is not bool:
        raise ValueError('公网 IP 选项无效。')
    return dict(config, compartment=compartment,
                subnet=ocid(source, 'subnet', 'subnet', '子网标识'),
                image=ocid(source, 'image', 'image', '镜像标识'),
                ad=text(source, 'ad', r'[A-Za-z0-9][A-Za-z0-9:-]{2,99}', '可用域名称'),
                name=text(source, 'name', r'[A-Za-z0-9][A-Za-z0-9_.-]{0,62}', '实例名称'),
                ssh=ssh_public_key(source), public_ip=public_ip,
                ocpus=integer(source, 'ocpus', 1, 2, '计算核心'),
                memory=integer(source, 'memory', 1, 12, '内存（GB）'),
                boot=integer(source, 'boot', 50, 200, '启动盘（GB）'), vpu=10, shape=SHAPE)


def public_specs(config):
    return {key: config[key] for key in ('shape', 'ocpus', 'memory', 'boot', 'vpu') if key in config}
