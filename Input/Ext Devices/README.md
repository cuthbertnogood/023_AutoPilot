# Внешние устройства (рабочая связка)

Снято: `2026-12-09`  
Фото портативной сборки: `IMG_3205.heic` → превью [`setup_photo.jpg`](setup_photo.jpg)

Хост: **MacBook Air M3** (`Mac15,12`) — MagSafe + **2× Thunderbolt/USB4** (до 40 Gb/s).

На фото слева направо по портам (сверху вниз):

| # | Порт / кабель | Устройство | Роль в AutoPilot |
|---|---|---|---|
| 1 | MagSafe (плетёный кабель, оранжевый LED = зарядка) | Apple **30W USB-C Power Adapter** | Питание во время импорта/склейки |
| 2 | USB-C | **Kingston XS2000** 500 GB | Внешний SSD → тома `K-DATA*` / каталог результатов |
| 3 | USB-C (маркировка **UGREEN** на штекере) | **Ugreen CM265** (SD+TF) | Ридер microSD регистратора |

Детали по SSD и ридеру — ниже и в соседних папках; здесь зафиксирован **вид подключения целиком**.

## 1. Питание

- MagSafe 3 на ноутбуке, адаптер **30W** (Apple), в момент снимка **Charging: Yes**
- Оранжевый индикатор на разъёме MagSafe = идёт зарядка

## 2. Внешний SSD — Kingston XS2000

Фото этикетки: [`Input/Ext SSD/IMG_3204.heic`](../Ext%20SSD/IMG_3204.heic)

| Параметр | Значение |
|---|---|
| Модель | Kingston **XS2000** (`SXS2000/500G`) |
| Ёмкость | **500 GB** |
| USB | Vendor `0x0951` / Product `0x176b`, serial `50026B7282DC6B6B` |
| Link Speed (факт) | **10 Gb/s** |
| Питание (этикетка) | DC +5.0 V / 1.5 A |
| Диск macOS | `disk5` (GUID), media name `XS2000` |

### Разметка `disk5`

| Том | ФС | Размер | Свободно (снимок) | Путь |
|---|---|---:|---:|---|
| **K-DATA-2** | ExFAT | ~256 GB (~238 GiB) | ~127 GiB (~53%) | `/Volumes/K-DATA-2` |
| **K-DATA** | ExFAT | ~224 GB (~209 GiB) | ~32 GiB (~15%) | `/Volumes/K-DATA` |
| **K-BOOT** (+ данные) | APFS (~32 GB) | — | — | `/Volumes/K-BOOT`, `/Volumes/K-BOOT — данные` |

- Allocation block ExFAT на `K-DATA*`: **128 KiB**
- Рабочий каталог проекта на внешнем: `/Volumes/K-DATA-2/AutoPilot` (создан; тяжёлые mp4 — сюда ради места, не ради скорости записи)
- Скорости и метод: [`Input/Ext SSD/`](../Ext%20SSD/) → [`speed_xs2000.json`](../Ext%20SSD/speed_xs2000.json)

## 3. Картридер — Ugreen CM265

Полное описание и скорости: [`Input/Info/README.md`](../Info/README.md)  
Фото карты: [`Input/SD card/`](../SD%20card/)

| Параметр | Значение |
|---|---|
| Модель | Ugreen **CM265** (артикул **35622**), USB-C → SD + TF |
| USB | `0x05e3:0x0764` (Genesys Logic), serial `000000002962` |
| Link Speed (факт) | **5 Gb/s** |
| Карта | Samsung EVO Plus 256 GB microSD → том `/Volumes/NO NAME` (FAT32), когда вставлена |

На снимке в слот ридера виден белый адаптер/носитель Samsung (типичный SD-адаптер EVO Plus). В момент документирования тома `NO NAME` может не быть — карта вынута; сам ридер в `system_profiler` остаётся.

## Скорости (сводка)

| Звено | Лимит / факт |
|---|---|
| Порт Mac (Thunderbolt/USB4) | до 40 Gb/s |
| Kingston XS2000 link | **10 Gb/s** |
| XS2000 **read** uncached (1 GiB, F_NOCACHE) | **~907 MB/s** (900–920) |
| XS2000 **write** + fsync (1 GiB) | **~41 MB/s** (34–48) |
| Внутренний NVMe (справка, write+fsync) | **~1166 MB/s** |
| Ugreen CM265 link | **5 Gb/s** |
| Чтение microSD через CM265 | **~115–126 MB/s** (см. Info) |

Импорт с карты упирается в ридер/карту (~120 MB/s). Внешний SSD быстро **отдаёт** файлы (~900 MB/s). Запись ~40 MB/s — пол после опустошения SLC-кэша XS2000 (см. [`Input/Ext SSD/`](../Ext%20SSD/)), не лимит порта.

## Связанные пути

```
Input/Ext Devices/   ← эта папка: фото всей связки
Input/Ext SSD/       ← крупный план этикетки XS2000
Input/SD card/       ← фото microSD
Input/Info/          ← инвентарь карты, скорости, sd_map
/Volumes/K-DATA-2/AutoPilot   ← целевой каталог тяжёлых результатов
/Volumes/NO NAME              ← живой том карты регистратора
```
