import hmac
from pathlib import Path
import re
import time
from urllib.parse import urlsplit

import oci
from flask import Flask, abort, jsonify, render_template, request

from .config import integer, public_specs, task_config
from .oracle import Oracle, Review
from .store import Conflict


PUBLIC_HEADERS = {
    'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff',
    'Content-Security-Policy': "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'",
    'X-Frame-Options': 'DENY', 'Referrer-Policy': 'no-referrer',
}


def make_app(store, *, user, password, origin, oci_path, profile, oracle_factory=Oracle):
    parsed = urlsplit(origin)
    allowed_local = parsed.scheme == 'http' and parsed.hostname in ('localhost', '127.0.0.1')
    if (not parsed.hostname or (parsed.scheme != 'https' and not allowed_local) or
            parsed.path or parsed.query or parsed.fragment or parsed.username):
        raise ValueError('MONITOR_ORIGIN must be a full HTTPS origin without a trailing slash.')
    if not re.fullmatch(r'[A-Za-z0-9_.-]{1,40}', user) or len(password) < 20:
        raise ValueError('Set a valid MONITOR_USER and random MONITOR_PASSWORD of at least 20 characters.')
    app = Flask(__name__, template_folder=str(Path(__file__).parent / 'templates'))
    app.config.update(MAX_CONTENT_LENGTH=8192)

    @app.before_request
    def authenticate():
        if not request.path.startswith('/manage'):
            return None
        auth = request.authorization
        if not auth or auth.type != 'basic' or not hmac.compare_digest(
                f'{auth.username}:{auth.password}'.encode(), f'{user}:{password}'.encode()):
            return '请登录监控管理台。', 401, {'WWW-Authenticate': 'Basic realm="OCI monitor", charset="UTF-8"'}
        if request.method == 'POST' and (request.headers.get('Origin') != origin or
                                         request.headers.get('X-Monitor-Action') != '1'):
            abort(403)
        return None

    @app.after_request
    def restricted_headers(response):
        response.headers.update(PUBLIC_HEADERS)
        return response

    @app.errorhandler(Conflict)
    @app.errorhandler(ValueError)
    def rejected(error):
        return jsonify(message=str(error)), 409 if isinstance(error, Conflict) else 400

    def payload():
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            raise ValueError('请求格式不正确。')
        return data

    @app.get('/healthz')
    def health():
        return jsonify(status='ok')

    @app.get('/')
    @app.get('/manage/')
    def homepage():
        return render_template('index.html', admin=request.path == '/manage/')

    @app.get('/api/state')
    def state():
        task, log = store.snapshot()
        if not task:
            return jsonify(enabled=False, level='idle', message='等待新建任务。', runtime=None, events=log)
        cfg = task['config']
        now = time.time()
        checking = bool(task['lease'] and task['lease_until'] > now)
        started_at = task.get('started_at')
        runtime = None
        if started_at is not None:
            complete = task['level'] == 'success'
            end = task['updated'] if complete else now
            runtime = dict(started_at=started_at, seconds=max(0, end-started_at), complete=complete)
        return jsonify(enabled=task['enabled'], checking=checking, level=task['level'], message=task['message'],
                       mode=cfg['mode'], specs=public_specs(cfg) or task.get('specs', {}),
                       seconds=cfg['interval'], next=task['next'], updated=task['updated'], runtime=runtime, events=log)

    @app.post('/manage/check')
    def check():
        cfg = task_config(payload())
        try:
            oracle_factory(oci_path, profile, cfg).preflight()
        except Review as error:
            return jsonify(message=str(error)), 400
        except (oci.exceptions.ServiceError, oci.exceptions.RequestException, oci.exceptions.ClientError,
                oci.exceptions.ConfigFileNotFound, OSError, ValueError):
            return jsonify(message='甲骨文只读检查失败，请核对认证、区域、资源权限和网络。'), 400
        return jsonify(message='只读检查通过。')

    @app.post('/manage/task')
    def create():
        store.configure(task_config(payload()))
        return jsonify(message='任务已创建。请点击「启动或继续」开始检查。'), 201

    @app.post('/manage/action')
    def action():
        data = payload()
        operation = data.get('action')
        if operation not in ('resume', 'pause', 'reset', 'run', 'interval'):
            raise ValueError('无法识别操作。')
        seconds = integer(data, 'interval', 60, 86400, '重试间隔（秒）') if operation == 'interval' else None
        return jsonify(message=store.control(operation, seconds))

    return app
