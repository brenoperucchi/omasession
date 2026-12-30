#!/usr/bin/env bash
# Save a session: our own capture (lib/capture.py), plus the one field it
# cannot see from a static hyprctl dump, behind a guard that refuses to
# replace a good session with a worse one.
#
# capture.py writes app_id, workspace, geometry and cwd -- everything except
# what distinguishes one browser window from another. Without a title there is
# no way to send a restored Chromium window back to the workspace it came from,
# because all of them share a PID, a command line and a class.
#
# Why capture.py and not hyprresume save, which did the same job until
# 2026-09-09: hyprresume resolves a custom-classed window (no .desktop entry --
# `--class`/`--app-id` set by the launcher itself) by its binary's own
# /proc/<pid>/exe, discarding every command-line argument. Measured on a real
# case, not a synthetic one: the Herdr TUI runs as
# `foot --app-id=TUI.tile herdr`, and `hyprresume resolve TUI.tile` returns
# bare `foot` -- the window comes back as an empty terminal, herdr never
# started. lib/resolve.py resolves the same window from /proc/<pid>/cmdline
# and returns the full command; capture.py is what puts that resolver on the
# path replay.py actually reads from. See docs/plans/003-command-resolver.md.
#
# Why the guard is not just "refuse when the screen is empty":
#
#   Measured in the lab on 2026-09-08, with hyprresume's own daemon running:
#   last.toml held ONE window (a foot, autosaved while only it was up) next to a
#   sidecar holding FIVE from an hour earlier. Nothing was zero. A good session
#   was replaced by a worse one, and the pair was left desynchronised -- the
#   replay then reads one window from the toml while printing "title sidecar: 5
#   window(s)", and reports success.
#
# So the invariant is "never replace a good session with a worse one", and that
# is only checkable AFTER the new content exists: stage the capture, check what
# came out, and only publish it if it is not worse than what is already there.
#
# Exit codes:  0 saved   3 refused (session preserved)   4 another save running

set -euo pipefail

# Mesmo motivo do bin/omasession: nunca confiar no PATH herdado do timer/
# autostart. /usr/local/{s,}bin entram também -- ainda root-owned, e onde um
# Hyprland compilado da fonte instala `hyprctl`. Achado da revisão de
# segurança do marketplace (issue #6243, refinado na rodada omasession-12).
export PATH=/usr/local/sbin:/usr/local/bin:/usr/bin:/bin

# A pinned list is only as trustworthy as the directories in it -- achado da
# revisão (issue #6243, retorno do HANCORE-linux). /usr/bin/python3 é fixo
# de propósito: este é o script que prova que o PATH é confiável, não pode
# confiar nele ainda pra se encontrar.
/usr/bin/python3 "${BASH_SOURCE[0]%/*}/verify_path.py" \
    || { printf 'session-save: %s\n' "PATH contains an untrusted directory -- refusing to run" >&2; exit 1; }

export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
if [[ -z "${HYPRLAND_INSTANCE_SIGNATURE:-}" ]]; then
    HYPRLAND_INSTANCE_SIGNATURE="$(ls -t "$XDG_RUNTIME_DIR/hypr" 2>/dev/null | head -1)"
    export HYPRLAND_INSTANCE_SIGNATURE
fi

# Nosso diretório, não mais o do hyprresume -- ver bin/omasession para o
# porquê da migração. Antes esta variável não tinha efeito real: o writer era
# hyprresume, que não aceita outro diretório, e uma variável que parecesse
# redirecioná-lo movia o guard sem mover quem escreve de fato. Agora o writer é
# nosso (capture.py, chamado abaixo), então honrá-la é honesto.
SESSION_DIR="${OMASESSION_SESSION_DIR:-$HOME/.local/share/omasession/sessions}"
STATE_DIR="${OMASESSION_STATE_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/omasession}"
NAME="${1:-last}"
TOML="$SESSION_DIR/$NAME.toml"
SIDECAR="$SESSION_DIR/$NAME.titles.json"

say() { printf 'session-save: %s\n' "$*"; }
die() { printf 'session-save: %s\n' "$*" >&2; exit 1; }
err() { printf 'session-save: %s\n' "$*" >&2; }

# A única entrada externa que decide onde o lock e a sessão inteira moram --
# achado da revisão (omasession-18, rev-2): a exceção de sticky bit em
# safe_fs.py (legítima para um /tmp de passagem, tolerado como ancestral)
# reabre a janela de corrida do lock file (touch_safe -> exec 9>, ver
# abaixo) se SESSION_DIR apontar DIRETO pra um diretório sticky
# world-writable -- algo que só um valor fora de $HOME alcançaria, nunca
# documentado nem testado. Recusar isso aqui fecha a única precondição
# alcançável, sem tocar na decisão maior de não reengenheirar a aquisição
# do lock.
case "$SESSION_DIR" in
    "$HOME"/*) ;;
    *) die "OMASESSION_SESSION_DIR must be inside \$HOME (got: $SESSION_DIR)" ;;
esac

# Verifica a cadeia inteira até SESSION_DIR (cada componente a partir de "/",
# sem seguir symlink, dono root-ou-nós) antes de qualquer coisa tocar nela --
# achado da revisão de segurança do marketplace (issue #6243, retorno do
# HANCORE-linux): "created/read/... without owned no-follow ancestry
# verification". O resto deste arquivo continua escrevendo por caminho
# dentro de SESSION_DIR (staging + rename), o que já é seguro contra um
# symlink plantado exatamente no NOME final -- rename(2) troca a entrada do
# diretório, nunca segue o que ela apontava (mesma propriedade que
# lib/browser_policy.py usava e este projeto já mediu, antes de sair do
# projeto na rodada 20). O que faltava
# especificamente era provar que nenhum ANCESTRAL da própria SESSION_DIR foi
# trocado por symlink antes de tudo isso começar -- é só isso que esta
# checagem fecha, sem reescrever a lógica de staging já testada 25/25 em
# test/guard-cases.sh.
python3 "${BASH_SOURCE[0]%/*}/safe_fs.py" verify --create "$SESSION_DIR" \
    || die "refusing to use $SESSION_DIR -- see the safe_fs: line above for why"

# One save at a time. The snapshot timer fires every 30s by default and a slow
# hyprctl is enough to overlap two runs; two captures racing on the same file
# is a way to produce exactly the truncated toml this guard exists to catch.
#
# O lock nunca é reaberto por nome depois de verificado -- achado do
# HANCORE-linux (follow-up de 2026-09-12, issue #6243, depois de duas
# rodadas -- omasession-17/18 -- que só tinham ESTREITADO a janela): um
# `touch` seguro logo antes de `exec 9>"$path"` ainda deixa o bash reabrir
# por STRING um instante depois, e essa reabertura em si não tem
# O_NOFOLLOW -- estreitar a janela não é o mesmo que fechá-la. Em vez
# disso, na primeira invocação (o fd ainda não existe), este script se
# re-executa via `safe_fs.py exec-with-lock`: um wrapper Python que abre o
# lock com O_NOFOLLOW a partir do MESMO dir_fd já verificado (nunca por
# string solta) e dá `exec` de volta NESTE MESMO script, preservando esse
# descritor já aberto no fd 9. O bash que continua depois deste `if` NUNCA
# chama open() nesse nome -- só herda um fd que já nasceu seguro. Tudo
# antes deste ponto (PATH, SESSION_DIR, a checagem de ancestralidade) roda
# de novo na segunda passada, sem problema: são todas idempotentes.
#
# A guarda testa o PRÓPRIO fd 9 (`: 2>/dev/null >&9`, sucesso só se 9 já
# está aberto), não uma variável de ambiente dizendo que ele está -- achado
# da revisão (omasession-19, rev-2): uma variável é um acordo, o fd é o
# fato; medido ao vivo que os dois podem discordar (a variável setada mas o
# fd fechado por algum motivo faz o script alegar "outro save rodando" sem
# que haja um; um FILHO deste script herdaria a mesma variável E o mesmo fd
# já travado, e passaria pela guarda como se fosse a primeira execução,
# tornando o lock um no-op -- inalcançável hoje porque nenhum filho invoca
# este script de novo, mas a garantia do fd 9 fecha a classe inteira sem
# depender disso continuar sendo verdade). A ordem dos redirects importa:
# `2>/dev/null` tem que vir ANTES de `>&9`, senão o "Bad file descriptor"
# do próprio bash escapa pro terminal antes do redirecionamento de erro
# valer.
if ! : 2>/dev/null >&9; then
    exec python3 "${BASH_SOURCE[0]%/*}/safe_fs.py" exec-with-lock \
        "$SESSION_DIR" ".$NAME.lock" 9 -- bash "${BASH_SOURCE[0]}" "$@"
fi
if ! flock -n 9; then
    err "another save is already running -- skipping this tick"
    exit 4
fi

# Read the screen ONCE. Counting here and building the sidecar from a second
# read lets windows appear or vanish in between, which silently decides the
# guard on different evidence than the one it protects.
#
# `timeout` because nothing bounds how long a wedged compositor socket could
# hang this call otherwise -- and the flock above is held the whole time, so
# one stuck hyprctl would fail every timer tick after it, forever, with "a
# save is running" as the only symptom. Achado da revisão de segurança do
# marketplace (issue #6243). Same reasoning applies to every child that runs
# under this same lock, capture.py/annotate.py included below -- both are
# wrapped too, not just this one. capture.py's own subprocess calls already
# carry timeout=15 internally, which is why this was "almost" bounded before
# either wrap existed; almost is not the same claim as bounded, and a future
# change to what capture.py does (a retry loop, a network filesystem read)
# would have silently reopened exactly this hole.
if ! clients="$(timeout --kill-after=5 15 hyprctl clients -j 2>/dev/null)" || [[ -z "$clients" ]]; then
    err "cannot read hyprctl clients -- session left untouched"
    exit 3
fi

# A restore parks windows on a hidden special workspace while it puts them in
# slot order (lib/replay.py). A save taken then would leave them out of `last`;
# one killed mid-way leaves them there until the next restore releases them.
# Either way this tick is skipped, so `last` keeps those windows.
if [[ "$(jq '[.[] | select(.workspace.name == "special:omasession-restore")] | length' <<<"$clients")" != 0 ]]; then
    err "windows are parked for a restore -- session left untouched"
    exit 3
fi

# A browser restart is the one live-session transition that cannot wait for a
# reboot restore: Chromium reopens its windows on the current workspace. The
# repair runs under this same lock, before capture, and only moves windows that
# already exist. A pending repair refuses this tick so the good pre-restart
# snapshot remains available for the next pass; publishing the flattened
# layout would erase the destinations we need to restore.
if [[ "$NAME" == "last" && "${OMASESSION_BROWSER_REPAIR:-true}" != "false" ]]; then
    repair_rc=0
    # Four supported browser classes may be observed in one tick. Each changed
    # instance gets a bounded eight-second title window, and each compositor
    # reread has its own short timeout; the outer budget is deliberately larger
    # than that sum so pending state can be published instead of being killed
    # before the helper persists it.
    repair_args=()
    if [[ "${OMASESSION_BROWSER_REPAIR_CHROME:-true}" == "false" ]]; then
        repair_args+=(--skip-app google-chrome)
    fi
    # Browsers excluded from restore (restoreExcludedApps) are left alone too.
    if [[ -n "${OMASESSION_EXCLUDED_APPS:-}" ]]; then
        while IFS= read -r skip_id; do
            [[ -n "$skip_id" ]] && repair_args+=(--skip-app "$skip_id")
        done < <(python3 "${BASH_SOURCE[0]%/*}/apps.py" browsers "$OMASESSION_EXCLUDED_APPS" | tr ',' '\n')
    fi
    if timeout --kill-after=5 90 python3 "${BASH_SOURCE[0]%/*}/browser_repair.py" \
            "$TOML" "$STATE_DIR" "${repair_args[@]}" <<<"$clients"; then
        :
    else
        repair_rc=$?
    fi
    if (( repair_rc == 3 )); then
        err "browser placement repair pending -- session left untouched"
        exit 3
    fi
    if (( repair_rc != 0 )); then
        err "browser placement repair failed -- session left untouched"
        exit 3
    fi
    # The helper may have moved windows. Capture a fresh, coherent screen so
    # the saved workspace/monitor pair describes the post-repair positions.
    if ! clients="$(timeout --kill-after=5 15 hyprctl clients -j 2>/dev/null)" || [[ -z "$clients" ]]; then
        err "cannot reread hyprctl clients after browser repair -- session left untouched"
        exit 3
    fi
fi

# Exclude temporary windows before the guard, capture and title sidecar share
# this client list. Omarchy's menu terminal is temporary too: opening it again
# would rerun its command.
if ! clients="$(jq '
        ["omasnap", "aquamarine", "org.omarchy.terminal"] as $temporary
        | map(select(((.class // "") as $c | $temporary | index([$c])) == null
                     and ((.initialClass // "") as $c | $temporary | index([$c])) == null))
        ' <<<"$clients")"; then
    err "cannot filter hyprctl clients -- session left untouched"
    exit 3
fi

# Presenting a Ghostty surface can switch tabs or move focus. Only an
# explicitly requested save may do it ("all"). "auto" (ghosttyAutoFolders)
# asks only when neither can happen. The answer belongs to this capture.
unset OMASESSION_GHOSTTY_SURFACE_MAP
surface_lookup=()
case "${OMASESSION_GHOSTTY_SURFACES:-false}" in
    all)  surface_lookup=(map) ;;
    auto) surface_lookup=(auto "$STATE_DIR") ;;
esac
if (( ${#surface_lookup[@]} )); then
    if surface_map="$(timeout --kill-after=5 20 \
        python3 "${BASH_SOURCE[0]%/*}/ghostty_surfaces.py" "${surface_lookup[@]}" <<<"$clients")"; then
        export OMASESSION_GHOSTTY_SURFACE_MAP="$surface_map"
    else
        err "could not match Ghostty surfaces -- some window directories may be missing"
    fi
fi

# Special workspaces (scratchpad) have negative ids and are excluded here, as
# they are in the replay: neither side can place them. A desktop whose windows
# are all scratchpadded therefore looks empty to this script, and the floor rule
# below will refuse to save it -- which preserves the previous session rather
# than erasing it. Deliberate; revisit only together with the replay.
count_screen="$(jq '[.[] | select(.mapped) | select(.workspace.id > 0)] | length' <<<"$clients")"
count_scratch="$(jq '[.[] | select(.mapped) | select(.workspace.id < 0)] | length' <<<"$clients")"

# Count [[window]] entries by actually parsing the file: a toml that no longer
# parses is a failed save, not a small one, and must not be published either.
toml_windows() {
    [[ -f "$1" ]] || { echo 0; return; }
    python3 - "$1" <<'PY' 2>/dev/null || echo -1
import sys, tomllib
with open(sys.argv[1], "rb") as fh:
    print(len(tomllib.load(fh).get("window", [])))
PY
}

# ── encenar, validar, publicar ───────────────────────────────────────────────
# capture.py escreve para o stdout -- não toca em arquivo nenhum, quem decide
# o destino é este script. Então ele nunca escreve sobre a sessão publicada:
# escreve numa geração lateral, que só vira `last` depois de validada.
#
# Isso substitui o backup-e-rollback anterior, que tinha um furo que a revisão
# encontrou: entre a escrita do toml e o rename do sidecar existia uma janela em
# que o par ficava dessincronizado, e o `trap EXIT` não cobre SIGTERM nem queda
# de energia -- exatamente os dois casos para os quais este plugin existe.
# Nomes internos vivem num namespace que o usuário não pode escolher. Antes o
# staging era "$NAME-staging" no mesmo espaço público: depois de `save
# work-staging`, um `save work` apagava e sobrescrevia aquela sessão do usuário
# com o próprio staging. Os locks eram diferentes e o arquivo era o mesmo.
case "$NAME" in
    omasession.*|*.prev|history-*)
        die "'$NAME' is reserved for internal use"
        ;;
esac
STAGING="omasession.staging.$NAME.$$"
STAGING_TOML="$SESSION_DIR/$STAGING.toml"
STAGING_SIDECAR="$SESSION_DIR/$STAGING.titles.json"
SAFE_FS_SS="${BASH_SOURCE[0]%/*}/safe_fs.py"

cleanup() {
    rm -f "$STAGING_TOML" "$STAGING_TOML.raw" "$STAGING_SIDECAR" "$STAGING_SIDECAR.raw" \
          "$SESSION_DIR/.$NAME.titles."* "${capture_err:-}"
}
trap cleanup EXIT

# Varre stagings órfãos de execuções que morreram sem rodar o trap -- SIGKILL e
# queda de energia não rodam trap nenhum. São inertes (nada os lê), mas
# acumulariam para sempre, e um diretório cheio de restos esconde o estado real.
#
# `kill -0 $PID` sozinho não basta: o PID codificado no nome do arquivo pode ter
# sido reciclado por QUALQUER outro processo do sistema entre a morte original e
# esta varredura -- medido, num teste que mata 8 saves em sequência, sobrando
# arquivos que `kill -0` via como "vivos" porque o número de PID já pertencia a
# outra coisa. `/proc/<pid>/comm` não resolve isso: é sempre "bash" para
# qualquer script bash invocado via `#!/usr/bin/env bash` (confirmado
# empiricamente -- o kernel/bash setam comm a partir do primeiro argv do exec,
# que é literalmente "bash", não o nome do arquivo). `/proc/<pid>/cmdline`
# carrega o caminho completo do script como segundo argumento e é o que de fato
# distingue esta execução de qualquer outra coisa que tenha herdado o PID.
# O padrão cobre tanto o par publicável (.toml/.titles.json) quanto os
# arquivos que só existem enquanto a captura está em andamento
# (.toml.raw/.titles.json.raw, escritos antes do rename para o nome final).
# Achado da revisão: um SIGKILL bem no meio da captura (linhas abaixo) deixava
# justamente esse tipo pra trás, e o padrão antigo -- só toml/titles.json --
# nunca casava com ele, então acumulava para sempre exatamente como a
# varredura existe para impedir.
for stale in "$SESSION_DIR"/omasession.staging.*; do
    [[ -e "$stale" ]] || continue
    [[ "$stale" =~ \.([0-9]+)\.(toml|toml\.raw|titles\.json|titles\.json\.raw)$ ]] || continue
    pid="${BASH_REMATCH[1]}"
    cmdline="$(tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null || echo "")"
    [[ "$cmdline" == *session-save.sh* ]] || rm -f "$stale"
done

# O stderr temporário do capture.py (.$NAME.capture-err.XXXXXX) não carrega
# pid nenhum no nome -- mktemp usa um sufixo aleatório, não o processo -- então
# a mesma checagem de /proc não se aplica. Mas por construção nenhuma execução
# em andamento pode estar usando um que já existia ANTES desta varredura: a
# variável só é populada mais abaixo, com um mktemp novo. Um que sobrevive até
# aqui é órfão de um SIGKILL de outra execução (própria ou de outro NAME) que
# não rodou o trap; a idade mínima é só para não correr atrás de um que outra
# execução concorrente, de outro NAME, tenha criado no mesmíssimo instante.
for stale in "$SESSION_DIR"/.*.capture-err.*; do
    [[ -e "$stale" ]] || continue
    [[ -n "$(find "$stale" -mmin +1 2>/dev/null)" ]] || continue
    rm -f "$stale"
done

count_old="$(toml_windows "$TOML")"
(( count_old >= 0 )) || { err "existing $NAME.toml does not parse -- treating as empty"; count_old=0; }

SELF_DIR="$(dirname "${BASH_SOURCE[0]}")"
# Ponto de troca só para o guard-cases.sh: substituir a captura de verdade por
# uma controlada é como se exercitam as decisões do guard sem depender de uma
# falha real. Sem isto o teste teria de simular uma tela quebrada de verdade
# para cada caso -- o que o antigo stub fazia interceptando `hyprresume` pelo
# PATH, um mecanismo que deixou de existir quando a captura passou a ser
# chamada por caminho, não por busca no PATH.
CAPTURE="${OMASESSION_CAPTURE:-$SELF_DIR/capture.py}"
rm -f "$STAGING_TOML"
capture_err="$(mktemp "$SESSION_DIR/.$NAME.capture-err.XXXXXX")"
# $clients por stdin, não uma segunda hyprctl dentro do capture.py: achado da
# revisão desta rodada. "O sidecar sai da MESMA leitura que decidiu o guard"
# (comentário mais abaixo) era garantido de graça enquanto o toml vinha de um
# binário externo que este script nunca invocava com os dados já em mão. Ler
# de novo por conta própria -- o que capture.py fazia antes desta correção --
# reabre exatamente a corrida que o comentário descreve: uma janela fechando
# ou abrindo entre as duas leituras faz count_new (desta leitura) e
# count_screen (da leitura de cima) discordarem por um motivo que não é nem
# save incompleto nem sessão vazia.
if ! timeout --kill-after=5 30 python3 "$CAPTURE" "$NAME" <<<"$clients" > "$STAGING_TOML.raw" 2>"$capture_err"; then
    err "capture failed: $(tail -3 "$capture_err")"
    rm -f "$capture_err" "$STAGING_TOML.raw"
    exit 3
fi
rm -f "$capture_err"
# Nome com o pid deste processo, não fixo -- risco bem mais baixo que os
# renames finais (um atacante teria de adivinhar o pid futuro pra pré-plantar
# um symlink), mas a mesma correção custa pouco a mais aqui: fechado junto.
python3 "$SAFE_FS_SS" rename "$SESSION_DIR" "$STAGING.toml.raw" "$STAGING.toml" \
    || die "could not stage the captured session"

# Cru, de propósito -- não é a mesma pergunta que "quantas janelas têm
# launch_cmd". A primeira versão desta correção contava só as com comando, e a
# rodada 5 achou o furo do outro lado: uma janela cujo resolvedor não dá conta
# (uma classe sem .desktop, sem cgroup, com /proc ilegível -- um app rodando
# como outro usuário) é uma condição ESTÁVEL, a mesma janela recusando a cada
# tick, não uma escrita parcial transitória que o próximo tick resolve. Contar
# só resolvidas faz o guard tratar as duas a mesma coisa, e a sessão inteira
# fica sem salvar enquanto aquela janela existir -- pior que perder só ela.
# Cobertura crua continua pegando o caso que ela existe para pegar (escrita
# parcial de verdade); o "sem comando" já chega ao painel por outro caminho:
# captured.py lê `launch_cmd` do MESMO toml publicado e marca a janela como
# não resolvível, sem depender de o guard ter recusado nada.
count_new="$(toml_windows "$STAGING_TOML")"

# As duas regras. Cobrem acidentes diferentes e nenhuma implica a outra.
#
#   piso        nunca publicar uma sessão vazia sobre uma populada. É o caso do
#               boot: a captura é fiel a uma tela que ainda não subiu, e
#               publicá-la apaga o trabalho de ontem.
#   cobertura   o que foi escrito tem de dar conta da tela de onde foi tirado.
#
# A regra de cobertura substitui uma anterior que comparava também com a
# contagem já salva ("menor que a tela E menor que o que havia"). A revisão
# achou o furo: com `old=1, screen=6, new=1` as duas condições falhavam e a
# sessão de uma janela era publicada. Pior, o sidecar vem da mesma leitura e
# teria as 6 -- um par carimbado com a mesma geração, coerente por selo e
# incoerente por conteúdo. O selo daria ao defeito uma aparência de correção.
#
# Comparar só com a tela também resolve isso por construção: ou as duas metades
# cobrem a mesma captura e publicam juntas, ou nada publica. E quem fechou
# janelas de verdade continua salvando, porque aí count_new == count_screen.
if (( count_new < 0 )); then
    err "capture produced a session that does not parse -- previous session kept"
    exit 3
fi
if (( count_new == 0 && count_old > 0 )); then
    err "refusing to overwrite $count_old saved window(s) with 0 (screen: $count_screen)"
    exit 3
fi
if (( count_new < count_screen )); then
    err "refusing an incomplete save: $count_new window(s) written, $count_screen on screen"
    # Escotilha, porque uma recusa permanente também é uma falha: se nesta
    # máquina o `hyprctl clients` nunca dá conta de alguma janela, sem isto o
    # usuário fica sem sessão nenhuma, o que é pior que uma sessão parcial
    # declarada.
    if [[ "${OMASESSION_ALLOW_PARTIAL:-}" != "1" ]]; then
        err "  set OMASESSION_ALLOW_PARTIAL=1 to publish partial sessions on this machine"
        exit 3
    fi
    err "  publishing anyway (OMASESSION_ALLOW_PARTIAL=1)"
    PARTIAL=1
fi

# Um selo igual nos dois arquivos. Dois renames não são uma transação, então em
# vez de fingir que são, o par carrega de que geração cada metade veio e o
# replay pode detectar um par rasgado em vez de restaurar meia sessão achando
# que está inteira.
PARTIAL="${PARTIAL:-0}"
GENERATION="$(date -u +%s%N)"
printf '\n[omasession]\ngeneration = "%s"\n' "$GENERATION" >> "$STAGING_TOML"

# O sidecar sai da MESMA leitura que decidiu o guard: contar de uma leitura e
# gravar de outra deixa janelas aparecerem ou sumirem entre as duas, e decide o
# guard sobre evidência diferente da que ele protege.
monitors="$(timeout --kill-after=5 15 hyprctl monitors -j 2>/dev/null || echo '[]')"
# `partial` viaja com o par. Sem isto a escotilha publicava um toml de uma
# janela ao lado de um sidecar de seis, os dois com o mesmo selo -- o "coerente
# por selo e incoerente por conteúdo" que esta rodada acabou de identificar como
# o pior caso, reintroduzido pela própria escotilha. Quem lê precisa saber que a
# cobertura das duas metades não é a mesma.
jq --arg when "$(date -u +%FT%TZ)" --arg gen "$GENERATION" \
   --argjson partial "$PARTIAL" --argjson written "$count_new" \
   --argjson mons "$monitors" '{
    when: $when,
    generation: $gen,
    partial: ($partial == 1),
    windowsWritten: $written,
    # Geometry too, so a preview can draw the screens as they were: position in
    # the layout, size in pixels, scale, rotation (transform), shown workspace.
    monitors: [ $mons[]? | {id, name, description, x, y, width, height, scale,
                           transform, activeWorkspace: .activeWorkspace.id} ],
    windows: [ .[]
        | select(.mapped) | select(.workspace.id > 0)
        | . as $w
        | {class, title, pid, address,
           workspace: .workspace.id,
           monitor: .monitor,
           monitorName: (($mons[]? | select(.id == $w.monitor) | .name) // null),
           at, size, floating} ]
}' <<<"$clients" > "$STAGING_SIDECAR.raw"

# O que só um processo vivo sabe dizer: o diretório real de cada terminal, ou
# por que ele não é recuperável. Depois do reboot isso não existe em lugar
# nenhum.
timeout --kill-after=5 30 python3 "$(dirname "${BASH_SOURCE[0]}")/annotate.py" "$STAGING_SIDECAR.raw" > "$STAGING_SIDECAR" \
    2>/dev/null || python3 "$SAFE_FS_SS" rename "$SESSION_DIR" "$STAGING.titles.json.raw" "$STAGING.titles.json" \
        || die "could not stage the sidecar"
rm -f "$STAGING_SIDECAR.raw"

# Durabilidade não é atomicidade, e o rename só garante a segunda. capture.py
# escreve para o stdout, não para disco -- quem decide se o conteúdo chega ao
# disco de fato é este script, e sem isto um corte de energia logo após o save
# publica um arquivo cujo conteúdo ainda está só no page cache -- e queda de
# energia é metade do motivo deste plugin.
#
# E a falha do fsync IMPEDE publicar. A versão anterior a engolia com `|| true`
# e publicava assim mesmo, anunciando uma durabilidade que não tinha conseguido:
# ENOSPC ou EIO reportado no flush virava sucesso silencioso.
sync_path() {
    python3 -c '
import os, sys
fd = os.open(sys.argv[1], os.O_RDONLY)
try:
    os.fsync(fd)
finally:
    os.close(fd)' "$1"
}
if ! sync_path "$STAGING_TOML" || ! sync_path "$STAGING_SIDECAR"; then
    err "could not flush the new session to disk -- not publishing it"
    exit 3
fi

# A geração anterior só é substituída por um par que se prova inteiro. A versão
# anterior copiava incondicionalmente: se uma publicação morresse entre os dois
# renames, a tentativa seguinte promovia esse par RASGADO a `.prev` e destruía
# o único fallback bom que existia.
pair_is_whole() {
    local toml="$1" side="${1%.toml}.titles.json"
    [[ -f "$toml" && -f "$side" ]] || return 1
    local gt gs
    gt="$(sed -n 's/^generation = "\(.*\)"/\1/p' "$toml" | tail -1)"
    gs="$(jq -r '.generation // ""' "$side" 2>/dev/null)" || return 1
    [[ "$gt" == "$gs" ]]
}

# cp -p seguiria um symlink plantado em $NAME.prev.* (ao contrário de
# rename(), copy segue o destino) -- achado de quando o usuário pediu pra
# fechar todos os pontos que sobraram da revisão do HANCORE-linux. Mesmos
# nomes relativos a SESSION_DIR que o resto do arquivo já usa por caminho
# absoluto; safe_fs.py é quem abre por descritor a partir daqui.
if pair_is_whole "$TOML"; then
    python3 "$SAFE_FS_SS" copy "$SESSION_DIR" "$NAME.toml" "$NAME.prev.toml" \
        || die "could not back up $TOML to .prev"
    python3 "$SAFE_FS_SS" copy "$SESSION_DIR" "$NAME.titles.json" "$NAME.prev.titles.json" \
        || die "could not back up $SIDECAR to .prev"
    sync_path "$SESSION_DIR/$NAME.prev.toml" || true
    sync_path "$SESSION_DIR/$NAME.prev.titles.json" || true
elif [[ -f "$TOML" ]]; then
    err "the session being replaced is not a whole pair -- keeping the older fallback"
fi

# mv sem -T aninha dentro de um destino que for (ou apontar para) um
# diretório em vez de substituir o nome -- reproduzido ao vivo com o mv real
# desta máquina, a mesma classe de bug já achada e corrigida no
# lib/browser_policy.py. safe_fs.py's rename usa os.rename() com dir_fd dos
# dois lados, que troca a entrada do diretório sem nunca seguir o que ela
# apontava.
python3 "$SAFE_FS_SS" rename "$SESSION_DIR" "$STAGING.toml" "$NAME.toml" \
    || die "could not publish $TOML"
# Ponto de pausa determinístico: a janela entre os dois renames dura
# microssegundos, e um kill em instante aleatório praticamente nunca cai nela.
# Sem isto o caminho do par rasgado não é testável, e um caminho não testado é
# uma afirmação, não uma garantia.
[[ -n "${OMASESSION_TEST_PAUSE_BETWEEN_MV:-}" ]] && sleep "$OMASESSION_TEST_PAUSE_BETWEEN_MV"
python3 "$SAFE_FS_SS" rename "$SESSION_DIR" "$STAGING.titles.json" "$NAME.titles.json" \
    || die "could not publish $SIDECAR"
sync_path "$SESSION_DIR" || err "published, but the directory flush failed -- durability uncertain"

# Keep a thinned-out history of `last` (lib/history.py). Losing a history
# entry must never fail the save that just succeeded.
if [[ "$NAME" == "last" ]]; then
    python3 "${BASH_SOURCE[0]%/*}/history.py" snapshot "$SESSION_DIR" || err "history snapshot skipped"
fi

extra=""
(( count_scratch > 0 )) && extra=", $count_scratch scratchpad window(s) not saved"
if (( PARTIAL )); then
    say "$NAME -- PARTIAL: $count_new of $count_screen window(s) written$extra"
else
    say "$NAME -- $count_new window(s) + titles$extra"
fi
