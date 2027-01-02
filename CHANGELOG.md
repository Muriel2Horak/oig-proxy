# Changelog

<!-- markdownlint-disable MD024 -->

## [2.2.7]

- U boxů, které potvrzují místní příkazy bez časové značky, už druhá
  změna nemusí čekat na nové spojení. Jakmile box potvrdí příkaz a na
  stejném spojení ohlásí odpovídající změnu, proxy může poslat další
  požadavek při nejbližším vhodném dotazu boxu.
- Při přepínání režimu stačí po takovém potvrzení i zpráva o spuštění
  požadovaného režimu, například `HG I Start` pro Home 1. Samotné
  opakované potvrzení bez času další změnu nepotvrdí.

## [2.2.6]

- U některých boxů zůstalo místní ovládání ve stavu `cloud_evidence_pending`,
  i když box potvrdil obě změny z aplikace OIG. Tyto boxy v potvrzení
  neuvádějí čas. Proxy nově ověří i následnou událost změny stejného
  parametru na požadovanou hodnotu na stejném spojení.
- Při aktualizaci může proxy použít obě již potvrzené změny z místního
  archivu. Pokud jsou v něm úplné záznamy, nemusíte je znovu provádět.
  Samotné potvrzení bez času a bez odpovídající události nestačí.

## [2.2.5]

- Místní ovládání nově podporuje i boxy, které posílají tabulky bez
  `ver`. Dříve mohla diagnostika trvale hlásit `waiting_for_box`, i když
  se hodnoty senzorů normálně měnily.
- Proxy ověří formát příkazu z nejméně dvou různých zápisů z cloudu,
  které stejný box potvrdil. Využije místní archiv nebo nová potvrzení.
  Staré příkazy znovu neposílá. Při rozporu zůstává zápis zablokovaný.
- Událost `HG IV Start` nyní nastaví v Home Assistantu režim Home UPS
  stejně jako `HG IV-UPS Start`. Aktualizuje se senzor i ovladač `_cfg`.

## [2.2.4]

- Po výpadku se může místní ovládání znovu zpřístupnit i bez dalšího zápisu
  z cloudu. Proxy ověří nový profil `ver` ze šesti různých čerstvých rámců
  stejného boxu. Pokud zná verzi firmwaru, musí box potvrdit i její shodu.
- Proxy potřebuje dříve potvrzený a uložený formát příkazu. Pokud ho starší
  verze už smazala nebo jsou údaje v rozporu, je potřeba nový potvrzený
  zápis z cloudu. Staré příkazy se při obnově znovu neodesílají.
- V hybridním režimu už čekání na první data boxu neprodlužuje interval
  pro návrat ke cloudu. Ukončení starého prázdného spojení po úspěšném
  návratu už nepřepne proxy zpět do místního režimu.

## [2.2.3]

- Pokud DNS vrátí pro cloud adresu a port samotné proxy, doplněk se už
  nepřipojuje sám k sobě. Pro spojení s cloudem automaticky vyzkouší
  záložní DNS `1.1.1.1` a `8.8.8.8`.
- Když překlad selže, proxy ho zkusí znovu při dalším pokusu o spojení
  po alespoň 10 sekundách. Čekání nespotřebuje pokusy o doposlání historie.
- Po aktualizaci není potřeba měnit nastavení. DNS pro box i ostatní
  zařízení v domácnosti zůstává beze změny.

## [2.2.2]

- V nastavení DNS lze povolit jednotlivá přesná jména se soukromou adresou IPv4.
  Výchozí seznam je prázdný. Při chybě doplňkových záznamů zůstane v platnosti
  základní konfigurace pro Box. Zapnuté záznamy platí pro všechny klienty tohoto DNS.

## [2.2.0] - Unreleased

Hybridní režim po návratu cloudu průběžně předává živá měření a časově
omezuje doposílání historie. Proxy vyžaduje ověřený profil boxu pro místní
zápisy. Pokud po potvrzené změně chybí očekávaná hodnota, může jednou
zopakovat vyžádání parametrů i na stávajícím spojení.

Po vyčerpání pokusů o místní zápis může proxy bezpečně ukončit zablokované
spojení, pokud čeká další platný příkaz. Provozní změna měřeného limitu
baterie `BAT_CI` už sama nevyvolá vyžádání parametrů.

Lokální ovládání je součástí 2.2.0. Dostupné příkazy závisejí na výbavě boxu
a ověření zápisů. [Návod pro HA](docs/v2/local-control.md) ·
[Scénáře a automatizace](docs/v2/local-control-scenarios.md)

## [2.2.0-rc.15] - Unreleased

Když box potvrdí změnu nastavení a očekávaná hodnota chybí i 120 sekund
po vyžádání parametrů, proxy může parametry vyžádat ještě jednou na
stávajícím spojení. Potvrzený zápis se kvůli chybějící tabulce neopakuje.
Lokální ovládání zůstává experimentální.

[Poznámky k verzi pro uživatele Home Assistantu](addon/oig-proxy/CHANGELOG.md)

## [2.2.0-rc.14] - Unreleased

Lokální zápisy podporují i boxy, které posílají dotaz `IsNew` a měření
`tbl_actual` v jednom rámci. Proxy doručí původní rámec do OIG Cloudu
a při prostém `END` může využít odpověď k místnímu zápisu.
Lokální ovládání zůstává experimentální.

[Poznámky k verzi pro uživatele Home Assistantu](addon/oig-proxy/CHANGELOG.md)

## [2.2.0-rc.13] - Unreleased

Po návratu OIG Cloudu proxy posílá živá měření průběžně. Z historie vyřadí
měření starší než tři hodiny a ukončí doposílání dávky, pokud cloud odmítne
tři různé položky v řadě. Po prvním potvrzeném živém měření si může jednou
vyžádat čerstvé parametry boxu. Lokální ovládání zůstává experimentální.

[Poznámky k verzi pro uživatele Home Assistantu](addon/oig-proxy/CHANGELOG.md)

## [2.2.0-rc.12] - Unreleased

Po obnovení spojení s OIG Cloudem proxy předává nová měření hned, i když
ještě doposílá historii. Archivní položku po dvou neúspěšných pokusech
vyřadí a pokračuje další, takže jediná odmítnutá tabulka nezastaví frontu.
Vyřazená měření mohou v cloudovém grafu chybět.
Hybridní proxy zavře tiché místní spojení, pokud box nepošle svůj první
rámec. Po ukončení FMT boxem už proxy nečeká na starou hodnotu FMT.
Diagnostika rozlišuje důvod nedostupného lokálního zápisu a situaci,
kdy box potvrdil cloudový příkaz, ale neposlal výslednou hodnotu v události.
Lokální ovládání zůstává experimentální.

[Poznámky k verzi pro uživatele Home Assistantu](addon/oig-proxy/CHANGELOG.md)

## [2.2.0-rc.11] - Unreleased

Hybridní režim lépe obnovuje spojení s OIG Cloudem a po výpadku postupně
doposílá uložená měření. Proxy při změně nastavení počká na obvyklou tabulku
boxu a chybějící údaje si dovyžádá společně. Obnova ověřeného profilu
místního zápisu lépe pracuje s posunutými hodinami boxu.
Lokální ovládání zůstává experimentální.

[Poznámky k verzi pro uživatele Home Assistantu](addon/oig-proxy/CHANGELOG.md)

## [2.2.0-rc.10] - Unreleased

Proxy lépe rozpozná potvrzenou změnu režimu a potvrzení korekce fází při
pozdějším vyžádání parametrů. Fázové ovladače ukazují potvrzený zápis s časem
a zdrojem, senzory ukazují korekci, kterou box právě používá. Diagnostika OIG
zobrazuje aktivní varování a historii chyb s čitelnými popisy.
Lokální ovládání zůstává experimentální.

[Poznámky k verzi pro uživatele Home Assistantu](addon/oig-proxy/CHANGELOG.md)

## [2.2.0-rc.9] - Unreleased

Proxy může odeslat čekající místní příkaz `Setting` při ověřených dotazech
`IsNewSet`, `IsNewFW` a `IsNewWeather` na stávajícím TCP spojení s boxem.
Lokální ovládání zůstává experimentální.

[Poznámky k verzi pro uživatele Home Assistantu](addon/oig-proxy/CHANGELOG.md)

## [2.2.0-rc.8] - Unreleased

V hybridním režimu proxy při výpadku cloudu před výměnou dat zachová
spojení s boxem a obslouží ho místně. Během obnovy ověřuje cloud vždy
na jednom spojení a současně dál přijímá místní data.
Lokální ovládání zůstává experimentální.

[Poznámky k verzi pro uživatele Home Assistantu](addon/oig-proxy/CHANGELOG.md)

## [2.2.0-rc.7] - Unreleased

Experimentální lokální ovládání lépe využívá dotazy boxu na otevřeném
spojení, přijímá jednoznačnou událost boxu jako potvrzení příkazu a
rychleji ověřuje profil `ver` při posunutém čase.

[Poznámky k verzi pro uživatele Home Assistantu](addon/oig-proxy/CHANGELOG.md)

## [2.2.0-rc.6] - Unreleased

Předběžná verze experimentálního lokálního ovládání přidává obnovu po upgradu
z potvrzeného zápisu v archivu, rychlejší synchronizaci Home Assistantu
a cloudu a navazující příkazy na delších spojeních s boxem.
Korekce všech tří fází přijímají hodnoty v surovém formátu U16.
Telemetrie zohledňuje krátká spojení v celém intervalu a převádí český
čas událostí boxu do UTC.

[Poznámky k verzi pro uživatele Home Assistantu](addon/oig-proxy/CHANGELOG.md)

## [2.2.0-rc.3] - Unreleased

> [!WARNING]
> **Experimentální předběžná verze. Nastavení měníte na vlastní odpovědnost.**
> Na jednom fyzickém boxu jsme u tohoto kandidáta v hybridním režimu ověřili
> živá data, spojení s cloudem a místní změnu Home 1 → Home 2 → Home 1.
> Zkoušky proudu, přetoků a korekcí na této instalaci proběhly s prototypem.
> Chování na dalších boxech a firmwarech zatím není ověřené. Odpovídáte za zvolené
> hodnoty a za jejich dopad na nabíjení baterie, spotřebu a dodávku do sítě.
> Každou změnu nejdřív vyzkoušejte ručně na své instalaci a ověřte její dopad.

### Jak lokální ovládání zapnout

1. V Home Assistantu otevřete **Nastavení → Aplikace → OIG Proxy → Nastavení**
   a povolte `control_mqtt_enabled`. Lokální změny jsou ve výchozím nastavení
   vypnuté. Chcete-li řídit proud nebo přetoky, nastavte také příslušné stropy
   podle své instalace. Fázové korekce se povolují samostatně.
2. Pro první zprovoznění použijte hybridní režim. Nechte proxy přijmout
   aktuální data i údaj o firmwaru boxu a proveďte jednu běžnou změnu z cloudu,
   kterou box potvrdí. V MQTT entitách ověřte `control_ver_ready` ve stavu
   `on` a `control_ver_reason` ve stavu `ready`.
3. V registru entit vyhledejte svůj box pod integrací **MQTT**. Hodnotu měňte
   entitou s příponou `_cfg` a výsledek ověřte v odpovídajícím senzoru.
   Obě entity zobrazují potvrzenou hodnotu boxu.

### Co můžete z Home Assistantu ovládat

- **Režim boxu.** V ovladači režimu zvolte Home 1, Home 2, Home 3, Home UPS,
  Home 5 nebo Home 6 podle možností boxu. Při první zkoušce ověřte změnu i
  návrat. Home 5 a Home 6 zatím čekají na fyzické ověření.
- **Nabíjení ze sítě v Home UPS.** Pokud potřebujete zvýšit nabíjecí výkon,
  například nad 2,4 kW, přepněte do Home UPS, vyčkejte na potvrzení režimu a nastavte
  maximální proud nabíjení ze sítě (`AAC_MAX_CHRG`). Hodnotu zvolte podle
  limitů své baterie a instalace, nejvýše 125 A. Zkontrolujte potvrzený limit
  a skutečný proud baterie. Po další změně režimu limit zkontrolujte znovu.
- **Přetoky a vybíjení baterie do sítě.** Nejdřív nastavte a ověřte limit
  přetoku ve wattech. Dodávku do sítě povoluje `TO_GRID`. Pro vybíjení baterie
  použijte `GRID_PV_ON` při výrobě FVE a `GRID_PV_OFF` bez výroby. Ověřte
  příznak i naměřený tok do sítě a dodržte povolený limit přetoků.
- **Fázové korekce L1, L2 a L3.** Po povolení odpovídající volby se dají
  nastavit hodnoty `P_CAL_R/S/T`. L1 dovoluje 0, 50, 75 a 90. L2 a L3 dovolují
  zápis pouze 90. Pokud L2 nebo L3 zobrazuje například 75, zapište si původní
  hodnotu. Tato verze ji přes MQTT neumí obnovit. Jednotka korekce není ověřená.

### Aktualizace a automatizace

Po aktualizaci nebo změně firmwaru mohou místní automatizace čekat na ověření
boxu. Stejný stav zkontrolujte po restartu. Ověření vychází z dat vašeho boxu
a firmwaru. Po úspěšném ověření jsou místní zápisy dostupné i bez cloudu, pokud
proxy stále hlásí připravenost. V automatizaci před dalším krokem čekejte
s časovým limitem na potvrzenou hodnotu, zejména mezi Home UPS a změnou proudu.
Box může přijmout příkaz během několika sekund od odeslání a novou hodnotu
odeslat do HA až o několik minut později. Před opakováním příkazu zkontrolujte
jeho výsledek a čas poslední potvrzené hodnoty.

[Návod k lokálnímu ovládání se snímky z Home Assistantu a příklady skriptu a MQTT](docs/v2/local-control.md)

## [2.2.0-rc.2] - Unreleased

### Added
- Enable AC charge current and grid export controls using limits set for the installation. Read-only and configuration entities share confirmed Box state and preserve their MQTT identifiers.
- Allow installations with a verified `MAXFG` mapping to update the configured export limit from fresh Box observations after a direct parameter baseline.

## [2.2.0-rc.1] - Unreleased

### Changed
- Local MQTT control learns and verifies the Setting checksum for each Box and firmware context before sending a write. Fresh evidence is required after a profile changes or the proxy restarts.
- Offline writes use the Box's setting poll, followed by the Box ACK and the proxy's timed END. Returning to hybrid closes the old offline connection so the Box can reconnect to the cloud.
- The proxy restores confirmed MQTT states after a restart and reports the result of individual settings. Review the supported controls and check that automations wait for a confirmed state when they depend on a setting being applied.
- Box writes require the existing `control_mqtt_enabled` option and a ready profile. Check both after upgrading if local automations depend on Box writes.

## [2.1.2] - 2026-08-13

### Fixed
- Proxy status now publishes the four cloud connection counters advertised to Home Assistant and republishes their missing-key-safe MQTT discovery definitions, preventing recurring template warnings from older retained discovery payloads.
- Proxy mode discovery now has a retained `proxy_control` state payload, so the Home Assistant mode select restores its state after reconnects.
- Removed retained discovery for three legacy writable inverter limits whose safe bounds are not validated and the obsolete binary `BAT_DI` entity, and expanded the validated boiler HDO energy range to include the live 500,000 Wh value.
- Removed the rejected legacy proxy-mode sensor discovery and corrected four static energy parameters so Home Assistant no longer treats them as cumulative energy sensors.
- Made the status timestamp overwrite test deterministic instead of relying on two adjacent wall-clock reads being distinct.

## [2.1.0] - 2026-06-09

### Changed
- **Offline ACK odpovědi srovnané s cloudem**: v offline režimu proxy odpovídá na `IsNewSet`, `IsNewWeather` i `IsNewFW` přes `END + Time/UTCTime + GetActual` (jako cloud) místo holého `ACK`/`END`. Řeší zaseknutí BOXu ve smyčce `IsNewSet` a zbytečné reconnecty na novějších scénářích.
- **Sjednocený setting-frame builder**: online (`build_setting_frame`) i offline (`TwinDelivery.build_setting_xml`) cesta nyní generují identický formát — `msg_id` v pásmu 14M, `DT` odvozené z `id_set` v českém civilním čase, `TSec` ≥ `id_set`. Konec tiché divergence mezi online/offline settingy (offline cesta startovala na 13M).

### Fixed
- **Bezpečnost – validace control zápisů**: 17 settings ve `CONTROL_WRITE_WHITELIST` nemělo `SettingConstraint`, takže procházely přes MQTT control bez kontroly rozsahu/typu. Tyto klíče (`V_MIN_AC`, `V_MAX_AC`, `F_MIN_AC`, `F_MAX_AC`, `GRID_PV_ON/OFF`, `TO_GRID`, `PRLL_OUT`, `P_ADJ_STRT`, `OFFSET`, `P_CAL_*`, `AAC_MAX_CHRG`, `V_CUT_GRID`, `V_RE_GRID`, `A_MAX_DIS_HYB`) jsou z whitelistu odebrané, dokud nebudou mít definované meze. **BREAKING: tyto klíče už nejde zapsat přes MQTT control.**
- **Capture DB bloat**: `FrameCapture._iso_now` srovnán s prune cutoffem (bez mikrosekund), takže se hraniční řádky správně promazávají podle retention.

### Removed
- **Mrtvý kód** bez produkčních volajících napříč `protocol`/`proxy`/`twin`/`telemetry`/`mqtt`/`sensor`: duplicitní frame buildery v `protocol/frame.py`, `should_queue_frame`, nedosažitelná `has_queued_data` větev, `session_inflight`, `get_first_pending`, `record_pairing_confidence`, `is_terminal_step`, `switch_mode`, `get_current_mode`, `send_discovery_for_table`, `get_warnings`, mrtvá (a malformovaná) `TwinSetting.build_setting_xml`.
- **Duplicity** sjednoceny: `is_stronger_ack`/ACK-precedence logika, identické `online`/`hybrid` větve v `apply_configured_mode`.

### Deploy
- `deploy_to_haos.sh`: doplněn `proxy/dns_resolve.py` do `DEPLOY_FILES` (latentní fresh-deploy mezera).

## [2.0.10] - 2026-04-21

### Fixed
- **Release quality gate cleanup**: hardening of async cancellation handling, optional MQTT lifecycle guards, cleanup of the MQTT discovery dead conditional, and removal of hardcoded DNS-upstream literals so the `release/v2.0.9 -> main` SonarCloud quality gate can pass cleanly.

## [2.0.9] - 2026-04-09

### Fixed
- **Confirmed setting state sync**: když Box potvrdí změnu nastavení přes `tbl_events` nebo ACK inflight settingu, proxy nyní přepublikuje potvrzenou hodnotu zpět do MQTT/HA state přes existující `FrameProcessor` merge cestu. Nastavené entity tak po cloud změně okamžitě ukazují potvrzený stav Boxu místo čekání na další plný refresh tabulky.
- **Generic transport frame filtering**: setting transport framy a ACK/END metadata (`ID`, `NewValue`, `Confirm`, `TblItem`, `ID_Server`, `mytimediff`, `TSec`, `Rdt`, `Tmr`, ...) už se obecně neberou jako senzorická data. Tím mizí warningy `Missing sensor_map entry` pro `tbl_box_prms`, `tbl_invertor_prms`, `tbl_invertor_prm1` a podobné setting tabulky, aniž by bylo potřeba hardcodovat konkrétní tabulky.
- **Twin setting XML self references**: opravena chyba v `TwinSetting.build_setting_xml`, kde se při skládání XML používaly neexistující lokální proměnné místo `self.value`, `self.table` a `self.key`.

### Added
- **Project docs import**: do repa přidány `docs/v2/`, `AGENTS.md` a zdrojový workbook `docs/CBB Box - modbus TCP.xls`, se srovnanými odkazy na aktuální `addon/oig-proxy` layout a cloud endpoint.

## [2.0.8] - 2026-04-02

### Fixed
- **Bridge DNS migration**: vestavěný dnsmasq override nyní následuje nastavený `target_server` místo hardcoded `oigservis.cz`, takže změna na `bridge.oigpower.cz` v HA konfiguraci skutečně přesměruje BOX na lokální proxy. Defaultní cloud host byl přepnut na `bridge.oigpower.cz` a při tomto cíli zůstává zachovaný kompatibilní alias `oigservis.cz` pro starší instalace během migrace.

## [2.0.7] - 2026-03-27

### Fixed
- **Telemetrie detailu**: znovu napojeny request/response statistiky i detailní session/error metriky pro dashboard. `ProxyServer` nyní dostává `telemetry_collector` z `main.py`, zapisuje `record_request()` / `record_response()` / `record_frame_direction()` pro frame statistiky a při ukončení spojení nebo chybě připojení zapisuje také `record_box_session_end()`, `record_cloud_session_end()`, `record_error_context()` a `record_offline_event()`. Díky tomu se znovu plní panely pro počet tabulek, session délky, latest sessions, cloud failure reasons a error context.

## [2.0.6] - 2026-03-27

### Fixed
- **DNS loop pro Python proxy**: `asyncio.open_connection` používal systémový resolver (`/etc/resolv.conf` → HA supervisor DNS → zákazníkův router), který mohl vracet HA IP místo skutečné cloud IP (router má override `oigservis.cz → HA IP` pro BOX). Python proxy se tak připojovala sama na sebe. Přidán `dns_resolve.resolve_a_record()` — raw UDP DNS query přímo na `DNS_UPSTREAM` (default `8.8.8.8`), obejde systémový resolver. `cloud_host` se resolvuje jednou při startu serveru a kešuje jako `_cloud_ip`.

## [2.0.5] - 2026-03-27

### Fixed
- **BOX reconnect storm / FD exhaustion**: po EMFILE situaci kernel TCP backlog nahromadil stovky čekajících spojení (~1340/s), která se po restartu proxy vyroutila najednou — event loop strávil veškerý čas přijímáním a event-loop pipeline se nikdy nedostala ke zpracování. Přidán limit `max_concurrent_connections` (default 5, konfigurovatelný přes `MAX_CONCURRENT_CONNECTIONS` env var nebo config.json). Překračující spojení jsou okamžitě uzavřena před vstupem do state machine — `_active_connection_count` je dekrementován na všech exit cestách.

## [2.0.4] - 2026-03-27

### Fixed
- **FD leak / `[Errno 24] No file descriptors available`**: při každém připojení BOXu (~15 s) se otevíralo TCP spojení do cloudu, které po odpojení BOXu zůstávalo otevřené — `asyncio.gather` čekal na oba pipe tasky, ale cloud nezavřel spojení ihned po přijetí FIN. Po ~512 cyklech proces vyčerpal file descriptory a přestal přijímat nová spojení. Opraven přechodem na `asyncio.wait(FIRST_COMPLETED)` + cancel zbývajícího tasku — cloud socket je nyní uvolněn okamžitě po odpojení BOXu.
- **Cleanup v early-return cestách**: `_active_connections`, `_box_connected` a `box_peer` se nyní správně resetují i v offline/cloud-error větvích kde se dříve vracelo bez cleanup.

## [2.0.3] - 2026-03-27

### Fixed
- **MQTT reconnect**: po restartu HA nebo MQTT brokeru se `availability: online` republišuje pro všechna dříve zaznamenaná `device_id` (ne jen pro aktuálně připojené) — entity v HA již nemizí po reconnectu
- **Telemetrie `device_id`**: `TelemetryCollector` nyní okamžitě aktualizuje `device_id` při prvním naučení z BOX framu — fleet dashboard již neukazuje `device_id = "unknown"` u existujících instalací

## [2.0.2] - 2026-03-27

### Fixed
- **Verze v telemetrii**: verze se již nečte z hardcoded řetězce `"2.0.0"`, ale dynamicky z `config.json` přes `Config.version` — fleet dashboard nyní zobrazuje správnou verzi
- **`device_id = "unknown"` na fresh install**: `ProxyStatusPublisher` dostává `initial_device_id` z `DeviceIdManager` při startu; status publish s prázdným `box_device_id` je eliminován
- **Okamžité naučení `device_id`**: při prvním přijatém BOX framu se `status_publisher` a `telemetry_collector` aktualizují synchronně ještě před dalším publish cyklem

## [2.0.1] - 2026-03-27

### Changed
- Bump verze z 2.0.0 na 2.0.1 (drobné opravy konfigurace)

## [2.0.0] - 2026-03-26

### Breaking Changes
- **Complete modular rewrite (V2)**: monolithic `addon/oig-proxy` replaced with fully modular architecture
  - Source reorganized into packages: `mqtt/`, `proxy/`, `protocol/`, `sensor/`, `twin/`, `telemetry/`, `capture/`
  - Old V1 source archived to `addon/oig-proxy-v1-archive`
  - CI scripts, pytest, deploy script all updated to V2 paths

### Added
- **Twin Architecture**: Unified DigitalTwin for setting management
  - TwinMQTTHandler subscribing to `oig_local/+/+/set`
  - Automatic SA (Send All) queueing after successful setting completion
  - MQTT state publishing to `oig_local/oig_proxy/twin_state/state` (retained)
  - Session-based Twin activation in ONLINE mode; HYBRID/OFFLINE support via `should_route_settings_via_twin()`
  - 5 new HA sensors: `twin_queue_length`, `twin_inflight_tx`, `twin_last_command_status`, `twin_session_active`, `twin_mode`
- **361 unit tests** covering all V2 modules (up from V1 baseline)
- **SonarQube self-hosted quality gate**: PASSED on first V2 scan

### Fixed
- **Control Settings**: OFFLINE mode commands no longer blocked when BOX is not sending data continuously — commands work as long as TCP connection is active (regression from v1.3.9)
- **OFFLINE Mode Setting Delivery**: Setting frames now queued and delivered in response to BOX IsNewSet polls, matching cloud protocol flow expected by BOX firmware

### Changed
- `pytest.ini`: `testpaths` updated to `tests/v2`
- `sonar-project.properties`: sources and tests updated to V2 paths
- `deploy_to_haos.sh`: updated for V2 modular file structure; `deploy_v2_to_haos.sh` removed
- `ci/ci.sh`: pylint and mypy scan V2 package directories; stale V1 security test references removed

## [1.6.0] - 2026-02-11

### Security
- **Telemetry**: Increased instance hash length from 16 to 32 characters (128 bits of entropy) for better collision resistance
- **Security Testing**: Implemented comprehensive security testing framework with 56 tests (25 unit + 31 penetration)
- **Secret Detection**: Added Gitleaks configuration for detecting hardcoded secrets in code
- **Dependency Scanning**: Added Safety for Python dependency vulnerability checking
- **Advanced SAST**: Added Semgrep with 11 custom rules for OIG Proxy-specific security issues
- **Container Scanning**: Added Trivy for container and dependency vulnerability scanning

### Added
- **Local CI Script** (`ci/ci.sh`): Run same checks as GitHub CI locally with flags (`--no-tests`, `--no-security`, `--no-lint`, `--sonar`)
- **GitHub Security Scan Workflow**: Daily security scan with all tools (Bandit, Safety, Semgrep, Trivy, Gitleaks)
- **Security Unit Tests** (`tests/test_security.py`): 25 tests for telemetry, control API, session management, input validation, secrets, replay protection, encryption, and network security
- **Penetration Tests** (`tests/test_penetration.py`): 31 tests simulating SQL injection, XSS, command injection, XML injection, path traversal, LDAP injection, buffer overflow, Unicode attacks, DoS, session hijacking, DNS rebinding, man-in-the-middle, null byte injection, format string attacks, integer overflow, and rate limiting attacks
- **Documentation**: Complete CI/CD overview (`docs/CI_CD_OVERVIEW.md`) and security testing guide (`docs/SECURITY_TESTING.md`)

### Changed
- **Telemetry**: Instance hash now uses 32 characters (128 bits) instead of 16 characters (64 bits) for improved security against collision attacks
- **CI/CD**: Local CI script mirrors GitHub CI with same tools and checks
- **CI/CD**: GitHub Actions workflows now run security scans daily (2 AM UTC) and on push/PR

### Removed
- **Monitoring/Telemetry Relics**: Removed all monitoring infrastructure relics from repository (separate project)
  - `tools/monitoring/playwright/` (Playwright tests for Grafana dashboards)
  - Grafana dashboard JSON files (5 files from `analysis/`)
  - Grafana API and patching scripts (3 files from `analysis/`)
  - Dashboard fix scripts (5 files from `analysis/`)
  - Window metrics/Telegraf scripts (6 files from `analysis/`)
  - Telemetry backend scripts (2 files from `analysis/`)
  - Test/utility scripts (3 files from `analysis/`)
  - Documentation (2 files from `analysis/`)
  - Total: 27 files deleted, 509 lines removed

### Security Checklist
- [x] Instance hash is 32 characters (128 bits)
- [x] No hardcoded passwords in code
- [x] No hardcoded tokens in code
- [x] Telemetry timestamp includes timezone
- [x] Telemetry buffer has limits
- [x] Control API listens on localhost by default
- [x] Cloud session uses locks
- [x] Parser handles XML injection
- [x] Bandit scanning integrated
- [x] Safety scanning integrated
- [x] Gitleaks scanning configured
- [x] Unit security tests implemented
- [x] Penetration tests implemented
- [x] Semgrep scanning integrated
- [x] Trivy scanning integrated
- [x] CI/CD security workflow created
- [x] Local CI script created (same as GitHub CI)

## [1.5.3] - 2026-02-09

### Fixed

- Telemetry: avoid MQTT "session taken over" reconnect loops by stopping the old MQTT
  client before creating a new one and forcing a clean session.

## [1.5.2] - 2026-02-09

### Fixed

- Telemetry: do not permanently disable telemetry when `DEVICE_ID=AUTO` starts with an
  empty device id; telemetry begins sending once the device id is inferred.

## [1.5.1] - 2026-02-06

### Fixed

- HYBRID: only mark cloud success after a valid ACK; prevent fail counter reset on
  connect-only failures (e.g., immediate disconnect).

## [1.5.0] - 2026-02-06

### Added

- Telemetry: hybrid online/offline session tracking in window metrics (state, start/end,
  duration, reason).

### Changed

- HYBRID: attempt cloud once per retry interval even while offline; fallback
  to local ACK only after failed probe.
- HYBRID: retry interval default shortened to 60s.

## [1.4.9] - 2026-02-06

### Changed

- HYBRID: attempt cloud once per retry interval even while offline; fallback
  to local ACK only after failed probe.
- HYBRID: retry interval default shortened to 60s.

### Older

- Older entries have been trimmed for brevity.

- **REPLAY režim** kompletně odstraněn - proxy již neodesílá cached framy do cloudu.

### Changed

- **Stealth mode default**: `CLOUD_HEALTH_CHECK_ENABLED` nyní defaultně `false` - žádné TCP heartbeaty na cloud.
- **Stealth mode default**: `LOCAL_GETACTUAL_ENABLED` nyní defaultně `false` - žádné extra dotazy na BOX.
- Proxy je v základu plně transparentní a nedetektovatelná cloudem.

## [1.3.30] - 2026-01-26

### Added

- Add-on volba `cloud_queue_enabled` (defaultně vypnuto) pro úplné vypnutí ukládání/replay do cloudu.
- CI: nový workflow pro unit testy + coverage, Bandit security scan a SonarCloud.

### Changed

- Pokud je `cloud_queue_enabled` vypnuto, fronta se při startu automaticky vyčistí.
- Pylint workflow běží i na `pull_request`.
- Sonar config: `sonar.python.version` sjednoceno na 3.11.

## [1.3.29] - 2026-01-17

### Added

- Add-on volba `clear_cloud_queue_on_start` pro vymazání cloud fronty při startu.
- REPLAY: debug log payloadu pro neúspěšné odeslání (truncated).

### Changed

- REPLAY: při resetu cloud spojení přepíná proxy do OFFLINE a čeká na HC.
- REPLAY: běžné socket chyby nelogují traceback (jen warning).

## [1.3.28] - 2026-01-03

### Changed

- Pylint konfig a úpravy kódu pro čistý lint.
- Úpravy test double/MQTT helperů kvůli cache a state topicům.
- Úpravy DNS helperu a capture queue hooků pro testy a coverage běh.

## [1.3.27] - 2026-01-03

### Added

- Log sanitizace citlivých hodnot (tokeny/hesla) v logování.

### Changed

- Rozšířené unit testy a drobná zlepšení spolehlivosti testů.
- Sonar/SonarCloud: doplněné parametry skriptů a dokumentace pro běh analýz.

## [1.3.18] - 2025-12-22

- Opravy chyb a drobná vylepšení.

## [1.3.17] - 2025-12-21

### Fixed

- Opravy chyb a drobná vylepšení stability

## [1.3.16] - 2025-12-21

## [1.3.15] - 2025-12-20

### Added

- Optimistické aktualizace MQTT stavů po potvrzení změny z BOXu (control)

## [1.3.14] - 2025-12-20

### Added

- Offline režim: uplatnění hned po startu při `force_offline`

## [1.3.13] - 2025-12-20

### Added

- Offline režim: konfigurační volba `force_offline` pro zapnutí/vypnutí

## [1.3.12] - 2025-12-19

### Fixed

- Add-on build: přidán chybějící modul pro skládání frame zpráv (oprava chyby při buildování image v HA Supervisoru)

## [1.3.11] - 2025-12-19

### Added

- Control přes MQTT: topic `oig_local/oig_proxy/control/set` + `.../result` (queue, dedupe, noop, whitelist, timeouts)

### Fixed

- Control enable bez UI: fallback flag `/data/control_mqtt_enabled`
- Stabilita: `Connection reset by peer` se bere jako normální odpojení BOXu (ne ERROR)
- Control: oprava regex parsování `tbl_events` Setting řádků (unbalanced parenthesis)

### Changed

- MQTT discovery: správné groupování zařízení pro `tbl_boiler_prms`, `tbl_recuper_prms`, `tbl_aircon_prms`, `tbl_h_pump_prms`, `tbl_wl_charge_prms`
- Přejmenování zařízení `Nabíjení` → `Wallbox`

## [1.3.10] - 2025-12-17

### Fixed

- MQTT discovery: odstraněn deprecated `object_id` (nahrazen `default_entity_id`), aby HA přestal logovat warningy
- MQTT timestamp senzory: hodnoty bez timezone se publikují jako ISO8601 s timezone (oprava `Invalid datetime`)
- MQTT publish: de-dupe stejných payloadů per-topic, aby se neprodukoval zbytečný `state_changed` spam
- Proxy status loop: MODE/PRMS se publikuje periodicky jen pokud je pending (po změně/restartu/reconnectu)

## [1.3.9] - 2025-12-16

### Fixed

- OFFLINE: `END` rámce typu `Reason=All data sent` se už vůbec nequeueují do CloudQueue (cloud na ně typicky neodpovídá), aby zbytečně nespouštěly REPLAY
- Dev: detekce dostupnosti MQTT klienta bez importu `paho` (mypy/VS Code už nehlásí chybějící stuby)

## [1.3.8] - 2025-12-16

### Added

- Add-on volba `capture_raw_bytes` (env `CAPTURE_RAW_BYTES`) pro ukládání hrubých bajtů (`raw_b64`) do `/data/payloads.db` pro low-level analýzu

### Fixed

- REPLAY: `defer()` respektuje `timestamp` jako `not_before` a task necyklí jeden frame donekonečna
- REPLAY: problematické `END` rámce typu `Reason=All data sent` se při opakovaném timeoutu zahodí (cloud na ně typicky neodpovídá), aby neblokovaly replay frontu

## [1.3.7] - 2025-12-16

### Added

- Add-on option `cloud_ack_timeout` (env `CLOUD_ACK_TIMEOUT`) pro max čekání na ACK z cloudu v ONLINE režimu

### Fixed

- Stabilnější BOX ↔ proxy spojení: rychlý fallback na lokální ACK + queue při zpomalení/timeoutu cloudu (méně reconnectů BOXu)
- REPLAY se spouští i když vznikne fronta v ONLINE (periodický edge-case), aby se CloudQueue nezasekla plná
- REPLAY se neblokuje na jednom problematickém framu (defer)
- CloudQueue FIFO determinismus: výběr i drop nejstaršího podle `timestamp, id`

## [1.3.6] - 2025-12-15

### Added

- Perzistence snapshotu tabulek (`tbl_*` kromě `tbl_actual`) do `/data/prms_state.json` pro obnovu po restartu
- Re-publish uloženého snapshotu po startu a po MQTT reconnectu (senzory nečekají desítky minut až hodiny na `*_prms`)
- Obnova `device_id` při `DEVICE_ID=AUTO` z uloženého stavu (MODE/table snapshot)

## [1.3.2] - 2025-12-12

### Fixed

- **sensor_map.json**: Změna `entity_category` z `config` na `diagnostic` pro 127 senzorů
  - HA nepřijímá `entity_category: config` pro binary_sensor a sensor entity
- **sensor_map.json**: Oprava jednotek z `MWh` na `kWh` pro roční senzory:
  - `AC_PY` (Síť - Dodávka rok)
  - `EN_YEAR` (Spotřeba - Odběr rok)
  - `ETOCAR_Y` (Wallbox - Energie rok)
  - `ETOCAR_PVB_Y` (Wallbox - Z FVE/bat. rok)
  - `ETOCAR_G_Y` (Wallbox - Ze sítě rok)
- **config.py**: Přidány chybějící `DEVICE_NAMES` mapování:
  - `pv` → "FVE"
  - `grid` → "Síť"
  - `load` → "Spotřeba"
  - Entity se nyní správně přiřazují do odpovídajících zařízení

## [1.3.1] - 2025-12-11

### Added

- Modularizace kódu (proxy.py, mqtt_publisher.py, cloud_manager.py, utils.py)
- Device mapping v sensor_map.json pro rozdělení entit do zařízení
- Capture payloads do SQLite databáze

## [1.3.0] - 2025-12-10

### Added

- Initial modular release
