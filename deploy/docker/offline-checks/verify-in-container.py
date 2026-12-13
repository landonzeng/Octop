"""通过 Docker exec 在断网临时容器内校验当前源码镜像，不访问外部网络。"""

import hashlib
import hmac
import importlib
import importlib.metadata
import importlib.util
import io
import subprocess
import sys
import tomllib
import warnings
import json
import os
from pathlib import Path
import secrets
import time
import urllib.request

BASE = "http://127.0.0.1:8088"
METADATA = json.loads(Path('/tmp/octop-metadata.json').read_text(encoding='utf-8'))
# 旧交付包缺失平台字段时沿用 linux/amd64 full；显式字段必须一致。
TARGET_OS = METADATA.get('os', 'linux')
ARCHITECTURE = METADATA.get('architecture', 'amd64')
PLATFORM = METADATA.get('platform', f'{TARGET_OS}/{ARCHITECTURE}')
VARIANT = METADATA.get('variant', 'full')
assert TARGET_OS == 'linux', f'Unsupported OS: {TARGET_OS}'
assert ARCHITECTURE in ('amd64', 'arm64'), f'Unsupported architecture: {ARCHITECTURE}'
assert f'{TARGET_OS}/{ARCHITECTURE}' == PLATFORM, f'Contradictory platform: {PLATFORM}'
assert VARIANT == 'full', f'Unsupported variant: {VARIANT}'


def request_json(path, body=None, token=None, method=None):
    """使用标准库请求本容器 HTTP 接口并返回 JSON。"""
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(BASE + path, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=30) as response:
        assert response.status == 200
        return json.load(response)


# health 与 OpenAPI 从真实运行服务获取，不能仅依据源码推断。
health = request_json("/api/health")
schema = request_json("/api/openapi.json")
exchange = schema["paths"]["/api/auth/external/exchange"]["post"]
response_schema = exchange["responses"]["200"]["content"]["application/json"]["schema"]
response_type = response_schema["$ref"].rsplit("/", 1)[-1]
assert {"login_code", "expires_in"} <= schema["components"]["schemas"][response_type]["properties"].keys()

# 临时管理员及 SSO 配置只存在本次临时数据目录，不接触用户数据。
login = request_json("/api/auth/login", {"username": "admin", "password": os.environ["OCTOP_DEFAULT_PASSWORD"]})
token = login["access_token"]
app_id = "offline-matplotlib-20261127-133951"
secret = secrets.token_urlsafe(32)
request_json("/api/auth/oauth/providers/external", {"enabled": True, "display_name": "Offline validation", "client_id": app_id, "client_secret": secret}, token, "PUT")
username = "offline-matplotlib-20261127-133951-user"
timestamp = int(time.time())
nonce = secrets.token_urlsafe(24)
message = f"{app_id}\n{username}\n{timestamp}\n{nonce}"
signature = hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()
result = request_json("/api/auth/external/exchange", {"app_id": app_id, "username": username, "timestamp": timestamp, "nonce": nonce, "signature": signature})
assert set(result) == {"login_code", "expires_in"}
assert result["login_code"] and result["expires_in"] == 60
session = request_json("/api/auth/oidc/exchange", {"code": result["login_code"]})
assert session["access_token"] and session["user"]["username"] == username

# 核验 Docker 内部编译出的前端路由、静态资源与源代码可编译性。
root = Path("/app/src/octop")
source_state = json.loads(Path("/tmp/octop-source-state.json").read_text())
verified_source = []
for relative, expected_hash in source_state["modified_and_untracked_source_sha256"].items():
    runtime_paths = {'.env.example': '/app/.env.example', 'docker-entrypoint.sh': '/usr/local/bin/docker-entrypoint.sh', 'bake-desktop.sh': '/usr/local/bin/bake-desktop.sh', 'pyproject.toml': '/app/pyproject.toml', 'uv.lock': '/app/uv.lock'}
    if relative.startswith("src/") or relative in runtime_paths:
        source_path = Path(runtime_paths[relative]) if relative in runtime_paths else Path("/app") / relative
        assert hashlib.sha256(source_path.read_bytes()).hexdigest() == expected_hash, relative
        verified_source.append(relative)
assets = list((root / "dashboard/assets").glob("*.js"))
route_files = [p.name for p in assets if "/login/external" in p.read_text(encoding="utf-8")]
assert route_files, "external frontend route missing"
with urllib.request.urlopen(BASE + "/login/external", timeout=30) as response:
    assert response.status == 200 and b"<html" in response.read().lower()
compiled_count = 0
for path in root.rglob("*.py"):
    compile(path.read_bytes(), str(path), "exec")
    compiled_count += 1
for name in ("octop.api.routers.auth_external", "octop.infra.auth.sso.providers.external", "cv2", "fastembed", "huggingface_hub", "mss", "rapidocr", "onnxruntime", "pymupdf"):
    importlib.import_module(name)
components = json.loads(Path("/etc/octop/bundled-components.json").read_text())
assert components.get("desktop") is True
# 与镜像启动集成测试保持一致：标记为浏览器时必须有 Chromium，否则必须有 Firefox。
if components.get("browser") is True:
    browser_paths = ("/usr/bin/chromium", "/usr/bin/chromium-browser")
else:
    assert components.get("browser") is False
    browser_paths = ("/usr/bin/firefox-esr", "/usr/bin/firefox")
assert any(Path(path).is_file() and os.access(path, os.X_OK) for path in browser_paths), browser_paths
# 实际 PATH Python 必须使用应用虚拟环境，并与 full + charts 锁定版本一致。
assert sys.executable == '/app/.venv/bin/python', sys.executable
for filename in ('pyproject.toml', 'uv.lock'):
    assert Path('/app', filename).read_bytes() == Path('/tmp', 'expected-' + filename).read_bytes(), filename
lock = tomllib.loads(Path('/app/uv.lock').read_text())
locked = {item['name']: item['version'] for item in lock['package']}
packages = {d.metadata['Name'].lower().replace('_', '-').replace('.', '-'): d.version for d in importlib.metadata.distributions()}
assert all(locked.get(name) == version for name, version in packages.items()), {name: version for name, version in packages.items() if locked.get(name) != version}
expected = {name: locked[name] for name in ('matplotlib', 'contourpy', 'cycler', 'fonttools', 'kiwisolver')}
assert all(packages[name] == version for name, version in expected.items())
assert importlib.util.find_spec('pynput')
import matplotlib
matplotlib.use('Agg')
from matplotlib import pyplot as plt, font_manager, ft2font
font_path = font_manager.findfont(font_manager.FontProperties(family='Noto Sans CJK SC'), fallback_to_default=False)
font = ft2font.FT2Font(font_path)
assert all(font.get_char_index(ord(char)) for char in '中文图表测试')
with warnings.catch_warnings():
    warnings.simplefilter('error', UserWarning)
    fig, ax = plt.subplots()
    ax.plot([0,1,2], [0,1,4])
    ax.set_title('中文图表测试', fontproperties=font_manager.FontProperties(fname=font_path))
    output = io.BytesIO()
    fig.savefig(output, format='png')
    plt.close(fig)
assert matplotlib.get_backend().lower() == 'agg'
assert len(output.getvalue()) > 100 and output.getvalue().startswith(b'\x89PNG\r\n\x1a\n')
checked = subprocess.run(['uv','pip','check'], capture_output=True, text=True)
assert checked.returncode == 0, checked.stderr
project = tomllib.loads(Path('/app/pyproject.toml').read_text())
assert project['project']['optional-dependencies']['charts'] == ['matplotlib>=3.10,<4']
assert any('matplotlib' in item and 'charts' in item for item in importlib.metadata.requires('octop'))
chart_report = {'python':sys.executable,'matplotlib':matplotlib.__version__,'backend':matplotlib.get_backend(),'png_bytes':len(output.getvalue()),'png_signature':output.getvalue()[:8].hex(),'chinese_font':font_path,'chinese_glyphs':True,'lock_versions_match':True,'charts_extra_metadata':True,'uv_pip_check_exit_code':checked.returncode,'uv_pip_check_output':checked.stdout+checked.stderr,'packages':packages}

print(json.dumps({"charts": chart_report, "health": health, "external_openapi": True, "login_code_response": True, "login_code_expires_in": result["expires_in"], "oidc_exchange": True, "frontend_external_route_assets": route_files, "frontend_external_http": 200, "python_compiled_files": compiled_count, "worktree_backend_files_sha256_verified": verified_source, "full_imports": True, "bundled_components": components, "network": "none", "pull_policy": "never"}, ensure_ascii=False, indent=2))
