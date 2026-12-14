# email-extractor — project instructions

Home Assistant add-on (Python) that extracts text from IMAP emails + attachments
(native parse + OCR, with AI-Vision routing) and writes PostgreSQL for n8n to read.
Replaces the fragile extraction that lived inside n8n.

## Deploy target

Runs as an HA add-on (amd64) on the **Home Assistant OS** box that also hosts n8n;
n8n reads the Postgres over the local docker network. The server host/IP, SSH and
IMAP credentials live in **local memory only** (not git) — never commit them; the
live values belong in the add-on options / `.env`.

## Architecture

- **Extractor (this add-on)** — read-only on IMAP, polls configured folders, dedups
  by `message_id`, extracts, stores originals on its volume, writes Postgres.
- **Postgres** — `messages` (extractor-owned; "done" is tracked by the `messages.processed`
  BOOLEAN column plus the `proc_status`/`proc_outcome` fields the `email_events` rollup
  trigger maintains), `attachments` (text + file URL + `needs_vision`). NO IMAP folder moves
  anywhere. (There is NO separate `processed` table — the original n8n-era one had 0
  consumers and was dropped in #331.)
- **n8n** — reads new messages by `status`, classifies (existing `Email Sorting`), runs AI
  Vision selectively on files fetched by URL, and records outcomes via `email_events` /
  `messages`. Forwards via SMTP using stored `raw_eml`. (The order + delivery-note
  categories — `ai_orders`/`static_orders`/`dodacie_listy` — are now owned by the Python
  engines; the dispatcher's trigger branches for them are disabled. Faktúry and reklamácie
  still run as n8n workflows.)

## Extraction strategy (validated by the 100-email spike)

Native text first (text-layer PDF, docx, xlsx, txt). PDF with no text OR garbage
(`(cid:`, mojibake, alpha-ratio < 0.55) → OCR. Images → OCR (`ces+slk+eng`, 300 DPI).
Low OCR confidence on image/scan → `needs_vision` (drop noisy text, route to Vision).
Skip decorative/banner/tiny images. See `docs/superpowers/specs/`.

## Dev workflow (airruleset)

- Two branches: `main` (production), `dev` (development). Work on `dev`, PR to `main`.
- Bump version first. CI (GitHub Actions): ruff + pytest + coverage; later builds the
  add-on image to GHCR. All gates green before merge; auto-merge on green (default).
- No real email data in git (`_spike_*`, `pipeline.py` are gitignored). Synthetic
  fixtures only in tests.
- **After `git commit -F <file>`, verify `git log -1 --format="%B"` matches the file
  you wrote** (#268 krok 1, 2026-08-12: one commit landed with the correct staged
  diff but a completely unrelated, hallucinated message — recovered via a sanctioned
  `git reset --soft HEAD~1` + re-commit, never `--amend`). Not reproduced on retry with
  everything on ONE bash line (stage, commit, any hook-bypass comment, no separate
  lines) — prefer that shape and always verify immediately after.
- **The git repo root is THIS directory** (`email_extract/`, containing this
  `CLAUDE.md`, `docs/`, `.claude/`) — ONE LEVEL ABOVE the `email-extractor/`
  subdirectory that `.github/workflows/ci.yml` treats as its `working-directory`
  (`app/`, `tests/`, `config.yaml`, `requirements*.txt` all live inside
  `email-extractor/`). `docs/autopilot-log.md` and every `.claude/rules/*.md` live at
  THIS root, not inside `email-extractor/docs/` — a session whose cwd is already
  `email-extractor/` (e.g. because it's mid-ticket there) must `cd ..` or use the
  absolute repo-root path to find/update them.

## Playbook router

Load the matching skill BEFORE working on that area (don't re-derive):
- n8n workflows / nodes / MCP → load `using-n8n-skills` then the matching `n8n-*` skill
- úprava n8n objednávkových workflow (statické objednávky, dodacie, faktúry, reklamácie) →
  `.claude/rules/n8n-workflow-edits.md` — načítaj PRED úpravou (nemá `paths:`, tie workflow
  nežijú v repozitári, takže sa nenačíta sám)
- problém/chyba popísaná v Odoo Discuss (dodacie/objednávky/reklamácie, aj s fotkami) → load `.claude/skills/odoo-reported-issues`
- extraction quality / OCR tuning → see `docs/superpowers/specs/` + the spike memory
- prílohy / formáty (xlsx, xls, ods, fods, csv) → `.claude/rules/extraction-formats.md` (auto-loads on `app/extract.py`)
- príloha ako odkaz (IceWarp SmartAttach `icw.li`, bezpečné stiahnutie, `app.reextract` pre už prijatý mail) (#506) → `.claude/rules/smartattach.md` (auto-loads on `app/smartattach.py`, `app/process.py`, `app/reextract.py`)
- AI objednávky (matching, korpus, CI gate) → `.claude/rules/orders-corpus.md` (auto-loads on `app/orders/**`)
- vlastné dodacie listy SLOVNORMAL zo skenera (nikdy neblokovať tlačiareň, rozhoduje vystaviteľ dokladu) (#519) → `.claude/rules/dl-own-issue.md` (auto-loads on `app/orders/dl_own_issue.py`, `dl_document.py`)
- faktúra ako dodací list (#485) — push príjemok z CODEXu, brána duplicity (tri verdikty: duplikát / review / posiela sa), per-dodávateľ zámok, fail-closed → `.claude/rules/codex-orders.md` sekcia #485 (auto-loads on `app/orders/invoice_dedup.py`, `dl_invoice.py`, `codex_receipts.py`, DL wiring)
- párovanie ZÁKAZNÍKA (`customer.resolve`) — viac-prevádzková rodina kariet, kmeň názvu (`_name_stem`), adresa doručenia NAD llm pickom, korpus-safety brána `owners==0`, anti-pattern doména (#435); viac predajní v jednom maile — identita predajne, pravidlá predajní, ulica len keď celý mail sedí na rodinu, naša doména nikdy nie je zákazník (#493) → `.claude/rules/customer-resolution.md` (auto-loads on `app/orders/customer.py`)
- zdroj kariet katalógu = LEN Postgres, Google tabuľka „EAN slovnormal" je ZRUŠENÁ (#383 — nikdy ju nečítaj); NOVÁ karta LEN výberom z CODEXu pri otázke („Vybrať kartu z CODEXu", `card_guard.add_from_codex`, #477 — písaná karta = 403 všade; záložky Produkty už len upravujú/mažú), alias/`doplnok` tri-state override, reopen expirovanej (#341) otázky → `.claude/rules/catalog-sources.md` (auto-loads on `app/orders/snapshot.py`, `app/httpapi_znalosti.py`, `app/orders/teach.py`, `app/orders/card_guard.py`)
- nasadenie na živý HA add-on + overenie cez Cloudflare tunel `https://email-pz.newlevel.media` (#470 — primárna cesta; ProxyFix + waitress `clear_untrusted_proxy_headers=False`, https 301 len z tunela) → `.claude/rules/deploy.md` (auto-loads on config.yaml/app/__init__.py/Dockerfile)
- lokálne spúšťanie pytest proti dev1 test-Postgres → `.claude/rules/local-testing.md` (auto-loads on `email-extractor/tests/**`)
- `git commit -F <scratch-file>` bezpečnosť (stale scratchpad obsah) → `.claude/rules/git-commit-hygiene.md` (auto-loads on `email-extractor/app/**`, `tests/**`, `config.yaml`)
- rozdelenie `app/httpapi.py` (#268) / charakterizačné testy → `.claude/rules/httpapi-characterization.md` (auto-loads on `app/httpapi*.py` a `test_httpapi_characterization.py`)
- rozdelenie veľkého modulu po zodpovednostiach — facade + re-export, byte-exact AST presun, charakterizačný test (#309: dl_worker.py, db_schema.py) → `.claude/rules/module-split-refactor.md` (auto-loads on `app/orders/dl_*.py`, `app/db_schema.py`, `test_dl_worker_public_api.py`)
- PR hlási `mergeable_state: "dirty"` hoci lokálny merge je čistý (criss-cross merge-base z fleet integrácie) → `.claude/rules/pr-merge-mechanics.md` (auto-loads on `app/**`, `tests/**`, `config.yaml`, `docs/autopilot-log.md`)
- typová kontrola (mypy brána v CI, oprava nálezu bez potlačenia, chirurgický per-modulový override) → `.claude/rules/type-checking.md` (auto-loads on `pyproject.toml`, `requirements-dev.txt`)
- schéma / migrácie (verzovaný `migrate.py` engine, `schema_version` ledger, pridanie novej revízie, self-healing baseline, `reapply_schema` test fixture) → `.claude/rules/schema-migrations.md` (auto-loads on `app/migrate.py`, `app/db.py`, `test_migrate.py`)
- `human_processing` sweep (#308 tichá jama — catch-all reality, BACKLOG_CUTOFF, ops routing, re-ask loop) → `.claude/rules/human-processing-sweep.md` (auto-loads on `app/orders/human_processing.py`)
- `pending_alerts` outbox — retencia po stavoch (`prune_delivered`/`purge_held` vzor), re-derive frozen `channel_id=0` na aktuálny ops kanál pri flush (#239/#319); ORION import pripomienka (`confirm.py`) počíta a vypisuje LEN súbory, ktoré ešte čakajú + prečo ich CODEX neprevezme (#476) ; DL zadaný v CODEXe ručne = terminálny `import_status='manual'` + 1 ops pokyn zmazať súbor (#494); vlákno skladu počuje každú vec RAZ — ❗ kontrola DL len cez `dl_events._post_review` (raz na DL + dôvod), DESADV „neprevzaté“ raz ráno, sken zjavne mimo DL nikam (#495) → `.claude/rules/dl-alerts.md` (auto-loads on `app/orders/dl_alerts.py`, `app/orders/confirm*.py`, `app/orders/dl_events.py`)
- vyčistenie ops backlogu (`human_processing` catch-all → reclassify na `no_processing`, session cookie cez /login, reverzibilné, nič sa nepustí) (#336/#338) → `.claude/rules/ops-backlog.md` (auto-loads on `app/orders/human_processing.py`, `app/httpapi*.py`)
- CODEX dôkaz o objednávkach (codex-bridge DuckDB read-only join/dedup, NICO→AEDIEAN most, neutrálne zavretie `mail` otázky bez `mail_rules`, push tool DI seam) (#342) + zoznam skladových kariet CODEXu a kontrola kódov kariet DL (full-replace push, fail-open 30 h, `codex_missing` hold, nástenka 409 + podobné CODEX karty, drift názvov, inštalácia push toolov na dev2) (#467) + tá istá kontrola pre ORDER súbory objednávok (#479) + synchronizácia kariet s CODEXom po každom pushi (názvy + prečíslovanie → oba katalógy + pamäte, identita cez `codex_card_bindings`, znovu použitý kód nikdy nepremenovať, dry-run prepínač `codex_sync_apply`, poistka `codex_sync_max_*`) (#478) → `.claude/rules/codex-orders.md` (auto-loads on `app/orders/codex_orders.py`, `app/orders/codex_cards.py`, `app/orders/card_guard.py`, `app/orders/codex_sync*.py`, `tools/codex_*_push.py`, `app/httpapi_codex.py`)
- úprava množstva/ceny riadku na nástenke tak aby POTVRDENÁ hodnota odišla (multi-question hold: persist na otázku + read-back všetkých pri shipe; `_num` odmieta ≤0; cena sa do ORIONu neposiela; zmena `ORDER_SCHEMA` = re-record len extraction cache) (#360) → `.claude/rules/board-line-edit.md` (auto-loads on `app/orders/hold.py`, `app/orders/teach.py`, `app/httpapi_orders_questions.py`, `app/httpapi_templates.py`)
- AI bezpečné zahodenie mailu, ktorý nie je objednávka ani dodací list (samostatný `mail_kind` klasifikátor na `orders==[]` vetve, brána = veľké AND s fail-safe „pýtaj sa", diakritické fold-first vetá, dry-run prepínač `ai_not_order_discard`, restore endpoint + „Zahodené AI" tab, `_discard_no_processing` obchádza `_finish`, ScriptedClient obsluhuje klasifikátor podľa `name`) (#376) → `.claude/rules/mail-kind.md` (auto-loads on `app/orders/mail_kind.py`, `app/orders/pipeline.py`, `app/httpapi_dashboard_data.py`)
- dlho-žijúca worker slučka drží vlastné spojenie → MUSÍ reconnectnúť na `psycopg.OperationalError` (Postgres spadne+zotaví sa, spojenie ostane zatvorené; incident #380 — 2h46m nulového spracovania) → `.claude/rules/worker-connection-lifecycle.md` (auto-loads on `app/main.py`, `app/orders/worker.py`)
- grounding dátumu dodania + DRŽANIE objednávky pri preklepe/vymyslenom dátume (napísaný deň nesedí s extrahovaným, napr. „14.8." + „pondelok" → 14.09.); #163 to zahadzovalo, #420 drží + `date` otázka s kandidátmi → `.claude/rules/date-grounding.md` (auto-loads on `app/orders/extract.py`, `pipeline.py`)
- tichá strata objednávky: `hold.place` NIKDY nedostane `matched=None` (drž na placeholder `Matched(unmatched)`, nikdy negatuj placeholder na `is_change` — otázku áno, placeholder nie); pád pipeline na finálnom pokuse MUSÍ pingnúť ops (`pending_alerts`, oba engine); reset spadnutej správy vyžaduje `attempts=0` (#431) → `.claude/rules/hold-crash-safety.md` (auto-loads on `app/orders/hold.py`, `pipeline.py`, `worker.py`, `static_worker.py`)
- jednotná nástenka `/nastenka` (blueprint `board`, jeden auth gate pre oba kľúče + admin, šablóny+JS v súboroch, `deleted_at` mäkké mazanie + `audit_log`, routes/services split; #449 lane 8 — staré stránky `/otazky`/`/otazky-dl`/`/znalosti` VYPNUTÉ, presmerúvajú na nástenku) → `.claude/rules/board.md` (auto-loads on `app/board/**`, `templates/board/**`, `static/board/**`); ktorá Odoo správa kam odkazuje (Otázky / História s detailom mailu / admin len ops) — tabuľka #473 v `board.md`, načítaj ju PRED úpravou odkazu v `report.py`/`dl_report.py`/`dl_alerts.py`
