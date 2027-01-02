# Lokální ovládání OIG Boxu v Home Assistantu

> [!WARNING]
> Zápisy mění režim boxu, nabíjení baterie a dodávku do sítě.
> Nastavení měníte na vlastní odpovědnost. Před zapojením automatizace ověřte
> ruční příkaz, potvrzenou hodnotu a skutečné chování na své instalaci.

[Scénáře a automatizace](local-control-scenarios.md) ukazují, jak příkazy
použít pro konkrétní situace od držení baterie po ruční ovládání bojleru.

## Povolení v OIG Proxy

1. V HA otevřete **Nastavení → Aplikace → OIG Proxy → Nastavení**.
   Ve starších verzích HA se nabídka **Aplikace** jmenuje **Doplňky**.
2. Zapněte `control_mqtt_enabled`. Pro první ověření bez potvrzeného zápisu
   v archivu nastavte `proxy_mode: hybrid`. Volby proudu, přetoků a fází
   nastavte podle parametrů, které chcete ovládat. Nastavení uložte a restartujte
   OIG Proxy.
3. V **Nastavení → Zařízení a služby → Entity** najděte zařízení
   **Diagnostika OIG (oig_proxy)** pod integrací **MQTT**. Vyhledejte
   **Lokální zápis – ověřený profil ver** (`control_ver_ready`) a
   **Lokální zápis – důvod stavu profilu ver** (`control_ver_reason`).
   Ovládání použijte, až budou jejich stavy `on` a `ready`.

![Aplikace OIG Proxy se záložkami Informace, Nastavení a Protokol](images/local-control/proxy-app.jpg)
![Zapnutá volba control_mqtt_enabled v nastavení OIG Proxy](images/local-control/proxy-mqtt-switch.jpg)

Snímky pocházejí z HA s testovacím prototypem. Verze na obrazovce aplikace je
verze evidovaná Supervisorem.

<!-- markdownlint-disable MD013 -->
| Volba | Výchozí hodnota | K čemu slouží |
| --- | --- | --- |
| `control_mqtt_enabled` | `false` | Povolí místní zápisy parametrů boxu přes MQTT. |
| `ac_charge_max_a` | `0` | Kladný limit povolí zápis `AAC_MAX_CHRG` v celých ampérech od nuly do tohoto limitu, nejvýše 125 A. |
| `grid_export_max_w` | `0` | Kladný limit povolí zápis `P_MAX_FEED_GRID` v celých wattech od 1 do zadaného limitu a tři přepínače přetoků. |
| `phase_calibration_enabled` | `false` | Povolí experimentální zápis korekcí L1, L2 a L3. |
| `maxfg_as_export_limit_readback` | `false` | Použije čerstvé `MAXFG` pro stav limitu přetoků po přijetí přímé hodnoty z tabulky boxu. Zapněte po ověření shody obou hodnot na vlastní instalaci. |
<!-- markdownlint-enable MD013 -->

Stropy v aplikaci omezují hodnoty příkazů. Hodnotu uloženou v boxu nastavíte
příslušnou entitou `_cfg`. Po restartu nebo aktualizaci proxy běžně ověří
kontrolní součet `ver` z čerstvých rámců boxu. Formát a počítadlo zápisů může využít
ze zachovaných dat nebo obnovit z doloženého cloudového zápisu v archivu rámců.
Při obnově z archivu použije i časový posun ověřený z čerstvých rámců.
Při změně kontrolního součtu se zápis dočasně zablokuje. Pokud proxy už
zná potvrzený formát příkazu pro stejný box, může místní ovládání obnovit
bez nového cloudového zápisu. Potřebuje šest různých čerstvých rámců
tabulek, které souhlasí s jedním profilem. Pokud měla u daného boxu
uloženou verzi firmwaru, při změně součtu si ověří i její shodu.
Po změně firmwaru nebo při rozporném formátu příkazu vyžaduje nové
ověření s cloudem. Příkazy zneplatněné změnou profilu se při obnově
znovu neodešlou. Pokud starší verze potvrzený formát již odstranila,
bude k jeho získání potřeba nový potvrzený zápis z cloudu.

V hybridním režimu může proxy při posunutém čase použít čas z běžných
odpovědí cloudu. Profil `ver` dál ověřuje z čerstvých rámců boxu.
Dokud je profil připravený, může proxy odesílat příkazy i bez cloudu.
[Režimy proxy](proxy_modes.md)

### Co když senzory fungují a místní zápis čeká na box?

Od verze 2.2.5 umí proxy ověřit i boxy, jejichž tabulky neobsahují `ver`.
Ponechte online nebo hybridní režim. Po aktualizaci počkejte, až box pošle
šest čerstvých tabulek s různými čísly a platný dotaz na nové nastavení.
V **OIG Diagnostice** sledujte **Lokální zápis – ověřený profil ver**.
Stav **Zapnuto** znamená, že je profil připravený. Samotná aktualizace
nepovolí zápisy, které máte v konfiguraci zakázané.

Pokud důvod zůstává `cloud_evidence_pending`, chybí potvrzení z cloudu.
Boxům s `ver` v tabulkách obvykle stačí jeden potvrzený příkaz. U boxů
bez `ver` v tabulkách potřebuje proxy nejméně dva různé potvrzené příkazy
stejného formátu. Nejprve je hledá v místním archivu. Pokud tam nejsou,
počká na běžné změny z aplikace OIG, které box potvrdí. Není nutné
zapínat DEBUG ani měnit parametry jen kvůli ověření.

Některé boxy posílají potvrzení bez času. Při ověřování profilu proxy od
verze 2.2.6 čeká ještě na zprávu boxu o změně stejného parametru na požadovanou
hodnotu. Obě zprávy musí přijít po konkrétním příkazu na stejném spojení.
Pokud už máte v místním archivu dvě takto potvrzené změny, po aktualizaci
nejprve počkejte na čerstvá data boxu a zkontrolujte stav profilu.
Proxy při ověřování příkazy z archivu znovu neodesílá.

Od verze 2.2.7 mohou tyto boxy přijmout více místních příkazů na jednom
spojení. Po potvrzení bez času musí na stejném spojení přijít i čerstvá
zpráva o změně na požadovanou hodnotu. Jen u režimu stačí i zpráva
o spuštění zvoleného režimu, například `HG II Start` pro Home 2.
Další požadavek z fronty pak může odejít při příštím vhodném dotazu
boxu. Samotné opakované potvrzení bez času další změnu nepotvrdí.
Pro ověření profilu z cloudových příkazů je vždy potřeba přesná událost
`Setting`, pokud potvrzení neobsahuje čas.

U režimu boxu, proudu, přetoků a povolených fázových korekcí uvidíte senzor
pro čtení a vedle něj ovladač s příponou `_cfg`. Oba používají stav hlášený
boxem. Požadavek odešlete ovladačem. Senzor se změní po novém potvrzení.
V HA mohou mít obě entity stejný název. Rozlište je podle typu a ID.
Vlastní názvy v registru nebo na panelu se mohou lišit od ukázek.
U minima baterie a bojleru čtěte potvrzený stav přímo z ovladače `_cfg`.
Pokud po snížení stropu nebo vypnutí zápisů zůstane na panelu starší
ovladač, platí omezení z nastavení proxy.

Při připojení ke cloudu proxy po potvrzení změny čeká na čerstvou hodnotu.
Pro `tbl_batt_prms` a `tbl_invertor_prms` použije nejbližší očekávaný vzorek
po změně (obvyklá perioda 5 a 10 minut) a minutu rezervy na doručení.
Čerstvá ověřená hodnota z `tbl_actual` může čekání ukončit dřív.
Pro nepravidelné tabulky, včetně režimu a nabíjecího limitu, čeká 60 sekund.
U `tbl_boiler_prms` může požádat o tabulku hned na dalším vhodném dotazu.
Pokud očekávaná hodnota nepřišla, jedno vyžádání parametrů (`SA`) pokryje
všechny změny, které při odeslání čekají na ověření. Na tabulku proxy čeká
120 sekund od odeslání. Pokud hodnota stále chybí, vyžádání zopakuje
nejvýš jednou na dalším vhodném dotazu, i na stejném TCP spojení.
Čerstvá tabulka s očekávanou hodnotou čekání ukončí. Pokud chybí i po
dalších 120 sekundách od odeslání druhého dotazu, proxy do protokolu
zapíše `Parameter readback timeout`. Potvrzený příkaz kvůli chybějící
tabulce znovu neposílá.
Chybějící potvrzení příkazu řeší samostatně. Po 30 sekundách bez ACK
nebo jednoznačné události změny zkusí běžný zápis nejvýš jednou znovu na
vhodném dotazu boxu. K zápisu může použít `IsNewSet`, `IsNewFW` i
`IsNewWeather`. Pokud proxy čekající požadavek při dotazu přeskočí, důvod
najdete v protokolu add-onu pod `Setting poll skipped`.

Pokud vyprší i druhý pokus o místní zápis a čeká další platný příkaz, může
proxy po dokončené výměně s cloudem zablokované spojení ukončit. Box se
může připojit znovu a proxy zpracuje čekající příkaz v novém spojení.
S povoleným místním dotazováním `local_getactual_enabled` proxy počká, až
box otevře nové spojení sám.

## Změna režimu

1. V registru **Nastavení → Zařízení a služby → Entity** vyhledejte
   `tbl_box_prms_mode` a zkontrolujte sloupec **Integrace**, který má ukazovat
   **MQTT**.
2. Otevřete **Režim** typu `select`, jehož ID končí na `tbl_box_prms_mode_cfg`.
   Z rozbalovací nabídky vyberte například **Home 2**. Režimy připojení
   `online`, `hybrid` a `offline` najdete v samostatném ovladači **Proxy - Režim**.
3. Vyčkejte na potvrzený režim v senzoru `tbl_box_prms_mode`. Při první
   zkoušce můžete stejným postupem vrátit původní režim.

![Lokální MQTT ovladač Režim boxu s rozbalenou nabídkou](images/local-control/mqtt-mode.jpg)

Nabídka obsahuje také Home 5 a Home 6. Jejich dostupnost a chování ověřte
pro svůj model a firmware.
[Nastavení intervalu Home 6](local-control-scenarios.md#home-5-a-home-6)

| Hodnota MQTT | 0 | 1 | 2 | 3 | 4 | 5 |
| --- | --- | --- | --- | --- | --- | --- |
| Režim boxu | Home 1 | Home 2 | Home 3 | Home UPS | Home 5 | Home 6 |

## Nabíjení v Home UPS

1. Požádejte o Home UPS a vyčkejte na potvrzení v senzoru režimu.
2. Vyhledejte `aac_max_chrg`. Pod zařízením **Baterie** otevřete
   **Nabíječka - Max. AC proud** typu `number` s příponou `_cfg`.
   Hned po potvrzení režimu zadejte proud v mezích své instalace.
3. Ověřte hodnotu `AAC_MAX_CHRG` v senzoru. Tato hodnota vyjadřuje nastavený
   limit nabíjení ze sítě. Okamžitý proud baterie ukazuje `BAT_I` a její
   výkon `BAT_P`. Po další změně režimu limit znovu zkontrolujte.

![MQTT ovladač maximálního proudu nabíjení z AC v ampérech](images/local-control/mqtt-aac.jpg)

Entitu najdete pod názvem **Nabíječka - Max. AC proud** nebo podle ID
obsahujícího `aac_max_chrg`.

## Přetoky do sítě

1. Pod zařízením **Síť** otevřete **Síť - Max. výkon do sítě**
   (`p_max_feed_grid_cfg`). Nastavte limit ve wattech podle povoleného
   přetoku své instalace. S dalším krokem počkejte na jeho potvrzení v senzoru.
2. **Síť - Dodávka aktivní** (`TO_GRID`) povoluje dodávku do sítě. Ověřte
   jeho potvrzený stav. Podle stavu FVE použijte **Síť - Vybíjení bat. bez FVE**
   (`GRID_PV_OFF`) nebo **Síť - Vybíjení bat. s FVE** (`GRID_PV_ON`). Jde o dva
   samostatné přepínače. Každý používá `0` pro vypnutí a `1` pro zapnutí.
3. Po změně ověřte potvrzený příznak a čerstvé měření toku do sítě. Předaná
   hodnota limitu je nastavení boxu. Skutečný přetok ověřte měřením výkonu
   v místě připojení nebo na elektroměru, který tuto hodnotu ukazuje.
4. Po zkoušce vypněte zkušební vybíjení a ověřte příznaky i tok do sítě.
   Pokud jste měnili další nastavení, vraťte původní hodnoty v povoleném
   rozsahu a ověřte jejich potvrzení.

Při přímém ovládání použijte akci `mqtt.publish` z příkladu níže.
Limit se posílá na `oig_local/<ID_BOXU>/set/tbl_invertor_prm1/P_MAX_FEED_GRID`.
Přepínače mají vlastní topicy pod `oig_local/<ID_BOXU>/set/tbl_invertor_prms/`,
například `GRID_PV_OFF` s payloadem `"1"`. Závislé příkazy posílejte postupně,
po potvrzení předchozí změny.

## Fázové korekce L1, L2 a L3

Vyhledejte `p_cal` pod zařízením **Střídač**. Zapisujte přes příslušnou
entitu `number` s příponou `_cfg`. Ta ukazuje poslední zápis potvrzený boxem.
`confirmed_at` je čas, kdy proxy přijala potvrzení, a `evidence` rozlišuje
událost boxu (`setting_event`) a ACK následované shodnou tabulkou (`ack_and_table`).
Dokud proxy žádný zápis nepotvrdila, má ovladač neznámou hodnotu. Senzor stejné
fáze ukazuje provozní korekci z boxu včetně nuly. Hodnoty se mohou dočasně lišit.

![MQTT ovladač korekce L1 s potvrzenou hodnotou 90](images/local-control/mqtt-phase.jpg)

| Fáze | Parametr | Surové kódování |
| --- | --- | --- |
| L1 | `tbl_invertor_prm1:P_CAL_R` | U16, celé číslo 0 až 65535 |
| L2 | `tbl_invertor_prm1:P_CAL_S` | U16, celé číslo 0 až 65535 |
| L3 | `tbl_invertor_prm1:P_CAL_T` | U16, celé číslo 0 až 65535 |

Číselné pole používá krok 1. Jeho meze odpovídají surovému kódování U16.
Provozní rozsah a převod na fyzikální jednotku zůstávají neověřené.
Prototyp při zkoušce na jednom boxu potvrdil hodnotu 90 na všech fázích.
Před změnou si zaznamenejte hodnotu každé fáze. Po případném návratu
ověřte obnovenou hodnotu v senzoru a zkontrolujte měření toku do sítě.

## Automatizace Home UPS a AAC

[Příklad pro Home UPS a zvýšení nabíjecího proudu](local-control-scenarios.md#zvýšit-proud-nabíjení-ze-sítě)
čeká na potvrzený režim a potom odešle proud. Na stejné stránce najdete
další automatizace i přímé příkazy MQTT.

## Potvrzení a diagnostika

- **Control - poslední výsledek** (`control_last_result`) ukazuje například
  `ack tbl_box_prms:MODE=3`. V atributech najdete mimo jiné `event_id`, čas
  `at`, `source` (`local` nebo `cloud`) a druh potvrzení `evidence`.
  `ack` s `protocol_ack` potvrzuje přijetí rámce. Použitou hodnotu ověřte
  v odpovídajícím senzoru podle zprávy boxu. Poslední výsledek může patřit
  jinému příkazu, proto porovnejte také tabulku, parametr, hodnotu a čas.
- Událost boxu `HG … Start` aktualizuje senzor režimu i jeho ovladač
  `_cfg` hned po přijetí. Platí pro Home 1, Home 2, Home 3 a Home UPS.
  Starší tabulka parametrů novější potvrzený režim nepřepíše.
- Při `nack`, `timeout` nebo `dropped` ověřte výsledek, čas a stav boxu.
  Pokud se výsledek neaktualizoval, podívejte se do záložky **Protokol** aplikace.
  Neplatný nebo nepovolený vstup se může objevit jen v protokolu.
- Při `cloud_evidence_pending` chybí dostatek potvrzení z cloudu.
  Při `box_evidence_stale` potřebuje nová data boxu.
  Pokud box ohlásí změnu firmwaru, proxy profil ověří znovu.
- Po restartu může HA zobrazit poslední potvrzený stav z cache.
  Pro ověření nové změny sledujte zprávu přijatou po příkazu. S čekáním
  na vhodný dotaz boxu se i samotné odeslání může zpozdit.

## Návrat po zkoušce

Před prvním zápisem si poznamenejte potvrzené hodnoty, které chcete po zkoušce
obnovit, a zkontrolujte, že je proxy dovolí zapsat. Pokud jste používali
`offline`, vraťte obvyklý režim proxy a v protokolu ověřte, že box navázal
spojení a komunikace s cloudem pokračuje. Chcete-li místní zápisy vypnout,
vypněte `control_mqtt_enabled`, uložte nastavení a restartujte aplikaci.
Tím zastavíte další místní zápisy z MQTT. Hodnoty uložené v boxu obnovte
samostatně podporovaným způsobem a ověřte je v HA nebo na boxu.

## Co jsme ověřili

- Fyzický prototyp přepnul Home 1 → Home 2 → Home 1 i bez cloudu. Box potvrdil
  režimy. Na téže instalaci potvrdil proudy 100 a 125 A i limity 2 000 a
  5 333 W.
- Při zkoušce bez FVE a limitu 2 000 W box po `GRID_PV_OFF=1` naměřil zhruba
  1,94 až 1,98 kW dodávky ve třech vzorcích. Při krátké zkoušce `GRID_PV_ON`
  potvrdil příkaz střídač. Čerstvá tabulka s hodnotou `1` tehdy chyběla.
- Box potvrdil `90/90/90` pro L1, L2 a L3. Během dvouminutové zkoušky hlásil
  odběr 0 až 26 W. Zátěž se během zkoušky měnila.
- Dne 14. listopadu 2026 jsme s RC3 a firmwarem `v.4.11.26.0518` ověřili
  Home 1 → Home 2 → Home 1 přes MQTT ovladač v HA v hybridním režimu.
  Po cloudové změně se profil zpřístupnil. U obou místních změn přišel ACK
  a nová tabulka `tbl_box_prms` potvrdila režim v senzoru i ovladači.
  Zobrazení se změnilo přibližně 1,5 až 2,75 minuty po odeslání rámce boxu.
  První požadavek na návrat nahradil novější požadavek na stejný režim.
  Další požadavek zopakoval Home 1 až po potvrzení návratu.
- RC3 prošel automatickými testy a ověřením MQTT s Mosquittem.

[Konfigurace aplikace](configuration.md) · [Technický popis MQTT a profilu ver](twin.md)
