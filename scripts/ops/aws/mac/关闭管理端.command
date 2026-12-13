#!/bin/bash
# Mac Terminal • smartai-aws uses the operator's existing SSH configuration.
set -euo pipefail
umask 077
socket="$HOME/.ssh/smartai-admin-18001.sock"
opts=(-o StrictHostKeyChecking=yes -o ConnectTimeout=10 -o ServerAliveInterval=30 -o ServerAliveCountMax=3)
tunnel() { ssh "${opts[@]}" -S "$socket" -O "$1" smartai-aws; }

echo '正在检查管理端连接和正式账号清理进度…'
rc=0
ssh -T "${opts[@]}" -o ControlMaster=no -o ControlPath=none smartai-aws \
    sudo -n /usr/bin/flock -n -E 75 /run/lock/smartai-deploy.lock /bin/bash -s <<'REMOTE' || rc=$?
set -euo pipefail
unit=smartai-admin.service
die() { echo "$*" >&2; exit 1; }
state() { systemctl show "$unit" -p ActiveState --value; }
ready() {
    [[ $(curl --noproxy '*' -sS --max-time 3 -o /dev/null -w '%{http_code}' "http://127.0.0.1:$1/ready") == 200 ]]
}
[[ $(systemctl show "$unit" -p LoadState --value) == loaded ]] || die '无法确认管理端服务配置，请检查服务器。'
pending() {
    runuser -u postgres -- psql -X -Atq -v ON_ERROR_STOP=1 -d smartai <<'SQL'
BEGIN READ ONLY;
SET LOCAL statement_timeout='3s';
SELECT count(*) FROM account_closures
 WHERE status IS DISTINCT FROM 'completed' AND mode IS DISTINCT FROM 'frontier_demo';
COMMIT;
SQL
}
available() { awk '/^MemAvailable:/ {printf "%.0f", $2 / 1024}' /proc/meminfo; }
main() {
    case "$(state)" in
        inactive) echo '管理端已停止。'; exit 0 ;;
        active) ;;
        *) die '管理端异常或正在切换，请先检查服务状态。' ;;
    esac
    grep -Fxq '# smartai-admin-on-demand-v1' /usr/local/sbin/smartai-deploy ||
        die '服务器还没有安装支持离线发布的工具。为避免阻塞自动部署，管理端保持运行。'
    ready 8000 || die '主服务未就绪，未关闭管理端。'
    connections=$(ss -Htn state established '( sport = :8001 )') || die '无法核实管理端连接。'
    [[ -z "$connections" ]] || die '管理端仍有连接，请确认所有人都已退出并关闭管理页，稍后重试。'
    n=$(pending) || die '无法核实正式账号清理状态，未关闭管理端。'
    [[ "$n" == 0 ]] || die '仍有正式账号清理未完成，请在管理端检查，完成后再关闭。'
    before=$(available)
    systemctl stop "$unit"
    [[ $(state) == inactive ]] || die '管理端未能停止，请检查服务。'
    # An in-flight admin request could have queued a closure during shutdown.
    if ! n=$(pending) || [[ "$n" != 0 ]]; then
        systemctl start "$unit"
        die '关停期间发现新的清理任务或无法确认进度，已经重新启动管理端。'
    fi
    echo "管理端已停止。整机可用内存 $before → $(available) MiB（含其他业务波动）。"
    ready 8000 || die '管理端已停止，但主服务未就绪，请立即检查服务器。'
    echo '网站主服务已就绪。'
}
main
REMOTE
if [[ ${rc:-0} == 75 ]]; then echo '服务器正在发布或维护，请稍后重试。' >&2; exit 1; fi
if [[ ${rc:-0} != 0 ]]; then echo '操作未完成，请查看上方提示。' >&2; exit "$rc"; fi

if tunnel check >/dev/null 2>&1; then
    tunnel exit
    echo '本机管理端专用隧道已断开。'
fi
