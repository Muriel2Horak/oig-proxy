<!-- markdownlint-disable MD025 -->

# 2.2.7

- U boxů, které potvrzují místní příkazy bez časové značky, už druhá
  změna nemusí čekat na nové spojení. Jakmile box potvrdí příkaz a na
  stejném spojení ohlásí odpovídající změnu, proxy může poslat další
  požadavek při nejbližším vhodném dotazu boxu.
- Při přepínání režimu stačí po takovém potvrzení i zpráva o spuštění
  požadovaného režimu, například `HG I Start` pro Home 1. Samotné
  opakované potvrzení bez času další změnu nepotvrdí.

# 2.2.6

- U některých boxů zůstalo místní ovládání ve stavu `cloud_evidence_pending`,
  i když box potvrdil obě změny z aplikace OIG. Tyto boxy v potvrzení
  neuvádějí čas. Proxy nově ověří i následnou událost změny stejného
  parametru na požadovanou hodnotu na stejném spojení.
- Při aktualizaci může proxy použít obě již potvrzené změny z místního
  archivu. Pokud jsou v něm úplné záznamy, nemusíte je znovu provádět.
  Samotné potvrzení bez času a bez odpovídající události nestačí.

# 2.2.5

- Místní ovládání nově podporuje i boxy, které posílají tabulky bez
  `ver`. Dříve mohla diagnostika trvale hlásit `waiting_for_box`, i když
  se hodnoty senzorů normálně měnily.
- Proxy ověří formát příkazu z nejméně dvou různých zápisů z cloudu,
  které stejný box potvrdil. Využije místní archiv nebo nová potvrzení.
  Staré příkazy znovu neposílá. Při rozporu zůstává zápis zablokovaný.
- Událost `HG IV Start` nyní nastaví v Home Assistantu režim Home UPS
  stejně jako `HG IV-UPS Start`. Aktualizuje se senzor i ovladač `_cfg`.

# 2.2.4

- Po výpadku se může místní ovládání znovu zpřístupnit i bez dalšího zápisu
  z cloudu. Proxy ověří nový profil `ver` ze šesti různých čerstvých rámců
  stejného boxu. Pokud zná verzi firmwaru, musí box potvrdit i její shodu.
- Proxy potřebuje dříve potvrzený a uložený formát příkazu. Pokud ho starší
  verze už smazala nebo jsou údaje v rozporu, je potřeba nový potvrzený
  zápis z cloudu. Staré příkazy se při obnově znovu neodesílají.
- V hybridním režimu už čekání na první data boxu neprodlužuje interval
  pro návrat ke cloudu. Ukončení starého prázdného spojení po úspěšném
  návratu už nepřepne proxy zpět do místního režimu.

# 2.2.3

- Pokud DNS vrátí pro cloud adresu a port samotné proxy, doplněk se už
  nepřipojuje sám k sobě. Pro spojení s cloudem automaticky vyzkouší
  záložní DNS `1.1.1.1` a `8.8.8.8`.
- Když překlad selže, proxy ho zkusí znovu při dalším pokusu o spojení
  po alespoň 10 sekundách. Čekání nespotřebuje pokusy o doposlání historie.
- Po aktualizaci není potřeba měnit nastavení. DNS pro box i ostatní
  zařízení v domácnosti zůstává beze změny.

# 2.2.2

- V nastavení DNS lze povolit jednotlivá přesná jména se soukromou adresou IPv4.
  Výchozí seznam je prázdný. Při chybě doplňkových záznamů zůstane v platnosti
  základní konfigurace pro Box. Zapnuté záznamy platí pro všechny klienty tohoto DNS.

# 2.2.0

> Nastavení boxu měníte na vlastní odpovědnost. Před aktualizací si zazálohujte
> doplněk. Změnu ověřte ručně na svém boxu, než na ni navážete automatizaci.

- **Místní ovládání v Home Assistantu.** Na podporovaných boxech můžete
  měnit režim, minimum baterie, povolené parametry nabíjení a přetoků
  i ovládat připojený bojler a jeho SSR výstupy.
  Pro zápis musíte povolit lokální řízení a proxy musí ověřit profil boxu.
- **Synchronizace po změně.** Když očekávaná hodnota chybí, proxy si
  vyžádá parametry. Pokud tabulka nepřijde ani do 120 sekund, vyžádání
  jednou zopakuje. Může k tomu využít stejné spojení. Provozní změna
  měřeného limitu baterie `BAT_CI` sama dotaz nevyvolá.
- **Čekající místní příkazy.** Když oba pokusy o předchozí zápis vyprší,
  může proxy po dokončené výměně s cloudem uvolnit zablokované spojení.
  Nový platný příkaz počká na další spojení boxu.
- **Návrat cloudu.** Hybridní režim předává nová měření i během doposílání
  historie. Při obnově vynechává měření starší než tři hodiny a ukončí
  dávku, pokud cloud odmítne tři různé položky v řadě.
- **Diagnostika.** Stav ověření zápisů, aktivní varování a nedávné
  záznamy najdete v zařízení **Diagnostika OIG**.

<!-- markdownlint-disable MD013 -->
[Místní ovládání v Home Assistantu](https://github.com/Muriel2Horak/oig-proxy/blob/2.2.0/docs/v2/local-control.md) ·
[Scénáře a automatizace](https://github.com/Muriel2Horak/oig-proxy/blob/2.2.0/docs/v2/local-control-scenarios.md) ·
[Hybridní režim a historie](https://github.com/Muriel2Horak/oig-proxy/blob/2.2.0/docs/v2/proxy_modes.md)
<!-- markdownlint-enable MD013 -->

# 2.2.0-rc.15

> **Experimentální lokální ovládání OIG Boxu.** Nastavení měníte na vlastní
> odpovědnost. Před aktualizací si zazálohujte doplněk a změny nejdřív
> ověřte ručně na svém boxu.

- **Synchronizace po změně.** Když box změnu potvrdí, ale do 120 sekund
  od vyžádání parametrů nedodá očekávanou hodnotu, proxy vyžádání jednou
  zopakuje. Může k tomu využít další vhodný dotaz na stejném spojení.
- **Potvrzený režim.** Proxy kvůli chybějící tabulce potvrzený příkaz
  k přepnutí režimu neposílá znovu. Čerstvou tabulku s novou hodnotou
  předá do OIG Cloudu po běžné cestě.

[Místní ovládání v Home Assistantu](https://github.com/Muriel2Horak/oig-proxy/blob/2.2.0-rc.15/docs/v2/local-control.md)

# 2.2.0-rc.14

> **Experimentální lokální ovládání OIG Boxu.** Nastavení měníte na vlastní
> odpovědnost. Před aktualizací si zazálohujte doplněk a změny nejdřív
> ověřte ručně na svém boxu.

- **Dobití AC a další místní zápisy.** Proxy umí využít i dotaz boxu
  `IsNewFW`, `IsNewSet` nebo `IsNewWeather`, který nese aktuální měření.
  Podporu vybírá podle formátu rámce.
- **Měření a změny z cloudu.** Původní rámec s měřením putuje přímo do
  OIG Cloudu. Lokální příkaz může následovat po prostém `END` pro první
  kombinovaný dotaz na spojení. Pokud cloud pošle změnu nastavení, počasí
  nebo údaje pro hodiny boxu, proxy je předá a místní příkaz počká na
  další vhodný dotaz.

[Místní ovládání v Home Assistantu](https://github.com/Muriel2Horak/oig-proxy/blob/2.2.0-rc.14/docs/v2/local-control.md)

# 2.2.0-rc.13

> **Experimentální lokální ovládání OIG Boxu.** Nastavení měníte na vlastní
> odpovědnost. Před aktualizací si zazálohujte doplněk. Změny nejdřív ověřte
> ručně na svém boxu. Home Assistant se zapnutými automatickými aktualizacemi
> může tuto verzi nainstalovat sám.

- **Živá data po výpadku cloudu.** Jakmile se OIG Cloud znovu spojí s boxem,
  proxy mu průběžně předává nová měření i během doposílání historie.
- **Odmítnutá historie.** Proxy při doposílání vynechá měření starší než tři
  hodiny. Když cloud odmítne tři různé položky v řadě, proxy zahodí zbytek
  rozpracované dávky. Vyřazená měření mohou v cloudových grafech chybět.
- **Obnova parametrů.** Po ukončení odmítnuté dávky a potvrzení živého
  měření si proxy na dalším vhodném dotazu boxu jednou vyžádá aktuální
  parametry. Potřebuje k tomu povolený místní zápis a ověřený profil `ver`.

[Režimy proxy a doposílání historie](https://github.com/Muriel2Horak/oig-proxy/blob/2.2.0-rc.13/docs/v2/proxy_modes.md)
[Návod k ovládání v Home Assistantu](https://github.com/Muriel2Horak/oig-proxy/blob/2.2.0-rc.13/docs/v2/local-control.md)

# 2.2.0-rc.12

> **Experimentální lokální ovládání OIG Boxu.** Nastavení měníte na vlastní
> odpovědnost. Před aktualizací si zazálohujte doplněk. Každou změnu nejdřív
> vyzkoušejte ručně a ověřte výsledek na svém boxu. Home Assistant se
> zapnutými automatickými aktualizacemi může tuto verzi nainstalovat sám.

- **Nová data v OIG Cloudu.** Jakmile je spojení zpět, proxy předává nová
  měření rovnou. Cloudový graf se může aktualizovat, i když se historie
  z výpadku ještě doplňuje.
- **Doposílání historie po výpadku.** Po dvou neúspěšných pokusech proxy
  vyřadí danou archivní položku a pokračuje další. Limit platí i po restartu.
  Pokud měření v grafu chybí, důvod vyřazení najdete v protokolu doplňku.
- **Návrat z místního režimu.** Pokud se hybridní proxy po výpadku cloudu
  přepne na místní obsluhu a box na spojení nedodá první úplný rámec,
  proxy po nastaveném limitu spojení uvolní. Box se může připojit znovu.
- **Potvrzení nastavení.** Když box sám ukončí FMT, proxy už nevyžaduje
  potvrzení staré hodnoty. Diagnostika také rozliší chybějící potvrzení
  příkazu od případu, kdy ho box přijal, ale výslednou hodnotu neohlásil
  v události. Telemetrie zaznamenává stav ověření místního zápisu a jeho důvod.

[Režimy proxy a doposílání historie](https://github.com/Muriel2Horak/oig-proxy/blob/2.2.0-rc.12/docs/v2/proxy_modes.md)
[Návod k ovládání v Home Assistantu](https://github.com/Muriel2Horak/oig-proxy/blob/2.2.0-rc.12/docs/v2/local-control.md)

# 2.2.0-rc.11

> **Experimentální lokální ovládání OIG Boxu.** Nastavení měníte na vlastní
> odpovědnost. Před aktualizací si zazálohujte doplněk. Každou změnu nejdřív
> vyzkoušejte ručně a ověřte výsledek na svém boxu. Home Assistant se
> zapnutými automatickými aktualizacemi může tuto verzi nainstalovat sám.

- **Hybrid a grafy v OIG Cloudu.** Při výpadku cloudu proxy ukládá podporované
  archivní tabulky do trvalé fronty. Po obnovení spojení je doposílá v pořadí
  s původními časy měření. Graf se proto může doplňovat postupně.
- **Synchronizace po změně nastavení.** Proxy počká na obvyklou tabulku boxu.
  Když v ní potvrzenou hodnotu nedostane, spojí čekající změny do jednoho
  vyžádání parametrů. Zobrazení režimu nebo nabíjecího proudu v HA a OIG
  Cloudu se tak může aktualizovat s různým odstupem.
- **Denní obnova parametrů.** Volba `full_refresh_interval_hours` určuje,
  po jak dlouhé době bez potvrzené obnovy se proxy pokusí parametry vyžádat.
  Po upgradu se započítá i hodnota uložená v nastavení doplňku. Výchozí
  hodnota je 24 hodin. Po odeslaném denním dotazu bez potvrzení proxy s
  dalším denním pokusem počká stejnou dobu. Nastavení na 0 vypne denní obnovu.
- **Ověření lokálního zápisu.** Proxy při obnově ověřeného profilu z archivu
  zohlední posunuté hodiny boxu. V Diagnostice OIG ověřte stav entity
  **Lokální zápis – ověřený profil ver** před použitím místního ovládání.

[Návod k ovládání v Home Assistantu](https://github.com/Muriel2Horak/oig-proxy/blob/2.2.0-rc.11/docs/v2/local-control.md)
[Konfigurace doplňku](https://github.com/Muriel2Horak/oig-proxy/blob/2.2.0-rc.11/docs/v2/configuration.md)

# 2.2.0-rc.10

> **Experimentální lokální ovládání OIG Boxu.** Nastavení měníte na vlastní
> odpovědnost. Před aktualizací si zazálohujte aplikaci. Každou změnu nejdřív
> vyzkoušejte ručně a ověřte její dopad na svém boxu. Home Assistant se
> zapnutými automatickými aktualizacemi může tuto verzi nainstalovat sám.

- Při změně režimu počkejte na výsledek zápisu. Proxy teď pozná potvrzenou
  změnu režimu i tehdy, když mezi potvrzovacími událostmi dorazí běžná data
  z boxu. Když před opakováním přijde potvrzení požadovaného režimu, proxy
  druhý zápis zruší.
- U korekcí L1, L2 a L3 ukazuje ovladač `_cfg` poslední potvrzený zápis
  s časem a zdrojem potvrzení. Senzor stejné fáze ukazuje korekci, kterou box
  právě používá, včetně nuly. Když se dotaz na parametry podaří poslat později,
  lhůta pro odpověď se počítá od jeho odeslání.
- V **Diagnostika OIG → Souhrn chyb** najdete čitelné aktivní varování
  a nedávné záznamy s časem a zdrojem. Nula v chybové masce varování uzavře.
  Nepotvrzené kódy zůstávají v historii a tma bez výroby FVE se nehlásí jako
  porucha.

[Návod k ovládání v Home Assistantu](https://github.com/Muriel2Horak/oig-proxy/blob/2.2.0-rc.10/docs/v2/local-control.md)

# 2.2.0-rc.9

> **Experimentální lokální ovládání OIG Boxu.** Nastavení měníte na vlastní
> odpovědnost. Před aktualizací zálohujte aplikaci. Než zapnete automatizace,
> vyzkoušejte změnu ručně a ověřte její skutečný dopad na svém boxu.
> Home Assistant se zapnutými automatickými aktualizacemi může tuto verzi
> nainstalovat po vydání sám.

- Proxy může odeslat čekající místní příkaz `Setting` po ověřeném dotazu
  boxu `IsNewSet`, `IsNewFW` nebo `IsNewWeather`. Využije TCP spojení,
  na kterém box dotaz poslal. Při probíhajícím zápisu z cloudu lokální
  příkaz počká na další vhodný dotaz. Při obnově hybridního spojení dostane
  cloud nejdřív příležitost potvrdit, že opět odpovídá.

[Návod k ovládání v Home Assistantu](https://github.com/Muriel2Horak/oig-proxy/blob/2.2.0-rc.9/docs/v2/local-control.md)

# 2.2.0-rc.8

> **Experimentální lokální ovládání OIG Boxu.** Nastavení měníte na vlastní
> odpovědnost. Před aktualizací zálohujte aplikaci. Než zapnete automatizace,
> vyzkoušejte změnu ručně a ověřte její skutečný dopad na svém boxu.
> Home Assistant se zapnutými automatickými aktualizacemi může tuto verzi
> nainstalovat po vydání sám.

- Když v hybridním režimu selže spojení s cloudem před výměnou dat, proxy
  ponechá box připojený a odpovídá mu místně. Pokud už výměna začala,
  probíhající spojení uzavře bez opakování jeho dat.
- Během obnovy zkouší cloud na jednom spojení. Další spojení boxu během
  zkoušky dál obsluhuje místně. Návrat potvrdí platná odpověď z cloudu
  a box se pak může znovu připojit přes cloud.

[Návod k ovládání v Home Assistantu](https://github.com/Muriel2Horak/oig-proxy/blob/2.2.0-rc.8/docs/v2/local-control.md)

# 2.2.0-rc.7

> **Experimentální lokální ovládání OIG Boxu.** Nastavení měníte na vlastní
> odpovědnost. Před aktualizací zálohujte aplikaci. Než zapnete automatizace,
> vyzkoušejte změnu ručně a ověřte její skutečný dopad na svém boxu.
> Home Assistant se zapnutými automatickými aktualizacemi může tuto verzi
> nainstalovat po vydání sám.

- Lokální požadavek může odejít už při nejbližším vhodném dotazu boxu na
  otevřeném spojení. Proxy zpracuje dotaz i při rozdělení nebo sloučení
  zpráv. V protokolu add-onu uvádí důvod, proč čekající požadavek neodeslala.
- Jednoznačná událost o změně hodnoty může potvrdit příkaz i při chybějícím
  protokolovém ACK. Proxy pak už provedenou změnu zbytečně neopakuje.
- U boxů s posunutým časem může `ver` přejít na `ready` dříve. Proxy si
  čas ověří z běžné komunikace s cloudem a profil dál ověřuje z čerstvých
  rámců boxu. Dostupnost lokálního zápisu uvidíte v Diagnostice OIG v HA.

[Návod k ovládání v Home Assistantu](https://github.com/Muriel2Horak/oig-proxy/blob/2.2.0-rc.7/docs/v2/local-control.md)

# 2.2.0-rc.6

> **Experimentální lokální ovládání OIG Boxu.** Nastavení měníte na vlastní
> odpovědnost. Před aktualizací zálohujte aplikaci a před zapnutím automatizací
> ověřte příkaz a jeho skutečný dopad na své instalaci.
> Home Assistant se zapnutými automatickými aktualizacemi může tuto verzi
> nainstalovat po vydání sám.

- Pokud má proxy v archivu potvrzený cloudový zápis pro váš box, může po
  aktualizaci obnovit údaje potřebné k lokálním zápisům. Jakmile ověří čerstvá
  data boxu, můžete pokračovat bez dalšího cloudového zápisu.
- Box s delším připojením může zpracovat několik lokálních příkazů postupně
  na stejném spojení. Po jednoznačném potvrzení opakovaného příkazu může další
  zápis odejít při vhodném dotazu boxu.
- Když po potvrzení příkazu nebo události změny nepřijde správná tabulka,
  proxy po minutě jednou požádá box o parametry. Box tak může dřív poslat
  potvrzenou hodnotu do Home Assistantu i do cloudu.
- Fázové korekce na všech třech fázích používají formát z tabulky parametrů
  boxu. V ovladačích zmizel seznam vybraných hodnot z dřívějších zkoušek.
  Provozní rozsah korekcí závisí na konkrétní instalaci.
- Grafana zobrazuje dostupnost boxu za celý telemetrický interval. Počítá se
  i krátké spojení, které skončilo před odesláním statistik.
- Časy událostí boxu se před uložením převádějí z českého času do UTC
  se zohledněním letního času.

[Návod k ovládání v Home Assistantu](https://github.com/Muriel2Horak/oig-proxy/blob/2.2.0-rc.6/docs/v2/local-control.md)

# 2.2.0-rc.5

> **Pozor: lokální ovládání OIG Boxu je experimentální.** Před nasazením do
> automatizací ověřte chování na své instalaci. Home Assistant se zapnutou
> automatickou aktualizací může tuto verzi nainstalovat sám.

- Po události boxu `HG … Start` se senzor režimu i ovladač `_cfg` v Home
  Assistantu aktualizují okamžitě. Týká se to režimů Home 1, Home 2,
  Home 3 a Home UPS.
- Ověřeno na fyzickém boxu při přepnutí Home UPS → Home 2 → Home UPS. Obě
  entity ukázaly nový režim do 0,1 s od příjmu události, před přijetím nové
  tabulky parametrů. Starší tabulka novější potvrzený režim nepřepíše.

[Návod k ovládání v Home Assistantu](https://github.com/Muriel2Horak/oig-proxy/blob/2.2.0-rc.5/docs/v2/local-control.md)

# 2.2.0-rc.4

> **Pozor: lokální ovládání OIG Boxu je experimentální.** Parametry měníte
> na vlastní odpovědnost. Změny mohou ovlivnit nabíjení baterie, spotřebu
> a dodávku do sítě. Kompatibilita se všemi boxy a firmwarem není ověřená.

- Proxy může povolit lokální zápisy i bez aktuálního údaje o firmwaru boxu.
  Po aktualizaci může znovu použít profil `ver` uložený v RC3, pokud se shoduje
  s čerstvými zprávami boxu.
- Při prvním ověření potřebuje proxy také běžný cloudový zápis, který box
  potvrdí. Pokud box ohlásí změnu firmwaru nebo se změní profil či formát
  zápisu, proxy vyžádá nové ověření.
- Před aktualizací vytvořte zálohu aplikace OIG Proxy. Se zapnutou automatickou
  aktualizací může Home Assistant novou verzi nainstalovat sám. Před spuštěním
  automatizací ověřte jeden ruční příkaz a skutečný stav boxu.
- Při návratu na RC3 obnovte také zálohu dat z RC3. Zachováte tím dříve
  ověřený profil pro místní zápis bez cloudu.

[Návod k ovládání v Home Assistantu](https://github.com/Muriel2Horak/oig-proxy/blob/main/docs/v2/local-control.md)

# 2.2.0-rc.3

> **Pozor: lokální ovládání OIG Boxu je experimentální.** Parametry měníte
> na vlastní odpovědnost. Změny mohou ovlivnit nabíjení baterie, spotřebu
> a dodávku do sítě. Kompatibilita se všemi boxy a firmwarem není ověřená.

- Před ruční aktualizací vytvořte zálohu aplikace OIG Proxy. Se zapnutou
  automatickou aktualizací může Home Assistant novou verzi nainstalovat sám.
- Lokální zápisy přes MQTT jsou ve výchozím nastavení vypnuté. Pokud už je
  používáte, automatizace mohou po aktualizaci čekat, než proxy ověří profil
  vašeho boxu. Před jejich spuštěním ověřte jeden ruční příkaz a skutečný
  stav boxu.
- V Home Assistantu můžete přes entity `_cfg` měnit podporované režimy,
  nabíjecí proud, přetoky a fázové korekce. U závislých kroků vždy počkejte
  na potvrzenou hodnotu boxu. Při nabíjení ze sítě nejprve potvrďte režim
  Home UPS a potom nastavte proud v mezích své instalace.
- Na jednom fyzickém boxu jsme s touto verzí v hybridním režimu ověřili
  místní přepnutí Home 1 → Home 2 → Home 1. Zkoušky proudu, přetoků
  a korekcí na této instalaci proběhly s předchozím prototypem.

[Návod k ovládání v Home Assistantu](https://github.com/Muriel2Horak/oig-proxy/blob/4bdee90b04f6036586d354a7102e7c92726c910e/docs/v2/local-control.md)
