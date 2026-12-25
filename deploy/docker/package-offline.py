"""离线交付入口：外部独占目录、当前源码派生构建及完整校验，不修改工作区产物。"""
import argparse
import datetime
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tomllib

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = Path(__file__).resolve().parent


def digest(path):
    """流式计算完整文件摘要。"""
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def write_json(path, value):
    """写入 UTF-8 验证元数据。"""
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8', newline='\n')


def main():
    """准备、构建、导出并验证本轮独立交付；任何失败均保留现场且返回非零。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output-root', default='D:/ReleasePackages/Octop/Linux' if os.name == 'nt' else None)
    parser.add_argument('--base-image', help='可选本地派生基础镜像；省略时使用仓库 Dockerfile 构建 full')
    # 目标架构贯穿构建、归档、安装与运行验证；兼容原 amd64 默认行为。
    parser.add_argument('--arch', choices=('amd64', 'arm64'), default='amd64', help='离线镜像目标架构（默认 amd64）')
    args = parser.parse_args()
    platform = f'linux/{args.arch}'
    if not args.output_root:
        parser.error('非 Windows 平台请显式传入 --output-root')
    output_root = args.output_root
    if os.name == 'nt' and output_root.startswith('/d/'):
        output_root = 'D:/' + output_root[3:]
    stamp = datetime.datetime.now().strftime('%Y%m%d-%H%M%S-%f')
    directory = Path(output_root).resolve() / stamp
    if directory.is_relative_to(ROOT):
        parser.error('交付目录必须位于仓库外部')
    directory.mkdir(parents=True, exist_ok=False)
    version = tomllib.loads((ROOT / 'pyproject.toml').read_text(encoding='utf-8'))['project']['version'].replace('.post', '.')
    lock = tomllib.loads((ROOT / 'uv.lock').read_text(encoding='utf-8'))
    matplotlib_version = next(item['version'] for item in lock['package'] if item['name'] == 'matplotlib')
    tag = f'octop:{version}-full-{args.arch}-{stamp}'
    archive = f'octop-{version}-full-{args.arch}-matplotlib.tar'
    # 在镜像检查前写入目标平台，失败现场也保留预期架构。
    metadata = {'image_tag': tag, 'archive': archive, 'os': 'linux', 'architecture': args.arch, 'platform': platform, 'variant': 'full'}
    write_json(directory / 'metadata.json', metadata)
    commands = []

    def run(name, command, cwd=ROOT, env=None):
        """执行命令并即时记录退出码和独立日志。"""
        print(name + ': ' + ' '.join(map(str, command)), flush=True)
        with (directory / (name + '.log')).open('w', encoding='utf-8') as log:
            result = subprocess.run(list(map(str, command)), cwd=cwd, stdout=log, stderr=subprocess.STDOUT, env=env)
        commands.append({'name': name, 'command': list(map(str, command)), 'cwd': str(cwd), 'exit_code': result.returncode})
        write_json(directory / 'commands.json', commands)
        if result.returncode:
            raise RuntimeError(f'{name} exited {result.returncode}; see {directory / (name + ".log")}')

    def output(*command):
        """读取本地状态，不向日志输出凭据。"""
        return subprocess.check_output(command, cwd=ROOT, encoding='utf-8').strip()

    status = output('git', 'status', '--short')
    tracked = subprocess.check_output(['git', 'ls-files', '-z'], cwd=ROOT).decode().split('\0')
    hashes = {name: digest(ROOT / name) for name in tracked if (ROOT / name).is_file()}
    # 只有显式指定基础镜像才派生；FROM 固定不可变 ID，避免本地标签漂移。
    base = json.loads(output('docker', 'image', 'inspect', args.base_image))[0] if args.base_image else None
    if base and (base['Os'] != 'linux' or base['Architecture'] != args.arch):
        raise RuntimeError(f'基础镜像平台必须为 {platform}，实际为 {base["Os"]}/{base["Architecture"]}')
    context = directory / 'build-artifacts' / 'build-context'
    context.mkdir(parents=True)
    (context / '.dockerignore').write_text('dashboard/\n' if base else 'dashboard/node_modules/\ndashboard/dist/\n', encoding='utf-8', newline='\n')
    ignore = shutil.ignore_patterns('node_modules', '__pycache__', '*.pyc', '.git', 'dashboard', 'dist', 'release-*')
    shutil.copytree(ROOT / 'src', context / 'src', ignore=ignore)
    shutil.copytree(ROOT / 'dashboard', context / 'dashboard', ignore=shutil.ignore_patterns('node_modules', 'dist', '.vite', 'coverage'))
    for name in ('pyproject.toml', 'uv.lock', 'README.md', 'LICENSE'):
        shutil.copyfile(ROOT / name, context / name)
    runtime_files = {'.env.example': '.env.example', 'docker-entrypoint.sh': 'deploy/docker/docker-entrypoint.sh', 'bake-desktop.sh': 'deploy/docker/bake-desktop.sh'}
    for target, source in runtime_files.items():
        (context / target).write_text((ROOT / source).read_text(encoding='utf-8'), encoding='utf-8', newline='\n')
    source_hashes = {p.relative_to(context).as_posix(): digest(p) for p in (context / 'src').rglob('*') if p.is_file()}
    source_hashes.update({p.relative_to(context).as_posix(): digest(p) for p in (context / 'dashboard').rglob('*') if p.is_file()})
    source_hashes.update({name: digest(context / name) for name in (*runtime_files, 'pyproject.toml', 'uv.lock')})
    state = {'git_head': output('git', 'rev-parse', 'HEAD'), 'git_status_before': status.splitlines(), 'all_tracked_and_business_sha256': hashes, 'modified_and_untracked_source_sha256': source_hashes}
    write_json(directory / 'source-state.json', state)
    write_json(directory / 'resources-before.json', {key: output('docker', *value).splitlines() for key, value in {'containers': ['ps', '-aq'], 'volumes': ['volume', 'ls', '-q'], 'images': ['image', 'ls', '--no-trunc', '--format', '{{.Repository}}:{{.Tag}} {{.ID}}']}.items()})
    environment = dict(os.environ, NODE_OPTIONS='--max-old-space-size=4096', NODE_ENV='production')
    npm = shutil.which('npm.cmd' if os.name == 'nt' else 'npm')
    if base:
        run('dashboard-install', [npm, 'ci', '--include=dev', '--no-audit'], context / 'dashboard', environment)
        run('dashboard-build', [npm, 'run', 'build:docker'], context / 'dashboard', environment)
        # 仅删除本轮独占上下文里的 npm 临时依赖，避免交付历史或宿主模块。
        shutil.rmtree(context / 'dashboard' / 'node_modules')
    dockerfile = f'''# 当前源码派生镜像：保留 full 基础环境，替换全部业务及本轮前端产物。
FROM {base['Id'] if base else ''}
WORKDIR /app
COPY pyproject.toml uv.lock README.md LICENSE /app/
RUN rm -rf /app/src
COPY src/ /app/src/
COPY .env.example /app/.env.example
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
COPY bake-desktop.sh /usr/local/bin/bake-desktop.sh
RUN chmod +x /usr/local/bin/docker-entrypoint.sh /usr/local/bin/bake-desktop.sh
RUN UV_NATIVE_TLS=true uv sync --frozen --no-dev --extra browser --extra desktop --extra local-embedding --extra knowledge-ocr --extra charts && uv pip check
RUN python -c "import matplotlib; assert matplotlib.__version__ == '{matplotlib_version}'"
'''
    if not base:
        # 默认复用仓库多阶段构建约定，完整构建前端和 full 依赖，不依赖现场业务镜像。
        dockerfile = (SCRIPTS / 'Dockerfile').read_text(encoding='utf-8')
        for name in ('docker-entrypoint.sh', 'bake-desktop.sh'):
            target = context / 'deploy' / 'docker' / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(context / name, target)
    (context / 'Dockerfile').write_text(dockerfile, encoding='utf-8', newline='\n')
    run('build', ['docker', 'build', '--pull=false', '--platform', platform, '--build-arg', 'OCTOP_IMAGE_VARIANT=full', '-t', tag, '-f', context / 'Dockerfile', context])
    metadata = {**metadata, 'image_tag': tag, 'archive': archive, 'version': version, 'matplotlib_version': matplotlib_version, 'build_context': 'build-artifacts/build-context', 'build_method': 'derived-image' if base else 'repository-dockerfile-full', 'base_image': args.base_image, 'base_image_id': base['Id'] if base else None, 'source_state': 'source-state.json', 'verification_run': stamp}
    write_json(directory / 'metadata.json', metadata)
    template = (SCRIPTS / 'install-offline.sh').read_text(encoding='utf-8')
    (directory / 'install.sh').write_text(template.replace('@IMAGE_TAG@', tag).replace('@IMAGE_ARCHIVE@', archive).replace('@IMAGE_PLATFORM@', platform).replace('@RUN_ID@', stamp), encoding='utf-8', newline='\n')
    for name in ('verify-runtime.py', 'verify-in-container.py', 'verify-archive.py', 'verify-installer-fix.py'):
        text = (SCRIPTS / 'offline-checks' / name).read_text(encoding='utf-8')
        (directory / name).write_text(text, encoding='utf-8', newline='\n')
    # 独立离线 Compose 与无凭据变量文件随包交付，并纳入最终校验清单。
    shutil.copyfile(SCRIPTS / 'docker-compose.offline.yml', directory / 'docker-compose.yml')
    (directory / '.env').write_text(
        '# 升级时保留原 .env 的数据目录、端口和监听地址，不要盲目覆盖；一起核对并更新镜像标签和平台。\n'
        '# 此文件仅含 Compose 部署参数，不存放密钥或密码。\n'
        f'OCTOP_IMAGE={tag}\n'
        f'OCTOP_PLATFORM={platform}\n'
        'OCTOP_DATA_DIR=/data/octopData\n'
        'OCTOP_HOST_PORT=8088\n'
        'OCTOP_LISTEN_ADDRESS=0.0.0.0\n',
        encoding='utf-8', newline='\n',
    )
    run('save', ['docker', 'save', '--output', directory / archive, tag])
    run('load', ['docker', 'load', '--input', directory / archive])
    run('archive', [sys.executable, directory / 'verify-archive.py'])
    bash = r'C:\Program Files\Git\bin\bash.exe' if os.name == 'nt' else shutil.which('bash')
    run('installer-syntax', [bash, '-n', directory / 'install.sh'])
    run('installer-stub', [sys.executable, directory / 'verify-installer-fix.py'])
    run('runtime', [sys.executable, directory / 'verify-runtime.py'])
    changed = [name for name, value in hashes.items() if not (ROOT / name).is_file() or digest(ROOT / name) != value]
    write_json(directory / 'worktree-protection.json', {'changed_since_snapshot': changed, 'git_status_after': output('git', 'status', '--short').splitlines(), 'note': '并行桌面代理的修改需由主代理核对；本入口不写回业务源码'})
    # 最后生成校验清单；此后不再改写任何被列出的文件。
    files = sorted(p for p in directory.rglob('*') if p.is_file() and not {'build-artifacts', 'node_modules'}.intersection(p.relative_to(directory).parts) and p != directory / 'checksums.sha256')
    (directory / 'checksums.sha256').write_text(''.join(f'{digest(p)}  {p.relative_to(directory).as_posix()}\n' for p in files), encoding='utf-8', newline='\n')
    checked = subprocess.run([bash, '-c', 'sha256sum --check --strict checksums.sha256'], cwd=directory, capture_output=True, text=True, encoding='utf-8')
    if checked.returncode:
        raise RuntimeError('最终全文件校验失败: ' + checked.stderr)
    print(f'FINAL_CHECKSUM_EXIT={checked.returncode}; FILES={len(files)}', flush=True)
    print('DELIVERY=' + str(directory), flush=True)


if __name__ == '__main__':
    main()
