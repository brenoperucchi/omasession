# 007 — Trazer de volta o programa que rodava dentro do terminal

**Status:** aberto. Pesquisa feita em 2026-10-21, só leitura, no host: os
terminais instalados e a forma de retomar `claude` e `codex`. Decidido com o
usuário no mesmo dia: os terminais suportados são **foot e kitty**, com ou sem
tmux dentro. Nenhum código escrito ainda; lab em andamento.

## O pedido

Hoje o OmaSession reabre cada terminal no workspace e no cwd certos
(`resolve.child_cwd`, plano 003) e reanexa a sessão tmux certa (plano 005).
Não reabre o que rodava dentro dele. O Herdr faz isso para os panes dele: depois
do reboot, cada pane volta no cwd salvo com o agente retomado na mesma conversa
(`claude --resume <id>`, `codex resume <id>`). A ideia é levar essa parte para
os terminais comuns, ou pelo menos para um terminal, e dizer no README: "com o
terminal X, até os programas dentro do terminal voltam".

## O fluxo real do host (2026-10-21)

- Seis janelas `foot`, cada uma com `foot -- tmux new -A -s N`, e `claude`
  rodando em vários panes.
- O `tmux-resurrect` e o `tmux-continuum` estão configurados, mas **não salvam
  desde 2026-02-26**: o link `~/.local/share/tmux/resurrect/last` aponta para
  um arquivo que não existe mais. Causa provável: o tmux carrega
  `~/.tmux.conf` e depois `~/.config/tmux/tmux.conf`, e o segundo redefine
  `status-right` (linha 105). O continuum salva por um gancho que ele injeta
  no `status-right`, e o valor em vigor não tem esse gancho. É config do
  usuário, fora deste plano, mas significa que hoje nem o texto dos panes
  volta. O plano não pode depender do resurrect.
- Um `foot` com `herdr`, que restaura os próprios panes. Fica de fora.
- O kitty está instalado (0.48.2) e configurado com
  `allow_remote_control socket-only` e `listen_on unix:/tmp/kitty-{kitty_pid}`,
  mas não estava aberto.

## O que a pesquisa achou

### Achar o programa (vale para qualquer terminal)

O campo 8 (`tpgid`) de `/proc/<shell>/stat` dá o grupo em primeiro plano do
tty. Conferido nos panes tmux do host: apontou certo para `claude`, `nvtop`,
`ssh` e para o próprio `bash` quando estava no prompt.

Limites:

- Com tmux, o filho do terminal é o `tmux: client`. O programa só aparece
  descendo pelos panes (`#{pane_pid}`), que é o caminho do plano 005.
- Com um processo para várias janelas (Ghostty, kitty), o `/proc` não diz qual
  shell é de qual janela. No Ghostty isso foi visto no host: 2 janelas com o
  mesmo pid e 2 filhos `bash`.
- Num `ssh`, o programa remoto não aparece.

### Retomar o Claude Code

- `~/.claude/sessions/<pid>.json` existe para cada processo vivo, com
  `sessionId`, `cwd` e `procStart`. O `procStart` é igual ao campo 22 de
  `/proc/<pid>/stat` (conferido em 3 pids), o que protege contra pid
  reutilizado. O formato é interno e não documentado.
- O `--resume <id>` do cmdline não serve: em 3 de 37 processos ele mostrava a
  sessão de quando o processo nasceu, e o json já estava na atual (depois de um
  `/clear` ou `/resume`). O Herdr concorda com o json.
- "O jsonl mais recente do diretório" também não serve: havia dois `claude`
  vivos no mesmo cwd em três projetos.
- Para reabrir: `claude --resume <sessionId>` no cwd da sessão, que é o que o
  Herdr faz.

### Retomar o Codex (0.163.0)

- Com `--no-daemon`, o processo deixa aberto o próprio
  `~/.codex/sessions/AAAA/MM/DD/rollout-…-<uuid>.jsonl`. Conferido em 8
  processos, inclusive dois no mesmo cwd.
- No modo padrão, quem segura os rollouts é o daemon `app-server`, e a TUI não
  abre nenhum. O banco `state_5.sqlite` tem `id`, `cwd` e `rollout_path`, mas
  nenhum pid. Sobra o `resume <id>` do cmdline, que pode estar velho.
- Para reabrir: `codex resume <uuid>` no cwd da thread (`payload.cwd` na
  primeira linha do rollout).

### Os terminais

| | programa em primeiro plano | scrollback | sessão própria |
|---|---|---|---|
| kitty 0.48.2 | `kitten @ ls`, por janela, com `foreground_processes` | `kitten @ get-text --extent all --ansi` | `save_as_session --use-foreground-process` |
| Ghostty 1.3.1 | não (só `+new-window` por D-Bus) | só por keybind | `window-save-state` só no macOS |
| foot 1.28 | não | só por keybind (`pipe-scrollback`) | não |
| alacritty 0.17 | não (`msg` só cria janela) | não | não |

O kitty é o único com API. Tudo o que está na linha dele saiu da documentação e
do código instalado em `/usr/lib/kitty`, sem teste: não havia kitty aberto.
Nenhum dos quatro repõe scrollback sozinho no Linux. O Herdr também não repõe:
quem redesenha a conversa é o próprio agente ao retomar.

## Decisão: foot e kitty, com ou sem tmux

O foot não tem plugin nem API (só `shell=`, OSC 7/133, `toplevel-tag` e os
`pipe-*` por atalho, `man 5 foot.ini`), mas não precisa: sem o modo servidor,
cada janela é um processo com um shell só, e o `/proc` acha o programa sem
ambiguidade. O kitty junta várias janelas num processo, mas o `kitten @ ls`
diz o que roda em cada uma. Os dois viram o "terminal X" do README.

1. **foot sem tmux.** Janela → pid do foot → shell filho → `tpgid` → `claude`
   ou `codex`. O `footclient` (modo servidor) fica de fora: várias janelas num
   processo, sem API.
2. **kitty sem tmux.** `kitten @ ls` pelo socket `/tmp/kitty-<pid>` dá, por
   janela, o pid e o processo em primeiro plano. Falta casar a janela do kitty
   com o endereço do Hyprland (pergunta 4).
3. **tmux dentro de qualquer um dos dois.** O filho do terminal é o
   `tmux: client`; o OmaSession já acha a sessão (plano 005) e agora também
   anda pelos panes dela (`list-panes -s -F '#{pane_pid} ...'`) atrás dos
   agentes, guardando `janela.pane → agent`. Como o resurrect não está
   funcionando no host, o OmaSession não conta com ele: depois de reanexar a
   sessão, se o pane não existir mais, ele recria a janela/pane no cwd e roda
   o comando de retomada; se existir e estiver no prompt, manda o comando com
   `send-keys`.
4. **Em todos os casos:** no save, gravar `agent = {kind, session, cwd}`. No
   restore, abrir o shell do usuário no cwd da sessão rodando o comando de
   retomada. Ao sair do agente, o usuário fica no shell, como no Herdr.
5. **Scrollback:** só no kitty (`kitten @ get-text --extent all --ansi`), e só
   se a medição mostrar que repor com `cat` fica legível. No foot, sem tmux,
   não há como.
6. **Panes do Herdr:** ignorar qualquer agente cuja árvore de processos passe
   pelo servidor do Herdr. Ele já cuida desses.

### O que nunca fazer

- **Nunca re-executar o comando em primeiro plano tal como estava.** A própria
  documentação do kitty avisa que `--use-foreground-process` reexecutaria um
  `rm` ou `mv`. Só voltam programas de uma lista fechada, com um comando de
  retomada montado por nós: `claude --resume <id>`, `codex resume <id>`.
- **Não copiar as flags do processo original.** Uma `--dangerously-skip-permissions`
  ou `--yolo` do processo de antes não vai para o comando de retomada. O agente
  volta com as permissões padrão, e quem quiser mais liga na mão.
- **Não chutar a sessão.** Sem json por pid (Claude) ou sem rollout aberto
  (Codex com daemon), a janela volta como hoje, só no cwd, e o log diz o motivo.
- **Não digitar em pane ocupado.** O `send-keys` só vai para pane em que o
  processo em primeiro plano é o shell. Texto mandado a um pane com algo já
  digitado é concatenado e executado junto, a mesma lição dos incidentes com
  `/exit` nos panes do Herdr.

## Lab, 2026-10-21 (guest, kitty 0.48.2, foot 1.28, tmux 3.7c, Claude Code 2.1.306)

O guest não tem login no Claude, então o `claude` para no onboarding e **não
cria** `~/.claude/sessions/<pid>.json` (só um `<pid>.<hash>.key`). O que
depende de uma sessão real fica para o host.

1. **foot + tmux + retomada: a cadeia funciona.**
   `foot -D <cwd> -- tmux new -A -s <nome> -c <cwd> "bash -ic '<cmd>; exec bash'"`
   abriu o foot, criou a sessão tmux e rodou o `claude` no cwd certo, com o
   PATH do mise vindo do shell interativo. Isso cobre o caso do host, em que
   cada sessão tmux tem um pane só (`0:1.1 claude`, `2:1.1 claude`, ...): o
   `-A` reanexa se a sessão já existe e, se não existe (reboot sem
   resurrect), cria com o comando de retomada.
2. **kitty: casar janela com o Hyprland.** `platform_window_id` vem `null` no
   Wayland, e todas as janelas de um processo kitty têm o mesmo pid no
   Hyprland. O que funciona é a ordem de criação: o `id` das OS windows do
   kitty e o `stableId` do Hyprland (hexadecimal, comparar como número)
   crescem juntos. Medido com 4 janelas, uma delas fechada no meio e duas com
   o mesmo título: os 4 pares casaram, e o título confere em cada par. Precisa
   do socket: `--listen-on` ou `listen_on` na config (o host tem
   `listen_on unix:/tmp/kitty-{kitty_pid}`); sem ele, o kitty com várias
   janelas fica fora.
3. **kitty: o `kitten @ ls` dá o que precisa por janela:** `pid`, `cwd`,
   `foreground_processes` com cmdline, `at_prompt`, `last_reported_cmdline`,
   `created_at`.
4. **kitty: scrollback ida e volta funciona.** `kitten @ get-text --extent all
   --ansi` extraiu 300 linhas com as cores; uma OS window nova com
   `bash -c "cat dump.ansi; exec bash"` mostrou as 300 linhas e a cor,
   idênticas ao original fora o prompt novo no fim. Cuidado medido: numa janela
   minúscula (1 coluna, tela do lab dividida) o texto quebra em muitas linhas
   e o limite de scrollback do kitty descarta o começo (faltaram 77 linhas).
   Em janela de tamanho normal, nada se perdeu.

### Segunda rodada, com o Claude logado no guest (2026-10-21)

Cenário do host: dois `claude` no **mesmo cwd**, cada um numa sessão tmux de
um pane (`s1`, `s2`) dentro de um foot. s1 respondeu ABACAXI, s2 respondeu
BERINJELA, depois `/clear` no s2 e CENOURA.

5. **O mapa pane → sessão funciona.** `tmux list-panes -a` → `#{pane_pid}`
   (bash) → `tpgid` (campo 8) → `claude` → `~/.claude/sessions/<pid>.json`,
   com `procStart` (string no json) igual ao campo 22 do `/proc`. Os dois panes
   saíram com ids diferentes, e depois do `/clear` o json do s2 já apontava
   para a conversa nova.
6. **O json some quando o processo sai.** Depois do reboot pelo menu,
   `~/.claude/sessions/` estava vazio. Então o id precisa estar no snapshot
   periódico, gravado antes do reboot, e não sobra json velho para confundir.
7. **A retomada volta na conversa certa.** Depois do reboot, com o comando do
   item 1 montado a partir do mapa, o s1 voltou com ABACAXI e o s2 com
   CENOURA (a conversa de depois do `/clear`, não a BERINJELA). Ao sair com
   `/exit`, o pane ficou no `bash`, no mesmo cwd.
8. **kitty com o Claude de verdade.** Um processo kitty com duas OS windows,
   cada uma com `claude` no mesmo cwd e o mesmo título ("✳ Claude Code"):
   `foreground_processes` deu o pid de cada `claude`, o json deu o id, e a
   ordem de criação casou cada janela com o endereço do Hyprland.
9. **Sessão sem mensagem não tem conversa.** O json nasce quando o `claude`
   abre, antes de qualquer mensagem, mas o transcript
   (`~/.claude/projects/<slug>/<id>.jsonl`) só aparece com a primeira. Sem ele,
   `claude --resume <id>` responde "No conversation found". Regra: só gravar o
   id se o transcript existir (procurar por `~/.claude/projects/*/<id>.jsonl`,
   sem depender da regra do slug); sem transcript, o restore abre um `claude`
   novo naquele cwd.

## Perguntas que sobram

1. (respondida: itens 1 e 7.)
2. (respondida: item 6. O json some, o snapshot é a fonte.)
3. (respondida para sessão tmux de um pane: itens 5 e 7.) Falta: sessão tmux
   com várias janelas ou panes. Sem resurrect, o layout não volta; o primeiro
   passo cobre só sessões de um pane e registra as outras no log.
4. (respondida no lab: casar pela ordem de criação; scrollback volta.) Falta:
   abas e splits dentro de uma OS window do kitty. O Hyprland só vê a OS
   window; o primeiro passo cobre a janela ativa de cada uma.
5. Codex com daemon: onde rodam os hooks (`SessionStart`)? Se rodarem na árvore
   da TUI, um hook pequeno pode manter `pid → thread` para o OmaSession.

## Plano

1. **Lab, sem código:** responder as perguntas 1 e 2 no guest com um `claude`
   de verdade, se der para instalar lá. Se não der, no host, só leitura, com
   uma sessão descartável.
2. **Regressão primeiro**, em `test/`: árvore de `/proc` sintética com
   terminal, shell e `claude`, mais um `sessions/<pid>.json`.
   - O snapshot ganha `agent` com o id do json, não o do cmdline.
   - `procStart` diferente, json ausente, programa fora da lista e árvore que
     passa pelo Herdr: sem `agent`.
   - O comando de restore é montado com o id e o cwd, sem nenhuma flag do
     processo original.
3. **Código, passo 1 (terminal comum):** `resolve.py` acha o agente,
   `capture.py` grava, `replay.py` monta o comando. Cada decisão vai para o
   `last-restore.log`.
4. **Passo 2 (tmux):** depende da pergunta 3.
5. **Passo 3 (kitty):** depende da pergunta 4.
6. **README:** "com foot ou kitty, com ou sem tmux, o `claude` e o `codex`
   voltam na mesma conversa", só depois do lab dos três passos.
7. **Codex com daemon:** depende da pergunta 5. Até lá, só `--no-daemon` volta.

## Fora do escopo

- Repor scrollback em foot, Ghostty e alacritty: não há API.
- Ghostty, alacritty e `footclient`: sem API e com várias janelas por processo
  (Ghostty, `footclient`), ou sem nada (alacritty). Continuam voltando só no
  cwd.
- Consertar o tmux-continuum do usuário.
- Programas além de `claude` e `codex`. A lista pode crescer (`nvim` com
  sessão, `btop`), mas cada entrada precisa de um comando de retomada seguro.
- Agentes em panes do Herdr.
