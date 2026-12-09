# Информация о флеш-карте 70mai A810

Собрано: `2026-12-08T21:27:28Z`  
Том: `/Volumes/NO NAME`

## Физическая карта (по фото)

- **Samsung EVO Plus** 256 GB microSDXC
- UHS-I, **U3 / V30 / A2**
- Фото: `Input/SD card/IMG_3202.heic` → превью `card_photo.jpg`

## Картридер (как подключено сейчас)

- **Ugreen CM265** USB-C → SD + TF (microSD), чёрный (артикул **35622**)
- Ссылка: https://market.yandex.ru/cc/BmB3vM
- Заявлено: **USB 3.1 Gen 1 / 5 Gb/s**, до ~170 MB/s на UHS-I; слоты SD+TF одновременно
- Чип контроллера (типичный для 05e3:0764): Genesys Logic (часто указывают GL3231)
- Слоты: SD / SDHC / SDXC и microSD / microSDHC / microSDXC
- Как видит macOS: `Generic` / `USB Storage`, serial `000000002962`
- USB ID: `0x05e3:0x0764` (Genesys Logic MassStorageClass)
- Том карты через ридер: `/Volumes/NO NAME` → `disk4s1`

## Скорости: порт MacBook ↔ ридер ↔ карта

| Уровень | Параметр | Значение |
|---|---|---|
| Mac | MacBook Air **M3** (`Mac15,12`) | 2× Thunderbolt/USB4 |
| Порт Mac (возможности) | Thunderbolt/USB4 receptacle | до **40 Gb/s** |
| Согласованный USB link | `system_profiler SPUSBHostDataType` | **Link Speed: 5 Gb/s** |
| Шина | Built-in USB 3.1 Bus | `AppleT8122USBXHCI`, location `0x00200000` |
| Ридер (заявлено) | USB-C 3.1 Gen 1 | **5 Gb/s**, теор. до ~170 MB/s |
| Карта (класс) | Samsung EVO Plus UHS-I | **U3 / V30 / A2** (V30 ≈ ≥30 MB/s video write) |
| Факт. чтение (uncached) | файл с карты через ридер | **~115–126 MB/s** |

### Сравнение слотов (один и тот же тест)

| Слот | Замер | Результат |
|---|---|---|
| SD + адаптер | Front ~248 MiB / Back ~62 MiB | **125.5 / 119.7 MB/s** |
| Native microSD (TF) | те же + новые клипы, avg 6 проб | **~124.7 MB/s** (120–126) |

Разницы по сути нет (шум измерения). Link Speed в обоих случаях **5 Gb/s**. После перестановки том стал `disk5s1` (раньше `disk4s1`). Сырые цифры: `speed_compare_slots.json`.

Рабочий вариант: **SD-слот + адаптер** (удобнее; скорость та же).

Вывод: порт Mac не узкое место (40 Gb/s). Лимит — **USB 3.1 Gen 1 у CM265 (5 Gb/s)** и сама microSD UHS-I. На практике чтение ~120 MB/s — нормально для этой связки; для 4K-ролика ~250 MB это порядка **2 с**.

## Том macOS

| Параметр | Значение |
|---|---|
| Имя тома | NO NAME |
| ФС | FAT32 |
| Устройство | disk4s1 (USB) |
| Ёмкость | ~256 GB (volume ~239 GiB visible) |
| Занято | ~218 GiB / **91.4%** |
| Свободно | ~20–22 GiB |
| UUID | `39D6783E-DBE3-35AC-90C3-7D6D2BF82196` |
| Маркер регистратора | `.used.file.DR2810` → next seq `085711` |
| card_id (.70mai) | `fb6fffde-fc76-4eca-8c5e-4fa4c5253da6` |

## Структура 70mai

```
/Volumes/NO NAME/
├── Normal/{Front,Back,.s_Front}
├── Event/{Front,Back,.s_Front}
├── Parking/{Front,Back,.s_Front}
├── Lapse/{Front,Back,.s_Front}   # пусто
├── Photo/{Front,Back}
├── GPSData000002.txt
├── GPSData000003.txt
├── .used.file.DR2810
└── .70mai/   # метаданные предыдущего autopilot/publish
```

## Содержимое по типам

| Тип | Front | Back | .s_Front | Размер | Диапазон Front |
|---|---:|---:|---:|---:|---|
| Normal | 462 | 462 | 462 | 142G | `NO20261204-200222-085242F.MP4 … NO20261208-205527-085710F.MP4` |
| Event | 237 | 237 | 237 | 38G | `EV20260802-225851-070085F.MP4 … EV20261208-205400-085708F.MP4` |
| Parking | 254 | 254 | 254 | 38G | `PA20250107-160409-010709F.MP4 … PA20260815-142603-071334F.MP4` |
| Lapse | 0 | 0 | 0 | 256K | `—` |
| Photo | 1 | 1 | — | 1.0M | `PH20241015-075345-000000F.JPG … PH20241015-075345-000000F.JPG` |

### Пары Front/Back

- **Normal**: paired=462, only_front=0, only_back=0
- **Event**: paired=237, only_front=0, only_back=0
- **Parking**: paired=254, only_front=0, only_back=0
- **Lapse**: paired=0, only_front=0, only_back=0
- **Photo**: paired=1, only_front=0, only_back=0

## Кодеки (сэмплы)

| Ролик | Кодек | Разрешение | FPS | Длительность | Битрейт ~ |
|---|---|---|---:|---:|---:|
| Normal Front (60s) | hevc | 3840×2160 | 25/1 | 60.0s | 34.6 Mbps |
| Normal Back (60s) | hevc | 1920×1080 | 25/1 | 60.0s | 8.6 Mbps |
| Normal Front (последний) | hevc | 3840×2160 | 25/1 | 22.6s | 35.1 Mbps |
| Preview .s_Front | h264 | 848×480 | 25/1 | 21.0s | 2.4 Mbps |
| Event Front | hevc | 3840×2160 | 25/1 | 30.0s | 34.9 Mbps |
| Parking Front | hevc | 3840×2160 | 15/1 | 30.0s | 33.6 Mbps |

Наблюдение: Front **HEVC 3840×2160 @25fps**, Back **HEVC 1920×1080 @25fps**, preview **H.264 848×480**. Parking Front @**15fps**. Звук AAC ~64 kbps. Клипы **по 1 минуте**.

## GPS

- `GPSData000002.txt` — 60M, ~723268 строк, маршрутов `$V02`: **298**
- `GPSData000003.txt` — 27M, ~327571 строк, маршрутов `$V02`: **216**

Формат строки (пример): `unix_ts,A,lat,lon,...,filename.MP4,...`

## Постороннее на карте

Есть стандартные Android-папки (`Android`, `DCIM`, `Download`, …) — следы телефона; на запись 70mai не влияют.

Скрытая `.70mai/` — состояние прежнего пайплайна публикации. **YouTube auth в Info не копировался.**

## Файлы в этой папке

- `README.md` — этот отчёт
- `card_inventory.json` — машиночитаемая сводка
- `card_photo.jpg` — превью фото карты
- `card_id.txt`, `card_meta_snapshot.json`, `CARD_SUMMARY_from_sd.txt` — копии с карты
