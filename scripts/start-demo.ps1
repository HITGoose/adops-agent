param([string]$EnvFile, [string]$ProjectName)

$ErrorActionPreference = 'Stop'
$root = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$envPath = if ($EnvFile) { [IO.Path]::GetFullPath($EnvFile) } else { Join-Path $root '.env' }
$compose = @('compose', '--project-directory', $root, '--env-file', $envPath)
if ($ProjectName) { $compose += @('-p', $ProjectName) }

if (-not (Test-Path -LiteralPath $envPath)) {
    Get-Content -LiteralPath (Join-Path $root '.env.example') | ForEach-Object {
        if ($_ -match '^(MYSQL_PASSWORD|MYSQL_ROOT_PASSWORD|POSTGRES_PASSWORD|JWT_SECRET)=$') {
            $value = [guid]::NewGuid().ToString('N') + [guid]::NewGuid().ToString('N')
            '{0}={1}' -f $Matches[1], $value
        } elseif ($_ -eq 'LLM_BASE_URL=') {
            'LLM_BASE_URL=http://host.docker.internal:11434/v1'
        } elseif ($_ -eq 'LLM_SMALL_MODEL=') {
            'LLM_SMALL_MODEL=qwen2.5:0.5b'
        } elseif ($_ -eq 'LLM_MODEL=') {
            'LLM_MODEL=qwen2.5:7b'
        } else {
            $_
        }
    } | Set-Content -LiteralPath $envPath -Encoding utf8
}

docker @compose up --build --wait
if ($LASTEXITCODE -ne 0) { throw 'Compose 启动失败' }

$passwordLine = Get-Content -LiteralPath $envPath | Where-Object { $_ -match '^MYSQL_ROOT_PASSWORD=' } | Select-Object -First 1
if (-not $passwordLine) { throw '.env 缺少 MYSQL_ROOT_PASSWORD' }
$old = [Environment]::GetEnvironmentVariable('MYSQL_PASSWORD', 'Process')
$env:MYSQL_PASSWORD = $passwordLine.Split('=', 2)[1]
try {
    docker @compose run --rm --no-deps -T -e MYSQL_USER=root -e MYSQL_PASSWORD api python -m scripts.ingest --migrate-only
    if ($LASTEXITCODE -ne 0) { throw '数据库迁移失败' }
} finally {
    [Environment]::SetEnvironmentVariable('MYSQL_PASSWORD', $old, 'Process')
}

docker @compose exec -T api python -m scripts.ingest
if ($LASTEXITCODE -ne 0) { throw '演示政策入库失败' }

foreach ($source in @('education/updates/EDU-ADS-v2.md','retail/updates/RETAIL-ADS-v2.md','beauty/updates/BEAUTY-ADS-v2.md')) {
    docker @compose exec -T api python -m scripts.ingest --publish $source
    if ($LASTEXITCODE -ne 0) { throw "政策发布失败 $source" }
}

docker @compose ps --all
if ($LASTEXITCODE -ne 0) { throw '容器状态查询失败' }
