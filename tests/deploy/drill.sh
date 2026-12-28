#!/usr/bin/env bash
# 部署演练：照 docs/guide/zh/09-linux-部署.md 装一遍，再走「入库中途强杀 → 备份 → 清空 → 恢复 → 续跑」。
# 只在一次性的 Linux 虚拟机上跑（见 .github/workflows/deploy-drill.yml）：会建用户、写 /etc 与 /srv、删知识库。
# 前提：/opt/guanlan/venv 里已装好 guanlan-wiki[mcp,web]；仓库根目录下以能免密 sudo 的用户运行。
set -euo pipefail
[ "${GUANLAN_DRILL:-}" = disposable-vm ] || { echo "会改动系统，只在一次性虚拟机上跑。" >&2; exit 2; }

KB=/srv/guanlan/kb
WEB_KB=/srv/guanlan/web-kb
HOME_DIR=/var/lib/guanlan
BACKUPS=/var/backups/guanlan
BIN=/opt/guanlan/venv/bin
STATE=/tmp/fake-llm
TOKEN=drill-$(openssl rand -hex 16)
export TOKEN
RUN_PATH=PATH=$BIN:/usr/bin:/bin

step() { echo; echo "── $*"; }
fail() { echo "::error::$*" >&2; exit 1; }
as() { sudo -u guanlan env HOME=$HOME_DIR "$RUN_PATH" "$@"; }
g() { as "$BIN/guanlan" -C "$KB" "$@"; }
mcp() { python3 tests/deploy/mcp_call.py "$@"; }
# 从服务用户进不去的目录里运行：管理员多半就在自己的主目录下执行
script() { sudo bash -c 'cd /root && exec "$@"' _ "$PWD/deploy/guanlan-backup.sh" "$@"; }
code() { curl -s -o /dev/null -w '%{http_code}' "$@" || true; }
expect() { [ "$2" = "$3" ] || fail "$1：应为「$3」，实为「$2」"; echo "✓ $1：$2"; }
refuses() { # 说明 期望的提示 命令…
  local what=$1 want=$2 out
  shift 2
  if out=$("$@" 2>&1); then fail "$what：本该拒绝，却成功了"; fi
  case $out in *"$want"*) echo "✓ $what：已拒绝" ;; *) fail "$what：拒绝的原因不对：$out" ;; esac
}
wait_for() { # 说明 命令…
  local what=$1
  shift
  for _ in $(seq 150); do
    if "$@" >/dev/null 2>&1; then echo "✓ $what"; return; fi
    sleep 0.2
  done
  fail "$what：等了 30 秒没等到"
}
healthy() { [ "$(code http://127.0.0.1:8766/healthz)" = "$1" ]; }
background() { # 单元名 库 命令…：像指南那样用 systemd-run 在后台跑
  local unit=$1 kb=$2
  shift 2
  # KillMode=process：主进程被杀后 systemd 不清理其余进程，才能演练残留的 Agent
  sudo systemd-run --quiet --unit="$unit" -p KillMode=process --uid=guanlan --gid=guanlan --setenv="$RUN_PATH" \
    --working-directory=$HOME_DIR "$BIN/guanlan" -C "$kb" "$@"
}
on_exit() {
  local status=$?
  [ "$status" = 0 ] || sudo journalctl --no-pager -n 80 -u 'guanlan-*'
  exit "$status"
}
trap on_exit EXIT
has() { # 期望的文字 命令…（不用管道：pipefail 下 `grep -q` 提前退出会误判失败）
  local want=$1 out
  shift
  out=$("$@") || return 1
  case $out in *"$want"*) return 0 ;; *) return 1 ;; esac
}

step "假模型"
mkdir -p $STATE
python3 tests/deploy/fake_llm.py 18999 $STATE &

step "安装：用户、目录、知识库、服务"
sudo useradd --system --create-home --home-dir $HOME_DIR --shell /usr/sbin/nologin guanlan
sudo install -d -o guanlan -g guanlan -m 750 /srv/guanlan
for kb in $KB $WEB_KB; do
  as $BIN/guanlan init "$kb" >/dev/null
  printf 'OPENAI_API_KEY=x\nOPENAI_BASE_URL=http://127.0.0.1:18999/v1\nOPENAI_MODEL=fake\n' |
    sudo install -o guanlan -g guanlan -m 600 /dev/stdin "$kb/.env"
done
sudo cp $KB/.env /root/kb.env
sudo install -d -m 755 /etc/guanlan
echo "GUANLAN_MCP_TOKEN=$TOKEN" | sudo install -m 600 /dev/stdin /etc/guanlan/mcp.env
sudo install -m 644 deploy/systemd/guanlan-mcp.service /etc/systemd/system/
sudo systemd-analyze verify /etc/systemd/system/guanlan-mcp.service
sudo systemctl daemon-reload
sudo systemctl enable --now guanlan-mcp
wait_for "探活 200" healthy 200
expect "不带 token" "$(code -X POST http://127.0.0.1:8766/mcp)" 401
has 'MCP 服务已启动' sudo journalctl -u guanlan-mcp --no-pager || fail "journal 里没有启动日志"

step "Web 任务中途强杀（单独一个库）"
printf '# 网页资料\n\n内容。\n' | as tee $WEB_KB/raw/网页资料.md >/dev/null
echo 网页资料 >$STATE/hold
background guanlan-web $WEB_KB web --no-browser
wait_for "Web 起来了" curl -sf http://127.0.0.1:8765/api/tasks
task=$(curl -sf -H 'Content-Type: application/json' -d '{"target":"raw/网页资料.md"}' http://127.0.0.1:8765/api/ingest |
  python3 -c 'import json,sys; print(json.load(sys.stdin)["task_id"])')
wait_for "写出了页面" sudo test -f $WEB_KB/wiki/sources/网页资料.md
refuses "Web 运行时备份" "请先停掉这些服务" script backup $WEB_KB $BACKUPS
sudo systemctl kill -s KILL guanlan-web
wait_for "Web 已被杀" bash -c '! systemctl is-active -q guanlan-web'
# 模拟恢复后的机器上恰好有同号进程：改成必然存在的 1 号
sudo find $WEB_KB/workspace/jobs -name '*.json' -exec sed -i 's/"owner_pid": [0-9]*/"owner_pid": 1/' {} +
sudo grep -q '"owner_pid": 1,' "$WEB_KB/workspace/jobs/$task.json" || fail "没改到任务记录里的进程号"
# Agent 主进程已退出、它起的子进程还在：命令行里已没有 agentao
sudo systemd-run --quiet --unit=guanlan-leftover -p Type=exec --uid=guanlan --gid=guanlan --working-directory=$WEB_KB sleep 600
refuses "Agent 的子进程还在时备份" "可能是残留的 Agent" script backup $WEB_KB $BACKUPS
sudo systemctl stop guanlan-leftover
# 子进程换了工作目录：靠它继承的写入令牌认出来，哪怕锁文件里的令牌已被后来的命令清掉，哪怕是 root 跑的
as $BIN/guanlan -C $WEB_KB reindex >/dev/null
for user in guanlan root; do
  sudo systemd-run --quiet --unit=guanlan-moved-$user -p Type=exec --uid=$user --working-directory=/ \
    --setenv=GUANLAN_KB_LOCK_TOKEN=0123456789abcdef sleep 600
  refuses "$user 的残留子进程换了目录时备份" "可能是残留的 Agent" script backup $WEB_KB $BACKUPS
  sudo systemctl stop guanlan-moved-$user
done
# root 跑过观澜会留下属主只读的锁文件，不该挡住备份
sudo chown root:root $WEB_KB/.guanlan.lock
sudo chmod 644 $WEB_KB/.guanlan.lock
script backup $WEB_KB $BACKUPS

step "导入中途强杀"
as mkdir $HOME_DIR/src
for n in 01-采购 02-检修 03-档案; do
  printf '# 演练 %s\n\n采购须三家比价。\n' "$n" | as tee "$HOME_DIR/src/演练-$n.md" >/dev/null
done
echo 演练-02 >$STATE/hold
background guanlan-import $KB import $HOME_DIR/src --yes
wait_for "第二篇写出了页面" sudo test -f $KB/wiki/sources/演练-02-检修.md
refuses "入库时备份" "正在被写入" script backup $KB $BACKUPS
sudo kill -KILL "$(systemctl show -p MainPID --value guanlan-import)"
wait_for "导入已被杀" bash -c '! systemctl is-active -q guanlan-import'
refuses "有残留 Agent 时备份" "可能是残留的 Agent" script backup $KB $BACKUPS
sudo systemctl kill -s KILL guanlan-import
wait_for "残留的 Agent 已结束" bash -c '! pgrep -f "agentao ru[n]"'

step "备份（MCP 照常运行）"
files() { sudo find $KB/raw $KB/wiki $KB/workspace -type f -printf '%p %T@ %s %m %u\n' | sort | sha256sum; }
original=$(files)
refuses "备份放在库里" "不能放在知识库里面" script backup $KB $KB/backups
sudo test ! -e $KB/backups || fail "拒绝备份却在库里留下了目录"
# 正在回答的 `ask` 会起库里配的外部 MCP server，工作目录也是库：不该当成残留的 Agent
sudo systemd-run --quiet --unit=guanlan-ask-child -p Type=exec --uid=guanlan --gid=guanlan --working-directory=$KB \
  bash -c 'sleep 600; :' guanlan mcp --transport http
wait_for "MCP 的子进程已在库里运行" pgrep -u guanlan -x sleep
script backup $KB $BACKUPS
sudo systemctl stop guanlan-ask-child
healthy 200 || fail "备份影响了 MCP"
backup=$(sudo bash -c "ls -d $BACKUPS/kb-*")
web_backup=$(sudo bash -c "ls -d $BACKUPS/web-kb-*")
expect "备份目录权限" "$(sudo stat -c %a "$backup")" 700
if has './.env' sudo tar -tzf "$backup/kb.tar.gz"; then fail "备份里有 .env"; fi
expect "只有 Web 任务有前像" "$(sudo ls "$web_backup" "$backup" | grep -c '^jobs')" 1

step "清空，再恢复"
refuses "MCP 运行时恢复" "请先停掉这些观澜进程" script restore "$backup"
sudo systemctl stop guanlan-mcp
expect "正常停服不算失败" "$(systemctl is-failed guanlan-mcp || true)" inactive
sudo systemd-run --quiet --unit=guanlan-moved -p Type=exec --uid=guanlan --working-directory=/ \
  --setenv=GUANLAN_KB_LOCK_TOKEN=0123456789abcdef sleep 600
refuses "Agent 的子进程还在时恢复" "请先停掉这些观澜进程" script restore "$backup"
refuses "加了 --ignore-running，Agent 的子进程还在时恢复" "请先停掉这些观澜进程" script restore "$backup" --ignore-running
sudo systemctl stop guanlan-moved
refuses "库还在时恢复" "本脚本不覆盖" script restore "$backup"
sudo rm -rf $KB $WEB_KB
sudo cp -r "$backup" $BACKUPS/bad
echo x | sudo tee -a $BACKUPS/bad/kb.tar.gz >/dev/null
refuses "备份损坏" "备份已损坏" script restore $BACKUPS/bad
sudo test ! -e $KB || fail "损坏的备份留下了内容"
# 这份备份里没有前像，也不能让旧前像混进恢复出来的库
old_jobs=$HOME_DIR/.guanlan/jobs/$(printf %s $KB | sha256sum | cut -c1-16)
as mkdir "$old_jobs"
refuses "备份无前像、旧前像还在时恢复" "本脚本不覆盖" script restore "$backup"
as rmdir "$old_jobs"
script restore "$backup"
refuses "旧前像还在时恢复" "本脚本不覆盖" script restore "$web_backup"
sudo test ! -e $WEB_KB || fail "拒绝恢复却留下了内容"
sudo mv $HOME_DIR/.guanlan/jobs $HOME_DIR/.guanlan/jobs.old
script restore "$web_backup"
expect "文件的大小、权限、属主、修改时间（到纳秒）与备份前一致" "$(files)" "$original"
for kb in $KB $WEB_KB; do sudo install -o guanlan -g guanlan -m 600 /root/kb.env "$kb/.env"; done

step "续跑导入：已完成的不重复入库"
g import --status | tee /tmp/status
grep -q '进度：1/3' /tmp/status || fail "恢复后的进度不对"
sudo systemctl reset-failed guanlan-import 2>/dev/null || true
echo 演练-02 >$STATE/hold
background guanlan-import $KB import --resume
twice() { [ "$(grep -c 演练-02 $STATE/ingest.log)" = 2 ]; }
wait_for "从中断的那篇重做" twice
sudo kill -INT "$(systemctl show -p MainPID --value guanlan-import)"
rm $STATE/hold
wait_for "入完当前这篇后停下" bash -c '! systemctl is-active -q guanlan-import'
has '进度：2/3' g import --status || fail "暂停后的进度不对"
g import --resume
expect "各篇的模型入库次数" "$(grep 演练 $STATE/ingest.log | sort | uniq -c | awk '{print $1}' | xargs)" "1 2 1"
g check
g health

step "Web 任务：恢复后仍能回滚"
sudo systemctl reset-failed guanlan-web 2>/dev/null || true
background guanlan-web $WEB_KB web --no-browser
wait_for "Web 起来了" curl -sf http://127.0.0.1:8765/api/tasks
state() { curl -sf "http://127.0.0.1:8765/api/tasks/$task" | python3 -c 'import json,sys; print(json.load(sys.stdin)["state"])'; }
expect "任务状态" "$(state)" interrupted
curl -sf -X POST "http://127.0.0.1:8765/api/tasks/$task/rollback" >/dev/null
rolled_back() { [ "$(state)" = cancelled ]; }
wait_for "已回滚" rolled_back
sudo test ! -e $WEB_KB/wiki/sources/网页资料.md || fail "回滚后页面还在"
sudo systemctl stop guanlan-web

step "MCP：恢复后可查，知识库对它只读"
sudo systemctl start guanlan-mcp
wait_for "探活 200" healthy 200
page=$(mcp search '{"query":"演练 采购"}' | python3 -c 'import json,sys; print(json.load(sys.stdin)["results"][0]["page"])')
has 摘要 mcp read_page "{\"path\":\"$page\"}" || fail "读页失败"
echo "✓ search → read_page：$page"
sudo mkdir -p /etc/systemd/system/guanlan-mcp.service.d
printf '[Service]\nExecStart=\n%s --allow-ask\n' "$(grep ^ExecStart= deploy/systemd/guanlan-mcp.service)" |
  sudo tee /etc/systemd/system/guanlan-mcp.service.d/ask.conf >/dev/null
sudo systemctl daemon-reload
sudo systemctl restart guanlan-mcp
wait_for "打开 ask 后探活 200" healthy 200
before=$(sudo find $KB -type f -printf '%p %T@ %s\n' | sort | sha256sum)
has 比价 mcp ask '{"question":"采购要几家比价"}' || fail "ask 失败"
expect "ask 没有写知识库" "$(sudo find $KB -type f -printf '%p %T@ %s\n' | sort | sha256sum)" "$before"

step "故障：库读不到、进程被杀"
sudo mv $KB/wiki $KB/wiki.away
wait_for "探活 503" healthy 503
sudo mv $KB/wiki.away $KB/wiki
wait_for "探活恢复" healthy 200
sudo systemctl kill -s KILL guanlan-mcp
restarted() { [ "$(systemctl show -p NRestarts --value guanlan-mcp)" -ge 1 ] && healthy 200; }
wait_for "被杀后自动重启" restarted
has '探活不可用 kb=kb' sudo journalctl -u guanlan-mcp --no-pager || fail "journal 里没有探活告警"
if has "$TOKEN" sudo journalctl -u guanlan-mcp --no-pager; then fail "journal 里有 token"; fi

echo
echo "✓ 演练通过"
