#!/bin/bash
# Mac Terminal • smartai-aws uses the operator's existing SSH configuration.
set -euo pipefail
umask 077
socket="$HOME/.ssh/smartai-admin-18001.sock"
opts=(-o StrictHostKeyChecking=yes -o ConnectTimeout=10 -o ServerAliveInterval=30 -o ServerAliveCountMax=3)
tunnel() { ssh "${opts[@]}" -S "$socket" -O "$1" smartai-aws; }

created=0
cleanup() {
    if [[ "$created" == 1 ]]; then tunnel exit >/dev/null 2>&1 || true; fi
}
trap cleanup EXIT
if ! tunnel check >/dev/null 2>&1; then
    echo '正在建立管理端专用 SSH 隧道…'
    ssh "${opts[@]}" -M -S "$socket" -o ExitOnForwardFailure=yes -fNT \
        -L 127.0.0.1:18001:127.0.0.1:8001 smartai-aws || {
        echo '无法建立隧道，请检查 SSH 或本机 18001 端口。' >&2; exit 1; }
    created=1
    tunnel check >/dev/null 2>&1 || { echo '无法确认 SSH 隧道。' >&2; exit 1; }
fi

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
main() {
    case "$(state)" in
        inactive)
            ready 8000 || die '主服务未就绪，未启动管理端。'
            listeners=$(ss -Hltn 'sport = :8001') || die '无法检查管理端端口。'
            [[ -z "$listeners" ]] || die '服务器 8001 端口已占用，未启动管理端。'
            echo '正在启动管理端…'
            systemctl start "$unit"
            ;;
        active) ;;
        *) die '管理端异常或正在切换，请先检查服务状态。' ;;
    esac
    for attempt in {1..20}; do
        if ready 8001 2>/dev/null && [[ $(state) == active ]]; then
            echo '管理端已就绪。'
            exit 0
        fi
        sleep 1
    done
    die '管理端未按时就绪，请检查服务日志。'
}
main
REMOTE
if [[ ${rc:-0} == 75 ]]; then echo '服务器正在发布或维护，请稍后重试。' >&2; exit 1; fi
if [[ ${rc:-0} != 0 ]]; then echo '操作未完成，请查看上方提示。' >&2; exit "$rc"; fi

url=http://127.0.0.1:18001/login
[[ $(curl --noproxy '*' -sS --max-time 5 -o /dev/null -w '%{http_code}' "$url") == 200 ]] || {
    echo '远端管理端已启动，但本机未能打开登录页，请检查隧道或管理端构建。' >&2; exit 1; }
trap - EXIT
echo "管理端登录页  $url"
echo '用完请退出登录、关闭管理页，再运行「关闭管理端.command」。'
open "$url" || echo '请在本机浏览器中打开上面的网址。'
