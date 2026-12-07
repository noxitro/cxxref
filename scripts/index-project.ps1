# プロジェクトの索引を作る: <Root>\.index\<Name>.tsv(と .tu.tsv / .skip.tsv / .deps.tsv)
# ltidx を最低優先度で実行する。引数を省くとソースのルートだけを尋ねる(ダブルクリック用)。
# compile_commands.json を -Cdb で渡さず、ルートにも無ければ、make-cdb.ps1 で作る(.slnx / .sln / .vcxproj / CMakeLists.txt から)。
# 構成(Debug/Release、プラットフォームなど)ごとに -Name を変えて作ると、ltq と MCP サーバーはすべてをまとめて引く。
# -Update を付けると、前回の後に変わったファイルを読む TU・新しい TU・コマンドの変わった TU だけを解析し直す。
# 作り方を <Name>.tsv.recipe.json に残す。MCP サーバーはそれを使って、ソースが変わると自動で作り直す。
# 索引ができたら、この構成では無効な #if の中を仮に有効にして解析し、差分を <Name>.tsv.alt.tsv に置く(altpass.py。Python が要る)。
[CmdletBinding()]  # 知らない引数をエラーにする(黙って捨てない)
param(
    [string]$Root,                  # ソースのルート(索引のパスの起点。MCP サーバーもここで動かす)
    [string]$Cdb,                   # compile_commands.json のあるフォルダ(省くと、ルートのもの、無ければ作る)
    [string]$Project,               # compile_commands.json を作る元(.slnx / .sln / .vcxproj / CMakeLists.txt)。省くと探す
    [string]$Configuration = 'Debug',
    [string]$Platform = 'x64',
    [string]$CMakeArgs = '',      # CMake の構成に足す引数。複数は空白で区切って 1 つの文字列に(例: "-DA=1 -DB=2")
    [string]$Name = 'index',        # 索引の名前(構成名)。英数字・_・- のみ
    [int]$Jobs = [Math]::Max(1, [int]([Environment]::ProcessorCount / 2)),
    [switch]$Update,                # 前回の索引の後に変わった TU だけを解析し直す(初回は全体を作る)
    [switch]$NoAlt                  # 無効な #if の中の解析(差分パス。altpass.py)をしない
)
$ErrorActionPreference = 'Stop'
# 出力をファイルや別のプロセスへ流すとき(/cxxref-index のログ・MCP サーバーの update.log)は、UTF-8 で色を付けずに書く
# (既定では OEM のコードページ(日本語なら cp932)になり、エラーに色のエスケープが混じる)
if ([Console]::IsOutputRedirected) { [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false); $PSStyle.OutputRendering = 'PlainText' }
if (-not $Root) { $Root = Read-Host 'ソースのルート' }
if ($Name -notmatch '^[A-Za-z0-9_-]+$') { throw "-Name は英数字・_・- のみ: $Name" }
$Root = (Resolve-Path $Root).Path
$madeIndexDir = -not (Test-Path -LiteralPath "$Root\.index")
New-Item -ItemType Directory "$Root\.index" -Force | Out-Null
# 自動の作り直し(mcp\autoupdate.py の work。問い合わせのときと、セッションの始めの確かめから動く)と同じ update.lock を、
# 終わるまで開いたままにする。同じ索引に 2 つの ltidx が同時に書かないように。Windows では開いたファイルを消せないので、
# 消せたロックは持ち主がもういない(消して取り直す)。取れなければ、終了コード 3 で何もせずに終える(/cxxref-index が見る)。
# 消されかけのファイル(ほかのプロセスが開いたまま消した)は、作ろうとするとアクセス拒否になるので、それも取れないに数える
$lockPath = "$Root\.index\update.lock"
$lock = $null
foreach ($try in 1, 2) {
    try { $lock = [IO.File]::Open($lockPath, 'CreateNew', 'Write', 'Read'); break }
    catch [IO.IOException], [UnauthorizedAccessException] {
        if ($try -eq 1) { try { Remove-Item -LiteralPath $lockPath -Force -ErrorAction Stop } catch { } }
    }
}
if (-not $lock) {
    "索引の自動の作り直しが動いています。終わってからやり直してください($lockPath)"
    exit 3
}
$updateStarted = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds() / 1000.0
# ltidx を動かした後は、結果を update.json(自動の作り直しと同じ形)に書いてからロックを返す。問い合わせ(mcp\autoupdate.py の
# refresh)は、ロックが開いている間は作り直しを始めずに update.json を待つので、書かないと待ち時間いっぱい待たせる
function Write-UpdateState([bool]$ok, [string]$message = '') {
    try {
        $state = [ordered]@{ started = $updateStarted; finished = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds() / 1000.0; ok = $ok; message = $message }
        $tmp = "$Root\.index\update.json.ps-$PID.tmp"
        $state | ConvertTo-Json -Compress | Set-Content -LiteralPath $tmp -Encoding utf8NoBOM
        Move-Item -LiteralPath $tmp -Destination "$Root\.index\update.json" -Force
    } catch { }
}
function Close-Lock {
    if ($lock) { $lock.Dispose(); $script:lock = $null }
    Remove-Item -LiteralPath $lockPath -Force -ErrorAction SilentlyContinue
}
# ltidx の前に止まったとき(compile_commands.json や ltidx が無いなど)は、ロックを返し、自分が作った .index を消す
# (空の .index が残ると、/cxxref-index がそこを索引のルートとみなす)。update.json は書かない(自動の作り直しを止めない)
trap {
    Close-Lock
    if ($madeIndexDir) { Remove-Item -LiteralPath "$Root\.index" -Recurse -Force -ErrorAction SilentlyContinue }
    break
}
if (-not $Cdb -and -not $Project -and (Test-Path "$Root\compile_commands.json")) { $Cdb = $Root }
$mk = $null
if (-not $Cdb) {
    # 毎回作り直す(数秒で済み、増えた・消えたソースも拾える)
    $Cdb = "$Root\.index\cdb-$Configuration-$Platform"
    $mk = @{ Root = $Root; Configuration = $Configuration; Platform = $Platform; Out = $Cdb; CMakeArgs = $CMakeArgs }
    if ($Project) { $mk.Project = $Project }
    & (Join-Path $PSScriptRoot 'make-cdb.ps1') @mk
    $mk.Out = (Resolve-Path $Cdb).Path
}
$Cdb = (Resolve-Path $Cdb).Path
if (-not (Test-Path "$Cdb\compile_commands.json")) { throw "compile_commands.json not found in $Cdb" }
# ltidx.exe は、環境変数 LTIDX、このリポジトリでビルドしたもの、配布物を取ってきたもの(get-ltidx)の順に探す(mcp\autoupdate.py と同じ)
$exe = if ($env:LTIDX) { $env:LTIDX } else {
    @((Join-Path $PSScriptRoot '..\indexer\build\ltidx.exe')) +
        @(if ($env:LOCALAPPDATA) { Join-Path $env:LOCALAPPDATA 'cxxref\ltidx\ltidx.exe' }) |
        Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
}
if ($env:LTIDX -and -not (Test-Path -LiteralPath $env:LTIDX)) {
    throw "環境変数 LTIDX の ltidx.exe がありません: $env:LTIDX(LTIDX を直すか消してください)"
}
if (-not $exe) {
    throw "ltidx.exe not found. Run $(Join-Path $PSScriptRoot 'get-ltidx.bat') once (or build it with indexer\build.bat)."
}

# 索引は git に入れない。プロジェクトの .gitignore は書き換えず、.index の中に「全部を無視する」.gitignore を置く
if (-not (Test-Path -LiteralPath "$Root\.index\.gitignore")) {
    [IO.File]::WriteAllText("$Root\.index\.gitignore", "# cxxref の索引(index-project.bat が置いた)。git に入れない`n*`n")
}
$out = "$Root\.index\$Name.tsv"
# MCP サーバーが、ソースの変更を見つけたときに同じやり方で作り直すための記録(mcp\autoupdate.py が読む)。
# makeCdb は compile_commands.json を作ったときの make-cdb.ps1 の引数。手元のものを使ったときは null(作り直さない)
$recipe = [ordered]@{ version = 1; root = $Root; cdb = $Cdb; out = $out; jobs = $Jobs; makeCdb = $mk; alt = -not $NoAlt }
$recipe | ConvertTo-Json -Depth 3 | Set-Content -LiteralPath "$out.recipe.json" -Encoding utf8NoBOM
# 使える Python(登録と差分パスに使う)。名前があっても動かないもの(Microsoft Store へ誘うだけの python.exe など)は除く
$py = $null
foreach ($c in @('python', 'py')) {
    if (-not (Get-Command $c -ErrorAction SilentlyContinue)) { continue }
    try { & $c -I -c 'pass' 2>$null | Out-Null } catch { continue }
    if ($LASTEXITCODE -eq 0) { $py = $c; break }
}
# この PC で作った記録として、指紋をリポジトリの外(%LOCALAPPDATA%\cxxref)に登録する。skill から呼ぶ CLI は、登録した記録の
# 索引だけを自動で作り直す(リポジトリに置かれた記録で ltidx や make-cdb を動かさない)。登録できなければ、そう知らせる
if (-not $py) {
    'Python が見つからないので、この索引を自動更新の対象に登録できませんでした(skill からの呼び出しでは、ソースを変えても作り直しません)'
} else {
    & $py -I (Join-Path $PSScriptRoot '..\mcp\autoupdate.py') --trust $out | Out-Null
    if ($LASTEXITCODE -ne 0) {
        "この索引を自動更新の対象に登録できませんでした(終了コード $LASTEXITCODE。%LOCALAPPDATA%\cxxref に書けるか確かめてください)。skill からの呼び出しでは、ソースを変えても作り直しません"
    }
}
$t0 = Get-Date
$madeIndexDir = $false  # ここからは .index に索引ができうる。途中で止まっても消さない
$ltidxArgs = @('-p', "`"$Cdb`"", '-root', "`"$Root`"", '-o', "`"$out`"", '-j', $Jobs)
if ($Update) {
    if (Test-Path "$out.deps.tsv") { $ltidxArgs += '-update' }
    else { '前回の索引(.deps.tsv 付き)が無いので、全体を作ります' }
}
$p = Start-Process -FilePath (Resolve-Path -LiteralPath $exe).Path -ArgumentList $ltidxArgs `
    -NoNewWindow -PassThru -RedirectStandardError "$Root\.index\$Name.log"
try { $p.PriorityClass = 'Idle' } catch { }  # すぐ終わった(引数の誤りなど)ときは設定できない。終了コードは取れる
$p.WaitForExit()
Get-Content "$Root\.index\$Name.log" | Where-Object { $_ -notmatch '^\[' }  # TU ごとの進み具合を除く
"{0} 秒。索引: {1}" -f [int]((Get-Date) - $t0).TotalSeconds, $out
# ltidx の終了コード: 0 = すべての TU が通った、1 = 解析にエラーのあった TU がある(索引はできている)、それ以外 = 作れなかった
# (2、または STATUS_STACK_OVERFLOW などの異常終了)。このスクリプトは、索引ができたら 0、できなければ 2 で終える(/cxxref-index が見る)
if ($p.ExitCode -eq 1) {
    "解析にエラーのあった TU があります(.index\$Name.tsv.tu.tsv の ok=0)。その TU だけにある参照は索引に入りません"
} elseif ($p.ExitCode -ne 0) {
    "索引を作れませんでした(ltidx の終了コード $($p.ExitCode)。.index\$Name.log を見てください)。前の索引はそのまま残っています"
    Write-UpdateState $false "index-project: ltidx exit $($p.ExitCode)"
    Close-Lock
    exit 2
}
# 差分パス: 無効な #if の中の呼び出しや定義を、索引の差分にする。失敗しても索引はできているので、知らせるだけ
if (-not $NoAlt) {
    if (-not $py) {
        "Python が見つからないので、無効な #if の中の解析(差分パス)を飛ばしました。無効な行は、文字列の一致としてだけ出ます"
    } else {
        $t1 = Get-Date
        # 進み具合を <Name>.tsv.alt.progress に書かせる(/cxxref-index が読んで画面に出す)
        & $py -I (Join-Path $PSScriptRoot 'altpass.py') --index $out --ltidx (Resolve-Path -LiteralPath $exe).Path --progress "$out.alt.progress"
        if ($LASTEXITCODE -ne 0) { "無効な #if の中の解析(差分パス)に失敗しました(終了コード $LASTEXITCODE)。索引はできています" }
        else { "差分パス {0} 秒" -f [int]((Get-Date) - $t1).TotalSeconds }
    }
} else {
    # 前に作った差分は、今の索引と行番号が合わないことがあるので消す(残すと古い行が [inactive] として混ざる)
    foreach ($f in @("$out.alt.tsv", "$out.alt.json", "$out.alt.unbuilt.tsv", "$out.alt.progress")) {
        if (Test-Path -LiteralPath $f) { Remove-Item -LiteralPath $f -Force }
    }
}
Write-UpdateState $true
Close-Lock
exit 0
