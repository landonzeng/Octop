# Windows 隔离打包入口；仅在独占构建目录写入中间文件，不安装或启动应用。
[CmdletBinding()]
param(
    [string]$OutputRoot = 'D:\ReleasePackages\Octop\Windows',
    [string]$BuildRoot = $(if (Test-Path 'F:\') { 'F:\Octop-builds' } else { Join-Path $env:TEMP 'Octop-builds' }),
    [string]$CacheSource = '',
    [string]$Timestamp = (Get-Date -Format 'yyyyMMdd-HHmmss-fff'),
    [switch]$DeployPortable,
    [string]$Destination = ''
)
# 已移除公开 Resume 参数：无法证明全部隔离输入和 staging 一致时，参数绑定直接拒绝续建。
# 内部固定为全新构建，保留原有新构建分支，不复用旧 baseline 或同版本产物。
$Resume = $false
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

# 交付脚本默认只校验；显式指定后才展开便携包，拒绝覆盖已有目录及用户数据。
if ($DeployPortable) {
    if (-not $Destination) { throw '请显式指定 -Destination（必须是不存在的新目录）。' }
    if (Test-Path -LiteralPath $Destination) { throw "目标目录已存在：$Destination" }
    # 清单逐行严格校验；只接受根目录普通文件名，任何不完整或歧义输入均拒绝部署。
    $checksums = @(Get-Content -LiteralPath (Join-Path $PSScriptRoot 'SHA256SUMS.txt'))
    if ($checksums.Count -eq 0) { throw '摘要清单为空。' }
    $verified = @{}
    foreach ($line in $checksums) {
        if ($line -cnotmatch '\A([a-fA-F0-9]{64})  ([^\\/:*?"<>|\x00-\x1f]+)\z') { throw "非法摘要行：$line" }
        $expected = $Matches[1]
        $name = $Matches[2]
        if ($name -in @('.', '..') -or $name -ne $name.Trim() -or $name.EndsWith('.') -or $name -match '^(CON|PRN|AUX|NUL|COM[0-9]|LPT[0-9])(\.|$)') { throw "非法文件名：$name" }
        if ($verified.ContainsKey($name)) { throw "重复摘要文件：$name" }
        $file = Get-Item -LiteralPath (Join-Path $PSScriptRoot $name)
        if ($file.PSIsContainer -or ($file.Attributes -band [IO.FileAttributes]::ReparsePoint)) { throw "不是根目录普通文件：$name" }
        if ((Get-FileHash -Algorithm SHA256 -LiteralPath $file.FullName).Hash -ne $expected) { throw "校验失败：$name" }
        $verified[$name] = $expected
    }
    $zip = @(Get-ChildItem -LiteralPath $PSScriptRoot -File -Filter '*.zip')
    $listedZips = @($verified.Keys | Where-Object { $_ -match '\.zip$' })
    if ($zip.Count -ne 1 -or $listedZips.Count -ne 1 -or $zip[0].Name -notlike 'Octop-portable-windows-amd64-*.zip' -or -not $verified.ContainsKey($zip[0].Name) -or -not $verified.ContainsKey('portable-version.json')) { throw '必须包含且校验恰好一个便携 ZIP 与 portable-version.json。' }
    $metadata = Get-Content -LiteralPath (Join-Path $PSScriptRoot 'portable-version.json') -Raw | ConvertFrom-Json
    if ($metadata.sha256 -notmatch '\A[a-fA-F0-9]{64}\z' -or $metadata.sha256 -ne $verified[$zip[0].Name]) { throw 'portable-version.json 的 ZIP 摘要不匹配。' }
    # 先检查全部 ZIP 条目再创建目标目录，拒绝绝对路径、穿越、ADS 和链接。
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $archive = [IO.Compression.ZipFile]::OpenRead($zip[0].FullName)
    try {
        foreach ($entry in $archive.Entries) {
            $entryPath = $entry.FullName.Replace('\', '/')
            if (-not $entryPath -or $entryPath.StartsWith('/') -or $entryPath -match '[:\x00-\x1f]' -or (($entry.ExternalAttributes -shr 16) -band 0xF000) -eq 0xA000) { throw "非法 ZIP 路径：$entryPath" }
            foreach ($part in $entryPath.TrimEnd('/').Split('/')) {
                if (-not $part -or $part -in @('.', '..') -or $part.EndsWith('.') -or $part.EndsWith(' ') -or $part -match '[*?"<>|]|^(CON|PRN|AUX|NUL|COM[0-9]|LPT[0-9])(\.|$)') { throw "非法 ZIP 路径：$entryPath" }
            }
            $target = [IO.Path]::GetFullPath((Join-Path $Destination $entryPath))
            if (-not $target.StartsWith([IO.Path]::GetFullPath($Destination).TrimEnd('\') + '\', [StringComparison]::OrdinalIgnoreCase)) { throw "ZIP 路径越界：$entryPath" }
        }
    } finally { $archive.Dispose() }
    New-Item -ItemType Directory -Path $Destination | Out-Null
    Expand-Archive -LiteralPath $zip[0].FullName -DestinationPath $Destination
    Write-Host "已展开至 $Destination；未启动应用、修改配置或结束进程。请手动运行包内 start.bat。"
    exit 0
}
if (Test-Path (Join-Path $PSScriptRoot 'SHA256SUMS.txt')) {
    Write-Host '部署示例：powershell -File .\package-windows.ps1 -DeployPortable -Destination D:\Apps\Octop-new'
    exit 0
}
if ($Timestamp -notmatch '^\d{8}-\d{6}-\d{3}$') { throw 'Timestamp 必须为 yyyyMMdd-HHmmss-fff。' }
$repo = (Resolve-Path (Join-Path $PSScriptRoot '../../..')).Path
$output = Join-Path $OutputRoot $Timestamp
$work = Join-Path $BuildRoot $Timestamp
foreach ($path in @($output, $work)) {
    $full = [IO.Path]::GetFullPath($path)
    if ($full.StartsWith($repo + '\', [StringComparison]::OrdinalIgnoreCase)) { throw '输出及构建目录必须位于源码仓库外。' }
    if ((Test-Path -LiteralPath $full) -and -not $Resume) { throw "独占目录已存在；已禁用 Resume，请使用新 Timestamp：$full" }
    if ($Resume -and -not (Test-Path -LiteralPath $full -PathType Container)) { throw "续建目录不存在：$full" }
}
New-Item -ItemType Directory -Path $OutputRoot, $BuildRoot -Force | Out-Null
if (-not $Resume) { New-Item -ItemType Directory -Path $output, $work | Out-Null }
Start-Transcript -LiteralPath (Join-Path $output 'build.log') -Append | Out-Null
$originalPath = $env:PATH
$originalTemp = $env:TEMP
$originalTmp = $env:TMP
try {
    $source = Join-Path $work 'source'
    $tools = Join-Path $work 'tools'
    New-Item -ItemType Directory -Path $source, $tools, (Join-Path $work 'temp') -Force | Out-Null
    if ($Resume) {
        # 续建只复用已存在的隔离输入，不回退到下载、安装或重新复制源码。
        foreach ($relative in @('tools/node-v20.20.0-win-x64/node.exe', 'tools/node-v24.13.0-win-x64/node.exe', 'tools/pnpm/node_modules/.bin/pnpm.cmd', 'source/dashboard/node_modules', 'source/desktop/src/node_modules', 'source/src/octop/dashboard/index.html')) {
            if (-not (Test-Path -LiteralPath (Join-Path $work $relative))) { throw "续建输入缺失：$relative" }
        }
    }
    $env:TEMP = Join-Path $work 'temp'
    $env:TMP = $env:TEMP
    $env:npm_config_cache = Join-Path $work 'npm-cache'
    $env:PNPM_HOME = Join-Path $tools 'pnpm'
    $env:UV_CACHE_DIR = Join-Path $work 'uv-cache'
    $env:ELECTRON_CACHE = Join-Path $work 'electron-cache'
    $env:ELECTRON_BUILDER_CACHE = Join-Path $work 'electron-builder-cache'
    $env:GREEN_ROOT = (Join-Path $source 'desktop/portable').Replace('\', '/')
    $env:CI = 'true'
    $env:PYTHONDONTWRITEBYTECODE = '1'
    $env:CSC_IDENTITY_AUTO_DISCOVERY = 'false'
    $env:OCTOP_PLATFORM = 'windows-amd64'
    $env:OCTOP_VERSION = ([regex]::Match((Get-Content (Join-Path $repo 'pyproject.toml') -Raw), '(?m)^version\s*=\s*"([^"]+)"')).Groups[1].Value
    $version = $env:OCTOP_VERSION
    $baseline = @{}
    $files = @(& git -c core.quotepath=false -C $repo ls-files --cached --others --exclude-standard)
    if ($LASTEXITCODE -ne 0) { throw '无法读取当前工作树清单。' }
    & git -C $repo status --porcelain=v1 | Set-Content (Join-Path $output 'git-status-before.txt')
    foreach ($file in $files) {
        $from = Join-Path $repo $file
        if (-not (Test-Path -LiteralPath $from -PathType Leaf)) { continue }
        # 复制与 baseline 共用筛选；Windows 构建不使用 deploy/docker，仅额外排除该目录。
        if ($file -match '^deploy/docker/|(^|/)(release[^/]*|offline-[^/]*|node_modules)(/|$)|\.(tar|zip|exe)$') { continue }
        $baseline[$file] = (Get-FileHash -Algorithm SHA256 -LiteralPath $from).Hash
        if (-not $Resume) {
            $to = Join-Path $source $file
            New-Item -ItemType Directory -Path (Split-Path $to) -Force | Out-Null
            Copy-Item -LiteralPath $from -Destination $to
        }
    }
    $baseline | ConvertTo-Json | Set-Content (Join-Path $output 'source-sha256-before.json')

    # 外部命令均记录实际退出码；测试基线失败保留报告，但不冒充通过。
    function Invoke-BuildCommand([string]$Name, [scriptblock]$Command, [switch]$CaptureExitCode) {
        Write-Host "=== $Name ==="
        $savedPreference = $ErrorActionPreference
        $ErrorActionPreference = 'Continue'
        $global:LASTEXITCODE = $null
        try { & $Command 2>&1 | ForEach-Object { Write-Host $_ }; $code = $LASTEXITCODE }
        finally { $ErrorActionPreference = $savedPreference }
        if ($null -eq $code) { throw "$Name 未返回原生命令退出码。" }
        "$Name=$code" | Add-Content (Join-Path $output 'exit-codes.txt')
        $script:BuildExitCode = $code
        if ($code -ne 0 -and -not $CaptureExitCode) { throw "$Name 失败（退出码 $code）。" }
    }
    # Node 使用官方 HTTPS 下载并校验 SHA256，仅加入当前脚本 PATH，不改全局工具。
    function Get-BuildNode([string]$Version) {
        if ($Resume) { return (Join-Path $tools "node-v$Version-win-x64") }
        $name = "node-v$Version-win-x64.zip"
        $archive = Join-Path $tools $name
        Invoke-WebRequest "https://nodejs.org/dist/v$Version/$name" -OutFile $archive -UseBasicParsing
        $sums = (Invoke-WebRequest "https://nodejs.org/dist/v$Version/SHASUMS256.txt" -UseBasicParsing).Content
        $expected = ([regex]::Match($sums, "(?m)^([a-f0-9]{64})\s+$([regex]::Escape($name))\r?$")).Groups[1].Value
        if (-not $expected -or (Get-FileHash $archive -Algorithm SHA256).Hash -ne $expected) { throw "Node $Version 校验失败。" }
        Expand-Archive $archive -DestinationPath $tools
        return (Join-Path $tools "node-v$Version-win-x64")
    }
    $node20 = Get-BuildNode '20.20.0'
    $node24 = Get-BuildNode '24.13.0'
    $bash = Join-Path $env:ProgramFiles 'Git\bin\bash.exe'
    if (-not (Test-Path $bash)) { throw '需要 Git for Windows Bash。' }
    $dashboard = Join-Path $source 'dashboard'
    $desktop = Join-Path $source 'desktop/src'
    # 缓存仅复制依赖及运行时，不复制旧源码、旧 EXE 或旧 portable ZIP。
    if ($CacheSource -and -not $Resume) {
        foreach ($relative in @('desktop/portable/runtimes', 'desktop/portable/wheels')) {
            $cached = Join-Path $CacheSource $relative
            if (Test-Path $cached) {
                & robocopy $cached (Join-Path $source $relative) /E /NFL /NDL /NJH /NJS /NP /XJ | Out-Null
                if ($LASTEXITCODE -ge 8) { throw "复制缓存失败：$relative" }
            }
        }
    }
    $env:PATH = "$node20;$originalPath"
    Push-Location $dashboard
    try {
        if ($Resume) {
            Invoke-BuildCommand 'dashboard-typecheck' { & node.exe node_modules/typescript/bin/tsc -b }
        } else {
            Invoke-BuildCommand 'dashboard-install' { & npm.cmd ci --no-audit --no-fund }
            Invoke-BuildCommand 'dashboard-typecheck-build' { & npm.cmd run build }
        }
    } finally { Pop-Location }
    $env:PATH = "$node24;$originalPath"
    if (-not $Resume) { Invoke-BuildCommand 'pnpm-tool-install' { & npm.cmd install --prefix (Join-Path $tools 'pnpm') --no-audit --no-fund pnpm@12.15.0 } }
    $env:PATH = "$(Join-Path $tools 'pnpm/node_modules/.bin');$env:PATH"
    Push-Location $desktop
    try {
        if (-not $Resume) { Invoke-BuildCommand 'desktop-install' { & pnpm.cmd install --frozen-lockfile --store-dir (Join-Path $work 'pnpm-store') } }
        Invoke-BuildCommand 'desktop-typecheck' { & pnpm.cmd run typecheck }
        # 当前套件基于 node:test；使用内联报告器产生 Vitest JSON 结构，不改变或安装测试依赖。
        $report = Join-Path $output ('desktop-tests-' + (Get-Date -Format 'yyyyMMdd-HHmmss-fff') + '.json')
        $reporter = @'
export default async function* report(source) {
  const results = new Map();
  let summary;
  for await (const { type, data } of source) {
    if (type === 'test:summary' && !data.file) summary = data;
    if (type !== 'test:pass' && type !== 'test:fail') continue;
    const name = data.file || '<runner>';
    if (!results.has(name)) results.set(name, []);
    results.get(name).push({ fullName: data.name, status: type === 'test:fail' ? 'failed' : data.skip || data.todo ? 'pending' : 'passed', failureMessages: type === 'test:fail' ? [String(data.details?.error?.stack || data.details?.error)] : [] });
  }
  const testResults = [...results].map(([name, assertionResults]) => ({ name, assertionResults }));
  const assertions = testResults.flatMap(x => x.assertionResults);
  yield JSON.stringify({ success: summary?.success === true, complete: !!summary, numTotalTests: assertions.length, numFailedTests: assertions.filter(x => x.status === 'failed').length, testResults });
}
'@
        $reporterUrl = 'data:text/javascript;base64,' + [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($reporter))
        # 只暂存原生退出码；是否放行由完整报告、精确文件及 fullname 白名单共同决定。
        Invoke-BuildCommand 'desktop-tests' {
            & node.exe --experimental-strip-types --import ./scripts/register-extensionless-ts.mjs --test "--test-reporter=$reporterUrl" "--test-reporter-destination=$report" '{main,preload,shared,renderer}/**/*.test.ts' 'scripts/*.test.mjs'
        } -CaptureExitCode
        $testCode = $script:BuildExitCode
        $result = Get-Content -LiteralPath $report -Raw -Encoding UTF8 | ConvertFrom-Json
        $failures = @($result.testResults | ForEach-Object {
            $suite = $_
            foreach ($assertion in $suite.assertionResults) {
                if ($assertion.status -ceq 'failed') { [PSCustomObject]@{ File = $suite.name; FullName = $assertion.fullName } }
            }
        })
        $knownFailures = @('run-dev.sh --help 在进入监督器前就返回 0', 'run-dev.sh --not-a-valid-option 在进入监督器前就返回 2')
        if ($result.complete -ne $true -or $result.numTotalTests -le 0 -or $result.numFailedTests -ne $failures.Count) { throw '桌面测试报告不完整或统计不一致。' }
        if ($testCode -eq 0) {
            if ($failures.Count -ne 0 -or $result.success -ne $true) { throw '桌面测试退出码与报告不一致。' }
        } else {
            if ($testCode -ne 1 -or $failures.Count -ne 2) { throw '桌面测试存在未知失败或执行器异常。' }
            foreach ($failure in $failures) {
                if ([IO.Path]::GetFullPath($failure.File) -cne [IO.Path]::GetFullPath((Join-Path $desktop 'scripts/dev-process.test.mjs')) -or $knownFailures -cnotcontains $failure.FullName) { throw "非白名单桌面测试失败：$($failure.File) / $($failure.FullName)" }
            }
            if (@($failures.FullName | Select-Object -Unique).Count -ne 2) { throw '白名单失败重复或缺失。' }
            Write-Warning "仅允许已确认的两个 Windows dev-process 失败；原始 JSON 报告：$report"
        }
    } finally { Pop-Location }
    Push-Location $source
    try {
        if (-not (Test-Path 'desktop/portable/runtimes/windows-amd64/python.exe')) {
            if ($Resume) { throw '续建缺少便携 Python 运行时。' }
            Invoke-BuildCommand 'portable-bootstrap' { & $bash desktop/portable/bootstrap-runtime.sh windows-amd64 }
        }
        if ($Resume) {
            Invoke-BuildCommand 'portable-build' { & $bash desktop/portable/package.sh windows-amd64 --resume }
        } else {
            Invoke-BuildCommand 'portable-build' { & $bash desktop/portable/package.sh windows-amd64 }
        }
    } finally { Pop-Location }
    $zipName = "Octop-portable-windows-amd64-$version.zip"
    $zip = Join-Path $source "desktop/portable/release/$zipName"
    # 用新便携运行时校验 ZIP CRC、固定图表版本及中文 Agg PNG；缓存写入隔离目录。
    $env:PYTHONPATH = Join-Path $source 'desktop/portable/release/Octop-windows-amd64/packages'
    $env:MPLCONFIGDIR = Join-Path $work 'mpl-cache'
    $env:OCTOP_VERIFY_ZIP = $zip
    $env:OCTOP_VERIFY_PNG = Join-Path $output 'matplotlib-chinese-agg.png'
    $env:OCTOP_VERIFY_LOCK = Join-Path $source 'uv.lock'
    $verify = @'
import os, pathlib, tomllib, warnings, zipfile
# 版本唯一来自本次隔离锁文件，不使用当前仓库或硬编码版本。
with open(os.environ['OCTOP_VERIFY_LOCK'], 'rb') as lock_file:
    locked = {p['version'] for p in tomllib.load(lock_file)['package'] if p['name'] == 'matplotlib'}
if len(locked) != 1:
    raise RuntimeError('隔离 uv.lock 中 matplotlib 版本缺失或不唯一')
expected_matplotlib = locked.pop()
with zipfile.ZipFile(os.environ['OCTOP_VERIFY_ZIP']) as z:
    assert z.testzip() is None, 'ZIP CRC failed'
import matplotlib
assert matplotlib.__version__ == expected_matplotlib, (matplotlib.__version__, expected_matplotlib)
matplotlib.use('Agg')
import matplotlib.pyplot as plt
from matplotlib.font_manager import FontProperties
font = FontProperties(fname=str(pathlib.Path(os.environ['WINDIR']) / 'Fonts' / 'msyh.ttc'))
with warnings.catch_warnings():
    warnings.filterwarnings('error', message='Glyph .* missing')
    fig, ax = plt.subplots()
    ax.plot([1, 2, 3], [2, 4, 3])
    ax.set_title('\u4e2d\u6587\u80fd\u8017\u56fe\u8868', fontproperties=font)
    fig.savefig(os.environ['OCTOP_VERIFY_PNG'])
assert pathlib.Path(os.environ['OCTOP_VERIFY_PNG']).read_bytes().startswith(b'\x89PNG\r\n\x1a\n')
print(f'ZIP CRC OK; matplotlib {expected_matplotlib}; Chinese Agg PNG OK')
'@
    Invoke-BuildCommand 'portable-crc-matplotlib' { & (Join-Path $source 'desktop/portable/release/Octop-windows-amd64/runtime/python.exe') -c $verify }
    Remove-Item Env:PYTHONPATH
    $hash = (Get-FileHash $zip -Algorithm SHA256).Hash.ToLowerInvariant()
    $resources = Join-Path $desktop 'resources/portable'
    New-Item -ItemType Directory -Path $resources -Force | Out-Null
    Copy-Item $zip $resources
    @{ version = $version; sha256 = $hash } | ConvertTo-Json -Compress | Set-Content (Join-Path $resources 'portable-version.json') -Encoding Ascii
    Push-Location $desktop
    try {
        Invoke-BuildCommand 'electron-build' { & pnpm.cmd run build }
        Invoke-BuildCommand 'electron-nsis' { & pnpm.cmd exec electron-builder --config electron-builder.config.ts --win --x64 --publish never }
    } finally { Pop-Location }
    # electron-builder 的解包目录必须携带同一份新 ZIP，供后续 NSIS 静态提取复核。
    $embedded = Join-Path $desktop "release/win-unpacked/resources/portable/$zipName"
    if ((Get-FileHash $embedded -Algorithm SHA256).Hash.ToLowerInvariant() -ne $hash) { throw 'Electron 内嵌 ZIP 不匹配。' }
    # 直接静态检查最终 NSIS，而非信任 win-unpacked；只运行 7z，不执行安装器。
    $env:OCTOP_VERIFY_EXE = Join-Path $desktop "release/Octop-desktop-windows-amd64-$version.exe"
    $env:OCTOP_VERIFY_7Z = Join-Path $desktop 'node_modules/electron-winstaller/vendor/7z.exe'
    $env:OCTOP_VERIFY_MANIFEST = Join-Path $resources 'portable-version.json'
    $env:OCTOP_VERIFY_TEMP = Join-Path $work 'temp/final-exe-verification'
    $env:OCTOP_VERIFY_REPORT = Join-Path $output 'final-exe-verification.json'
    $verifyFinalExe = @'
import hashlib, json, os, pathlib, subprocess

# 分块读写大型负载；路径均由本次构建入口显式传入。
def digest(path):
    """流式计算文件摘要。"""
    result = hashlib.sha256()
    with path.open('rb') as stream:
        while chunk := stream.read(1024 * 1024):
            result.update(chunk)
    return result.hexdigest()

exe = pathlib.Path(os.environ['OCTOP_VERIFY_EXE'])
portable = pathlib.Path(os.environ['OCTOP_VERIFY_ZIP'])
manifest = pathlib.Path(os.environ['OCTOP_VERIFY_MANIFEST'])
tool = os.environ['OCTOP_VERIFY_7Z']
temp = pathlib.Path(os.environ['OCTOP_VERIFY_TEMP'])
temp.mkdir(parents=True, exist_ok=False)
report = {'status': 'failed', 'installer_executed': False, 'commands': []}

def command(arguments, destination=None):
    """记录真实退出码；二进制 stdout 直接写文件，禁止 PowerShell 文本转码。"""
    args = [tool, *map(str, arguments)]
    record = {'argv': args}
    report['commands'].append(record)
    log = temp / f'command-{len(report["commands"])}.log'
    with log.open('wb') as errors:
        if destination is None:
            result = subprocess.run(args, stdout=subprocess.PIPE, stderr=errors, timeout=600)
            record['exit_code'] = result.returncode
            text = result.stdout.decode('utf-8', errors='replace')
        else:
            with destination.open('wb') as output:
                process = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=errors)
                with process.stdout:
                    while chunk := process.stdout.read(1024 * 1024):
                        output.write(chunk)
                record['exit_code'] = process.wait(timeout=600)
            text = ''
    record['stderr_log'] = str(log)
    if record['exit_code'] != 0:
        raise RuntimeError(f'7z 命令失败：{record}')
    return text

def member(archive, expected):
    """只接受唯一且精确匹配的真实归档路径。"""
    listing = command(['l', '-slt', archive])
    found = [line[7:] for line in listing.splitlines() if line.startswith('Path = ') and line[7:].replace('\\', '/') == expected]
    if len(found) != 1:
        raise RuntimeError(f'归档条目缺失或重复：{expected}: {found}')
    return found[0]

try:
    report['exe'] = str(exe)
    report['exe_sha256'] = digest(exe)
    report['zip_sha256'] = digest(portable)
    command(['t', exe])
    app = temp / 'app-64.7z'
    command(['x', '-so', '-bd', exe, member(exe, '$PLUGINSDIR/app-64.7z')], app)
    command(['t', app])
    embedded = temp / 'embedded-portable.zip'
    command(['x', '-so', '-bd', app, member(app, 'resources/portable/' + portable.name)], embedded)
    embedded_manifest = temp / 'portable-version.json'
    command(['x', '-so', '-bd', app, member(app, 'resources/portable/portable-version.json')], embedded_manifest)
    expected = json.loads(manifest.read_text(encoding='utf-8-sig'))
    actual = json.loads(embedded_manifest.read_text(encoding='utf-8-sig'))
    if digest(embedded) != report['zip_sha256'] or actual != expected or actual.get('sha256') != report['zip_sha256']:
        raise RuntimeError('最终 EXE 内嵌 ZIP 或版本清单与新 ZIP 不一致')
    command(['t', embedded])
    if digest(exe) != report['exe_sha256']:
        raise RuntimeError('验证期间最终 EXE 发生变化')
    report.update(status='passed', manifest=actual, embedded_zip_sha256=digest(embedded))
except Exception as error:
    report['error'] = str(error)
    raise
finally:
    pathlib.Path(os.environ['OCTOP_VERIFY_REPORT']).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
'@
    Invoke-BuildCommand 'final-exe-static-verification' { & (Join-Path $source 'desktop/portable/release/Octop-windows-amd64/runtime/python.exe') -c $verifyFinalExe }
    Copy-Item $zip $output
    Copy-Item (Join-Path $resources 'portable-version.json') $output
    Copy-Item (Join-Path $desktop "release/Octop-desktop-windows-amd64-$version.exe") $output
    Copy-Item (Join-Path $source 'desktop/src/scripts/package-windows.ps1') (Join-Path $output 'package-windows.ps1')
    # 同版本缓存仅由版本号判断，不擅自删除；安装器应在用户确认后单独运行。
    'Same-version first-launch portable cache may be reused. NSIS refreshes installer-owned resources/sidecar. No installer was executed.' | Set-Content (Join-Path $output 'installation-warning.txt')
    $changed = @($baseline.Keys | Where-Object { -not (Test-Path -LiteralPath (Join-Path $repo $_) -PathType Leaf) -or (Get-FileHash -Algorithm SHA256 -LiteralPath (Join-Path $repo $_)).Hash -ne $baseline[$_] })
    $changed | Set-Content (Join-Path $output 'source-changed-during-build.txt')
    if ($changed.Count -gt 0) { throw '构建期间源码摘要发生变化，拒绝生成交付清单。' }
    & git -C $repo status --porcelain=v1 | Set-Content (Join-Path $output 'git-status-after.txt')
    Write-Host "交付目录：$output"
    Write-Host "隔离构建目录：$work"
} finally {
    $env:PATH = $originalPath
    $env:TEMP = $originalTemp
    $env:TMP = $originalTmp
    Stop-Transcript | Out-Null
}
# 仅成功构建到达此处；报告与 Transcript 全部关闭后，最后覆盖全部交付普通文件摘要。
Get-ChildItem -LiteralPath $output -File | Where-Object { $_.Name -ne 'SHA256SUMS.txt' -and -not ($_.Attributes -band [IO.FileAttributes]::ReparsePoint) } | Sort-Object Name | ForEach-Object {
    "$((Get-FileHash -LiteralPath $_.FullName -Algorithm SHA256).Hash.ToLowerInvariant())  $($_.Name)"
} | Set-Content -LiteralPath (Join-Path $output 'SHA256SUMS.txt') -Encoding Ascii
