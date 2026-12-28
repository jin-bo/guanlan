#!/usr/bin/env bash
# 观澜知识库的停写备份与恢复（Linux）。用法见 docs/guide/zh/09-linux-部署.md。
#
#   guanlan-backup.sh backup  <知识库目录> <备份存放目录>
#   guanlan-backup.sh restore <某次备份的目录>
#
# 每次备份是一个目录：manifest、kb.tar.gz（整个知识库，不含 .env）、jobs.tar.gz（Web 任务回滚用的前像）、SHA256SUMS。
# 以 root 或知识库属主运行。
set -euo pipefail
umask 077

die() { echo "✋ $*" >&2; exit 1; }

usage() {
  cat >&2 <<'USAGE'
用法：
  guanlan-backup.sh backup  <知识库目录> <备份存放目录> [选项]
  guanlan-backup.sh restore <某次备份的目录> [选项]
选项：
  --jobs-home DIR   前像根目录；服务设了 GUANLAN_JOBS_HOME 时必须给同一个值（默认 <属主主目录>/.guanlan/jobs）
  --owner USER      仅 restore：恢复后的属主（默认沿用备份时的用户名）
  --ignore-running  正在运行的观澜服务用的是别的知识库，确认与本次无关（会写库的 Agent 仍会检查）
USAGE
  exit 2
}

# 正在运行的观澜服务（$1 = 子命令的正则）。库锁拦得住入库，但 Web 在锁外也会写任务记录。
running() {
  command -v pgrep >/dev/null || die "找不到 pgrep（procps），无法确认观澜服务是否在运行；请先安装。"
  pgrep -af "guanlan(\.cli)?( .*)? ($1)( |\$)" || [ $? -eq 1 ] || die "pgrep 出错，无法确认观澜服务是否在运行。"
}

# 会写库的 Agent 及其子孙进程。观澜被强杀后，它们在另一个会话里可能还活着、还在写，而库锁已随观澜释放。
# 子孙进程靠继承来的写入令牌认（guanlan/kblock.py），换了目录、换了用户也认得出。
# 不分是哪个库的：令牌看不出库；强杀后只要再取过锁，锁文件里的令牌也没了，无从比对。
running_agents() {
  local env pid
  pgrep -af 'agentao run .*--permission-mode workspace-write' || [ $? -eq 1 ] || die "pgrep 出错，无法确认有没有残留的 Agent。"
  for env in /proc/[0-9]*/environ; do
    grep -qzxE 'GUANLAN_KB_LOCK_TOKEN=.+' "$env" 2>/dev/null || continue
    pid=${env//[!0-9]/}
    printf '%s %.120s\n' "$pid" "$(tr '\0' ' ' 2>/dev/null <"/proc/$pid/cmdline")"
  done
}

# 属主名下、工作目录在库 $1 里的进程：没带令牌的残留也能认出。只读问答和 MCP 服务不算，
# 它们起的子进程（如库里配的外部 MCP server，工作目录也是库）也不算，所以要沿父进程往上看。
inside() {
  local pids pid cmd up
  pids=$(pgrep -u "$owner") || [ $? -eq 1 ] || die "pgrep 出错，无法确认有没有残留的 Agent。"
  for pid in $pids; do
    case $(readlink "/proc/$pid/cwd" 2>/dev/null)/ in "$1"/*) ;; *) continue ;; esac
    cmd=$(tr '\0' ' ' 2>/dev/null <"/proc/$pid/cmdline") || continue # 刚退出
    up=$pid
    while [ "${up:-0}" -gt 1 ]; do
      case $(tr '\0' ' ' 2>/dev/null <"/proc/$up/cmdline") in
        *'--permission-mode read-only'* | *guanlan*' mcp '*) continue 2 ;;
      esac
      up=$(sed -n 's/^PPid:[[:space:]]*//p' "/proc/$up/status" 2>/dev/null) || up='' # 刚退出：当作会写的
    done
    printf '%s %.120s\n' "$pid" "$cmd"
  done
}

home_of() {
  local home
  home=$(getent passwd "$1" | cut -d: -f6)
  [ -n "$home" ] || die "本机没有用户 $1。"
  printf '%s\n' "$home"
}

# 以知识库属主身份运行，免得留下 root 的文件，也免得 root 跟着库里的链接走。
as_owner() {
  if [ "$(id -un)" = "$owner" ]; then "$@"; else runuser -u "$owner" -- "$@"; fi
}

field() { sed -n "s/^$1=//p" "$src/manifest"; }

backup() {
  [ $# -eq 2 ] || usage
  [ -d "$1/wiki" ] || die "$1 不是知识库（没有 wiki/）。"
  local kb dest busy links name key final
  kb=$(realpath "$1")
  case $kb in *$'\n'*) die "知识库路径不能含换行。" ;; esac
  owner=$(stat -c %U "$kb")
  [ "$(id -u)" -eq 0 ] || [ "$(id -un)" = "$owner" ] || die "请用 root 或 $owner 运行。"

  dest=$(realpath -m "$2")
  # 先判断再建：root 在库里建出的 0700 目录属主读不了，以后每次备份都会失败。
  case $dest/ in "$kb"/*) die "备份不能放在知识库里面。" ;; esac
  mkdir -p "$dest"
  cd / # 属主可能进不了当前目录（如管理员的主目录），那样 find 会失败

  if [ -z "$ignore_running" ]; then
    busy=$(running 'web|im')
    [ -z "$busy" ] || die "请先停掉这些服务再备份："$'\n'"$busy"
  fi

  # 指向库外的链接：归档里只有链接本身，恢复后内容就没了。`.env` 本来就不备份，不算。
  links=$(as_owner find "$kb" -type l -print0 | while IFS= read -r -d '' link; do
    [ "$link" != "$kb/.env" ] || continue
    case $(realpath -m "$link")/ in ("$kb"/*) ;; (*) printf '%s\n' "$link" ;; esac
  done)
  [ -z "$links" ] || die "这些链接指向库外，备份不到它们的内容；请先换成普通目录或文件："$'\n'"$links"

  # 与观澜用同一把锁，备份期间一直占着：正在入库就不备份，备份时也开始不了入库。
  # 已有的锁文件不碰：它可能是 root 跑过观澜留下的，属主只读，touch 会失败，但照样能锁。
  [ -e "$kb/.guanlan.lock" ] || as_owner touch "$kb/.guanlan.lock"
  exec 9<"$kb/.guanlan.lock"
  flock -n 9 || die "知识库正在被写入（入库等），请等它结束后再备份。"
  busy=$(running_agents; inside "$kb") # 拿到锁之后再查：本库的入库与 Web 都已排除
  [ -z "$busy" ] || die "这些进程可能是残留的 Agent，还在写知识库。如果是别的库正在入库，请等它结束；如果只是停在库目录里的终端，离开该目录即可；否则先结束它们再备份："$'\n'"$busy"

  name=$(basename "$kb")
  final=$dest/$name-$(date +%Y%m%dT%H%M%S)
  tmp=$final.partial
  [ ! -e "$final" ] || die "$final 已存在。"
  mkdir "$tmp"
  trap 'rm -rf -- "$tmp"' EXIT

  # 前像目录名由库的真实路径算出，与 guanlan/preimage.py 的 jobs_home 相同。
  key=$(printf %s "$kb" | sha256sum | cut -c1-16)
  [ -n "$jobs_home" ] || jobs_home=$(home_of "$owner")/.guanlan/jobs

  # 备份途中有文件变动时 tar 返回非零，整次备份作废。
  # posix 格式才存得下纳秒级修改时间：网址导入的出处按它认文件，GNU tar 的默认格式只存到秒。
  as_owner tar --format=posix -C "$kb" --anchored --exclude=./.env --exclude=./.guanlan.lock -czf - . >"$tmp/kb.tar.gz"
  if [ -d "$jobs_home/$key" ]; then
    as_owner tar --format=posix -C "$jobs_home/$key" -czf - . >"$tmp/jobs.tar.gz"
  else
    echo "没有找到前像（$jobs_home/$key），只备份知识库。没用过 Web 后台任务时属正常；服务设了 GUANLAN_JOBS_HOME 的话，请加 --jobs-home 重新备份。" >&2
  fi
  printf 'format=1\nkb=%s\nowner=%s\njobs_key=%s\n' "$kb" "$owner" "$key" >"$tmp/manifest"
  (cd "$tmp" && sha256sum -- * >SHA256SUMS)
  sync
  mv -T "$tmp" "$final"
  trap - EXIT
  echo "✓ 已备份：$final"
  echo "  不含 .env；它和 /etc/guanlan/ 里的 token 请另行保管。备份里有对话、日志和 .agentao/mcp.json（可能含密钥），按敏感数据存放。"
}

restore() {
  [ $# -eq 1 ] || usage
  src=$(realpath "$1")
  [ -f "$src/manifest" ] && [ -f "$src/SHA256SUMS" ] || die "$1 不是完整的备份目录。"
  cd /
  (cd "$src" && sha256sum --quiet -c SHA256SUMS) || die "备份已损坏，没有恢复任何内容。"
  [ "$(field format)" = 1 ] || die "不认识的备份格式。"

  local kb key jobs busy staged parent
  kb=$(field kb)
  key=$(field jobs_key)
  [ -n "$owner_opt" ] && owner=$owner_opt || owner=$(field owner)
  [[ $key =~ ^[0-9a-f]{16}$ ]] || die "备份的 manifest 不对。"
  [ "$(id -u)" -eq 0 ] || [ "$(id -un)" = "$owner" ] || die "请用 root 或 $owner 运行。"
  [ -n "$jobs_home" ] || jobs_home=$(home_of "$owner")/.guanlan/jobs
  jobs=$jobs_home/$key

  # --ignore-running 只放过服务，残留的 Agent 照查（同备份）：它按绝对路径写，会写进恢复出来的库。
  busy=$([ -n "$ignore_running" ] || running 'web|im|mcp|import|ingest|query|heal|audit|convert|reindex|remove|repair|trash|gc|graph'; running_agents)
  [ -z "$busy" ] || die "请先停掉这些观澜进程再恢复："$'\n'"$busy"
  # 只恢复到原路径：前像按路径找，换了路径，中断的 Web 任务就不能回滚。
  [ "$(realpath -m "$kb")" = "$kb" ] || die "$kb 在本机经过符号链接，请让它是真实路径。"
  [ ! -e "$kb" ] || die "$kb 已存在；请先把它移到别处，本脚本不覆盖。"
  # 备份里没有前像时也要拒绝：旧前像对不上恢复出的任务记录，Web 启动时会当孤儿删掉，移走的旧库就不能回滚了。
  [ ! -e "$jobs" ] || die "$jobs 已存在；请先把它移到别处，本脚本不覆盖。"

  parent=$(dirname "$kb")
  as_owner test -x "$parent" || die "$parent 不存在，或 $owner 进不去；请先照部署指南建好目录。"
  staged=$kb.restoring
  [ ! -e "$staged" ] || die "$staged 已存在，可能是上次没恢复完留下的；确认后删掉再试。"
  # 上级目录归属主所有，属主能把 $staged 换成链接：root 只建空目录，内容由属主自己解包。
  mkdir "$staged"
  chown -h "$owner:" "$staged"
  as_owner tar -C "$staged" -xzpf - <"$src/kb.tar.gz"
  # 服务都停着，原执行进程不可能还在；清掉它的进程号，免得本机恰好有同号进程，Web 就一直当任务还在执行。
  if [ -d "$staged/workspace/jobs" ]; then
    as_owner find "$staged/workspace/jobs" -maxdepth 1 -type f -name '*.json' \
      -exec sed -i 's/^  "owner_pid": [0-9][0-9]*/  "owner_pid": null/' {} +
  fi
  if [ -f "$src/jobs.tar.gz" ]; then
    as_owner mkdir -p "$jobs"
    as_owner tar -C "$jobs" -xzpf - <"$src/jobs.tar.gz"
  fi
  mv -T "$staged" "$kb" # 最后才出现在原路径：看得到它就是恢复完了
  echo "✓ 已恢复到 $kb"
  echo "  接下来：放回 $kb/.env，运行 guanlan check 与 import --status，再启动服务。"
}

command=${1:-}
[ $# -gt 0 ] && shift
owner='' owner_opt='' src='' tmp='' ignore_running=''
jobs_home=${GUANLAN_JOBS_HOME:-}
args=()
while [ $# -gt 0 ]; do
  case $1 in
    --jobs-home) [ $# -ge 2 ] || usage; jobs_home=$2; shift 2 ;;
    --owner) [ $# -ge 2 ] || usage; owner_opt=$2; shift 2 ;;
    --ignore-running) ignore_running=1; shift ;;
    -*) usage ;;
    *) args+=("$1"); shift ;;
  esac
done
[ -z "$jobs_home" ] || jobs_home=$(realpath -m "$jobs_home") # 后面会换当前目录
case $command in
  backup | restore) "$command" ${args[@]+"${args[@]}"} ;;
  *) usage ;;
esac
