# Scénáře lokálního ovládání OIG Boxu v Home Assistantu

Nejdřív [povolte lokální ovládání a zkontrolujte profil boxu](local-control.md#povolení-v-oig-proxy).
V ukázkách nahraďte `1234567890` ID svého boxu a ověřte názvy entit v integraci
**MQTT**. Ukázky označené jako skript vložte do editoru **Skripty → Upravit v YAML**.
Ukázky automatizací patří do editoru **Automatizace → Upravit v YAML**.

Požadované hodnoty zapisujte do entit `_cfg`. Ty ukazují potvrzený stav.
Když na změně závisí další krok, vyčkejte na správný stav s časovým limitem.
Při vypršení ukázky zastaví další kroky. V **Diagnostice OIG** pak zkontrolujte
**Control - poslední výsledek**. Porovnejte čas, tabulku, klíč a hodnotu.
`protocol_ack` potvrzuje příjem příkazu. Použitou hodnotu ověřte ve stavu
z boxu a skutečný výkon v měření. Před nasazením automatiky vyzkoušejte změnu
i návrat jednotlivě na své instalaci.
[Čekání na stav v Home Assistantu](https://www.home-assistant.io/building-blocks/wait_template/)

## Podržet energii v baterii přes BAT_MIN

V režimu Home 1 nastavte **Baterie - Minimum pro vybíjení** na úroveň, kterou
chcete dočasně chránit. Pokud chcete podržet přibližně aktuální stav nabití,
použijte celé procento ze senzoru `tbl_actual_bat_c`. Například při 38 % zadejte
38 %. Proxy přijímá celá procenta 20–100. Pokud je aktuální stav pod zvolenou
rezervou, počkejte, až se baterie dobije. Box podle minima omezuje vybíjení
a může využít síť pro spotřebu. Sledujte i výkon baterie, protože ochrana a
údržba baterie mají vlastní pravidla.

Ukázková automatizace používá pomocníka **Přepínač** s ID
`input_boolean.oig_hold`. Po zapnutí v Home 1 vezme jeden vzorek SoC a použije
jej zaokrouhlený dolů na celé procento. Pokud je baterie pod běžným minimem,
hodnotu nesníží. Po vypnutí vrátí běžné minimum. Před použitím nahraďte v
příkladu 20 % skutečným běžným minimem svého boxu. Pokud má minimum vlastní
plánovač, sjednoťte řízení, aby si příkazy hodnotu vzájemně nepřepisovaly.

```yaml
alias: OIG - Podržet baterii
mode: queued
triggers:
  - trigger: state
    entity_id: input_boolean.oig_hold
    from: "off"
    to: "on"
  - trigger: state
    entity_id: input_boolean.oig_hold
    from: "on"
    to: "off"
conditions:
  - condition: state
    entity_id: binary_sensor.oig_local_oig_proxy_proxy_status_control_ver_ready
    state: "on"
actions:
  - variables:
      hold: "{{ is_state('input_boolean.oig_hold', 'on') }}"
      normal_minimum: 20
      soc: >-
        {{ states('sensor.oig_local_1234567890_tbl_actual_bat_c') | float(-1) }}
      minimum_entity: number.oig_local_1234567890_tbl_batt_prms_bat_min_cfg
  - variables:
      minimum: "{{ soc | int if hold else normal_minimum }}"
  - condition: template
    value_template: >-
      {% set mode = states('sensor.oig_local_1234567890_tbl_box_prms_mode') %}
      {{ not hold or (mode == 'Home 1' and normal_minimum <= minimum <= 100) }}
  - condition: template
    value_template: "{{ states(minimum_entity) | float(-1) != minimum }}"
  - action: number.set_value
    target:
      entity_id: "{{ minimum_entity }}"
    data:
      value: "{{ minimum }}"
  - wait_template: "{{ states(minimum_entity) | float(-1) == minimum }}"
    timeout: "00:08:00"
    continue_on_timeout: false
```

Po restartu HA nebo při neúspěšném ukončení HOLD si ověřte stav `BAT_MIN`.
Případně obnovte běžné minimum ručně nebo spusťte akce s vypnutým pomocníkem.
Pokud chcete pokrýt vlastní spotřebu z baterie, vraťte běžné minimum a
zkontrolujte, že SoC je nad ním.

## Omezit přetoky a vybíjet do sítě

Nastavte `grid_export_max_w` na povolený instalační strop a restartujte proxy.
V entitě **Síť - Max. výkon do sítě** nastavte požadovaný limit
(`P_MAX_FEED_GRID`, celé watty od 1 po instalační strop). Po potvrzení limitu
můžete povolit dodávku do sítě (`TO_GRID`), potom i vybíjení baterie podle FVE.

| Parametr | Kdy ho zapnout |
| --- | --- |
| `TO_GRID` | Povolení dodávky do sítě. Vypnutí se týká i přetoků z FVE. |
| `GRID_PV_OFF` | Když má být povolen výdej z baterie bez dostupné FVE. |
| `GRID_PV_ON` | Když má být povolen výdej z baterie při dostupné FVE. |

Následující skript je příklad pro dobu bez FVE s předem nastaveným a ručně
ověřeným limitem 2 000 W. Při jiné hodnotě v HA zastaví. Při variantě s FVE
použijte `grid_pv_on_cfg` a upravte poslední čekání na stejnou entitu.
Skript můžete spustit ručně nebo z automatizace v časovém či cenovém okně.

```yaml
alias: OIG - Povolit vybíjení do sítě bez FVE
mode: single
sequence:
  - condition: state
    entity_id: binary_sensor.oig_local_oig_proxy_proxy_status_control_ver_ready
    state: "on"
  - condition: template
    value_template: >-
      {% set limit =
         'sensor.oig_local_1234567890_tbl_invertor_prm1_p_max_feed_grid' %}
      {{ states(limit) | float(-1) == 2000 }}
  - action: switch.turn_on
    target:
      entity_id: switch.oig_local_1234567890_tbl_invertor_prms_to_grid_cfg
  - wait_template: >-
      {{ is_state('switch.oig_local_1234567890_tbl_invertor_prms_to_grid_cfg',
                  'on') }}
    timeout: "00:13:00"
    continue_on_timeout: false
  - action: switch.turn_on
    target:
      entity_id: switch.oig_local_1234567890_tbl_invertor_prms_grid_pv_off_cfg
  - wait_template: >-
      {{ is_state('switch.oig_local_1234567890_tbl_invertor_prms_grid_pv_off_cfg',
                  'on') }}
    timeout: "00:13:00"
    continue_on_timeout: false
```

Limit je strop celkového výkonu do sítě. Skutečnou dodávku zkontrolujte na
elektroměru nebo senzoru výkonu do sítě. V naší zkoušce bez FVE a s limitem
2 000 W ukázaly tři vzorky výdej zhruba 1,94–1,98 kW. Samostatný proud
vybíjení v ampérech (`A_MAX_DIS_HYB`) proxy 2.2.0 pouze čte, pokud ho box hlásí.
K ukončení okna vypněte použitý příznak `GRID_PV_OFF` nebo `GRID_PV_ON`,
ověřte stav a vraťte původní hodnoty `TO_GRID` a limitu podle své instalace.
Stejnou kontrolu udělejte, pokud se skript zastavil po některém kroku.
Při řízení podle cen vytvořte ukončovací automatizaci se samostatným spouštěčem.

## Napájet vlastní nezálohovanou spotřebu

V Home 1 ponechte baterii nad běžným `BAT_MIN` a využijte nastavení boxu pro
vybíjení do vlastní spotřeby. Podle stavu FVE můžete pozorovat
**Spotřeba - Vybíjení bez FVE** (`LOAD_PV_OFF`) nebo **Spotřeba - Vybíjení
s FVE** (`LOAD_PV_ON`). V 2.2.0 jde o senzory. Povolení odběru baterie
pro vlastní spotřebu nastavte dostupnou volbou v boxu. Pokud nechcete exportovat
energii z baterie do distribuční sítě, ponechte `GRID_PV_OFF` a
`GRID_PV_ON` vypnuté. Na elektroměru a v měření nezálohované větve ověřte,
kolik pokrývá baterie. Výsledek závisí na modelu a zapojení měření. U Home G2
má výrobce pro nezálohovanou větev také funkci Home Grid V popsanou níže.

## Přepínat režimy boxu

V registru MQTT entit otevřete **Režim** s příponou `tbl_box_prms_mode_cfg`.
Po výběru ověřte režim v senzoru `tbl_box_prms_mode`. Pro Home 1, Home 2,
Home 3 a Home UPS se stav může aktualizovat při odpovídající události
`HG … Start`. Při zápisu přes MQTT použijte hodnotu z tabulky.

| Režim | Home 1 | Home 2 | Home 3 | Home UPS | Home 5 | Home 6 |
| --- | --- | --- | --- | --- | --- | --- |
| `tbl_box_prms/MODE` | 0 | 1 | 2 | 3 | 4 | 5 |

Takto může automatizace požádat o Home 2 v 18:00. Čas a režim upravte podle
svého plánu. Spouštěč respektuje místní čas Home Assistantu.
[Časový spouštěč v Home Assistantu](https://www.home-assistant.io/docs/automation/trigger/#time-trigger)

```yaml
alias: OIG - Přepnout na Home 2 v 18 hodin
mode: single
triggers:
  - trigger: time
    at: "18:00:00"
conditions:
  - condition: state
    entity_id: binary_sensor.oig_local_oig_proxy_proxy_status_control_ver_ready
    state: "on"
  - condition: template
    value_template: >-
      {{ not is_state('sensor.oig_local_1234567890_tbl_box_prms_mode',
                      'Home 2') }}
actions:
  - action: select.select_option
    target:
      entity_id: select.oig_local_1234567890_tbl_box_prms_mode_cfg
    data:
      option: Home 2
  - wait_template: >-
      {{ is_state('sensor.oig_local_1234567890_tbl_box_prms_mode', 'Home 2') }}
    timeout: "00:08:00"
    continue_on_timeout: false
```

### Home 5 a Home 6

- **Home 5** můžete na podporovaném boxu vyžádat stejným ovladačem. Výrobce
  popisuje Home Grid V u Home G2 jako doplňkovou funkci k Home I–III pro
  napájení nezálohované větve. Ověřte konkrétní kombinaci v nabídce LCD.
  [Příručka OIG Home G2, oddíl Home Grid V](https://www.oigpower.cz/upload/45291476_47c52fbe916576.pdf#page=30)
- **Home 6** můžete na podporovaném boxu vyžádat stejným ovladačem.
  Na Home G2 nastavte interval na LCD v **Volba provozu → Home Grid VI**.
  Zadejte čas začátku útlumu a čas návratu do běžného provozu, například
  `00:30` jako začátek a `04:30` jako konec.
  `00:00–00:00` znamená, že se časový útlum neaktivuje. Během útlumu jde
  zálohovaná větev přes bypass a výstup zálohy i výroba FVE jsou vypnuté.
  Mimo interval funguje základní režim boxu. Při výpadku bez FVE se během
  útlumu na zálohu nespoléhejte.
  [Postup OIG na LCD](https://www.oigpower.cz/podpora/detail/66) ·
  [Příručka OIG Home G2, oddíl Home Grid VI](https://www.oigpower.cz/upload/45291476_47c52fbe916576.pdf#page=31)

Pro Home 5 a Home 6 ověřte potvrzený `MODE` a při první zkoušce i LCD.
Rychlá synchronizace z `HG … Start` tyto dva režimy nepokrývá. U Home 6
jsme v testech ověřili přijetí požadavku v proxy. Provedení na fyzickém
boxu ověřte před spuštěním automatizace.
Časy Home 6 lze v HA sledovat v entitách s koncovkou `tbl_box_prm2_hgvi_s`
a `tbl_box_prm2_hgvi_e`, pokud je box pošle. Proxy 2.2.0 je pouze čte.
Časový spouštěč v HA umí naplánovat výběr režimu, zatímco nativní interval
nastavujete na LCD.

## Zvýšit proud nabíjení ze sítě

V konfiguraci proxy nastavte `ac_charge_max_a` podle baterie a instalace.
Strop může být nejvýše 125 A. Potom přepněte box do **Home UPS**, vyčkejte na
potvrzení režimu a hned poté pošlete hodnotu `AAC_MAX_CHRG`. Po přepnutí ji
pošlete i tehdy, když senzor ještě ukazuje stejnou hodnotu z dřívějška.

`AAC_MAX_CHRG` je limit proudu do baterie při nabíjení ze sítě. Například
50 A při napětí baterie 48 V odpovídá zhruba 2,4 kW na straně baterie.
Skutečný výkon ověřte přes `BAT_I` nebo `BAT_P`. Ovlivňuje ho i stav nabití,
napětí a limity baterie. **Dobití AC** (`BAT_AC`) označuje cílové procento.

Skript ukazuje nastavení 100 A. Blok před odesláním zaznamená čas, aby
stará odpověď v diagnostice neprošla jako potvrzení nového příkazu.
Při spuštění nechte tomuto skriptu řízení `AAC_MAX_CHRG`. Závěrečné čekání
ověří hodnotu a čas jejího doručení do HA. Skutečné nabíjení ověřte na
čerstvém měření proudu nebo výkonu baterie.

```yaml
alias: OIG - Home UPS a vyšší proud
mode: single
sequence:
  - condition: state
    entity_id: binary_sensor.oig_local_oig_proxy_proxy_status_control_ver_ready
    state: "on"
  - if:
      - condition: template
        value_template: >-
          {{ not is_state('sensor.oig_local_1234567890_tbl_box_prms_mode',
                          'Home UPS') }}
    then:
      - action: select.select_option
        target:
          entity_id: select.oig_local_1234567890_tbl_box_prms_mode_cfg
        data:
          option: Home UPS
      - wait_template: >-
          {{ is_state('sensor.oig_local_1234567890_tbl_box_prms_mode',
                      'Home UPS') }}
        timeout: "00:08:00"
        continue_on_timeout: false
  - variables:
      requested_at: "{{ as_timestamp(now()) }}"
      result_entity: sensor.oig_local_oig_proxy_proxy_status_control_last_result
      current_entity: sensor.oig_local_1234567890_tbl_invertor_prm1_aac_max_chrg
      current_limit: 100
  - action: number.set_value
    target:
      entity_id: number.oig_local_1234567890_tbl_invertor_prm1_aac_max_chrg_cfg
    data:
      value: "{{ current_limit }}"
  - wait_template: >-
      {{ state_attr(result_entity, 'source') == 'local' and
         state_attr(result_entity, 'table') == 'tbl_invertor_prm1' and
         state_attr(result_entity, 'key') == 'AAC_MAX_CHRG' and
         state_attr(result_entity, 'value') | float(-1) == current_limit and
         as_timestamp(state_attr(result_entity, 'at'), 0) >= requested_at }}
    timeout: "00:08:00"
    continue_on_timeout: false
  - condition: template
    value_template: "{{ state_attr(result_entity, 'result') == 'ack' }}"
  - wait_template: >-
      {{ states(current_entity) | float(-1) == current_limit and
         states[current_entity] is not none and
         as_timestamp(states[current_entity].last_reported, 0) >= requested_at }}
    timeout: "00:08:00"
    continue_on_timeout: false
```

Po skončení nabíjecího okna vraťte požadovaný režim. Pokud chcete obnovit i
původní proud, ověřte jej po přepnutí a podle potřeby pošlete další příkaz.

## Vyžádat čerstvá data z boxu

- **Aktuální měření.** Zapněte `local_getactual_enabled` a nastavte
  `local_getactual_interval_s`, například na 10 sekund. Po restartu proxy
  může do aktivního spojení vkládat `GetActual`. Čerstvost ověřte v entitách
  z `tbl_actual`. Rozestup skutečně přijatých měření závisí na boxu.
- **Okamžité odeslání dat a parametrů.** Jednorázově pošlete `SA=1`.
  Požadavek vyčká na vhodný dotaz boxu. Sledujte výsledek a čas nové tabulky,
  kterou potřebujete. Proxy už umí automaticky požádat o obnovu po chybějící
  hodnotě a má vlastní denní interval. Jeden ruční požadavek stačí.
  [Volby dotazování a denní obnovy](configuration.md)

```yaml
action: mqtt.publish
data:
  topic: oig_local/1234567890/set/tbl_box_prms/SA
  payload: "1"
  qos: 0
  retain: false
```

## Zapnout bojler a ovládat jeho SSR relé

Potřebujete regulátor bojleru připojený k boxu. V zařízení **Bojler**
ověřte **Bojler - Komunikace OK** (`COMOK`). `ISON` povoluje bojler,
`MANUAL` zapíná ruční režim. **SSR relé 1, 2 a 3** odpovídají klíčům
`SSR0`, `SSR1` a `SSR2`. Před ručním ohřevem ověřte, které SSR odpovídá
požadovanému výstupu a jak jsou nastavené ostatní výstupy.
[OIG, ovládání ohřevu vody](https://www.oigpower.cz/upload/32756295_1876e5b1769f56.pdf#page=18)

Tento skript ukazuje zapnutí jednoho výstupu, který už máte ručně ověřený.
Po každém příkazu čeká na potvrzený stav. Skutečný ohřev ověřte v senzoru
`tbl_boiler_p` (W). Po skončení vypněte použitý SSR, vraťte původní stav
ručního režimu a podle výchozího nastavení obnovte stav povolení bojleru.

```yaml
alias: OIG - Ruční ohřev bojleru přes SSR relé 1
mode: single
sequence:
  - condition: state
    entity_id: binary_sensor.oig_local_oig_proxy_proxy_status_control_ver_ready
    state: "on"
  - condition: state
    entity_id: binary_sensor.oig_local_1234567890_tbl_boiler_prms_comok
    state: "on"
  - repeat:
      for_each:
        - switch.oig_local_1234567890_tbl_boiler_prms_ison_cfg
        - switch.oig_local_1234567890_tbl_boiler_prms_manual_cfg
        - switch.oig_local_1234567890_tbl_boiler_prms_ssr0_cfg
      sequence:
        - if:
            - condition: template
              value_template: "{{ not is_state(repeat.item, 'on') }}"
          then:
            - action: switch.turn_on
              target:
                entity_id: "{{ repeat.item }}"
            - wait_template: "{{ is_state(repeat.item, 'on') }}"
              timeout: "00:08:00"
              continue_on_timeout: false
```

K vypnutí konkrétního SSR použijte `switch.turn_off` na stejnou entitu.
HDO v diagnostice zobrazuje stav vstupu. Samostatné AUX relé boxu, HDO a
výkonová relé střídače nemají v této verzi vlastní místní ovladač.

## Přímé příkazy MQTT

Pro všechny řádky použijte stejnou akci `mqtt.publish` jako v ukázce `SA`.
K prefixu `oig_local/<ID_BOXU>/set/` připojte uvedenou cestu. Hodnotu dejte
do `payload` jako řetězec, s `qos: 0` a `retain: false`.
[Akce MQTT v Home Assistantu](https://www.home-assistant.io/actions/mqtt.publish/)

<!-- markdownlint-disable MD013 -->
| Co měníte | Cesta za `set/` | Příklad hodnoty |
| --- | --- | --- |
| Minimum pro vybíjení | `tbl_batt_prms/BAT_MIN` | `"38"` |
| Režim | `tbl_box_prms/MODE` | `"3"` pro Home UPS |
| Nabíjecí limit | `tbl_invertor_prm1/AAC_MAX_CHRG` | `"100"` |
| Limit přetoku | `tbl_invertor_prm1/P_MAX_FEED_GRID` | `"2000"` |
| Dodávka do sítě | `tbl_invertor_prms/TO_GRID` | `"1"` nebo `"0"` |
| Výdej baterie do sítě | `tbl_invertor_prms/GRID_PV_OFF`, `GRID_PV_ON` ve stejné tabulce | `"1"` nebo `"0"` |
| Vyžádání parametrů | `tbl_box_prms/SA` | `"1"` |
| Povolení a ruční režim bojleru | `tbl_boiler_prms/ISON`, `MANUAL` ve stejné tabulce | `"1"` nebo `"0"` |
| Jednotlivé SSR | `tbl_boiler_prms/SSR0`, `SSR1`, `SSR2` ve stejné tabulce | `"1"` nebo `"0"` |
<!-- markdownlint-enable MD013 -->
