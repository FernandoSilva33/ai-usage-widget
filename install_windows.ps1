# Instala o AI Usage Widget no Windows 10/11 (usuario atual, sem admin).
# Uso:  powershell -ExecutionPolicy Bypass -File .\install_windows.ps1
$ErrorActionPreference = "Stop"
$Dir = Split-Path -Parent $MyInvocation.MyCommand.Path
$Script = Join-Path $Dir "ai_usage_widget.py"

$py = Get-Command python -ErrorAction SilentlyContinue
if (-not $py) {
    Write-Host "Python nao encontrado. Instalando via winget..."
    winget install -e --id Python.Python.3.12 --scope user --accept-package-agreements --accept-source-agreements
    $env:Path = [Environment]::GetEnvironmentVariable("Path", "User") + ";" + [Environment]::GetEnvironmentVariable("Path", "Machine")
    $py = Get-Command python -ErrorAction Stop
}

& $py.Source -c "import tkinter" 2>$null
if ($LASTEXITCODE -ne 0) {
    throw "Seu Python nao tem tkinter. Reinstale o Python marcando 'tcl/tk and IDLE'."
}

& $py.Source -c "import PIL" 2>$null
if ($LASTEXITCODE -ne 0) {
    Write-Host "Instalando Pillow..."
    & $py.Source -m pip install --user --upgrade pillow
    & $py.Source -c "from PIL import ImageDraw, ImageFont" 2>$null
    if ($LASTEXITCODE -ne 0) { throw "Falha ao instalar o Pillow neste Python ($($py.Source))." }
}

# Sem -I: o Pillow instalado com --user fica no site-packages do usuario,
# que o modo isolado (-I) ignoraria.
# Registra autostart (HKCU\...\Run) usando pythonw (sem janela de console)
& $py.Source $Script --install-autostart

# Usa o pythonw.exe do MESMO interpretador validado acima (onde o Pillow foi instalado)
$pyw = Join-Path (Split-Path -Parent $py.Source) "pythonw.exe"
if (-not (Test-Path $pyw)) { $pyw = $py.Source }
Start-Process -FilePath $pyw -ArgumentList @("`"$Script`"") -WindowStyle Hidden
Write-Host "Pronto. Clique com o botao direito no widget para opcoes."
