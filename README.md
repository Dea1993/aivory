# aivory

Sandbox Podman rootless polimorfico per coding agent (**Claude Code**, **Codex**, **Antigravity CLI**).

Ogni ambiente è descritto da un **profilo TOML** (`~/.config/aivory/profiles/<nome>.toml`) configurabile tramite **wizard TUI in Textual**. Puoi montare uno o più repository (`rw` o `ro`), scegliere quali agenti, toolchain, pacchetti extra e servizi sidecar installare, e personalizzare le maschere segreti.

## Garanzie di sicurezza

- **Podman rootless**: utente mappato al tuo UID (`keep-id`), root filesystem in sola lettura, `cap_drop: ALL`, `no-new-privileges`.
- **Rete configurabile + override `--squid`**: di default reti `internal` senza accesso diretto a internet né ai servizi dell'host (ogni agente raggiunge solo il proprio provider via Squid con allowlist). Puoi abilitare l'accesso diretto alla rete nel profilo durante `aivory init`/`config` e forzare comunque Squid per un singolo avvio con `aivory --squid`.
- **Sandbox bubblewrap interna personalizzabile**: abilita/disabilita bubblewrap (`bwrap`/`codex sandbox`/`agy --sandbox`), personalizza `excludedCommands`, `allowWrite`, `denyRead`, policy di approvazione/bypass e accesso di rete interno alla sandbox.
- **Mascheramento segreti fail-closed**: preset generico personalizzabile (`.git`, `.env*`, chiavi/certificati, `secrets/`, credenziali cloud, `readonly_paths` su config agenti/editor), tracking inode contro rename e verifica all'avvio.
- **Multi-repository con `session-git` isolato**: le `.git` reali restano invisibili; ogni repo `rw` ottiene un proprio `session-git` con un singolo commit baseline, accessibile trasparentemente tramite il wrapper `git`.
- **Policy agenti non scavalcabili**: `AGENTS.md`, managed settings e hook `guard.py` vengono generati dinamicamente in `~/.local/state/aivory/<profilo>/generated/` (mai scritti nei tuoi repository).

## Requisiti

- Linux con **Podman rootless** (>= 4.7)
- **podman-compose** (o `docker-compose` v2)
- **Python >= 3.11** (con modulo `venv`)
- Opzionale per `Ctrl+V` screenshot: `wl-clipboard` (Wayland) oppure `xclip` (X11)

## Installazione

```bash
cd /percorso/di/aivory
./install.sh
```

Lo script crea/riusa `.venv`, installa `aivory` in modalità editable (`pip install -e .`), collega `~/.local/bin/aivory` e ricorda i prossimi passi.

## Quick start

```bash
aivory init          # wizard TUI Textual (salva la bozza in JSON e riprende se interrompi)
aivory init --fresh  # ricomincia da zero ignorando un'eventuale bozza
aivory build         # costruisce l'immagine minima per agenti/toolchain scelti
aivory doctor        # esegue l'autotest di sicurezza dentro il container
aivory               # avvia l'agente predefinito
```

## Gestione profili e multi-repository

```bash
aivory profile list
aivory profile use <nome>
aivory profile show [nome]
aivory config [nome]
aivory profile add-repo ~/Projects/altro-repo --ro
aivory profile rm-repo altro-repo
aivory profile delete <nome>
```

I profili vivono in `~/.config/aivory/profiles/<nome>.toml`.  
Gli artefatti generati (`Dockerfile`, `compose.yml`, `compose.masks.yml`, `generated/AGENTS.md`, policy, log, browser, memoria persistente) vivono in `~/.local/state/aivory/<nome>/`.

## Comandi principali

```bash
aivory [-p <profilo>] [-r <repo>] [--squid] ...  seleziona profilo, repo iniziale o forza Squid per questo avvio
aivory [claude|codex|agy] [args...]    avvia un agente
aivory shell [agent]                  bash nel sandbox
aivory run [agent] -- <cmd...>        esegue un comando nel sandbox
aivory login [agent]                  login / API key
aivory browser [agent] [opts] [prompt] agente con browser live noVNC
aivory psql|mariadb|mysql|redis|valkey|mongosh [args...]  CLI dei sidecar
aivory logs [target]                  segue l'output salvato da `make <target>`
aivory doctor [agent]                 autotest completo
aivory status                         configurazione e container attivi
aivory build [--force]                (ri)costruisce l'immagine
aivory update                         aggiorna immagini base e CLI agenti
aivory proxy-log [agent]              log del proxy Squid
aivory db-reset [service]             azzera il volume del DB sandbox
aivory down                           ferma proxy e sidecar
```
