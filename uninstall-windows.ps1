#requires -Version 5.1
[CmdletBinding(SupportsShouldProcess = $true, ConfirmImpact = "High")]
param(
    [switch]$PurgeUserData,
    [switch]$PurgeIpas,
    [switch]$PurgeIpaToolData
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$ManagedInstallMarkerName = ".apprestore-managed"
$ManagedInstallMarkerValue = "AppRestore managed installation v1"
$KnownLocalAppData = [Environment]::GetFolderPath(
    [Environment+SpecialFolder]::LocalApplicationData
)
if ([string]::IsNullOrWhiteSpace($KnownLocalAppData)) {
    throw "Windows Known Folder LocalApplicationData недоступен."
}
$KnownLocalAppData = [System.IO.Path]::GetFullPath($KnownLocalAppData)
$InstallRoot = [System.IO.Path]::GetFullPath(
    (Join-Path $KnownLocalAppData "Programs\AppRestore")
)

function Assert-PlainDirectoryTree {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Path
    )

    if (Test-Path -LiteralPath $Path) {
        $Item = Get-Item -LiteralPath $Path -Force
        if (-not $Item.PSIsContainer) {
            throw "Отказ от удаления объекта, который не является каталогом: $Path"
        }
        if (($Item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
            throw "Отказ от удаления ссылки или точки повторной обработки: $Path"
        }
        $NestedReparse = Get-ChildItem `
            -LiteralPath $Path `
            -Force `
            -Recurse `
            -ErrorAction Stop |
            Where-Object {
                ($_.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0
            } |
            Select-Object -First 1
        if ($null -ne $NestedReparse) {
            throw "Отказ: каталог содержит ссылку: $($NestedReparse.FullName)"
        }
    }
}

function Assert-ManagedAppRestoreInstall {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Path
    )

    Assert-PlainDirectoryTree -Path $Path
    $MarkerPath = Join-Path $Path $ManagedInstallMarkerName
    $HasExactMarker = (
        (Test-Path -LiteralPath $MarkerPath -PathType Leaf) -and
        [string]::Equals(
            [System.IO.File]::ReadAllText($MarkerPath),
            $ManagedInstallMarkerValue,
            [System.StringComparison]::Ordinal
        )
    )
    if ($HasExactMarker) {
        return
    }

    $GetSha256 = {
        param([Parameter(Mandatory = $true)][string]$FilePath)

        $Stream = [System.IO.File]::OpenRead($FilePath)
        $Algorithm = [System.Security.Cryptography.SHA256]::Create()
        try {
            return (
                [System.BitConverter]::ToString(
                    $Algorithm.ComputeHash($Stream)
                ).Replace("-", "").ToLowerInvariant()
            )
        }
        finally {
            $Algorithm.Dispose()
            $Stream.Dispose()
        }
    }
    $LegacyV013Hashes = [ordered]@{
        "apprestore.ps1" = "9ee7beff4201448cc44f10cd6a135c4c74bbbc34b5f63e55534e9c562d498d80"
        "uninstall-windows.ps1" = "a0236a380ce568e15603b311b593ba37e7d3674d2750d16b14c2ae1a39d1c5b4"
        "src\apprestore.py" = "2ba4e1da347b33a5a698473f1d961b3dfc4074435eb52dbb41ccf772bf60f33c"
        "src\apprestore_core\__init__.py" = "b04720f00147032b00bc8fb0c1200eccbd5f7c316757d9bba72bc0e10fa2098e"
        "src\pyproject.toml" = "e4df42479fbe74a45a2fcf669828486fd6acf438709971542650ab6346e48936"
    }
    foreach ($LegacyRelativePath in $LegacyV013Hashes.Keys) {
        $LegacyFile = Join-Path $Path $LegacyRelativePath
        if (-not (Test-Path -LiteralPath $LegacyFile -PathType Leaf)) {
            throw "Отказ: $Path не является известной установкой AppRestore v0.1.3."
        }
        $LegacyHash = & $GetSha256 -FilePath $LegacyFile
        if (-not [string]::Equals(
            $LegacyHash,
            $LegacyV013Hashes[$LegacyRelativePath],
            [System.StringComparison]::Ordinal
        )) {
            throw "Отказ: fingerprint AppRestore v0.1.3 не совпал: $LegacyRelativePath"
        }
    }

    $LegacyCommandWrapper = @'
@echo off
setlocal
set "PATH=%~dp0;%PATH%"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
"%~dp0..\.venv\Scripts\apprestore.exe" %*
exit /b %ERRORLEVEL%
'@
    $LegacyCommand = Join-Path $Path "bin\apprestore.cmd"
    if (
        -not (Test-Path -LiteralPath $LegacyCommand -PathType Leaf) -or
        -not [string]::Equals(
            [System.IO.File]::ReadAllText($LegacyCommand),
            $LegacyCommandWrapper,
            [System.StringComparison]::Ordinal
        )
    ) {
        throw "Отказ: launcher AppRestore v0.1.3 не совпал."
    }
    foreach ($LegacyRuntimeFile in @(
        (Join-Path $Path ".venv\Scripts\python.exe"),
        (Join-Path $Path ".venv\Scripts\apprestore.exe"),
        (Join-Path $Path "bin\ipatool.exe")
    )) {
        if (-not (Test-Path -LiteralPath $LegacyRuntimeFile -PathType Leaf)) {
            throw "Отказ: runtime fingerprint AppRestore v0.1.3 неполон."
        }
    }
}

# Never follow a redirected parent, including a junction above the target.
function Assert-PlainParents {
    param([string]$Path)
    $Directory = [System.IO.DirectoryInfo]::new($Path)
    while ($null -ne $Directory) {
        if ($Directory.Exists -and ($Directory.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            throw "Отказ от удаления данных через ссылку или перенаправление."
        }
        $Directory = $Directory.Parent
    }
}

function Remove-AppRestoreData {
    [CmdletBinding(SupportsShouldProcess = $true, ConfirmImpact = "High")]
    param(
        [Parameter(Mandatory = $true)]
        [string]$Path,
        [Parameter(Mandatory = $true)]
        [ValidateSet("AppData", "Cache", "IpaLibrary", "SharedSession", "SharedRuntime", "SharedTransaction")]
        [string]$Group
    )

    # Only fixed, profile-relative locations and known files. Preserve documents
    # in the same folders, even when -Confirm:$false is explicitly requested.
    $Rules = @{
        AppData = @(
            '^(device-accounts\.json|licenses_acquired\.jsonl(\.lock)?|session\.lock)$'
            '^purchases/(purchases-cache\.json|salt)$'
            '^keychains/(active\.txt|\.active-[a-z0-9_-]+)$'
            '^keychains/([0-9a-f]{64}|[^/]*@[^/]*|\.[^/]+-session-[a-z0-9_-]+/(previous|new))/(account|cookies|cookies-v2|kbsync-v1|email\.txt)$'
            '^(purchases/|keychains/)?\.purchases-[a-z0-9_-]+\.tmp$'
        )
        Cache = @(
            '^(known-apps\.json|\.known-apps\.json\.lock|ipa-index\.sqlite3(-shm|-wal|-journal)?|update\.log|apply-update\.ps1)$'
            '^(\.known-apps\.json\.[a-z0-9_]{8}\.tmp|artwork/\.art-[a-z0-9_]{8})$'
            '^artwork/(index(-v2)?\.json|site-[^/]+\.img|round-[a-f0-9]{16}\.png|[a-f0-9]{16}-[^/]+\.(jpg|jpeg|png|webp))$'
            '^staging/install-staging-[a-z0-9_-]+/verified\.ipa$'
        )
        IpaLibrary = @(
            '^[^/]+\.ipa$'
            '^\.apprestore-download-[a-z0-9_]{8}/attempt-[1-9][0-9]*-[a-f0-9]{32}/download\.ipa$'
        )
        SharedSession = @('^(\.ipatool-state-[0-9]+/)?(account|cookies|cookies-v2|kbsync-v1)$')
        SharedTransaction = @('^(previous|new)/(account|cookies|cookies-v2|kbsync-v1)$')
        SharedRuntime = @(
            '^unicorn/[0-9.]+/[a-f0-9]{64}/libunicorn\.dll$'
            '^sap/apple-assets-macos-[a-z0-9-]+/(AppleMediaServices|commerce|adid|CoreFP|CoreFP\.icxs|fairplayd|FairPlayIOKit)$'
        )
    }
    $Descriptions = @{
        AppData = "удалить сохранённые сеансы AppRestore, историю покупок, связи устройств и журнал лицензий"
        Cache = "удалить кэш и служебные данные AppRestore"
        IpaLibrary = "безвозвратно удалить личные файлы IPA из штатной библиотеки"
        SharedSession = "удалить общий локальный сеанс ipatool, включая данные других клиентов"
        SharedTransaction = "удалить временные копии общего сеанса ipatool после прерывания смены аккаунта"
        SharedRuntime = "удалить общий кэш компонентов ipatool"
    }
    Assert-PlainParents -Path $Path
    if (-not (Test-Path -LiteralPath $Path)) { return }
    Assert-PlainDirectoryTree -Path $Path
    $Root = (Get-Item -LiteralPath $Path -Force).FullName
    $Pattern = $Rules[$Group] -join '|'
    $Items = @(Get-ChildItem -LiteralPath $Root -Force -Recurse)
    $Files = @($Items | Where-Object {
        -not $_.PSIsContainer -and
        ($_.FullName.Substring($Root.Length + 1).Replace("\", "/") -match $Pattern)
    })
    $ProfileFolders = @()
    if ($Group -eq "AppData") {
        # Older profiles used the Apple ID as a folder name. Remove only empty
        # matching folders, never the whole tree containing unrelated files.
        $ProfileFolders = @($Items | Where-Object {
            $_.PSIsContainer -and
            ($_.FullName.Substring($Root.Length + 1).Replace("\", "/") -match '^keychains/([0-9a-f]{64}|[^/]*@[^/]*|\.[^/]+-session-[a-z0-9_-]+(/(previous|new))?)$')
        } | Sort-Object -Property FullName -Descending)
    }
    $Target = "$Root ($($Files.Count) файлов)"
    if (($Files.Count -or $ProfileFolders.Count) -and $PSCmdlet.ShouldProcess($Target, $Descriptions[$Group])) {
        Assert-PlainParents -Path $Root
        Assert-PlainDirectoryTree -Path $Root
        foreach ($File in $Files) {
            Remove-Item -LiteralPath $File.FullName -Force -Confirm:$false
            if (Test-Path -LiteralPath $File.FullName) { throw "Не удалось полностью очистить $Root" }
        }
        foreach ($Folder in $ProfileFolders) {
            if (-not (Get-ChildItem -LiteralPath $Folder.FullName -Force)) {
                [System.IO.Directory]::Delete($Folder.FullName, $false)
            }
        }
    }
    if (-not $WhatIfPreference -and (Get-ChildItem -LiteralPath $Root -Force -Recurse -File | Select-Object -First 1)) {
        Write-Warning "В $Root остались файлы. Проверьте их вручную."
    }
}

# End of data cleanup functions.
Assert-PlainParents -Path $InstallRoot
$BinTarget = Join-Path $InstallRoot "bin"
$ProgramExists = Test-Path -LiteralPath $InstallRoot
if ($ProgramExists) {
    Assert-ManagedAppRestoreInstall -Path $InstallRoot
    if (Get-ChildItem -LiteralPath $InstallRoot -Filter "*.ipa" -File -Force -Recurse | Select-Object -First 1) {
        throw "В каталоге программы найдены IPA. Перенесите файлы в безопасную папку перед удалением."
    }
}
$RemoveProgram = $false
$UpdatePath = $false
if ($ProgramExists) {
    $RemoveProgram = $PSCmdlet.ShouldProcess($InstallRoot, "удалить AppRestore")
    $UpdatePath = $RemoveProgram
}
else {
    # После ручного удаления каталога запись PATH очищается отдельным действием.
    $RemoveProgram = $true
    $UpdatePath = $PSCmdlet.ShouldProcess(
        "пользовательский PATH",
        "убрать оставшийся каталог AppRestore\bin"
    )
}

if ($PurgeUserData -or $PurgeIpas -or $PurgeIpaToolData) {
    $KnownProfile = [Environment]::GetFolderPath([Environment+SpecialFolder]::UserProfile)
    if ([string]::IsNullOrWhiteSpace($KnownProfile)) { throw "Не удалось определить профиль пользователя." }
    if (-not $WhatIfPreference -and (Get-Process -Name AppRestore, ipatool -ErrorAction SilentlyContinue)) {
        throw "Перед очисткой завершите все операции и закройте AppRestore и ipatool."
    }
    Write-Warning "Сторонние папки из настроек APPRESTORE_* и XDG_* автоматически не очищаются."
    if ($PurgeUserData) {
        Remove-AppRestoreData -Path (Join-Path $KnownProfile ".apprestore") -Group AppData
        Remove-AppRestoreData -Path (Join-Path $KnownLocalAppData "AppRestore") -Group Cache
    }
    if ($PurgeIpas) {
        Remove-AppRestoreData -Path (Join-Path $KnownProfile "AppRestore\ipas") -Group IpaLibrary
    }
    if ($PurgeIpaToolData) {
        Write-Warning "Очистка ipatool затронет и другие программы. Она не отзывает сеанс на серверах Apple."
        Remove-AppRestoreData -Path (Join-Path $KnownProfile ".ipatool") -Group SharedSession
        Remove-AppRestoreData -Path (Join-Path $KnownLocalAppData "ipatool") -Group SharedRuntime
        # Interrupted switches leave a sibling of .ipatool in the user profile.
        Assert-PlainParents -Path $KnownProfile
        $Transactions = Get-ChildItem -LiteralPath $KnownProfile -Directory -Force -Filter '..ipatool-session-*'
        foreach ($Transaction in $Transactions) {
            if ($Transaction.Name -match '^\.\.ipatool-session-[a-z0-9_]{8}$') {
                Remove-AppRestoreData -Path $Transaction.FullName -Group SharedTransaction
            }
        }
    }
}

$UserPath = [Environment]::GetEnvironmentVariable("Path", "User")
if ($UpdatePath -and $null -ne $UserPath) {
    $BinForComparison = $BinTarget.TrimEnd("\")
    $KeptSegments = @(
        foreach ($Segment in ($UserPath -split ";")) {
            $CleanSegment = $Segment.Trim().Trim('"').TrimEnd("\")
            if (-not [string]::Equals(
                $CleanSegment,
                $BinForComparison,
                [System.StringComparison]::OrdinalIgnoreCase
            )) {
                $Segment
            }
        }
    )
    $UpdatedUserPath = ($KeptSegments -join ";").Trim(";")
    if (-not [string]::Equals(
        $UpdatedUserPath,
        $UserPath,
        [System.StringComparison]::Ordinal
    )) {
        [Environment]::SetEnvironmentVariable("Path", $UpdatedUserPath, "User")
    }
}

if ($ProgramExists -and $RemoveProgram) {
    Remove-Item -LiteralPath $InstallRoot -Recurse -Force
    Write-Host "AppRestore удалён. Откройте новый терминал, чтобы обновился PATH."
}
elseif ($ProgramExists) {
    Write-Host "Удаление AppRestore отменено; запись PATH сохранена."
}
else {
    Write-Host "AppRestore не установлен в $InstallRoot."
}

if (-not $PurgeUserData) {
    Write-Host "Кэш и сохранённые сеансы AppRestore оставлены. Для их удаления используйте -PurgeUserData."
}
if (-not $PurgeIpas) {
    Write-Host "Личные IPA оставлены. Для их удаления используйте -PurgeIpas."
}
if (-not $PurgeIpaToolData) {
    Write-Host "Общий локальный сеанс и кэш ipatool оставлены. Для их удаления используйте -PurgeIpaToolData."
}
