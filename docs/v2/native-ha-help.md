# Nápověda pro nativní Home Assistant

Další informace: [lokální ovládání](local-control.md) a
[režimy proxy](proxy_modes.md).

OIG Proxy publikuje entity přes MQTT discovery. Jejich nativní názvy,
jednotky, povolené hodnoty a účel jsou součástí discovery; konfigurace
nepoužívá nepodporované pole `description`. Číselné rozsahy, možnosti select
a stavy switch nadále vynucuje publisher a validátor, nikoli volitelná
nástěnka.

| Entita | Význam |
|---|---|
| `MODE` | Aktuálně potvrzený provozní režim Boxu; neznámé kódy zůstávají viditelné jako surová hodnota. |
| `control_last_result` | Poslední výsledek požadavku včetně tabulky, klíče, požadované hodnoty a důvodu. |
| `control_ver_reason` | Důvod, proč proxy nepovoluje lokální řízení. |

Stav režimu pochází z potvrzených dat Boxu. Požadovaná hodnota a výsledek
požadavku jsou samostatně zobrazeny z posledního výsledku; odmítnutý požadavek
není potvrzeným stavem. Ukázková volitelná nástěnka je v
[`tests/v2/fixtures/ha_catalog_help/dashboard.yaml`](../../tests/v2/fixtures/ha_catalog_help/dashboard.yaml).
Je pouze read-only a její instalace nemění validaci ani dostupnost řízení.
