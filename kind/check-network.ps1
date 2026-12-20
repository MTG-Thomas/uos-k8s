# Run against only the dedicated multi-node lab before installing the chart.
# Requires PowerShell 7 with kubectl and the image already on all workers.
$ErrorActionPreference = "Stop"
$PSNativeCommandUseErrorActionPreference = $true
$config = Join-Path $HOME '.kube/uos-multi.yaml'
$target = @('--kubeconfig', $config, '--context', 'kind-uos-multi', '-n', 'uos-split')
$nodes = kubectl @target get nodes -o name
if (Compare-Object $nodes @('node/uos-multi-control-plane', 'node/uos-multi-worker', 'node/uos-multi-worker2', 'node/uos-multi-worker3')) {
    throw 'Expected the four dedicated lab nodes'
}
$pin = Get-Content -Raw (Join-Path $PSScriptRoot '../charts/uos/release.json') | ConvertFrom-Json
$ref = "uos.invalid/lab/server@$($pin.manifest)"
$id = 'check-' + [guid]::NewGuid().ToString('N').Substring(0,8)
$server = "$id-server"
$client = "$id-client"
# Expected blocked requests exit with curl status 28. A kubectl failure must
# not count as policy enforcement.
function Test-WorkerRoute {
    param([bool] $Blocked)
    $PSNativeCommandUseErrorActionPreference = $false
    $http = kubectl @target exec $client -- curl --noproxy '*' --connect-timeout 2 --max-time 3 -s -o /dev/null -w '%{http_code}' "http://$($ip):9000/"
    if ($Blocked) {
        if ($LASTEXITCODE -ne 28 -or $http -ne '000') { throw 'Connection did not time out' }
    } elseif ($LASTEXITCODE -ne 0 -or $http -ne '200') { throw 'Expected HTTP 200' }
}
$created = @()
try {
    foreach ($pod in $server, $client) {
        $node = if ($pod -eq $server) {'uos-multi-worker2'} else {'uos-multi-worker3'}
        $command = if ($pod -eq $server) {'exec python3 -m http.server 9000 --directory /tmp'} else {'exec sleep 600'}
        $spec = @{spec=@{automountServiceAccountToken=$false;nodeName=$node}} | ConvertTo-Json -Depth 4 -Compress
        kubectl @target run $pod --image=$ref --image-pull-policy=Never --restart=Never --overrides=$spec --command -- /bin/sh -c $command
        $created += "pod/$pod"
    }
    kubectl @target wait --for=condition=Ready "pod/$server" "pod/$client" --timeout=60s
    $ip = kubectl @target get pod $server -o 'jsonpath={.status.podIP}'
    Test-WorkerRoute $false
    foreach ($direction in 'Ingress', 'Egress') {
        $pod = if ($direction -eq 'Ingress') {$server} else {$client}
        $policy = @{
            apiVersion='networking.k8s.io/v1'
            kind='NetworkPolicy'
            metadata=@{name=$pod}
            spec=@{podSelector=@{matchLabels=@{run=$pod}};policyTypes=@($direction)}
        }
        $policy | ConvertTo-Json -Depth 9 | kubectl @target create -f -
        try {
            Start-Sleep -Seconds 4
            Test-WorkerRoute $true
        } finally {
            kubectl @target delete networkpolicy $pod
        }
        Start-Sleep -Seconds 2
        Test-WorkerRoute $false
        Write-Output "PASS $direction denied and HTTP 200 restored"
    }
} finally {
    if ($created.Count) { kubectl @target delete @created --grace-period=2 --wait=true }
}
