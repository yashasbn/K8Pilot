# run.ps1 - Task Runner for K8Pilot on Windows
param(
    [Parameter(Position=0, Mandatory=$false)]
    [string]$Command = "help",

    [Parameter(Position=1, ValueFromRemainingArguments=$true)]
    [string[]]$ArgsList
)

$ErrorActionPreference = "Stop"

# Helper print functions
function Write-Header($msg) {
    Write-Host "`n=== $msg ===" -ForegroundColor Cyan
}

function Write-Success($msg) {
    Write-Host "[OK] $msg" -ForegroundColor Green
}

function Write-Info($msg) {
    Write-Host "     $msg" -ForegroundColor DarkGray
}

function Write-ErrorMsg($msg) {
    Write-Host "[ERROR] $msg" -ForegroundColor Red
}

function Check-Admin {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = New-Object Security.Principal.WindowsPrincipal($identity)
    return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

function Setup-Target {
    Write-Header "K8Pilot Environment Setup for Windows"
    if (-not (Check-Admin)) {
        Write-Warning "Setup requires Administrator privileges to install software via Chocolatey."
        $response = Read-Host "Would you like to relaunch this setup in an elevated PowerShell session? [Y/N]"
        if ($response -eq 'Y' -or $response -eq 'y') {
            Write-Host "Relaunching setup as Administrator..."
            Start-Process powershell -Verb RunAs -ArgumentList "-NoExit -ExecutionPolicy Bypass -File `"$PSCommandPath`" setup"
            exit
        } else {
            Write-ErrorMsg "Administrative privileges are required. Exiting setup."
            exit 1
        }
    }
    
    # Check for Chocolatey
    Write-Info "Checking if Chocolatey is installed..."
    $chocoPath = Get-Command choco -ErrorAction SilentlyContinue
    if (-not $chocoPath) {
        Write-Warning "Chocolatey (choco) not found in PATH."
        Write-Host "To install Chocolatey, open an Administrative PowerShell and run:" -ForegroundColor Yellow
        Write-Host "Set-ExecutionPolicy Bypass -Scope Process -Force; [System.Net.ServicePointManager]::SecurityProtocol = [System.Net.ServicePointManager]::SecurityProtocol -bor 3072; iex ((New-Object System.Net.WebClient).DownloadString('https://community.chocolatey.org/install.ps1'))" -ForegroundColor White
        Write-Host "Once Chocolatey is installed, please run: .\run.ps1 setup" -ForegroundColor Yellow
        exit 1
    }
    Write-Success "Chocolatey is installed."

    # Define required packages and their registry/choco check names
    $packages = @(
        @{ Name = "python3"; Command = "python"; ChocoName = "python3" },
        @{ Name = "nodejs"; Command = "node"; ChocoName = "nodejs" },
        @{ Name = "docker-desktop"; Command = "docker"; ChocoName = "docker-desktop" },
        @{ Name = "minikube"; Command = "minikube"; ChocoName = "minikube" },
        @{ Name = "kubernetes-cli"; Command = "kubectl"; ChocoName = "kubernetes-cli" },
        @{ Name = "kubernetes-helm"; Command = "helm"; ChocoName = "kubernetes-helm" }
    )

    foreach ($pkg in $packages) {
        Write-Info "Checking for $($pkg.Name)..."
        $cmdCheck = Get-Command $pkg.Command -ErrorAction SilentlyContinue
        if ($cmdCheck) {
            Write-Success "$($pkg.Name) is already installed."
        } else {
            Write-Host "$($pkg.Name) is missing. Installing via Chocolatey..." -ForegroundColor Yellow
            try {
                choco install -y $($pkg.ChocoName)
                # Refresh environment path in case it was just installed
                $env:Path = [System.Environment]::GetEnvironmentVariable("Path", "Machine") + ";" + [System.Environment]::GetEnvironmentVariable("Path", "User")
                Write-Success "$($pkg.Name) installed successfully."
            } catch {
                Write-ErrorMsg "Failed to install $($pkg.Name). Please try running 'choco install $($pkg.ChocoName)' manually."
            }
        }
    }
    
    Write-Success "Prerequisites check and installation completed."
    Write-Host "Note: You may need to restart your terminal or computer for some changes/PATH environments to take effect." -ForegroundColor Cyan
    Write-Host "Next step: Start Docker Desktop, then run '.\run.ps1 cluster-up'" -ForegroundColor Yellow
}

# Functions for targets
function Help-Target {
    Write-Host "K8Pilot Task Runner (Windows PowerShell)" -ForegroundColor Cyan
    Write-Host "Usage: .\run.ps1 <command> [args]" -ForegroundColor White
    Write-Host ""
    Write-Host "Available commands:" -ForegroundColor White
    Write-Host "  setup             Check and install all Windows dependencies using Chocolatey"
    Write-Host "  cluster-up        Create and start minikube cluster with 'K8Pilot' profile"
    Write-Host "  cluster-down      Stop and delete minikube cluster"
    Write-Host "  infra-up          Start local PostgreSQL, Redis, and Ollama containers"
    Write-Host "  infra-down        Stop the Docker Compose stack"
    Write-Host "  monitoring        Install Prometheus + Grafana stack inside the cluster"
    Write-Host "  logs              Install Loki log aggregation inside the cluster"
    Write-Host "  port-forward      Port-forward Grafana (3000) and Prometheus (9090)"
    Write-Host "  backend           Install dependencies and run FastAPI backend locally"
    Write-Host "  frontend          Install dependencies and run Vite frontend locally"
    Write-Host "  dev               Start the full local stack with its Minikube cluster"
    Write-Host "  deploy-sample     Deploy sample applications to test metrics"
    Write-Host "  tunnel            Run minikube tunnel (allows LoadBalancer access)"
    Write-Host "  dashboard         Open minikube Kubernetes dashboard"
    Write-Host "  clean             Full cleanup (cluster-down and infra-down)"
    Write-Host "  setup-dev         Create backend\.venv and install backend + frontend dev dependencies"
    Write-Host "  lint              Lint backend (ruff) and frontend (eslint)"
    Write-Host "  typecheck         Type-check backend (mypy) and frontend (tsc)"
    Write-Host "  test              Run backend (unittest + coverage) and frontend (vitest) tests"
    Write-Host "  check             Run every check CI runs"
    Write-Host "  eval [args]       Run the SRE eval scenarios against the cluster (e.g. eval --llm)"
}

function ClusterUp-Target {
    Write-Header "Starting Minikube Cluster"
    minikube start --profile K8Pilot --driver docker --addons metrics-server --apiserver-port=8443
    if ($LASTEXITCODE -ne 0) { throw "Minikube failed to start (exit $LASTEXITCODE)." }
    Write-Success "Minikube cluster 'K8Pilot' is ready"
}

function ClusterDown-Target {
    Write-Header "Deleting Minikube Cluster"
    minikube delete --profile K8Pilot
    if ($LASTEXITCODE -ne 0) { throw "Minikube failed to delete the cluster (exit $LASTEXITCODE)." }
    Write-Success "Minikube cluster deleted"
}

function InfraUp-Target {
    Write-Header "Starting Local Infrastructure (Postgres, Redis, Ollama)"
    docker compose up -d postgres redis ollama
    if ($LASTEXITCODE -ne 0) { throw "Docker Compose failed to start infrastructure (exit $LASTEXITCODE)." }
    Write-Success "Local infrastructure started"
}

function InfraDown-Target {
    Write-Header "Stopping Local Infrastructure"
    docker compose down
    if ($LASTEXITCODE -ne 0) { throw "Docker Compose failed to stop infrastructure (exit $LASTEXITCODE)." }
    Write-Success "Infrastructure stopped"
}

function Monitoring-Target {
    Write-Header "Installing Prometheus + Grafana Stack"
    try {
        helm repo add prometheus-community https://prometheus-community.github.io/helm-charts
    } catch {
        Write-Warning "Could not add Helm repository. Continuing..."
    }
    helm repo update
    helm upgrade --install monitoring prometheus-community/kube-prometheus-stack `
        -n monitoring --create-namespace `
        -f infra/helm/prometheus-values.yaml
    Write-Success "Prometheus + Grafana installed successfully"
    Write-Host "Next step: Run '.\run.ps1 port-forward' to access dashboards"
}

function Logs-Target {
    Write-Header "Installing Loki Log Aggregation Stack"
    try {
        helm repo add grafana https://grafana.github.io/helm-charts
    } catch {
        Write-Warning "Could not add Helm repository. Continuing..."
    }
    helm repo update
    helm upgrade --install loki grafana/loki-stack `
        -n monitoring --create-namespace `
        -f infra/helm/loki-values.yaml
    Write-Success "Loki installed in monitoring namespace"
}

function PortForward-Target {
    Write-Header "Starting Port Forwarding"
    Write-Host "Prometheus UI: http://localhost:9090" -ForegroundColor Yellow
    Write-Host "Grafana UI:    http://localhost:3000 (admin/admin)" -ForegroundColor Yellow
    
    # Spawn background processes for port-forwarding
    Start-Process powershell -ArgumentList "-NoExit", "-Command", "kubectl port-forward -n monitoring svc/monitoring-kube-prometheus-prometheus 9090:9090" -WindowStyle Minimized
    Start-Process powershell -ArgumentList "-NoExit", "-Command", "kubectl port-forward -n monitoring svc/monitoring-grafana 3000:80" -WindowStyle Minimized
    
    Write-Success "Port forwarding jobs started in minimized background PowerShell windows."
}

function Backend-Target {
    Write-Header "Starting FastAPI Backend"
    Push-Location backend
    try {
        if (-not (Test-Path ".venv")) {
            Write-Info "Virtual environment (.venv) not found. Creating it..."
            python -m venv .venv
        }
        Write-Info "Installing Python dependencies..."
        & .venv\Scripts\python.exe -m pip install -r requirements.txt
        Write-Info "Starting Uvicorn dev server..."
        & .venv\Scripts\uvicorn.exe app.main:app --reload --port 8000
    } finally {
        Pop-Location
    }
}

function Frontend-Target {
    Write-Header "Starting Vite Frontend"
    Push-Location frontend
    try {
        Write-Info "Installing npm packages..."
        npm install
        Write-Info "Starting Vite dev server..."
        npm run dev
    } finally {
        Pop-Location
    }
}

function Dev-Target {
    Write-Header "Launching Full Dev Environment"
    ClusterUp-Target

    Write-Info "Generating a kubeconfig for the K8Pilot context..."
    $minikubeIP = minikube ip --profile K8Pilot
    if ($LASTEXITCODE -ne 0 -or -not $minikubeIP) { throw "Could not get the Minikube address." }
    $kubeconfig = kubectl config view --context K8Pilot --minify --flatten --raw
    if ($LASTEXITCODE -ne 0 -or -not $kubeconfig) { throw "Could not export the K8Pilot context." }
    $configPath = Join-Path $PSScriptRoot "infra/docker/kube-config.local.yaml"
    $kubeconfig | Set-Content -Path $configPath -Encoding UTF8
    kubectl --kubeconfig $configPath config set-cluster K8Pilot --server="https://$($minikubeIP.Trim()):8443"
    if ($LASTEXITCODE -ne 0) { throw "Could not configure the Minikube API endpoint." }

    $previousToken = $env:K8PILOT_API_TOKEN
    try {
        if (-not $previousToken) {
            $tokenBytes = New-Object byte[] 32
            $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
            try {
                $rng.GetBytes($tokenBytes)
                $env:K8PILOT_API_TOKEN = [Convert]::ToBase64String($tokenBytes)
            } finally {
                $rng.Dispose()
            }
        }
        docker compose -f docker-compose.yml -f docker-compose.cluster.yml up -d --build --renew-anon-volumes --wait
        if ($LASTEXITCODE -ne 0) { throw "Docker Compose failed to start the application (exit $LASTEXITCODE)." }
    } finally {
        $env:K8PILOT_API_TOKEN = $previousToken
    }
    Write-Success "Docker Compose services started"
    Write-Host "  Frontend:   http://localhost:5173" -ForegroundColor Cyan
    Write-Host "  Backend:    http://localhost:8000" -ForegroundColor Cyan
    Write-Host "  API Docs:   http://localhost:8000/docs" -ForegroundColor Cyan
    Write-Host "  Prometheus: http://localhost:9090" -ForegroundColor Cyan
    Write-Host "  Ollama:     http://localhost:11434" -ForegroundColor Cyan
    Write-Host ""
    Write-Host "Run '.\run.ps1 deploy-sample' to deploy sample workloads." -ForegroundColor Yellow
}

function DeploySample-Target {
    Write-Header "Deploying Sample Workloads to Kubernetes"
    # Run commands and suppress errors if already deployed
    try {
        kubectl --context K8Pilot create deployment nginx-test --image=nginx:alpine --replicas=3 2>$null
    } catch {}
    try {
        kubectl --context K8Pilot create deployment stress-test --image=polinux/stress --replicas=1 -- stress --cpu 1 --timeout 300s 2>$null
    } catch {}
    Write-Success "Sample workloads deployed to 'default' namespace."
}

function Tunnel-Target {
    Write-Header "Starting Minikube Tunnel"
    minikube tunnel --profile K8Pilot
}

function Dashboard-Target {
    Write-Header "Opening Minikube Dashboard"
    minikube dashboard --profile K8Pilot
}

function Clean-Target {
    Write-Header "Cleaning Up Resources"
    InfraDown-Target
    ClusterDown-Target
    Write-Success "Clean up complete."
}

function Invoke-Checked {
    param([string]$Dir, [string]$Exe, [string[]]$Arguments)
    Push-Location (Join-Path $PSScriptRoot $Dir)
    try {
        & $Exe @Arguments
        if ($LASTEXITCODE -ne 0) { throw "'$Exe $($Arguments -join ' ')' failed (exit $LASTEXITCODE)." }
    } finally {
        Pop-Location
    }
}

function Get-BackendPython {
    $venvPython = Join-Path $PSScriptRoot "backend\.venv\Scripts\python.exe"
    if (-not (Test-Path $venvPython)) { throw "backend\.venv not found. Run '.\run.ps1 setup-dev' first." }
    return $venvPython
}

function SetupDev-Target {
    Write-Header "Installing Development Dependencies"
    Invoke-Checked "backend" "python" @("-m", "venv", ".venv")
    Invoke-Checked "backend" (Get-BackendPython) @("-m", "pip", "install", "-q", "-r", "requirements-dev.txt")
    Invoke-Checked "frontend" "npm" @("ci")
    Write-Success "Development dependencies installed."
}

function Lint-Target {
    Write-Header "Linting"
    $py = Get-BackendPython
    Invoke-Checked "backend" $py @("-m", "ruff", "check", ".")
    Invoke-Checked "backend" $py @("-m", "ruff", "format", "--check", ".")
    Invoke-Checked "frontend" "npm" @("run", "lint")
    Write-Success "Lint passed."
}

function Typecheck-Target {
    Write-Header "Type Checking"
    Invoke-Checked "backend" (Get-BackendPython) @("-m", "mypy")
    Invoke-Checked "frontend" "npm" @("run", "typecheck")
    Write-Success "Type checks passed."
}

function Test-Target {
    Write-Header "Running Tests"
    $py = Get-BackendPython
    Invoke-Checked "backend" $py @("-m", "coverage", "run", "-m", "unittest", "discover", "-s", "tests")
    Invoke-Checked "backend" $py @("-m", "coverage", "report")
    Invoke-Checked "frontend" "npm" @("test")
    Write-Success "Tests passed."
}

function Eval-Target {
    Write-Header "Running SRE Evals"
    if (-not $env:KUBE_CONTEXT) { $env:KUBE_CONTEXT = "K8Pilot" }
    $evalArgs = @("-m", "evals.run")
    if ($ArgsList) { $evalArgs += $ArgsList }
    Invoke-Checked "backend" (Get-BackendPython) $evalArgs
}

# Main Command Dispatcher
switch ($Command.ToLower()) {
    "help"             { Help-Target }
    "setup"            { Setup-Target }
    "cluster-up"       { ClusterUp-Target }
    "cluster-down"     { ClusterDown-Target }
    "infra-up"         { InfraUp-Target }
    "infra-down"       { InfraDown-Target }
    "monitoring"       { Monitoring-Target }
    "logs"             { Logs-Target }
    "port-forward"     { PortForward-Target }
    "backend"          { Backend-Target }
    "frontend"         { Frontend-Target }
    "dev"              { Dev-Target }
    "deploy-sample"    { DeploySample-Target }
    "tunnel"           { Tunnel-Target }
    "dashboard"        { Dashboard-Target }
    "clean"            { Clean-Target }
    "setup-dev"        { SetupDev-Target }
    "lint"             { Lint-Target }
    "typecheck"        { Typecheck-Target }
    "test"             { Test-Target }
    "check"            { Lint-Target; Typecheck-Target; Test-Target }
    "eval"             { Eval-Target }
    default {
        Write-ErrorMsg "Unknown command: '$Command'"
        Write-Host ""
        Help-Target
        exit 1
    }
}
